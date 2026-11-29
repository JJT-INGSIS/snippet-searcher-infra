"""Explicit local -> Asset migration on a single Swarm node. Never deletes source data.

Run as root on the named VM. Public ingress and Snippets are stopped during copy.
After the release switches to Asset, recovery is forward-only: never silently
roll back to a local volume that may lack newly written remote objects.
"""
import argparse
import base64
import copy
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import time
from uuid import UUID, uuid4


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def canonical(value):
    try:
        return str(UUID(value)) == value
    except (ValueError, TypeError):
        return False


def envelope(raw):
    code = raw.decode('utf-8', errors='strict')
    return json.dumps({'format': 'snippet-content-v1', 'code': code},
                      ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def decode(raw):
    obj = json.loads(raw.decode('utf-8'))
    require(isinstance(obj, dict) and set(obj) == {'format', 'code'} and
            obj['format'] == 'snippet-content-v1' and isinstance(obj['code'], str),
            'Unexpected existing Asset envelope')
    return obj['code'].encode('utf-8')


def inventory(directory, required):
    result = {}
    for entry in directory.iterdir():
        if canonical(entry.name):
            require(entry.is_file() and not entry.is_symlink(), 'Unsafe content entry')
            raw = entry.read_bytes()
            envelope(raw)
            result[entry.name] = {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
    require(all(canonical(ref) for ref in required), 'Noncanonical referenced content')
    require(set(required) <= set(result), 'Referenced local content is missing; do not switch provider')
    return result


def copy_content(directory, entries, request, progress=None):
    for index, (key, item) in enumerate(entries.items(), start=1):
        raw = (directory / key).read_bytes()
        require(hashlib.sha256(raw).hexdigest() == item['sha256'], 'Local content changed during migration')
        status, body = request('GET', key)
        if status == 404:
            status, _ = request('PUT', key, envelope(raw))
            require(status in (200, 201), 'Asset write not confirmed; retain local provider')
        else:
            require(status == 200 and decode(body) == raw, 'Asset key collision; refusing overwrite')
        status, body = request('GET', key)
        require(status == 200 and decode(body) == raw, 'Asset read-back differs from source')
        if progress is not None and (index % 25 == 0 or index == len(entries)):
            progress(index)


def command(args, **kwargs):
    return subprocess.run(args, check=True, timeout=180, **kwargs)


def output(args):
    return command(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def docker(*args):
    return json.loads(output(['docker', *args]))


def atomic(path, data):
    temp = path.with_name(path.name + '.tmp-' + uuid4().hex)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(data, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    if path.exists():
        stat = path.stat()
        os.chown(temp, stat.st_uid, stat.st_gid)
    os.replace(temp, path)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def container(service):
    ids = output(['docker', 'ps', '--filter', 'label=com.docker.swarm.service.name=' + service,
                  '--format', '{{.ID}}']).decode().split()
    require(len(ids) == 1, 'Expected one running container for ' + service)
    return ids[0]


def scale(service, replicas):
    command(['docker', 'service', 'scale', '--detach=true', f'{service}={replicas}'],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def wait(service, running, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ids = output(['docker', 'ps', '--filter', 'label=com.docker.swarm.service.name=' + service,
                      '--format', '{{.ID}}']).decode().split()
        if not running and not ids:
            return
        if running and len(ids) == 1:
            state = docker('inspect', ids[0])[0]['State']
            if state.get('Running') and state.get('Health', {}).get('Status') == 'healthy':
                return
        time.sleep(2)
    raise RuntimeError('Timed out waiting for service health: ' + service)


TRANSPORT = """
import json,sys,base64,urllib.request,urllib.error
d=json.load(sys.stdin)
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs): return None
r=urllib.request.Request(d['url'],method=d['method'],data=base64.b64decode(d['body']) if d['body'] is not None else None,headers={'Content-Type':'application/octet-stream','Accept':'application/octet-stream'})
try: response=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect()).open(r,timeout=15)
except urllib.error.HTTPError as e: response=e
with response:
 body=response.read(7*1024*1024+1)
 if len(body)>7*1024*1024: raise RuntimeError('Oversized Asset response')
 print(json.dumps({'status':response.status,'body':base64.b64encode(body).decode()}))
"""


def remote_request(collector, container_name):
    require(container_name and all(c.isalnum() or c in '-_' for c in container_name), 'Unsafe Asset container')

    def request(method, key, body=None):
        require(canonical(key), 'Unsafe content reference')
        payload = {'url': 'http://asset-service:8080/v1/asset/' + container_name + '/' + key,
                   'method': method, 'body': base64.b64encode(body).decode() if body is not None else None}
        try:
            result = command(['docker', 'exec', '-i', collector, 'python3', '-c', TRANSPORT],
                             input=json.dumps(payload).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            data = json.loads(result.stdout)
            return data['status'], base64.b64decode(data['body'], validate=True)
        except (subprocess.SubprocessError, ValueError, KeyError):
            raise RuntimeError('Asset transport failed; remote write outcome may be uncertain') from None
    return request


def persistent_probe(collector, existing):
    """Use the existing CD probe format so later PROD deployments can read it."""
    source = Path(__file__).with_name('asset_probe.py').read_text()
    program = ('import json; scope={"__name__":"asset_probe"}; exec(' + repr(source) + ',scope); '
               'base="http://asset-service:8080"; sample=' + repr(existing) + '; '
               'sample=sample if sample is not None else scope["prepare"](base); '
               'scope["verify"](base,sample); print(json.dumps(sample))')
    result = output(['docker', 'exec', collector, 'python3', '-c', program])
    from asset_probe import validate_manifest
    return validate_manifest(json.loads(result))


REFERENCES = """
SELECT content_reference FROM snippets WHERE content_reference IS NOT NULL
UNION SELECT f.derived_reference FROM formatted_snippets f JOIN snippets s
 ON f.snippet_id=s.id AND f.source_reference=s.content_reference
UNION SELECT content_reference FROM snippet_update_snapshots WHERE released_at IS NULL
UNION SELECT p.source_reference FROM parser_validation_snapshots p JOIN background_jobs j
 ON p.job_id=j.id WHERE j.finished_at IS NULL;
"""


def migrate(environment):
    os.umask(0o077)
    require(os.geteuid() == 0, 'Root is required on the VM')
    require(output(['hostname']).decode().strip() == 'vm-snippet-' + environment, 'Wrong VM')
    state = Path('/home/azureuser/.local/state/snippet-searcher') / environment
    with (state / 'deploy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not (state / 'pending.json').exists(), 'Reconcile the existing deployment first')
        release = json.loads((state / 'release.json').read_text())
        require(release.get('storage_provider', 'local') == 'local', 'Expected local source provider')
        require({'asset-service', 'azurite'} <= set(release.get('infrastructure', {})), 'Install Asset runtime first')
        prefix = 'snippet-searcher-' + environment + '_'
        snippets, ingress = prefix + 'snippets-service', prefix + 'nginx'
        spec = docker('service', 'inspect', snippets)[0]['Spec']
        env = dict(item.split('=', 1) for item in spec['TaskTemplate']['ContainerSpec'].get('Env', []))
        require(env.get('STORAGE_PROVIDER', 'local') == 'local', 'Runtime provider differs from source')
        require(env.get('STORAGE_ASSET_BASE_URL', 'http://asset-service:8080').rstrip('/') ==
                'http://asset-service:8080', 'Unexpected Asset destination')
        for service in [snippets, ingress, prefix + 'asset-service', prefix + 'azurite']:
            require(docker('service', 'inspect', service)[0]['Spec']['Mode']['Replicated']['Replicas'] == 1,
                    'Expected one replica: ' + service)
            wait(service, True)
        local = Path(env.get('STORAGE_LOCAL_DIRECTORY', '/var/lib/snippets/content'))
        mounts = [m for m in spec['TaskTemplate']['ContainerSpec'].get('Mounts', [])
                  if m['Type'] == 'volume' and Path(m['Target']) == local]
        require(len(mounts) == 1, 'Local content must be the root of a named volume')
        source = Path(docker('volume', 'inspect', mounts[0]['Source'])[0]['Mountpoint'])
        database = container(prefix + 'snippets-db')
        collector = container('snippet-observability-' + environment + '_collector')
        request = remote_request(collector, env.get('STORAGE_ASSET_CONTAINER', 'snippets'))
        identity = 'asset-cutover-' + uuid4().hex
        backup = Path('/var/backups/snippet-searcher') / environment / identity
        backup.mkdir(parents=True, mode=0o700)
        os.chmod(backup.parent.parent, 0o700)
        os.chmod(backup.parent, 0o700)
        (backup / 'release-before.json').write_text(json.dumps(release, indent=2))
        (backup / 'service-before.json').write_text(json.dumps(spec, indent=2))
        record = {'kind': 'storage-cutover', 'operation': identity, 'environment': environment,
                  'state': 'PREPARED', 'backup': str(backup), 'sourceVolume': mounts[0]['Source'],
                  'providerBefore': 'local', 'providerAfter': 'asset', 'sourceDeleted': False,
                  'startedAt': datetime.datetime.now(datetime.timezone.utc).isoformat()}
        journal = state / 'operations' / (identity + '.json')

        def phase(name, **extra):
            record.update(state=name, **extra)
            atomic(journal, record)
            print(json.dumps({'state': name, **extra}), flush=True)

        atomic(journal, record)
        atomic(state / 'pending.json', {'operation': identity})
        committed = False
        try:
            phase('PAUSING')
            scale(ingress, 0)
            wait(ingress, False)
            scale(snippets, 0)
            wait(snippets, False)
            references = output(['docker', 'exec', database, 'psql', '-X', '-U', 'snippets', '-d',
                                 'snippets', '-At', '-v', 'ON_ERROR_STOP=1', '-c', REFERENCES]).decode().splitlines()
            entries = inventory(source, references)
            require(all(item['bytes'] <= int(env.get('STORAGE_ASSET_MAX_CONTENT_BYTES', '1048576'))
                        for item in entries.values()), 'Existing content exceeds the Asset adapter limit')
            require(sum(v['bytes'] for v in entries.values()) * 2 + 16 * 1024 * 1024 <
                    os.statvfs(backup).f_bavail * os.statvfs(backup).f_frsize, 'Insufficient backup capacity')
            with (backup / 'snippets.dump').open('wb') as stream:
                command(['docker', 'exec', database, 'pg_dump', '-U', 'snippets', '-d', 'snippets', '-Fc'],
                        stdout=stream, stderr=subprocess.PIPE)
            with (backup / 'snippets.dump').open('rb') as stream:
                command(['docker', 'exec', '-i', database, 'pg_restore', '--list'], stdin=stream,
                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            with tarfile.open(backup / 'content.tar.gz', 'w:gz') as archive:
                for key in entries:
                    archive.add(source / key, arcname=key, recursive=False)
            with tarfile.open(backup / 'content.tar.gz', 'r:gz') as archive:
                for key, entry in entries.items():
                    require(hashlib.sha256(archive.extractfile(key).read()).hexdigest() == entry['sha256'],
                            'Content backup read-back failed')
            atomic(backup / 'inventory.json', entries)
            phase('BACKED_UP', objects=len(entries), requiredReferences=len(set(references)))
            copy_content(source, entries, request, lambda count: phase('COPYING', verifiedObjects=count))
            probe = persistent_probe(collector, release.get('asset', {}).get('probe'))
            phase('COPIED_AND_VERIFIED', verifiedObjects=len(entries))
            asset_env = {'STORAGE_PROVIDER': 'asset', 'STORAGE_ASSET_BASE_URL': 'http://asset-service:8080',
                         'STORAGE_ASSET_CONTAINER': env.get('STORAGE_ASSET_CONTAINER', 'snippets'),
                         'STORAGE_ASSET_CONNECT_TIMEOUT': env.get('STORAGE_ASSET_CONNECT_TIMEOUT', '2s'),
                         'STORAGE_ASSET_READ_TIMEOUT': env.get('STORAGE_ASSET_READ_TIMEOUT', '5s'),
                         'STORAGE_ASSET_MAX_CONTENT_BYTES': env.get('STORAGE_ASSET_MAX_CONTENT_BYTES', '1048576')}
            changes = [argument for key, value in asset_env.items() for argument in ('--env-add', key + '=' + value)]
            command(['docker', 'service', 'update', '--detach=true', *changes, snippets],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            current = json.loads((state / 'release.json').read_text())
            require(current == release, 'Release changed while deployment lock was held')
            candidate = copy.deepcopy(release)
            candidate['storage_provider'] = 'asset'
            candidate.setdefault('asset', {})['probe'] = probe
            for name in ('container', 'connect_timeout', 'read_timeout', 'max_content_bytes'):
                value = asset_env['STORAGE_ASSET_' + name.upper()]
                candidate['asset'][name] = int(value) if name == 'max_content_bytes' else value
            candidate['deployed_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            atomic(state / 'release.json', candidate)
            committed = True
            phase('PROVIDER_COMMITTED', imagesUnchanged=True)
            scale(snippets, 1)
            wait(snippets, True, timeout=240)
            final_env = dict(e.split('=', 1) for e in docker('service', 'inspect', snippets)[0]
                             ['Spec']['TaskTemplate']['ContainerSpec']['Env'])
            require(final_env.get('STORAGE_PROVIDER') == 'asset', 'Asset provider did not start')
            scale(ingress, 1)
            wait(ingress, True)
            phase('COMPLETED', completedAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
            atomic(state / 'history' / (identity + '.json'), candidate)
            atomic(backup / 'receipt.json', record)
            (state / 'pending.json').unlink()
        except BaseException:
            if not committed:
                phase('RESTORING_LOCAL_BEFORE_COMMIT')
                changed_keys = ['STORAGE_PROVIDER', 'STORAGE_ASSET_BASE_URL', 'STORAGE_ASSET_CONTAINER',
                                'STORAGE_ASSET_CONNECT_TIMEOUT', 'STORAGE_ASSET_READ_TIMEOUT',
                                'STORAGE_ASSET_MAX_CONTENT_BYTES']
                change = [argument for key in changed_keys for argument in
                          (('--env-add', key + '=' + env[key]) if key in env else ('--env-rm', key))]
                command(['docker', 'service', 'update', '--detach=true', *change, snippets],
                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                scale(snippets, 1)
                wait(snippets, True, timeout=240)
                scale(ingress, 1)
                wait(ingress, True)
                phase('FAILED_LOCAL_RESTORED')
                (state / 'pending.json').unlink()
            else:
                phase('FORWARD_RECOVERY_REQUIRED')
            raise RuntimeError('Migration incomplete; inspect its private journal and backup') from None


def recover(environment):
    """Recover an interrupted cutover without crossing back after an Asset commit."""
    os.umask(0o077)
    require(os.geteuid() == 0, 'Root is required on the VM')
    require(output(['hostname']).decode().strip() == 'vm-snippet-' + environment, 'Wrong VM')
    state = Path('/home/azureuser/.local/state/snippet-searcher') / environment
    with (state / 'deploy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pending = json.loads((state / 'pending.json').read_text())
        identity = pending['operation']
        require(identity.startswith('asset-cutover-') and canonical(str(UUID(identity[14:]))),
                'Not an Asset cutover operation')
        journal = state / 'operations' / (identity + '.json')
        record = json.loads(journal.read_text())
        require(record['kind'] == 'storage-cutover' and record['environment'] == environment,
                'Unexpected pending operation')
        release = json.loads((state / 'release.json').read_text())
        provider = release.get('storage_provider', 'local')
        require(provider in ('local', 'asset'), 'Unknown provider')
        prefix = 'snippet-searcher-' + environment + '_'
        snippets, ingress = prefix + 'snippets-service', prefix + 'nginx'
        scale(ingress, 0)
        wait(ingress, False)
        scale(snippets, 0)
        wait(snippets, False)
        command(['docker', 'service', 'update', '--detach=true', '--env-add',
                 'STORAGE_PROVIDER=' + provider, snippets], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if provider == 'asset':
            # The source may already be stale: never copy it over new remote writes.
            wait(prefix + 'asset-service', True)
            wait(prefix + 'azurite', True)
        scale(snippets, 1)
        wait(snippets, True, timeout=240)
        scale(ingress, 1)
        wait(ingress, True)
        record.update(state='RECOVERED_' + provider.upper(),
                      recoveredAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
        atomic(journal, record)
        atomic(Path(record['backup']) / 'receipt.json', record)
        (state / 'pending.json').unlink()
        print(json.dumps({'state': record['state'], 'provider': provider}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('environment', choices=('dev', 'prod'))
    parser.add_argument('--recover', action='store_true', help='Recover only the recorded pending cutover')
    args = parser.parse_args()
    (recover if args.recover else migrate)(args.environment)
