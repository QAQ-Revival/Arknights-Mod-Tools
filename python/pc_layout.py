"""PC resource paths, with downloaded bundles taking precedence over install data."""
import json
import os
import re
import stat
import struct
from functools import lru_cache
from pathlib import Path, PurePosixPath

RESOURCE_MANIFEST = '.qaqr-resources.json'
HOT_UPDATE_LIST = 'hot_update_list.json'
CHARACTER = re.compile(r'char_\d+_[a-z0-9]+', re.I)
CHARACTER_DIRS = ('chararts', 'skinpack', 'charpack', 'arts/dynchars', 'refs/fx/texture/overseas')
SHARED_BUNDLES = ('arts/charavatars/avatar_hub.ab', 'arts/charportraits/portraits_hub.ab', 'arts/dynchars/effect.ab')
# Since 26-11-22 most game bundles carry a content tag in their file name
# (avatar_hub.ac3494.ab), which changes with the game version. Mods, bindings
# and earlier builds name a bundle by its logical path, without the tag.
CONTENT_TAG = re.compile(r'\.[0-9a-f]{6}(?=\.ab$)', re.I)


def logical_path(value):
    return CONTENT_TAG.sub('', value)


def logical_stem(file):
    return PurePosixPath(logical_path(file.name)).stem


@lru_cache(maxsize=4)
def _listing(root_value):
    """The version of a root's hot update list, its bundle file names by
    logical path and its resource manifest name, or None when the root has no
    readable list."""
    try:
        data = json.loads((Path(root_value) / HOT_UPDATE_LIST).read_text(encoding='utf-8'))
        names = {}
        for info in data['abInfos']:
            name = info['name']
            if name.lower().endswith('.ab'):
                names[logical_path(name).casefold()] = name.casefold()
        manifest = data.get('manifestName')
        return str(data['versionId']), names, manifest if isinstance(manifest, str) and re.fullmatch(r'[0-9a-f]{32}\.idx', manifest) else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def game_version(roots):
    """The newest hot update list version among the roots in use, or ''."""
    return max((listing[0] for listing in map(_listing, map(str, roots)) if listing), default='')


def read_manifest(data):
    """Bundle asset paths from the game's resource manifest (Torappu
    ResourceManifest, a FlatBuffer after a 128-byte signature): each logical
    bundle with the asset paths it holds."""
    buf = memoryview(data)[128:]
    def u32(position):
        return struct.unpack_from('<I', buf, position)[0]
    def field(table, slot):
        vtable = table - struct.unpack_from('<i', buf, table)[0]
        offset = 4 + 2 * slot
        return struct.unpack_from('<H', buf, vtable + offset)[0] if offset < struct.unpack_from('<H', buf, vtable)[0] else 0
    def string(table, slot):
        offset = field(table, slot)
        if not offset:
            return None
        position = table + offset + u32(table + offset)
        return bytes(buf[position + 4:position + 4 + u32(position)]).decode('utf-8')
    def tables(table, slot):
        offset = field(table, slot)
        if not offset:
            return []
        position = table + offset + u32(table + offset)
        start = position + 4
        end = start + u32(position) * 4
        if end > len(buf):
            raise ValueError('Truncated manifest table vector')
        return (at + offset for at, (offset,) in zip(range(start, end, 4), struct.iter_unpack('<I', buf[start:end])))
    root = u32(0)
    bundles = [string(table, 0) for table in tables(root, 1)]
    assets = {}
    # Asset rows share a handful of vtables. Read each layout once and resolve
    # each owning bundle on its first appearance, preserving asset and bundle order.
    slots = {}
    paths = [None] * len(bundles)
    signed = struct.Struct('<i').unpack_from
    for table in tables(root, 2):
        vtable = table - signed(buf, table)[0]
        offsets = slots.get(vtable)
        if offsets is None:
            offsets = slots[vtable] = (field(table, 1), field(table, 3))
        owner, name = offsets
        if not name:
            continue
        index = signed(buf, table + owner)[0] if owner else 0
        at = table + name
        at += u32(at)
        path = bytes(buf[at + 4:at + 4 + u32(at)]).decode('utf-8')
        if not path or not 0 <= index < len(bundles) or not bundles[index]:
            continue
        if paths[index] is None:
            logical = logical_path(bundles[index])
            paths[index] = assets.setdefault(logical.casefold(), (logical, []))[1]
        paths[index].append(path)
    return assets


