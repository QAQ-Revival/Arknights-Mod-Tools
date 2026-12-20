"""PC story review groups, script references and the images belonging to each PC bundle.

Bindings identify replaced textures by target name. An atlas is not a story and Unity
object IDs from another build or platform do not identify a PC texture.
"""
import re
from collections import Counter, defaultdict
from pathlib import PurePosixPath

import UnityPy

from gamedata import FlatBuffer, table_bytes
from pc_layout import bundle_assets, checked_file, logical_path

SCRIPT_ROOT = 'dyn/gamedata/story/'
PICTURES = ('avg/imgs/', 'avg/images/', 'avg/bg/', 'avg/backgrounds/')
PORTRAITS = 'avg/characters/'
ROGUE_IMAGE = re.compile(r'^(?:pic_rogue_|avg_img_rogue_|asp_rl)(\d+)(?:p\d+)?(?:_|$)')
COMMAND = re.compile(r'^[ \t]*\[(\w+)\b([^\]\r\n]*)\]', re.M)
NAME = re.compile(r'\bname[12]?\s*=\s*"((?:avg(?:new)?|char|npc)_[\w-]+)(?:[#$][^"]*)?"', re.I)
IMAGE = re.compile(r'\bimage\s*=\s*"([\w-]+)"', re.I)
CHARACTER = re.compile(r'^(?:avg(?:new)?_(?:char_)?|char_)(\d+_[a-z0-9]+)(?:_|$)')

# Historical AVG identities differ from the operator table. Aliases only label a
# character; they must never merge the sets of scripts using two distinct outfits.
ALIASES = {
    '003_kaltsn07': '003_kalts', '003_kaltsn08': '003_kalts', '003_kaltsn09': '003_kalts',
    '007_closre': '4228_closur', '017_homura': '017_huang', '112_seige': '112_siege',
    '150_snakekiller': '150_snakek', '194_rosali': '194_leto', '240_vanilla': '240_wyvern',
    '242_mayer': '242_otter', '249_muesys': '249_mlyss', '254_shamare': '254_vodfox',
    '259_jessica': '235_jesica', '271_arene': '271_spikes', '274_astesia': '274_astesi',
    '277_shaw': '277_sqrrel', '298_sussu': '298_susuro', '304_hvrain': '304_zebra',
    '336_scene': '336_folivo', '343_tsukinogi': '343_tknogi', '421_laplum': '421_crow',
    '426_carnli': '426_billro', '437_mizukisummer': '437_mizuki', '440_pinecone': '440_pinecn',
    '474_gladiia': '474_glady', '482_pallas': '485_pallas', '496_wdmane': '496_wildmn',
    '502_yato': '502_nblade', '1011_purgatory': '1011_lava2', '1012_skadisp': '1012_skadi2',
    '1013_spchen': '1013_chen2', '1049_catap2a': '1049_catap2', '1502_crowns': '1502_crosly',
    '1504_cqbw': '113_cqbw', '4091_ulika2': '4091_ulika',
}


def chapter(n):
    if not n:
        return '序章'
    if n >= 100:
        return f'第{n}章'
    digits = '〇一二三四五六七八九'
    tens, units = divmod(n, 10)
    return '第' + (digits[tens] if tens > 1 else '') + ('十' if tens else '') + (digits[units] if units else '') + '章'


def table(roots, name, slot=0):
    data = table_bytes(roots, name)
    if not data:
        return
    fb = FlatBuffer(data[128:])
    for entry in fb.vector(fb.u32(0), slot):
        key, value = fb.string(entry, 0), fb.table(entry, 1)
        if key and value:
            yield key.casefold(), fb, value


def script_key(path):
    return path.replace('\\', '/').casefold().removeprefix(SCRIPT_ROOT).removesuffix('.txt')


def catalogue(roots):
    operators = {key: fb.string(value, 0) for key, fb, value in table(roots, 'character_table') if key.startswith('char_')}
    names = {key.split('_', 2)[2]: name for key, name in operators.items() if name and key.count('_') >= 2}
    stories, scripts = {}, defaultdict(set)
    for key, fb, group in table(roots, 'story_review_table'):
        title = fb.string(group, 1)
        if not title:
            continue
        field = fb.field(group, 2)
        entry_type = fb.u32(field) if field else 0
        order = len(stories)
        if entry_type == 3 and re.fullmatch(r'main_\d+', key):
            kind, order = 'main', int(key.split('_')[1])
            title = chapter(order) + ' · ' + title
        elif key.startswith('story_'):
            kind = 'record'
            name = names.get(key.split('_')[1])
            if name:
                title = name + ' · ' + title
        else:
            kind = 'activity' if entry_type in (1, 2) else 'other'
        stories[key] = {'id': key, 'title': title, 'kind': kind, 'order': order}
        for part in fb.vector(group, 16):
            script = fb.string(part, 11)
            if script:
                scripts[script_key(script)].add(key)
    for key, fb, topic in table(roots, 'roguelike_topic_table'):
        title = fb.string(topic, 1)
        if title and re.fullmatch(r'rogue_\d+', key):
            stories[key] = {'id': key, 'title': title, 'kind': 'rogue', 'order': int(key[6:])}
    # DisplayMetaTable.storyVariantData maps a variant script path to the reviewed one.
    for path, fb, variant in table(roots, 'display_meta_table', 6):
        original = fb.string(variant, 2)
        if original:
            scripts[script_key(path)].update(scripts.get(script_key(original), ()))
    return stories, scripts, operators


