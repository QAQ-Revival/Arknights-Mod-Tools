"""Read PC/mobile Unity bundles and export selected resources outside the game.

Bindings come from AssetBundle preloads and Spine object references, not object
order: front/back textures frequently have exactly the same m_Name.
"""
import contextlib
import hashlib
import io
import json
import lzma
import os
import re
import sys
from pathlib import Path

import stock
from lz4ak import decompress_lz4ak
from texture_pairs import companions, normalized, read_rgba, scaled, stock_effect, use_mask
from pc_layout import CHARACTER, RESOURCE_MANIFEST, bundle_assets, character_hints, current_bundles, game_roots, logical_path, logical_stem, read_bindings, relative_path

MAX_BUNDLE = 512 * 1024 * 1024
BUNDLE_EXTS = {".ab", ".bundle", ".unity3d"}


def decompress_unity_lzma(data, size):
    """UnityFS stores the output size separately. Legacy writers may also emit an end marker."""
    if len(data) < 5 or not 0 <= size <= MAX_BUNDLE:
        raise ValueError("Invalid UnityFS LZMA block bounds")
    rest, lc = divmod(data[0], 9)
    pb, lp = divmod(rest, 5)
    # No match can reach beyond the start of the block. Limit both the
    # decoder's dictionary and its output before loading any node data.
    window = max(4096, min(size, int.from_bytes(data[1:5], "little")))
    decoder = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[
        dict(id=lzma.FILTER_LZMA1, dict_size=window, lc=lc, lp=lp, pb=pb),
    ])
    result = decoder.decompress(memoryview(data)[5:], max_length=size + 1)
    if len(result) != size:
        raise ValueError("UnityFS LZMA block size mismatch")
    return result


def _load_unity():
    global UnityPy, CompressionFlags, Texture2DConverter, CompressionHelper
    import UnityPy
    from UnityPy.enums import CompressionFlags
    from UnityPy.export import Texture2DConverter
    from UnityPy.helpers import CompressionHelper
    CompressionHelper.DECOMPRESSION_MAP[CompressionFlags.LZHAM] = decompress_lz4ak
    CompressionHelper.DECOMPRESSION_MAP[CompressionFlags.LZMA] = decompress_unity_lzma


_SERVING = __name__ == "__main__" and "--serve" in sys.argv
if not _SERVING:
    _load_unity()


