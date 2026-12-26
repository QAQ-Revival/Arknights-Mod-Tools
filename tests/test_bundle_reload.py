"""A scoped disable must not parse or rebuild unrelated Unity packages."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from bundle_builder import build_bundles, digest, input_fingerprint, input_fingerprints
from pc_layout import _bundle_index
from file_hashes import FileHashes
from worker import normalized


# One text object per package stands in for Unity serialization.
class FakeData:
    def __init__(self, store):
        self.store, self.m_Script = store, store['script']
    def save(self):
        self.store['script'] = self.m_Script


class FakeObject:
    def __init__(self, store):
        self.store, self.path_id = store, 1
        self.type, self.assets_file = SimpleNamespace(name='TextAsset'), SimpleNamespace(name='assets')
    def read(self):
        return FakeData(self.store)
    def get_raw_data(self):
        return self.store['script'].encode()


class FakeEnv:
    def __init__(self, store):
        self.store, self.objects, self.assets = store, [FakeObject(store)], [SimpleNamespace(target_platform=19)]
        self.files = {'root': self}
    def save(self, packer):
        return json.dumps(self.store).encode()


def spine_library(root, names):
    """A game and a library with one bound skeleton per bundle, and what reads the bundles:
    names put in `broken` cannot be built, and every bundle built is noted in `rebuilt`."""
    game = root / 'game/Arknights.exe'
    game.parent.mkdir()
    game.write_bytes(b'never executed')
    originals = game.parent / 'Arknights_Data/StreamingAssets/AB/Windows/skinpack'
    originals.mkdir(parents=True)
    source = root / 'resources'
    source.mkdir(); (root / 'work').mkdir()
    for name in names:
        (originals / (name + '.ab')).write_bytes(b'original ' + name.encode())
        (source / (name + '.skel')).write_bytes(b'skeleton ' + name.encode())
    (source / '.qaqr-resources.json').write_text(json.dumps({'schemaVersion': 1, 'resources': [
        {'file': name + '.skel', 'target': name + '.skel', 'bundle': f'skinpack/{name}.ab'} for name in names]}))
    broken, rebuilt = set(), []
    def records(file, return_env=False):
        env = FakeEnv({'script': ''})
        result = ([{'target': file.stem + '.skel', 'kind': 'spine', 'object': env.objects[0]}], [], [13 if file.name in broken else 19])
        if return_env:
            rebuilt.append(file.name)
        return (*result, env) if return_env else result
    return game, source, records, broken, rebuilt


class ScopedReload(unittest.TestCase):
    def test_import_probe_reads_managed_bindings_without_writing(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game, source, records, _, _ = spine_library(root, ('a',))
            (source / '.qaqr-resources.json').unlink()
            row = {'file': 'a.skel', 'target': 'a.skel', 'bundle': 'skinpack/retired.ab'}
            request = dict(source=str(source), gamePath=str(game), dryRun=True, probeBindings={'bindings': [row]})
            with patch('bundle_builder.bundle_records', records):
                gone = build_bundles(request)
                self.assertTrue(gone['probeBindingsRead'])
                self.assertEqual(gone['skippedMods'][0]['missing'], ['a.skel'])
                row['bundle'] = 'skinpack/a.ab'
                self.assertFalse(build_bundles(request)['skippedMods'])
                self.assertEqual([file.name for file in source.iterdir()], ['a.skel'])

    def test_renamed_deployments_keep_bundles_and_refresh_ownership_with_loose_files(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game, source, records, _, rebuilt = spine_library(root, ('a', 'char_002_amiya'))
            bound = source / 'old_id'
            bound.mkdir()
            (source / 'a.skel').rename(bound / 'a.skel')
            manifest = '.qaqr-resources.json'
            (source / manifest).unlink()
            (bound / manifest).write_text(json.dumps({'schemaVersion': 1, 'resources': [
                {'file': 'a.skel', 'target': 'a.skel', 'bundle': 'skinpack/a.ab'}]}))
            loose = source / 'loose'
            loose.mkdir()
            (source / 'char_002_amiya.skel').rename(loose / 'char_002_amiya.skel')
            output = root / 'work/PC-Bundles'
            request = {'source': str(source), 'gamePath': str(game), 'output': str(output)}
            with patch('bundle_builder.bundle_records', records), patch('bundle_builder.UnityPy.load', lambda data: FakeEnv(json.loads(data))):
                initial = build_bundles(request)
                self.assertEqual(initial['rebuildReasons'], {'noEntry': 2})
                stats = initial['buildStats']
                self.assertEqual(stats['objects'], {'TextAsset': 2})
                self.assertEqual(stats['enhancedTextures'], 0)
                self.assertEqual(stats['originalBytes'], len(b'original aoriginal char_002_amiya'))
                self.assertEqual(stats['outputBytes'], sum((output / b['replacement']).stat().st_size for b in initial['bundles']))
                self.assertTrue(all('_stats' not in b for b in initial['bundles']))
                (output / 'bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': initial['bundles']}))
                (output / 'bundle-index.partial.jsonl').unlink()
                rebuilt.clear()
                bound.rename(source / 'new_id')
                loose.rename(source / 'other_id')
                result = build_bundles(request)
                self.assertEqual((result['reusedBundleCount'], result['rebuildReasons'], rebuilt), (2, {}, []))
                self.assertEqual(result['buildStats'], dict(originalBytes=0, outputBytes=0, enhancedTextures=0, objects={}))
                self.assertEqual(sorted(entry['inputs'] for entry in result['bundles']),
                                 [['new_id/a.skel'], ['other_id/char_002_amiya.skel']])
                (source / 'new_id/a.skel').write_bytes(b'edited')
                edited = build_bundles(request)
                self.assertEqual((edited['rebuildReasons'], rebuilt), ({'inputsChanged': 1}, ['a.ab']))

    def test_splitting_a_mod_reuses_the_same_inputs_but_changes_reload_ownership(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game, source, records, _, rebuilt = spine_library(root, ('a', 'b'))
            output = root / 'out'
            original = source / 'both'
            original.mkdir()
            manifest = '.qaqr-resources.json'
            for name in ('a.skel', 'b.skel', manifest):
                (source / name).rename(original / name)
            request = {'gamePath': str(game), 'source': str(source), 'output': str(output)}
            with patch('bundle_builder.bundle_records', records), patch('bundle_builder.UnityPy.load', lambda data: FakeEnv(json.loads(data))):
                initial = build_bundles(request)
                self.assertEqual(initial['bundleCount'], 2)
                (output / 'bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': initial['bundles']}))
                for entry in json.loads((original / manifest).read_text())['resources']:
                    target = source / Path(entry['file']).stem
                    target.mkdir()
                    (original / entry['file']).rename(target / entry['file'])
                    (target / manifest).write_text(json.dumps({'schemaVersion': 1, 'resources': [entry]}))
                (original / manifest).unlink()
                rebuilt.clear()
                split = build_bundles(request)
                self.assertEqual((split['reusedBundleCount'], rebuilt), (2, []))
                self.assertEqual(sorted(b['inputs'] for b in split['bundles']), [['a/a.skel'], ['b/b.skel']])
                (source / 'b/b.skel').write_bytes(b'new model')
                changed = build_bundles(request)
                self.assertEqual((changed['reusedBundleCount'], rebuilt), (1, ['b.ab']))

    def test_a_package_cut_into_parts_keeps_its_bundle_whatever_order_the_parts_have(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            source = Path(directory)
            def items(names, keys=None):
                rows = []
                for name in names:
                    file = source / name
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_text(file.name)
                    rows.append({'file': file, 'key': (keys or {}).get(file.name, file.name)})
                return rows
            package = items(['old/r/a.png', 'old/r/b.png', 'old/r/c.png'])
            entry = {'inputs': ['old/r/a.png', 'old/r/b.png', 'old/r/c.png'], 'inputFingerprint': input_fingerprint(package, source, digest, set())}
            parts = items(['1/r/c.png', '2/r/a.png', '3/r/b.png'])
            self.assertIn(entry['inputFingerprint'], input_fingerprints(parts, source, digest, set(), [(entry, None)]))
            # The bundle can have been made of two packages, each with a part, in the order of their names.
            two = items(['old/r/c.png', 'more/r/a.png', 'more/r/b.png'])
            both = {'inputs': ['more/r/a.png', 'more/r/b.png', 'old/r/c.png'], 'inputFingerprint': input_fingerprint(two, source, digest, set())}
            self.assertIn(both['inputFingerprint'], input_fingerprints(items(['1/r/b.png', '2/r/c.png', '3/r/a.png']), source, digest, set(), [(both, None)]))
            (source / '2/r/a.png').write_text('changed')
            self.assertNotIn(entry['inputFingerprint'], input_fingerprints(parts, source, digest, set(), [(entry, None)]))
            # Two files for one object are laid over each other in their order: it has to be the same.
            same = {'a.png': 'x', 'b.png': 'x'}
            entry['inputFingerprint'] = input_fingerprint(items(['old/r/a.png', 'old/r/b.png', 'old/r/c.png'], same), source, digest, set())
            self.assertNotIn(entry['inputFingerprint'], input_fingerprints(items(['1/r/b.png', '2/r/a.png', '3/r/c.png'], same), source, digest, set(), [(entry, None)]))

    def test_disabled_mod_removes_only_its_bundle(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game = root / 'game' / 'Arknights.exe'
            game.parent.mkdir()
            game.write_bytes(b'never executed')
            bundles = game.parent / 'Arknights_Data/StreamingAssets/AB/Windows/skinpack'
            bundles.mkdir(parents=True)
            for name in ('a.ab', 'b.ab'):
                (bundles / name).write_bytes(b'original')
            source, scope = root / 'enabled', root / 'disabled'
            for folder, name, bundle in ((source, 'b.png', 'skinpack/b.ab'), (scope, 'a.png', 'skinpack/a.ab')):
                folder.mkdir()
                (folder / name).write_bytes(b'pixels')
                (folder / '.qaqr-resources.json').write_text(json.dumps({'schemaVersion': 1, 'resources': [{'file': name, 'target': name, 'bundle': bundle}]}))
            read = []
            def records(file, return_env=False):
                read.append(file.name)
                self.assertEqual(file.name, 'a.ab', 'An unrelated bundle was parsed')
                result = ([{'target': 'a.png'}], [], [19])
                return (*result, None) if return_env else result
            try:
                with patch('bundle_builder.bundle_records', records):
                    output = root / 'patch'
                    result = build_bundles({'source': str(source), 'scopeSource': str(scope), 'gamePath': str(game), 'output': str(output), 'affectedBundles': ['skinpack/a.ab']})
                self.assertEqual(result['bundles'], [])
                self.assertEqual([item['logical'] for item in result['removedBundles']], ['skinpack/a.ab'])
                self.assertTrue((output / 'manifest.tsv').read_text().startswith('QAQR-ARKNIGHTS-PATCH\t1\n'))
                self.assertNotIn('b.ab', (output / 'manifest.tsv').read_text())
                self.assertEqual((bundles / 'b.ab').read_bytes(), b'original')
                self.assertEqual(read, [], 'Bound removals should not parse Unity packages')
            finally:
                _bundle_index.cache_clear()


    def test_one_patch_covers_several_disabled_mods(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game = root / 'game' / 'Arknights.exe'
            game.parent.mkdir()
            game.write_bytes(b'never executed')
            bundles = game.parent / 'Arknights_Data/StreamingAssets/AB/Windows/skinpack'
            bundles.mkdir(parents=True)
            for name in ('a.ab', 'b.ab', 'c.ab'):
                (bundles / name).write_bytes(b'original')
            source, first, second = root / 'enabled', root / 'first', root / 'second'
            for folder, name, bundle in ((source, 'b.png', 'skinpack/b.ab'), (first, 'a.png', 'skinpack/a.ab'), (second, 'c.png', 'skinpack/c.ab')):
                folder.mkdir()
                (folder / name).write_bytes(b'pixels')
                (folder / '.qaqr-resources.json').write_text(json.dumps({'schemaVersion': 1, 'resources': [{'file': name, 'target': name, 'bundle': bundle}]}))
            read = []
            def records(file, return_env=False):
                read.append(file.name)
                self.assertIn(file.name, ('a.ab', 'c.ab'), 'An unrelated bundle was parsed')
                result = ([{'target': file.stem + '.png'}], [], [19])
                return (*result, None) if return_env else result
            try:
                with patch('bundle_builder.bundle_records', records):
                    output = root / 'patch'
                    result = build_bundles({'source': str(source), 'scopeSources': [str(first), str(second)], 'gamePath': str(game), 'output': str(output), 'affectedBundles': ['skinpack/a.ab', 'skinpack/c.ab']})
                self.assertEqual(result['bundles'], [])
                self.assertEqual(sorted(item['logical'] for item in result['removedBundles']), ['skinpack/a.ab', 'skinpack/c.ab'])
                manifest = (output / 'manifest.tsv').read_text()
                self.assertTrue(manifest.startswith('QAQR-ARKNIGHTS-PATCH\t1\n'))
                self.assertNotIn('b.ab', manifest)
                self.assertEqual(read, [], 'Bound removals should not parse Unity packages')
                with self.assertRaises(ValueError):
                    build_bundles({'source': str(source), 'scopeSources': [], 'gamePath': str(game), 'output': str(root / 'empty')})
            finally:
                _bundle_index.cache_clear()

    def test_reuses_verified_bundle_without_parsing_and_rebuilds_changed_content(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game = root / 'game/Arknights.exe'
            game.parent.mkdir()
            game.write_bytes(b'never executed')
            original = game.parent / 'Arknights_Data/StreamingAssets/AB/Windows/skinpack/a.ab'
            original.parent.mkdir(parents=True)
            original.write_bytes(b'original')
            source, cache = root / 'resources', root / 'cache'
            source.mkdir()
            resource = source / 'a.png'
            resource.write_bytes(b'pixels')
            (source / '.qaqr-resources.json').write_text(json.dumps({'schemaVersion': 1, 'resources': [
                {'file': 'a.png', 'target': 'a.png', 'bundle': 'skinpack/a.ab'}]}))
            replacement = cache / 'bundles/skinpack/a.ab'
            replacement.parent.mkdir(parents=True)
            replacement.write_bytes(b'previously generated fixture')
            entry = {'logical': 'skinpack/a.ab', 'source': original.relative_to(game.parent).as_posix(),
                'replacement': 'bundles/skinpack/a.ab', 'sourceSha256': digest(original), 'replacementSha256': digest(replacement),
                'inputs': ['a.png'], 'resources': ['a.png'],
                'inputFingerprint': input_fingerprint([{'file': resource, 'key': 'a.png'}], source, digest, set())}
            (cache / 'bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': [entry]}))
            request = {'source': str(source), 'gamePath': str(game), 'cacheDirectory': str(cache)}
            with patch('bundle_builder.bundle_records', side_effect=AssertionError('rebuild required')):
                result = build_bundles({**request, 'output': str(root / 'reused')})
                self.assertEqual(result['reusedBundleCount'], 1)
                self.assertEqual((root / 'reused/bundles/skinpack/a.ab').read_bytes(), replacement.read_bytes())
                for file, label in ((resource, 'input'), (original, 'game'), (replacement, 'cache')):
                    before = file.read_bytes()
                    file.write_bytes(b'changed')
                    with self.assertRaisesRegex(AssertionError, 'rebuild required'):
                        build_bundles({**request, 'output': str(root / ('rebuild-' + label))})
                    file.write_bytes(before)

    def cached_library(self, root, names):
        """A game, a bound resource per name, and a finished build that already holds each bundle."""
        game = root / 'game/Arknights.exe'
        game.parent.mkdir()
        game.write_bytes(b'never executed')
        originals = game.parent / 'Arknights_Data/StreamingAssets/AB/Windows/skinpack'
        originals.mkdir(parents=True)
        source, cache = root / 'resources', root / 'cache'
        source.mkdir()
        entries = {}
        for name in names:
            (originals / (name + '.ab')).write_bytes(b'original ' + name.encode())
            (source / (name + '.png')).write_bytes(b'pixels ' + name.encode())
            replacement = cache / 'bundles/skinpack' / (name + '.ab')
            replacement.parent.mkdir(parents=True, exist_ok=True)
            replacement.write_bytes(b'generated ' + name.encode())
            entries[name] = {'logical': f'skinpack/{name}.ab', 'source': f'Arknights_Data/StreamingAssets/AB/Windows/skinpack/{name}.ab',
                'replacement': f'bundles/skinpack/{name}.ab', 'sourceSha256': digest(originals / (name + '.ab')), 'replacementSha256': digest(replacement),
                'inputs': [name + '.png'], 'resources': [name + '.png']}
        (source / '.qaqr-resources.json').write_text(json.dumps({'schemaVersion': 1, 'resources': [
            {'file': name + '.png', 'target': name + '.png', 'bundle': f'skinpack/{name}.ab'} for name in names]}))
        return game, source, cache, entries

    def test_conflict_approval_rebuilds_only_the_bundle_it_concerns(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game, source, cache, entries = self.cached_library(root, ('a', 'b'))
            item = lambda name: [{'file': source / (name + '.png'), 'key': name + '.png'}]
            unrelated = {(('x.png', '0' * 64), ('y.png', '1' * 64))}
            half = (('a.png', digest(source / 'a.png')), ('z.png', 'f' * 64))
            # a was built before approvals existed; b by a build that counted every approval for every bundle.
            entries['a']['inputFingerprint'] = input_fingerprints(item('a'), source, digest, set())[0]
            entries['b']['inputFingerprint'] = input_fingerprints(item('b'), source, digest, unrelated)[1]
            self.assertNotEqual(entries['b']['inputFingerprint'], input_fingerprints(item('b'), source, digest, unrelated)[0])
            (cache / 'bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': list(entries.values())}))
            marker = lambda pairs: (source / '.qaqr-m4a.json').write_text(json.dumps({'owner': 'qaqr-arknights-v1', 'modOrder': [],
                'approvedResourcePairs': [[{'file': file, 'sha256': sha} for file, sha in files] for files in pairs]}))
            request = {'source': str(source), 'gamePath': str(game)}
            try:
                with patch('bundle_builder.bundle_records', side_effect=AssertionError('rebuild required')):
                    marker(unrelated)
                    result = build_bundles({**request, 'cacheDirectory': str(cache), 'output': str(root / 'migrated')})
                    self.assertEqual(result['reusedBundleCount'], 2)
                    stored = {entry['logical']: entry['inputFingerprint'] for entry in result['bundles']}
                    self.assertEqual(stored['skinpack/b.ab'], input_fingerprints(item('b'), source, digest, unrelated)[0], 'A reused bundle takes the current fingerprint')
                    (root / 'migrated/bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': result['bundles']}))
                    # Another approval, with only one of its files among a bundle's inputs, changes nothing.
                    marker(unrelated | {half})
                    self.assertEqual(build_bundles({**request, 'cacheDirectory': str(root / 'migrated'), 'output': str(root / 'half')})['reusedBundleCount'], 2)
                (source / 'other.png').write_bytes(b'second edit of a')
                both = [*item('a'), {'file': source / 'other.png', 'key': 'a.png'}]
                concerned = {(('a.png', digest(source / 'a.png')), ('other.png', digest(source / 'other.png')))}
                self.assertNotEqual(input_fingerprints(both, source, digest, concerned)[0], input_fingerprints(both, source, digest, set())[0])
                self.assertEqual(input_fingerprints(item('b'), source, digest, concerned)[0], input_fingerprints(item('b'), source, digest, set())[0])
            finally:
                _bundle_index.cache_clear()

    def test_resource_without_binding_keeps_unchanged_bundles(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game, source, cache, entries = self.cached_library(root, ('a', 'char_002_amiya'))
            # The second resource loses its binding, as a loose Mod without a manifest has none.
            (source / '.qaqr-resources.json').write_text(json.dumps({'schemaVersion': 1, 'resources': [{'file': 'a.png', 'target': 'a.png', 'bundle': 'skinpack/a.ab'}]}))
            for name in ('a', 'char_002_amiya'):
                entries[name]['inputFingerprint'] = input_fingerprint([{'file': source / (name + '.png'), 'key': normalized(name + '.png')}], source, digest, set())
            (cache / 'bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': list(entries.values())}))
            read = []
            def records(file, return_env=False):
                if return_env:
                    raise AssertionError('rebuild required: ' + file.name)
                read.append(file.name)
                return ([{'target': file.stem + '.png'}], [], [19])
            request = {'source': str(source), 'gamePath': str(game), 'cacheDirectory': str(cache)}
            try:
                with patch('bundle_builder.bundle_records', records):
                    result = build_bundles({**request, 'output': str(root / 'reused')})
                    self.assertEqual(result['reusedBundleCount'], 2)
                    self.assertEqual(sorted(read), ['a.ab', 'char_002_amiya.ab'], 'Unbound resources are matched by reading the bundles')
                    read.clear()
                    indexed = {**request, 'output': str(root / 'reused')}
                    (root / 'reused/bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': result['bundles']}))
                    self.assertEqual(build_bundles(indexed)['reusedBundleCount'], 2)
                    self.assertEqual(read, [], 'A loose resource must not cause another parse of unchanged originals')
                    previous = (root / 'reused/bundle-targets.json').read_bytes()
                    original = game.parent / entries['a']['source']
                    original.write_bytes(b'new game version')
                    check = build_bundles({**request, 'cacheDirectory': str(root / 'reused'), 'dryRun': True})
                    self.assertEqual((read, check['bundleCount']), (['a.ab'], 2))
                    self.assertEqual((root / 'reused/bundle-targets.json').read_bytes(), previous, 'A dry run never saves a new index')
                    # The changed original now also has the loose file's target.
                    with patch('bundle_builder.bundle_records', return_value=([{'target': 'a.png'}, {'target': 'char_002_amiya.png'}], [], [19])):
                        with self.assertRaisesRegex(ValueError, 'Specify a bundle'):
                            build_bundles(indexed)
                    original.write_bytes(b'original a')
                    (source / 'char_002_amiya.png').write_bytes(b'edited')
                    with self.assertRaisesRegex(AssertionError, 'rebuild required: char_002_amiya.ab'):
                        build_bundles({**request, 'output': str(root / 'edited')})
            finally:
                _bundle_index.cache_clear()

    def test_stopped_build_is_continued_in_its_directory(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game, source, records, broken, rebuilt = spine_library(root, ('a', 'b'))
            output = root / 'work/PC-Bundles'
            request = {'source': str(source), 'gamePath': str(game), 'output': str(output)}
            partial = output / 'bundle-index.partial.jsonl'
            try:
                with patch('bundle_builder.bundle_records', records), patch('bundle_builder.UnityPy.load', lambda data: FakeEnv(json.loads(data))):
                    broken.add('b.ab')
                    with self.assertRaisesRegex(ValueError, 'non-Windows'):
                        build_bundles(request)
                    self.assertEqual([json.loads(line)['logical'] for line in partial.read_text().splitlines()], ['skinpack/a.ab'])
                    self.assertFalse((output / 'manifest.tsv').exists(), 'A directory being built is not a build')
                    with partial.open('a') as stream:
                        stream.write('{"logical": "skinpack/b.ab", "replace')  # The line a killed build was writing.
                    (output / 'bundles/skinpack/b.ab.new').write_bytes(b'half a bundle')
                    broken.clear(); rebuilt.clear()
                    result = build_bundles(request)
                    self.assertEqual((result['reusedBundleCount'], result['bundleCount'], rebuilt), (1, 2, ['b.ab']))
                    self.assertEqual(sorted(file.name for file in (output / 'bundles/skinpack').iterdir()), ['a.ab', 'b.ab'])
                    self.assertEqual(digest(output / 'bundles/skinpack/a.ab'), result['bundles'][0]['replacementSha256'])
                    # A finished build that never got its index is continued the same way.
                    rebuilt.clear()
                    again = build_bundles(request)
                    self.assertEqual((again['reusedBundleCount'], rebuilt), (2, []))
                    # A build that fails before it writes anything leaves the finished one as it is.
                    (source / 'unbound.png').write_bytes(b'belongs nowhere')
                    with self.assertRaisesRegex(ValueError, 'Specify a bundle|No unambiguous'):
                        build_bundles(request)
                    self.assertTrue((output / 'manifest.tsv').exists())
            finally:
                _bundle_index.cache_clear()

    def test_bundles_of_another_build_are_taken_over(self):
        """A patch the running game took, or what an earlier version left behind, saves building its bundles again."""
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game, source, records, _, rebuilt = spine_library(root, ('a', 'b'))
            other, output = root / 'work/patch', root / 'work/PC-Bundles'
            request = {'source': str(source), 'gamePath': str(game)}
            try:
                with patch('bundle_builder.bundle_records', records), patch('bundle_builder.UnityPy.load', lambda data: FakeEnv(json.loads(data))):
                    first = build_bundles({**request, 'output': str(other)})
                    # Its index also lists a bundle it does not hold, as the index of a patch does.
                    (other / 'bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': first['bundles']}))
                    (other / 'bundles/skinpack/b.ab').unlink()
                    (output / 'bundles/skinpack').mkdir(parents=True)
                    (output / 'bundles/skinpack/a.ab').write_bytes(b'what a stopped build left under that name')
                    rebuilt.clear()
                    result = build_bundles({**request, 'output': str(output), 'resumeDirectories': [str(other)]})
                    self.assertEqual((result['reusedBundleCount'], rebuilt), (1, ['b.ab']))
                    self.assertEqual(digest(output / 'bundles/skinpack/a.ab'), first['bundles'][0]['replacementSha256'])
                    self.assertEqual(digest(other / 'bundles/skinpack/a.ab'), first['bundles'][0]['replacementSha256'], 'The other build keeps its bundle')
                    self.assertEqual(len((output / 'bundle-index.partial.jsonl').read_text().splitlines()), 2, 'A bundle brought in is listed like one that was built')
            finally:
                _bundle_index.cache_clear()

    def test_library_build_reads_and_writes_only_what_changed(self):
        """The rule every change to the build has to keep: its work follows the change, not the library."""
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            probe = FileHashes(str(root / 'probe.tsv'))
            (root / 'probe').write_bytes(b'probe')
            probe.digest(root / 'probe'); probe.digest(root / 'probe')
            if probe.read != 1:
                self.skipTest('This volume has no change journal to remember files by')
            names = ('a', 'b', 'c')
            game, source, records, _, rebuilt = spine_library(root, names)
            output, store = root / 'work/PC-Bundles', root / 'work/hashes.tsv'
            request = {'source': str(source), 'gamePath': str(game), 'output': str(output), 'hashStore': str(store)}
            state = lambda: {file.name: (file.stat().st_ino, file.stat().st_mtime_ns, file.stat().st_nlink, file.read_bytes()) for file in (output / 'bundles/skinpack').iterdir()}
            def finish(result):
                (output / 'bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': result['bundles']}))
                (output / 'bundle-index.partial.jsonl').unlink()
            try:
                with patch('bundle_builder.bundle_records', records), patch('bundle_builder.UnityPy.load', lambda data: FakeEnv(json.loads(data))):
                    first = build_bundles(request)
                    self.assertEqual((sorted(rebuilt), first['filesRead']), (['a.ab', 'b.ab', 'c.ab'], 6), 'Every original and resource is read once')
                    finish(first)
                    # The loader cache covers both the originals and the newly published bundles.
                    verified = (output / '.qaqr-verified.tsv').read_text().splitlines()
                    self.assertCountEqual([line.split('\t')[0] for line in verified],
                                          [item[key] for item in first['bundles'] for key in ('sourceSha256', 'replacementSha256')])
                    self.assertEqual(build_bundles(request)['filesRead'], 0)
                    before = state(); rebuilt.clear()
                    unchanged = build_bundles(request)
                    self.assertEqual((unchanged['filesRead'], unchanged['reusedBundleCount'], rebuilt, state()), (0, 3, [], before))
                    self.assertEqual((output / 'bundle-index.partial.jsonl').read_text(), '', 'A bundle left in its place is already listed')
                    # One resource changes: its bundle alone is built, and nothing else is read or touched.
                    (source / 'b.skel').write_bytes(b'skeleton b, edited')
                    edited = build_bundles(request)
                    self.assertEqual((edited['filesRead'], edited['reusedBundleCount'], rebuilt), (1, 2, ['b.ab']))
                    after = state()
                    self.assertEqual(({name: after[name] for name in ('a.ab', 'c.ab')}, after['b.ab'][2]), ({name: before[name] for name in ('a.ab', 'c.ab')}, 1))
                    self.assertNotEqual(after['b.ab'][3], before['b.ab'][3])
                    finish(edited)
                    # A dry run remembers nothing and writes nothing.
                    kept = store.read_bytes()
                    checked = build_bundles({key: value for key, value in request.items() if key != 'output'} | {'dryRun': True, 'cacheDirectory': str(output)})
                    self.assertEqual((checked['bundleCount'], checked['filesRead'], store.read_bytes(), state()), (3, 0, kept, after))
                    # A Mod that leaves takes its bundle with it; the others stay as they are.
                    (source / 'c.skel').unlink()
                    (source / '.qaqr-resources.json').write_text(json.dumps({'schemaVersion': 1, 'resources': [
                        {'file': name + '.skel', 'target': name + '.skel', 'bundle': f'skinpack/{name}.ab'} for name in ('a', 'b')]}))
                    rebuilt.clear()
                    smaller = build_bundles(request)
                    self.assertEqual((smaller['bundleCount'], rebuilt, sorted(state()), state()['a.ab']), (2, [], ['a.ab', 'b.ab'], before['a.ab']))
                    self.assertNotIn('c.ab', (output / 'manifest.tsv').read_text())
            finally:
                _bundle_index.cache_clear()

    def test_batch_disable_handles_five_hundred_bundles_without_parsing(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game = root / 'game/Arknights.exe'
            game.parent.mkdir()
            game.write_bytes(b'never executed')
            bundles = game.parent / 'Arknights_Data/StreamingAssets/AB/Windows/skinpack'
            bundles.mkdir(parents=True)
            source, scope = root / 'enabled', root / 'disabled'
            source.mkdir(); scope.mkdir()
            resources = []
            for i in range(500):
                (bundles / f'{i}.ab').write_bytes(b'original')
                (scope / f'{i}.png').write_bytes(b'pixels')
                resources.append({'file': f'{i}.png', 'target': f'{i}.png', 'bundle': f'skinpack/{i}.ab'})
            (scope / '.qaqr-resources.json').write_text(json.dumps({'schemaVersion': 1, 'resources': resources}))
            with patch('bundle_builder.bundle_records', side_effect=AssertionError('Unnecessary Unity parsing')):
                result = build_bundles({'source': str(source), 'scopeSource': str(scope), 'gamePath': str(game), 'output': str(root / 'output')})
            self.assertEqual(len(result['removedBundles']), 500)

    def test_a_mod_without_a_place_in_the_game_is_left_out_as_a_whole(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game = root / 'game/Arknights.exe'
            game.parent.mkdir()
            game.write_bytes(b'never executed')
            originals = game.parent / 'Arknights_Data/StreamingAssets/AB/Windows/skinpack'
            originals.mkdir(parents=True)
            for name in ('a', 'c'):
                (originals / (name + '.ab')).write_bytes(b'original ' + name.encode())
            source, cache = root / 'resources', root / 'cache'
            # Each top-level folder is one deployed Mod; the second lost one of its bundles in a game update.
            for mod, files in (('kept', {'a.png': 'skinpack/a.ab'}), ('lost', {'b.png': 'skinpack/gone.ab', 'c.png': 'skinpack/c.ab'})):
                (source / mod).mkdir(parents=True)
                for name, bundle in files.items():
                    (source / mod / name).write_bytes(b'pixels ' + name.encode())
                (source / mod / '.qaqr-resources.json').write_text(json.dumps({'schemaVersion': 1, 'resources': [
                    {'file': name, 'target': name, 'bundle': bundle} for name, bundle in files.items()]}))
            replacement = cache / 'bundles/skinpack/a.ab'
            replacement.parent.mkdir(parents=True)
            replacement.write_bytes(b'generated a')
            (cache / 'bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': [{
                'logical': 'skinpack/a.ab', 'source': 'Arknights_Data/StreamingAssets/AB/Windows/skinpack/a.ab',
                'replacement': 'bundles/skinpack/a.ab', 'sourceSha256': digest(originals / 'a.ab'), 'replacementSha256': digest(replacement),
                'inputs': ['kept/a.png'], 'resources': ['a.png'],
                'inputFingerprint': input_fingerprint([{'file': source / 'kept/a.png', 'key': 'a.png'}], source, digest, set())}]}))
            def records(file, return_env=False):
                self.assertEqual(file.name, 'c.ab', 'A reusable bundle was parsed')
                result = ([{'target': 'c.png'}], [], [19])
                return (*result, None) if return_env else result
            request = {'source': str(source), 'gamePath': str(game), 'cacheDirectory': str(cache)}
            try:
                with patch('bundle_builder.bundle_records', records):
                    with self.assertRaisesRegex(ValueError, 'No unambiguous current PC binding for: b.png'):
                        build_bundles({**request, 'output': str(root / 'strict')})
                    result = build_bundles({**request, 'output': str(root / 'lenient'), 'skipUnboundMods': True})
                    self.assertEqual(result['skippedMods'], [{'mod': 'lost', 'missing': ['b.png'], 'ambiguous': []}])
                    # Its other file is left out too, so no bundle carries half of the Mod.
                    self.assertEqual([bundle['logical'] for bundle in result['bundles']], ['skinpack/a.ab'])
                    self.assertNotIn('c.ab', (root / 'lenient/manifest.tsv').read_text())
                    excluded = build_bundles({**request, 'output': str(root / 'excluded'), 'excludeMods': ['lost']})
                    self.assertEqual((excluded['skippedMods'], excluded['reusedBundleCount']), ([], 1))
                    # A dry run reports the same without writing anything.
                    before = sorted(path.name for path in root.iterdir())
                    checked = build_bundles({**request, 'dryRun': True})
                    self.assertEqual((checked['dryRun'], checked['skippedMods'], checked['bundleCount']), (True, result['skippedMods'], 1))
                    self.assertEqual(sorted(path.name for path in root.iterdir()), before)
            finally:
                _bundle_index.cache_clear()

    def test_a_part_fits_the_updated_game_without_the_effects_it_dropped(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game, source, records, broken, rebuilt = spine_library(root, ['a', 'b'])
            # One Mod per skeleton: both have an effect texture the game no longer keeps in the
            # bundle; the skeleton of the second is gone from it as well.
            (source / '.qaqr-resources.json').unlink()
            for name in ('a', 'b'):
                (source / name).mkdir()
                (source / (name + '.skel')).rename(source / name / (name + '.skel'))
                effect = name + '__texture_star_179.png'
                (source / name / effect).write_bytes(b'effect')
                (source / name / '.qaqr-resources.json').write_text(json.dumps({'schemaVersion': 1, 'resources': [
                    {'file': file, 'target': file, 'bundle': f'skinpack/{name}.ab'} for file in (name + '.skel', effect)]}))
            seen = []
            def updated(file, return_env=False):
                seen.append(file.name)
                result = records(file, return_env)
                return ([{'target': 'other.skel', **{k: v for k, v in result[0][0].items() if k != 'target'}}], *result[1:]) if file.name == 'b.ab' else result
            request = {'source': str(source), 'gamePath': str(game), 'output': str(root / 'work/PC-Bundles'), 'skipUnboundMods': True}
            def reparse(encoded):
                return FakeEnv(json.loads(encoded))
            try:
                with patch('bundle_builder.bundle_records', updated), patch('bundle_builder.UnityPy.load', reparse):
                    result = build_bundles(request)
                    self.assertEqual(result['adaptedMods'], [{'mod': 'a', 'left': ['a__texture_star_179.png']}])
                    self.assertEqual([item['mod'] for item in result['skippedMods']], ['b'])
                    (entry,) = result['bundles']
                    self.assertEqual((entry['logical'], entry['inputs'], entry['absent']), ('skinpack/a.ab', ['a/a.skel'], ['a__texture_star_179.png']))
                    # What the game does not have is remembered with the bundle: nothing is read again for it.
                    (root / 'work/PC-Bundles/bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': result['bundles']}))
                    seen.clear()
                    again = build_bundles({**request, 'excludeMods': ['b']})
                    self.assertEqual((again['reusedBundleCount'], again['adaptedMods'], seen), (1, result['adaptedMods'], []))
                    # The running game takes the part the same way.
                    patched = build_bundles({'source': str(source), 'scopeSources': [str(source / 'a')], 'gamePath': str(game), 'output': str(root / 'patch')})
                    self.assertEqual([bundle['inputs'] for bundle in patched['bundles']], [['a/a.skel']])
            finally:
                _bundle_index.cache_clear()

    def test_a_bundle_the_game_moved_is_read_under_its_former_name(self):
        from manifest_fixture import write_root
        from pc_layout import _listing, _manifest
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as directory:
            root = Path(directory)
            game = root / 'game/Arknights.exe'
            game.parent.mkdir()
            game.write_bytes(b'never executed')
            installed = game.parent / 'Arknights_Data/StreamingAssets/AB/Windows'
            write_root(installed, '26-12-01', ['pkgrps/avg_pack_0.c0ffee.ab'], [('dyn/avg/characters/avg_1_demo.prefab', 0)])
            original = installed / 'pkgrps/avg_pack_0.c0ffee.ab'
            source, cache = root / 'resources', root / 'cache'
            (source / 'mod').mkdir(parents=True)
            resource = source / 'mod/avg_1_demo__texture_1$1.png'
            resource.write_bytes(b'pixels')
            # The Mod was made for avg_1_demo.ab and remembers the asset it held.
            (source / 'mod/.qaqr-resources.json').write_text(json.dumps({'schemaVersion': 1, 'resources': [
                {'file': resource.name, 'target': resource.name, 'bundle': 'avg/characters/avg_1_demo.ab'}],
                'bundleAssets': {'avg/characters/avg_1_demo.ab': ['dyn/avg/characters/avg_1_demo.prefab']}}))
            seen = []
            class Read(Exception):
                pass
            def records(file, return_env=False, aliases=()):
                seen.append((file.name, list(aliases)))
                raise Read()
            try:
                with patch('bundle_builder.bundle_records', records):
                    with self.assertRaises(Read):
                        build_bundles({'source': str(source), 'gamePath': str(game), 'output': str(root / 'fresh')})
                self.assertEqual(seen, [('avg_pack_0.c0ffee.ab', [('avg_1_demo', frozenset({'dyn/avg/characters/avg_1_demo.prefab'}))])])
                replacement = cache / 'bundles/pkgrps/avg_pack_0.ab'
                replacement.parent.mkdir(parents=True)
                replacement.write_bytes(b'generated')
                (cache / 'bundle-index.json').write_text(json.dumps({'schemaVersion': 1, 'bundles': [{
                    'logical': 'pkgrps/avg_pack_0.ab', 'source': original.relative_to(game.parent).as_posix(),
                    'replacement': 'bundles/pkgrps/avg_pack_0.ab', 'sourceSha256': digest(original), 'replacementSha256': digest(replacement),
                    'inputs': ['mod/' + resource.name], 'resources': [resource.name],
                    'inputFingerprint': input_fingerprint([{'file': resource, 'key': normalized(resource.name)}], source, digest, set())}]}))
                with patch('bundle_builder.bundle_records', side_effect=AssertionError('rebuild required')):
                    result = build_bundles({'source': str(source), 'gamePath': str(game), 'output': str(root / 'reused'), 'cacheDirectory': str(str(cache))})
                (entry,) = result['bundles']
                self.assertEqual(entry['logical'], 'pkgrps/avg_pack_0.ab')
                # The next update finds it again from either name.
                self.assertEqual(entry['assets'], {'pkgrps/avg_pack_0.ab': ['dyn/avg/characters/avg_1_demo.prefab'], 'avg/characters/avg_1_demo.ab': ['dyn/avg/characters/avg_1_demo.prefab']})
            finally:
                _bundle_index.cache_clear()
                _listing.cache_clear()
                _manifest.cache_clear()


if __name__ == '__main__':
    unittest.main()
