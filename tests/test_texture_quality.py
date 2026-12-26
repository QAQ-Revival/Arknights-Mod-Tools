from pathlib import Path
import sys
import unittest
import hashlib
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from PIL import Image
import quality
import stock
import compare_parts
import bundle_builder


class TextureQuality(unittest.TestCase):
    def test_large_preview_png_has_one_complete_stream_and_exact_rgba(self):
        import struct
        import zlib
        from preview import save_png

        # Odd width and a short last strip. Include invisible colours at the first
        # and last pixel, and a different alpha on every scanline boundary.
        size = (1031, 1021)
        count = size[0] * size[1] * 4
        data = bytearray((bytes(range(256)) * (count // 256 + 1))[:count])
        data[:4] = b'\xff\x00\x41\x00'
        data[-4:] = b'\x25\x08\x99\x00'
        page = Image.frombytes('RGBA', size, bytes(data))
        with tempfile.TemporaryDirectory() as path:
            file = Path(path) / 'page.png'
            save_png(page, file)
            with Image.open(file) as image:
                image.verify()  # CRCs of all chunks.
            with Image.open(file) as image:
                self.assertEqual((image.mode, image.size), ('RGBA', size))
                self.assertEqual(image.tobytes(), bytes(data))
            stream = zlib.decompressobj()
            with file.open('rb') as source:
                source.seek(8)
                while header := source.read(8):
                    length, kind = struct.unpack('>I4s', header)
                    payload = source.read(length)
                    source.seek(4, 1)
                    if kind == b'IDAT':
                        stream.decompress(payload)
            self.assertTrue(stream.eof)
            self.assertFalse(stream.unused_data)

    def test_native_edge_filter_matches_pillow_at_coverage_thresholds(self):
        if not quality._pixel_kernels():
            self.skipTest('Run tools/build.cjs --scale-only to build the pixel kernels')
        import random
        random_bytes = random.Random(143)
        page = Image.frombytes('RGBA', (97, 83), random_bytes.randbytes(97 * 83 * 4))
        levels = [0, 16, 17, 127, 239, 240, 247, 248, 249, 254, 255]
        page.putalpha(Image.frombytes('L', page.size, bytes(random_bytes.choices(levels, k=97 * 83))))
        original = page.tobytes()
        with patch.object(quality, '_pixel_kernels', return_value=None):
            reference = quality.repair_split_edges(page)
            straight = quality.has_straight_alpha(page)
        self.assertEqual(quality.repair_split_edges(page).tobytes(), reference.tobytes())
        self.assertEqual(quality.has_straight_alpha(page), straight)
        self.assertEqual(page.tobytes(), original)

    def test_large_page_fingerprints_preserve_invisible_colour_and_row_order(self):
        for mode in ('RGB', 'RGBA', 'P'):
            image = Image.new(mode, (1027, 1083))
            if mode == 'P':
                image.info['transparency'] = 1
                image.putpalette([0, 0, 0, 127, 35, 232])
            image.putpixel((1026, 1082), 1 if mode == 'P' else (5, 153, 87, 0)[:len(mode)])
            expected = hashlib.sha256(image.convert('RGBA').tobytes()).hexdigest()
            self.assertEqual(stock.pixels(image), '1027x1083:' + expected)

    def test_alpha_evidence_is_combined_across_strips(self):
        image = Image.new('RGBA', (1024, 1024), (0, 0, 0, 255))
        image.paste((0, 0, 0, 100), (0, 0, 25, 1))
        image.paste((0, 0, 0, 100), (0, 1023, 25, 1024))
        self.assertFalse(quality.has_straight_alpha(image))
        image.putpixel((0, 0), (117, 0, 0, 100))
        image.putpixel((0, 1023), (117, 0, 0, 100))
        self.assertTrue(quality.has_straight_alpha(image))
        # Most transparent pixels occur below the first strip.
        image.paste((0, 0, 0, 0), (0, 0, 1024, 1024))
        image.paste((9, 0, 0, 0), (0, 0, 1024, 10))
        self.assertFalse(quality.has_straight_alpha(image))
        image.paste((9, 0, 0, 0), (0, 1023, 1024, 1024))
        self.assertTrue(quality.has_straight_alpha(image))

    def test_embedded_alpha_is_not_an_independent_sharpening_channel(self):
        if not quality._spine_kernel():
            self.skipTest('Run tools/build.cjs --scale-only to build the native upscaler')
        image = Image.new('RGBA', (128, 128), (255, 255, 255, 0))
        fill = (112, 70, 54)
        for x in range(128):
            for y in range(128):
                coverage = max(0, min(255, round(255*(y-19-.6*x+.5))))
                if coverage:
                    image.putpixel((x, y), (*fill, coverage))
        result = quality.reconstruct(image, (256, 256), chibi=True)
        for r, g, b, a in result.get_flattened_data():
            if a:
                self.assertEqual((r, g, b), fill)
        # Location of the half-coverage edge should be stable across columns.
        def error(im):
            residuals = []
            for x in range(16, 240):
                y = next(i for i in range(256) if im.getpixel((x, i))[3] >= 128)
                lo, hi = [im.getpixel((x, i))[3] for i in (y-1, y)]
                residuals.append(y + (127.5-lo)/(hi-lo) - .6*x)
            return max(residuals)-min(residuals)
        self.assertLess(error(result), error(quality.reconstruct(image, result.size)) * .65)

    def test_rules_distinguish_skin_stage_and_both_facings(self):
        bundle = 'skinpack/char_4163_rosesa.ab'
        other = 'chararts/char_4163_rosesa.ab'
        skin = 'char_4163_rosesa_game#7'
        p = {'disabledParts': [bundle + '::battle::' + skin, other + '::illustration::char_4163_rosesa_2']}
        rule = quality.bundle_quality(p, bundle)
        for prefix in ('front_', 'back_'):
            self.assertFalse(quality.page_enabled(rule, prefix + skin + '[alpha].png'))
            self.assertTrue(quality.page_enabled(rule, prefix + 'char_4163_rosesa_summer#2.png'))
        self.assertTrue(quality.page_enabled(rule, 'build_' + skin + '.png'))
        self.assertFalse(quality.page_enabled(quality.bundle_quality(p, other), 'illust_char_4163_rosesa_2b.png'))
        self.assertTrue(quality.page_enabled(quality.bundle_quality(p, other), 'illust_char_4163_rosesa_1.png'))
        self.assertFalse(quality.bundle_quality({'disabledOperators': ['char_4163_rosesa']}, bundle))
        self.assertFalse(quality.bundle_quality({'enabled': False}, bundle))

    def test_reference_reuses_verified_original_and_keeps_local_repainting(self):
        ref = Image.new('RGBA', (256, 256), (30, 70, 200, 255))
        ref.paste('white', (120, 120, 130, 130))
        low = ref.resize((128, 128))
        self.assertIs(quality.guided_page(low, ref, True, True), ref)
        low.paste('red', (48, 48, 80, 80))
        result = quality.guided_page(low, ref, True)
        self.assertEqual(result.getpixel((124, 124)), (255, 0, 0, 255))
        self.assertIsNone(quality.guided_page(ref, low, True))

    def test_split_pma_stays_neutral_when_two_same_coloured_parts_overlap(self):
        fill = (194, 160, 110)
        image = Image.new('RGBA', (96, 96))
        image.paste((*fill, 255), (0, 0, 48, 96))
        # All three channels remain <= coverage, yet the overlapping edge
        # is visibly brighter than the identical fill below it.
        image.paste((128, 118, 83, 128), (48, 0, 49, 96))
        self.assertFalse(quality.has_straight_alpha(image))
        fixed = quality.repair_split_edges(image)
        self.assertEqual(fixed.getchannel('A').tobytes(), image.getchannel('A').tobytes())
        self.assertEqual(fixed.getpixel((47, 16)), (*fill, 255))
        for size in (image.size, (192, 192)):
            result = quality.reconstruct(image, size, premultiplied=True, split=True)
            for r, g, b, a in result.get_flattened_data():
                for c, bg in zip((r, g, b), fill):
                    self.assertLessEqual(c, a)
                    self.assertLessEqual(c + round(bg * (255 - a) / 255), bg + 1)
        colour, mask = bundle_builder.split_page(image.convert('RGB'), image.getchannel('A').convert('RGB'))
        colour.putalpha(mask.getchannel('R'))
        self.assertEqual(colour.tobytes(), result.tobytes())

    def test_unrelated_translucent_regions_and_straight_pages_are_not_repaired(self):
        fog = Image.new('RGBA', (96, 96), (32, 29, 30, 64))
        self.assertEqual(quality.repair_split_edges(fog).tobytes(), fog.tobytes())
        self.assertIsNone(bundle_builder.split_page(Image.new('RGB', fog.size, 'white'), fog.convert('RGB')))

    def test_report_both_facing_pages_and_masks_as_separate_files(self):
        with tempfile.TemporaryDirectory() as folder:
            def version(name, colour):
                Image.new('RGBA', (3, 3), colour).save(Path(folder) / name)
                return dict(source=folder, bindings=[dict(file=name, target=side + '_char_001_demo' + suffix)
                            for side in ('front', 'back') for suffix in ('.png', '[alpha].png')])
            diff, = compare_parts.run({'versions': [version('red.png', 'red'), version('blue.png', 'blue')]})['results']
            self.assertEqual(diff['different'], 4)
            self.assertEqual(len(diff['changes']), 4)
            self.assertTrue(diff['changes'][0]['name'].startswith('front_'))
            self.assertEqual([item['changed'] for item in diff['changes']], [9] * 4)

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
