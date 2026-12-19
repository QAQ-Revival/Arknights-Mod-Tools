"""What a Mod holds, read for the manager's preview.

`preview-index` lists the Mod's contents: Spine models put together from their
skeleton, atlas and page textures, pictures with their separate alpha merged,
story portraits with their faces, audio, text, and every object of each bundle.
`preview-extract` writes the listed items the manager asks for, each into a new
directory of its own: plain JSON, PNG and audio files the manager shows as they
are. A loose Mod that replaces only some files of a model borrows the rest from
the current game bundle (read only).
"""
import hashlib
import json
import os
import re
import shutil
from pathlib import Path, PurePosixPath

import fsb5
import spine
from pc_layout import CHARACTER, current_bundles, game_roots, logical_path, read_bindings, relative_path, requested_bundles

MAX_LOOSE = 256 * 1024 * 1024
MAX_TEXT = 2 * 1024 * 1024
MAX_PIXELS = 64 * 1024 * 1024
AUDIO_EXTS = {'.wav': 'audio/wav', '.ogg': 'audio/ogg', '.mp3': 'audio/mpeg', '.m4a': 'audio/mp4'}
TEXT_EXTS = {'.txt', '.json', '.ini'}
ALPHA = re.compile(r'(?:\[alph[ae]\]|_alpha)$', re.I)
PAGE = re.compile(r'__page(\d+)$', re.I)
ATLAS = re.compile(r'__atlas(\d+)$', re.I)


def item_id(*parts):
    return hashlib.sha256('\0'.join(map(str, parts)).encode('utf-8')).hexdigest()[:16]


def key(name):
    return name.casefold().replace('#', '_').replace('@', '_')


def category(name):
    """The kind of model or picture a resource name stands for, as the manager labels it."""
    name = key(name)
    if '__texture_' in name:
        return 'effect'
    if re.match(r'^(?:sp_|entry_)?dyn_(?:illust|portrait|entrance)_', name):
        return 'dynamic'
    if re.match(r'^(?:front|back|build)_(?:char|token|trap)_', name) or re.match(r'^char_\d+_[a-z0-9]+(?:_[a-z0-9]+_?\d*)?$', name):
        return 'chibi'
    if 'enemy_' in name:
        return 'enemy'
    if name.startswith(('token_', 'trap_')):
        return 'summon'
    if re.match(r'^(?:illust_)?char_', name):
        return 'illustration'
    if name.startswith('avg_'):
        return 'storyPortrait'
    return 'other'


class Resource:
    """A file of the Mod, or an object of a bundle, under the name the game knows it by."""

    def __init__(self, name, source, origin='mod', file=None, obj=None, alpha=None, bundle=None):
        self.name, self.source, self.origin, self.file, self.obj, self.alpha, self.bundle = name, source, origin, file, obj, alpha, bundle

    def data(self):
        if self.file is not None:
            if self.file.stat().st_size > MAX_LOOSE:
                raise ValueError('File is too large')
            return self.file.read_bytes()
        script = self.obj.read().m_Script
        return script.encode('utf-8', 'surrogateescape') if isinstance(script, str) else bytes(script)

    def picture(self):
        from PIL import Image
        if self.file is not None:
            with Image.open(self.file) as image:
                if image.width * image.height > MAX_PIXELS:
                    raise ValueError('Texture is too large')
                picture = image.convert('RGBA')
        else:
            from worker import texture_picture
            data = self.obj.read()
            if data.m_Width * data.m_Height > MAX_PIXELS:
                raise ValueError('Texture is too large')
            picture = texture_picture(data).convert('RGBA')
        if self.alpha is not None:
            # Unity's split alpha keeps the alpha in the red channel of a second texture.
            alpha = self.alpha.picture().getchannel('R')
            if alpha.size != picture.size:
                alpha = alpha.resize(picture.size, Image.Resampling.BILINEAR)
            picture.putalpha(alpha)
        return picture


def save_png(picture, file):
    picture.save(file, format='PNG', compress_level=1)


def skeleton_data(resource):
    data = resource.data()
    if resource.name.lower().endswith('.json') or data[:1] in (b'{', b'\xef'):
        return spine.read_json_skeleton(data)
    return spine.read_skeleton(data)


