"""Conservative name protection: definitions, actual references and unknown NBT."""
from pathlib import Path
import tempfile
from unittest import TestCase
import nbtlib
from item_text import parse_command_nbt, command_items
from protected_names import _extract_item_names_from_command, _extract_names_from_text
from nbt_walker import scan_map
from test_translation_regressions import _write_region
from writeback_executor import _serialize


SPAWN = '/summon Zombie ~ ~ ~ {CustomName:"Smuggler",Equipment:[{id:leather_boots,tag:{display:{color:0}}}]}'


class NameProtectionTests(TestCase):
    def test_color_only_spawn_is_a_definition_and_no_longer_false_protected(self):
        self.assertIsNotNone(parse_command_nbt(SPAWN))
        self.assertEqual(command_items(SPAWN), [])
        self.assertNotIn('Smuggler', _extract_item_names_from_command(SPAWN))
        with_attribute = SPAWN[:-1] + ',Attributes:[{Name:generic.knockbackResistance,Base:1.0}]}'
        protected = _extract_item_names_from_command(with_attribute)
        self.assertNotIn('Smuggler', protected)
        self.assertIn('generic.knockbackResistance', protected)

    def test_selector_reference_stays_protected(self):
        self.assertEqual(_extract_names_from_text('/execute @e[name=Smuggler] ~ ~ ~ say Hello'), {'Smuggler'})
        self.assertEqual(_extract_names_from_text('/kill @e[name="Smuggler"]'), {'Smuggler'})

    def test_customname_nbt_predicate_stays_protected(self):
        for command in ['/testfor @e {CustomName:"Smuggler"}', '/execute @a ~ ~ ~ testfor @e {CustomName:"Smuggler"}']:
            self.assertIn('Smuggler', _extract_item_names_from_command(command))

    def test_unknown_or_incomplete_spawn_keeps_conservative_protection(self):
        command=SPAWN[:-1]
        self.assertIsNone(parse_command_nbt(command))
        self.assertIn('Smuggler', _extract_item_names_from_command(command))

    def test_mixed_item_identity_and_localization_key_still_keep_protection(self):
        for name in ['Currency', '{\\"translate\\":\\"item.stone.name\\"}']:
            command='/summon Zombie ~ ~ ~ {CustomName:"Guard",Equipment:[{id:stone,tag:{display:{Name:"'+name+'"}}}]}'
            self.assertTrue(_extract_item_names_from_command(command))
        self.assertIn('Currency', _extract_item_names_from_command('/clear @a stone 0 1 {display:{Name:"Currency"}}'))

    def test_complete_nbt_tail_required_and_spans_unchanged(self):
        self.assertIsNone(parse_command_nbt(SPAWN+' trailing'))
        command='/give @p stone 1 0 {display:{Name:Basic Stone,Lore:[A stone.,]},}'
        leaves=command_items(command)
        self.assertEqual([e['value'] for e in leaves], ['Basic Stone','A stone.'])
        self.assertEqual(command[leaves[0]['start']:leaves[0]['end']].strip(), 'Basic Stone')

    def test_scan_exposes_name_without_reference_but_hides_it_when_referenced(self):
        tmp=Path(__file__).resolve().parents[1]/'.codex-tmp'
        with tempfile.TemporaryDirectory(dir=tmp,prefix='name-protection-') as directory:
            world=Path(directory);(world/'region').mkdir()
            def write(commands):
                blocks=[nbtlib.Compound(dict(id=nbtlib.String('Control'),x=nbtlib.Int(i),Command=nbtlib.String(c))) for i,c in enumerate(commands)]
                doc=nbtlib.File({'Level':nbtlib.Compound({'xPos':nbtlib.Int(0),'zPos':nbtlib.Int(0),'TileEntities':nbtlib.List[nbtlib.Compound](blocks),'Entities':nbtlib.List[nbtlib.Compound]([nbtlib.Compound({'id':nbtlib.String('Zombie'),'CustomName':nbtlib.String('Smuggler')})])})})
                _write_region(world/'region/r.0.0.mca',{(0,0):_serialize(doc)})
            write([SPAWN]); scan=scan_map(str(world))
            names=[e for e in scan.entries if e.original_text=='Smuggler']
            self.assertEqual(len(names),2);self.assertTrue(all(e.writeback_baseline for e in names))
            for reference in ['/kill @e[name=Smuggler]','/testfor @e {CustomName:"Smuggler"}']:
                write([SPAWN,reference]);scan=scan_map(str(world))
                self.assertFalse(any(e.original_text=='Smuggler' for e in scan.entries))
