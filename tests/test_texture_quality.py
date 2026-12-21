from pathlib import Path
import sys
import unittest
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from PIL import Image
import quality
import stock
import compare_parts


class TextureQuality(unittest.TestCase):
    def test_opaque_padding_never_bleeds_and_premultiplied_channels_stay_bounded(self):
        image = Image.new('RGBA', (128, 128), (255, 255, 255, 0))
        image.paste((0, 0, 180, 180), (13, 12, 87, 95))
        enlarged = quality.reconstruct(image, quality.spine_size(image.size))
        self.assertEqual(enlarged.size, (256, 256))
        self.assertEqual(enlarged.getchannel('R').getextrema(), (0, 0))
        pma = quality.reconstruct(image, enlarged.size, premultiplied=True)
        self.assertTrue(all(max(r, g, b) <= a for r, g, b, a in pma.get_flattened_data()))

    def test_only_fill_proportional_art_and_never_reduce_large_pages(self):
        self.assertEqual(quality.art_size((768, 512), (1536, 1024)), (1536, 1024))
        self.assertEqual(quality.art_size((768, 512), (1536, 1020)), (768, 512))
        self.assertEqual(quality.spine_size((1536, 1024)), (1536, 1024))

    def test_one_local_change_is_not_an_android_original(self):
        name = 'front_char_001_mock.png'
        ab = 'chararts/char_001_mock.ab'
        page = Image.new('RGBA', (2048, 2048), 'navy')
        stamp = stock.pixels(page)
        with patch('stock.index', return_value={stock.key(ab, name, stamp)}):
            self.assertTrue(stock.matches(ab, name, stamp))
            self.assertFalse(stock.matches('skinpack/char_001_mock.ab', name, stamp))
            page.putpixel((777, 819), (0, 0, 128, 254))
            self.assertFalse(stock.matches(ab, name, stock.pixels(page)))

    def test_a_changed_skeleton_keeps_its_companions_and_not_the_original_base(self):
        rows = [dict(resource=name, bundle='chararts/char_001_mock.ab', target=name, comparison='different')
                for name in ('front_char_001_mock.skel', 'front_char_001_mock.png', 'back_char_001_mock.png', 'build_char_001_mock.png')]
        stock.classify(rows, {r['target'] for r in rows[1:]})
        self.assertEqual([r['comparison'] for r in rows], ['different'] * 3 + ['identical'])

    def test_same_plate_and_one_retouched_pixel_in_a_companion(self):
        with tempfile.TemporaryDirectory() as path:
            base = Path(path)
            im = Image.new('RGBA', (512, 512), 'blue')
            im.save(base / 'art.png', compress_level=0)
            im.save(base / 'copy.png', compress_level=8)
            im.putpixel((6, 81), (0, 1, 255, 255))
            im.save(base / 'edit.png')
            def version(colour, small):
                return {'source': path, 'bindings': [
                    {'file': colour, 'target': 'illust_char_001_demo_2.png'},
                    {'file': small, 'target': 'illust_char_001_demo_2b.png'}]}
            result = compare_parts.run({'versions': [
                version('art.png', 'art.png'), version('copy.png', 'copy.png'), version('copy.png', 'edit.png')]})
            same, changed = result['results']
            self.assertEqual(same['different'], 0)
            self.assertTrue(changed['samePlate'])
            self.assertEqual(changed['changed'], 1)
            self.assertEqual(changed['bounds'], (6, 81, 7, 82))
            im.paste((43, 80, 180, 255), (151, 21, 166, 37))
            im.save(base / 'edit.png')
            diff = compare_parts.difference(base / 'copy.png', base / 'edit.png', True)
            self.assertIn('at', diff)
            self.assertNotIn('noise', diff)
