"""Explicit PROD stages. No DEV credential copying or application service updates."""

import argparse
from copy import deepcopy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time

import install_observability_integrations as packages
from production_observability_candidate import bundle, ROOT, REPO
from stack_release import expected_images, validate_manifest, write_record
from start_log_forwarder_dev import agent_license, write_private

RUNTIME = Path(ROOT)
PRIVATE = Path('/etc/snippet-observability/prod')
STATE = Path('/home/azureuser/.local/state/snippet-searcher/prod')
STACK = 'snippet-searcher-prod_'
DATABASES = ('snippets', 'permissions')
VERSION = 'sni88-prod-v1'


def docker(*args, data=None):
    return subprocess.run(['docker', *args], input=data, capture_output=True, text=True,
                          check=True, timeout=180).stdout.strip()


def healthy_container(service):
    ids = docker('ps', '--filter', 'label=com.docker.swarm.service.name=' + STACK + service,
                 '--filter', 'status=running', '--format', '{{.ID}}').splitlines()
    if len(ids) != 1:
        raise ValueError('Require one running task: ' + service)
    if docker('inspect', ids[0], '--format', '{{.State.Health.Status}}') != 'healthy':
        raise ValueError('Require healthy task: ' + service)
    return ids[0]


def require_host():
    if os.geteuid() != 0 or socket.gethostname() != 'vm-snippet-prod' or platform.machine() != 'x86_64':
        raise ValueError('Requires root on the inventoried PROD x86-64 manager')
    swarm = json.loads(docker('info', '--format', '{{json .Swarm}}'))
    if swarm.get('LocalNodeState') != 'active' or not swarm.get('ControlAvailable'):
        raise ValueError('Requires active Swarm manager')
    if (STATE / 'pending.json').exists():
        raise ValueError('Resolve pending deployment before monitoring changes')
    release = json.loads((STATE / 'release.json').read_text())
    validate_manifest(release)
    if release['environment'] != 'prod' or release.get('storage_provider', 'local') != 'local' \
            or not set(release.get('infrastructure', {})) <= {'nginx', 'redis', 'asset-service', 'azurite'}:
        raise ValueError('PROD topology changed; review the candidate')
    for service in expected_images(release):
        healthy_container(service)
    volume = json.loads(docker('volume', 'inspect', STACK + 'snippets_content'))[0]
    owner = Path(volume['Mountpoint']).stat()
    if (owner.st_uid, owner.st_gid) != (10001, 10001):
        raise ValueError('Content owner differs; never chmod/chown application data')
    return release


def write_shared(path, value):
    path.write_text(value)
    path.chmod(0o644)


def stage():
    require_host()
    if RUNTIME.exists():
        raise ValueError('Runtime already exists; inspect partial state, never overwrite')
    config = json.loads((REPO / 'observability/config.prod-local.example.json').read_text())
    config['version'] = VERSION
    candidate = bundle(config)
    RUNTIME.mkdir(parents=True, mode=0o755)
    for name in ('collect.py', 'docker-config.yml', 'swarm_sample.py', 'images.lock.json'):
        shutil.copy2(REPO / 'observability/runtime' / name, RUNTIME / name)
        (RUNTIME / name).chmod(0o644)
    shutil.copy2(REPO / 'scripts/stack_release.py', RUNTIME / 'stack_release.py')
    (RUNTIME / 'stack_release.py').chmod(0o644)
    (RUNTIME / 'probes').mkdir()
    for name in ('asset_probe.py', 'storage_health.py', 'observability_config.py'):
        shutil.copy2(REPO / 'scripts' / name, RUNTIME / 'probes' / name)
        (RUNTIME / 'probes' / name).chmod(0o644)
    for name, value in [('config.json', config), ('integrations.json', candidate['integrations']),
                        ('agent.compose.json', candidate['agentCompose']),
                        ('collector.stack.json', candidate['collectorStack'])]:
        write_shared(RUNTIME / name, json.dumps(value, indent=2) + '\n')
    write_shared(RUNTIME / 'dispatch.sh', candidate['dispatch'])
    packages.install(RUNTIME / 'packages', 'amd64')
    shutil.copytree(RUNTIME / 'packages/var/db/newrelic-infra/newrelic-integrations/bin', RUNTIME / 'bin')
    locks = json.loads((RUNTIME / 'images.lock.json').read_text())
    for image in locks.values():
        docker('pull', image)
    cid = docker('create', locks['dockerCli'])
    try:
        docker('cp', cid + ':/usr/local/bin/docker', str(RUNTIME / 'docker'))
    finally:
        docker('rm', cid)
    (RUNTIME / 'docker').chmod(0o755)
    write_shared(RUNTIME / 'staged', VERSION + '\n')
    print('PASS staged PROD files; no database role, agent, license or telemetry activated')


