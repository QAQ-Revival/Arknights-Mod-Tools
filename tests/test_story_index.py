"""Offline PC story references. The game and Android data are not required."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import story_index as index
from worker import run


class StoryIndex(unittest.TestCase):
    def test_review_keys_variants_and_rogue_topics(self):
        fb = SimpleNamespace(string=lambda item, slot: item[slot], field=lambda item, slot: item[slot],
                             vector=lambda item, slot: item[slot], u32=lambda value: value)
        tables = {
            ('character_table', 0): {'char_1013_chen2': {0: '假日威龙陈'}},
            ('story_review_table', 0): {
                'main_14': {1: '慈悲灯塔', 2: 3, 16: [{11: 'obt/main/one'}]},
                'story_chen2_set_1': {1: '归属', 2: 0, 16: [{11: 'obt/memory/one'}]},
                'act12side': {1: '多索雷斯假日', 2: 1, 16: [{11: 'activities/a/one'}]},
            },
            ('display_meta_table', 6): {'obt/main/alternate': {2: 'obt/main/one'}},
            ('roguelike_topic_table', 0): {'rogue_6': {1: '沉沦者的黑流树海'}},
        }
        def rows(_, name, slot=0):
            return [(key, fb, value) for key, value in tables[name, slot].items()]
        with patch.object(index, 'table', rows):
            stories, paths, _ = index.catalogue([])
        self.assertEqual(stories['main_14']['title'], '第十四章 · 慈悲灯塔')
        self.assertEqual(stories['story_chen2_set_1']['title'], '假日威龙陈 · 归属')
        self.assertEqual(index.script_stories('dyn/gamedata/story/obt/main/ALTERNATE.txt', stories, paths), {'main_14'})
        self.assertEqual(index.script_stories('obt/rogue/rogue_6/monthrecord/sample', stories, paths), {'rogue_6'})
        self.assertEqual(index.script_stories('obt/rogue/rogue_9/sample', stories, paths), set())
        self.assertEqual(index.script_stories('activities/a/one', stories, paths), {'act12side'})
        self.assertEqual(index.script_stories('obt/memory/one', stories, paths), {'story_chen2_set_1'})

    def test_full_container_paths_disambiguate_identical_names(self):
        paths = ['activities/a/one', 'activities/b/one']
        names = [index.SCRIPT_ROOT + key + '.txt' for key in paths]
        def text(script):
            return SimpleNamespace(type=SimpleNamespace(name='TextAsset'),
                                   read=lambda: SimpleNamespace(m_Name='one', m_Script=script))
        env = SimpleNamespace(container=dict(zip(names, [text('a'), text('b')])))
        with tempfile.TemporaryDirectory(dir=os.environ.get('QAQR_TEST_TMP')) as folder, patch.object(index.UnityPy, 'load', return_value=env):
            root = Path(folder)
            (root / 'demo.bin').write_bytes(b'fixture')
            result = list(index.read_scripts([root], {'demo': ('demo.bin', names)}, {}, {paths[0]: {'first'}, paths[1]: {'second'}}))
        self.assertEqual(result, [({'first'}, 'a'), ({'second'}, 'b')])

    def test_wardrobes_keep_full_identity_and_only_script_commands_count(self):
        people, pictures = index.references(
            '\ufeff[Character(name="avg_1013_spchen_1#1$3",name2="avg_npc_083")]\n'
            '[CharSlot(name1="avgnew_007_closre_2$5")]\n'
            '[CharacterCutin(name="char_1011_wizard_1")]\n'
            '[Interlude(name="avg_1012_skadisp_1")]\n'
            'dialogue image="not_used" name="avg_not_a_character"\n'
            '[Image(image="20_I03")] image="not_used"\n'
            '[name="avg_not_a_character"]')
        self.assertEqual(people, {'avg_1013_spchen_1', 'avg_npc_083', 'avgnew_007_closre_2', 'char_1011_wizard_1', 'avg_1012_skadisp_1'})
        self.assertEqual(pictures, {('20_i03', 'cg')})

    def test_packed_pictures_and_portraits_preserve_many_to_many_references(self):
        stories = {key: dict(id=key, kind=kind, order=i, title=key) for i, (key, kind) in enumerate(
            [('main_1', 'main'), ('act12side', 'activity'), ('rogue_6', 'rogue')])}
        operators = {'char_1013_chen2', 'char_1012_skadi2', 'char_4228_closur', 'char_1011_lava2'}
        portraits = ['avg_1013_spchen_1', 'avg_1013_spchen_2', 'avg_1012_skadisp_1', 'char_007_closre_1', 'char_1011_wizard_1', 'avg_npc_083']
        manifest = {'avg/characters/' + stem + '.ab': ('', []) for stem in portraits}
        manifest.update({'avg/imgs/album.a32Fb6.ab': ('', ['dyn/avg/images/' + name + '.png' for name in ('p1', 'p2', 'both', 'unknown')]),
                         'avg/bg/common.ab': ('', ['dyn/avg/backgrounds/both.png']),
                         'avg/images/pic_rogue_6_17.ab': ('', ['dyn/avg/images/pic_rogue_6_17.png'])})
        data = index.index_resources(manifest, stories, operators, [
            ({'main_1'}, '[Image(image="p1")]\n[Image(image="both")]\n[CharSlot(name="avg_1013_spchen_1#1$2")]'),
            ({'act12side'}, '[Image(image="p2")]\n[Background(image="both")]\n[Character(name="avg_1013_spchen_1",name2="avg_npc_083")]')])
        refs = data['refs']
        self.assertEqual(refs['avg/characters/avg_1013_spchen_1.ab']['storyIds'], ['main_1', 'act12side'])
        self.assertEqual(refs['avg/characters/avg_1013_spchen_2.ab']['storyIds'], [])
        self.assertEqual(refs['avg/characters/avg_1012_skadisp_1.ab']['operatorId'], 'char_1012_skadi2')
        self.assertEqual(refs['avg/characters/char_007_closre_1.ab']['operatorId'], 'char_4228_closur')
        self.assertNotIn('operatorId', refs['avg/characters/char_1011_wizard_1.ab'])
        self.assertEqual(refs['avg/characters/avg_npc_083.ab']['storyIds'], ['act12side'])
        self.assertEqual(refs['avg/imgs/album.ab']['storyIds'], [])
        self.assertEqual(data['albums']['avg/imgs/album.ab'], {'p1': ['main_1'], 'p2': ['act12side'], 'both': ['main_1'], 'unknown': []})
        self.assertEqual(refs['avg/bg/common.ab']['storyIds'], ['act12side'])
        self.assertEqual(refs['avg/images/pic_rogue_6_17.ab']['storyIds'], ['rogue_6'])
        self.assertEqual(data['titles']['avg/imgs/album.ab']['main_1'], 2)
        self.assertEqual(run({'action': 'story-image-titles', 'gamePath': ''}), {'success': True, 'titles': {}, 'stories': {}, 'refs': {}, 'albums': {},
                         'names': {'namecards': {}, 'themes': {}, 'homeBackgrounds': {}, 'music': {}, 'tokens': {}, 'enemies': {}, 'operators': {}}})
