"""Read-only lookups in the game's own data tables.

The tables are TextAssets in bundles the resource manifest names by asset path
(dyn/gamedata/excel/...); each is a 128-byte signature and a FlatBuffer. Only the
fields needed here are read, by their slots in the table layout (the same layout
Ark-Unpacker's generated fbs/CN/charword_table.py describes).
"""
import struct
from functools import lru_cache

import UnityPy

from pc_layout import bundle_assets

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
