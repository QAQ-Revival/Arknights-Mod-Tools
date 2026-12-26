"""Rebuild external PC bundles from current local originals, without game writes."""
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from functools import lru_cache
from itertools import chain, permutations
from pathlib import Path, PurePosixPath

import UnityPy
from PIL import Image
from UnityPy.enums import TextureFormat
from worker import BUNDLE_EXTS, bundle_records, normalized, source_files
from quality import art_size, bundle_quality, has_straight_alpha, page_enabled, pc_page, reconstruct, spine_size
from texture_pairs import companions, read_rgba, scaled, stock_effect, use_mask
from file_hashes import FileHashes, write_bundle
from pc_layout import CHARACTER, bundle_assets, character_hints, checked_file, current_bundles, earlier_bundle_assets, game_roots, game_version, read_bindings, relative_path, relocations

MAX_BUNDLES = 4096
PARTIAL_INDEX = 'bundle-index.partial.jsonl'
TARGET_INDEX = 'bundle-targets.json'
# 2: a chibi with one skeleton for both sides has its model among the targets.
TARGET_SCHEMA = 2


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def report(phase, done, total):
    """One line per bundle on stderr: the caller only stops a build that falls silent."""
    try:
        sys.stderr.write('\t'.join(('QAQR-PROGRESS', phase, str(done), str(total))) + '\n')
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError):
        pass  # The caller is gone. Finish anyway: the next build takes these bundles over.


def unhindered(action):
    """Replace or remove a file that a reader may hold for a moment: the manager's check
    of the library, which only reads, or a scanner."""
    for attempt in range(8):
        try:
            return action()
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.05 * (attempt + 1))


def place(target, write=None, *, bundle=None):
    """A file appears under its name complete, or not at all."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + '.new')
    temporary.unlink(missing_ok=True)
    def publish():
        unhindered(lambda: os.replace(temporary, target))
    if bundle is not None:
        return write_bundle(temporary, bundle, publish)
    write(temporary)
    publish()


# A library build makes each bundle on its own, so several are made at once, each in a process of
# its own: parsing and writing a bundle is Python work that one process does on one core. A patch
# for the running game, of a few bundles, is made in the worker itself, which saves the start-up.
PARALLEL_FROM = 8


def build_workers(request, count):
    wanted = request.get('buildWorkers')
    if isinstance(wanted, int) and wanted >= 1:
        return min(wanted, count, 16)
    if count < PARALLEL_FROM:
        return 1
    # Half the logical processors leaves the machine responsive; each process holds one bundle.
    return max(1, min(count, (os.cpu_count() or 2) // 2, 8))


class Pool:
    """The processes a build shares between reading the originals and making the bundles,
    started when the first batch large enough for them comes."""
    def __init__(self, request):
        self.request, self.executor = request, None

    def run(self, function, tasks, progress=None):
        """Results in the order of the tasks. `progress(done, index, result)` hears of each as it
        comes, in the order they finish. The first error stops the rest."""
        workers = build_workers(self.request, len(tasks))
        results = [None] * len(tasks)
        if workers == 1:
            for index, task in enumerate(tasks):
                results[index] = function(task)
                if progress:
                    progress(index + 1, index, results[index])
            return results
        if self.executor is None:
            self.executor = ProcessPoolExecutor(max_workers=build_workers(self.request, MAX_BUNDLES), initializer=_child_started)
        pending = {self.executor.submit(function, task): index for index, task in enumerate(tasks)}
        try:
            for done, future in enumerate(as_completed(pending), 1):
                index = pending.pop(future)
                results[index] = future.result()
                if progress:
                    progress(done, index, results[index])
        except BaseException:
            for future in pending:
                future.cancel()
            raise
        return results

    def close(self):
        if self.executor is not None:
            self.executor.shutdown(wait=True, cancel_futures=True)


def target_names(task):
    """The names of every object of an original a Mod file can replace."""
    relative, original, aliases, inferred = task
    records, _, _ = bundle_records(Path(original), **({'aliases': aliases} if aliases else {}))
    split = {normalized(r['target']) for r in records if r.get('alphaObject')}
    # Only migrating legacy hits. An opaque colour and its separate mask
    # already made the correct v1 output. Avoid rewriting those large bundles.
    for key, file in inferred:
        if key in split and use_mask(read_rgba(file), True):
            split.discard(key)
    return [record['target'] for record in records], split


def _child_started():
    # The worker's stdout carries its answer to the manager and nothing else.
    sys.stdout = sys.stderr


def texture_replacements(record, file, companion, explicit):
    """Follow the game's actual material/Sprite, retaining its object graph."""
    image = read_rgba(file)
    mask = record.get('alphaObject')
    if record.get('alphaAmbiguous'):
        # A shared material may also be used without a mask. Keep direct
        # replacements, never invent an unproven channel conversion.
        if companion and not explicit:
            raise ValueError('Ambiguous separate alpha for ' + record['target'])
        yield record['object'], image
        return
    if companion and use_mask(image, companion[1]):
        if mask is None:
            image.putalpha(scaled(read_rgba(companion[0]).getchannel('R'), image.size))
        elif not explicit:
            yield mask, read_rgba(companion[0])
    elif mask and not explicit:
        # The game uses a separate texture but this Mod already has an alpha channel.
        if not record.get('alphaTransformCompatible', True):
            raise ValueError('Separate alpha uses different UV transforms for ' + record['target'])
        original = mask.read()
        channel = scaled(image.getchannel('A'), (original.m_Width, original.m_Height))
        yield mask, channel.convert('RGBA')
    yield record['object'], image


def pixels(image):
    return image.size, hashlib.sha256(image.tobytes()).digest()


def model_pages(records, winners, identity):
    """Only pages whose effective atlas supplies logical dimensions are scalable.
    Atlas files with no size fall back to physical texel coordinates in Unity."""
    from spine import read_atlas
    pages = set()
    for rec in records:
        target = rec['target'].lower()
        if not target.endswith('.atlas'):
            continue
        override = winners.get(identity(rec['object']))
        try:
            if override:
                raw = override[1].read_text('utf-8-sig')
            else:
                raw = rec['object'].read().m_Script
                if isinstance(raw, bytes):
                    raw = raw.decode('utf-8-sig')
            atlas = read_atlas(raw)
            for i, page in enumerate(atlas['pages']):
                if page.get('width', 0) > 0 and page.get('height', 0) > 0:
                    pages.add(target[:-6] + (f'__page{i+1}' if len(atlas['pages']) > 1 else ''))
        except (ValueError, UnicodeError, IndexError, KeyError, TypeError):
            continue
    return pages


