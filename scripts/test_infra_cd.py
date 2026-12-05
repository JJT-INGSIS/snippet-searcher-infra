import os
from copy import deepcopy
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import deploy_infra as runtime
import infra_cd as pipeline
import core_resources as core
from redis_runtime import DEFAULT_LIMITS


IMAGE = 'example/image@sha256:' + 'a' * 64


def document(*names):
    return runtime.validate_stack({'services': {name: {'image': IMAGE} for name in names}}, 'test')


class InfraCDTest(unittest.TestCase):
    def test_core_plan_accepts_redis_reservation_but_rejects_limit_and_mount_changes(self):
        source = {'services': {'redis': {'volumes': ['redis_data:/data'], 'deploy': {'resources': {
            'limits': {'memory': '384M', 'cpus': '0.5'}, 'reservations': {'memory': '64M'},
        }}}}}
        candidate = deepcopy(source)
        candidate['services']['redis']['deploy']['resources']['reservations']['memory'] = '80M'
        plan = core.core_plan(source, candidate)
        self.assertEqual(plan['desired']['redis']['Reservations']['MemoryBytes'], 80 * 1024**2)
        candidate['services']['redis']['deploy']['resources']['limits']['memory'] = '512M'
        with self.assertRaisesRegex(ValueError, 'límites de Redis'):
            core.core_plan(source, candidate)
        enabled = core.core_plan(source, candidate, redis_limits_enabled=True)
        self.assertEqual(enabled['desired']['redis']['Limits']['MemoryBytes'], 512 * 1024**2)
        candidate['services']['redis']['volumes'] = ['other:/data']
        with self.assertRaisesRegex(ValueError, 'excede el alcance'):
            core.core_plan(source, candidate)

    def test_core_resources_restore_after_verification_failure(self):
        plan = {'baseline': {'redis': {'Reservations': {'MemoryBytes': 64}, 'Limits': DEFAULT_LIMITS}},
                'desired': {'redis': {'Reservations': {'MemoryBytes': 80}, 'Limits': DEFAULT_LIMITS}}}
        release = {'infrastructure': {'redis': {}}}
        current = core.flatten(plan['baseline']['redis'])
        swarm = Mock(stack='stack')
        swarm.verify.side_effect = [RuntimeError('unhealthy'), None]

        def update(_, name, values):
            self.assertEqual(name, 'redis')
            current.update(values)

        with tempfile.TemporaryDirectory() as path, \
                patch.object(core, 'live_spec', side_effect=lambda *_: (dict(current), 'same-spec')), \
                patch.object(core, 'update_resources', side_effect=update) as apply:
            state = Path(path)
            with self.assertRaisesRegex(RuntimeError, 'unhealthy'):
                core.converge_resources(state, swarm, release, plan)
            self.assertEqual(apply.call_count, 2)
            self.assertEqual(current['--reserve-memory'], 64)
            self.assertFalse((state / 'core-resources-pending.json').exists())
            self.assertFalse((state / 'release.json').exists())

    def test_protected_container_settings_are_verified_after_resource_change(self):
        desired = core.flatten({'Reservations': {'MemoryBytes': 80}})
        with patch.object(core, 'live_spec', return_value=(desired, 'secret-or-config-changed')):
            with self.assertRaisesRegex(RuntimeError, 'configuración protegida'):
                core.require_spec(Mock(stack='stack'), 'redis', {'after': desired, 'protected': 'original'}, 'after')

    def test_only_matching_dev_deployment_job_counts_as_evidence(self):
        run = {'head_sha': 'sha', 'head_branch': 'dev', 'conclusion': 'success', 'event': 'push'}
        for conclusion in ('skipped', 'success'):
            jobs = [{'name': pipeline.JOB, 'conclusion': conclusion}]
            self.assertEqual(pipeline.verified_in_dev([run], 'same', lambda _: 'same', lambda _: jobs),
                             conclusion == 'success')
            self.assertFalse(pipeline.verified_in_dev([run], 'other', lambda _: 'same', lambda _: jobs))

    def test_stack_changes_do_not_accept_external_resources_or_mutable_images(self):
        for spec in ({'image': 'example/image:latest'}, {'image': IMAGE, 'volumes': ['database:/data']},
                     {'image': IMAGE, 'ports': ['443:443']}):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                runtime.validate_stack({'services': {'service': spec}}, 'test')

    def test_new_service_verifies_and_identical_document_is_not_redeployed(self):
        with tempfile.TemporaryDirectory() as path:
            state = Path(path)
            desired = {'stack': document('auxiliary')}
            with patch.object(runtime, 'actual_services', return_value={}), \
                    patch.object(runtime, 'apply') as apply, patch.object(runtime, 'verify') as verify:
                runtime.converge_stacks(state, desired)
                apply.assert_called_once_with('stack', desired['stack'])
                verify.assert_called_once_with('stack', desired['stack'])
                runtime.converge_stacks(state, desired)
                apply.assert_called_once()
            self.assertEqual(runtime.read_json(state / 'managed-infra.json'), desired)

    def test_failure_restores_previous_definition_and_keeps_failure(self):
        with tempfile.TemporaryDirectory() as path:
            state = Path(path)
            previous = {'stack': document('auxiliary')}
            target = {'stack': document('auxiliary', 'extra')}
            runtime.write_record(state / 'managed-infra.json', previous)
            with patch.object(runtime, 'apply'), patch.object(runtime, 'restore') as restore, \
                    patch.object(runtime, 'verify', side_effect=[None, RuntimeError('unhealthy')]):
                with self.assertRaisesRegex(RuntimeError, 'unhealthy'):
                    runtime.converge_stacks(state, target)
                restore.assert_called_once_with(previous, target)
            self.assertEqual(runtime.read_json(state / 'managed-infra.json'), previous)
            self.assertFalse((state / 'managed-infra-pending.json').exists())

    def test_documentation_does_not_trigger_deploy(self):
        with patch.object(pipeline, 'tree', return_value='same'):
            self.assertFalse(pipeline.changed('previous', 'new'))
        with patch.object(pipeline, 'tree', side_effect=['previous payload', 'current payload']):
            self.assertTrue(pipeline.changed('previous', 'new'))

    @unittest.skipUnless(os.getenv('TEST_INFRA_SWARM') == 'true', 'requires isolated Linux Swarm')
    def test_real_swarm_resource_update_keeps_config_and_secret(self):
        image = os.environ['INFRA_TEST_IMAGE']
        stack = 'snippet-core-ci'
        name = stack + '_redis'
        with tempfile.TemporaryDirectory() as path:
            def run(*args, stdin=None):
                subprocess.run(['docker', *args], input=stdin, text=True, check=True, timeout=60)

            try:
                run('config', 'create', stack, '-', stdin='configuration')
                run('secret', 'create', stack, '-', stdin='test-only')
                run('service', 'create', '--detach', '--name', name, '--reserve-memory', '64M',
                    '--limit-memory', '384M', '--limit-cpu', '0.5',
                    '--config', stack, '--secret', stack, '--entrypoint', 'sleep', image, '300')
                previous, protected = core.live_spec(stack, 'redis')
                self.assertEqual(previous['--reserve-memory'], 64 * 1024**2)
                plan = {'baseline': {'redis': {'Limits': DEFAULT_LIMITS, 'Reservations': {'MemoryBytes': 64 * 1024**2}}},
                        'desired': {'redis': {'Limits': DEFAULT_LIMITS, 'Reservations': {'MemoryBytes': 80 * 1024**2}}}}
                core.converge_resources(Path(path), Mock(stack=stack), {'infrastructure': {'redis': {}}}, plan)
                after, protected_after = core.live_spec(stack, 'redis')
                self.assertEqual(after['--reserve-memory'], 80 * 1024**2)
                self.assertEqual(protected, protected_after)
            finally:
                for resource, key in (('service', name), ('secret', stack), ('config', stack)):
                    subprocess.run(['docker', resource, 'rm', key], check=False, timeout=30)

    @unittest.skipUnless(os.getenv('TEST_INFRA_SWARM') == 'true', 'requires isolated Linux Swarm')
    def test_real_swarm_add_and_update(self):
        stack = 'snippet-infra-ci'
        # Use the already-pinned and publicly pulled project image.
        image = os.environ['INFRA_TEST_IMAGE']
        with tempfile.TemporaryDirectory() as path:
            state = Path(path)
            try:
                for names in (('first',), ('first', 'second')):
                    wanted = runtime.validate_stack(
                        {'services': {name: {'image': image, 'entrypoint': ['sleep', '300']} for name in names}},
                        'integration test',
                    )
                    runtime.converge_stacks(state, {stack: wanted})
                    self.assertEqual(runtime.actual_services(stack).keys(), set(names))
            finally:
                subprocess.run(['docker', 'stack', 'rm', stack], check=False, timeout=60)


if __name__ == '__main__':
    unittest.main()
