from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import import_review


class ImportReview(unittest.TestCase):
    def test_generated_texture_is_compared_without_reopening_its_own_png(self):
        import worker
        from types import SimpleNamespace
        name = 'dyn_illust_char_123_test.png'
        bundle = 'arts/dynchars/char_123_test.ab'
        (self.root / 'test.ab').write_bytes(b'bundle')
        image = Image.new('RGBA', (32, 32), (111, 78, 24, 0))
        source = dict(bundle=bundle, target=name, kind='texture', asset=name, object=object())
        base = dict(source, object=SimpleNamespace(read=lambda: SimpleNamespace(
            m_Width=32, m_Height=32, image=image.copy())))
        with patch('worker.current_records', return_value=([base], [], 'test')), \
                patch('worker.bundle_records', return_value=([source], [], [13])), \
                patch('worker.texture_image', return_value=image.copy()) as decode, \
                patch('PIL.Image.open', side_effect=AssertionError('reopened generated PNG')):
            result = worker.run(dict(source=str(self.root)))
        self.assertEqual(result['plans'][0]['comparison'], 'identical')
        decode.assert_called_once()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.i = 0

    def version(self, colour, extra=None, script=None):
        self.i += 1
        d = self.root / str(self.i)
        d.mkdir()
        name = 'illust_char_123_test_2' if script is None else 'front_char_123_test'
        Image.new('RGBA',(128,128),colour).save(d/(name+'.png'),compress_level=self.i%9)
        if extra:
            Image.new('RGBA',(64,64),extra).save(d/(name+'b.png'))
        if script is not None:
            (d/(name+'.skel')).write_bytes(script)
        return dict(source=str(d),bindings=[dict(file=p.name,target=p.name) for p in d.iterdir()])

    def review(self,*versions,kind='illustration'):
        return import_review.run(dict(versions=versions,kind=kind,bundle='chararts/char_123_test.ab'))

    def test_exact_beats_first_similar_and_companions_are_not_lost(self):
        a = self.version('red','blue')
        near = self.version((254,0,0,255),'blue')
        same = self.version('red','blue')
        self.assertEqual(self.review(a,near,same),dict(success=True,status='identical',index=1))
        self.assertEqual(self.review(a,near)['status'],'similar')
        self.assertEqual(self.review(a,self.version('red','green'))['status'],'similar')
        self.assertEqual(self.review(a,self.version('green'))['status'],'new')

    def test_keep_different_rig_and_guard_all_android_resources(self):
        one,two = [self.version('navy',script=s) for s in (b'a',b'b')]
        self.assertEqual(self.review(one,two,kind='battle')['status'],'new')
        with patch.object(import_review.stock,'matches',side_effect=lambda bundle,name,sig:name.endswith('.png')):
            self.assertEqual(self.review(one,kind='battle')['status'],'new')
        with patch.object(import_review.stock,'matches',return_value=True):
            self.assertEqual(self.review(one,kind='battle')['origin'],'android')

    def test_stock_exact_and_near_are_distinct(self):
        records={'char_123_test_2.png':dict(kind='texture')}
        with patch.object(import_review,'baseline',return_value=records), patch('worker.texture_image',return_value=Image.new('RGBA',(128,128),'red')):
            self.assertEqual(self.review(self.version('red'))['status'],'identical')
            self.assertEqual(self.review(self.version((255,0,1,255)))['status'],'similar')
            self.assertEqual(self.review(self.version('red','green'))['status'],'similar')

    def test_scaled_model_requires_a_decision(self):
        a,b = [self.version('navy',script=b'same') for _ in range(2)]
        Image.new('RGBA',(192,192),'navy').save(Path(b['source'])/'front_char_123_test.png')
        self.assertEqual(self.review(a,b,kind='battle')['status'],'similar')

    def test_each_expression_and_entry_animation_must_match(self):
        for kind, names in [('story', ['avg_test__texture_body.png','avg_test__texture_face.png']),
                            ('dynamic', ['dyn_illust_test.png','dyn_illust_test_start.png'])]:
            a,b = [self.version('navy','blue') for _ in range(2)]
            for version in (a,b):
                for binding, name in zip(version['bindings'],names):
                    binding['target'] = name
            path = Path(b['source'])/b['bindings'][1]['file']
            with Image.open(path) as img:
                near=img.convert('RGBA')
            near.putalpha(254)
            near.save(path)
            self.assertEqual(self.review(a,b,kind=kind)['status'],'similar')
            near.paste('red',(20,20,28,28))
            near.save(path)
            self.assertEqual(self.review(a,b,kind=kind)['status'],'new')

    def test_manifest_counts_prefabs_and_each_stage_without_extra_materials(self):
        import pc_layout
        manifest = {'chararts/char_123_test.ab':('', ['illust_char_123_test_1.prefab',
            'illust_char_123_test_1b.prefab','illust_char_123_test_1_material.mat','illust_char_123_test_1+.prefab',
            'build_char_123_test.prefab','dyn/battle/prefabs/skins/character/char_123_test/defaultskin.prefab'])}
        with patch.object(pc_layout,'bundle_assets',return_value=manifest):
            self.assertEqual(len(pc_layout.operator_parts(None)['char_123_test']),4)
