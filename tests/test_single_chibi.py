"""A chibi with one skeleton for both sides, and a base chibi whose skeleton lacks its prefix, are
named after the prefab that owns them. No game is required."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import worker


def pointer(path_id):
    return {'m_FileID': 0, 'm_PathID': path_id}


class Obj:
    def __init__(self, path_id, kind, name='', tree=None, **data):
        self.path_id, self.type, self.tree = path_id, SimpleNamespace(name=kind), tree or {}
        self.data = SimpleNamespace(m_Name=name, **data)

    def read(self):
        return self.data

    def read_typetree(self):
        return self.tree


def bundle(models):
    """models: (prefab, the name of the object its Spine component is on, skeleton, with a mask)."""
    objects, containers, preload = {}, [], []
    add = lambda obj: objects.setdefault(obj.path_id, obj)
    for index, (prefab, holder, skeleton, masked) in enumerate(models):
        base = 100 * (index + 1)
        add(Obj(base, 'GameObject', holder))
        add(Obj(base + 1, 'MonoBehaviour', tree={'m_GameObject': pointer(base), 'skeletonDataAsset': pointer(base + 2)}))
        add(Obj(base + 2, 'MonoBehaviour', tree={'skeletonJSON': pointer(base + 3), 'atlasAssets': [pointer(base + 4)]}))
        add(Obj(base + 3, 'TextAsset', skeleton + '.skel'))
        add(Obj(base + 4, 'MonoBehaviour', tree={'atlasFile': pointer(base + 5), 'materials': [pointer(base + 6)]}))
        add(Obj(base + 5, 'TextAsset', skeleton + '.atlas'))
        textures = [('_MainTex', {'m_Texture': pointer(base + 7)})] + ([('_AlphaTex', {'m_Texture': pointer(base + 8)})] if masked else [])
        add(Obj(base + 6, 'Material', tree={'m_Name': skeleton + '_Material', 'm_SavedProperties': {'m_TexEnvs': textures}}))
        add(Obj(base + 7, 'Texture2D', skeleton, m_Width=512, m_Height=512))
        if masked:
            add(Obj(base + 8, 'Texture2D', skeleton + '[alpha]', m_Width=512, m_Height=512))
        containers.append(('assets/torappu/dynamicassets/battle/prefabs/' + prefab + '.prefab',
                           SimpleNamespace(preloadIndex=len(preload), preloadSize=9, asset=SimpleNamespace(m_FileID=0, m_PathID=base))))
        preload.extend(SimpleNamespace(m_FileID=0, m_PathID=base + offset) for offset in range(9))
    add(Obj(1, 'AssetBundle', 'bundle', m_Container=containers, m_PreloadTable=preload))
    return SimpleNamespace(assets=[SimpleNamespace(target_platform=19, objects=objects)])


class SingleChibi(unittest.TestCase):
    def records(self, stem, models):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp) / (stem + '.ab')
            file.write_bytes(b'bundle')
            with patch.object(worker.UnityPy, 'load', lambda data: bundle(models)):
                records, skipped, _ = worker.bundle_records(file)
        return records, skipped

    def test_the_prefab_names_a_chibi_on_a_plain_object(self):
        records, skipped = self.records('char_001_demo', [
            ('DefaultSkin', 'Spine', 'char_001_demo', True),
            ('char_001_demo_snow#1', 'Spine', 'char_001_demo', True),
            ('build_char_001_demo', 'Spine', 'char_001_demo', False)])
        self.assertEqual(skipped, [])
        models = sorted(record['target'] for record in records if not record.get('earlierName'))
        self.assertEqual(models, sorted(
            [prefix + ending for prefix in ('front_char_001_demo', 'front_char_001_demo_snow#1') for ending in ('.skel', '.atlas', '.png', '[alpha].png')] +
            ['build_char_001_demo' + ending for ending in ('.skel', '.atlas', '.png')]))
        # Such a chibi used to be converted as its pages alone. Those names still find the pages.
        earlier = {record['target']: record['object'].path_id for record in records if record.get('earlierName')}
        pages = {record['object'].path_id for record in records if record['kind'] == 'texture' and not record.get('earlierName')}
        self.assertTrue(earlier and all(target.startswith('char_001_demo__texture_char_001_demo') for target in earlier))
        self.assertEqual(set(earlier.values()), pages)

    def test_a_chibi_that_no_single_prefab_owns_is_left_alone(self):
        records, skipped = self.records('char_001_demo', [('effect_holder', 'Spine', 'char_001_demo', False)])
        self.assertEqual([item['code'] for item in skipped], ['ambiguousSpine'])
        self.assertFalse([record for record in records if record['target'].endswith('.skel')])

    def test_two_sided_chibis_keep_their_names(self):
        records, skipped = self.records('char_001_demo', [('DefaultSkin', 'Front', 'char_001_demo', False), ('DefaultSkin', 'Back', 'char_001_demo', False)])
        self.assertEqual(skipped, [])
        self.assertEqual(sorted(record['target'] for record in records if record['kind'] == 'spine'),
                         ['back_char_001_demo.atlas', 'back_char_001_demo.skel', 'front_char_001_demo.atlas', 'front_char_001_demo.skel'])
        self.assertFalse([record for record in records if record.get('earlierName')])


if __name__ == '__main__':
    unittest.main()
