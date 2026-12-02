"""Synthetic Java 1.8 components: executable values and NBT siblings stay intact."""
from copy import deepcopy
import json
from unittest import TestCase

import nbtlib
from apply_translation import _find_and_replace_in_nbt, _rebuild_command
from text_extractor import extract_command_text_component, rebuild_component, rebuild_command_text_component
from writeback_preflight import _check_entry
from collections import Counter
from io import BytesIO
from pathlib import Path
import tempfile


class InteractionPreservationTests(TestCase):
    def component(self):
        return {'text': '', 'extra': [{'text': '- START THE ADVENTURE', 'color': 'gold',
            'clickEvent': {'action': 'run_command', 'value': '/tp @a -1477 66 1348 180 0  '},
            'hoverEvent': {'action': 'show_text', 'value': {'text': 'Original hover', 'color': 'red'}},
            'insertion': '/original insertion', 'bold': True}]}

    def test_empty_root_keeps_clickable_child_and_all_event_values(self):
        before = self.component()
        after = json.loads(rebuild_component(json.dumps(before), '- 开始冒险'))
        expected = deepcopy(before)
        expected['extra'][0]['text'] = '- 开始冒险'
        self.assertEqual(after, expected)
        self.assertEqual(before['extra'][0]['text'], '- START THE ADVENTURE')

    def test_synthetic_control_nbt_only_changes_visible_leaf(self):
        component = self.component()
        command = '/tellraw @a ' + json.dumps(component)
        tile = nbtlib.Compound({'Command': nbtlib.String(command), 'x': nbtlib.Int(-1501),
                               'TrackOutput': nbtlib.Byte(1), 'SuccessCount': nbtlib.Int(7),
                               'CommandStats': nbtlib.Compound({'SuccessCountName': nbtlib.String('@p')})})
        root = nbtlib.Compound({'Level': nbtlib.Compound({'TileEntities': nbtlib.List[nbtlib.Compound]([tile])})})
        original = deepcopy(root)
        self.assertTrue(_find_and_replace_in_nbt(root, dict(field_path='Level.TileEntities[0].Command',
            original_component=command, translation='- 开始冒险')))
        expected = deepcopy(original)
        translated = deepcopy(component)
        translated['extra'][0]['text'] = '- 开始冒险'
        expected['Level']['TileEntities'][0]['Command'] = nbtlib.String('/tellraw @a ' + json.dumps(translated, ensure_ascii=False))
        self.assertEqual(root, expected)

    def test_legacy_unquoted_keys_preserve_events_instead_of_becoming_plain_string(self):
        command = '/tellraw @a {text:"",extra:[{text:"Start",clickEvent:{action:"run_command",value:"/say {text:\\"run now\\"}"}}]}'
        self.assertEqual(extract_command_text_component(command)[0], 'Start')
        result = rebuild_command_text_component(command, '开始')
        value = json.loads(result[len('/tellraw @a '):])
        self.assertEqual(value['extra'][0]['clickEvent']['value'], '/say {text:"run now"}')
        self.assertEqual(value['extra'][0]['text'], '开始')

    def test_old_component_bare_color_and_action_values_are_preserved(self):
        command = '/tellraw @a {text:"Start",color:gold,bold:true,clickEvent:{action:run_command,value:"/tp @a 1 2 3"}}'
        rebuilt = rebuild_command_text_component(command, '开始')
        value = json.loads(rebuilt[len('/tellraw @a '):])
        self.assertEqual(value, dict(text='开始', color='gold', bold=True,
            clickEvent=dict(action='run_command', value='/tp @a 1 2 3')))

    def test_run_inside_display_text_or_click_command_is_not_a_prefix(self):
        command = '/tellraw @a ' + json.dumps({'text': 'Please run now',
            'clickEvent': {'action': 'run_command', 'value': '/execute as @a run say Go'}})
        self.assertEqual(extract_command_text_component(command)[0], 'Please run now')
        target = json.loads(rebuild_command_text_component(command, '请跑起来')[len('/tellraw @a '):])
        self.assertEqual(target['clickEvent']['value'], '/execute as @a run say Go')

    def test_old_and_new_execute_prefixes_are_unchanged(self):
        for prefix in ('/execute @a ~ ~ ~ ', '/execute @a ~ ~ ~ detect ~ ~-1 ~ stone 0 ',
                       '/execute as @a at @s run '):
            with self.subTest(prefix=prefix):
                command = prefix + 'tellraw @p ' + json.dumps(self.component())
                result = rebuild_command_text_component(command, '开始')
                self.assertTrue(result.startswith(prefix + 'tellraw @p '))
                value = json.loads(result[len(prefix + 'tellraw @p '):])
                self.assertEqual(value['extra'][0]['clickEvent'], self.component()['extra'][0]['clickEvent'])

    def test_multiple_interactive_spans_are_rejected_without_mutating_nbt(self):
        command = '/tellraw @a ' + json.dumps({'text': 'Visit our website', 'extra': [
            {'text': ' [Click Here]', 'clickEvent': {'action': 'open_url', 'value': 'https://example.test'}}]})
        root = nbtlib.Compound({'Command': nbtlib.String(command)})
        before = deepcopy(root)
        with self.assertRaisesRegex(ValueError, '多个独立交互'):
            _find_and_replace_in_nbt(root, dict(field_path='Command', original_component=command, translation='访问网站'))
        self.assertEqual(root, before)

    def test_executable_non_display_commands_remain_byte_identical(self):
        for command in ('/setblock ~ ~ ~ redstone_block 0 replace', '/scoreboard players set @p stage 8',
                        '/execute @a ~ ~ ~ tp @p 1 2 3', '/tellraw @p {invalid}'):
            self.assertEqual(_rebuild_command(command, '绝不能替换命令'), command)

    def test_component_customname_does_not_flatten_its_structure(self):
        original = json.dumps({'text': 'Guard', 'color': 'gold'})
        command = '/summon Zombie ~ ~ ~ {CustomName:' + json.dumps(original) + ',NoAI:1}'
        rebuilt = _rebuild_command(command, '守卫')
        self.assertIn('NoAI:1}', rebuilt)
        self.assertIn('color', rebuilt)
        self.assertEqual(extract_command_text_component('/say Other')[0], 'Other')

    def test_legacy_frozen_targets_that_dropped_events_are_blocked_without_mutation(self):
        command = '/tellraw @a ' + json.dumps(self.component())
        row = dict(translation='开始', original_text='Start', field_path='Command', source_file='region/r.0.0.mca',
            components=[command], baseline=dict(slot=None, root='', fields=[dict(path='Command', value=command, type='String')]),
            targets=[dict(path='Command', type='String', value='/tellraw @a {"text":"开始"}')])
        before = deepcopy(row)
        status, reason = _check_entry(row, Counter(), set(), lambda _: None)
        self.assertEqual(status, 'unsupported')
        self.assertIn('重新创建', reason)
        self.assertEqual(row, before)

    def test_interactive_command_roundtrip_through_scan_task_and_safe_mca_writeback(self):
        from test_translation_regressions import _write_region
        from mca_reader import McaFile
        from nbt_walker import scan_map
        from writeback_task import create_task, prepare_task
        from writeback_executor import execute_task
        import local_data
        component = self.component()
        command = '/tellraw @a ' + json.dumps(component)
        tile = nbtlib.Compound({'id': nbtlib.String('Control'), 'x': nbtlib.Int(1),
            'y': nbtlib.Int(64), 'z': nbtlib.Int(2), 'Command': nbtlib.String(command),
            'SuccessCount': nbtlib.Int(7), 'TrackOutput': nbtlib.Byte(0)})
        chunk = nbtlib.File({'Level': nbtlib.Compound({'xPos': nbtlib.Int(0), 'zPos': nbtlib.Int(0),
            'TileEntities': nbtlib.List[nbtlib.Compound]([tile])})})
        raw = BytesIO()
        chunk.write(raw)
        with tempfile.TemporaryDirectory(prefix='interactive-roundtrip-',
                dir=Path(__file__).resolve().parents[1] / '.codex-tmp') as temporary:
            root = Path(temporary)
            source = root / 'source'
            (source / 'region').mkdir(parents=True)
            region = source / 'region/r.0.0.mca'
            _write_region(region, {(0, 0): raw.getvalue()})
            before = local_data.file_hash(region)
            scan = scan_map(str(source))
            self.assertEqual(len(scan.entries), 1)
            scan.entries[0].translation = '- 开始冒险'
            task = create_task(scan, task_root=root / 'tasks')
            prepare_task(task, root / 'copy', confirmed_closed=True)
            outcome = execute_task(task)
            self.assertEqual(outcome['applied'], 1)
            with McaFile(str(root / 'copy/region/r.0.0.mca')) as copied:
                restored = nbtlib.File.parse(BytesIO(copied.read_chunk_raw(0, 0)))['Level']['TileEntities'][0]
            expected = deepcopy(tile)
            target = deepcopy(component)
            target['extra'][0]['text'] = '- 开始冒险'
            expected['Command'] = nbtlib.String('/tellraw @a ' + json.dumps(target, ensure_ascii=False))
            self.assertEqual(restored, expected)
            self.assertEqual(local_data.file_hash(region), before)