def pair_alpha(resources):
    """Pictures by name, each with its separate alpha texture."""
    pictures = {}
    alphas = {}
    for resource in resources:
        stem = PurePosixPath(resource.name).stem
        bare = ALPHA.sub('', stem)
        (alphas if bare != stem else pictures)[key(bare)] = resource
    for name, resource in pictures.items():
        if resource.alpha is None and name in alphas:
            resource.alpha = alphas.pop(name)
    return pictures, alphas


class Contents:
    def __init__(self, request):
        self.root = Path(request['source']).resolve(strict=True)
        self.roots = game_roots(request.get('gamePath'))
        self.items = []
        self.makers = {}
        self.warnings = []
        from worker import safe_name, source_files
        inputs = source_files(self.root)
        known = set(inputs)
        bindings = read_bindings(self.root, known=known)
        # The manager keeps the bindings of converted copies in its own store and passes them on.
        supplied = request.get('bindings') or []
        if not isinstance(supplied, list) or len(supplied) > 20000:
            raise ValueError('Invalid resource bindings')
        for item in supplied:
            file = self.root / relative_path(item['file'])
            if file in known:
                bindings.setdefault(file, {'bundle': relative_path(item['bundle']), 'target': safe_name(item['target'])})
        loose = []
        self.bundles = []
        for file in inputs:
            relative = file.relative_to(self.root).as_posix()
            if file.suffix.lower() in ('.ab', '.bundle', '.unity3d'):
                self.bundles.append((relative, file))
                continue
            binding = bindings.get(file, {})
            loose.append(Resource(binding.get('target', file.name), relative, file=file, bundle=binding.get('bundle')))
        if len(self.bundles) > 100:
            raise ValueError('Too many bundles in one Mod')
        self.add_loose(loose)
        for relative, file in self.bundles:
            try:
                self.add_bundle(relative, file)
            except Exception as error:
                self.warnings.append({'code': 'bundleUnreadable', 'file': relative, 'detail': str(error)[:240]})

    def add(self, item, maker):
        if item['id'] in self.makers:
            return
        self.items.append(item)
        self.makers[item['id']] = maker

    # Loose files: models by the names the tools give them, the rest by type.
    def add_loose(self, resources):
        skeletons, atlases, textures, others = {}, {}, [], []
        for resource in resources:
            suffix = PurePosixPath(resource.name).suffix.lower()
            stem = PurePosixPath(resource.name).stem
            if suffix == '.skel' or (suffix == '.json' and re.match(r'^(?:(?:sp_|entry_)?dyn_|front_|back_|build_)', resource.name, re.I)):
                skeletons[key(stem)] = resource
            elif suffix == '.atlas':
                atlases[key(stem)] = resource
            elif suffix == '.png':
                textures.append(resource)
            else:
                others.append(resource)
        pictures, alphas = pair_alpha(textures)
        used = set()
        for name in sorted(set(skeletons) | {ATLAS.sub('', atlas) for atlas in atlases}):
            model_atlases = sorted((atlas for atlas in atlases if atlas == name or ATLAS.sub('', atlas) == name), key=lambda atlas: int(ATLAS.search(atlas).group(1)) if ATLAS.search(atlas) else 0)
            pages = {atlas: sorted((page for page in pictures if page == atlas or PAGE.sub('', page) == atlas), key=lambda page: int(PAGE.search(page).group(1)) if PAGE.search(page) else 0) for atlas in model_atlases}
            label = skeletons[name].name if name in skeletons else atlases[model_atlases[0]].name
            parts = {'skeleton': skeletons.get(name), 'atlases': [(atlases[atlas], [pictures[page] for page in pages[atlas]]) for atlas in model_atlases]}
            used.update(page for names in pages.values() for page in names)
            bundle = next((resource.bundle for resource in [parts['skeleton'], *(atlas for atlas, _ in parts['atlases'])] if resource is not None and resource.bundle), None)
            self.add_model(PurePosixPath(label).stem, parts, bundle, 'loose:' + name)
        for name, resource in sorted(pictures.items()):
            if name in used:
                continue
            self.add_picture(resource)
        for resource in alphas.values():
            self.add_picture(resource)
        for resource in others:
            suffix = PurePosixPath(resource.name).suffix.lower()
            if suffix in AUDIO_EXTS:
                self.add({'id': item_id('audio', resource.source), 'kind': 'audio', 'name': resource.name, 'source': resource.source, 'origin': 'mod'}, lambda out, resource=resource, suffix=suffix: self.write_audio(out, resource.data(), suffix))
            elif suffix in TEXT_EXTS:
                self.add({'id': item_id('text', resource.source), 'kind': 'text', 'name': resource.name, 'source': resource.source, 'origin': 'mod'}, lambda out, resource=resource: self.write_text(out, resource.data()))

    def add_picture(self, resource, kind='image'):
        self.add({'id': item_id(kind, resource.source, resource.name), 'kind': kind, 'name': resource.name, 'category': category(resource.name), 'source': resource.source, 'origin': resource.origin, 'alpha': resource.alpha is not None},
                 lambda out: self.write_picture(out, resource))

    def add_model(self, label, parts, bundle, identity):
        """A Spine model; parts the Mod leaves out come from the game bundle it replaces."""
        missing = parts['skeleton'] is None or not parts['atlases'] or any(not pages for _, pages in parts['atlases'])
        item = {'id': item_id('spine', identity), 'kind': 'spine', 'name': label, 'category': category(label), 'source': (parts['skeleton'] or parts['atlases'][0][0]).source, 'origin': 'mod'}
        if missing:
            item['borrowed'] = True
        self.add(item, lambda out: self.write_model(out, self.complete(label, parts, bundle) if missing else parts))

    def complete(self, label, parts, bundle):
        records = self.game_resources(label, bundle)
        found = {key(resource.name): resource for resource in records}
        pictures, _ = pair_alpha(records)
        name = key(label)
        skeleton = parts['skeleton'] or found.get(name + '.skel') or found.get(name + '.json')
        atlases = parts['atlases']
        if not atlases:
            atlas_names = sorted((value for value in found if value.endswith('.atlas') and (value[:-6] == name or ATLAS.sub('', value[:-6]) == name)))
            atlases = [(found[value], []) for value in atlas_names]
        completed = []
        for atlas, pages in atlases:
            stem = key(PurePosixPath(atlas.name).stem)
            if not pages:
                pages = [pictures[page] for page in sorted(page for page in pictures if page == stem or PAGE.sub('', page) == stem)]
            completed.append((atlas, pages))
        if skeleton is None or not completed or any(not pages for _, pages in completed):
            raise ValueError('The Mod and the current game do not hold this whole model')
        return {'skeleton': skeleton, 'atlases': completed}

    def game_resources(self, label, bundle):
        if not self.roots:
            raise ValueError('The game path is needed for the parts this Mod leaves out')
        from worker import bundle_records
        if bundle:
            sources = requested_bundles(self.roots, [bundle])
        else:
            ids = {match.lower() for match in CHARACTER.findall(label)}
            sources = current_bundles(self.roots, ids, [label + '.skel']) if ids else []
        resources = []
        for relative, file in sources:
            records, _, _ = bundle_records(file)
            resources.extend(Resource(record['target'], 'game:' + logical_path(relative), origin='game', obj=record['object']) for record in records)
        return resources

    # Bundles: models through their Spine components, portraits, then every object.
    def add_bundle(self, relative, file):
        import UnityPy
        from worker import MAX_BUNDLE
        if file.stat().st_size > MAX_BUNDLE:
            raise ValueError('Bundle exceeds 512 MiB')
        env = UnityPy.load(file.read_bytes())
        for asset in env.assets:
            objects = asset.objects
            trees = {}
            for oid, obj in objects.items():
                if obj.type.name == 'MonoBehaviour':
                    try:
                        trees[oid] = obj.read_typetree()
                    except Exception:
                        pass

            def resolve(pointer, kind=None):
                if not isinstance(pointer, dict) or pointer.get('m_FileID') != 0:
                    return None
                obj = objects.get(pointer.get('m_PathID'))
                return obj if obj is not None and (kind is None or obj.type.name == kind) else None

            used = set()
            for oid, tree in trees.items():
                skeleton = resolve(tree.get('skeletonJSON'), 'TextAsset')
                if skeleton is None:
                    continue
                atlases = []
                for atlas_ref in tree.get('atlasAssets', []):
                    atlas_tree = trees.get(atlas_ref.get('m_PathID')) if atlas_ref.get('m_FileID') == 0 else None
                    atlas = resolve((atlas_tree or {}).get('atlasFile'), 'TextAsset')
                    if atlas is None:
                        continue
                    pages = []
                    for material_ref in atlas_tree.get('materials', []):
                        material = resolve(material_ref, 'Material')
                        textures = dict(material.read_typetree().get('m_SavedProperties', {}).get('m_TexEnvs', [])) if material else {}
                        main = resolve(textures.get('_MainTex', {}).get('m_Texture'), 'Texture2D')
                        if main is None:
                            continue
                        alpha = resolve(textures.get('_AlphaTex', {}).get('m_Texture'), 'Texture2D')
                        used.update(item.path_id for item in (main, alpha) if item is not None)
                        pages.append(Resource(main.read().m_Name, relative, obj=main, alpha=Resource('', relative, obj=alpha) if alpha else None))
                    atlases.append((Resource(atlas.read().m_Name, relative, obj=atlas), pages))
                if not atlases or any(not pages for _, pages in atlases):
                    self.warnings.append({'code': 'incompleteModel', 'file': relative, 'asset': skeleton.read().m_Name})
                    continue
                name = re.sub(r'\.(?:skel|json)(?:\.txt)?$', '', skeleton.read().m_Name, flags=re.I)
                owner = resolve(next((value.get('m_GameObject') for value in trees.values() if value.get('skeletonDataAsset', {}).get('m_PathID') == oid), None), 'GameObject')
                direction = owner.read().m_Name if owner is not None and owner.read().m_Name.lower() in ('front', 'back') else ''
                label = (direction.lower() + '_' if direction else '') + name
                used.update((skeleton.path_id, *(atlas.obj.path_id for atlas, _ in atlases)))
                self.add_model(label, {'skeleton': Resource(skeleton.read().m_Name, relative, obj=skeleton), 'atlases': atlases}, None, f'bundle:{relative}:{oid}')
            # Pictures whose alpha is a texture of its own, paired by their materials or names.
            alphas = {}
            for obj in objects.values():
                if obj.type.name == 'Material':
                    textures = dict(obj.read_typetree().get('m_SavedProperties', {}).get('m_TexEnvs', []))
                    main = resolve(textures.get('_MainTex', {}).get('m_Texture'), 'Texture2D')
                    alpha = resolve(textures.get('_AlphaTex', {}).get('m_Texture'), 'Texture2D')
                    if main is not None and alpha is not None:
                        alphas.setdefault(main.path_id, alpha)
            named = {key(obj.read().m_Name): obj for obj in objects.values() if obj.type.name == 'Texture2D'}
            for name, obj in named.items():
                bare = ALPHA.sub('', name)
                if bare != name and bare in named:
                    alphas.setdefault(named[bare].path_id, obj)
            for main_id, alpha in alphas.items():
                if main_id in used:
                    continue
                main = objects[main_id]
                resource = Resource(main.read().m_Name + '.png', relative, obj=main, alpha=Resource('', relative, obj=alpha))
                self.add({'id': item_id('picture', relative, main_id), 'kind': 'image', 'name': resource.name, 'category': category(resource.name), 'source': relative, 'origin': 'mod', 'alpha': True},
                         lambda out, resource=resource: self.write_picture(out, resource))
            for oid, tree in trees.items():
                for group_index, group in enumerate(tree.get('spriteGroups', []) or []):
                    sprites = [resolve(entry.get('sprite'), 'Sprite') for entry in group.get('sprites', [])]
                    sprites = [sprite for sprite in sprites if sprite is not None]
                    if len(sprites) < 2:
                        continue
                    name = next((sprite.read().m_Name for sprite in sprites if not re.match(r'^\d+\$', sprite.read().m_Name)), sprites[0].read().m_Name)
                    self.add({'id': item_id('portrait', relative, oid, group_index), 'kind': 'portrait', 'name': name, 'category': 'storyPortrait', 'source': relative, 'origin': 'mod', 'faces': len(sprites) - 1},
                             lambda out, group=group, sprites=sprites: self.write_portrait(out, group, sprites))
            for oid, obj in sorted(objects.items(), key=lambda entry: (entry[1].type.name, entry[0])):
                kind = obj.type.name
                if kind not in ('Texture2D', 'Sprite', 'TextAsset', 'AudioClip'):
                    continue
                name = obj.read().m_Name
                entry = {'id': item_id('object', relative, oid), 'kind': {'Texture2D': 'image', 'Sprite': 'image', 'TextAsset': 'text', 'AudioClip': 'audio'}[kind], 'name': name, 'type': kind, 'source': relative, 'origin': 'mod', 'bundleObject': True}
                if kind in ('Texture2D', 'Sprite'):
                    entry['category'] = category(name + '.png')
                    self.add(entry, lambda out, obj=obj: self.write_object_picture(out, obj))
                elif kind == 'TextAsset':
                    self.add(entry, lambda out, obj=obj: self.write_text(out, Resource('', relative, obj=obj).data()))
                else:
                    self.add(entry, lambda out, obj=obj: self.write_clip(out, obj))

    def write_picture(self, out, resource):
        picture = resource.picture()
        save_png(picture, out / 'image.png')
        return {'image': 'image.png', 'width': picture.width, 'height': picture.height}

    def write_object_picture(self, out, obj):
        data = obj.read()
        if obj.type.name == 'Sprite':
            picture = data.image.convert('RGBA')
        else:
            from worker import texture_picture
            if data.m_Width * data.m_Height > MAX_PIXELS:
                raise ValueError('Texture is too large')
            picture = texture_picture(data).convert('RGBA')
        save_png(picture, out / 'image.png')
        return {'image': 'image.png', 'width': picture.width, 'height': picture.height}

    def write_portrait(self, out, group, sprites):
        """A story portrait: the figure and its faces, each face where the figure shows it."""
        pictures = [sprite_canvas(sprite) for sprite in sprites]
        body_index = max(range(len(pictures)), key=lambda index: pictures[index].width * pictures[index].height)
        body = pictures[body_index]
        save_png(body, out / 'body.png')
        faces = []
        for index, picture in enumerate(pictures):
            if index == body_index:
                continue
            name = f'face{len(faces) + 1}.png'
            save_png(picture, out / name)
            faces.append({'image': name, 'name': sprites[index].read().m_Name})
        position, size = group.get('facePos', {}), group.get('faceSize', {})
        return {'image': 'body.png', 'width': body.width, 'height': body.height, 'faces': faces,
                'face': {'x': float(position.get('x', 0)), 'y': float(position.get('y', 0)), 'width': float(size.get('x', 0)), 'height': float(size.get('y', 0))}}

    def write_model(self, out, parts):
        skeleton = skeleton_data(parts['skeleton'])
        pages, regions = [], []
        for atlas, textures in parts['atlases']:
            description = spine.read_atlas(atlas.data().decode('utf-8-sig', 'replace'))
            if len(textures) < len(description['pages']):
                raise ValueError('Atlas pages and textures do not match')
            base = len(pages)
            for index, page in enumerate(description['pages']):
                picture = textures[index].picture()
                name = f'page{base + index + 1}.png'
                save_png(picture, out / name)
                pages.append({'name': page['name'], 'image': name, 'width': page.get('width') or picture.width, 'height': page.get('height') or picture.height, 'origin': textures[index].origin})
            for region in description['regions']:
                regions.append({**region, 'page': region['page'] + base})
        sources = {'skeleton': parts['skeleton'].origin, 'atlas': parts['atlases'][0][0].origin}
        (out / 'model.json').write_text(json.dumps({'skeleton': skeleton, 'atlas': {'pages': pages, 'regions': regions}, 'origins': sources}, separators=(',', ':'), ensure_ascii=False), encoding='utf-8')
        return {'model': 'model.json', 'pages': [page['image'] for page in pages], 'origins': {**sources, 'pages': sorted({page['origin'] for page in pages})}}

    def write_audio(self, out, data, suffix):
        name = 'audio' + suffix
        (out / name).write_bytes(data)
        return {'audio': name, 'type': AUDIO_EXTS[suffix]}

    def write_clip(self, out, obj):
        from UnityPy.helpers.ResourceReader import get_resource_data
        clip = obj.read()
        if clip.m_AudioData:
            data = bytes(clip.m_AudioData)
        elif clip.m_Resource and clip.m_Resource.m_Size:
            resource = clip.m_Resource
            data = get_resource_data(resource.m_Source, clip.object_reader.assets_file, resource.m_Offset, resource.m_Size)
        else:
            raise ValueError('Audio clip without data')
        data = bytes(data)
        for magic, suffix, at in ((b'OggS', '.ogg', 0), (b'RIFF', '.wav', 0), (b'ftyp', '.m4a', 4)):
            if data[at:at + 4] == magic:
                return self.write_audio(out, data, suffix)
        if data[:4] == b'FSB5':
            suffix, decoded = fsb5.decode(data)
            if suffix:
                return {**self.write_audio(out, decoded, suffix), 'length': clip.m_Length}
            return {'unsupported': 'fsb5', 'reason': decoded, 'codec': fsb5.read_bank(data).codec, 'channels': clip.m_Channels, 'frequency': clip.m_Frequency, 'length': clip.m_Length}
        return {'unsupported': 'unknown', 'channels': clip.m_Channels, 'frequency': clip.m_Frequency, 'length': clip.m_Length}

    def write_text(self, out, data):
        if spine.is_binary_skeleton(data):
            return {'binary': True, 'size': len(data), 'spine': True}
        text = data[:MAX_TEXT].decode('utf-8', 'replace')
        if text.count('\ufffd') > max(16, len(text) // 50) or '\x00' in text:
            return {'binary': True, 'size': len(data)}
        (out / 'text.txt').write_text(text, encoding='utf-8')
        return {'text': 'text.txt', 'size': len(data), 'truncated': len(data) > MAX_TEXT}


def sprite_canvas(sprite):
    """A sprite at its full rectangle: Unity packs sprites tightly and records the offset."""
    from PIL import Image
    data = sprite.read()
    picture = data.image.convert('RGBA')
    tree = sprite.read_typetree()
    rect, offset = tree.get('m_Rect', {}), tree.get('m_RD', {}).get('textureRectOffset', {})
    width, height = round(rect.get('width', picture.width)), round(rect.get('height', picture.height))
    if (width, height) == picture.size or width * height > MAX_PIXELS:
        return picture
    canvas = Image.new('RGBA', (width, height))
    canvas.paste(picture, (round(offset.get('x', 0)), height - round(offset.get('y', 0)) - picture.height))
    return canvas


def index(request):
    contents = Contents(request)
    return {'success': True, 'items': contents.items, 'bundles': [relative for relative, _ in contents.bundles], 'warnings': contents.warnings}


def extract(request):
    """Writes each requested item into output/<id>; a finished one is never rewritten."""
    output = Path(request['output']).resolve()
    root = Path(request['source']).resolve(strict=True)
    if output.is_relative_to(root) or root.is_relative_to(output):
        raise ValueError('Output must be outside the Mod')
    if request.get('gamePath') and output.is_relative_to(Path(request['gamePath']).resolve().parent):
        raise ValueError('Game directory is read-only')
    ids = request.get('items')
    if not isinstance(ids, list) or not ids or len(ids) > 64 or any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{16}', value) for value in ids):
        raise ValueError('Invalid preview selection')
    contents = Contents(request)
    output.mkdir(parents=True, exist_ok=True)
    results = {}
    for value in ids:
        maker = contents.makers.get(value)
        if maker is None:
            results[value] = {'error': 'missing'}
            continue
        target = output / value
        if (target / 'result.json').is_file():
            results[value] = json.loads((target / 'result.json').read_text(encoding='utf-8'))
            continue
        partial = output / (value + '.partial')
        if partial.exists():
            shutil.rmtree(partial)
        partial.mkdir()
        try:
            result = maker(partial)
        except Exception as error:
            result = {'error': str(error)[:500]}
        (partial / 'result.json').write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
        if target.exists():
            shutil.rmtree(target)
        os.replace(partial, target)
        results[value] = result
    return {'success': True, 'results': results, 'warnings': contents.warnings}
