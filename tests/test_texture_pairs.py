"""Preview, game preparation, reload and diagnosis share the same mask semantics."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from bundle_builder import build_bundles, texture_replacements
from texture_pairs import companions, normalized, stock_effect, STOCK_STAR


class TexturePairs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP'))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'mod'
        self.source.mkdir()
        self.colour = self.source / 'illust_char_002_amiya_2.png'
        self.mask = self.source / 'char_002_amiya__texture_char_002_amiya_2[alpha].png'
        Image.new('RGB', (4, 2), (98, 45, 23)).save(self.colour)
        image = Image.new('RGB', (2, 1))
        image.putdata([(0, 255, 255), (255, 0, 0)])
        image.save(self.mask)
        self.main = object()
        self.alpha = SimpleNamespace(read=lambda: SimpleNamespace(m_Width=2, m_Height=1))
        self.record = {'target': self.colour.name, 'object': self.main}
        self.bundle = 'chararts/char_002_amiya.ab'

    def test_old_mask_preserves_operator_stage_and_crop(self):
        def resource(file, mod='mod', bundle=self.bundle):
            return dict(file=file, key=normalized(file.name), mod=mod, bundle=bundle)
        items = [resource(self.mask), resource(self.colour)]
        self.assertEqual(companions(items), {self.colour: (self.mask, True)})
        for unrelated in [resource(self.mask, mod='other'), resource(self.mask, bundle='other.ab'),
                          resource(Path(self.mask.name.replace('_2[', '_2b['))), resource(Path('char_002_amiya_1[alpha].png'))]:
            self.assertFalse(companions([resource(self.colour), unrelated]))
        for suffix in ('[alpha]', '[alphe]', '_alpha'):
            page = Path('char_002_amiya_2' + suffix + '.png')
            self.assertEqual(companions([*items, resource(page)]), {self.colour: (page, False)})

    def test_actual_game_layout_controls_output(self):
        mask = (self.mask, True)
        [(obj, picture)] = texture_replacements(self.record, self.colour, mask, False)
        self.assertIs(obj, self.main)
        self.assertEqual(list(picture.getchannel('A').tobytes()[:4]), [0, 64, 191, 255])
        self.assertEqual(picture.getpixel((0, 0))[:3], (98, 45, 23))
        self.record['alphaObject'] = self.alpha
        [(obj, alpha), (_, colour)] = texture_replacements(self.record, self.colour, mask, False)
        self.assertIs(obj, self.alpha)
        self.assertEqual(alpha.getpixel((0, 0)), (0, 255, 255, 255))
        self.assertEqual(colour.getchannel('A').getextrema(), (255, 255))
        Image.new('RGBA', (4, 2), (98, 45, 23, 72)).save(self.colour)
        for companion in (None, mask):
            [(_, alpha), (_, colour)] = texture_replacements(self.record, self.colour, companion, False)
            self.assertEqual(alpha.size, (2, 1))
            self.assertEqual(alpha.getchannel('R').getextrema(), (72, 72))
        self.assertEqual(len(list(texture_replacements(self.record, self.colour, None, True))), 1)

    def test_orphan_mask_joins_only_the_colour_in_its_own_mod(self):
        game = self.root / 'game/Arknights.exe'
        game.parent.mkdir()
        game.write_bytes(b'never executed')
        ab = game.parent / 'Arknights_Data/StreamingAssets/AB/Windows' / self.bundle
        ab.parent.mkdir(parents=True)
        ab.write_bytes(b'original')
        request = dict(source=str(self.source), gamePath=str(game), dryRun=True)
        resource = lambda f: {'file': f.name, 'target': f.name, 'bundle': self.bundle}
        manifest = self.source / '.qaqr-resources.json'
        manifest.write_text(json.dumps({'schemaVersion': 1, 'resources': [resource(self.colour), resource(self.mask)]}))
        with patch('bundle_builder.bundle_records', return_value=([self.record], [], [19])):
            checked = build_bundles(request)
            self.assertEqual((checked['skippedMods'], checked['resourceCount']), ([], 2))
            self.colour.unlink()
            manifest.write_text(json.dumps({'schemaVersion': 1, 'resources': [resource(self.mask)]}))
            self.assertEqual(build_bundles(request)['skippedMods'][0]['missing'], [self.mask.name])

    def test_only_the_stock_namecard_effect_is_eligible(self):
        for name in ('divinereverie', 'glazedgrace', 'other'):
            stem = '[uc]nc_as2025_' + name
            bundle = 'arts/ui/namecardskin/' + stem + '.ab'
            target = stem + '__texture_star_253.png'
            self.assertEqual(stock_effect(bundle, target, lambda: STOCK_STAR), name != 'other')
            self.assertFalse(stock_effect(bundle, target, lambda: 'edited'))
            self.assertFalse(stock_effect(bundle, stem + '__texture_bg.png', lambda: STOCK_STAR))
