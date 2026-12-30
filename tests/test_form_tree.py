import json
import unittest
from copy import deepcopy

import planner
from form_tree import FormTree, read_card


def value(text):
    return {'mode': 'set', 'value': text}


def sample(branches=False):
    forms = {
        'F1': {
            'name': '人类', 'parent_id': None,
            'fields': dict(hair_color=value('黑色'), eye_color=value('棕色'),
                           skin_color=value('白皙'), body_form=value('高挑')),
            'shared_traits': {'T1': value('尖耳')},
            'private_traits': [{'id': 'L1', 'text': '脸颊擦痕'}],
            'wardrobe': {'enabled_here': True, 'items': [
                {'id': 'I1', 'group': 'top', 'prompt': '白衬衫', 'original_id': 'O1'},
                {'id': 'I2', 'group': 'bottom', 'prompt': '黑裤'}],
                'outfits': [{'id': 'A', 'name': '日常', 'item_ids': ['I1', 'I2']}]},
            'original_clothes': [{'original_id': 'O1', 'anchor': 'c1p1', 'prompt': '白衬衫', 'group': 'top'}]
        },
        'F2': {
            'name': '半龙', 'parent_id': 'F1', 'fields': {'eye_color': value('金色')},
            'shared_traits': {'T1': value('龙耳'), 'T2': value('黑色龙角')},
            'private_traits': [{'id': 'L2', 'text': '额头血迹'}],
            'wardrobe': {'deny': [{'kind': 'item', 'id': 'I1'}]}
        },
        'F3': {
            'name': '异瞳半龙', 'parent_id': 'F2', 'fields': {'eye_color': value('金蓝异瞳')},
            'shared_traits': {'T1': {'mode': 'na'}}
        }
    }
    if branches:
        forms.update(F4={'name': '双翼半龙', 'parent_id': 'F2'},
                     F5={'name': '断翼', 'parent_id': 'F4'}, F6={'name': '完全龙化', 'parent_id': None})
    return {'character_id': 'C1', 'name': '阿青', 'default_form_id': 'F1', 'revision': 12, 'forms': forms}


def scenes(*forms):
    return [{'scene_id': 'S', 'slots': [
        {'slot_id': str(i), 'character_id': 'C1', 'analyzed_form_id': key, 'interval_id': 'R1'}
        for i, key in enumerate(forms)]}]


class LegacyCardTests(unittest.TestCase):
    def test_m01_released_card(self):
        original = {'id': 'q', 'anchor': 'c1p2', 'source': 'original', 'group': 'top', 'prompt': 'shirt'}
        closet = {'enabled': True, 'mode': 'ai_outfit', 'required_groups': ['top'],
                  'groups': [{'id': 'G', 'label': '甲', 'conflicts': ['top']}],
                  'items': [original], 'outfits': [{'id': 'A', 'item_ids': ['q'], 'name': 'day'}]}
        for fields, expected in [
                ({'english': 'black hair, blue eyes'}, 'black hair, blue eyes'),
                ({'traits': ['black hair', 'blue eyes']}, 'black hair, blue eyes'),
                ({'traits': ['blue', 'blue']}, 'blue, blue'),
                ({'traits': ['blue'], 'override': {'traits': ['elf'], 'tag': 'elf'}}, 'elf, elf'),
                ({'traits': ['hair'], 'override': {'traits': ['scar', 'ears'], 'tag': 'elf'}}, 'elf, scar, ears'),
                ({'english': 'short', 'override': {'traits': [], 'tag': 'hero'}}, 'hero')]:
            card = dict(name='阿青', wardrobe=closet, original_clothes=[original], **fields)
            before = deepcopy(card)
            tree = read_card('C1', card)
            data = tree.dump()
            self.assertEqual(card, before)
            self.assertEqual(data['legacy_card'], before)
            self.assertEqual(len(data['forms']), 1)
            key = data['default_form_id']
            self.assertFalse(tree.resolve(key)['fields'])
            self.assertEqual(planner.card_appearance(tree.card(key)), expected)
            self.assertEqual(tree.card(key)['wardrobe'], closet)
            self.assertEqual(tree.card(key)['original_clothes'][0]['anchor'], 'c1p2')
            self.assertEqual(read_card('C1', json.loads(json.dumps(data))).dump(), data)
            self.assertEqual(read_card('C1', card).dump(), data)

    def test_released_implicit_original_item_reference(self):
        original = {'id': 'q', 'anchor': 'c1p2', 'source': 'original', 'group': 'top', 'prompt': 'shirt'}
        card = {'name': '阿青', 'traits': ['blue'], 'wardrobe': {'items': [original]},
                'original_clothes': [original]}
        tree = read_card('C1', card).add('半龙', parent='F1', form_id='F2')
        after, _ = tree.preview_delete('F1').apply(tree)
        restored = after.card('F2')
        self.assertEqual(restored['wardrobe']['items'][0]['original_id'], 'q')
        self.assertNotEqual(restored['wardrobe']['items'][0]['id'], 'q')
        self.assertEqual(restored['original_clothes'][0]['original_id'], 'q')

    def test_no_destructive_guess(self):
        for card in ({}, {'name': 'X'}, {'name': 'X', 'traits': ['a'], 'form_groups': {}},
                     {'name': 'X', 'traits': ['a'], 'forms': {}}, {'name': 'X', 'traits': 'bad'}):
            with self.assertRaises(ValueError):
                read_card('C1', card)
        with self.assertRaises(ValueError):
            read_card('C2', sample())