def enhanced_texture(image, original, target, pages, relative):
    name = target.lower().removesuffix('.png').removesuffix('[alpha]')
    if name in pages:
        size = spine_size(image.size)
        if size != image.size:
            return reconstruct(image, size, premultiplied=not has_straight_alpha(image),
                               chibi=name.startswith(('front_', 'back_', 'build_')))
    elif name.startswith('illust_') or relative.lower().startswith(('avg/imgs/', 'avg/characters/', 'arts/ui/namecardskin/')):
        # Native sprite geometry can bind a subrectangle. Restore the PC plate
        # size only for proportional inputs and never expand beyond it.
        size = art_size(image.size, (original.m_Width, original.m_Height))
        return reconstruct(image, size)
    return image


def split_page(colour, mask):
    """Reconstruct one colour/coverage pair in a common texel space."""
    if colour.size != mask.size or max(colour.size) > 2048:
        return None
    combined = colour.convert('RGBA')
    combined.putalpha(mask.getchannel('R'))
    if has_straight_alpha(combined):
        return None
    result = reconstruct(combined, spine_size(combined.size), premultiplied=True, split=True)
    return result.convert('RGB').convert('RGBA'), result.getchannel('A').convert('RGBA')


def build_one(task):
    """Make one bundle from its original and the files that replace objects in it, write it into
    the build, and return its index entry. Runs in a process of its own in a large build."""
    relative, original, source = task['relative'], Path(task['original']), Path(task['source'])
    approved_pairs, file_hashes = task['approvedPairs'], task['fileHashes']
    targets = [(target, Path(file)) for target, file in task['targets']]
    aliases = [(stem, paths) for stem, paths in task['aliases']]
    records, _, platforms, env = bundle_records(original, return_env=True, **({'aliases': aliases} if aliases else {}))
    by_target = {record['target']: record for record in records}
    selected = [(by_target[target], file) for target, file in targets if target is not None]
    pairs = task.get('companions', {})
    if any(platform not in (5, 19) for platform in platforms):
        raise ValueError("The selected game has non-Windows bundle resources")
    before_ids = sorted((obj.path_id, obj.type.name) for obj in env.objects)
    identity = lambda obj: (obj.assets_file.name, obj.path_id)
    # Resolve conflicts before generating any mask. A losing colour must never
    # contribute its alpha to the winning Mod.
    winners = {}
    for record, file in selected:
        oid = identity(record['object'])
        if oid in winners:
            previous = winners[oid][1]
            pair = tuple(sorted((p.relative_to(source).as_posix(), file_hashes[str(p)]) for p in (previous, file)))
            if pair[0][1] != pair[1][1] and pair not in approved_pairs:
                raise ValueError('Conflicting modifications to the same PC object: ' + relative + ' / ' + record['target'])
        winners[oid] = record, file
    # Apply paired masks through the winning colour. A genuinely separate
    # mask-only override stays independent.
    for record, file in selected:
        alpha = record.get('alphaObject')
        if not alpha or identity(alpha) not in winners:
            continue
        alpha_file = winners[identity(alpha)][1]
        pair = pairs.get(str(file))
        if pair and pair[0] == str(alpha_file):
            del winners[identity(alpha)]
    direct_files = {str(f) for _, f in winners.values()}
    changed = []
    enhanced_ids = set()
    expected = {}
    labels = {identity(r['object']): r['target'] for r in records}
    pages = model_pages(records, winners, identity)
    rule = task.get('quality', True)
    def reference_scripts(target):
        name = target.lower()
        if not name.startswith(('front_', 'back_', 'build_')) or name[:-4] not in pages:
            return False
        if by_target[target].get('alphaObject') or by_target[target].get('alphaAmbiguous'):
            return False
        scripts = {}
        for ext in ('.atlas', '.skel'):
            rec = by_target.get(target[:-4] + ext)
            if not rec:
                return False
            override = winners.get(identity(rec['object']))
            script = rec['object'].read().m_Script
            original_bytes = script.encode('utf-8', 'surrogateescape') if isinstance(script, str) else bytes(script)
            scripts[ext] = (override[1].read_bytes() if override else original_bytes, original_bytes)
        return scripts

    # Compare against pristine scripts before saving any replacement object.
    guided = {r['target']: scripts for r, _ in winners.values() if r['kind'] == 'texture'
              and page_enabled(rule, r['target']) and (scripts := reference_scripts(r['target']))}
    def write_texture(obj, image, target, *, ready=False):
        oid = identity(obj)
        data = obj.read()
        enhanced = image
        if not ready and page_enabled(rule, target):
            if target in guided:
                enhanced = pc_page(image, data, relative, target, guided[target]) or image
            if enhanced is image:
                enhanced = enhanced_texture(image, data, target, pages, relative)
        signature = pixels(enhanced)
        if oid in expected and expected[oid] != signature:
            raise ValueError('Conflicting separate alpha for ' + target)
        data.set_image(enhanced, target_format=TextureFormat.RGBA32)
        if ready or enhanced is not image:
            enhanced_ids.add(oid)
            if data.m_TextureSettings.m_FilterMode == 0:
                data.m_TextureSettings.m_FilterMode = 1
        data.save()
        expected[oid] = signature
        changed.append(target)
    def write_pair(rec, image, mask):
        target = rec['target']
        alpha = rec.get('alphaObject')
        if (not alpha or not page_enabled(rule, target) or not rec.get('alphaTransformCompatible', True) or rec.get('alphaAmbiguous')
                or not target.lower().startswith(('front_', 'back_', 'build_'))
                or target.lower().removesuffix('.png') not in pages):
            return False
        fixed = split_page(image, mask)
        if fixed is None:
            return False
        write_texture(rec['object'], fixed[0], target, ready=True)
        write_texture(alpha, fixed[1], labels.get(identity(alpha), alpha.read().m_Name), ready=True)
        return True
    for record, file in winners.values():
        if record["kind"] == "texture":
            alpha = record.get('alphaObject')
            companion = pairs.get(str(file))
            explicit = identity(alpha) in winners if alpha else companion and companion[0] in direct_files
            replacements = list(texture_replacements(record, file, companion, explicit))
            if len(replacements) == 2 and write_pair(record, replacements[1][1], replacements[0][1]):
                continue
            for obj, image in replacements:
                write_texture(obj, image, labels.get(identity(obj), record['target']))
        elif record["kind"] == "spine":
            data = record['object'].read()
            raw = file.read_bytes()
            data.m_Script = raw.decode("utf-8", "surrogateescape")
            data.save()
            expected[identity(record['object'])] = raw
            changed.append(record['target'])
        else:
            raise ValueError("Unsupported resource binding")
    if task.get('originalHD'):
        from worker import texture_picture
        for rec in records:
            obj, target = rec['object'], rec['target']
            if rec['kind'] != 'texture' or identity(obj) in expected or not page_enabled(rule, target):
                continue
            if target.lower().removesuffix('.png').removesuffix('[alpha]') not in pages:
                continue
            data = obj.read()
            size = data.m_Width, data.m_Height
            if spine_size(size) != size:
                image = texture_picture(data).convert('RGBA')
                alpha = rec.get('alphaObject')
                if (alpha and identity(alpha) not in expected and identity(alpha) not in winners and
                        write_pair(rec, image, texture_picture(alpha.read()).convert('RGBA'))):
                    continue
                write_texture(obj, image, target)
    if not changed and not targets:
        return None
    preserved = {identity(obj): hashlib.sha256(obj.get_raw_data()).digest() for obj in env.objects if identity(obj) not in expected}
    if len(env.files) != 1:
        raise ValueError("Unexpected bundle root layout")
    encoded = next(iter(env.files.values())).save(packer="lz4")
    # Reparse every generated package and preserve the PC object graph.
    checked = UnityPy.load(encoded)
    if sorted((obj.path_id, obj.type.name) for obj in checked.objects) != before_ids:
        raise ValueError("Generated bundle object identity changed")
    if sorted({int(asset.target_platform) for asset in checked.assets}) != platforms:
        raise ValueError("Generated bundle platform changed")
    checked_objects = {identity(obj): obj for obj in checked.objects}
    for oid, original_digest in preserved.items():
        if hashlib.sha256(checked_objects[oid].get_raw_data()).digest() != original_digest:
            raise ValueError("An unrelated PC object changed during serialization")
    for oid, signature in expected.items():
        actual = checked_objects[oid].read()
        if isinstance(signature, tuple):
            if pixels(actual.image.convert('RGBA')) != signature:
                raise ValueError("Texture pixel round-trip check failed")
        elif actual.m_Script.encode("utf-8", "surrogateescape") != signature:
            raise ValueError("Spine byte round-trip check failed")
    replacement = 'bundles/' + relative
    stamp = place(Path(task['stage']) / replacement, bundle=encoded)
    return {"source": task['sourcePath'], "replacement": replacement, "sourceSha256": task['beforeHash'], "replacementSha256": hashlib.sha256(encoded).hexdigest(), "_writtenStamp": stamp,
            "_stats": {"originalBytes": original.stat().st_size, "outputBytes": len(encoded),
                       "objects": Counter(checked_objects[oid].type.name for oid in expected),
                       "enhancedTextures": len(enhanced_ids)},
            "textureLayout": 7, "quality": rule, "originalHD": bool(task.get('originalHD')), "resources": changed, "logical": relative, "inputs": sorted({file.relative_to(source).as_posix() for _, file in targets}),
            "inputFingerprint": task['inputFingerprint'], "assets": task['assets']}