@lru_cache(maxsize=4)
def _manifest(root_value):
    listing = _listing(root_value)
    if not listing or not listing[2]:
        return None
    try:
        file = checked_file(Path(root_value), listing[2])
        if file.stat().st_size > 256 * 1024 * 1024:
            return None
        return read_manifest(file.read_bytes())
    except (OSError, ValueError, struct.error, UnicodeDecodeError, IndexError):
        return None  # Without it, bundles are only found by name.


def bundle_assets(roots):
    """Each logical bundle in the game's current manifest, by its casefolded
    path, as (logical path, asset paths); None without a readable manifest."""
    for root in roots:
        manifest = _manifest(str(root))
        if manifest is not None:
            return manifest
    return None


def operator_parts(game_path):
    """Index parts from the current manifest once, without unpacking any AB."""
    assets = bundle_assets(game_roots(game_path)) or {}
    result = {}
    for bundle, (_, paths) in assets.items():
        story = re.fullmatch(r'avg/characters/avg_(\d+_[a-z0-9]+)_.*\.ab', bundle)
        if story:
            result.setdefault('char_'+story[1], set()).add(bundle)
            continue
        match = re.fullmatch(r'(chararts|skinpack|arts/dynchars)/(char_\d+_[a-z0-9]+)(.*?)\.ab', bundle)
        if not match:
            continue
        family, operator, suffix = match.groups()
        parts = result.setdefault(operator, set())
        if family == 'arts/dynchars':
            parts.add(bundle+'::dynamic::'+operator+re.sub(r'_[12]$', '', suffix).replace('@','#'))
            continue
        for asset in paths:
            if not asset.lower().endswith('.prefab'):
                continue
            name = asset.lower().rsplit('/', 1)[-1].removesuffix('.prefab').replace('@','#')
            if name.startswith('illust_'):
                role = 'illustration'
                name = re.sub(r'(?<=\d)b$|_spb?$', '', name[7:])
            elif name.startswith('build_'):
                role, name = 'base', name[6:]
            elif '/battle/prefabs/skins/character/' in asset.lower():
                role = 'battle'
            else:
                continue
            if family == 'chararts' and role != 'illustration':
                name = operator
            if name == operator or name.startswith(operator+'_'):
                parts.add(bundle+'::'+role+'::'+name)
    return {k: sorted(v) for k,v in result.items() if v}


def earlier_bundle_assets(roots):
    """Asset paths by logical bundle from a manifest the game kept from before
    an update: the downloads that game_roots no longer uses."""
    downloaded = Path(roots[-1]).parents[2] / 'PersistentData/Bundles'
    if any(Path(root) == downloaded for root in roots):
        return {}
    return _manifest(str(downloaded)) or {}


def relocations(roots, bundles, remembered):
    """For each logical bundle the game no longer has, the one bundle that now
    holds every asset it held, with those assets. remembered maps a logical
    bundle to its earlier asset paths."""
    current = bundle_assets(roots)
    if not current:
        return {}
    owner = {path.casefold(): logical for logical, paths in current.values() for path in paths}
    moved = {}
    for bundle in bundles:
        if bundle.casefold() in current:
            continue
        paths = {path.casefold() for path in remembered.get(bundle.casefold(), ())}
        # Assets the update removed are left to the resource checks that follow.
        targets = {owner[path] for path in paths if path in owner}
        if len(targets) == 1:
            moved[bundle] = (next(iter(targets)), frozenset(paths))
    return moved


def _listed(root, relative):
    """A file counts when its root lists it, or when the root has no list."""
    listing = _listing(str(root))
    return listing is None or listing[1].get(logical_path(relative).casefold()) == relative.casefold()


def _current_file(root, logical):
    """The file a root holds for a logical bundle path, under its tagged name when it has one."""
    listing = _listing(str(root))
    if listing is None:
        file = checked_file(root, logical)
    else:
        name = listing[1].get(logical.casefold())
        if not name:
            return None
        file = checked_file(root, name)
    return file if file.is_file() else None


