import json, os, struct, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
sys.path.insert(0, str(Path(os.environ.get('QAQR_ARKNIGHTS_TOOLS', Path(__file__).resolve().parents[1])) / 'python'))
import preview, spine


def varint(value):
    out = bytearray()
    value &= 0xFFFFFFFF
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def string(value):
    if value is None:
        return b'\x00'
    data = value.encode()
    return varint(len(data) + 1) + data


def floats(*values):
    return b''.join(struct.pack('>f', value) for value in values)


def skeleton(version='3.8.99', tail=b''):
    """A binary skeleton: a root bone, a slot with a region and a rotating animation."""
    data = string('hash') + string(version) + floats(0, 0, 100, 100) + b'\x00'
    data += varint(1) + string('body')  # string table
    data += varint(1) + string('root') + floats(0, 0, 0, 1, 1, 0, 0, 10) + varint(0) + b'\x00'  # bones
    data += varint(1) + string('slot') + varint(0) + bytes.fromhex('ffffffff') + bytes.fromhex('ffffffff') + varint(1) + varint(1)  # slots, blend additive
    data += varint(0) * 3  # ik, transform, path
    data += varint(1) + varint(0) + varint(1) + varint(1) + varint(0) + b'\x00' + varint(0) + floats(0, 1, 2, 1, 1, 20, 30) + bytes.fromhex('ff8000ff')  # default skin
    data += varint(0) + varint(0)  # skins, events
    data += varint(1) + string('Idle') + varint(0) + varint(1) + varint(0) + varint(1) + b'\x00' + varint(2)
    data += floats(0, 0) + b'\x02' + floats(0.25, 0, 0.75, 1) + floats(1, 90)
    data += varint(0) * 6
    return data + tail


class SpineFiles(unittest.TestCase):
    def test_vertex_blocks_preserve_float32_and_reject_short_inputs(self):
        values = [0.1, -1.25, 99.5] * 1400
        raw = floats(*values)
        reader = spine.Reader(raw + floats(float('nan'), float('inf')) + b'\x01')
        self.assertEqual(floats(*reader.floats(len(values))), raw)
        self.assertEqual(reader.floats(2), [0., 0.])
        self.assertEqual(reader.varint(), 1)
        with self.assertRaisesRegex(ValueError, 'ends early'):
            reader.floats(1)
        with self.assertRaisesRegex(ValueError, 'ends early'):
            spine.Reader(b'\x80').varint()

    def test_string_can_end_at_the_last_byte_of_an_event_timeline(self):
        self.assertEqual(spine.Reader(b'\x04end').string(), 'end')
        self.assertEqual(spine.Reader(b'\x01').string(), '')
        self.assertIsNone(spine.Reader(b'\x00').string())
        with self.assertRaises(ValueError):
            spine.Reader(b'\x04en').string()

    def test_key_time_survives_a_model_json_round_trip(self):
        # 2/30 seconds falls exactly on the boundary of an attack timeline.
        data = struct.pack('>f', 2 / 30)
        value = json.loads(json.dumps(spine.Reader(data).float()))
        self.assertEqual(struct.pack('>f', value), data)

    def test_binary_skeleton_reads_as_spine_json(self):
        data = spine.read_skeleton(skeleton())
        self.assertEqual(data['skeleton']['spine'], '3.8.99')
        self.assertEqual(data['bones'][0]['name'], 'root')
        self.assertEqual(data['slots'][0], {'name': 'slot', 'bone': 'root', 'color': 'ffffffff', 'attachment': 'body', 'blend': 'additive'})
        region = data['skins'][0]['attachments']['slot']['body']
        self.assertEqual((region['type'], region['x'], region['y'], region['width'], region['height'], region['color']), ('region', 1, 2, 20, 30, 'ff8000ff'))
        self.assertEqual(data['animations']['Idle']['bones']['root']['rotate'], [{'time': 0, 'angle': 0, 'curve': [0.25, 0, 0.75, 1]}, {'time': 1, 'angle': 90}])

    def test_other_versions_and_damaged_skeletons_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'Unsupported Spine version 4.1'):
            spine.read_skeleton(skeleton('4.1.00'))
        with self.assertRaisesRegex(ValueError, 'trailing'):
            spine.read_skeleton(skeleton(tail=b'\x00'))
        with self.assertRaisesRegex(ValueError, 'ends early|Invalid count'):
            spine.read_skeleton(skeleton()[:-9])
        self.assertTrue(spine.is_binary_skeleton(skeleton()))
        self.assertFalse(spine.is_binary_skeleton(b'{"skeleton": {}}'))

    def test_atlas_regions_keep_rotation_trim_and_page(self):
        atlas = spine.read_atlas('\npage1.png\nsize: 64,32\nformat: RGBA8888\nfilter: Linear,Linear\nrepeat: none\na\n  rotate: true\n  xy: 2, 4\n  size: 10, 20\n  orig: 12, 24\n  offset: 1, 2\n  index: -1\n\npage2.png\nsize: 16,16\nb\n  rotate: 180\n  xy: 0, 0\n  size: 4, 4\n')
        self.assertEqual([page['name'] for page in atlas['pages']], ['page1.png', 'page2.png'])
        self.assertEqual(atlas['regions'][0], {'name': 'a', 'page': 0, 'rotate': 90, 'index': -1, 'x': 2, 'y': 4, 'width': 10, 'height': 20, 'originalWidth': 12, 'originalHeight': 24, 'offsetX': 1, 'offsetY': 2})
        self.assertEqual((atlas['regions'][1]['page'], atlas['regions'][1]['rotate'], atlas['regions'][1]['originalWidth']), (1, 180, 4))
        # Turns are kept to 0, 90, 180 or 270 degrees.
        turns = [spine.read_atlas(f'\np.png\nsize: 4,4\nr\n  rotate: {value}\n  xy: 0, 0\n  size: 1, 1\n')['regions'][0]['rotate'] for value in ('false', '-90', '360', '450', '270')]
        self.assertEqual(turns, [0, 270, 0, 90, 270])


