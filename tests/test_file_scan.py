"""Looking through a deployment lists each directory once and refuses links."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from file_hashes import FileHashes, write_bundle
from pc_layout import RESOURCE_MANIFEST, checked_file, read_bindings
from worker import source_files


class Scan(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP'))
        self.root = Path(self.temp.name).resolve() / 'resources'
        for name in ('mod/a.png', 'mod/sub/b.skel', 'mod/preview.png', 'mod/readme.txt', 'mod/DISABLED_old/c.png', 'mod/.hidden/d.png', 'mod/logs/e.png', 'other/f.png'):
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(name.encode())
        manifest = lambda files: json.dumps({'schemaVersion': 1, 'resources': [{'file': file, 'target': Path(file).name, 'bundle': 'skinpack/x.ab'} for file in files]})
        (self.root / 'mod' / RESOURCE_MANIFEST).write_text(manifest(['a.png', 'sub/b.skel', 'preview.png']))
        (self.root / 'mod/DISABLED_old' / RESOURCE_MANIFEST).write_text(manifest(['c.png']))

    def tearDown(self):
        self.temp.cleanup()

    def test_files_and_bindings_are_found_without_a_question_per_file(self):
        files = source_files(self.root)
        self.assertEqual([file.relative_to(self.root).as_posix() for file in files], ['mod/a.png', 'mod/sub/b.skel', 'other/f.png'])
        expected = {self.root / 'mod/a.png', self.root / 'mod/sub/b.skel', self.root / 'mod/preview.png'}
        self.assertEqual(set(read_bindings(self.root)), expected)
        # With the listing at hand, only the bound file it left out is looked at on its own.
        asked = []
        real = os.lstat
        with patch('pc_layout.os.lstat', lambda path: asked.append(Path(path).name) or real(path)):
            self.assertEqual(set(read_bindings(self.root, known=set(files))), expected)
        self.assertEqual(asked, ['preview.png'])
        (self.root / 'mod/a.png').unlink()
        with self.assertRaisesRegex(ValueError, 'Missing or duplicate'):
            read_bindings(self.root, known=set(source_files(self.root)))

    def test_links_are_refused(self):
        outside = self.root.parent / 'outside'
        outside.mkdir()
        (outside / 'g.png').write_bytes(b'not ours')
        if subprocess.run(['cmd', '/c', 'mklink', '/J', str(self.root / 'mod/linked'), str(outside)], capture_output=True).returncode:
            self.skipTest('Junctions cannot be made here')
        with self.assertRaisesRegex(ValueError, 'Linked'):
            source_files(self.root)
        with self.assertRaisesRegex(ValueError, 'Linked'):
            checked_file(self.root, 'mod/linked/g.png')
        self.assertEqual(len(read_bindings(self.root)), 3, 'Nothing behind a link is read')

    def test_deployed_files_and_bindings_use_one_listing(self):
        scanned, manifests = [], []
        real = os.scandir
        with patch('os.scandir', lambda directory: scanned.append(Path(directory)) or real(directory)):
            files = source_files(self.root, manifests=manifests)
            bindings = read_bindings(self.root, known=set(files), manifests=manifests)
        self.assertEqual(manifests, [self.root / 'mod' / RESOURCE_MANIFEST])
        self.assertEqual(len(bindings), 3)
        self.assertEqual(len(scanned), len(set(scanned)))

    def test_a_file_is_read_again_only_after_something_was_done_to_it(self):
        store, file = str(self.root.parent / 'hashes.tsv'), self.root / 'mod/a.png'
        first = FileHashes(store)
        value = first.digest(file)
        if first.digest(file) != value or first.read != 1:
            self.skipTest('This volume has no change journal to remember files by')
        first.save(only_used=True)
        again = FileHashes(store)
        self.assertEqual((again.digest(file), again.read), (value, 0))
        # A renamed parent directory leaves the file as it was; a hard link, even one removed again, does not.
        (self.root / 'mod').rename(self.root / 'moved')
        file = self.root / 'moved/a.png'
        self.assertEqual((again.digest(file), again.read), (value, 0))
        os.link(file, self.root / 'moved/link.png')
        os.unlink(self.root / 'moved/link.png')
        self.assertEqual((again.digest(file), again.read), (value, 1))
        file.write_bytes(b'other')
        self.assertNotEqual(again.digest(file), value)

    def test_the_loader_only_inherits_measurements_from_this_build(self):
        original, store, cache = self.root / 'a.ab', str(self.root / 'hashes.tsv'), self.root / '.qaqr-verified.tsv'
        original.write_bytes(b'original')
        prior = FileHashes(store)
        value = prior.digest(original)
        if not prior.used:
            self.skipTest('This volume has no change journal to remember files by')
        prior.save(only_used=True)
        old = FileHashes(store)
        self.assertEqual((old.digest(original), old.read), (value, 0))
        old.share_verified(cache)
        self.assertFalse(cache.exists(), 'A hash loaded from the worker store does not prove a loader check')
        prior.share_verified(cache)
        checked = FileHashes()
        checked.learn(cache)
        self.assertEqual((checked.digest(original), checked.read), (value, 0))

    def test_a_different_file_cannot_inherit_the_writers_digest(self):
        temporary, target, other = (self.root / name for name in ('a.new', 'a.ab', 'other.ab'))
        other.write_bytes(b'edited')
        def swap():
            os.replace(temporary, target)
            target.rename(self.root / 'moved.ab')
            os.replace(other, target)
        stamp = write_bundle(temporary, b'bundle', swap)
        worker, cache = FileHashes(), self.root / '.qaqr-verified.tsv'
        worker.written(stamp, hashlib.sha256(b'bundle').hexdigest())
        worker.share_verified(cache)
        checked = FileHashes()
        checked.learn(cache)
        self.assertEqual((checked.digest(target), checked.read), (hashlib.sha256(b'edited').hexdigest(), 1))
        with patch('file_hashes._stamp', return_value=None):
            self.assertIsNone(write_bundle(temporary, b'next', lambda: os.replace(temporary, target)))
        self.assertEqual(target.read_bytes(), b'next')


if __name__ == '__main__':
    unittest.main()