def script_stories(path, stories, scripts):
    key = script_key(path)
    ids = set(scripts.get(key, ()))
    if key.startswith(('obt/rogue/', 'obt/roguelike/')):
        match = re.search(r'rogue_?(\d+)(?:\D|$)', key)
        if match and 'rogue_' + match[1] in stories:
            ids.add('rogue_' + match[1])
    return ids


def read_scripts(roots, manifest, stories, scripts):
    for relative, paths in manifest.values():
        wanted = {}
        for path in paths:
            if not path.casefold().startswith((SCRIPT_ROOT + 'activities/', SCRIPT_ROOT + 'obt/')):
                continue
            ids = script_stories(path, stories, scripts)
            if ids:
                wanted[path.casefold()] = ids
        if not wanted:
            continue
        file = next((f for root in roots if (f := checked_file(root, relative)).is_file()), None)
        if not file:
            continue
        env = UnityPy.load(file.read_bytes())
        # A single PC bundle contains several scripts with the same m_Name. The
        # container carries their distinct, complete paths in the resource manifest.
        for path, pointer in env.container.items():
            ids = wanted.get(path.casefold())
            if ids and pointer.type.name == 'TextAsset':
                text = pointer.read().m_Script
                yield ids, text if isinstance(text, str) else bytes(text).decode('utf-8-sig', 'replace')


def references(text):
    portraits, pictures = set(), set()
    for command, arguments in COMMAND.findall(text.lstrip('\ufeff')):
        cmd = command.casefold()
        if cmd in ('character', 'charslot', 'charactercutin', 'interlude'):
            portraits.update(name.casefold() for name in NAME.findall(arguments))
        for image in IMAGE.findall(arguments):
            family = 'bg' if cmd.startswith('background') else 'cg' if cmd.startswith('image') else ''
            pictures.add((image.casefold(), family))
    return portraits, pictures


def index_resources(manifest, stories, operators, scripts):
    portraits, pictures = defaultdict(set), defaultdict(set)
    counts = defaultdict(Counter)
    # Some names exist in both backgrounds and CGs. Only the script command
    # disambiguates those. A duplicate within one family is left unassigned.
    by_name = defaultdict(set)
    albums = {}
    for raw, (_, paths) in manifest.items():
        bundle = logical_path(raw).casefold()
        if not bundle.startswith(PICTURES):
            continue
        names = {PurePosixPath(path).stem.casefold() for path in paths if path.casefold().endswith('.png')}
        albums[bundle] = dict.fromkeys(sorted(names))
        family = 'bg' if bundle.startswith(('avg/bg/', 'avg/backgrounds/')) else 'cg'
        for name in names:
            by_name[name].add((bundle, family))
    for ids, text in scripts:
        people, images = references(text)
        for name in people:
            portraits[name].update(ids)
        used = set()
        for name, family in images:
            candidates = by_name.get(name, ())
            if len(candidates) > 1:
                candidates = [item for item in candidates if item[1] == family]
            if len(candidates) == 1:
                (bundle, _), = candidates
                used.add((bundle, name))
        for image in used:
            pictures[image].update(ids)
            counts[image].update(sorted(ids))

    def ordered(ids):
        return sorted(ids, key=lambda key: (('main', 'activity', 'rogue', 'record', 'other').index(stories[key]['kind']),
                                            stories[key]['order'], key))

    refs, titles = {}, {}
    for raw in manifest:
        bundle = logical_path(raw).casefold()
        stem = PurePosixPath(bundle).stem
        if bundle.startswith(PORTRAITS):
            ref = {'portraitId': stem, 'storyIds': ordered(portraits.get(stem, ()))}
            match = CHARACTER.match(stem)
            if match:
                operator = 'char_' + ALIASES.get(match[1], match[1])
                if operator in operators:
                    ref['operatorId'] = operator
            refs[bundle] = ref
        elif bundle.startswith(PICTURES):
            images = albums[bundle]
            total = Counter()
            for name in images:
                ids = set(pictures.get((bundle, name), ()))
                rogue = ROGUE_IMAGE.match(name) or ROGUE_IMAGE.match(stem)
                if rogue and 'rogue_' + rogue[1] in stories:
                    ids.add('rogue_' + rogue[1])
                images[name] = ordered(ids)
                for key in images[name]:
                    story = stories[key]
                    label = story['title'].split(' · ', 1)[-1] if story['kind'] in ('main', 'record') else story['title']
                    total[label] += counts[(bundle, name)][key] or 1
            # A raw AB is conclusive only when all its pictures have the same use.
            # Otherwise the manager needs the exact target of each replaced texture.
            uses = {tuple(ids) for ids in images.values()}
            refs[bundle] = {'storyIds': list(uses.pop()) if len(uses) == 1 else []}
            if total:
                titles[bundle] = dict(total.most_common())
    return {'stories': stories, 'refs': refs, 'albums': albums, 'titles': titles}


def story_index(roots):
    manifest = bundle_assets(roots) or {}
    if not manifest:
        return {'stories': {}, 'refs': {}, 'albums': {}, 'titles': {}}
    stories, scripts, operators = catalogue(roots)
    return index_resources(manifest, stories, operators, read_scripts(roots, manifest, stories, scripts))
