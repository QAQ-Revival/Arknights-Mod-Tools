"""Read-only lookups in the game's own data tables.

The tables are TextAssets in bundles the resource manifest names by asset path
(dyn/gamedata/excel/...); each is a 128-byte signature and a FlatBuffer. Only the
fields needed here are read, by their slots in the table layout (the same layout
Ark-Unpacker's generated fbs/CN/charword_table.py describes).
"""
import struct
import re
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import PurePosixPath

import UnityPy

from pc_layout import bundle_assets, checked_file

# CharWordTable: 0 charWords, a vector of (key, CharWordData) entries.
# CharWordData: 1 wordKey, 3 voiceId, 5 voiceTitle.
CHAR_WORDS, WORD_KEY, VOICE_ID, VOICE_TITLE = 0, 1, 3, 5


class FlatBuffer:
    def __init__(self, data):
        self.buf = memoryview(data)

    def u32(self, position):
        return struct.unpack_from('<I', self.buf, position)[0]

    def field(self, table, slot):
        vtable = table - struct.unpack_from('<i', self.buf, table)[0]
        if 4 + 2 * slot >= struct.unpack_from('<H', self.buf, vtable)[0]:
            return 0
        offset = struct.unpack_from('<H', self.buf, vtable + 4 + 2 * slot)[0]
        return table + offset if offset else 0

    def table(self, table, slot):
        position = self.field(table, slot)
        return position + self.u32(position) if position else 0

    def string(self, table, slot):
        position = self.table(table, slot)
        return bytes(self.buf[position + 4:position + 4 + self.u32(position)]).decode('utf-8') if position else None

    def vector(self, table, slot):
        position = self.table(table, slot)
        if not position:
            return []
        return [position + 4 + 4 * index + self.u32(position + 4 + 4 * index) for index in range(self.u32(position))]


def table_bytes(roots, name):
    """The data of a game table by its asset name (charword_table), or None."""
    for relative, paths in (bundle_assets(roots) or {}).values():
        if not any(path.casefold().startswith('dyn/gamedata/excel/' + name) for path in paths):
            continue
        file = next((root / relative for root in roots if (root / relative).is_file()), None)
        if file is None:
            continue
        for obj in UnityPy.load(file.read_bytes()).objects:
            if obj.type.name == 'TextAsset' and obj.read().m_Name.casefold().startswith(name):
                script = obj.read().m_Script
                return script.encode('utf-8', 'surrogateescape') if isinstance(script, str) else bytes(script)
    return None


@lru_cache(maxsize=2)
def _voice_titles(roots):
    data = table_bytes(list(roots), 'charword_table')
    if not data:
        return {}
    fb = FlatBuffer(data[128:])
    root = fb.u32(0)
    titles = {}
    for entry in fb.vector(root, CHAR_WORDS):
        word = fb.table(entry, 1)
        word_key, voice_id, title = fb.string(word, WORD_KEY), fb.string(word, VOICE_ID), fb.string(word, VOICE_TITLE)
        if word_key and voice_id and title:
            titles[(word_key + '/' + voice_id).casefold()] = title
    return titles


def voice_titles(roots):
    """Voice line titles (任命助理, 交谈1, …) by '<word key>/<voice id>', casefolded: the word
    key names the voice bundle (char_002_amiya, char_003_kalts_boc#6), the voice id its clip."""
    return _voice_titles(tuple(roots))


# CharPatchTable: 0 infos, (operator id, PatchInfo{0 tmplIds, 1 default}); 1 patchChars, (id, CharacterData).
# CharacterTable: 0 entries, (id, CharacterData). CharacterData: 26 profession (int32).
PATCH_INFOS, PATCH_CHARS, PROFESSION = 0, 1, 26
PROFESSIONS = {1: 'warrior', 2: 'sniper', 4: 'tank', 8: 'medic', 16: 'support', 32: 'caster', 64: 'special', 512: 'pioneer'}


@lru_cache(maxsize=2)
def _forms(roots):
    patch = table_bytes(list(roots), 'char_patch_table')
    if not patch:
        return {}
    fb = FlatBuffer(patch[128:])
    root = fb.u32(0)
    templates = {}
    for entry in fb.vector(root, PATCH_INFOS):
        info = fb.table(entry, 1)
        ids = [bytes(fb.buf[position + 4:position + 4 + fb.u32(position)]).decode('utf-8') for position in fb.vector(info, 0)]
        templates[fb.string(entry, 0)] = ids
    professions = {}
    for entry in fb.vector(root, PATCH_CHARS):
        position = fb.field(fb.table(entry, 1), PROFESSION)
        professions[fb.string(entry, 0)] = struct.unpack_from('<i', fb.buf, position)[0] if position else 0
    wanted = {value for ids in templates.values() for value in ids} - set(professions)
    if wanted:
        table = table_bytes(list(roots), 'character_table')
        if table:
            fb = FlatBuffer(table[128:])
            for entry in fb.vector(fb.u32(0), 0):
                key = fb.string(entry, 0)
                if key in wanted:
                    position = fb.field(fb.table(entry, 1), PROFESSION)
                    professions[key] = struct.unpack_from('<i', fb.buf, position)[0] if position else 0
    return {operator: [(value, PROFESSIONS.get(professions.get(value), 'other')) for value in ids] for operator, ids in templates.items()}


def operator_forms(roots):
    """Operators with forms (Amiya: caster char_002_amiya, guard char_1001_amiya2, medic char_1037_amiya3),
    from the game's char_patch_table and character_table: {operator id: [(form id, profession)]}."""
    return _forms(tuple(roots))


# StoryReviewTable.groups -> group.name, group.unlockDatas -> storyTxt.
# Join script references to actual image assets. Atlas numbers don't identify
# a chapter: one atlas can supply several chapters and vice versa.
def story_image_titles(roots):
    manifest = bundle_assets(roots)
    data = table_bytes(roots, 'story_review_table') if manifest else None
    if not data:
        return {}
    fb = FlatBuffer(data[128:])
    stories = defaultdict(set)
    for entry in fb.vector(fb.u32(0), 0):
        group = fb.table(entry, 1)
        title = fb.string(group, 1)
        for part in fb.vector(group, 16):
            script = fb.string(part, 11)
            if title and script:
                stories[PurePosixPath(script).stem.casefold()].add(title)
    pictures = defaultdict(set)
    scripts = []
    for key, (relative, paths) in manifest.items():
        if key.startswith(('avg/imgs/', 'avg/images/', 'avg/bg/', 'avg/backgrounds/')):
            for asset in paths:
                pictures[PurePosixPath(asset).stem.casefold()].add(key)
        elif key.startswith('anon/') and any(asset.startswith(('dyn/gamedata/story/activities/', 'dyn/gamedata/story/obt/')) for asset in paths):
            scripts.append(relative)
    counts = defaultdict(Counter)
    image = re.compile(r'\bimage\s*=\s*"([^"\r\n]{1,150})"', re.I)
    for relative in scripts:
        file = next((f for root in roots if (f := checked_file(root, relative)).is_file()), None)
        if not file:
            continue
        for obj in UnityPy.load(file.read_bytes()).objects:
            if obj.type.name != 'TextAsset':
                continue
            asset = obj.read()
            names = stories.get(asset.m_Name.casefold(), ())
            if len(names) != 1:
                continue
            title, = names
            for ref in set(image.findall(asset.m_Script)):
                bundles = pictures.get(ref.casefold(), ())
                if len(bundles) == 1:
                    bundle, = bundles
                    counts[bundle][title] += 1
    return {key: dict(titles.most_common()) for key, titles in counts.items()}