class FormTreeTests(unittest.TestCase):
    def test_t01_virtual_base(self):
        tree = read_card('C1', {'name': '阿青', 'traits': ['a']})
        root = tree.default
        before = tree.dump()['forms'][root]
        self.assertFalse(tree.children(root))
        child = tree.add('半龙', parent=root, form_id='child')
        self.assertEqual(child.children(root), ('child',))
        self.assertEqual(len(child.dump()['forms']), 2)
        back, slots = child.preview_delete('child', scenes(root)).apply(child, scenes(root))
        self.assertFalse(back.children(root))
        self.assertEqual(back.dump()['forms'][root], before)
        self.assertEqual(slots, scenes(root))
        with self.assertRaises(ValueError):
            back.add('复用', form_id='child')

    def test_t02_structure(self):
        data = sample(True)
        tree = FormTree(data).rename('F3', '人类')
        self.assertEqual(tree.children(None), ('F1', 'F6'))
        self.assertEqual(tree.resolve('F3')['fields']['hair_color']['source'], 'F1')
        for patch in ({'name': '双翼半龙'}, {'parent_id': 'missing'}, {'parent_id': 'F3'},
                      {'parent_character_id': 'C2'}, {'parent_id': {'character_id': 'C2', 'id': 'F2'}}):
            invalid = deepcopy(data)
            invalid['forms']['F3'].update(patch)
            with self.assertRaises(ValueError):
                FormTree(invalid)
        with self.assertRaises(ValueError):
            FormTree(dict(data, default_form_id='missing'))
        with self.assertRaises(ValueError):
            tree.add('完全龙化')
        with self.assertRaises(ValueError):
            tree.rename('F4', '人类')

    def test_t02_deep_chain(self):
        data = sample()
        tail = 'F3'
        for i in range(1100):
            data['forms'][str(i)] = {'name': str(i), 'parent_id': tail}
            tail = str(i)
        self.assertEqual(FormTree(data).resolve(tail)['fields']['hair_color']['source'], 'F1')
        data['forms']['F1']['parent_id'] = tail
        with self.assertRaises(ValueError):
            FormTree(data)

    def test_t03_sources(self):
        tree = FormTree(sample())
        tip = tree.resolve('F3')
        self.assertEqual(tip['fields']['hair_color']['source'], 'F1')
        self.assertEqual(tip['fields']['eye_color']['source'], 'F3')
        self.assertEqual(tip['shared_traits']['T1'], {'mode': 'na', 'source': 'F3'})
        self.assertEqual(tip['shared_traits']['T2']['source'], 'F2')
        self.assertEqual(tip['private_traits'], [])
        self.assertEqual(tree.card('F3')['traits'], ['黑色龙角'])
        self.assertEqual(tree.card('F2')['traits'], ['龙耳', '黑色龙角', '额头血迹'])
        self.assertEqual(tree.card('F2')['wardrobe']['outfits'], [])
        self.assertEqual(tree.card('F3')['wardrobe']['outfits'][0]['id'], 'A')
        tip['fields']['hair_color']['value'] = 'unexpected'
        self.assertEqual(tree.resolve('F3')['fields']['hair_color']['value'], '黑色')

    def test_t04_na(self):
        tree = FormTree(sample()).edit('F2', 'fields', 'hair_color', 'na')
        self.assertEqual(tree.resolve('F3')['fields']['hair_color'], {'mode': 'na', 'source': 'F2'})
        child = tree.edit('F3', 'fields', 'hair_color', 'set', '银发')
        self.assertEqual(child.card('F3')['colors']['hair_color'], '银发')
        back = child.edit('F3', 'fields', 'hair_color', 'inherit')
        self.assertEqual(back.resolve('F3'), tree.resolve('F3'))
        self.assertNotIn('hair_color', back.card('F3')['colors'])

    def test_t05_shared_edit(self):
        tree = FormTree(sample(True)).edit('F4', 'shared_traits', 'T2', 'set')
        changed = tree.edit('F3', 'shared_traits', 'T2', 'source', '白角')
        self.assertEqual(changed.card('F2')['traits'][1], '白角')
        self.assertEqual(changed.card('F5')['traits'][1], '黑色龙角')
        self.assertEqual(tree.card('F3')['traits'], ['黑色龙角'])
        impact = tree.impact('F3', 'shared_traits', 'T2', scenes('F2', 'F3', 'F4'))
        self.assertEqual(impact['forms'], ['F2', 'F3'])
        self.assertEqual(impact['scenes'], ['S'])
        self.assertEqual(len(impact['slots']), 2)
        self.assertEqual(changed.revision, tree.revision + 1)

    def test_t06_convert(self):
        tree = FormTree(sample()).add_trait('F2', '红发带', private=True, trait_id='X')
        self.assertNotIn('红发带', tree.card('F3')['traits'])
        shared = tree.convert_trait('F2', 'X', private=False)
        self.assertIn('红发带', shared.card('F3')['traits'])
        back = shared.convert_trait('F2', 'X', private=True)
        self.assertIn('红发带', back.card('F2')['traits'])
        self.assertNotIn('红发带', back.card('F3')['traits'])
        added = tree.add_trait('F3', '长耳')
        self.assertEqual(len(added.resolve('F3')['shared_traits']), 3)
        self.assertEqual(added.resolve('F3')['shared_traits']['T1']['mode'], 'na')

    def test_private_edits_and_rendered_impact(self):
        tree = FormTree(sample())
        changed = tree.edit('F2', 'private_traits', 'L2', 'set', '泥点')
        self.assertIn('泥点', changed.card('F2')['traits'])
        self.assertNotIn('泥点', changed.card('F3')['traits'])
        slots = scenes('F2', 'F2', 'F3')
        slots[0]['candidates'] = [{'status': 'done'}]
        impact = tree.impact('F2', 'private_traits', 'L2', slots)
        self.assertEqual(impact['forms'], ['F2'])
        self.assertEqual(impact['rendered'], ['S'])
        self.assertEqual(len(impact['slots']), 2)
        with self.assertRaises(ValueError):
            tree.edit('F3', 'private_traits', 'L2', 'source', 'x')
        with self.assertRaises(ValueError):
            tree.edit('F2', 'private_traits', 'L2', 'na')
        promoted = tree.convert_trait('F2', 'T1', private=True)
        self.assertEqual(promoted.resolve('F2')['shared_traits']['T1']['mode'], 'na')
        self.assertIn('龙耳', promoted.card('F2')['traits'])
        self.assertNotIn('龙耳', promoted.card('F3')['traits'])

    def test_t07_remove_definition(self):
        tree = FormTree(sample(True))
        edited = tree.edit('F5', 'shared_traits', 'T2', 'set', '弯角').edit('F3', 'shared_traits', 'T2', 'na')
        removed = edited.remove_trait('F2', 'T2')
        for key in ('F2', 'F3', 'F4', 'F5'):
            self.assertNotIn('T2', removed.resolve(key)['shared_traits'])
        self.assertIn('弯角', removed.card('F5')['traits'])
        self.assertEqual(removed.resolve('F5')['fields']['body_form']['source'], 'F1')

    def test_t08_copy(self):
        data = sample()
        data['forms']['F1']['body_reference'] = {'character_id': 'C2', 'form_id': 'foreign'}
        tree = FormTree(data)
        copied = tree.copy_root('F1', '独立', form_id='new')
        node = copied.dump()['forms']['new']
        self.assertIsNone(node['parent_id'])
        self.assertNotIn('body_reference', node)
        self.assertFalse(node.get('original_clothes'))
        self.assertEqual(tree.card('F1')['traits'], copied.card('new')['traits'])
        closet = node['wardrobe']
        self.assertTrue(closet['enabled_here'])
        ids = [row['id'] for row in closet['items']]
        self.assertEqual(closet['outfits'][0]['item_ids'], ids)
        self.assertFalse(set(ids) & {'I1', 'I2'})
        self.assertNotIn('original_id', closet['items'][0])
        changed = copied.edit('F1', 'fields', 'hair_color', 'set', '白发')
        self.assertEqual(changed.card('new')['colors']['hair_color'], '黑色')
        child = tree.copy_root('F2', '独立', form_id='copy')
        self.assertFalse(child.card('copy')['wardrobe']['outfits'])
        self.assertEqual(child.card('copy')['traits'], tree.card('F2')['traits'])