def read_cache(directories):
    """Bundles of earlier builds by logical path. A finished build has an index;
    one that stopped lists each bundle it added since on a line of its own."""
    cache = {}
    for directory in directories:
        root = Path(directory).resolve()
        try:
            data = json.loads((root / 'bundle-index.json').read_text(encoding='utf-8'))
            entries = data['bundles'] if data['schemaVersion'] == 1 else []
        except (OSError, ValueError, KeyError, TypeError):
            entries = []
        entries = list(entries) if isinstance(entries, list) else []
        try:
            lines = (root / PARTIAL_INDEX).read_text(encoding='utf-8').splitlines()
        except (OSError, ValueError):
            lines = []
        for line in lines:
            try:
                entries.append(json.loads(line))
            except ValueError:
                pass  # The build stopped while writing this line.
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get('logical'), str):
                cache.setdefault(entry['logical'].casefold(), []).append((entry, root))
    return cache


def read_targets(directory):
    """Names of every target in an original, including those no Mod uses yet.
    A loose file can match more than one bundle. Remembering only the previous
    matches would miss new or ambiguous bindings on the next build."""
    try:
        data = json.loads(checked_file(Path(directory), TARGET_INDEX).read_text(encoding='utf-8'))
        if data.get('schemaVersion') == TARGET_SCHEMA and isinstance(data.get('bundles'), dict):
            return data['bundles']
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def picture_area(file):
    try:
        with file.open('rb') as stream:
            head = stream.read(24)
        return int.from_bytes(head[16:20], 'big') * int.from_bytes(head[20:24], 'big') if head[12:16] == b'IHDR' else 0
    except OSError:
        return 0


def left_behind(unbound, items, found):
    """The files a Mod does without on the current game, of those that match nothing in it.
    An update moves effect textures into bundles that operators share, or drops them, while the
    part itself stays as it was; the game's own are used for those. What makes the part has to be
    there in full: models with their atlases and pages, and of loose pictures the large ones.
    A Mod that lost any of that is not in the result, so that it is never half applied."""
    groups = {}
    for item in items:
        groups.setdefault(item['mod'], []).append(item)
    result = {}
    for mod in {item['mod'] for item in unbound}:
        gone = [item for item in unbound if item['mod'] == mod]
        if any(not item['bundle'] or found.get(item['file']) for item in gone):
            continue  # Unbound for another reason: it has no bundle, or fits more than once.
        def spare(item):
            peers = [peer for peer in groups[mod] if peer['bundle'].casefold() == item['bundle'].casefold()]
            if '__texture_' not in item['key'] or not any(found.get(peer['file']) for peer in peers):
                return False
            if any('__texture_' not in peer['key'] for peer in peers):
                return True
            return picture_area(item['file']) * 2 < max(picture_area(peer['file']) for peer in peers)
        if all(item['bundle'] for item in groups[mod]) and all(map(spare, gone)):
            result[mod] = gone
    return result