def relative_path(value):
    if not isinstance(value, str) or not value or '\\' in value or ':' in value or any(ord(c) < 32 for c in value):
        raise ValueError('Invalid resource-relative path')
    parts = value.split('/')
    if any(part in ('', '.', '..') or part.endswith((' ', '.')) for part in parts):
        raise ValueError('Invalid resource-relative path')
    return PurePosixPath(value).as_posix()


def _linked(path):
    try:
        information = os.lstat(path)
    except OSError:
        return False  # Nothing is there; the caller finds that out.
    return stat.S_ISLNK(information.st_mode) or getattr(information, 'st_reparse_tag', 0) == stat.IO_REPARSE_TAG_MOUNT_POINT


def checked_file(root, relative):
    """The file at a relative path that has no parent references and passes through no link
    below root, so it cannot lie outside root."""
    file = root / relative_path(relative)
    current = file
    while current != root:
        if _linked(current):
            raise ValueError('Linked resource is not supported')
        current = current.parent
    return file


def game_roots(game_path):
    if not game_path:
        return []
    exe = Path(game_path).resolve()
    if exe.name.lower() != 'arknights.exe' or not exe.is_file():
        raise ValueError('Select Arknights.exe')
    data = exe.parent / 'Arknights_Data'
    downloaded, installed = data / 'PersistentData/Bundles', data / 'StreamingAssets/AB/Windows'
    # Downloads from before a game update are what the game replaces, not what it loads.
    old, new = _listing(str(downloaded)), _listing(str(installed))
    if old and new and old[0] < new[0]:
        return [installed]
    return [downloaded, installed]


def character_hints(request):
    values = request.get('characterIds', [])
    if not isinstance(values, list) or len(values) > 1000 or any(not isinstance(value, str) or not CHARACTER.fullmatch(value) for value in values):
        raise ValueError('Invalid operator identities')
    return {value.lower() for value in values}


@lru_cache(maxsize=4)
def _bundle_index(root_values):
    # Keep complete logical paths; a basename alone may identify audio, art and
    # battle packages simultaneously. PersistentData wins for the same path.
    found = {}
    for value in root_values:
        root = Path(value)
        if root.is_dir():
            for file in root.rglob('*.ab'):
                relative = file.relative_to(root).as_posix()
                if _listed(root, relative):
                    found.setdefault(logical_path(relative).casefold(), (logical_path(relative), file))
    return tuple(found.values())


def clear_game_cache():
    """The same install path can contain a different hot update after a game patch."""
    _listing.cache_clear()
    _manifest.cache_clear()
    _bundle_index.cache_clear()


def requested_bundles(roots, requested):
    found = {}
    unresolved = []
    for value in requested:
        if not isinstance(value, str) or not value.lower().endswith('.ab'):
            continue
        value = logical_path(relative_path(value))
        for root in roots:
            file = _current_file(root, value)
            if file:
                found[value.casefold()] = (value, file)
                break
        else:
            unresolved.append(value)
    if not unresolved:
        return list(found.values())
    indexed = _bundle_index(tuple(str(root) for root in roots))
    by_name = {}
    for relative, file in indexed:
        by_name.setdefault(PurePosixPath(relative).name.casefold(), []).append((relative, file))
    for value in unresolved:
        value = value.casefold()
        candidates = by_name.get(PurePosixPath(value).name, [])
        exact = [item for item in candidates if value == item[0].casefold() or value.endswith('/' + item[0].casefold())]
        if len(exact) == 1:
            candidates = exact
        elif len(candidates) > 1:
            parts = value.split('/')
            def score(item):
                other = item[0].casefold().split('/')
                count = 0
                for a, b in zip(reversed(parts), reversed(other)):
                    if a != b: break
                    count += 1
                return count
            best = max(map(score, candidates))
            candidates = [item for item in candidates if score(item) == best]
        if len(candidates) == 1:
            relative, file = candidates[0]
            root = next(root for root in roots if file.is_relative_to(root))
            checked_file(root, file.relative_to(root).as_posix())
            found[relative.casefold()] = (relative, file)
    return list(found.values())


