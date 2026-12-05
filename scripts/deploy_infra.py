"""Apply reviewed proxy configuration and declared auxiliary Swarm stacks."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from urllib.request import Request, urlopen

from deploy_service import FAILURES, Swarm, deployment_lock, docker_json, read_json
from scoped_deploy import ScopedSwarm
from stack_release import DIGEST, infrastructure, write_record
from stack_runtime import validate_rendered
from core_resources import converge_resources, reconcile_resources


ROOT = Path(__file__).resolve().parents[1]
LABEL = 'io.jjt.infra-managed'
NAME = r'[a-z][a-z0-9-]{0,30}'
REPOSITORY = 'JJT-INGSIS/snippet-searcher-infra'


def validate_stack(document, path):
    # Auxiliary stacks are isolated from the application inventory and data.
    if set(document) - {'version', 'services'} or not document.get('services'):
        raise ValueError(f'{path}: declarar servicios sin recursos externos ni persistencia')
    body = deepcopy(document)
    for name, spec in body['services'].items():
        allowed = {'image', 'command', 'entrypoint', 'healthcheck', 'deploy', 'environment'}
        if not re.fullmatch(NAME, name) or set(spec) - allowed:
            raise ValueError(f'{path}: servicio o campos fuera del alcance de CD')
        if not re.fullmatch(rf'[a-zA-Z0-9./:_-]+@{DIGEST}', spec.get('image', '')):
            raise ValueError(f'{path}: cada imagen debe estar fijada por digest')
        deploy = spec.setdefault('deploy', {})
        if set(deploy) - {'replicas', 'resources', 'restart_policy', 'update_config', 'rollback_config'}:
            raise ValueError(f'{path}: configuración de despliegue fuera del alcance de CD')
        if type(deploy.get('replicas', 1)) is not int or deploy.get('replicas', 1) < 1:
            raise ValueError(f'{path}: se requieren réplicas positivas')
        deploy.setdefault('replicas', 1)
        deploy['labels'] = {LABEL: sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()}
    body.setdefault('version', '3.8')
    return body


def load_stacks(environment):
    manifest = read_json(ROOT / 'swarm' / f'{environment}-deploy.json')
    if set(manifest) != {'managed_stacks'} or not isinstance(manifest['managed_stacks'], dict):
        raise ValueError('Manifiesto CD inválido')
    stacks = {}
    for name, path in manifest['managed_stacks'].items():
        if not re.fullmatch(NAME, name) or not re.fullmatch(r'swarm/managed/[a-z0-9-]+\.json', path):
            raise ValueError('Nombre o ruta de stack inválidos')
        source = ROOT / path
        if source.resolve().parent != ROOT / 'swarm' / 'managed' or source.is_symlink():
            raise ValueError('La definición debe ser un archivo versionado en swarm/managed')
        raw = source.read_text(encoding='utf-8')
        if '$' in raw:
            raise ValueError('Los stacks auxiliares requieren configuración explícita, sin interpolación')
        stacks[f'snippet-infra-{environment}-{name}'] = validate_stack(json.loads(raw), path)
        validate_rendered(stacks[f'snippet-infra-{environment}-{name}'])
    return stacks


def actual_services(stack):
    names = subprocess.check_output([
        'docker', 'service', 'ls', '--filter', f'label=com.docker.stack.namespace={stack}',
        '--format', '{{.Name}}',
    ], text=True, timeout=30).split()
    return {name.removeprefix(stack + '_'): docker_json('service', 'inspect', name)[0] for name in names}


def matches(spec, wanted):
    return (spec.get('Labels', {}).get(LABEL) == wanted['deploy']['labels'][LABEL]
            and spec['TaskTemplate']['ContainerSpec']['Image'] == wanted['image']
            and spec['Mode'].get('Replicated', {}).get('Replicas') == wanted['deploy']['replicas'])


def verify(stack, document, wait=True):
    expected = document['services']
    stable = None
    deadline = time.monotonic() + 300
    while True:
        actual = actual_services(stack)
        if actual.keys() != expected.keys():
            raise ValueError(f'{stack}: inventario inesperado')
        ready = True
        for name, service in actual.items():
            if not matches(service['Spec'], expected[name]):
                raise ValueError(f'{stack}/{name}: configuración efectiva inesperada')
            status = service.get('UpdateStatus', {}).get('State', '')
            if status in {'paused', 'rollback_paused'}:
                raise ValueError(f'{stack}/{name}: actualización pausada')
            if not wait:
                continue
            ids = subprocess.check_output(['docker', 'service', 'ps', '-q', '--filter',
                                           'desired-state=running', f'{stack}_{name}'],
                                          text=True, timeout=30).split()
            tasks = docker_json('inspect', *ids) if ids else []
            running = [task for task in tasks if task['Status']['State'] == 'running']
            ready &= status in {'', 'completed', 'rollback_completed'} and len(running) == expected[name]['deploy']['replicas']
            if expected[name].get('healthcheck'):
                for task in running:
                    container = task['Status']['ContainerStatus']['ContainerID']
                    health = docker_json('container', 'inspect', container)[0]['State'].get('Health', {})
                    ready &= health.get('Status') == 'healthy'
        if not wait:
            return
        now = time.monotonic()
        stable = (stable if stable is not None else now) if ready else None
        if stable is not None and now - stable >= 15:
            return
        if now >= deadline:
            raise RuntimeError(f'{stack}: no convergió')
        time.sleep(3)


def apply(stack, document):
    subprocess.run(['docker', 'stack', 'deploy', '--resolve-image', 'never', '-c', '-', stack],
                   input=json.dumps(document), text=True, check=True, timeout=180)


def wait_removed(stack):
    deadline = time.monotonic() + 60
    while actual_services(stack):
        if time.monotonic() >= deadline:
            raise RuntimeError(f'{stack}: Swarm no terminó de retirar los servicios nuevos')
        time.sleep(2)


def restore(previous, candidate):
    for stack, document in candidate.items():
        old = previous.get(stack, {'services': {}})
        actual = actual_services(stack)
        for name, service in actual.items():
            possible = [item['services'][name] for item in (old, document) if name in item['services']]
            if not any(matches(service['Spec'], spec) for spec in possible):
                raise ValueError(f'{stack}/{name}: cambio externo durante la operación')
        if stack not in previous:
            if actual:
                subprocess.run(['docker', 'stack', 'rm', stack], check=True, timeout=60)
                wait_removed(stack)
        else:
            apply(stack, old)
            for name in actual.keys() - old['services'].keys():
                subprocess.run(['docker', 'service', 'rm', f'{stack}_{name}'], check=True, timeout=60)
            verify(stack, old)


def converge_stacks(state, desired):
    confirmed = state / 'managed-infra.json'
    pending = state / 'managed-infra-pending.json'
    previous = read_json(confirmed) if confirmed.exists() else {}
    if pending.exists():
        interrupted = read_json(pending)
        if previous != interrupted['desired']:
            restore(interrupted['previous'], interrupted['candidate'])
        pending.unlink()
    if previous.keys() - desired.keys():
        raise ValueError('Retirar un stack requiere un procedimiento explícito')
    for stack, old in previous.items():
        verify(stack, old, wait=False)
        if old['services'].keys() - desired[stack]['services'].keys():
            raise ValueError('Retirar un servicio requiere un procedimiento explícito')
    changes = {stack: doc for stack, doc in desired.items() if previous.get(stack) != doc}
    for stack in changes.keys() - previous.keys():
        if actual_services(stack):
            raise ValueError(f'{stack}: nombre ocupado por un stack sin registro')
    if not changes:
        return
    write_record(pending, {'previous': previous, 'candidate': changes, 'desired': desired})
    try:
        for stack, doc in changes.items():
            apply(stack, doc)
            verify(stack, doc)
    except FAILURES:
        restore(previous, changes)
        pending.unlink()
        raise
    write_record(confirmed, desired)
    pending.unlink()


def authorized(branch, revision, token):
    req = Request(f'https://api.github.com/repos/{REPOSITORY}/branches/{branch}',
                  headers={'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json'})
    with urlopen(req, timeout=20) as response:
        data = json.load(response)
    if data['commit']['sha'] != revision or (branch == 'main' and not data['protected']):
        raise ValueError('Rama sin autorización o ejecución obsoleta')


def deploy(environment, revision, token, core):
    import pwd

    from bootstrap_swarm import deploy_infrastructure, plan_release

    owner = pwd.getpwnam(os.environ['SUDO_USER'])
    state = Path(owner.pw_dir) / '.local' / 'state' / 'snippet-searcher' / environment
    branch = {'dev': 'dev', 'prod': 'main'}[environment]
    desired = load_stacks(environment)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    with deployment_lock(state):
        authorized(branch, revision, token)
        swarm = Swarm(environment)
        swarm.check_manager()
        previous = read_json(state / 'release.json')
        if previous['environment'] != environment:
            raise ValueError('El release corresponde a otro ambiente')
        reconcile_resources(state, swarm, previous)
        proxy = infrastructure(previous)['nginx']
        candidate = plan_release(previous, hostname=proxy['hostname'], tls=proxy['tls'],
                                 config_version=int(revision[:12], 16) + 1)
        try:
            if proxy != infrastructure(candidate)['nginx'] or (state / 'pending.json').exists():
                deploy_infrastructure(state, candidate, ScopedSwarm(environment, previous, 'proxy'),
                                      lambda _: authorized(branch, revision, token))
            else:
                swarm.verify(previous)
            authorized(branch, revision, token)
            converge_resources(state, swarm, read_json(state / 'release.json'), core)
            authorized(branch, revision, token)
            converge_stacks(state, desired)
        finally:
            for path in (state, *state.rglob('*')):
                os.chown(path, owner.pw_uid, owner.pw_gid, follow_symlinks=False)
    print(f'Infra verificada en {environment}: {revision}', flush=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['check']:
        for environment in ('dev', 'prod'):
            load_stacks(environment)
    else:
        environment, revision = sys.argv[1:]
        if environment not in ('dev', 'prod') or not re.fullmatch('[a-f0-9]{40}', revision):
            raise ValueError('Solicitud de CD inválida')
        envelope = json.load(sys.stdin)
        deploy(environment, revision, envelope['token'], envelope['core'])
