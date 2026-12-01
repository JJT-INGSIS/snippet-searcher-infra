import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import asset_cutover as cutover


class AssetCutoverTests(unittest.TestCase):
    def test_copy_preserves_references_unicode_empty_and_retries_without_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            originals = {str(uuid4()): raw for raw in (b'', '¡Hola 🌎!\r\n'.encode(), b'  \n',
                                                     b'{"format":"snippet-content-v1","code":"raw"}')}
            for key, raw in originals.items():
                (source / key).write_bytes(raw)
            entries = cutover.inventory(source, list(originals))
            objects, writes = {}, []

            def request(method, key, body=None):
                if method == 'PUT':
                    writes.append(key)
                    objects[key] = body
                    return 201, b''
                return (200, objects[key]) if key in objects else (404, b'')

            cutover.copy_content(source, entries, request)
            cutover.copy_content(source, entries, request)
            self.assertEqual(len(writes), len(originals))
            self.assertEqual({key: cutover.decode(value) for key, value in objects.items()}, originals)
            self.assertEqual({key: (source / key).read_bytes() for key in originals}, originals)

    def test_missing_required_reference_or_symlink_aborts_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            key = str(uuid4())
            with self.assertRaisesRegex(RuntimeError, 'missing'):
                cutover.inventory(source, [key])
            (source / key).symlink_to('/etc/hosts')
            with self.assertRaisesRegex(RuntimeError, 'Unsafe'):
                cutover.inventory(source, [])

    def test_collision_never_overwrites_and_unconfirmed_write_is_not_retried(self):
        for response in ((200, cutover.envelope(b'other code')), (404, b'')):
            with self.subTest(response=response), tempfile.TemporaryDirectory() as directory:
                source = Path(directory)
                key = str(uuid4())
                (source / key).write_bytes(b'original')
                entries = cutover.inventory(source, [key])
                writes = []

                def request(method, reference, body=None):
                    if method == 'PUT':
                        writes.append(reference)
                        return 500, b''
                    return response

                with self.assertRaises(RuntimeError):
                    cutover.copy_content(source, entries, request)
                self.assertEqual(len(writes), 0 if response[0] == 200 else 1)
                self.assertEqual((source / key).read_bytes(), b'original')

    def test_read_back_must_equal_original(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            key = str(uuid4())
            (source / key).write_bytes(b'original')
            responses = iter(((404, b''), (201, b''), (200, cutover.envelope(b'corrupt'))))
            with self.assertRaisesRegex(RuntimeError, 'differs'):
                cutover.copy_content(source, cutover.inventory(source, [key]), lambda *args: next(responses))