def safe_name(name):
    if not name or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name.endswith((".", " ")) or name in (".", ".."):
        raise ValueError("Unsafe resource name")
    if re.match(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", name, re.I):
        raise ValueError("Reserved resource name")
    return name


def source_files(root, *, max_files=20000, manifests=None):
    """The resource files below root. Each directory is listed once and nothing is asked about
    a single file: a deployment of thirty thousand files is looked through by every build and
    every patch, and a question per file took longer than building the patch."""
    files = []
    def visit(directory):
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name.lower()
                if manifests is not None and entry.name == RESOURCE_MANIFEST:
                    if entry.is_symlink() or entry.is_junction() or not entry.is_file(follow_symlinks=False):
                        raise ValueError("Invalid resource manifest")
                    manifests.append(Path(entry.path))
                    continue
                if name.startswith(".") or name.startswith(("disable_", "disabled_")) or name in ("logs", "dump"):
                    continue
                # Nothing below a link is reached, so no file found here lies outside root.
                if entry.is_symlink() or entry.is_junction():
                    raise ValueError("Linked source is not supported")
                if entry.is_dir(follow_symlinks=False):
                    visit(entry.path)
                elif entry.is_file(follow_symlinks=False) and not re.match(r"^(preview[._]|_cover|(?:readme|licen[cs]e|copying)(?:[.]|$)|tags[.]json$|info[.]json$)", entry.name, re.I):
                    files.append(Path(entry.path))
                if len(files) > max_files:
                    raise ValueError("Too many files")
    visit(root)
    return sorted(files)


def _views(env, file, aliases):
    """Each serialized file of a bundle as itself, then as each bundle a Mod was
    made for whose assets moved into it: only the objects those assets load,
    named after that bundle."""
    for asset in env.assets:
        yield asset, logical_stem(file), asset.objects
        for stem, paths in aliases:
            allowed = set()
            for obj in asset.objects.values():
                if obj.type.name != 'AssetBundle':
                    continue
                data = obj.read()
                allowed.add(obj.path_id)
                for container, info in data.m_Container:
                    if container.casefold() in paths:
                        allowed.add(info.asset.m_PathID)
                        allowed.update(pointer.m_PathID for pointer in data.m_PreloadTable[info.preloadIndex:info.preloadIndex + info.preloadSize] if pointer.m_FileID == 0)
            if len(allowed) > 1:
                yield asset, stem, {oid: obj for oid, obj in asset.objects.items() if oid in allowed}


def bundle_records(file, return_env=False, aliases=()):
    """aliases: (stem, casefolded asset paths) of bundles that moved into this one."""
    if file.stat().st_size > MAX_BUNDLE:
        raise ValueError("Bundle exceeds 512 MiB")
    # Loading bytes keeps UnityPy dependency resolution within the supplied AB.
    env = UnityPy.load(file.read_bytes())
    records = []
    platforms = sorted({int(asset.target_platform) for asset in env.assets})
    skipped = []
    for asset, naming, objects in _views(env, file, aliases):
        first_record = len(records)
        trees = {}
        contexts = {}
        material_refs = {}
        alpha_refs = {}
        alpha_transforms = {}
        for oid, obj in objects.items():
            if obj.type.name == "MonoBehaviour":
                try:
                    trees[oid] = obj.read_typetree()
                except Exception:
                    pass
            elif obj.type.name == 'AssetBundle':
                container_data = obj.read()
                for container, info in container_data.m_Container:
                    if not container.endswith('.prefab'):
                        continue
                    for pointer in container_data.m_PreloadTable[info.preloadIndex:info.preloadIndex + info.preloadSize]:
                        if pointer.m_FileID == 0:
                            contexts.setdefault(pointer.m_PathID, set()).add(Path(container).stem)
            elif obj.type.name == 'Sprite':
                rd = obj.read_typetree().get('m_RD', {})
                main, mask = rd.get('texture', {}), rd.get('alphaTexture', {})
                if main.get('m_FileID') == 0 and main.get('m_PathID') and mask.get('m_PathID'):
                    main_id = main['m_PathID']
                    alpha_refs.setdefault(main_id, set()).add(mask['m_PathID'] if mask.get('m_FileID') == 0 else None)
                    alpha_transforms.setdefault(main_id, True)
            elif obj.type.name == 'Material':
                material = obj.read_typetree()
                properties = dict(material.get('m_SavedProperties', {}).get('m_TexEnvs', []))
                main_property = properties.get('_MainTex', {})
                alpha_property = properties.get('_AlphaTex', {})
                main_pointer = main_property.get('m_Texture', {})
                alpha_pointer = alpha_property.get('m_Texture', {})
                if main_pointer.get('m_FileID') == 0 and main_pointer.get('m_PathID'):
                    main_id = main_pointer['m_PathID']
                    alpha_id = alpha_pointer.get('m_PathID', 0) if alpha_pointer.get('m_FileID', 0) == 0 else None
                    alpha_refs.setdefault(main_id, set()).add(alpha_id)
                    same_transform = all(main_property.get(key) == alpha_property.get(key) for key in ('m_Scale', 'm_Offset'))
                    alpha_transforms[main_id] = alpha_transforms.get(main_id, True) and (not alpha_id or same_transform)
                for prop, texture in material.get('m_SavedProperties', {}).get('m_TexEnvs', []):
                    pointer = texture.get('m_Texture', {})
                    if pointer.get('m_FileID') == 0:
                        material_refs.setdefault(pointer.get('m_PathID'), set()).add(str(material.get('m_Name', '')) + '/' + prop)
        # Such a chibi used to be converted as its pages alone, under a texture's name. The pages
        # keep that name beside the model's, so the Mods converted then stay bound.
        earlier_pages = set()
        skeleton_names = {}
        for tree in trees.values():
            pointer = tree.get('skeletonJSON', {})
            skeleton = objects.get(pointer.get('m_PathID')) if pointer.get('m_FileID') == 0 else None
            if skeleton and skeleton.type.name == 'TextAsset':
                skeleton_names.setdefault(skeleton.read().m_Name.casefold(), set()).add(skeleton.path_id)

        def resolve(pointer):
            if not isinstance(pointer, dict) or pointer.get("m_FileID") != 0:
                return None
            return objects.get(pointer.get("m_PathID"))

        def add(obj, target, kind):
            target = safe_name(target)
            record = {"target": target, "kind": kind, "object": obj, "source": file.name, "asset": obj.read().m_Name}
            if kind == 'texture':
                refs = alpha_refs.get(obj.path_id, set())
                record['alphaAmbiguous'] = len(refs) > 1 or None in refs
                alpha_id = next(iter(refs)) if len(refs) == 1 else None
                alpha = objects.get(alpha_id)
                if alpha and alpha.type.name == 'Texture2D':
                    record['alphaObject'] = alpha
                    record['alphaTransformCompatible'] = alpha_transforms.get(obj.path_id, False)
            records.append(record)

        # Static portraits use the prefab's dependency span to distinguish the
        # illustration texture from the same-named battle and base textures.
        for obj in objects.values():
            if obj.type.name != "AssetBundle":
                continue
            data = obj.read()
            for container, info in data.m_Container:
                stem = Path(container).stem
                prefix = ""
                if stem.startswith("illust_"):
                    prefix = stem
                elif "/charavatars/" in container or "/charportraits/" in container:
                    prefix = re.sub(r"^(dyn/|arts/)+", "", container).rsplit(".", 1)[0].replace("/", "_")
                if not prefix:
                    continue
                for ref in data.m_PreloadTable[info.preloadIndex:info.preloadIndex + info.preloadSize]:
                    texture = objects.get(ref.m_PathID) if ref.m_FileID == 0 else None
                    if not texture or texture.type.name != "Texture2D":
                        continue
                    name = texture.read().m_Name
                    bare = prefix.removeprefix("illust_")
                    alpha = re.search(r"(\[alpha\]|\[alphe\]|_alpha)$", name, re.I)
                    base_name = name[:alpha.start()] if alpha else name
                    if base_name.casefold() not in (stem.casefold(), bare.casefold()) and not prefix.startswith(("charavatars_", "charportraits_")):
                        continue
                    add(texture, prefix + ("[alpha]" if alpha else "") + ".png", "texture")

        # Follow SkeletonAnimation -> SkeletonData -> atlas -> material -> texture.
        for tree in trees.values():
            skeleton = resolve(tree.get("skeletonJSON"))
            if not skeleton or skeleton.type.name != "TextAsset":
                continue
            skeleton_id = next((oid for oid, value in trees.items() if value is tree), None)
            single = False
            base = re.sub(r"\.(skel|json)(?:\.txt)?$", "", skeleton.read().m_Name, flags=re.I)
            directions = set()
            for component in trees.values():
                if component.get("skeletonDataAsset", {}).get("m_PathID") == skeleton_id:
                    go = resolve(component.get("m_GameObject"))
                    if go and go.type.name == "GameObject":
                        direction = go.read().m_Name.lower()
                        if direction in ("front", "back"):
                            directions.add(direction)
            if len(directions) == 1:
                key = next(iter(directions)) + "_" + base
            elif not directions and base.lower().startswith(("build_", "dyn_illust_", "sp_dyn_illust_", "entry_dyn_illust_", "dyn_portrait_", "dyn_entrance_", "token_", "trap_")):
                key = base
                if len(skeleton_names.get(skeleton.read().m_Name.casefold(), set())) > 1:
                    owners = contexts.get(skeleton.path_id, set())
                    if len(owners) == 1:
                        key = next(iter(owners))
            elif not directions and CHARACTER.match(base) and len(contexts.get(skeleton.path_id, ())) == 1:
                # A chibi on a plain "Spine" object. Its prefab says what it is: an outfit's base
                # chibi (build_..., where the skeleton itself is named without the prefix), or a
                # battle chibi with one skeleton for both sides, which stands where the front one does.
                owner = next(iter(contexts[skeleton.path_id]))
                if owner.lower().startswith("build_") and CHARACTER.match(owner[6:]):
                    key = owner
                elif owner.lower() == "defaultskin":
                    key = "front_" + base
                elif CHARACTER.match(owner):
                    key = "front_" + owner
                else:
                    skipped.append({"code": "ambiguousSpine", "file": file.name, "asset": base})
                    continue
                single = True
            else:
                skipped.append({"code": "ambiguousSpine", "file": file.name, "asset": base})
                continue
            group = [(skeleton, key + (".json" if skeleton.read().m_Name.endswith(".json") else ".skel"), "spine")]
            atlas_refs = tree.get("atlasAssets", [])
            complete = bool(atlas_refs)
            for atlas_index, atlas_ref in enumerate(atlas_refs):
                atlas_tree = trees.get(atlas_ref.get("m_PathID"), {}) if atlas_ref.get('m_FileID') == 0 else {}
                atlas = resolve(atlas_tree.get("atlasFile"))
                materials = atlas_tree.get("materials", [])
                if not atlas or not materials:
                    complete = False
                    break
                atlas_key = key + (f"__atlas{atlas_index + 1}" if len(atlas_refs) > 1 else "")
                group.append((atlas, atlas_key + ".atlas", "spine"))
                for page_index, material_ref in enumerate(materials):
                    material = resolve(material_ref)
                    if not material:
                        complete = False
                        break
                    props = material.read_typetree().get("m_SavedProperties", {}).get("m_TexEnvs", [])
                    textures = dict(props)
                    page_key = atlas_key + (f"__page{page_index + 1}" if len(materials) > 1 else "")
                    for prop, suffix in (("_MainTex", ""), ("_AlphaTex", "[alpha]")):
                        texture = resolve(textures.get(prop, {}).get("m_Texture"))
                        if texture and texture.type.name == "Texture2D":
                            group.append((texture, page_key + suffix + ".png", "texture"))
            if not complete:
                skipped.append({"code": "missingDependency", "file": file.name, "asset": base})
                continue
            if not any(item[2] == "texture" for item in group):
                skipped.append({"code": "missingDependency", "file": file.name, "asset": base})
                continue
            for item in group:
                add(*item)
                if single and item[2] == "texture":
                    earlier_pages.add(id(item[0]))
        # Dynamic packages also contain independent effect textures. Keep them
        # explicitly scoped to their bundle, rather than matching global names.
        used = {id(record['object']) for record in records[first_record:]} - earlier_pages
        textures_by_name = {}
        for obj in objects.values():
            if obj.type.name == 'Texture2D' and id(obj) not in used:
                textures_by_name.setdefault(obj.read().m_Name.casefold(), []).append(obj)
        for same_name in textures_by_name.values():
            signatures = {}
            for obj in same_name:
                references = sorted(normalized(value) for value in material_refs.get(obj.path_id, set()) | contexts.get(obj.path_id, set()))
                signature = hashlib.sha256('\n'.join(references).encode()).hexdigest()[:12] if references else ''
                signatures.setdefault(signature, []).append(obj)
            for signature, objects_with_signature in signatures.items():
                if len(objects_with_signature) != 1:
                    skipped.append({'code': 'ambiguousAsset', 'file': file.name, 'asset': objects_with_signature[0].read().m_Name})
                    continue
                obj = objects_with_signature[0]
                # Reference names distinguish same-named effect textures without
                # depending on object order or version-specific numeric IDs.
                label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', obj.read().m_Name).rstrip('. ')
                suffix = '__binding_' + signature if len(same_name) > 1 else ''
                add(obj, naming + '__texture_' + (label or 'unnamed') + suffix + '.png', 'texture')
                # A supplementary sheet can be named simply "atlas#0". Only
                # assign it to artwork when a single prefab owns the texture.
                owners = contexts.get(obj.path_id, ())
                if len(owners) == 1:
                    owner = re.fullmatch(r'(?:sp_)?illust_(char_\d+_[a-z0-9]+_(?:1\+?|2|[a-z0-9]+[#@]\d+))b?', next(iter(owners)), re.I)
                    if owner:
                        records[-1]['appearanceAliases'] = [owner[1].lower()]
                if id(obj) in earlier_pages:
                    records[-1]['earlierName'] = True
    unique = {}
    ambiguous = set()
    for record in records:
        key = normalized(record["target"])
        if key in unique and unique[key]["object"] is not record["object"]:
            ambiguous.add(key)
        else:
            unique[key] = record
    for key in ambiguous:
        skipped.append({"code": "ambiguousAsset", "file": file.name, "asset": unique[key]["target"]})
        del unique[key]
    result = (list(unique.values()), skipped, platforms)
    return (*result, env) if return_env else result


def current_records(roots, ids, requested=()):
    found = []
    warnings = []
    digest = hashlib.sha256()
    for relative, file in current_bundles(roots, ids, requested):
        try:
            digest.update(relative.encode('utf-8'))
            digest.update(str(roots.index(next(root for root in roots if file.is_relative_to(root)))).encode())
            with file.open('rb') as stream:
                digest.update(hashlib.file_digest(stream, 'sha256').digest())
            records, _, _ = bundle_records(file)
            for record in records:
                record['bundle'] = relative
            found.extend(records)
        except Exception as error:
            warnings.append({'code': 'baselineUnreadable', 'file': relative, 'detail': str(error)[:240]})
    return found, warnings, digest.hexdigest()


def astc_file_header(raw, width, height):
    """The length of an .astc file header in front of a texture's blocks, or 0.
    Mod tools that replace a texture often store the whole .astc file. The game
    skips its 16-byte header; read as a block, it puts every block one place
    late, which moves the picture one block to the right. A static illustration
    hides that, a Spine atlas does not."""
    if len(raw) < 16 or bytes(raw[:4]) != b'\x13\xab\xa1\x5c':
        return 0
    block_x, block_y, block_z = raw[4], raw[5], raw[6]
    def size(position):
        return int.from_bytes(raw[position:position + 3], 'little')
    # Only a header that describes this very texture, followed by all of its blocks.
    if not block_x or not block_y or block_z != 1 or (size(7), size(10), size(13)) != (width, height, 1):
        return 0
    blocks = -(-width // block_x) * -(-height // block_y)
    return 16 if len(raw) - 16 >= blocks * 16 else 0


def texture_picture(data):
    """A texture's picture, read past a file header stored with its blocks."""
    raw = data.get_image_data()
    if not raw:
        return data.image
    header = astc_file_header(raw, data.m_Width, data.m_Height)
    # The image property calls get_image_data again, rereading streamed
    # textures from the resource file while the first copy is still live.
    reader = data.object_reader
    return Texture2DConverter.parse_image_data(raw[header:] if header else raw, data.m_Width, data.m_Height, data.m_TextureFormat, getattr(reader, 'version', (0, 0, 0, 0)), getattr(reader, 'platform', 0), getattr(data, 'm_PlatformBlob', None))


def texture_image(record, merge_alpha=False):
    image = texture_picture(record['object'].read())
    if image.mode != 'RGBA':
        image = image.convert('RGBA')
    if merge_alpha:
        if record.get('alphaAmbiguous') or not record.get('alphaTransformCompatible', True):
            raise ValueError('Separate alpha uses ambiguous references or different UV transforms')
        alpha_data = record['alphaObject'].read()
        alpha = texture_picture(alpha_data).convert('RGB').getchannel('R')
        if alpha.size != image.size:
            from PIL import Image
            mode = getattr(getattr(alpha_data, 'm_TextureSettings', None), 'm_FilterMode', None)
            if mode not in (0, 1, 2):
                raise ValueError('Separate alpha dimensions differ and its sampler mode is unknown')
            record['alphaResampling'] = {'from': list(alpha.size), 'to': list(image.size), 'filter': 'nearest' if mode == 0 else 'bilinear'}
            alpha = alpha.resize(image.size, Image.Resampling.NEAREST if mode == 0 else Image.Resampling.BILINEAR)
        # Unity's split-alpha representation stores alpha in the red channel.
        # Follow the material reference, using the same merge as SpriteHelper.
        image.putalpha(alpha)
    return image


def export_selected(request, plans, payloads, requires_selection=False, *, source_bindings=None):
    """Write an explicitly selected, already analyzed immutable payload set."""
    root = Path(request['source']).resolve(strict=True)
    output = Path(request['output']).resolve()
    if output.exists() or output.is_relative_to(root) or root.is_relative_to(output):
        raise ValueError('Output must be a new, separate directory')
    if request.get('gamePath') and output.is_relative_to(Path(request['gamePath']).resolve().parent):
        raise ValueError('Game directory is read-only')
    selection = request.get('selectedIds')
    if requires_selection and selection is None:
        raise ValueError('Select the resources to include from this bundle')
    if selection is not None and (not isinstance(selection, list) or any(not isinstance(value, str) for value in selection)):
        raise ValueError('Invalid resource selection')
    selected_ids = set(selection) if selection is not None else {plan['id'] for plan in plans}
    if not selected_ids or not selected_ids.issubset({plan['id'] for plan in plans}):
        raise ValueError('Resource selection is empty or no longer matches the analysis')
    output.mkdir(parents=True)
    for relative, data, plan_id in payloads.values():
        if plan_id not in selected_ids:
            continue
        target = output / relative
        if not target.resolve().is_relative_to(output):
            raise ValueError("Invalid output path")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    scoped = []
    inherited = {}
    for plan in plans:
        if plan['id'] not in selected_ids or not plan['bundle']:
            continue
        item = {'file': plan['target'], 'bundle': plan['bundle'], 'target': plan['resource']}
        if plan.get('appearanceAliases'):
            item['appearanceAliases'] = plan['appearanceAliases']
        if source_bindings:
            original = source_bindings.get(root / plan['source'], {})
            if not item.get('appearanceAliases') and original.get('appearanceAliases'):
                item['appearanceAliases'] = original['appearanceAliases']
            if original.get('assets') and original['bundle'].casefold() == plan['bundle'].casefold():
                inherited[plan['bundle']] = original['assets']
        scoped.append(item)
    if scoped:
        manifest = {'schemaVersion': 1, 'resources': scoped}
        # The game assets each bundle holds now find it again if an update moves them.
        known = bundle_assets(game_roots(request['gamePath'])) if request.get('gamePath') else None
        assets = {known[item['bundle'].casefold()][0]: known[item['bundle'].casefold()][1] for item in scoped if known and item['bundle'].casefold() in known}
        for bundle, paths in inherited.items():
            if not known or bundle.casefold() not in known:
                assets[bundle] = paths
        if assets:
            manifest['bundleAssets'] = dict(sorted(assets.items()))
        (output / RESOURCE_MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return selected_ids


def run(request, *, payload_sink=None):
    if request.get("action") == "operator-parts":
        from pc_layout import operator_parts
        return {'success': True, 'operators': operator_parts(request['gamePath'])}
    if request.get("action") == "review-import":
        import import_review
        return import_review.run(request)
    if request.get("action") == "group-previews":
        import preview_groups
        return preview_groups.group(request)
    if request.get("action") == "compare-parts":
        import compare_parts
        return compare_parts.run(request)
    if request.get("action") == "story-image-titles":
        from gamedata import resource_names
        from story_index import story_index
        roots = game_roots(request.get("gamePath"))
        return {"success": True, **story_index(roots), "names": resource_names(roots)}
    if request.get("action") == "build-bundles":
        from bundle_builder import build_bundles
        return build_bundles(request)
    if request.get("action") in ("preview-index", "preview-extract"):
        import preview
        return preview.index(request) if request["action"] == "preview-index" else preview.extract(request)
    root = Path(request["source"]).resolve(strict=True)
    roots = game_roots(request.get("gamePath"))
    output = Path(request["output"]).resolve() if request.get("output") else None
    if output:
        if output.exists() or output.is_relative_to(root) or root.is_relative_to(output):
            raise ValueError("Output must be a new, separate directory")
        if request.get("gamePath") and output.is_relative_to(Path(request["gamePath"]).resolve().parent):
            raise ValueError("Game directory is read-only")
    manifests = []
    inputs = source_files(root, manifests=manifests)
    managed = request if 'bindings' in request else None
    bindings = read_bindings(root, known=set(inputs), manifests=manifests, managed=managed, include_aliases=True)
    bundles = [file for file in inputs if file.suffix.lower() in BUNDLE_EXTS]
    ids = {match.lower() for file in inputs for match in CHARACTER.findall(file.name)}
    ids.update(character_hints(request))
    ids.update(match.lower() for binding in bindings.values() for match in CHARACTER.findall(binding['bundle']))
    if (len(ids) > 40 and request.get('baselineBundles') is None) or len(bundles) > 100:
        raise ValueError("Process one character Mod at a time")
    requested = [file.relative_to(root).as_posix() for file in inputs] + [item['bundle'] for item in bindings.values()]
    exact_bundles = request.get('baselineBundles')
    if exact_bundles is not None:
        if not isinstance(exact_bundles, list) or not exact_bundles or len(exact_bundles) > 100 or any(not isinstance(value, str) or not value.lower().endswith('.ab') for value in exact_bundles):
            raise ValueError('Invalid current PC bundle selection')
        exact_bundles = [relative_path(value) for value in exact_bundles]
    baseline, warnings, baseline_fingerprint = current_records(roots, set() if exact_bundles else ids, exact_bundles or requested)
    reference = {}
    for record in baseline:
        reference.setdefault(normalized(record['target']), []).append(record)
    candidates = []
    platforms = set()
    if bundles:
        for bundle in bundles:
            records, skipped, targets = bundle_records(bundle)
            # A conversion writes a page once, under its model's name.
            records = [record for record in records if not record.get('earlierName')]
            warnings.extend(skipped)
            for record in records:
                record['source'] = bundle.relative_to(root).as_posix()
            candidates.extend(records)
            platforms.update(targets)
        warnings.append({"code": "resourceOnly"})
        for file in inputs:
            if file.suffix.lower() not in BUNDLE_EXTS:
                warnings.append({"code": "bundleCompanion", "file": file.relative_to(root).as_posix()})
    else:
        for file in inputs:
            if file.suffix.lower() not in (".png", ".atlas", ".skel", ".json", ".wav", ".txt", ".ini"):
                warnings.append({"code": "unsupportedFile", "file": file.relative_to(root).as_posix()})
                continue
            binding = bindings.get(file, {})
            candidates.append({'target': binding.get('target', file.name), 'bundle': binding.get('bundle'), 'kind': 'loose', 'file': file, 'source': file.relative_to(root).as_posix(), 'asset': file.name})
    plans = []
    payloads = {}
    def candidate_choices(item):
        choices = reference.get(normalized(item['target']), [])
        if item.get('bundle'):
            choices = [choice for choice in choices if choice['bundle'].casefold() == item['bundle'].casefold()]
        elif len(choices) > 1 and item['kind'] != 'loose':
            # A preserved skinpack/chararts path can disambiguate an imported AB.
            scoped = [choice for choice in choices if logical_path(item['source']).casefold().endswith(choice['bundle'].casefold())]
            if len(scoped) == 1:
                choices = scoped
        return choices

    # Diagnose the same companions as a launch. When exporting a loose Mod
    # for a game that no longer has the mask, write a single RGBA resource.
    consumed = set()
    if not bundles and baseline:
        loose = {item['file']: item for item in candidates}
        pairs = companions([dict(item, key=normalized(item['target'])) for item in candidates])
        for colour, (mask, inferred) in pairs.items():
            choices = candidate_choices(loose[colour])
            if len(choices) != 1 or candidate_choices(loose[mask]) or choices[0].get('alphaAmbiguous'):
                continue
            alpha = choices[0].get('alphaObject')
            if alpha is None:
                loose[colour]['mergeMask'] = (mask, inferred)
                consumed.add(mask)
            else:
                linked = [r for r in baseline if r['object'] is alpha]
                if len(linked) == 1:
                    loose[mask]['linked'] = linked
        for item in candidates:
            bundle = (item.get('bundle') or '').lower()
            if (bundle and not candidate_choices(item)
                    and stock_effect(bundle, normalized(item['target']), lambda: hashlib.sha256(item['file'].read_bytes()).hexdigest())
                    and any(other.get('bundle') == item['bundle'] and normalized(other['target']) == Path(bundle).stem + '__texture_bg.png'
                            and len(candidate_choices(other)) == 1 for other in candidates)):
                consumed.add(item['file'])
    merged_alphas = set()
    for candidate in candidates:
        if not candidate.get('alphaObject'):
            continue
        choices = candidate_choices(candidate)
        if len(choices) == 1 and not choices[0].get('alphaObject'):
            if choices[0].get('alphaAmbiguous'):
                raise ValueError('Current PC texture has ambiguous alpha references')
            merged_alphas.add(id(candidate['alphaObject']))
    signatures = {}
    for item in candidates:
        if item.get('file') in consumed:
            continue
        choices = item.get('linked') or candidate_choices(item)
        matched = len(choices) == 1
        current = choices[0] if matched else None
        if not current and item.get('object') and id(item['object']) in merged_alphas:
            warnings.append({'code': 'alphaMerged', 'file': item['source'], 'asset': item['asset']})
            continue
        merge_alpha = bool(current and item.get('alphaObject') and not current.get('alphaObject'))
        name = current['target'] if current else item['target']
        # Only an exact, unique current resource identity may repair old naming.
        if len(choices) > 1:
            warnings.append({"code": "ambiguousAsset", "file": item["source"], "asset": name})
            continue
        bundle = current['bundle'] if current else item.get('bundle')
        relative = ('resources/' + hashlib.sha256(bundle.lower().encode()).hexdigest()[:16] + '/' if bundle else '') + safe_name(name)
        comparison = 'unknown'
        generated = None
        if item["kind"] == "loose":
            if item.get('mergeMask'):
                mask, inferred = item['mergeMask']
                generated = read_rgba(item['file'])
                if use_mask(generated, inferred):
                    generated.putalpha(scaled(read_rgba(mask).getchannel('R'), generated.size))
                warnings.append({'code': 'alphaMerged', 'file': mask.name, 'asset': name})
            else:
                data = item["file"].read_bytes()
            if not item.get('mergeMask') and item["file"].suffix.lower() == ".png":
                from PIL import Image
                with Image.open(io.BytesIO(data)) as image:
                    image.verify()
        elif item["kind"] == "texture":
            generated = texture_image(item, merge_alpha)
            if item.get('alphaResampling'):
                warnings.append({'code': 'alphaResampled', 'file': item['source'], 'asset': item['asset'], **item['alphaResampling']})
            if generated.width * generated.height > 64 * 1024 * 1024:
                raise ValueError("Texture is too large")
        else:
            script = item["object"].read().m_Script
            data = script.encode("utf-8", "surrogateescape") if isinstance(script, str) else bytes(script)
        if generated is not None:
            with io.BytesIO() as stream:
                generated.save(stream, format='PNG')
                data = stream.getvalue()
        if current:
            baseline_object = current['object'].read()
            if current['kind'] == 'texture':
                from PIL import Image
                # Newly encoded PNGs are lossless. Hash the existing pixels
                # and release them before decoding the original counterpart.
                with (generated if generated is not None else Image.open(io.BytesIO(data))) as image:
                    if image.width * image.height > 64 * 1024 * 1024:
                        raise ValueError('Texture is too large')
                    baseline_size = (baseline_object.m_Width, baseline_object.m_Height)
                    if image.size != baseline_size:
                        warnings.append({'code': 'dimensionsChanged', 'file': name, 'asset': f'{image.width}×{image.height} → {baseline_size[0]}×{baseline_size[1]}'})
                    signature = stock.pixels(image)
                    same_size = image.size == baseline_size
                del image, generated
                comparison = 'identical' if same_size and signature == stock.pixels(baseline_object.image) else 'different'
            else:
                original = baseline_object.m_Script
                original = original.encode('utf-8', 'surrogateescape') if isinstance(original, str) else bytes(original)
                comparison = 'identical' if original == data else 'different'
                signature = hashlib.sha256(data).hexdigest()
            if comparison != 'identical' and stock.matches(logical_path(bundle), name, signature):
                signatures[relative.casefold()] = True
            del baseline_object
        key = relative.casefold()
        if key in payloads:
            if payloads[key][1] != data:
                raise ValueError("Conflicting output resource: " + relative)
            continue
        plan_id = hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]
        payloads[key] = (relative, data, plan_id)
        plans.append({'id': plan_id, 'source': item['source'], 'asset': item['asset'], 'target': relative, 'resource': name, 'bundle': bundle, 'matched': matched, 'changed': name != item['target'], 'comparison': comparison, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'extraTexture': '__texture_' in name, **({'alphaMergedFrom': item['alphaObject'].read().m_Name} if merge_alpha else {}), **({'alphaResampling': item['alphaResampling']} if item.get('alphaResampling') else {})})
        if current and current.get('appearanceAliases'):
            plans[-1]['appearanceAliases'] = current['appearanceAliases']
    stock.classify(plans, signatures)
    if not plans:
        raise ValueError("No supported resource bindings found")
    if not roots:
        warnings.append({"code": "noBaseline"})
    elif any(not plan["matched"] and CHARACTER.search(plan["target"]) for plan in plans):
        warnings.append({"code": "unmatched"})
    if payload_sink is not None:
        payload_sink.update(payloads)
    selected_ids = export_selected(request, plans, payloads, bool(bundles), source_bindings=bindings if not bundles else None) if output else set()
    return {'success': True, **({'managedBindingsVersion': 1} if managed is not None else {}), 'kind': 'bundle' if bundles else 'm4a', 'platforms': sorted(platforms), 'plans': plans, 'warnings': warnings, 'matched': sum(p['matched'] for p in plans), 'renamed': sum(p['changed'] for p in plans), 'written': len(selected_ids), 'baselineCount': len(baseline), 'baselineFingerprint': baseline_fingerprint}


def reset_game_caches(listings):
    """A resident worker may outlive a game update or a change of game directory."""
    import gamedata
    import pc_layout
    import preview
    for contents in listings.values():
        contents.makers.clear()
    listings.clear()
    pc_layout.clear_game_cache()
    gamedata.clear_game_cache()
    preview.theme_art.cache_clear()


def serve():
    """Previews ask many small questions in a row; importing UnityPy alone takes most of a second.
    With --serve the worker answers one JSON line per request on stdin, in order, until stdin closes.
    A request may carry the manager's cacheKey of its source: the listing of that source is kept for
    the next requests (the few most recent), so writing an item does not read the source again."""
    # Only the game manifest is needed to list operator parts. Let that request
    # run while UnityPy prepares its generated classes for the first actual AB.
    if _SERVING:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1) as pool:
            _serve(pool.submit(_load_unity))
    else:
        _serve(None)


def _serve(loading):
    import preview
    listings = {}
    game = None
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        message = {}
        try:
            message = json.loads(line.decode("utf-8"))
            request = message["request"]
            if request.get("action") not in ("preview-index", "preview-extract", "preview-warm", "review-import", "operator-parts"):
                raise ValueError("Only previews are served")
            with contextlib.redirect_stdout(sys.stderr):
                catalogue = request["action"] == "operator-parts"
                warm_originals = request["action"] == "preview-warm" and request.get("originals")
                if loading is not None and not (catalogue or warm_originals):
                    loading.result()
                    loading = None
                if "gameVersion" in request:
                    current = (request.get("gamePath"), request["gameVersion"])
                    if game is not None and current != game:
                        reset_game_caches(listings)
                    game = current
                if request["action"] in ("review-import", "operator-parts"):
                    result = run(request)
                elif request["action"] == "preview-warm":
                    # Requests share one worker. Only warm the file listings here:
                    # unpacking the game's full asset index and profession table
                    # blocks the first click even for Mods that never need them.
                    game_roots(request.get("gamePath"))
                    result = {"success": True}
                else:
                    # Disk results survive a Mod toggle. The readers in Contents
                    # capture absolute file paths, so they cannot follow a rename.
                    stamp = request.get("cacheKey")
                    # HD changes only how an item is written. Both directories
                    # can use the same parsed source in this serial worker.
                    if stamp and request.get("enhance") is False:
                        stamp = stamp.removesuffix("-raw")
                    key = (stamp, request.get("source")) if stamp else None
                    contents = listings.pop(key, None) if key else None
                    if contents is None:
                        if key and len(listings) >= 3:
                            # The maker closures refer back to their Contents.
                            # Break that cycle before parsing the next bundle.
                            listings.pop(next(iter(listings))).makers.clear()
                        contents = preview.Contents(request)
                    contents.enhance = request.get("enhance") is not False
                    if key:
                        listings[key] = contents
                    result = preview.index(request, contents) if request["action"] == "preview-index" else preview.extract(request, contents)
        except Exception as error:
            result = {"success": False, "error": str(error)[:1000]}
        sys.stdout.buffer.write(json.dumps({"id": message.get("id"), "result": result}, ensure_ascii=False).encode("utf-8") + b"\n")
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    # A large build makes bundles in processes of its own: they start as this program does.
    import multiprocessing
    multiprocessing.freeze_support()
if _SERVING:
    serve()
elif __name__ == "__main__":
    try:
        # Scoped operations may carry several complete binding documents.
        limit = 32 * 1024 * 1024
        raw = sys.stdin.buffer.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("Worker request exceeds 32 MiB")
        request = json.loads(raw.decode("utf-8"))
        del raw
        with contextlib.redirect_stdout(sys.stderr):
            result = run(request)
    except Exception as error:
        result = {"success": False, "error": str(error)[:1000]}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