class LooseMod(unittest.TestCase):
    def setUp(self):
        base = Path(os.environ.get('QAQR_TEST_TMP', tempfile.gettempdir())).resolve()
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.root = Path(self.temp.name) / 'mod'
        self.output = Path(self.temp.name) / 'preview'
        assert self.root.parent.is_relative_to(base)
        files = self.root / 'resources'
        files.mkdir(parents=True)
        from PIL import Image
        (files / 'dyn_illust_char_001_demo.skel').write_bytes(skeleton())
        (files / 'dyn_illust_char_001_demo.atlas').write_text('\ndyn_illust_char_001_demo.png\nsize: 4,4\nbody\n  rotate: false\n  xy: 0, 0\n  size: 4, 4\n')
        Image.new('RGBA', (4, 4), (255, 0, 0, 255)).save(files / 'dyn_illust_char_001_demo.png')
        Image.new('RGB', (2, 2), (128, 0, 0)).save(files / 'dyn_illust_char_001_demo[alpha].png')
        Image.new('RGBA', (3, 3), (0, 0, 255, 255)).save(files / 'illust_char_001_demo.png')
        Image.new('RGBA', (2, 2), (0, 0, 255, 255)).save(files / 'illust_char_001_demob.png')
        Image.new('RGBA', (2, 2), (0, 255, 0, 255)).save(files / 'char_001_demo__texture_glow.png')
        (files / 'voice.wav').write_bytes(b'RIFF\x00\x00\x00\x00WAVE')
        (files / 'build_char_001_demo.skel').write_bytes(skeleton())
        (self.root / 'preview.png').write_bytes(b'not part of the Mod')

    def tearDown(self):
        self.temp.cleanup()

    def test_served_preview_reopens_readers_after_folder_toggle(self):
        import io
        import worker
        name = 'illust_char_001_demo_2.png'
        old = self.root.rename(self.root.with_name('DISABLED_mod'))
        picture = old / 'resources' / name
        picture.write_bytes((old / 'resources' / 'illust_char_001_demo.png').read_bytes())
        answers = io.BytesIO()

        def messages():
            yield json.dumps({'id': 1, 'request': {'action': 'preview-index', 'cacheKey': 'same', 'source': str(old)}}).encode()
            items = json.loads(answers.getvalue())['result']['items']
            item = next(entry['id'] for entry in items if entry['name'] == name)
            old.rename(self.root)
            yield json.dumps({'id': 2, 'request': {'action': 'preview-extract', 'cacheKey': 'same',
                              'source': str(self.root), 'output': str(self.output), 'items': [item]}}).encode()

        with patch.object(sys, 'stdin', SimpleNamespace(buffer=messages())), patch.object(sys, 'stdout', SimpleNamespace(buffer=answers)):
            worker.serve()
        result = json.loads(answers.getvalue().splitlines()[-1])['result']
        item, value = next(iter(result['results'].items()))
        self.assertEqual((self.output / item / value['image']).read_bytes(), (self.root / 'resources' / name).read_bytes())

    def test_raw_and_enhanced_requests_reuse_a_listing_but_keep_their_own_pixels(self):
        import io
        import worker
        from PIL import Image
        name = 'illust_char_001_demo.png'
        Image.new('RGBA', (128, 128), 'red').save(self.root / 'resources' / name)
        answers = io.BytesIO()

        def messages():
            source = str(self.root)
            yield json.dumps({'id': 1, 'request': dict(action='preview-index', cacheKey='demo', source=source)}).encode()
            item = next(it['id'] for it in json.loads(answers.getvalue())['result']['items'] if it['name'] == name)
            for i, enabled in enumerate([False, True, False], 2):
                request = dict(action='preview-extract', cacheKey='demo' if enabled else 'demo-raw', source=source,
                               output=str(self.output / str(i)), enhance=enabled, items=[item])
                yield json.dumps({'id': i, 'request': request}).encode()

        with patch.object(sys, 'stdin', SimpleNamespace(buffer=messages())), patch.object(sys, 'stdout', SimpleNamespace(buffer=answers)), \
                patch('preview.Contents', wraps=preview.Contents) as opened:
            worker.serve()
        self.assertEqual(opened.call_count, 1)
        sizes = [next(iter(json.loads(line)['result']['results'].values()))['width'] for line in answers.getvalue().splitlines()[1:]]
        self.assertEqual(sizes, [128, 256, 128])

    def test_a_transient_missing_picture_leaves_no_finished_item(self):
        request = {'source': str(self.root), 'output': str(self.output)}
        contents = preview.Contents(request)
        item = next(entry for entry in contents.items if entry.get('category') == 'illustration')
        request['items'] = [item['id']]
        picture = self.root / item['source']
        saved = picture.read_bytes()
        picture.unlink()
        self.assertIn('error', preview.extract(request, contents)['results'][item['id']])
        self.assertEqual(list(self.output.iterdir()), [])
        picture.write_bytes(saved)
        self.assertEqual(preview.extract(request, contents)['results'][item['id']]['image'], 'image.png')

    def test_converted_illustration_uses_its_own_mask_and_keeps_embedded_transparency(self):
        from PIL import Image
        folder = self.root / 'legacy'
        folder.mkdir()
        for suffix, alpha in [('2', 255), ('2b', 255), ('winter#4', 80)]:
            stem = 'char_179_cgbird_' + suffix
            Image.new('RGBA', (8, 8), (39, 77, 135, alpha)).save(folder / ('illust_' + stem + '.png'))
            mask = Image.new('RGB', (4, 4), (0 if suffix != '2b' else 255, 255, 0))
            mask.putpixel((3, 3), (255, 0, 0))
            mask.save(folder / ('char_179_cgbird__texture_' + stem + '[alpha].png'))
        request = {'source': str(folder), 'output': str(self.output)}
        contents = preview.Contents(request)
        names = {item['name']: item['id'] for item in contents.items}
        self.assertEqual(set(names), {'illust_char_179_cgbird_2.png', 'illust_char_179_cgbird_winter#4.png'})
        preview.extract(dict(request, items=list(names.values())), contents)
        for name, item in names.items():
            with Image.open(self.output / item / 'image.png') as image:
                self.assertEqual(image.size, (8, 8))
                if 'winter' in name:
                    self.assertEqual(image.getchannel('A').getextrema(), (80, 80))
                else:
                    self.assertEqual(image.getpixel((0, 0)), (39, 77, 135, 0))
                    self.assertEqual(image.getpixel((7, 7)), (39, 77, 135, 255))

    def test_models_pictures_and_audio_are_listed_and_written(self):
        index = preview.index({'source': str(self.root)})
        kinds = {item['name']: (item['kind'], item.get('category')) for item in index['items']}
        # The base chibi has no atlas here and there is no game to take it from: it is not listed.
        # The low-resolution copy of the illustration is left out.
        self.assertEqual(kinds, {'dyn_illust_char_001_demo': ('spine', 'dynamic'), 'illust_char_001_demo.png': ('image', 'illustration'), 'char_001_demo__texture_glow.png': ('image', 'effect'), 'voice.wav': ('audio', None)})
        model = next(item for item in index['items'] if item['name'] == 'dyn_illust_char_001_demo')
        self.assertEqual((model['role'], model['subject']), ('dynamic', 'char_001_demo'))
        self.assertNotIn('borrowed', model)
        by_id = {item['id']: item['name'] for item in index['items']}
        self.assertEqual([by_id[card] for card in index['cardItems']], [model['name'], 'illust_char_001_demo.png'])
        # Files a generated card picture may replace: atlas pages and effect textures.
        self.assertEqual(index['atlasFiles'], ['resources/char_001_demo__texture_glow.png', 'resources/dyn_illust_char_001_demo.png', 'resources/dyn_illust_char_001_demo[alpha].png'])
        # Only card pictures ask whether the root picture is a page (it reads large images).
        # preview.png here is not a picture; a page saved smaller counts as the page it shows.
        self.assertNotIn('previewIsAtlas', index)
        self.assertFalse(preview.index({'source': str(self.root), 'checkPreview': True})['previewIsAtlas'])
        from PIL import Image
        Image.open(self.root / 'resources' / 'char_001_demo__texture_glow.png').resize((8, 8)).save(self.root / 'preview.png')
        self.assertTrue(preview.index({'source': str(self.root), 'checkPreview': True})['previewIsAtlas'])
        ids = [model['id']] + [item['id'] for item in index['items'] if item['kind'] == 'audio']
        results = preview.extract({'source': str(self.root), 'output': str(self.output), 'items': ids})['results']
        written = self.output / model['id']
        description = json.loads((written / 'model.json').read_text(encoding='utf-8'))
        self.assertEqual(description['role'], 'dynamic')
        self.assertEqual(description['skeleton']['slots'][0]['attachment'], 'body')
        self.assertEqual(description['atlas']['pages'][0]['image'], 'page1.png')
        from PIL import Image
        with Image.open(written / 'page1.png') as page:
            # The separate alpha texture is scaled to the page and taken from its red channel.
            self.assertEqual(page.getpixel((0, 0)), (255, 0, 0, 128))
        self.assertEqual(results[ids[1]], {'audio': 'audio.wav', 'type': 'audio/wav'})
        # A finished item is read back, not written again.
        (written / 'page1.png').unlink()
        self.assertEqual(preview.extract({'source': str(self.root), 'output': str(self.output), 'items': [model['id']]})['results'][model['id']]['model'], 'model.json')
        self.assertFalse((written / 'page1.png').exists())

    def test_skinpacks_keep_both_illustrations_and_dynamic_forms_together(self):
        from PIL import Image
        root = self.root / 'skin'
        root.mkdir()
        character = 'char_1041_angel2'
        outfit = character + '_iteration#6'
        extra = character + '__texture_'
        for suffix in ['.png', 'b.png']:
            for stem in ['illust_' + outfit, extra + outfit + '_sp']:
                Image.new('RGB', (4, 4)).save(root / (stem + suffix))
        effect = extra + 'angel2_wing_sp.png'
        Image.new('RGB', (4, 4)).save(root / effect)
        for prefix in ['dyn_illust_', 'sp_dyn_illust_']:
            name = prefix + outfit
            (root / (name + '.skel')).write_bytes(skeleton())
            (root / (name + '.atlas')).write_text(f'\n{name}.png\nsize: 4,4\n')
            Image.new('RGB', (4, 4)).save(root / (name + '.png'))
        listing = preview.index({'source': str(root)})
        art = [i for i in listing['items'] if i.get('subject') == outfit]
        self.assertEqual(len(listing['companions']), 2)
        for copy in listing['companions']:
            self.assertIn(copy['companionOf'], [i['id'] for i in art])
            extracted = preview.extract({'source': str(root), 'output': str(self.output), 'items': [copy['id']]})
            self.assertIn('image', extracted['results'][copy['id']])
        self.assertCountEqual([(i['category'], i.get('special', False)) for i in art],
                              [('illustration', False), ('illustration', True), ('dynamic', False), ('dynamic', True)])
        self.assertEqual(len(listing['items']), 5)
        self.assertCountEqual(listing['cardItems'], [i['id'] for i in art])
        self.assertIn(effect, listing['atlasFiles'])
        self.assertNotIn(extra + outfit + '_sp.png', listing['atlasFiles'])
        self.assertEqual(preview.subject('sp_illust_' + outfit + '.png'), outfit)

    def test_story_and_cg_use_managed_bindings_without_preview_files(self):
        from PIL import Image
        inputs = self.root / 'bound'
        inputs.mkdir()
        bindings = []
        for i, (bundle, label) in enumerate([
            ('avg/imgs/pack.ab', 'bg_sky'), ('avg/imgs/pack.ab', 'avg_0_1'),
            ('avg/images/74_i01.ab', '74_i01'), ('avg/characters/avg_npc_005.ab', 'avg_npc_005'),
            ('avg/characters/avg_npc_005.ab', 'avg_npc_005[alpha]'),
        ]):
            file = f'{i}.png'
            Image.new('RGB', (2, 3), (50 + i, 10, 5)).save(inputs / file)
            bindings.append({'file': file, 'bundle': bundle, 'target': f'{Path(bundle).stem}__texture_{label}.png'})
        request = {'source': str(inputs), 'bindings': bindings}
        result = preview.index(request)
        items = {item['name']: item for item in result['items']}
        self.assertEqual({name: item['category'] for name, item in items.items()},
                         {'avg_npc_005.png': 'storyPortrait', 'avg_0_1.png': 'cg', '74_i01.png': 'cg', 'bg_sky.png': 'background'})
        self.assertEqual(result['atlasFiles'], [])
        self.assertEqual(result['cardItems'][-1], items['bg_sky.png']['id'])
        npc = items['avg_npc_005.png']
        self.assertEqual(npc['bundle'], 'avg/characters/avg_npc_005.ab')
        cg = items['avg_0_1.png']
        preview.extract(dict(request, output=str(self.output), items=[npc['id'], cg['id']]))
        with Image.open(self.output / npc['id'] / 'image.png') as image:
            self.assertEqual(image.getpixel((0, 0)), (53, 10, 5, 54))
        self.assertEqual((self.output / cg['id'] / 'image.png').read_bytes(), (inputs / '1.png').read_bytes())
        self.assertEqual(len(list(inputs.iterdir())), 5)

    def test_bound_portrait_reads_only_the_selected_bundles_layout(self):
        from PIL import Image
        base = Path(self.temp.name)
        game = base / 'game'
        directory = game / 'Arknights_Data/StreamingAssets/AB/Windows/avg/characters'
        directory.mkdir(parents=True)
        exe = game / 'Arknights.exe'
        exe.touch()
        inputs = self.root / 'portraits'
        inputs.mkdir()
        bindings = []
        for name in ['avg_npc_001', 'avg_npc_002']:
            (directory / (name + '.ab')).touch()
            for i, label in enumerate([name + '$1', '1$1', '2$1']):
                file = f'{name}-{i}.png'
                Image.new('RGBA', (4, 4), (10, 20, 30 + i, 255)).save(inputs / file)
                bindings.append({'file': file, 'bundle': f'avg/characters/{name}.ab', 'target': f'{name}__texture_{label}.png'})
        pointer = lambda oid: {'m_FileID': 0, 'm_PathID': oid}
        objects, records, sprites = {}, [], []
        for i, label in enumerate(['avg_npc_002$1', '1$1', '2$1']):
            objects[10+i] = Objects.Obj(10+i, 'Texture2D')
            objects[20+i] = Objects.Obj(20+i, 'Sprite', {'m_RD': {'texture': pointer(10+i)}}, name=label)
            sprites.append({'sprite': pointer(20+i), 'isWholeBody': i == 2})
            records.append({'target': bindings[3+i]['target'], 'object': objects[10+i]})
        group = {'sprites': sprites, 'facePos': {'x': 15, 'y': 16}, 'faceSize': {'x': 8, 'y': 9}}
        objects[1] = Objects.Obj(1, 'MonoBehaviour', {'spriteGroups': [group]})
        env = SimpleNamespace(assets=[SimpleNamespace(objects=objects)])
        request = {'source': str(inputs), 'gamePath': str(exe), 'bindings': bindings}
        with patch('worker.bundle_records', return_value=(records, [], [], env)) as read:
            contents = preview.Contents(request)
            index = preview.index(request, contents)
            read.assert_not_called()
            self.assertEqual([entry['name'] for entry in index['items']], ['avg_npc_001', 'avg_npc_002'])
            item = index['cardItems'][1]
            result = preview.extract(dict(request, output=str(self.output), items=[item]), contents)['results'][item]
            read.assert_called_once_with(directory / 'avg_npc_002.ab', return_env=True)
        variant, = result['variants']
        self.assertEqual(variant['face'], {'x': 15, 'y': 16, 'width': 8, 'height': 9})
        self.assertEqual([(face['number'], face['whole']) for face in variant['expressions']], [(1, False), (2, True)])
        # The figure of the Mod is 4 pixels wide. In a game figure of 40 its face lies ten times further.
        objects[21-1].tree['m_Rect'] = {'width': 40, 'height': 80}
        groups = preview.portrait_groups({'spriteGroups': [group]}, preview.resolver(objects))
        scaled, = contents.write_portrait(self.output, groups, lambda sprite, alpha, output: (4, 4))['variants']
        self.assertEqual(scaled['face'], {'x': 1.5, 'y': 0.8, 'width': 0.8, 'height': 0.45})
        self.assertEqual((self.output / item / variant['image']).read_bytes(), (inputs / 'avg_npc_002-0.png').read_bytes())
        # Legacy single groups use plain numbers, capitalised placement fields and detached masks.
        objects[21].name = '1'
        sprites[1]['alphaTex'] = pointer(11)
        legacy = {'sprites': sprites[:2], 'FacePos': {}, 'FaceSize': {'x': 4, 'y': 4}}
        group, = preview.portrait_groups(legacy, preview.resolver(objects))
        self.assertEqual(group[3][0], (1, objects[21], objects[11], False))

    def test_full_figure_expressions_share_one_variant_even_without_whole_body_flags(self):
        sprites = {i: Objects.Obj(i, 'Sprite', name=f'char_001_demo_{i}') for i in [1, 2, 10]}
        entries = [{'sprite': {'m_FileID': 0, 'm_PathID': i}, 'isWholeBody': False} for i in [1, 10, 2]]
        group = {'sprites': entries, 'FacePos': {'x': -1, 'y': -1}, 'FaceSize': {'x': 0, 'y': 0}}
        _, body, _, faces = preview.portrait_groups(group, preview.resolver(sprites))[0]
        self.assertIs(body, sprites[1])
        self.assertEqual([(number, whole) for number, _, _, whole in faces], [(2, True), (10, True)])
        self.assertEqual(len(preview.portrait_groups({'spriteGroups': [group, group]}, preview.resolver(sprites))), 2)

    def test_single_facing_chibi_uses_the_materials_bound_page_not_the_same_named_art(self):
        from PIL import Image
        base = Path(self.temp.name)
        game = base / 'game'
        directory = game / 'Arknights_Data/StreamingAssets/AB/Windows/skinpack'
        directory.mkdir(parents=True)
        exe = game / 'Arknights.exe'
        exe.touch()
        (directory / 'char_001_demo.ab').touch()
        inputs = self.root / 'battle'
        inputs.mkdir()
        name = 'char_001_demo_boc#4'
        target = 'char_001_demo__texture_' + name
        bindings = []
        for index, (file, color) in enumerate([(target, 'red'), (target + '[alpha]', 'gray'), ('illust_' + name, 'blue')]):
            path = f'{index}.png'
            Image.new('RGBA', (4, 4), color).save(inputs / path)
            bindings.append({'file': path, 'target': file + '.png', 'bundle': 'skinpack/char_001_demo.ab'})
        pointer = lambda oid: {'m_FileID': 0, 'm_PathID': oid}
        objects = {
            1: Objects.Obj(1, 'MonoBehaviour', {'skeletonJSON': pointer(2), 'atlasAssets': [pointer(3)]}),
            2: Objects.Obj(2, 'TextAsset'),
            3: Objects.Obj(3, 'MonoBehaviour', {'atlasFile': pointer(4), 'materials': [pointer(5)]}),
            4: Objects.Obj(4, 'TextAsset'),
            5: Objects.Obj(5, 'Material', {'m_SavedProperties': {'m_TexEnvs': [('_MainTex', {'m_Texture': pointer(6)}), ('_AlphaTex', {'m_Texture': pointer(7)})]}}),
            6: Objects.Obj(6, 'Texture2D', name=name), 7: Objects.Obj(7, 'Texture2D', name=name + '[alpha]'),
            8: Objects.Obj(8, 'Texture2D', name=name),
        }
        objects[2].read = lambda: SimpleNamespace(m_Name=name + '.skel', m_Script=skeleton())
        objects[4].read = lambda: SimpleNamespace(m_Name=name + '.atlas', m_Script='\npage.png\nsize: 4,4\nbody\n  rotate: false\n  xy: 0, 0\n  size: 4, 4\n')
        records = [{'target': item['target'], 'object': objects[6+i]} for i, item in enumerate(bindings)]
        env = SimpleNamespace(assets=[SimpleNamespace(objects=objects)])
        request = {'source': str(inputs), 'gamePath': str(exe), 'bindings': bindings}
        with patch('worker.bundle_records', return_value=(records, [], [], env)):
            contents = preview.Contents(request)
        model, art = contents.items
        self.assertEqual((model['role'], model['subject'], model['borrowed']), ('battle', name, True))
        self.assertEqual((art['category'], art['subject']), ('illustration', name))
        self.assertEqual(contents.atlas_files, {'0.png', '1.png'})
        result = preview.extract(dict(request, output=str(self.output), items=[model['id'], art['id']]), contents)['results']
        self.assertEqual(result[model['id']]['origins'], {'skeleton': 'game', 'atlas': 'game', 'pages': ['mod']})
        with Image.open(self.output / model['id'] / 'page1.png') as page:
            self.assertEqual(page.getpixel((0, 0)), (255, 0, 0, 128))
        self.assertEqual((self.output / art['id'] / 'image.png').read_bytes(), (inputs / '2.png').read_bytes())

        # A converted base Mod can contain just one full RGBA page, with
        # a different size than the original and no separate alpha file.
        build = 'build_' + name
        bindings[0]['target'] = records[0]['target'] = build + '.png'
        objects[2].read = lambda: SimpleNamespace(m_Name=build + '.skel', m_Script=skeleton())
        Image.new('RGBA', (8, 8), (230, 145, 32, 96)).save(inputs / '0.png')
        with patch('worker.bundle_records', return_value=(records, [], [], env)):
            contents = preview.Contents(dict(request, bindings=bindings[:1]))
        model, = [item for item in contents.items if item['kind'] == 'spine']
        self.assertEqual((model['role'], model['borrowed'], model['source']), ('build', True, '0.png'))
        self.assertFalse(any(item['kind'] == 'image' and item['source'] == '0.png' for item in contents.items))
        result = preview.extract(dict(request, output=str(self.output / 'build'), items=[model['id']]), contents)['results']
        self.assertEqual(result[model['id']]['origins'], {'skeleton': 'game', 'atlas': 'game', 'pages': ['mod']})
        with Image.open(self.output / 'build' / model['id'] / 'page1.png') as page:
            self.assertEqual(page.getpixel((0, 0)), (230, 145, 32, 96))

    def test_straight_pages_can_have_black_padding_and_bright_edges(self):
        from PIL import Image
        page = Image.new('RGBA', (20, 20))
        page.paste((48, 32, 17, 64), (0, 0, 10, 10))
        self.assertFalse(preview.has_straight_alpha(page))
        page.paste((224, 192, 144, 64), (0, 0, 10, 10))
        self.assertTrue(preview.has_straight_alpha(page))

    def test_a_busy_preview_directory_retries_publication_without_decoding_twice(self):
        request = {'source': str(self.root), 'output': str(self.output)}
        contents = preview.Contents(request)
        item = next(entry['id'] for entry in contents.items if entry['kind'] == 'image')
        replace = os.replace
        def publish(source, target):
            if rename.call_count == 1:
                raise PermissionError('busy')
            return replace(source, target)
        with patch('preview.os.replace', side_effect=publish) as rename, patch('time.sleep'), \
                patch.object(contents, 'write_picture', wraps=contents.write_picture) as decode:
            preview.extract(dict(request, items=[item]), contents)
        self.assertEqual(rename.call_count, 2)
        decode.assert_called_once()
        self.assertTrue((self.output / item / 'image.png').is_file())

    def test_requests_outside_the_listing_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'Invalid preview selection'):
            preview.extract({'source': str(self.root), 'output': str(self.output), 'items': ['../x']})
        with self.assertRaisesRegex(ValueError, 'outside the Mod'):
            preview.extract({'source': str(self.root), 'output': str(self.root / 'out'), 'items': ['0' * 16]})
        self.assertEqual(preview.extract({'source': str(self.root), 'output': str(self.output), 'items': ['0' * 16]})['results']['0' * 16], {'error': 'missing'})