def query(cid, database, sql):
    return docker('exec', cid, 'psql', '-U', database, '-d', database, '-Atc', sql)


def provision(expected_release):
    require_host()
    if hashlib.sha256((STATE / 'release.json').read_bytes()).hexdigest() != expected_release:
        raise ValueError('Confirmed release changed since operator review')
    if not (RUNTIME / 'staged').is_file() or PRIVATE.exists():
        raise ValueError('Require staged runtime and absent private directory; inspect partial changes')
    names = ['obs_' + db + '_db_password' for db in DATABASES]
    if set(names).intersection(docker('secret', 'ls', '--format', '{{.Name}}').splitlines()):
        raise ValueError('Monitoring secrets already exist; never rotate implicitly')
    tasks = {db: healthy_container(db + '-db') for db in DATABASES}
    for db, cid in tasks.items():
        if query(cid, db, "SELECT 1 FROM pg_roles WHERE rolname='nri_monitor'"):
            raise ValueError('Monitoring role collision; review existing grants')
    PRIVATE.mkdir(parents=True, mode=0o700)
    write_private(PRIVATE / 'provisioning', VERSION + '\n')
    for db, name in zip(DATABASES, names):
        password = secrets.token_hex(32)
        write_private(PRIVATE / name, password)
        docker('secret', 'create', name, '-', data=password)
        docker('exec', '-i', tasks[db], 'sh', '-c',
               'IFS= read -r OBS_MONITOR_PASSWORD; export OBS_MONITOR_PASSWORD; exec psql -U "$1" -d "$1" -v database="$1"',
               'monitor-setup', db, data=password + '\n' +
               'BEGIN;\n' + (REPO / 'observability/sql/postgresql-monitor.sql').read_text() + '\nCOMMIT;\n')
    docker('stack', 'deploy', '--resolve-image', 'always', '-c', str(RUNTIME / 'collector.stack.json'),
           'snippet-observability-prod')
    write_private(PRIVATE / 'provisioned', VERSION + '\n')
    print('PASS PROD read-only statistics roles and private collector provisioned; verify samples before agent start')


def metrics(value):
    return value.get('metrics', []) + [m for row in value.get('data', []) for m in row.get('metrics', [])]


def verify(config=None):
    require_host()
    config = config or json.loads((RUNTIME / 'config.json').read_text())
    ids = docker('ps', '--filter', 'label=com.docker.swarm.service.name=snippet-observability-prod_collector',
                 '--filter', 'status=running', '--format', '{{.ID}}').splitlines()
    if len(ids) != 1:
        raise ValueError('Require exactly one private PROD collector')
    results = {}
    native = {row['service'] for row in config['postgres']}
    if config['redis']:
        native.add('redis')
    for name in [*sorted(native), *[row['service'] for row in config['storage']]]:
        value = json.loads(docker('exec', ids[0], 'python3', '/opt/runtime/collect.py', name))
        if name in native:
            if not metrics(value):
                raise ValueError('Native integration emitted no metrics: ' + name)
            results[name] = {'metricCount': len(metrics(value))}
        else:
            rows = value if isinstance(value, list) else [value]
            if not rows or any(row.get('up') != 1 for row in rows):
                raise ValueError('Storage fixture/capacity failed: ' + name)
            results[name] = rows
    print(json.dumps({'environment': 'prod', 'collector': results, 'ingestionVerified': False}))


