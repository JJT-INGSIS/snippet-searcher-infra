"""Add only the two reviewed storage services to an existing single-node DEV stack.

Input is a JSON rendering of stack.asset.yaml containing only Asset and Azurite,
with the existing stack network marked external. Does not redeploy applications.
The regular CD installer remains available for complete infrastructure releases.
"""
import argparse
import copy
import datetime
import fcntl
import json
import os
import subprocess
from pathlib import Path
from uuid import uuid4

from asset_cutover import atomic, command, docker, output, require, wait


def validate(document):
    require(set(document) == {'version', 'services', 'volumes', 'networks'}, 'Unexpected runtime sections')
    require(set(document['services']) == {'asset-service', 'azurite'}, 'Only storage services may be installed')
    require(document['volumes'] == {'asset_blobs': {}}, 'Only the new storage volume may be declared')
    require(document['networks'] == {'default': {'external': True, 'name': 'snippet-searcher-dev_default'}},
            'Reuse the existing DEV network')
    expected = {
        'asset-service': 'ghcr.io/austral-ingsis/snippet-asset-service@sha256:eacad54bf95717c5483619ad1fe45a9b4a0012a37b451c37baf13e6f43200656',
        'azurite': 'mcr.microsoft.com/azure-storage/azurite:3.35.0@sha256:647c63a91102a9d8e8000aab803436e1fc85fbb285e7ce830a82ee5d6661cf37',
    }
    for name, service in document['services'].items():
        require(service['image'] == expected[name], 'Use the reviewed immutable image')
        require(not service.get('ports') and not service.get('secrets'), 'Keep storage internal without credentials')
        require(service.get('healthcheck', {}).get('test'), 'Healthcheck required')
        require(service.get('networks') == {'default': {}}, 'Unexpected storage network')
    azurite = document['services']['azurite']
    require(azurite['command'] == ['azurite-blob', '--blobHost', '0.0.0.0', '--location', '/data',
                                    '--skipApiVersionCheck'], 'Unexpected persistence location')
    require(azurite['volumes'] == [{'type': 'volume', 'source': 'asset_blobs', 'target': '/data',
                                   'volume': {}}], 'Unexpected storage mount')


def render_document():
    from validate_asset_config import render, validate_runtime
    from stack_release import validate_manifest
    root = Path(__file__).resolve().parent.parent
    template = json.loads((root / 'swarm/dev-release.json').read_text())
    rendered = render(['swarm/stack.yaml', 'swarm/stack.asset.yaml'], {**os.environ, **validate_manifest(template)})
    services = {name: service for name, service in rendered['services'].items()
                if name in ('asset-service', 'azurite')}
    validate_runtime(services)
    for service in services.values():
        for key in ('command', 'entrypoint'):
            if service.get(key) is None:
                service.pop(key, None)
        for name, config in service.get('networks', {}).items():
            if config is None:
                service['networks'][name] = {}
    document = {'version': '3.8', 'services': services, 'volumes': {'asset_blobs': {}},
                'networks': {'default': {'external': True, 'name': 'snippet-searcher-dev_default'}}}
    validate(document)
    return document


def install(path):
    os.umask(0o077)
    require(os.geteuid() == 0 and output(['hostname']).decode().strip() == 'vm-snippet-dev', 'DEV root only')
    document = json.loads(path.read_text())
    validate(document)
    state = Path('/home/azureuser/.local/state/snippet-searcher/dev')
    with (state / 'deploy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not (state / 'pending.json').exists(), 'Reconcile pending deployment first')
        release = json.loads((state / 'release.json').read_text())
        require(not {'asset-service', 'azurite'} & set(release.get('infrastructure', {})), 'Runtime already recorded')
        before = {item['Spec']['Name']: item['Spec'] for item in docker('service', 'inspect',
                  *output(['docker', 'service', 'ls', '-q']).decode().split())}
        backup = state / 'history' / ('before-asset-install-' + uuid4().hex + '.json')
        atomic(backup, release)
        node = output(['docker', 'node', 'ls', '-q']).decode().split()
        require(len(node) == 1, 'Single-node DEV required')
        command(['docker', 'node', 'update', '--label-add', 'asset_storage=true', node[0]],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        command(['docker', 'stack', 'config', '-c', str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        command(['docker', 'stack', 'deploy', '--resolve-image', 'never', '-c', str(path), 'snippet-searcher-dev'],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for name in ('asset-service', 'azurite'):
            wait('snippet-searcher-dev_' + name, True, timeout=240)
        for name, spec in before.items():
            require(docker('service', 'inspect', name)[0]['Spec'] == spec, 'An existing service changed')
        require(json.loads((state / 'release.json').read_text()) == release, 'Release changed while locked')
        candidate = copy.deepcopy(release)
        for name, service in document['services'].items():
            candidate.setdefault('infrastructure', {})[name] = {'image': service['image']}
        candidate['deployed_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        atomic(state / 'release.json', candidate)
        print(json.dumps({'state': 'ASSET_RUNTIME_INSTALLED', 'existingServicesUnchanged': True}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('document', type=Path, nargs='?')
    parser.add_argument('--render', action='store_true', help='Render the reviewed DEV storage-only document locally')
    args = parser.parse_args()
    if args.render:
        require(args.document is None, '--render does not install a document')
        print(json.dumps(render_document(), indent=2))
    else:
        require(args.document is not None, 'A reviewed runtime JSON document is required')
        install(args.document)
