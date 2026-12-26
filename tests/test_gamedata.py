"""The game's own names of what a Mod replaces whole, read from its tables. No game is required."""
import struct
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import gamedata


def flatbuffer(root):
    """A game table: 128 bytes of signature, then a FlatBuffer. A table is {slot: value}, and a
    value a string, a table or a list of tables."""
    out = bytearray(8)

    def align():
        out.extend(bytes(-len(out) % 4))

    def table(fields):
        slots = sorted(fields)
        align()
        vtable = len(out)
        out.extend(struct.pack('<HH', 4 + 2 * (slots[-1] + 1 if slots else 0), 4 + 4 * len(slots)))
        out.extend(b''.join(struct.pack('<H', 4 + 4 * slots.index(slot) if slot in fields else 0) for slot in range(slots[-1] + 1 if slots else 0)))
        align()
        position = len(out)
        out.extend(struct.pack('<i', position - vtable) + bytes(4 * len(slots)))
        for index, slot in enumerate(slots):
            value, at = fields[slot], position + 4 + 4 * index
            if isinstance(value, int):
                struct.pack_into('<I', out, at, value)
                continue
            if isinstance(value, dict):
                target = table(value)
            else:
                align()
                target = len(out)
                if isinstance(value, str):
                    out.extend(struct.pack('<I', len(value.encode('utf-8'))) + value.encode('utf-8') + b'\x00')
                else:
                    out.extend(struct.pack('<I', len(value)) + bytes(4 * len(value)))
                    for item, entry in enumerate(value):
                        struct.pack_into('<I', out, target + 4 + 4 * item, table(entry) - (target + 4 + 4 * item))
            struct.pack_into('<I', out, at, target - at)
        return position

    struct.pack_into('<I', out, 0, table(root))
    return bytes(128) + bytes(out)


class ResourceNames(unittest.TestCase):
    def test_reloading_the_same_game_discards_its_previous_table_paths(self):
        gamedata.clear_game_cache()
        self.addCleanup(gamedata.clear_game_cache)
        listing = {'v1': ('first.ab', ['other', 'Dyn/GameData/Excel/charword_table'])}
        with patch.object(gamedata, 'bundle_assets', return_value=listing):
            self.assertEqual(gamedata._table_paths(('game',)), (('first.ab', ('dyn/gamedata/excel/charword_table',)),))
            listing.clear()
            gamedata.clear_game_cache()
            self.assertEqual(gamedata._table_paths(('game',)), ())

    def read(self, tables):
        gamedata._resource_names.cache_clear()
        self.addCleanup(gamedata._resource_names.cache_clear)
        with patch.object(gamedata, 'table_bytes', lambda roots, name: tables.get(name)):
            return gamedata.resource_names(['game'])

    def test_names_are_read_by_kind_and_id(self):
        names = self.read({
            'display_meta_table': flatbuffer({
                1: {2: [{0: 'bg_rhodes_day', 5: '视野'}, {0: 'bg_unnamed'}], 4: [{0: 'tm_rhodes_day', 5: '日间'}]},
                2: {2: [{0: 'nc_Rhodes_light', 1: {0: 'nc_Rhodes_light', 1: '决意'}}]}}),
            'audio_data': flatbuffer({
                0: [{0: 'Audio/Sound_Beta_2/Music/beta1/m_sys_void_intro', 1: 'Audio/Sound_Beta_2/Music/beta1/m_sys_void_loop', 6: 'void'},
                    {1: 'Audio/Sound_Beta_2/Music/act1/m_bat_boss', 6: 'boss'},
                    {1: 'Audio/Sound_Beta_2/Music/act1/m_bat_other', 6: 'not in the player'}],
                5: [{0: 'm_void', 1: '生命流', 2: 'void'}, {0: 'm_boss', 1: ' 终局 ', 2: 'boss'}]}),
            'character_table': flatbuffer({0: [{0: 'char_002_amiya', 1: {0: '阿米娅'}}, {0: 'token_10032_jesca2_jckshd', 1: {0: '机动盾牌'}}, {0: 'trap_024_npcsld', 1: {0: '盾'}}]}),
            'enemy_handbook_table': flatbuffer({1: [{0: 'enemy_1007_slime', 1: {0: 'enemy_1007_slime', 4: '源石虫'}}]})})
        self.assertEqual(names['namecards'], {'nc_rhodes_light': '决意'})
        self.assertEqual(names['themes'], {'tm_rhodes_day': '日间'})
        self.assertEqual(names['homeBackgrounds'], {'bg_rhodes_day': '视野'})
        self.assertEqual(names['tokens'], {'token_10032_jesca2_jckshd': '机动盾牌', 'trap_024_npcsld': '盾'}, 'operators are named by the roster')
        self.assertEqual(names['enemies'], {'enemy_1007_slime': '源石虫'})
        # A piece is found by its own bundle, or by the bundle of its opening or of its loop.
        self.assertEqual(names['music'], {
            'audio/sound_beta_2/music/beta1/m_sys_void_intro': '生命流', 'audio/sound_beta_2/music/beta1/m_sys_void_loop': '生命流',
            'audio/sound_beta_2/music/beta1/m_sys_void': '生命流', 'audio/sound_beta_2/music/act1/m_bat_boss': '终局'})

    def test_operator_fields_include_the_zero_rank_and_patch_forms(self):
        names = self.read({
            'character_table': flatbuffer({0: [{0: 'char_179_cgbird', 1: {0: '夜莺', 16: 'Nightingale', 25: 5, 26: 8}},
                                             {0: 'char_285_medic2', 1: {0: 'Lancet-2', 26: 8}}]}),
            'char_patch_table': flatbuffer({1: [{0: 'char_1001_amiya2', 1: {0: '阿米娅', 25: 4, 26: 1}}]})})
        self.assertEqual(names['operators']['char_179_cgbird'],
                         {'name': '夜莺', 'en': 'Nightingale', 'rarity': 6, 'profession': 'MEDIC'})
        self.assertEqual(names['operators']['char_285_medic2']['rarity'], 1)
        self.assertEqual(names['operators']['char_1001_amiya2']['profession'], 'WARRIOR')

    def test_a_game_without_the_tables_has_no_names(self):
        self.assertEqual(self.read({}), {'namecards': {}, 'themes': {}, 'homeBackgrounds': {}, 'music': {}, 'tokens': {}, 'enemies': {}, 'operators': {}})


if __name__ == '__main__':
    unittest.main()
