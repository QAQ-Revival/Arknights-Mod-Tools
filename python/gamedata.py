"""Read-only lookups in the game's own data tables.

The tables are TextAssets in bundles the resource manifest names by asset path
(dyn/gamedata/excel/...); each is a 128-byte signature and a FlatBuffer. Only the
fields needed here are read, by their slots in the table layout (the same layout
Ark-Unpacker's generated fbs/CN/charword_table.py describes).
"""
import re
import struct
from functools import lru_cache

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
        file = next((file for root in roots if (file := checked_file(root, relative)).is_file()), None)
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
PATCH_INFOS, PATCH_CHARS = 0, 1
APPELLATION, RARITY, PROFESSION = 16, 25, 26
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


# DisplayMetaData: 1 homeBackgroundData, 2 nameCardV2Data.
# HomeBackgroundData: 2 homeBgDataList (0 bgId, 5 bgName), 4 themeList (0 id, 5 tmName).
# NameCardV2Data: 2 skinData, (id, {1 name}).
# AudioData: 0 bgmBanks (0 intro, 1 loop, 6 name), 5 musics (1 name, 2 bank).
# CharacterTable: 0 entries, (id, CharacterData{0 name}): operators, and the summons and devices
# they deploy (token_..., trap_...). EnemyHandBookDataGroup: 1 enemyData, (id, {4 name}).
@lru_cache(maxsize=2)
def _resource_names(roots):
    names = {'namecards': {}, 'themes': {}, 'homeBackgrounds': {}, 'music': {}, 'tokens': {}, 'enemies': {}, 'operators': {}}

    def put(kind, key, name):
        if key and name and name.strip():
            names[kind].setdefault(key.casefold(), name.strip())

    data = table_bytes(list(roots), 'display_meta_table')
    if data:
        fb = FlatBuffer(data[128:])
        root = fb.u32(0)
        home, cards = fb.table(root, 1), fb.table(root, 2)
        for entry in fb.vector(home, 2) if home else []:
            put('homeBackgrounds', fb.string(entry, 0), fb.string(entry, 5))
        for entry in fb.vector(home, 4) if home else []:
            put('themes', fb.string(entry, 0), fb.string(entry, 5))
        for entry in fb.vector(cards, 2) if cards else []:
            put('namecards', fb.string(entry, 0), fb.string(fb.table(entry, 1), 1))
    # CharacterData is shared with the alternative forms in CharPatchTable.
    # RarityRank is zero-based. A missing scalar is the default, TIER_1.
    for table_name, slot in [('character_table', 0), ('char_patch_table', PATCH_CHARS)]:
        data = table_bytes(list(roots), table_name)
        if not data:
            continue
        fb = FlatBuffer(data[128:])
        for entry in fb.vector(fb.u32(0), slot):
            key = fb.string(entry, 0)
            value = fb.table(entry, 1)
            if not key or not value:
                continue
            if key.startswith(('token_', 'trap_')):
                put('tokens', key, fb.string(value, 0))
            elif key.startswith('char_'):
                rarity = fb.field(value, RARITY)
                stars = fb.u32(rarity) + 1 if rarity else 1
                profession = fb.field(value, PROFESSION)
                role = PROFESSIONS.get(fb.u32(profession)) if profession else None
                names['operators'][key.casefold()] = {
                    'name': fb.string(value, 0), 'en': fb.string(value, APPELLATION),
                    'rarity': stars if stars <= 6 else None, 'profession': role.upper() if role else None,
                }
    data = table_bytes(list(roots), 'enemy_handbook_table')
    if data:
        fb = FlatBuffer(data[128:])
        for entry in fb.vector(fb.u32(0), 1):
            put('enemies', fb.string(entry, 0), fb.string(fb.table(entry, 1), 4))
    data = table_bytes(list(roots), 'audio_data')
    if data:
        fb = FlatBuffer(data[128:])
        root = fb.u32(0)
        titles = {}
        for entry in fb.vector(root, 5):
            bank, title = fb.string(entry, 2), fb.string(entry, 1)
            if bank and title:
                titles.setdefault(bank, title)
        # A piece is the clips its bank plays, an opening and a loop. Its bundle is named after
        # the piece, or after the one clip it holds.
        for entry in fb.vector(root, 0):
            title = titles.get(fb.string(entry, 6))
            for clip in filter(None, (fb.string(entry, 0), fb.string(entry, 1))):
                put('music', clip, title)
                put('music', re.sub(r'_(?:intro|loop)$', '', clip, flags=re.I), title)
    return names


def resource_names(roots):
    """The game's own names of things a Mod replaces, by kind and casefolded id: name cards
    (nc_rhodes_light), home themes (tm_rhodes_day), home backgrounds (bg_rhodes_day), summons and
    devices (token_10032_jesca2_jckshd, trap_024_npcsld), enemies (enemy_1007_slime), and music by
    its asset path (audio/sound_beta_2/music/<set>/<piece>, also with _intro and _loop)."""
    return _resource_names(tuple(roots))


def story_image_titles(roots):
    """Legacy per-bundle title counts. New callers use the full story index."""
    from story_index import story_index
    return story_index(roots)['titles']