class DeletionTests(unittest.TestCase):
    def test_e03_one_child(self):
        data = sample()
        data['forms']['F2']['fields']['body_form'] = {'mode': 'na'}
        data['forms']['F2']['fields']['skin_color'] = value('金色')
        del data['forms']['F3']['shared_traits']['T1']
        tree = FormTree(data)
        slots = scenes('F2', 'F3')
        plan = tree.preview_delete('F2', slots)
        self.assertEqual(plan.default_target, 'F3')
        after, result = plan.apply(tree, slots)
        self.assertEqual(after.card('F3'), tree.card('F3'))
        child = after.resolve('F3')
        self.assertEqual(child['fields']['body_form'], {'mode': 'na', 'source': 'F3'})
        self.assertEqual(child['fields']['skin_color']['source'], 'F3')
        self.assertEqual(child['fields']['eye_color']['value'], '金蓝异瞳')
        self.assertEqual(child['fields']['hair_color']['source'], 'F1')
        self.assertEqual(child['shared_traits']['T1'], dict(value('龙耳'), source='F3'))
        self.assertEqual(result[0]['slots'][0]['replacement_form_id'], 'F3')
        self.assertEqual(result[0]['slots'][1], slots[0]['slots'][1])
        self.assertEqual(tree.dump(), data)
        self.assertEqual(slots, scenes('F2', 'F3'))

    def test_e04_branch_split(self):
        data = sample(True)
        data['forms']['F5']['shared_traits'] = {'T2': {'mode': 'na'}}
        tree = FormTree(data)
        slots = scenes('F2', 'F2', 'F3')
        plan = tree.preview_delete('F2', slots, assignments={('S', '0'): 'F3'})
        self.assertEqual(plan.pending, [('S', '1')])
        with self.assertRaises(ValueError):
            plan.apply(tree, slots)
        plan = tree.preview_delete('F2', slots, assignments={('S', '0'): 'F3', ('S', '1'): 'F6'})
        after, result = plan.apply(tree, slots)
        self.assertEqual([s.get('replacement_form_id') for s in result[0]['slots']], ['F3', 'F6', None])
        self.assertEqual(after.children('F1'), ('F3', 'F4'))
        for key in ('F1', 'F3', 'F4', 'F5', 'F6'):
            self.assertEqual(tree.card(key), after.card(key))
        horn3 = plan.transfers['F3']['traits']['T2']
        horn4 = plan.transfers['F4']['traits']['T2']
        self.assertNotEqual(horn3, horn4)
        self.assertEqual(after.resolve('F5')['shared_traits'][horn4]['mode'], 'na')
        edited = after.edit('F4', 'shared_traits', horn4, 'source', '白角')
        self.assertEqual(edited.resolve('F3')['shared_traits'][horn3]['value'], '黑色龙角')
        self.assertEqual(edited.card('F5')['traits'], ['龙耳'])
        self.assertEqual(edited.card('F4')['traits'], ['龙耳', '白角'])

    def test_e05_destinations(self):
        tree = FormTree(sample(True))
        self.assertEqual(tree.preview_delete('F5').default_target, 'F4')
        self.assertEqual(tree.preview_delete('F3').default_target, 'F4')
        self.assertEqual(tree.preview_delete('F6').default_target, 'F1')
        other = tree.add('双角', parent='F2', form_id='other')
        self.assertIsNone(other.preview_delete('F3').default_target)
        after, _ = other.preview_delete('F3').apply(other)
        self.assertNotIn('F3', after.dump()['forms'])
        self.assertEqual(other.preview_delete('F3', scenes('F3')).pending, [('S', '0')])
        after, _ = tree.preview_delete('F1').apply(tree)
        self.assertEqual(after.default, 'F2')
        self.assertEqual(after.children(None), ('F2', 'F6'))
        single = read_card('C1', {'name': '阿青', 'traits': ['a']})
        with self.assertRaises(ValueError):
            single.preview_delete(single.default)

    def test_e05_hidden_fallback_and_manual(self):
        tree = FormTree(sample(True))
        slots = scenes('F3', 'F1', 'F3')
        rows = slots[0]['slots']
        rows[0]['manual_form_id'] = 'F6'
        rows[1]['manual_form_id'] = 'F3'
        rows[2]['character_id'] = 'C2'
        plan = tree.preview_delete('F3', slots, assignments={('S', '0'): 'F5', ('S', '1'): 'F6'})
        after, result = plan.apply(tree, slots)
        final = result[0]['slots']
        self.assertEqual(final[0]['manual_form_id'], 'F6')
        self.assertEqual(final[0]['replacement_form_id'], 'F5')
        self.assertEqual(final[0]['analyzed_form_id'], 'F3')
        self.assertEqual(final[1]['manual_form_id'], 'F6')
        self.assertEqual(final[1]['analyzed_form_id'], 'F1')
        self.assertEqual(final[2], rows[2])
        self.assertEqual(after.preview_delete('F5', result).targets, {('S', '0'): 'F4'})

    def test_e05_subject_change_requires_explicit_choice(self):
        data = sample()
        data['forms']['F3']['subject_kind'] = 'group'
        tree = FormTree(data)
        slots = scenes('F3')
        plan = tree.preview_delete('F3', slots)
        self.assertEqual(plan.pending, [('S', '0')])
        plan.pending.clear()
        with self.assertRaises(ValueError):
            plan.apply(tree, slots)
        confirmed = tree.preview_delete('F3', slots, assignments={('S', '0'): 'F1'})
        self.assertEqual(confirmed.apply(tree, slots)[1][0]['slots'][0]['replacement_form_id'], 'F1')

    def test_stale_and_invalid_plan(self):
        tree = FormTree(sample())
        slots = scenes('F2')
        plan = tree.preview_delete('F2', slots)
        for key in ('missing', 'F2'):
            with self.assertRaises(ValueError):
                tree.preview_delete('F2', slots, assignments={('S', '0'): key})
        with self.assertRaises(ValueError):
            tree.preview_delete('F2', slots, assignments={('S', '8'): 'F1'})
        with self.assertRaises(ValueError):
            plan.apply(tree.rename('F2', 'changed'), slots)
        with self.assertRaises(ValueError):
            plan.apply(tree, scenes('F1'))
        self.assertEqual(tree.dump(), sample())
        self.assertEqual(slots, scenes('F2'))

    def test_name_conflict_is_atomic(self):
        tree = FormTree(sample()).add('异瞳半龙', parent='F1')
        before = tree.dump()
        with self.assertRaises(ValueError):
            tree.preview_delete('F2')
        self.assertEqual(tree.dump(), before)


