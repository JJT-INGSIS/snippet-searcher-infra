"""Reconcile declared CPU/memory settings without replacing container specs."""
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

from deploy_service import FAILURES, docker_json, read_json
from stack_release import DATABASE_SERVICES, SERVICES, write_record
from redis_runtime import DEFAULT_LIMITS, expected_limits, validate_limits


SERVICES_WITH_RESOURCES = {*SERVICES, *DATABASE_SERVICES, 'redis'}
RESOURCE_FLAGS = {
    'Limits': {'MemoryBytes': '--limit-memory', 'NanoCPUs': '--limit-cpu'},
    'Reservations': {'MemoryBytes': '--reserve-memory', 'NanoCPUs': '--reserve-cpu'},
}


def amount(value, key):
    if key == 'NanoCPUs':
        scaled = Decimal(str(value)) * 1_000_000_000
    else:
        match = re.fullmatch(r'([0-9]+)([kmg])?(?:i?b)?', str(value), re.I)
        if not match:
            raise ValueError(f'Unidad de memoria no admitida: {value}')
        scaled = int(match[1]) * 1024 ** (' kmg'.index((match[2] or ' ').lower()))
    if scaled != int(scaled) or scaled < 0:
        raise ValueError('Los recursos deben ser no negativos y representables')
    return int(scaled)


def resources(raw):
    result = {}
    for section, values in raw.items():
        if section not in ('limits', 'reservations') or values.keys() - {'memory', 'cpus'}:
            raise ValueError('El CD del stack base admite sólo memoria y CPU')
        result[section.title()] = {
            target: amount(values[key], target)
            for key, target in (('memory', 'MemoryBytes'), ('cpus', 'NanoCPUs')) if key in values
        }
    return result


def split(document):
    structure = deepcopy(document)
    result = {}
    for name, service in structure['services'].items():
        deploy = service.get('deploy', {})
        if name in SERVICES_WITH_RESOURCES:
            result[name] = resources(deploy.pop('resources', {}))
    return structure, result


def core_plan(baseline, candidate, *, redis_limits_enabled=False):
    old_structure, old = split(baseline)
    new_structure, new = split(candidate)
    if old_structure != new_structure:
        raise ValueError('El cambio al stack base excede el alcance de recursos automatizado')
    if 'redis' in new and new['redis'].get('Limits') != old['redis'].get('Limits'):
        validate_limits(new['redis'].get('Limits'))
        if not redis_limits_enabled:
            raise ValueError('Cambiar límites de Redis requiere actualizar primero los verificadores del CD de apps')
    return {'baseline': old, 'desired': new, 'redis_limits_enabled': redis_limits_enabled}


def flatten(values):
    return {flag: values.get(section, {}).get(key, 0) for section, fields in RESOURCE_FLAGS.items()
            for key, flag in fields.items()}


def redis_limits(values):
    return validate_limits({key: values[flag] for key, flag in RESOURCE_FLAGS['Limits'].items()})


def with_confirmed_resources(release, saved, changes):
    candidate = deepcopy(release)
    candidate['core_resources'] = {**saved, **{name: change['after'] for name, change in changes.items()}}
    if 'redis' in changes:
        limits = redis_limits(changes['redis']['after'])
        redis = candidate['infrastructure']['redis']
        if limits != DEFAULT_LIMITS:
            redis['limits'] = limits
        else:
            redis.pop('limits', None)
    return candidate


def apply_confirmed_resources(document, release):
    for name, values in release.get('core_resources', {}).items():
        if name not in SERVICES_WITH_RESOURCES or name not in document['services']:
            raise ValueError('Registro de recursos para un servicio desconocido')
        rendered = {}
        for section, flags in RESOURCE_FLAGS.items():
            for key, flag in flags.items():
                value = values[flag]
                if type(value) is not int or value < 0:
                    raise ValueError('Registro de recursos inválido')
                if value:
                    setting = 'memory' if key == 'MemoryBytes' else 'cpus'
                    rendered.setdefault(section.lower(), {})[setting] = (
                        str(value) if setting == 'memory' else format(Decimal(value) / 1_000_000_000, 'f'))
        document['services'][name]['deploy']['resources'] = rendered
    if 'redis' in document['services']:
        limits = expected_limits(release)
        document['services']['redis']['deploy']['resources']['limits'] = {
            'memory': str(limits['MemoryBytes']), 'cpus': format(Decimal(limits['NanoCPUs']) / 1_000_000_000, 'f'),
        }


