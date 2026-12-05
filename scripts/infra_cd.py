"""Authorize an Infra revision and transport its tracked files over verified SSH."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from ssh_deploy import connection_options
from core_resources import core_plan


WORKFLOW = 'ci.yml'
JOB = 'Deploy and verify infrastructure'
INPUTS = (
    '.github/workflows/ci.yml', 'nginx', 'redis', 'swarm', 'scripts',
    'auth0/development.public.json', 'auth0/production.public.json',
)
CORE_BASE = '8f8ff96fa01fd99620bee25816ce27df12a82d99'
CORE_FILES = ('swarm/stack.yaml', 'swarm/stack.redis.yaml')
# These definitions still have explicit operational procedures.
GUARDED = ('redis', *(
    'swarm/' + name for name in (
        'stack.apm.yaml', 'stack.asset.yaml', 'stack.background.yaml',
        'stack.ingress.yaml', 'stack.observability.yaml', 'stack.observability-redis.yaml',
        'stack.tls.yaml', 'stack.ui.yaml',
    )
))


def command(*args):
    return subprocess.check_output(args, text=True, timeout=90).strip()


def tree(revision, paths):
    return command('git', 'ls-tree', '-r', revision, '--', *paths)


def changed(previous, revision):
    return not previous or previous == '0' * 40 or tree(previous, INPUTS) != tree(revision, INPUTS)


def prepare_core(environment, revision):
    if tree(CORE_BASE, GUARDED) != tree(revision, GUARDED):
        raise ValueError('Un overlay protegido o un archivo de Redis requiere un procedimiento específico')
    with tempfile.TemporaryDirectory(prefix='infra-core-') as directory:
        target = Path(directory)
        (target / 'swarm').mkdir()
        settings = {**os.environ, 'DEPLOY_ENV': environment,
                    **{name: 'example.invalid/image:validation' for name in
                       ('SNIPPETS_IMAGE', 'PERMISSIONS_IMAGE', 'PRINTSCRIPT_IMAGE', 'POSTGRES_IMAGE')}}

        def render(source):
            for file in CORE_FILES:
                contents = subprocess.check_output(['git', 'show', f'{source}:{file}'], timeout=30)
                (target / file).write_bytes(contents)
            result = subprocess.check_output(['docker', 'compose', '--env-file', os.devnull,
                '-p', 'infra-core', '-f', CORE_FILES[0], '-f', CORE_FILES[1],
                'config', '--format', 'json'], cwd=target, env=settings, timeout=45)
            return json.loads(result)

        return core_plan(render(CORE_BASE), render(revision),
                         redis_limits_enabled=os.environ.get('INFRA_REDIS_LIMITS_ENABLED') == 'true')


def require_current(branch, revision):
    head = command('gh', 'api', f'repos/{os.environ["GITHUB_REPOSITORY"]}/branches/{branch}', '--jq', '.commit.sha')
    if head != revision:
        raise ValueError('La rama avanzó antes del despliegue')


def verified_in_dev(runs, identity, tree_for, jobs_for):
    for run in runs:
        if run['conclusion'] != 'success' or run['head_branch'] != 'dev':
            continue
        if run['event'] not in ('push', 'workflow_dispatch') or tree_for(run['head_sha']) != identity:
            continue
        if any(job['name'] == JOB and job['conclusion'] == 'success' for job in jobs_for(run)):
            return True
    return False


def require_dev(revision):
    base = f'repos/{os.environ["GITHUB_REPOSITORY"]}/actions'
    runs = json.loads(command('gh', 'api', f'{base}/workflows/{WORKFLOW}/runs?branch=dev&status=success&per_page=50'))['workflow_runs']

    def tree_for(sha):
        try:
            return tree(sha, INPUTS)
        except subprocess.CalledProcessError:
            return None

    def jobs_for(run):
        response = command('gh', 'api', f'{base}/runs/{run["id"]}/attempts/{run["run_attempt"]}/jobs?per_page=100')
        return json.loads(response)['jobs']

    if not verified_in_dev(runs, tree(revision, INPUTS), tree_for, jobs_for):
        raise ValueError('PROD requiere un deploy de Infra exitoso en DEV con los mismos archivos desplegables')


def require_promotion(revision):
    repository = os.environ['GITHUB_REPOSITORY']
    pulls = json.loads(command('gh', 'api', f'repos/{repository}/commits/{revision}/pulls'))
    if not any(pr.get('merged_at') and pr['merge_commit_sha'] == revision and pr['base']['ref'] == 'main'
               and pr['head']['ref'] == 'dev' and (pr['head'].get('repo') or {}).get('full_name') == repository
               for pr in pulls):
        raise ValueError('PROD requiere una PR mergeada de dev a main')


def deploy(environment, revision):
    branch = {'dev': 'dev', 'prod': 'main'}[environment]
    if not re.fullmatch('[a-f0-9]{40}', revision) or os.environ['GITHUB_REF_NAME'] != branch:
        raise ValueError('Rama o revision incorrecta para el ambiente')
    require_current(branch, revision)
    if environment == 'prod':
        require_promotion(revision)
        require_dev(revision)
    plan = prepare_core(environment, revision)
    with tempfile.TemporaryDirectory(prefix='infra-cd-') as directory:
        directory = Path(directory)
        ssh, scp, target = connection_options(os.environ['SSH_HOST'], os.environ['SSH_USER'], os.environ['SSH_PORT'], directory)
        archive = directory / 'infra.tar'
        subprocess.run(['git', 'archive', '--format=tar', '-o', str(archive), revision], check=True, timeout=60)
        remote = command(*ssh, target, 'umask 077; mktemp -d /tmp/snippet-infra.XXXXXXXXXX')
        if not re.fullmatch(r'/tmp/snippet-infra\.[a-zA-Z0-9]{10}', remote):
            raise ValueError('Directorio SSH inesperado')
        try:
            subprocess.run([*scp, str(archive), f'{target}:{remote}/infra.tar'], check=True, timeout=90)
            require_current(branch, revision)
            subprocess.run([*ssh, target, f'tar -xf {remote}/infra.tar -C {remote} && '
                            f'sudo -n python3 -B {remote}/scripts/deploy_infra.py {environment} {revision}'],
                           input=json.dumps({'token': os.environ['GH_TOKEN'], 'core': plan}),
                           text=True, check=True, timeout=4500)
        finally:
            subprocess.run([*ssh, target, f'rm -rf -- {remote}'], check=False, timeout=30)


if __name__ == '__main__':
    mode, first, second = sys.argv[1:]
    if mode == 'changed':
        print('true' if changed(first, second) else 'false')
    elif mode == 'check':
        prepare_core(first, second)
    elif mode == 'deploy':
        deploy(first, second)
    else:
        raise ValueError('Modo de CD inválido')