class TreeWardrobeTests(unittest.TestCase):
    def test_resource_transfer_and_denials(self):
        data = sample(True)
        mid = data['forms']['F2']
        mid['original_clothes'] = [{'original_id': 'O2', 'group': 'G', 'anchor': 'c1p2'}]
        mid['wardrobe'].update(groups=[{'id': 'G', 'label': '铠甲', 'conflicts': ['top']}],
                               required_groups=['G'], items=[{'id': 'I3', 'group': 'G', 'prompt': '护具'}],
                               outfits=[{'id': 'B', 'item_ids': ['I2', 'I3']}])
        data['forms']['F3']['wardrobe'] = {'deny': [{'kind': 'source', 'id': 'F2'}],
                                           'items': [{'id': 'own', 'group': 'shoes', 'prompt': 'boots'}]}
        data['forms']['F5']['wardrobe'] = {'deny': [{'kind': 'item', 'id': 'I3'}]}
        tree = FormTree(data)
        slots = scenes('F2', 'F3', 'F4')
        slots[0]['slots'][0]['look'] = {'outfit_id': 'B', 'item_ids': ['I3', 'I2']}
        slots[0]['slots'][2]['look'] = {'item_ids': ['I3']}
        plan = tree.preview_delete('F2', slots, assignments={('S', '0'): 'F4'})
        after, result = plan.apply(tree, slots)
        arms = plan.transfers['F4']['resources']
        for child in ('F3', 'F4'):
            self.assertEqual(after.card(child)['original_clothes'][0]['original_id'], 'O2')
        self.assertNotEqual(arms['group'], plan.transfers['F3']['resources']['group'])
        self.assertEqual([i['id'] for i in after.card('F3')['wardrobe']['items']], ['I1', 'I2', 'own'])
        self.assertEqual(after.card('F4')['original_clothes'][0]['group'], arms['group']['G'])
        self.assertEqual(after.card('F4')['wardrobe']['required_groups'], [arms['group']['G']])
        self.assertEqual(after.card('F4')['wardrobe']['groups'][0]['conflicts'], ['top'])
        self.assertEqual([i['id'] for i in after.card('F5')['wardrobe']['items']], ['I1', 'I2'])
        self.assertEqual(result[0]['slots'][0]['look'],
                         {'outfit_id': arms['outfit']['B'], 'item_ids': [arms['item']['I3'], 'I2']})
        self.assertEqual(result[0]['slots'][2]['look']['item_ids'], [arms['item']['I3']])
        self.assertFalse(plan.invalid_looks)
        invalid = tree.preview_delete('F2', slots, assignments={('S', '0'): 'F6'})
        self.assertEqual(invalid.invalid_looks, [('S', '0')])
        self.assertEqual(invalid.preview()[1][0]['slots'][0]['invalidated_look'], slots[0]['slots'][0]['look'])

    def test_reject_bad_references(self):
        for closet in ({'deny': [{'kind': 'source', 'id': 'F6'}]},
                       {'items': [{'id': 'I1', 'group': 'top'}]},
                       {'items': [{'id': 'x', 'group': 'absent'}]},
                       {'outfits': [{'id': 'a', 'item_ids': ['absent']}]},
                       {'required_groups': ['absent']}):
            data = sample(True)
            data['forms']['F3']['wardrobe'] = closet
            with self.assertRaises(ValueError):
                FormTree(data)

    def test_outfit_rule_applies_only_here(self):
        data = sample()
        mid = data['forms']['F2']
        for kind, remaining in [('outfit', 2), ('outfit_items', 0), ('group', 1), ('source', 0)]:
            rid = {'source': 'F1', 'group': 'top'}.get(kind, 'A')
            mid['wardrobe']['deny'] = [{'kind': kind, 'id': rid}]
            tree = FormTree(data)
            self.assertEqual(len(tree.card('F2')['wardrobe']['items']), remaining)
            self.assertEqual(len(tree.card('F3')['wardrobe']['items']), 2)
            self.assertEqual(tree.wardrobe('F3')['enabled_by'], ['F1'])