def input_fingerprints(items, source, hash_file, approved_pairs, previous=()):
    """The fingerprint of one bundle's inputs, then the one older builds stored.
    A conflict approval concerns the bundle both of its files go into; older
    builds counted every approval, so confirming one rebuilt every bundle."""
    inputs = [(item['file'].relative_to(source).as_posix(), item['key'], hash_file(item['file'])) for item in items]
    names = {name for name, _, _ in inputs}
    def fingerprint(pairs, rows=inputs):
        return hashlib.sha256(json.dumps([rows, pairs], ensure_ascii=False).encode('utf-8')).hexdigest()
    relevant = sorted(pair for pair in approved_pairs if all(name in names for name, _ in pair))
    current = fingerprint(relevant), fingerprint(sorted(approved_pairs))
    if not inputs or relevant or not previous:
        return current
    # Filing a package differently changes only the deployment's top-level Mod
    # IDs: one package can become several, each with some of its files. Verify
    # the old fingerprint again using the *current* targets and bytes, in their
    # order now and in those the packages can have had. Files of distinct targets
    # do not depend on it. Ambiguous relative paths and conflict approvals never qualify.
    tails = [name.partition('/')[2] for name, _, _ in inputs]
    if not all(tails) or len(set(tails)) != len(inputs):
        return current
    for entry, _ in previous:
        if entry.get('inputFingerprint') in current:
            return current
        old = entry.get('inputs')
        if not isinstance(old, list) or len(old) != len(inputs) or not all(isinstance(n, str) for n in old):
            continue
        prior = {name.partition('/')[2]: name for name in old}
        if prior.keys() != set(tails):
            continue
        renamed = [(prior[tail], key, digest) for tail, (_, key, digest) in zip(tails, inputs)]
        orders = [renamed]
        packages = {}
        for row in sorted(renamed):
            packages.setdefault(row[0].partition('/')[0], []).append(row)
        if len(packages) <= 5 and len({key for _, key, _ in renamed}) == len(renamed):
            orders = chain(orders, ([row for rows in order for row in rows] for order in permutations(packages.values())))
        if any(fingerprint([], rows) == entry.get('inputFingerprint') for rows in orders):
            return (*current, entry['inputFingerprint'])
    return current


def input_fingerprint(items, source, hash_file, approved_pairs):
    return input_fingerprints(items, source, hash_file, approved_pairs)[0]


def cached_bundle(previous, original_hash, fingerprints, hash_file=digest):
    """A usable entry, or the reason the closest match could not be reused."""
    reason = 'gameBundleChanged' if previous else 'noEntry'
    for entry, directory in previous:
        try:
            if entry['sourceSha256'] != original_hash:
                continue
            if entry.get('inputFingerprint') not in fingerprints:
                if reason != 'invalidOutput':
                    reason = 'inputsChanged'
                continue
            reason = 'invalidOutput'
            file = checked_file(directory, entry['replacement'])
            if file.is_file() and hash_file(file) == entry['replacementSha256']:
                return ({**entry, 'inputFingerprint': fingerprints[0]}, file), None
        except (KeyError, TypeError, ValueError, OSError):
            continue  # An unusable entry is rebuilt like a missing one.
    return None, reason


def build_bundles(request):
    """hashStore names the file that remembers content hashes between builds. A dry run
    reads it and writes nothing; a build of the whole library keeps what it met."""
    hashes = FileHashes(request.get('hashStore'))
    dry_run = request.get('dryRun') is True
    scoped = request.get('scopeSources') is not None or request.get('scopeSource') is not None
    pool = Pool(request)
    try:
        result = _build(request, hashes, pool)
    except BaseException:
        if not dry_run:
            hashes.save(only_used=False)  # What a failed build read is still true of those files.
        raise
    finally:
        pool.close()
    if not dry_run:
        hashes.save(only_used=not scoped)
    return {**result, 'filesRead': hashes.read}


