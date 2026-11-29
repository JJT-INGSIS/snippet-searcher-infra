import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import production_observability_runtime as runtime


class ProductionRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((runtime.REPO / 'observability/config.prod-local.example.json').read_text())

    def test_unknown_host_cannot_read_or_modify_docker(self):
        with patch.object(runtime.os, 'geteuid', return_value=0), \
                patch.object(runtime.socket, 'gethostname', return_value='vm-snippet-dev'), \
                patch.object(runtime, 'docker') as docker, self.assertRaises(ValueError):
            runtime.require_host()
        docker.assert_not_called()

    def test_changed_release_fails_before_any_grant_or_secret(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            (state / 'release.json').write_text('{}')
            with patch.object(runtime, 'STATE', state), patch.object(runtime, 'require_host'), \
                    patch.object(runtime, 'docker') as docker, self.assertRaises(ValueError):
                runtime.provision('0' * 64)
            docker.assert_not_called()

    def test_existing_private_state_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'release.json').write_text('{}')
            (root / 'staged').touch()
            digest = hashlib.sha256(b'{}').hexdigest()
            with patch.object(runtime, 'STATE', root), patch.object(runtime, 'RUNTIME', root), \
                    patch.object(runtime, 'PRIVATE', root), patch.object(runtime, 'require_host'), \
                    patch.object(runtime, 'docker') as docker, self.assertRaises(ValueError):
                runtime.provision(digest)
            docker.assert_not_called()

    def test_secret_collision_stops_before_creating_private_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'release.json').write_text('{}')
            (root / 'staged').touch()
            private = root / 'private'
            with patch.object(runtime, 'STATE', root), patch.object(runtime, 'RUNTIME', root), \
                    patch.object(runtime, 'PRIVATE', private), patch.object(runtime, 'require_host'), \
                    patch.object(runtime, 'docker', return_value='obs_snippets_db_password'), self.assertRaises(ValueError):
                runtime.provision(hashlib.sha256(b'{}').hexdigest())
            self.assertFalse(private.exists())

    def test_native_exit_zero_without_metrics_is_not_success(self):
        def docker(*args, **kwargs):
            return 'collector-id' if args[0] == 'ps' else json.dumps({'metrics': []})
        with patch.object(runtime, 'require_host'), patch.object(runtime, 'docker', side_effect=docker), \
                self.assertRaisesRegex(ValueError, 'no metrics'):
            runtime.verify(self.config)

    def test_storage_failure_is_not_replaced_with_a_healthy_sample(self):
        def docker(*args, **kwargs):
            if args[0] == 'ps':
                return 'collector-id'
            return json.dumps({'metrics': [{}]} if args[-1].endswith('-db') else {'up': 0})
        with patch.object(runtime, 'require_host'), patch.object(runtime, 'docker', side_effect=docker), \
                self.assertRaisesRegex(ValueError, 'Storage'):
            runtime.verify(self.config)

    def test_redis_config_contains_only_the_hash_and_read_only_acl(self):
        password = 'a' * 64
        script = runtime.redis_monitor_entrypoint(password)
        self.assertNotIn(password, script)
        self.assertIn('#' + hashlib.sha256(password.encode()).hexdigest() + ' -@all +info +ping', script)
        self.assertLess(script.index('user nri_monitor on #'), script.index('chown -R redis:redis'))
        with self.assertRaises(ValueError):
            runtime.redis_monitor_entrypoint('not-a-random-secret')

    def test_redis_upgrade_refuses_a_changed_release_before_mutating_services(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            (state / 'release.json').write_text('{}')
            with patch.object(runtime, 'STATE', state), patch.object(runtime, 'require_host', return_value={}), \
                    patch.object(runtime, 'docker') as docker, self.assertRaises(ValueError):
                runtime.enable_redis('0' * 64)
            docker.assert_not_called()

    def test_redis_upgrade_restores_collector_and_registered_config_on_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            private = root / 'private'
            private.mkdir()
            (private / 'provisioned').touch()
            (root / 'release.json').write_text(json.dumps(self.release_with_redis()))
            (root / 'config.json').write_text(json.dumps(self.config))
            for name in ('collector.stack.json', 'integrations.json', 'dispatch.sh'):
                (root / name).write_text('original')
            def docker_result(*args, **kwargs):
                if args[:2] == ('service', 'inspect'):
                    return json.dumps([{'Spec': {'TaskTemplate': {'ContainerSpec': {
                        'Configs': [{'ConfigName': 'snippet-searcher-prod_redis_entrypoint_v2'}]}}}}])
                return ''
            with patch.object(runtime, 'STATE', root), patch.object(runtime, 'RUNTIME', root), \
                    patch.object(runtime, 'PRIVATE', private), \
                    patch.object(runtime, 'require_host', return_value=self.release_with_redis()), \
                    patch.object(runtime, 'healthy_container', return_value='redis-id'), \
                    patch('redis_runtime.verify_effective'), patch.object(runtime, 'validate_manifest'), \
                    patch.object(runtime, 'wait_for_update'), patch.object(runtime, 'verify', side_effect=OSError('probe')), \
                    patch.object(runtime, 'docker', side_effect=docker_result) as docker, self.assertRaises(OSError):
                runtime.enable_redis(hashlib.sha256((root / 'release.json').read_bytes()).hexdigest())
            self.assertEqual(json.loads((root / 'config.json').read_text()), self.config)
            self.assertEqual((root / 'integrations.json').read_text(), 'original')
            self.assertEqual(json.loads((root / 'release.json').read_text()), self.release_with_redis())
            calls = [call.args for call in docker.call_args_list]
            updates = [args for args in calls if args[:2] == ('service', 'update')]
            self.assertEqual(len(updates), 2)
            self.assertEqual(updates[-1][updates[-1].index('--config-rm') + 1],
                             'snippet-searcher-prod_redis_entrypoint_v2')
            self.assertIn('source=snippet-searcher-prod_redis_entrypoint_v1,target=/etc/redis/entrypoint.sh,mode=0444',
                          updates[-1])
            self.assertTrue(all(args[-1] == 'snippet-searcher-prod_redis' for args in updates))

    def test_redis_update_failure_before_applying_config_does_not_restore_an_unattached_config(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            private = root / 'private'
            private.mkdir()
            (private / 'provisioned').touch()
            release = self.release_with_redis()
            (root / 'release.json').write_text(json.dumps(release))
            (root / 'config.json').write_text(json.dumps(self.config))
            for name in ('collector.stack.json', 'integrations.json', 'dispatch.sh'):
                (root / name).write_text('original')
            original_config = release['infrastructure']['redis']['configs']['redis_entrypoint']['name']
            failure = subprocess.CalledProcessError(1, ['docker', 'service', 'update'])
            def docker(*args, **kwargs):
                if args[:2] == ('service', 'update'):
                    raise failure
                if args[:2] == ('service', 'inspect'):
                    return json.dumps([{'Spec': {'TaskTemplate': {'ContainerSpec': {
                        'Configs': [{'ConfigName': original_config}]}}}}])
                return ''
            with patch.object(runtime, 'STATE', root), patch.object(runtime, 'RUNTIME', root), \
                    patch.object(runtime, 'PRIVATE', private), patch.object(runtime, 'require_host', return_value=release), \
                    patch.object(runtime, 'healthy_container', return_value='redis-id'), \
                    patch('redis_runtime.verify_effective'), patch.object(runtime, 'validate_manifest'), \
                    patch.object(runtime, 'wait_for_update') as wait, \
                    patch.object(runtime, 'docker', side_effect=docker) as command, \
                    self.assertRaises(subprocess.CalledProcessError) as error:
                runtime.enable_redis(hashlib.sha256((root / 'release.json').read_bytes()).hexdigest())
            self.assertIs(error.exception, failure)
            updates = [call.args for call in command.call_args_list if call.args[:2] == ('service', 'update')]
            self.assertEqual(len(updates), 1)
            wait.assert_not_called()
            self.assertEqual(json.loads((root / 'config.json').read_text()), self.config)
            self.assertEqual((root / 'integrations.json').read_text(), 'original')
            self.assertEqual(json.loads((root / 'release.json').read_text()), release)

    def release_with_redis(self):
        return {'infrastructure': {'redis': {'configs': {'redis_entrypoint': {
            'name': 'snippet-searcher-prod_redis_entrypoint_v1',
            'sha256': hashlib.sha256((runtime.REPO / 'redis/entrypoint.sh').read_bytes()).hexdigest()}}}}}

    def test_redis_upgrade_registers_the_config_and_keeps_the_password_out_of_it(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            private = root / 'private'
            private.mkdir()
            (private / 'provisioned').touch()
            release = self.release_with_redis()
            (root / 'release.json').write_text(json.dumps(release))
            (root / 'config.json').write_text(json.dumps(self.config))
            for name in ('collector.stack.json', 'integrations.json', 'dispatch.sh'):
                (root / name).write_text('original')
            with patch.object(runtime, 'STATE', root), patch.object(runtime, 'RUNTIME', root), \
                    patch.object(runtime, 'PRIVATE', private), patch.object(runtime, 'require_host', return_value=release), \
                    patch.object(runtime, 'healthy_container', return_value='redis-id'), \
                    patch('redis_runtime.verify_effective') as verify, patch.object(runtime, 'validate_manifest'), \
                    patch.object(runtime, 'wait_for_update'), patch.object(runtime, 'verify'), \
                    patch.object(runtime, 'docker', return_value='') as docker:
                runtime.enable_redis(hashlib.sha256((root / 'release.json').read_bytes()).hexdigest())
            updated = json.loads((root / 'release.json').read_text())
            config = updated['infrastructure']['redis']['configs']['redis_entrypoint']
            self.assertEqual(config['name'], 'snippet-searcher-prod_redis_entrypoint_v2')
            secret = next(call for call in docker.call_args_list if call.args[:2] == ('secret', 'create'))
            script = next(call for call in docker.call_args_list if call.args[:2] == ('config', 'create')).kwargs['data']
            self.assertNotIn(secret.kwargs['data'], script)
            self.assertEqual(config['sha256'], hashlib.sha256(script.encode()).hexdigest())
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(verify.call_args.args[0], updated)

    def test_repeating_redis_activation_verifies_without_rotating_or_updating(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'provisioned').touch()
            (root / 'release.json').write_text('{}')
            config = {**self.config, 'redis': {'service': 'redis'}, 'version': 'prod-redis-monitor-v1'}
            (root / 'config.json').write_text(json.dumps(config))
            with patch.object(runtime, 'STATE', root), patch.object(runtime, 'RUNTIME', root), \
                    patch.object(runtime, 'PRIVATE', root), patch.object(runtime, 'require_host', return_value=self.release_with_redis()), \
                    patch('redis_runtime.verify_effective'), patch.object(runtime, 'verify') as verify, \
                    patch.object(runtime, 'docker') as docker:
                runtime.enable_redis(hashlib.sha256(b'{}').hexdigest())
            verify.assert_called_once_with(config)
            docker.assert_not_called()

    def test_provision_uses_stdin_and_does_not_update_application_services(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'release.json').write_text('{}')
            (root / 'staged').touch()
            calls = []
            def docker(*args, **kwargs):
                calls.append((args, kwargs))
                return ''
            with patch.object(runtime, 'STATE', root), patch.object(runtime, 'RUNTIME', root), \
                    patch.object(runtime, 'PRIVATE', root / 'private'), patch.object(runtime, 'require_host'), \
                    patch.object(runtime, 'healthy_container', side_effect=lambda s: s), \
                    patch.object(runtime, 'docker', side_effect=docker), patch.object(runtime, 'query', return_value=''), \
                    patch('builtins.print'):
                runtime.provision(hashlib.sha256(b'{}').hexdigest())
            self.assertFalse(any(args[:2] == ('service', 'update') for args, _ in calls))
            for args, kwargs in calls:
                if args[:2] == ('secret', 'create'):
                    self.assertEqual(args[-1], '-')
                    self.assertEqual(len(kwargs['data']), 64)
                    self.assertNotIn(kwargs['data'], args)
            self.assertEqual(len([1 for args, _ in calls if args[:2] == ('secret', 'create')]), 2)
            self.assertEqual((root / 'private/provisioned').stat().st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
