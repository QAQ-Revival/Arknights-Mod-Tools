from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import import_review


class ImportReview(unittest.TestCase):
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