def current_bundles(roots, ids, requested=()):
    """Return one physical source for each full logical bundle path."""
    ids = {value.lower() for value in ids}
    requested = set(requested)
    found = {relative.casefold(): (relative, file) for relative, file in requested_bundles(roots, requested)}
    for root in roots:
        for category in CHARACTER_DIRS if ids else ():
            directory = checked_file(root, category)
            if not directory.is_dir():
                continue
            iterator = directory.rglob('*.ab') if category.startswith('refs/') else directory.glob('*.ab')
            for file in iterator:
                # Neither the .ab extension nor a six-digit content tag can hold a character id.
                if not any(match.lower() in ids for match in CHARACTER.findall(file.name)):
                    continue
                relative = file.relative_to(root).as_posix()
                checked_file(root, relative)
                if _listed(root, relative):
                    found.setdefault(logical_path(relative).casefold(), (logical_path(relative), file))
        for relative in SHARED_BUNDLES:
            prefix = 'charavatars_' if 'charavatars' in relative else 'charportraits_' if 'charportraits' in relative else 'effect__texture_'
            if relative not in requested and PurePosixPath(relative).name not in requested and not any(value.startswith(prefix) for value in requested):
                continue
            file = _current_file(root, relative)
            if file:
                found.setdefault(relative.casefold(), (relative, file))
    return [found[key] for key in sorted(found)]


def read_bindings(root, *, max_manifests=1000, known=(), manifests=None, managed=None, include_aliases=False):
    """Read metadata next to each imported Mod, including deployed Mod subfolders.
    known holds files a listing of root already found to be regular files reached through
    no link (worker.source_files); only a bound file outside it is looked at on its own."""
    bindings = {}

    def add(parent, items, assets, supplied=False):
        if not isinstance(items, list) or len(items) > 20000 or not isinstance(assets, dict):
            raise ValueError('Invalid resource manifest')
        assets = {str(key).casefold(): value for key, value in assets.items()}
        seen = set() if supplied else None
        for item in items:
            if not isinstance(item, dict):
                raise ValueError('Invalid resource binding')
            file = parent / relative_path(item.get('file'))
            bundle = relative_path(item.get('bundle'))
            target = relative_path(item.get('target'))
            if '/' in target or not bundle.lower().endswith('.ab'):
                raise ValueError('Invalid resource binding')
            if supplied:
                # Manager input can only describe files in the link-free scan.
                # It cannot introduce a new path. Physical bindings win, just
                # as they do for preview-index.
                if file in seen:
                    raise ValueError('Duplicate managed binding')
                seen.add(file)
                if file in bindings or file not in known:
                    continue
            elif file in bindings or (file not in known and not checked_file(parent, item['file']).is_file()):
                raise ValueError('Missing or duplicate resource binding')
            binding = bindings[file] = {'bundle': bundle, 'target': target}
            paths = assets.get(bundle.casefold())
            if isinstance(paths, list) and 0 < len(paths) <= 10000 and all(isinstance(path, str) and path for path in paths):
                binding['assets'] = paths
            if include_aliases and item.get('appearanceAliases') is not None:
                aliases = item['appearanceAliases']
                if not isinstance(aliases, list) or len(aliases) > 32 or any(
                        not isinstance(alias, str) or not 0 < len(alias) <= 512 or any(ord(c) < 32 for c in alias)
                        for alias in aliases):
                    raise ValueError('Invalid appearance aliases')
                binding['appearanceAliases'] = aliases

    def visit(directory):
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink() or entry.is_junction():
                    if entry.name == RESOURCE_MANIFEST:
                        raise ValueError('Linked resource is not supported')
                elif entry.is_dir(follow_symlinks=False):
                    if not entry.name.lower().startswith(('disable_', 'disabled_')):
                        visit(entry.path)
                elif entry.name == RESOURCE_MANIFEST:
                    manifests.append(Path(entry.path))
    # A managed deployment collects these in the same walk as its input files.
    if manifests is None:
        manifests = []
        visit(root)
    manifests.sort()
    if len(manifests) > max_manifests:
        raise ValueError('Too many resource manifests')
    for manifest in manifests:
        if manifest.stat().st_size > 8 * 1024 * 1024:
            raise ValueError('Resource manifest is too large')
        data = json.loads(manifest.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('schemaVersion') != 1:
            raise ValueError('Invalid resource manifest')
        add(manifest.parent, data.get('resources'), data.get('bundleAssets', {}))
    if managed is not None:
        if not isinstance(managed, dict):
            raise ValueError('Invalid managed bindings')
        add(root, managed.get('bindings'), managed.get('bindingAssets', {}), supplied=True)
    return bindings