def redis_monitor_entrypoint(password):
    if not re.fullmatch('[a-f0-9]{64}', password):
        raise ValueError('Require a random monitoring credential')
    script = (REPO / 'redis/entrypoint.sh').read_text()
    marker = 'chown -R redis:redis /run/redis'
    if script.count(marker) != 1:
        raise ValueError('Redis entrypoint changed; review before generating its config')
    digest = hashlib.sha256(password.encode()).hexdigest()
    acl = "printf 'user nri_monitor on #" + digest + " -@all +info +ping\\n' >> /run/redis/users.acl\n"
    return script.replace(marker, acl + marker)


def wait_for_update(service):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        state = docker('service', 'inspect', STACK + service, '--format', '{{.UpdateStatus.State}}')
        if state == 'completed':
            healthy_container(service)
            return
        if state.startswith('rollback') or state == 'paused':
            raise ValueError('Service update failed: ' + service)
        time.sleep(2)
    raise ValueError('Service update did not converge: ' + service)


def enable_redis(expected_release):
    release = require_host()
    if hashlib.sha256((STATE / 'release.json').read_bytes()).hexdigest() != expected_release:
        raise ValueError('Confirmed release changed since operator review')
    if 'redis' not in release.get('infrastructure', {}) or not (PRIVATE / 'provisioned').is_file():
        raise ValueError('Requires active Redis and the existing PROD collector')
    from redis_runtime import verify_effective
    docker_json = lambda *args: json.loads(docker(*args))
    verify_effective(release, docker_json)
    config = json.loads((RUNTIME / 'config.json').read_text())
    if config['redis'] is not None:
        if config['version'] != 'prod-redis-monitor-v1':
            raise ValueError('Unknown Redis collection; reconcile before retrying')
        verify(config)
        return
    secret = 'obs_redis_password'
    if (PRIVATE / secret).exists() or secret in docker('secret', 'ls', '--format', '{{.Name}}').splitlines():
        raise ValueError('Monitoring credential already exists; reconcile partial state')
    backup = PRIVATE / 'before-redis-monitor'
    if backup.exists():
        raise ValueError('Backup already exists; inspect the previous operation')
    redis = healthy_container('redis')
    user = docker('exec', redis, 'sh', '-c',
                  'export REDISCLI_AUTH="$(cat /run/secrets/redis_password)"; redis-cli --raw ACL GETUSER nri_monitor')
    if user:
        raise ValueError('Redis monitoring user already exists; reconcile before changing its permissions')
    registered = release['infrastructure']['redis']['configs']['redis_entrypoint']
    if hashlib.sha256((REPO / 'redis/entrypoint.sh').read_bytes()).hexdigest() != registered['sha256']:
        raise ValueError('Redis entrypoint differs from the reviewed source')
    version = int(registered['name'].rsplit('_v', 1)[1]) + 1
    name = 'snippet-searcher-prod_redis_entrypoint_v' + str(version)
    if name in docker('config', 'ls', '--format', '{{.Name}}').splitlines():
        raise ValueError('Redis config revision already exists; inspect before retrying')
    password = secrets.token_hex(32)
    script = redis_monitor_entrypoint(password)
    updated = deepcopy(release)
    updated['infrastructure']['redis']['configs']['redis_entrypoint'] = {
        'name': name, 'sha256': hashlib.sha256(script.encode()).hexdigest()}
    validate_manifest(updated)
    config['redis'] = {'service': 'redis', 'host': 'redis', 'port': 6379,
                       'username': 'nri_monitor', 'passwordFile': '/run/secrets/' + secret}
    config['storage'].append({'kind': 'filesystem', 'service': 'redis-disk', 'path': '/observed/redis'})
    config['version'] = 'prod-redis-monitor-v1'
    candidate = bundle(config)
    files = {'config.json': json.dumps(config, indent=2) + '\n',
             'collector.stack.json': json.dumps(candidate['collectorStack'], indent=2) + '\n',
             'integrations.json': json.dumps(candidate['integrations'], indent=2) + '\n',
             'dispatch.sh': candidate['dispatch']}
    backup.mkdir(mode=0o700)
    for name in files:
        write_private(backup / name, (RUNTIME / name).read_text())
    write_private(backup / 'release.json', (STATE / 'release.json').read_text())
    new_config = updated['infrastructure']['redis']['configs']['redis_entrypoint']['name']
    redis_changed = False
    try:
        write_private(PRIVATE / secret, password)
        docker('secret', 'create', secret, '-', data=password)
        docker('config', 'create', new_config, '-', data=script)
        redis_changed = True
        docker('service', 'update', '--detach=true', '--config-rm', registered['name'],
               '--config-add', 'source=' + new_config + ',target=/etc/redis/entrypoint.sh,mode=0444', STACK + 'redis')
        wait_for_update('redis')
        for name, text in files.items():
            write_shared(RUNTIME / name, text)
        docker('stack', 'deploy', '--resolve-image', 'never', '-c', str(RUNTIME / 'collector.stack.json'),
               'snippet-observability-prod')
        deadline = time.monotonic() + 90
        while True:
            try:
                verify(config)
                break
            except (ValueError, subprocess.SubprocessError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(2)
        verify_effective(updated, docker_json)
        write_record(STATE / 'release.json', updated)
    except (OSError, ValueError, subprocess.SubprocessError):
        for name in files:
            write_shared(RUNTIME / name, (backup / name).read_text())
        docker('stack', 'deploy', '--resolve-image', 'never', '-c', str(RUNTIME / 'collector.stack.json'),
               'snippet-observability-prod')
        if redis_changed:
            container = docker_json('service', 'inspect', STACK + 'redis')[0]['Spec']['TaskTemplate']['ContainerSpec']
            if any(item['ConfigName'] == new_config for item in container.get('Configs', [])):
                docker('service', 'update', '--detach=true', '--config-rm', new_config,
                       '--config-add', 'source=' + registered['name'] + ',target=/etc/redis/entrypoint.sh,mode=0444', STACK + 'redis')
                wait_for_update('redis')
        write_record(STATE / 'release.json', release)
        raise
    print('PASS Redis monitoring configured; verify new RedisSample events and functional recovery')


def start():
    require_host()
    if not (PRIVATE / 'provisioned').is_file() or (PRIVATE / 'agent.json').exists():
        raise ValueError('Require provisioned PROD; never overwrite an existing agent license')
    if subprocess.run(['pgrep', '-x', 'newrelic-infra'], capture_output=True).returncode == 0:
        raise ValueError('Host already has an agent; avoid duplicate ingestion')
    verify()
    key = sys.stdin.read(200).strip()
    agent_license(json.dumps({'license_key': key}))
    config = {'license_key': key, 'display_name': 'vm-snippet-prod', 'docker_api_version': '1.44',
              'enable_process_metrics': False, 'metrics_process_sample_rate': -1,
              'metrics_system_sample_rate': 60, 'metrics_storage_sample_rate': 60,
              'metrics_network_sample_rate': 60, 'disable_inventory': True,
              'custom_attributes': {'environment': 'prod', 'service': 'infrastructure-agent', 'version': VERSION}}
    write_private(PRIVATE / 'agent.json', json.dumps(config))
    docker('compose', '-p', 'snippet-observability-prod', '-f', str(RUNTIME / 'agent.compose.json'), 'up', '-d')
    print('PASS PROD agent started; actual New Relic reception still requires verification')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('stage', 'provision', 'verify', 'start', 'enable-redis'))
    parser.add_argument('--expected-release', help='SHA-256 of the operator-reviewed confirmed release')
    args = parser.parse_args()
    if args.phase in ('provision', 'enable-redis') and (not args.expected_release or not re.fullmatch('[a-f0-9]{64}', args.expected_release)):
        parser.error('This phase requires --expected-release SHA-256')
    require_host()
    with (STATE / 'deploy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.phase == 'provision':
            provision(args.expected_release)
        elif args.phase == 'enable-redis':
            enable_redis(args.expected_release)
        else:
            {'stage': stage, 'verify': verify, 'start': start}[args.phase]()


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        raise SystemExit('PROD operation failed; inspect protected partial state before retrying; no credentials printed') from None