class Names(unittest.TestCase):
    def test_theme_gallery_matches_the_sprite_and_its_folder_not_object_order(self):
        icon, banner = (SimpleNamespace(type=SimpleNamespace(name='Sprite')) for _ in range(2))
        def entry(folder, name, oid):
            return ('dyn/arts/ui/hometheme/' + folder + '/' + name + '.png', {'asset': {'m_PathID': oid}})
        rows = [entry('previewitem', 'tm_test', 1), entry('artmagazinediyitem', 'tm_test', 2),
                entry('previewitem', 'tm_test', 3), entry('previewitem', 'tm_other', 1)]
        bundle = SimpleNamespace(type=SimpleNamespace(name='AssetBundle'), read_typetree=lambda: {'m_Container': rows})
        texture = SimpleNamespace(type=SimpleNamespace(name='Texture2D'))
        assets = [SimpleNamespace(objects={0: bundle, 1: banner, 2: icon, 3: texture})]
        with patch('UnityPy.load', return_value=SimpleNamespace(assets=assets)):
            art = preview.theme_art(Path(__file__), (10, 1))
        self.addCleanup(preview.theme_art.cache_clear)
        self.assertIs(art['tm_test', 'themePreview'], banner)
        self.assertIs(art['tm_test', 'themeIcon'], icon)

    def test_models_are_named_by_role_and_outfit(self):
        cases = {'dyn_illust_char_2023_ling_nian#12': ('dynamic', 'char_2023_ling_nian#12'), 'dyn_illust_char_2023_ling_nian_Start#12': ('entrance', 'char_2023_ling_nian#12'),
                 'dyn_illust_char_113_cqbw_epoque#7_Start': ('entrance', 'char_113_cqbw_epoque#7'), 'dyn_portrait_char_002_amiya': ('portrait', 'char_002_amiya'),
                 'front_char_003_kalts_boc#6': ('front', 'char_003_kalts_boc#6'), 'build_char_002_amiya': ('build', 'char_002_amiya'), 'enemy_1007_slime': ('other', 'enemy_1007_slime')}
        self.assertEqual({name: (preview.role(name), preview.subject(name)) for name in cases}, cases)