def require_redis_headroom(swarm, target, previous):
    engine = docker_json('info', '--format', '{{json .}}')
    if target['NanoCPUs'] > engine['NCPU'] * 1_000_000_000 or target['MemoryBytes'] > engine['MemTotal']:
        raise ValueError('Los límites de Redis exceden la capacidad del manager')
    rows = Path('/proc/meminfo').read_text().splitlines()
    available = next(int(row.split()[1]) * 1024 for row in rows if row.startswith('MemAvailable:'))
    increase = max(0, target['MemoryBytes'] - previous['MemoryBytes'])
    if available < increase:
        raise ValueError('No hay memoria disponible para ampliar el límite de Redis')
    ids = subprocess.check_output(['docker', 'ps', '-q', '--filter',
        f'label=com.docker.swarm.service.name={swarm.stack}_redis'], text=True, timeout=30).split()
    if len(ids) != 1:
        raise ValueError('Se requiere exactamente un Redis activo para comprobar el cambio de recursos')
    result = subprocess.check_output(['docker', 'exec', ids[0], 'sh', '-ec',
        'export REDISCLI_AUTH="$(cat /run/secrets/redis_password)"; exec redis-cli --raw INFO memory'],
        text=True, timeout=20)
    fields = dict(line.split(':', 1) for line in result.splitlines() if ':' in line)
    if max(int(fields['used_memory_rss']), int(fields['maxmemory'])) > target['MemoryBytes'] // 2:
        raise ValueError('El límite nuevo no deja margen para Redis y su persistencia')


def live_spec(stack, service):
    spec = docker_json('service', 'inspect', f'{stack}_{service}')[0]['Spec']
    task = spec['TaskTemplate']
    current = flatten(task.pop('Resources', {}))
    protected = {key: task.get(key) for key in ('ContainerSpec', 'Networks', 'Placement')}
    protected['Mode'] = spec.get('Mode')
    return current, sha256(json.dumps(protected, sort_keys=True).encode()).hexdigest()


def require_spec(swarm, name, change, target):
    if live_spec(swarm.stack, name) != (change[target], change['protected']):
        raise RuntimeError(f'{name}: recursos o configuración protegida distintos del plan')


def update_resources(stack, service, values):
    args = ['docker', 'service', 'update', '--detach=true']
    for flag, value in values.items():
        if flag.endswith('-cpu'):
            value = Decimal(value) / 1_000_000_000
        args.extend((flag, format(value, 'f') if isinstance(value, Decimal) else str(value)))
    subprocess.run([*args, f'{stack}_{service}'], check=True, timeout=180)


def restore(state, swarm, release, pending):
    for name, change in pending.items():
        actual, protected = live_spec(swarm.stack, name)
        if protected != change['protected'] or actual not in (change['before'], change['after']):
            raise ValueError(f'{name}: recursos efectivos ajenos a la operación')
        if actual != change['before']:
            update_resources(swarm.stack, name, change['before'])
    swarm.verify(release)
    for name, change in pending.items():
        require_spec(swarm, name, change, 'before')
    (state / 'core-resources-pending.json').unlink()


def reconcile_resources(state, swarm, release):
    pending = state / 'core-resources-pending.json'
    saved = release.get('core_resources', {})
    if pending.exists():
        operation = read_json(pending)
        if all(saved.get(name) == change['after']
               and live_spec(swarm.stack, name) == (change['after'], change['protected'])
               for name, change in operation.items()):
            pending.unlink()
        else:
            restore(state, swarm, release, operation)


def converge_resources(state, swarm, release, plan):
    if not plan:
        return
    pending = state / 'core-resources-pending.json'
    confirmed = state / 'release.json'
    saved = release.get('core_resources', {})
    reconcile_resources(state, swarm, release)
    changes = {}
    for name, desired in plan['desired'].items():
        if name not in SERVICES_WITH_RESOURCES:
            raise ValueError(f'Servicio fuera de alcance: {name}')
        baseline = flatten(plan['baseline'][name])
        target = flatten(desired)
        if name == 'redis':
            limits = redis_limits(target)
            if not plan.get('redis_limits_enabled') and limits != expected_limits(release):
                raise ValueError('El CD de aplicaciones aún usa límites de Redis fijos')
        previous = saved.get(name, baseline)
        if target == previous:
            if name in saved and live_spec(swarm.stack, name)[0] != previous:
                raise ValueError(f'{name}: recursos efectivos distintos de los confirmados')
            continue
        actual, protected = live_spec(swarm.stack, name)
        if actual != previous:
            raise ValueError(f'{name}: recursos efectivos distintos de los confirmados')
        changes[name] = {'before': previous, 'after': target, 'protected': protected}
    if not changes:
        return
    candidate = with_confirmed_resources(release, saved, changes)
    if 'redis' in changes and expected_limits(candidate) != expected_limits(release):
        require_redis_headroom(swarm, expected_limits(candidate), expected_limits(release))
    write_record(pending, changes)
    try:
        for name, change in changes.items():
            update_resources(swarm.stack, name, change['after'])
        swarm.verify(candidate)
        for name, change in changes.items():
            require_spec(swarm, name, change, 'after')
    except FAILURES:
        restore(state, swarm, release, changes)
        raise
    write_record(confirmed, candidate)
    pending.unlink()