def _build(request, hashes, pool):
    source = Path(request["source"]).resolve(strict=True)
    roots = game_roots(request.get("gamePath"))
    if not roots:
        raise ValueError("Select the current Arknights.exe before preparing PC bundles")
    game = Path(request["gamePath"]).resolve(strict=True)
    # A dry run plans a full build and reports what it would leave out, without writing.
    dry_run = request.get('dryRun') is True
    scopes = request.get('scopeSources')
    if scopes is None and request.get('scopeSource') is not None:
        scopes = [request['scopeSource']]
    scoped = scopes is not None
    # A patch for the running game is a new directory. A build of the library works in its
    # directory, which may hold an earlier build.
    output = None if dry_run else Path(request["output"]).resolve()
    if output and ((scoped and output.exists()) or output.is_relative_to(source) or source.is_relative_to(output) or output.is_relative_to(game.parent)):
        raise ValueError("Output must be outside the game and Mod library, and new for a patch")
    # A user confirmation approves exact resource pairs, including their bytes.
    # Changed files and ordinary standalone conversions still reject overlaps.
    marker = source / '.qaqr-m4a.json'
    deployment = json.loads(marker.read_text(encoding='utf-8')) if marker.is_file() else {}
    deployed = deployment.get('owner') == 'qaqr-arknights-v1'
    manifests = [] if deployed else None
    inputs = source_files(source, max_files=100000, manifests=manifests)
    approved_pairs = set()
    if deployed:
        approved_pairs = {tuple(sorted((item['file'], item['sha256']) for item in pair)) for pair in deployment.get('approvedResourcePairs', [])}
        priority = {name: index for index, name in enumerate(deployment.get('modOrder', []))}
        inputs.sort(key=lambda file: (priority.get(file.relative_to(source).parts[0], -1), file.as_posix()))
    # A disabled version's bindings live in the manager, before deployment creates its copies.
    probe = request.get('probeBindings') if dry_run and not scoped and not deployed else None
    bindings = read_bindings(source, max_manifests=10000, known=set(inputs), manifests=manifests, managed=probe)
    # Each top-level folder of a deployment is one Mod.
    excluded = request.get('excludeMods', [])
    if not isinstance(excluded, list) or len(excluded) > 10000 or any(not isinstance(value, str) for value in excluded):
        raise ValueError('Invalid excluded Mod list')
    excluded = set(excluded)
    resources = []
    for file in inputs:
        if file.suffix.lower() in BUNDLE_EXTS:
            raise ValueError("Convert raw Mod bundles into resources before enabling them")
        if file.suffix.lower() not in (".png", ".skel", ".atlas", ".json"):
            raise ValueError("Source loader supports character PNG/Spine resources only: " + file.name)
        binding = bindings.get(file, {})
        path = file.relative_to(source).parts
        mod = path[0] if len(path) > 1 else ''
        if mod not in excluded:
            resources.append({'file': file, 'key': normalized(binding.get('target', file.name)), 'bundle': binding.get('bundle'), 'mod': mod})
    hash_file = hashes.digest
    hash_resource = lru_cache(maxsize=None)(hash_file)
    # The bundles of the library's own directory come first: those are kept where they are.
    # resumeDirectories and cacheDirectory are other builds whose bundles may be taken over.
    resume_directories = request.get('resumeDirectories', [])
    if not isinstance(resume_directories, list) or len(resume_directories) > 64 or any(not isinstance(value, str) or not value for value in resume_directories):
        raise ValueError('Invalid resume directory list')
    own = [*([output] if output and not scoped else []), *([request['cacheDirectory']] if request.get('cacheDirectory') else [])]
    cache = read_cache([*own[:1], *resume_directories, *own[1:]])
    for directory in own:
        hashes.learn(Path(directory) / '.qaqr-verified.tsv')
    # One patch may cover several toggled Mods (scopeSources); each must bind
    # unambiguously, or the caller retries them as separate patches.
    if scoped and (not isinstance(scopes, list) or not scopes or len(scopes) > 1000):
        raise ValueError('Invalid scope list')
    supplied = request.get('scopeBindings')
    if 'scopeBindings' in request and (not scoped or not isinstance(supplied, list) or len(supplied) != len(scopes)):
        raise ValueError('Invalid scope bindings')
    scope_sources = []
    for index, value in enumerate(scopes or ()):
        scope = Path(value).resolve(strict=True)
        documents = []
        inputs_in_scope = source_files(scope, manifests=documents)
        found = read_bindings(scope, known=set(inputs_in_scope), manifests=documents,
                              managed=supplied[index] if supplied is not None else None)
        scope_sources.append((scope, found, inputs_in_scope))
    # A game update may move a bundle's assets into another bundle. The assets
    # it held, remembered by the Mod, by earlier builds or by the manifest the
    # game kept from before the update, lead to the bundle that holds them now.
    # It is read as the bundle the Mod was made for, so Mod files keep their names.
    current_assets = bundle_assets(roots) or {}
    remembered = {key: paths for key, (_, paths) in earlier_bundle_assets(roots).items()}
    for entries in cache.values():
        for entry, _ in entries:
            if isinstance(entry.get('assets'), dict):
                remembered.update((str(key).casefold(), paths) for key, paths in entry['assets'].items() if isinstance(paths, list))
    all_bindings = [*bindings.values(), *(binding for _, found, _ in scope_sources for binding in found.values())]
    remembered.update((binding['bundle'].casefold(), binding['assets']) for binding in all_bindings if binding.get('assets'))
    moved = relocations(roots, {binding['bundle'] for binding in all_bindings}, remembered)
    aliases = {}
    for bundle, (target, paths) in moved.items():
        alias = (PurePosixPath(bundle).stem, paths)
        if alias not in aliases.setdefault(target.casefold(), []):
            aliases[target.casefold()].append(alias)
    for item in resources:
        if item['bundle'] in moved:
            item['bundle'] = moved[item['bundle']][0]
    pairs = companions(resources)

    def records_of(relative, original, **options):
        found = aliases.get(relative.casefold())
        return bundle_records(original, **options, **({'aliases': found} if found else {}))
    # One loose resource used to force a Unity parse of every original, even on
    # a cache hit. The names depend on the original bytes, its logical name and
    # any views of relocated assets. No Unity objects survive this lookup.
    loose = any(not item['bundle'] for item in resources)
    previous_targets = read_targets(own[0]) if loose and own else {}
    scanned_targets = {}
    def targets_of(relative, original, original_hash):
        views = [(stem, sorted(paths)) for stem, paths in aliases.get(relative.casefold(), [])]
        key = hashlib.sha256(json.dumps([relative, original_hash, views]).encode()).hexdigest()
        names = scanned_targets.get(key, previous_targets.get(key))
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            records, _, _ = records_of(relative, original)
            names = [record['target'] for record in records]
            names_read[relative, original_hash] = names, {normalized(r['target']) for r in records if r.get('alphaObject')}
        scanned_targets[key] = names
        return names
    def remembered_assets(relative):
        """The assets a bundle holds and those of the bundles read as part of it."""
        own = current_assets.get(relative.casefold())
        result = {own[0]: own[1]} if own else {}
        result.update((bundle, sorted(paths)) for bundle, (target, paths) in moved.items() if target.casefold() == relative.casefold())
        return result
    affected = set()
    if scoped:
        previous = request.get('affectedBundles', [])
        if not isinstance(previous, list) or len(previous) > MAX_BUNDLES:
            raise ValueError('Invalid affected bundle list')
        affected.update(relative_path(value).casefold() for value in previous)
        for scope, scope_bindings, inputs_in_scope in scope_sources:
            scope_files = [file for file in inputs_in_scope if file.suffix.lower() in ('.png', '.skel', '.atlas', '.json')]
            def scope_bundle(file):
                bundle = scope_bindings.get(file, {}).get('bundle')
                return moved[bundle][0] if bundle in moved else bundle
            scope_inputs = [{'file': file, 'key': normalized(scope_bindings.get(file, {}).get('target', file.name)),
                             'bundle': scope_bundle(file)} for file in scope_files]
            # A split mask with no target of its own travels with the colour.
            attached = {mask for mask, _ in companions(scope_inputs).values()}
            scope_items = [(item['key'], item['bundle']) for item in scope_inputs if item['file'] not in attached]
            scope_ids = {match.lower() for file in scope_files for match in CHARACTER.findall(file.name)}
            scope_ids.update(character_hints(request))
            scope_requested = [bundle or key for key, bundle in scope_items]
            scope_matches = {item: set() for item in scope_items}
            if scope_items and all(bundle for _, bundle in scope_items):
                for item in scope_items:
                    scope_matches[item].add(item[1].casefold())
            else:
                for relative, original in current_bundles(roots, scope_ids, scope_requested):
                    records, _, _ = bundle_records(original)
                    keys = {normalized(record['target']) for record in records}
                    for item in scope_items:
                        key, bundle = item
                        if key in keys and (not bundle or bundle.casefold() == relative.casefold()):
                            scope_matches[item].add(relative.casefold())
            if any(len(matches) != 1 for matches in scope_matches.values()):
                raise ValueError('The selected Mod needs unambiguous current PC resource bindings; diagnose and convert it first: ' + scope.name)
            for matches in scope_matches.values():
                affected.update(matches)
        if len(affected) > MAX_BUNDLES:
            raise ValueError('Too many bundles in a single patch')

    names_read = {}
    # Names Mods have files for that an original has no object of. An index entry keeps them, so that
    # the next build knows without reading the original again.
    absent = {}
    settings = request.get('quality') or {}
    @lru_cache(maxsize=None)
    def quality(relative):
        return bundle_quality(settings, relative)

    def original_hd(relative):
        return (request.get('originalHD') is True and relative.lower().startswith(('chararts/char_', 'skinpack/char_'))
                and quality(relative) is not False)

    def plan(resources):
        """Which bundles to rebuild, reuse or remove for these resources, and
        the bundle records each resource matched."""
        by_key, by_bundle = {}, {}
        for item in resources:
            by_key.setdefault(item['key'], []).append(item)
            if item['bundle']:
                by_bundle.setdefault(item['bundle'].casefold(), []).append(item)
        fully_bound = all(item['bundle'] for item in resources)
        position = {item['file']: index for index, item in enumerate(resources)}
        ids = {match.lower() for item in resources for match in CHARACTER.findall(item['file'].name)}
        ids.update(character_hints(request))
        ids.update(match.lower() for item in resources if item['bundle'] for match in CHARACTER.findall(item['bundle']))
        if len(ids) > 1000:
            raise ValueError("Too many operators in a single preparation")
        requested = sorted(affected) if scoped else [item['bundle'] or item['key'] for item in resources]
        if not scoped and not dry_run and request.get('originalHD') is True:
            requested.extend(k for k in current_assets if original_hd(k))
        loaded = []
        reused = []
        fingerprints = {}
        reasons = {}
        matches = {item['file']: [] for item in resources if not scoped or (item['bundle'] and item['bundle'].casefold() in affected)}
        removed = []
        selected_originals = current_bundles(roots, set() if scoped or (resources and fully_bound) else ids, requested)
        queued = []
        if len(selected_originals) > MAX_BUNDLES:
            raise ValueError('Too many bundles in a single preparation')
        if scoped and affected.difference(relative.casefold() for relative, _ in selected_originals):
            raise ValueError('A previously loaded game bundle is missing; restart and prepare Mods against the current game version')
        legacy, legacy_inputs, inferred = {}, {}, {}
        def select_inputs(relative, names):
            selected, matched = [], {}
            for target in names:
                for item in by_key.get(normalized(target), []):
                    if not item['bundle'] or item['bundle'].casefold() == relative.casefold():
                        selected.append((target, item['file']))
                        matches.setdefault(item['file'], []).append((relative, target))
                        matched[item['file']] = item
            # Inputs consumed by another texture still belong to this bundle's
            # fingerprint, reload ownership and ambiguity checks.
            def consume(file):
                if file not in matched:
                    selected.append((None, file))
                    matches.setdefault(file, []).append((relative, None))
                    matched[file] = resources[position[file]]
            for file in list(matched):
                if file in pairs:
                    consume(pairs[file][0])
            if relative.lower().startswith('arts/ui/namecardskin/'):
                stem = PurePosixPath(relative.lower()).stem
                owners = {item['mod'] for item in matched.values() if item['key'] == stem + '__texture_bg.png'}
                for item in by_bundle.get(relative.casefold(), ()):
                    file = item['file']
                    if (item['mod'] in owners and file not in matched
                            and stock_effect(relative.lower(), item['key'], lambda: hash_resource(file))):
                        consume(file)
            return selected, sorted(matched.values(), key=lambda item: position[item['file']])
        for index, (relative, original) in enumerate(selected_originals):
            if not scoped:
                report('scan', index, len(selected_originals))
            before_hash = hash_file(original)
            items = by_bundle.get(relative.casefold(), [])
            if fully_bound and items:
                lacking = absent.setdefault(relative, set())
                lacking.update(key for entry, _ in cache.get(relative.casefold(), ()) if isinstance(entry.get('absent'), list)
                               and entry.get('sourceSha256') == before_hash for key in entry['absent'])
                items = [item for item in items if item['key'] not in lacking]
            selected = None
            if not fully_bound:
                selected, items = select_inputs(relative, targets_of(relative, original, before_hash))
            # Loose files have been matched above. An unrelated loose file must
            # not prevent recognition of a renamed Mod in this bundle.
            previous = cache.get(relative.casefold(), ())
            fingerprints[relative] = input_fingerprints(items, source, hash_resource, approved_pairs, previous)
            cached, reason = cached_bundle(previous, before_hash, fingerprints[relative], hash_file)
            if not cached:
                reasons[relative] = reason
            if cached and not dry_run:
                entry = cached[0]
                # Use the worker's recorded target names. In particular, a
                # normalized input key loses the "illust_" prefix.
                artwork = relative.lower().startswith(('avg/imgs/', 'avg/characters/', 'arts/ui/namecardskin/'))
                affected_pages = any(name.lower().endswith('.png') and (artwork or name.lower().startswith(
                    ('illust_', 'build_', 'front_', 'back_', 'dyn_', 'sp_dyn_', 'entry_dyn_')))
                    for name in entry.get('resources', []))
                split_chibi = any(name.lower().startswith(('front_', 'back_', 'build_')) and name.lower().endswith('[alpha].png')
                                  for name in entry.get('resources', []))
                layout = entry.get('textureLayout')
                model = any(name.lower().startswith(('front_', 'back_', 'build_')) and name.lower().endswith('.png')
                            for name in entry.get('resources', []))
                if entry.get('quality', True) != quality(relative) or bool(entry.get('originalHD')) != original_hd(relative):
                    reasons[relative] = 'qualityChanged'
                    cached = None
                elif ((layout not in (3, 4, 5, 6, 7) and affected_pages) or (layout == 3 and split_chibi) or
                        (layout != 7 and model and (layout != 6 or any(
                            i['key'].startswith(('front_', 'back_', 'build_')) and i['key'].endswith(('.skel', '.atlas'))
                            for i in items)) and any(page_enabled(entry.get('quality', True), n)
                         for n in entry['resources'] if n.lower().startswith(('front_', 'back_', 'build_')) and n.lower().endswith('.png'))) or
                        (layout in (3, 4) and model and items)):
                    reasons[relative] = 'textureLayoutChanged'
                    cached = None
            if (cached and not dry_run and cached[0].get('textureLayout') not in (2, 3, 4, 5, 6, 7)
                    and any('char_' in i['key'] and i['key'].endswith('.png') for i in items)):
                # A v1 build did not extract embedded alpha for split game
                # materials. Inspect the original once, keep unaffected outputs.
                legacy[relative] = cached
                reasons[relative] = 'textureLayoutChanged'
                legacy_inputs[relative] = selected
                count = Counter(i['key'] for i in items)
                inferred[relative] = [(i['key'], i['file']) for i in items
                                      if count[i['key']] == 1 and i['file'] in pairs and pairs[i['file']][1]]
                queued.append((relative, original, before_hash))
                continue
            if cached:
                entry, file = cached
                entry['inputs'] = sorted(item['file'].relative_to(source).as_posix() for item in items)
                reused.append(({**entry, 'source': original.relative_to(game.parent).as_posix(), 'assets': remembered_assets(relative)}, file))
                if fully_bound:
                    for item in items:
                        matches[item['file']].append((relative, item['key']))
                continue
            if fully_bound:
                if not items and original_hd(relative):
                    loaded.append((relative, original, before_hash, []))
                    continue
                if scoped and not items:
                    removed.append({'source': original.relative_to(game.parent).as_posix(), 'sourceSha256': before_hash, 'logical': relative})
                    continue
                queued.append((relative, original, before_hash))
                continue
            if selected or original_hd(relative):
                loaded.append((relative, original, before_hash, selected))
            elif scoped:
                removed.append({'source': original.relative_to(game.parent).as_posix(), 'sourceSha256': before_hash, 'logical': relative})
        # Each original that must be made again is read for the names of its objects, several at once.
        unread = [(relative, str(original), aliases.get(relative.casefold(), []), inferred.get(relative, ()))
                  for relative, original, before_hash in queued if (relative, before_hash) not in names_read]
        if unread:
            def progress(done, *_):
                if not scoped:
                    report('scan', len(selected_originals) - len(unread) + done, len(selected_originals))
            source_hashes = {name: before_hash for name, _, before_hash in queued}
            for (relative, *_), names in zip(unread, pool.run(target_names, unread, progress)):
                names_read[relative, source_hashes[relative]] = names
        for relative, original, before_hash in queued:
            names, split = names_read[relative, before_hash]
            if fully_bound:
                selected, _ = select_inputs(relative, names)
                absent.setdefault(relative, set()).update(item['key'] for item in by_bundle.get(relative.casefold(), ()) if not matches.get(item['file']))
            else:
                selected = legacy_inputs[relative]
            if relative in legacy and not any(target and normalized(target) in split and
                    (file not in pairs or pairs[file][1]) for target, file in selected):
                entry, file = legacy[relative]
                reused.append(({**entry, 'textureLayout': 2, 'source': original.relative_to(game.parent).as_posix(),
                                'inputs': sorted(f.relative_to(source).as_posix() for _, f in selected),
                                'assets': remembered_assets(relative)}, file))
            elif selected or original_hd(relative):
                loaded.append((relative, original, before_hash, selected))
            elif scoped:
                removed.append({'source': original.relative_to(game.parent).as_posix(), 'sourceSha256': before_hash, 'logical': relative})
        return loaded, reused, removed, fingerprints, matches, reasons

    # A full build can leave out a Mod the current game cannot take, with the
    # reason, so a game update never stops every other Mod.
    skip_unbound = (dry_run or request.get('skipUnboundMods') is True) and not scoped
    mod_of = {item['file']: item['mod'] for item in resources}
    by_file = {item['file']: item for item in resources}
    skipped, adapted, spared = {}, {}, set()
    while True:
        taken = [item for item in resources if item['mod'] not in skipped and item['file'] not in spared]
        loaded, reused, removed, fingerprints, matches, reasons = plan(taken)
        unbound = [(file, records) for file, records in matches.items() if len(records) != 1]
        if not unbound:
            break
        for mod, items in left_behind([by_file[file] for file, _ in unbound], taken, matches).items():
            adapted.setdefault(mod, []).extend(item['file'].name for item in items)
            spared.update(item['file'] for item in items)
        unbound = [(file, records) for file, records in unbound if file not in spared]
        if unbound and not skip_unbound:
            break
        for file, records in unbound:
            entry = skipped.setdefault(mod_of[file], {'mod': mod_of[file], 'missing': [], 'ambiguous': []})
            entry['ambiguous' if records else 'missing'].append(file.name)
    missing = [file.name for file, records in matches.items() if not records]
    ambiguous = [file.name for file, records in matches.items() if len(records) > 1]
    if missing:
        raise ValueError('No unambiguous current PC binding for: ' + ', '.join(missing[:8]))
    if ambiguous:
        raise ValueError('Specify a bundle in the resource manifest for: ' + ', '.join(ambiguous[:8]))
    skipped_mods = [{**entry, 'missing': entry['missing'][:8], 'ambiguous': entry['ambiguous'][:8]} for entry in skipped.values()]
    adapted_mods = [{'mod': mod, 'left': names} for mod, names in adapted.items() if mod not in skipped]
    if dry_run:
        return {'success': True, 'dryRun': True, 'probeBindingsRead': probe is not None, 'gameVersion': game_version(roots), 'skippedMods': skipped_mods, 'adaptedMods': adapted_mods, 'resourceCount': len(matches), 'bundleCount': len(loaded) + len(reused)}
    in_place = not scoped
    if in_place:
        output.mkdir(parents=True, exist_ok=True)
        stage = output
        # Without its manifest the directory is not a build to launch from.
        (stage / 'manifest.tsv').unlink(missing_ok=True)
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix='.qaqr-bundles-', dir=output.parent))
    # A build that stops keeps what it added: the next one finds it listed here.
    partial = (stage / PARTIAL_INDEX).open('a', encoding='utf-8') if in_place else None
    try:
        if partial and partial.tell():
            partial.write('\n')  # A build that was killed may have stopped in the middle of a line.
        bundles = []
        def finished(entry, listed=False):
            if absent.get(entry['logical']):
                entry['absent'] = sorted(absent[entry['logical']])
            bundles.append(entry)
            if partial and not listed:
                partial.write(json.dumps(entry, ensure_ascii=False) + '\n')
                partial.flush()
        def take(file):
            def write(temporary):
                try:
                    os.link(file, temporary)
                except OSError:
                    shutil.copyfile(file, temporary)
            return write
        if in_place and scanned_targets and scanned_targets != previous_targets:
            index = json.dumps({'schemaVersion': TARGET_SCHEMA, 'bundles': scanned_targets}, ensure_ascii=False)
            place(stage / TARGET_INDEX, lambda temporary: temporary.write_text(index, encoding='utf-8'))
        for index, (entry, file) in enumerate(reused):
            if in_place and index % 64 == 0:
                report('reuse', index, len(reused))
            target = stage / entry['replacement']
            # A bundle already in its place is left alone, so it stays known to the loader and to the next build.
            if file != target:
                place(target, take(file))
            finished(entry, listed=file == target)
        tasks = []
        for relative, original, before_hash, targets in loaded:
            if hash_file(original) != before_hash:
                raise ValueError('Game resources changed during preparation')
            tasks.append({'relative': relative, 'quality': quality(relative), 'originalHD': original_hd(relative), 'original': str(original), 'beforeHash': before_hash, 'source': str(source), 'stage': str(stage),
                          'sourcePath': original.relative_to(game.parent).as_posix(), 'targets': [(target, str(file)) for target, file in targets],
                          'fileHashes': {str(file): hash_resource(file) for _, file in targets}, 'approvedPairs': approved_pairs,
                          'companions': {str(f): (str(pairs[f][0]), pairs[f][1]) for _, f in targets if f in pairs},
                          'aliases': aliases.get(relative.casefold(), []), 'inputFingerprint': fingerprints[relative][0], 'assets': remembered_assets(relative)})
        if in_place and tasks:
            report('build', 0, len(tasks))
        # Report only this build's work. Keep diagnostics out of the index and cache fingerprints.
        totals = Counter(originalBytes=0, outputBytes=0, enhancedTextures=0)
        object_types = Counter()
        def made(done, index, entry):
            # The game must not have changed under the build; its stamp tells without reading it again.
            if hash_file(Path(tasks[index]['original'])) != tasks[index]['beforeHash']:
                raise ValueError("Game resources changed during preparation")
            # Listed at once: a build that is stopped is continued from what it finished.
            if entry is not None:
                stats = entry.pop('_stats')
                object_types.update(stats.pop('objects'))
                totals.update(stats)
                hashes.written(entry.pop('_writtenStamp'), entry['replacementSha256'])
                finished(entry)
            elif scoped:
                item = tasks[index]
                removed.append({'source': item['sourcePath'], 'sourceSha256': item['beforeHash'], 'logical': item['relative']})
            if in_place:
                report('build', done, len(tasks))
        built = [entry for entry in pool.run(build_one, tasks, made) if entry is not None]
        # The index lists the bundles in the order of the build, whichever finished first.
        bundles[len(bundles) - len(built):] = built
        lines = ["QAQR-ARKNIGHTS-PATCH\t1" if scoped else "QAQR-ARKNIGHTS-BUNDLES\t1", "GAME\t" + str(game)]
        for bundle in bundles:
            fields = ["BUNDLE", bundle["source"], bundle["replacement"], bundle["sourceSha256"], bundle["replacementSha256"]]
            if any("\t" in value or "\n" in value or "\r" in value for value in fields):
                raise ValueError("Invalid manifest field")
            lines.append("\t".join(fields))
        for bundle in removed:
            lines.append('\t'.join(['REMOVE', bundle['source'], bundle['sourceSha256']]))
        if in_place:
            # What the library no longer needs goes, and with it what a stopped build left unfinished.
            kept = {stage / bundle['replacement'] for bundle in bundles}
            for directory, _, names in os.walk(stage / 'bundles', topdown=False):
                for name in names:
                    if Path(directory, name) not in kept:
                        unhindered(Path(directory, name).unlink)
                try:
                    os.rmdir(directory)
                except OSError:
                    pass  # It still holds bundles.
            hashes.share_verified(stage / '.qaqr-verified.tsv')
        place(stage / "manifest.tsv", lambda temporary: temporary.write_text("\n".join(lines) + "\n", encoding="utf-8"))
        if partial:
            partial.close()
        if not in_place:
            stage.rename(output)
        return {"success": True, **({"managedBindingsVersion": 1} if supplied is not None else {}),
                "bundleCount": len(bundles), "reusedBundleCount": len(reused), "resourceCount": len(matches),
                "rebuildReasons": Counter(reasons[entry['logical']] for entry in built),
                "buildStats": {**totals, "objects": object_types},
                "bundles": bundles, "removedBundles": removed, "skippedMods": skipped_mods, "adaptedMods": adapted_mods,
                "objectAndResourceRoundTripVerified": True, "runtimeValidated": False}
    except BaseException:
        if partial:
            partial.close()
        if not in_place:
            shutil.rmtree(stage, ignore_errors=True)
        raise