class Objects:
    """Just enough of UnityPy's objects for the camera of a dynamic illustration."""
    class Obj:
        def __init__(self, path_id, kind, tree=None, name=''):
            self.path_id, self.type, self.tree, self.name = path_id, type('T', (), {'name': kind}), tree or {}, name
        def read_typetree(self):
            return self.tree
        def read(self):
            return type('D', (), {'m_Name': self.name})


class PictureMasks(unittest.TestCase):
    @staticmethod
    def texture(oid, name, size):
        obj = Objects.Obj(oid, 'Texture2D')
        obj.read = lambda: SimpleNamespace(m_Name=name, m_Width=size[0], m_Height=size[1])
        return obj

    @staticmethod
    def link(oid, main, mask=None, kind='Material'):
        pointer = lambda value: {'m_FileID': 0, 'm_PathID': value or 0}
        if kind == 'Sprite':
            return Objects.Obj(oid, kind, {'m_RD': {'texture': pointer(main), 'alphaTexture': pointer(mask)}})
        env = [('_MainTex', {'m_Texture': pointer(main)}), ('_AlphaTex', {'m_Texture': pointer(mask)})]
        return Objects.Obj(oid, kind, {'m_SavedProperties': {'m_TexEnvs': env}})

    def check_pairs(self, entries, expected, excluded=()):
        for order in (entries, reversed(entries)):
            objects = {obj.path_id: obj for obj in order}
            pairs, _ = preview.bundle_picture_pairs(objects, preview.resolver(objects), set(excluded))
            self.assertEqual({main: mask.path_id for main, mask in pairs.items()}, expected)

    def test_material_bindings_survive_missing_spine_metadata_and_different_sizes(self):
        # Same-named battle and illustration textures. Only the Sprite represents
        # the picture, even when the skeleton isn't available to claim its pages.
        entries = [self.texture(1, 'char_skin', (2100, 2100)), self.link(2, 1, kind='Sprite'),
                   self.texture(3, 'char_skin', (512, 512)), self.texture(4, 'char_skin[alpha]', (512, 512)),
                   self.link(5, 3, 4)]
        self.check_pairs(entries, {})
        self.check_pairs(entries + [self.texture(6, 'char_skin[alpha]', (1024, 1024)), self.link(7, 1, 6)], {1: 6})

    def test_explicit_sprite_mask_is_scaled_before_the_sprite_is_cropped(self):
        from PIL import Image
        from UnityPy.export import SpriteHelper

        class Sprite(SimpleNamespace):
            image = property(SpriteHelper.get_image_from_sprite)

        def texture(oid, size, top, bottom):
            image = Image.new('RGBA', (size, size), bottom)
            image.paste(top, (0, 0, size, size // 2))
            return SimpleNamespace(path_id=oid, read=lambda: SimpleNamespace(m_Width=size, m_Height=size, image=image))

        colour = texture(1, 8, (2, 3, 4, 255), (42, 13, 12, 255))
        alpha = texture(2, 4, (123, 0, 0, 255), (56, 0, 0, 255))
        render = SimpleNamespace(texture=colour, alphaTexture=alpha, settingsRaw=2,
                                 textureRect=SimpleNamespace(x=2, y=4, width=4, height=4))
        data = Sprite(m_RD=render, m_AtlasTags=[], m_SpriteAtlas=None, assets_file=SimpleNamespace(_cache={}))
        sprite = SimpleNamespace(read=lambda: data, read_typetree=lambda: {})
        with patch('worker.texture_picture', side_effect=lambda tex: tex.image):
            picture = preview.sprite_canvas(sprite)
        self.assertEqual(picture.size, (4, 4))
        self.assertEqual(picture.getpixel((0, 0)), (2, 3, 4, 123))
        self.assertEqual(picture.getpixel((0, 3)), (2, 3, 4, 106))

    def test_name_fallback_requires_one_unclaimed_pair_of_the_same_dimensions(self):
        main = self.texture(1, 'art', (8, 4))
        mask = self.texture(2, 'art[alpha]', (8, 4))
        self.check_pairs([main, mask], {1: 2})
        self.check_pairs([main, self.texture(3, 'art_alpha', (8, 8))], {})
        self.check_pairs([main, mask, self.texture(3, 'art_alpha', (8, 4))], {})
        self.check_pairs([main, mask, self.texture(3, 'art', (8, 4))], {})
        self.check_pairs([main, mask], {}, excluded={2})
        other = self.texture(3, 'other', (8, 4))
        self.check_pairs([main, mask, other, self.link(4, 3, 2)], {3: 2})
        self.check_pairs([main, mask, other, self.link(4, 3, 2, 'Sprite')], {})
        self.check_pairs([main, mask, other, self.link(4, 3, 2), self.link(5, 3, 1)], {})


class Camera(unittest.TestCase):
    def test_the_game_camera_frames_the_illustration(self):
        pointer = lambda value: {'m_FileID': 0, 'm_PathID': value}
        objects = {1: Objects.Obj(1, 'TextAsset', name='dyn_illust_char_001_demo.skel'), 2: Objects.Obj(2, 'MonoBehaviour', {'skeletonJSON': pointer(1), 'scale': 0.01}),
                   3: Objects.Obj(3, 'MonoBehaviour', {'skeletonDataAsset': pointer(2), 'm_GameObject': pointer(4)}), 4: Objects.Obj(4, 'GameObject', {'m_Component': [{'component': pointer(5)}]}),
                   5: Objects.Obj(5, 'Transform', {'m_LocalPosition': {'x': 1.0, 'y': -2.0}}),
                   6: Objects.Obj(6, 'MonoBehaviour', {'_cameraSize': 10.24, '_skeleton': pointer(3), '_maxSize': {'x': 2048, 'y': 2048}, '_adjustes': [{'size': {'x': 2048}, 'offset': {'x': 0, 'y': 0}}]})}
        trees = {oid: obj.tree for oid, obj in objects.items() if obj.type.name == 'MonoBehaviour'}
        # 2048 texture pixels show 20.48 world units = 2048 skeleton units; the screen shows 1920x1080 of them,
        # around the holder's origin seen from the skeleton (-100, 200).
        self.assertEqual([round(value, 3) for value in preview.camera_views(objects, trees, preview.resolver(objects))[1]], [-1060.0, -340.0, 860.0, 740.0])


def flatbuffer_words(entries):
    """A CharWordTable with (key, word key, voice id, title) entries, laid out front to back."""
    out = bytearray(4)
    def align():
        out.extend(bytes(-len(out) % 4))
    def string(value):
        align()
        position = len(out)
        data = value.encode('utf-8')
        out.extend(struct.pack('<I', len(data)) + data + b'\x00')
        return position
    def table(fields, size):
        align()
        vtable = len(out)
        out.extend(struct.pack('<HH', 4 + 2 * len(fields), 4 + 4 * size) + b''.join(struct.pack('<H', value) for value in fields))
        align()
        position = len(out)
        out.extend(struct.pack('<i', position - vtable) + bytes(4 * size))
        return position
    def point(at, target):
        struct.pack_into('<I', out, at, target - at)
    root = table([4], 1)
    align()
    vector = len(out)
    out.extend(struct.pack('<I', len(entries)) + bytes(4 * len(entries)))
    point(root + 4, vector)
    for index, (key, word_key, voice_id, title) in enumerate(entries):
        entry = table([4, 8], 2)
        point(vector + 4 + 4 * index, entry)
        point(entry + 4, string(key))
        word = table([0, 4, 0, 8, 0, 12], 3)
        point(entry + 8, word)
        point(word + 4, string(word_key))
        point(word + 8, string(voice_id))
        point(word + 12, string(title))
    struct.pack_into('<I', out, 0, root)
    return bytes(128) + bytes(out)


class VoiceTitles(unittest.TestCase):
    def test_titles_are_read_from_the_word_table(self):
        import gamedata
        data = flatbuffer_words([('char_002_amiya_CN_001', 'char_002_amiya', 'CN_001', '任命助理'), ('char_003_kalts_boc#6_CN_002', 'char_003_kalts_boc#6', 'CN_002', '交谈1')])
        fb = gamedata.FlatBuffer(data[128:])
        root = fb.u32(0)
        words = [fb.table(entry, 1) for entry in fb.vector(root, gamedata.CHAR_WORDS)]
        self.assertEqual([(fb.string(word, gamedata.WORD_KEY), fb.string(word, gamedata.VOICE_ID), fb.string(word, gamedata.VOICE_TITLE)) for word in words],
                         [('char_002_amiya', 'CN_001', '任命助理'), ('char_003_kalts_boc#6', 'CN_002', '交谈1')])


if __name__ == '__main__':
    unittest.main()


def fsb5_bank(packets, crc, samples, codec=15, channels=1):
    """One sound: header, sample header with its Vorbis setup CRC chunk, then size-prefixed packets."""
    data = b''.join(struct.pack('<H', len(packet)) + packet for packet in packets)
    chunk = struct.pack('<I', (4 << 1) | (11 << 25)) + struct.pack('<I', crc)
    sample = struct.pack('<Q', 1 | (8 << 1) | ((channels - 1) << 5) | (samples << 34)) + chunk
    header = b'FSB5' + struct.pack('<6I', 1, 1, len(sample), 0, len(data), codec) + bytes(32)
    return header + sample + data


def ogg_pages(data):
    import fsb5
    pages, position = [], 0
    while position < len(data):
        assert data[position:position + 4] == b'OggS'
        count = data[position + 26]
        lacing = data[position + 27:position + 27 + count]
        size = 27 + count + sum(lacing)
        page = bytearray(data[position:position + size])
        crc = struct.unpack_from('<I', page, 22)[0]
        page[22:26] = bytes(4)
        assert fsb5.ogg_crc(page) == crc
        pages.append((struct.unpack_from('<q', page, 6)[0], page[5], bytes(lacing), bytes(page[27 + count:])))
        position += size
    return pages


class FmodVorbis(unittest.TestCase):
    def test_vorbis_clips_become_ogg_with_their_setup_header_and_length(self):
        import fsb5
        crc, setup = next((crc, setup) for crc, setup in fsb5.setup_headers().items() if len(fsb5.long_modes(setup, 1)) == 2)
        modes = fsb5.long_modes(setup, 1)
        packets = [bytes([mode << 1]) + bytes(size) for mode, size in ((0, 10), (1, 300), (1, 20), (0, 5))]
        blocks = [2048 if modes[packet[0] >> 1] else 256 for packet in packets]
        granules = [0]
        for previous, block in zip(blocks, blocks[1:]):
            granules.append(granules[-1] + (block + previous) // 4)
        samples = granules[-1] - 7
        suffix, data = fsb5.decode(fsb5_bank(packets, crc, samples))
        self.assertEqual(suffix, '.ogg')
        pages = ogg_pages(data)
        self.assertTrue(pages[0][3].startswith(b'\x01vorbis'))
        self.assertTrue(pages[1][3].startswith(b'\x03vorbis') and pages[1][3].endswith(setup))
        self.assertEqual(pages[0][1], 2)
        self.assertEqual(pages[-1][1] & 4, 4)
        # The final page trims the last block to the clip's true length.
        self.assertEqual(pages[-1][0], samples)
        body = b''.join(page[3] for page in pages[2:])
        self.assertEqual(body, b''.join(packets))

    def test_unknown_setups_and_other_codecs_are_left_undecoded(self):
        import fsb5
        unknown = next(value for value in range(1, 1 << 32) if value not in fsb5.setup_headers())
        self.assertEqual(fsb5.decode(fsb5_bank([b'\x00\x00'], unknown, 10)), (None, 'vorbisSetup'))
        self.assertEqual(fsb5.decode(fsb5_bank([b'\x00\x00'], unknown, 10, codec=2)), (None, 'codec'))
