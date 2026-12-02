"""Synthetic 1.8 item graph: containers, player, trades, generation and matching."""
from copy import deepcopy
import gzip
from pathlib import Path
import tempfile
import unittest
import nbtlib
from item_text import command_items, rebuild_item_command
from models import TextEntry
from nbt_walker import scan_map
from apply_translation import _find_and_replace_in_nbt
from test_translation_regressions import _write_region
from writeback_executor import _serialize, execute_task
from writeback_task import create_task, prepare_task, _item_translations
from test_writeback_phase_two import _read_chunk
from protected_names import _extract_item_names_from_command


def item(name='Sword', lore='Simple sword.'):
    return nbtlib.parse_nbt('{id:"minecraft:wooden_sword",Count:1b,Damage:0s,tag:{display:{Name:"'+name+'",Lore:["'+lore+'"]},ench:[{id:16s,lvl:1s}],Unbreakable:1b}}')


class ItemCoverageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.codex-tmp',prefix='item-test-')
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name); self.world=self.root/'original'
        (self.world/'region').mkdir(parents=True)

    def fixture(self, commands=(), stack=None, trades=True):
        stack=stack if stack is not None else item()
        chest=nbtlib.Compound({'id':nbtlib.String('Chest'),'x':nbtlib.Int(1),'y':nbtlib.Int(2),'z':nbtlib.Int(3),'Items':nbtlib.List[nbtlib.Compound]([deepcopy(stack)])})
        tiles=[chest]+[nbtlib.Compound({'id':nbtlib.String('Control'),'x':nbtlib.Int(i+4),'Command':nbtlib.String(c)}) for i,c in enumerate(commands)]
        villager=nbtlib.Compound({'id':nbtlib.String('Villager'),'Offers':nbtlib.Compound({'Recipes':nbtlib.List[nbtlib.Compound]([nbtlib.Compound({k:deepcopy(stack) for k in ('buy','buyB','sell')})])}),'Equipment':nbtlib.List[nbtlib.Compound]([deepcopy(stack)]),'Item':deepcopy(stack)})
        if not trades:
            del villager['Offers']
        doc=nbtlib.File({'Level':nbtlib.Compound({'xPos':nbtlib.Int(0),'zPos':nbtlib.Int(0),'TileEntities':nbtlib.List[nbtlib.Compound](tiles),'Entities':nbtlib.List[nbtlib.Compound]([villager])})})
        _write_region(self.world/'region/r.0.0.mca',{(0,0):_serialize(doc)})
        player=nbtlib.File({'Data':nbtlib.Compound({'Player':nbtlib.Compound({'Inventory':nbtlib.List[nbtlib.Compound]([deepcopy(stack)]),'EnderItems':nbtlib.List[nbtlib.Compound]([deepcopy(stack)])})})})
        (self.world/'level.dat').write_bytes(gzip.compress(_serialize(player)))
        (self.world/'playerdata').mkdir()
        (self.world/'playerdata/test.dat').write_bytes(gzip.compress(_serialize(nbtlib.File(player['Data']['Player']))))
        return doc

    def test_all_legacy_locations_get_names_lore_and_exact_baselines(self):
        self.fixture(); scan=scan_map(str(self.world))
        names=[e for e in scan.entries if e.original_text=='Sword']; lore=[e for e in scan.entries if e.original_text=='Simple sword.']
        self.assertEqual((len(names),len(lore)),(10,10))
        self.assertTrue(all(e.writeback_baseline for e in names+lore))
        self.assertTrue(all(not e.translation for e in names+lore))
        self.assertTrue(any('buyB' in e.field_path for e in lore))
        self.assertTrue(any('Equipment' in e.field_path for e in lore))

    def test_legacy_bare_values_patch_only_string_spans(self):
        c='/give @a minecraft:wooden_sword 1 0 {HideFlags:4,Unbreakable:1,display:{Name:Basic Wooden Sword,Lore:[A simple wooden sword.]},ench:[{id:16,lvl:1}]}'
        self.assertEqual([x['value'] for x in command_items(c)],['Basic Wooden Sword','A simple wooden sword.'])
        self.assertEqual(rebuild_item_command(c,'基础木剑\n一把木剑。'),c.replace('Basic Wooden Sword','"基础木剑"').replace('A simple wooden sword.','"一把木剑。"'))

    def test_nested_summon_setblock_and_repeated_names(self):
        for c in ['/summon Villager ~ ~ ~ {Offers:{Recipes:[{buy:'+item().snbt()+',buyB:'+item().snbt()+',sell:'+item().snbt()+'}]}}','/setblock ~ ~ ~ chest 0 replace {Items:['+item().snbt()+']}']:
            leaves=command_items(c); self.assertTrue(leaves)
            result=rebuild_item_command(c,'\n'.join('剑' if x['value']=='Sword' else '描述' for x in leaves))
            self.assertEqual(len(command_items(result)),len(leaves)); self.assertIn('Count: 1b',result)

    def test_quotes_and_format_codes_preserved_or_rejected(self):
        c='/give @p stone 1 0 {display:{Name:"§aSword",Lore:["A \\\"quote\\\""]}}'
        result=rebuild_item_command(c,'§a剑\n含"引号"和\\反斜杠')
        self.assertEqual([x['value'] for x in command_items(result)],['§a剑','含"引号"和\\反斜杠'])
        with self.assertRaises(ValueError): rebuild_item_command(c,'剑\n描述')
        with self.assertRaises(ValueError): rebuild_item_command(c,'§a剑')

    def test_matching_commands_protect_names_and_lore_at_all_locations(self):
        self.fixture(['/clear @a wooden_sword 0 1 {display:{Name:"Sword"}}','/give @p wooden_sword 1 0 {display:{Name:"Sword",Lore:["Simple sword."]}}'])
        scan=scan_map(str(self.world)); self.assertFalse(scan.entries)
        self.assertGreater(len(scan.protected_item_texts),20)
        self.assertEqual(_extract_item_names_from_command('/testfor @a {Inventory:[{tag:{display:{Lore:["Only lore"]}}}]}'),{'Only lore'})

    def test_generation_not_treated_as_predicate_and_unknown_wrapper_is_protected(self):
        c='/give @a stone 1 0 {display:{Name:"Sword",Lore:["Simple sword."]}}'
        self.assertFalse(_extract_item_names_from_command(c))
        self.assertIn('Sword',_extract_item_names_from_command('/execute @a ~ ~ ~ '+c))
        self.assertFalse(command_items('/give @a stone {display:{Name:"Bad"}'))

    def test_synthetic_copy_writeback_preserves_item_data(self):
        c='/give @a wooden_sword 1 0 {display:{Name:"Sword",Lore:["Simple sword."]},ench:[{id:16,lvl:1}]}'
        original=self.fixture([c], trades=False); scan=scan_map(str(self.world))
        for e in scan.entries: e.translation='剑\n描述' if e.text_type=='command_item' else ('剑' if e.original_text=='Sword' else '描述')
        task=create_task(scan,task_root=self.root/'tasks'); plan=prepare_task(task,self.root/'copy',confirmed_closed=True)
        self.assertEqual(plan['counts']['ready'],len(scan.entries))
        result=execute_task(task); self.assertEqual(result['state'],'applied')
        copied=_read_chunk(self.root/'copy/region/r.0.0.mca')
        expected=deepcopy(original)
        # Only visible item leaves differ; assert every other tag via normalized tree.
        from item_text import item_leaves
        for _,_,display in item_leaves(expected):
            display['Name']=nbtlib.String('剑'); display['Lore']=nbtlib.List[nbtlib.String](['描述'])
        expected['Level']['TileEntities'][1]['Command']=nbtlib.String(rebuild_item_command(c,'剑\n描述'))
        self.assertEqual(copied,expected)
        self.assertEqual(_read_chunk(self.world/'region/r.0.0.mca'),original)

    def test_exact_confirmed_translation_reused_only_in_new_snapshot(self):
        self.fixture(trades=False)
        scan = scan_map(str(self.world))
        names = [entry for entry in scan.entries if entry.original_text == 'Sword'
                 and entry.writeback_baseline['item_evidence'][0]['role'] == 'inventory']
        self.assertGreaterEqual(len(names), 3)
        names[0].translation, names[0].translation_state = '确认木剑', 'confirmed'
        names[1].translation = '早期译文'
        names[2].translation = ''
        task = create_task(scan, task_root=self.root/'tasks')
        plan = prepare_task(task, self.root/'copy', confirmed_closed=True)
        self.assertEqual(plan['counts']['ready'], len(names))
        self.assertTrue(all(row['translation'] == '确认木剑' for row in plan['entries']))
        self.assertEqual(names[1].translation, '早期译文')
        self.assertEqual(names[2].translation, '')

    def test_conflicting_manual_versions_and_unconfirmed_donors(self):
        self.fixture(trades=False)
        scan = scan_map(str(self.world))
        names = [entry for entry in scan.entries if entry.original_text == 'Sword'
                 and entry.writeback_baseline['item_evidence'][0]['role'] == 'inventory']
        names[0].translation, names[0].translation_state = '木剑', 'locked'
        names[1].translation, names[1].translation_state = '短剑', 'edited'
        replacements, conflicts = _item_translations(scan.entries)
        self.assertFalse(replacements)
        self.assertTrue(all(id(entry) in conflicts for entry in names))
        names[1].translation, names[1].translation_state = '', 'draft'
        names[0].unconfirmed_import = names[0].translation
        self.assertEqual(_item_translations(scan.entries), ({}, set()))

    def test_trade_conditions_and_suppliers_with_extra_tag_remain_english(self):
        supplier = '/give @a wooden_sword 1 0 {display:{Name:"Sword",Lore:["Simple sword."]},Extra:1}'
        unrelated = '/give @a stone 1 0 {display:{Name:"Sword",Lore:["Simple sword."]}}'
        self.fixture([supplier, unrelated])
        scan = scan_map(str(self.world))
        for entry in scan.entries:
            entry.translation = '剑\n描述' if entry.text_type == 'command_item' else '译文'
        task = create_task(scan, task_root=self.root/'tasks')
        rows = prepare_task(task, self.root/'copy', confirmed_closed=True)['entries']
        self.assertEqual(next(r for r in rows if r['original_component'] == supplier)['status'], 'protected')
        self.assertEqual(next(r for r in rows if r['original_component'] == unrelated)['status'], 'ready')
        self.assertTrue(all(r['status'] == 'protected' for r in rows if '.buy' in r['field_path']))

    def test_trade_checks_raw_nbt_even_for_equal_visible_text(self):
        command = '/give @a wooden_sword 1 0 {display:{Name:Sword,Lore:[Simple sword.]}}'
        self.fixture([command])
        scan = scan_map(str(self.world))
        selected = next(entry for entry in scan.entries if entry.original_component == command)
        selected.translation = selected.original_text
        task = create_task(scan, [selected], task_root=self.root/'tasks')
        plan = prepare_task(task, self.root/'copy', confirmed_closed=True)
        self.assertEqual(plan['entries'][0]['status'], 'protected')

    def test_old_frozen_item_without_match_evidence_requires_rescan(self):
        from writeback_preflight import _check_entry
        self.fixture(trades=False)
        scan = scan_map(str(self.world))
        entry = next(entry for entry in scan.entries if entry.original_text == 'Sword')
        old_baseline = dict(entry.writeback_baseline)
        old_baseline.pop('item_evidence')
        row = dict(original_text=entry.original_text, field_path=entry.field_path,
                   translation='木剑', baseline=old_baseline)
        status, reason = _check_entry(row, {}, set(), lambda _: self.fail('Old item reached NBT lookup'))
        self.assertEqual(status, 'unsupported')
        self.assertIn('重新扫描', reason)

    def test_malformed_vendor_offers_do_not_stop_scan(self):
        from item_text import collect_trade_inputs
        broken = nbtlib.parse_nbt('{Offers:{Recipes:7},CustomName:"Guard"}')
        self.assertEqual(list(collect_trade_inputs(broken)), [])

    def test_lore_slots_and_different_item_ids_do_not_share_donors(self):
        commands = [
            '/give @a stone 1 0 {display:{Name:"Same",Lore:["Same","Second"]}}',
            '/give @a iron_sword 1 0 {display:{Name:"Same",Lore:["Same","Second"]}}',
            '/give @a stone 1 0 {display:{Name:"Same",Lore:["Second","Same"]}}',
        ]
        self.fixture(commands, trades=False)
        scan = scan_map(str(self.world))
        donor = next(e for e in scan.entries if e.original_component == commands[0])
        donor.translation, donor.translation_state = '名称\n描述\n第二行', 'confirmed'
        self.assertEqual(_item_translations(scan.entries), ({}, set()))

    def test_plain_lore_writeback_keeps_numeric_siblings_and_codes(self):
        root=nbtlib.Compound({'Item':item('Sword','§7Simple sword.')}); before=deepcopy(root)
        self.assertTrue(_find_and_replace_in_nbt(root,{'field_path':'Item.tag.display.Lore[0]','translation':'§7描述','original_component':'§7Simple sword.'}))
        before['Item']['tag']['display']['Lore'][0]=nbtlib.String('§7描述')
        self.assertEqual(root,before)
        with self.assertRaises(ValueError): _find_and_replace_in_nbt(root,{'field_path':'Item.tag.display.Lore[0]','translation':'描述'})

    def test_legacy_trailing_commas_and_nested_equipment_keep_original_syntax(self):
        c='/summon Zombie ~ ~1 ~ {DropChances:[1F,0.0F,],Equipment:[{id:340,Count:2,tag:{display:{Name:101 Ways to Insult,},}},],}'
        leaves=command_items(c)
        self.assertEqual([leaf['value'] for leaf in leaves],['101 Ways to Insult'])
        self.assertEqual(rebuild_item_command(c,'讽刺大全'),c.replace('101 Ways to Insult','"讽刺大全"'))

    def test_mixed_entity_name_retains_old_command_translation_unit(self):
        from nbt_walker import walk_nbt_tree
        from apply_translation import _rebuild_command
        c='/summon Zombie ~ ~ ~ {CustomName:"Guard",Equipment:[{id:1,tag:{display:{Name:"Sword",Lore:["Simple sword."]}}}]}'
        root=nbtlib.Compound({'Command':nbtlib.String(c)})
        entries=walk_nbt_tree(root,'region/r.0.0.mca',path_prefix='Tile')
        self.assertEqual([e.original_text for e in entries],['Guard'])
        self.assertEqual(_rebuild_command(c,'守卫'),c.replace('CustomName:"Guard"','CustomName:"守卫"'))

    def test_explicit_partial_selection_does_not_expand_to_other_fields(self):
        self.fixture(trades=False); scan=scan_map(str(self.world))
        for entry in scan.entries: entry.translation='剑' if entry.original_text=='Sword' else '描述'
        task=create_task(scan,selected=scan.entries[:1],task_root=self.root/'tasks')
        plan=prepare_task(task,self.root/'copy',confirmed_closed=True)
        self.assertEqual(plan['counts']['ready'],1)
        self.assertEqual(plan['total'],1)

    def test_old_confirmed_translation_restores_and_new_lore_stays_untranslated(self):
        from writer import _entry_to_dict, apply_translations_from_dict
        self.fixture(); scan=scan_map(str(self.world))
        entry=next(e for e in scan.entries if e.original_text=='Sword')
        entry.translation='木剑';entry.translation_state='confirmed'
        exported=[_entry_to_dict(entry)]
        again=scan_map(str(self.world));apply_translations_from_dict(exported,again)
        restored=next(e for e in again.entries if e.field_path==entry.field_path and e.source_file==entry.source_file)
        self.assertEqual((restored.uid,restored.translation,restored.translation_state),(entry.uid,'木剑','confirmed'))
        self.assertTrue(all(not e.translation for e in again.entries if e.text_type=='item_lore'))

    def test_export_includes_deferred_locations(self):
        import json
        from writer import export_json
        self.fixture(['/clear @a wooden_sword 0 1 {display:{Name:"Sword"}}'])
        scan=scan_map(str(self.world));path=self.root/'export.json';export_json(scan,str(path))
        data=json.loads(path.read_text(encoding='utf8'))
        self.assertTrue(data['protected_item_texts'])
        self.assertTrue(all('reason' in e and 'field_path' in e for e in data['protected_item_texts']))
