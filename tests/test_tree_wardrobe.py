from copy import deepcopy
from unittest import TestCase
from uuid import uuid4

import form_wardrobe
import planner
import tree_cards
import tree_editor
import wardrobe
import wardrobe_import
from form_tree import FormTree
from test_tree_editor import example


def piece(group, prompt):
    return dict(id=uuid4().hex, group=group, prompt=prompt, source='user')


def outfit(name, *items):
    return dict(id=uuid4().hex, name=name, notes='', item_ids=[i['id'] for i in items])


def sample():
    data = example()['cards']['C']['form_tree']
    shirt, pants, skirt = piece('top', '白衬衫'), piece('bottom', '黑裤'), piece('bottom', '蓝裙')
    formal, casual = outfit('正装', shirt, pants), outfit('便装', shirt, skirt)
    data['forms']['F1']['wardrobe'] = dict(enabled_here=True, items=[shirt, pants, skirt],
                                         outfits=[formal, casual], required_groups=['top'], mode='ai_auto')
    group = dict(id='custom-' + uuid4().hex, label='护具', conflicts=['one_piece'])
    armor = piece(group['id'], '护肩')
    data['forms']['F2']['wardrobe'] = dict(groups=[group], items=[armor], outfits=[outfit('轻甲', armor, pants)])
    data['forms']['F1']['original_clothes'] = [dict(shirt, original_id=shirt['id'], anchor='c1p1')]
    return data


class TreeWardrobeIntegrationTests(TestCase):
    def setUp(self):
        self.data = sample()
        self.tree = FormTree(self.data)
        self.shirt, self.pants, self.skirt = self.closet('F1')['items']
        self.formal, self.casual = self.closet('F1')['outfits']

    def closet(self, fid='F2'):
        return self.tree.wardrobe(fid)['closet']

    def edit(self, action, fid='F2', **op):
        self.tree = form_wardrobe.edit(self.tree, dict(action=action, id=fid, **op))

    def deny(self, field, target, value=True, fid='F2'):
        self.edit('deny', fid, field=field, trait=target, value=value)

    def test_w01_all_local_vetoes(self):
        original = self.closet('F3')
        for field, target, items, outfits in [
            ('source', 'F1', 1, 0), ('item', self.shirt['id'], 3, 1),
            ('outfit', self.formal['id'], 4, 2), ('outfit_items', self.formal['id'], 2, 0),
        ]:
            self.deny(field, target)
            self.assertEqual((len(self.closet()['items']), len(self.closet()['outfits'])), (items, outfits))
            self.assertEqual(self.closet('F3'), original)
            self.deny(field, target, False)
        group = original['groups'][0]['id']
        self.deny('group', group, fid='F3')
        self.assertEqual(self.closet('F3')['groups'], [])
        self.assertEqual(len(self.closet('F3')['outfits']), 2)
        self.assertEqual(len(self.closet()['items']), 4)

    def test_w02_dynamic_members_and_hidden_edit(self):
        self.deny('outfit_items', self.formal['id'])
        draft = self.closet()
        draft['items'][0]['prompt'] = '深蓝裙'
        self.edit('wardrobe', value=draft)
        self.assertEqual(len(self.closet('F1')['items']), 3)
        root = self.closet('F1')
        root['outfits'][0]['item_ids'] = [self.pants['id']]
        self.edit('wardrobe', 'F1', value=root)
        self.assertEqual([o['name'] for o in self.closet()['outfits']], ['便装'])
        self.deny('outfit_items', self.formal['id'], False)
        self.assertEqual(len(self.closet()['outfits']), 3)

    def test_w03_global_edit_and_delete_dependencies(self):
        draft = self.closet('F3')
        draft['items'][0]['prompt'] = '蓝衬衫'
        self.edit('wardrobe', 'F3', value=draft)
        self.assertEqual(self.closet('F1')['items'][0]['prompt'], '蓝衬衫')
        self.deny('item', self.pants['id'])
        self.edit('delete_resource', 'F3', field='item', trait=self.pants['id'])
        self.assertEqual(self.tree.dump()['forms']['F2']['wardrobe']['deny'], [])
        self.assertEqual([o['name'] for o in self.closet()['outfits']], ['便装'])
        self.assertEqual(len(self.closet('F1')['items']), 2)

    def test_activation_veto_is_local_and_skips_originals(self):
        for fid in ('F2', 'F3'):
            self.data['forms'][fid]['original_clothes'] = [
                dict(piece('top', fid), original_id=uuid4().hex, anchor='c1p1')]
        self.tree = FormTree(self.data)
        self.edit('closet_setting', field='activation', value='deny')
        self.assertFalse(self.closet()['enabled'])
        self.assertEqual(self.tree.wardrobe('F2')['enabled_by'], [])
        self.assertEqual(self.tree.wardrobe('F3')['enabled_by'], ['F1'])
        self.edit('collect')
        self.assertEqual([i['prompt'] for i in self.closet()['items']][-1], '护肩')
        self.assertEqual(self.closet('F3')['items'][-1]['prompt'], 'F3')
        self.edit('closet_setting', 'F1', field='activation', value='inherit')
        self.assertFalse(self.closet('F3')['enabled'])
        self.edit('closet_setting', field='activation', value='on')
        self.assertTrue(self.closet()['enabled'])
        self.assertTrue(self.closet('F3')['enabled'])
        self.edit('closet_setting', field='activation', value='inherit')
        self.assertFalse(self.closet()['enabled'])
        self.edit('closet_setting', 'F1', field='activation', value='on')
        self.assertTrue(self.closet()['enabled'])

    def test_delete_active_root_preserves_veto_and_descendant_activation(self):
        self.edit('closet_setting', field='activation', value='deny')
        self.tree = self.tree.preview_delete('F1').apply(self.tree)[0]
        self.assertFalse(self.closet()['enabled'])
        self.assertTrue(self.closet('F3')['enabled'])

    def test_clear_visible_pieces_removes_dependencies_but_keeps_hidden_items(self):
        self.deny('item', self.shirt['id'])
        draft = self.closet()
        draft.update(items=[], outfits=[])
        self.edit('wardrobe', value=draft)
        self.assertEqual(self.closet()['items'], [])
        self.assertEqual(self.closet('F1')['items'], [self.shirt])
        self.assertEqual(self.closet('F3')['items'], [self.shirt])
        self.assertEqual(self.closet('F1')['outfits'], [])
        self.assertEqual(len(self.closet()['groups']), 1)
        self.assertTrue(self.tree.dump()['forms']['F1']['original_clothes'])

    def test_w04_independent_settings(self):
        self.edit('closet_setting', 'F3', field='enabled_here', value=True)
        self.edit('closet_setting', 'F1', field='enabled_here', value=False)
        self.assertFalse(self.closet()['enabled'])
        self.assertTrue(self.closet('F3')['enabled'])
        draft = self.closet()
        draft.update(mode='random', required_groups=['bottom'])
        self.edit('wardrobe', value=draft)
        self.assertEqual(self.closet('F2')['mode'], 'random')
        with self.assertRaises(ValueError):
            self.edit('closet_setting', field='mode', value='inherit')
        self.assertEqual(self.closet('F3')['mode'], 'ai_auto')
        self.assertEqual(self.closet('F3')['required_groups'], ['bottom'])
        self.assertEqual(self.closet('F1')['required_groups'], ['top'])

    def test_w05_w06_restoration_is_idempotent(self):
        self.deny('item', self.shirt['id'])
        root = self.closet('F1')
        root['items'][0]['prompt'] = '蓝衬衫'
        self.edit('wardrobe', 'F1', value=root)
        self.edit('collect', 'F3')
        self.assertEqual(self.closet('F1')['items'][0]['prompt'], '白衬衫')
        self.assertEqual(self.closet('F1')['outfits'][0], self.formal)
        self.assertNotIn(self.shirt['id'], [i['id'] for i in self.closet()['items']])
        before = self.tree
        self.edit('collect')
        self.assertIs(before, self.tree)
        self.edit('delete_resource', 'F1', field='item', trait=self.shirt['id'])
        self.edit('collect')
        self.assertEqual(self.closet('F1')['items'][-1]['prompt'], '白衬衫')
        self.tree = self.tree.preview_delete('F1').apply(self.tree)[0]
        self.edit('collect')
        self.assertEqual(len(self.closet()['items']), 4)

    def test_collect_only_into_enabled_owners(self):
        forms = self.data['forms']
        forms['F1']['wardrobe']['enabled_here'] = False
        forms['F1']['wardrobe']['items'][0]['prompt'] = '蓝衬衫'
        for fid in ('F2', 'F3'):
            forms[fid]['original_clothes'] = [dict(piece('top', fid), original_id=uuid4().hex, anchor='c1p1')]
        self.tree = FormTree(self.data)
        before = self.tree
        self.edit('collect')
        self.assertIs(self.tree, before)

        self.edit('closet_setting', 'F2', field='enabled_here', value=True)
        root = self.tree.dump()['forms']['F1']
        self.edit('collect', 'F1')
        updated = self.tree.dump()['forms']
        self.assertEqual(updated['F1'], root)
        for fid in ('F2', 'F3'):
            self.assertEqual(updated[fid]['wardrobe']['items'][-1]['prompt'], fid)
        self.edit('closet_setting', 'F1', field='enabled_here', value=True)
        self.edit('collect')
        self.assertEqual(self.closet('F1')['items'][0]['prompt'], '白衬衫')

    def test_w07_deleted_leaf_original_stays_out(self):
        self.data['forms']['F3']['original_clothes'] = [dict(piece('top', '外套'),
                                                            original_id=uuid4().hex, anchor='c1p3')]
        self.tree = FormTree(self.data)
        self.tree = self.tree.preview_delete('F3').apply(self.tree)[0]
        self.edit('collect')
        self.assertNotIn('外套', [i['prompt'] for i in self.closet()['items']])

    def test_w08_full_pipeline(self):
        rows = [dict(group='custom', group_label=f'配饰{i % 30}', prompt=f'配饰编号{i}', form_id='F1')
                for i in range(135)]
        self.data['forms']['F1']['original_clothes'] = wardrobe.original_items(rows, 'c1p1')
        self.tree = FormTree(self.data).add('独立', form_id='F4')
        self.edit('collect')
        self.edit('copy_closet', 'F4', value='F1')
        draft = self.closet('F4')
        self.assertEqual((len(draft['groups']), len(draft['items'])), (30, 138))
        imported = wardrobe_import.preview('[散装]\n鞋子 = 白靴', draft, [], {})['wardrobe']
        self.edit('wardrobe', 'F4', value=imported)
        saved = self.closet('F4')
        _, pieces, outfits = planner.wardrobe_options(saved)
        self.assertEqual((len(pieces), len(outfits)), (139, 2))
        chosen = [dict(id=i['id']) for i in saved['items'][3:33]]
        looks = wardrobe.manual_looks({'cast': ['C']}, {'C': {'wardrobe': saved}}, {'C': chosen})
        self.assertEqual(len(looks['C']['items']), 30)

    def test_clear_local_preserves_ancestors_groups_and_unrelated_descendant_items(self):
        forms = self.data['forms']
        armor = forms['F2']['wardrobe']['items'][0]
        boots = piece('shoes', '黑靴')
        forms['F3']['wardrobe'] = dict(items=[boots], outfits=[
            outfit('重甲', armor, boots), outfit('出行', self.shirt, boots)])
        self.tree = FormTree(self.data)
        root = self.closet('F1')
        groups = self.closet()['groups']
        self.deny('item', self.pants['id'])
        self.edit('clear_local')
        self.assertEqual(self.closet('F1'), root)
        self.assertEqual(self.closet()['groups'], groups)
        self.assertEqual(self.closet()['items'], [self.shirt, self.skirt])
        self.assertEqual(self.closet('F3')['items'], root['items'] + [boots])
        self.assertEqual([o['name'] for o in self.closet('F3')['outfits']], ['正装', '便装', '出行'])
        before = self.tree
        self.edit('clear_local')
        self.assertIs(self.tree, before)

    def test_clear_local_preview_and_undo(self):
        state = example()
        card = state['cards']['C']
        card['form_tree'] = self.data
        tree_cards.project(card)
        body = dict(character='C', stamp=tree_editor.describe(state, 'C')['stamp'])
        op = dict(action='clear_local', id='F2')
        plan = tree_editor.request(state, dict(body, op=dict(op, preview=True)))
        self.assertTrue(plan['changed'])
        self.assertEqual(set(plan['affected']), {'半龙形态', '异色瞳'})
        view = tree_editor.request(state, dict(body, op=op))
        self.assertEqual(view['tree']['forms']['F2']['effective_wardrobe']['items'], self.closet('F1')['items'])
        undo = tree_editor.request(state, dict(body, draft=view['draft'], op=dict(action='undo')))
        self.assertEqual(undo['tree']['forms']['F2']['effective_wardrobe'], self.closet())

    def test_preview_undo_commit(self):
        state = example()
        card = state['cards']['C']
        card['form_tree'] = self.data
        tree_cards.project(card)
        state['scenes'][0]['looks'] = {'C': dict(mode='manual', items=[self.shirt])}
        old = deepcopy(state)
        view = tree_editor.describe(state, 'C')
        op = dict(action='deny', id='F2', field='item', trait=self.shirt['id'], value=True)
        body = dict(character='C', stamp=view['stamp'])
        plan = tree_editor.request(state, dict(body, op=dict(op, preview=True)))
        self.assertEqual((len(plan['invalid']), len(plan['outfits'])), (1, 2))
        self.assertEqual(state, old)
        view = tree_editor.request(state, dict(body, op=op))
        self.assertEqual(view['undo'], 1)
        undo = tree_editor.request(state, dict(body, draft=view['draft'], op=dict(action='undo')))
        self.assertEqual(len(undo['tree']['forms']['F2']['effective_wardrobe']['items']), 4)
        view = tree_editor.request(state, dict(body, op=op))
        tree_editor.commit(state, 'C', dict(stamp=view['stamp'], draft=view['draft']))
        self.assertNotIn('C', state['scenes'][0]['looks'])
        projected = planner.card_for_version(state['cards']['C'], 'dragon')
        self.assertEqual(projected['wardrobe'], view['tree']['forms']['F2']['effective_wardrobe'])

    def test_new_piece_in_inherited_outfit_follows_owner(self):
        draft = self.closet()
        boots = piece('shoes', '黑靴')
        draft['items'].append(boots)
        draft['outfits'][0]['item_ids'].append(boots['id'])
        self.edit('wardrobe', value=draft)
        self.assertIn(boots, self.closet('F1')['items'])
        draft = self.closet()
        draft['outfits'][0]['item_ids'].append(next(i['id'] for i in draft['items'] if i['prompt'] == '护肩'))
        with self.assertRaisesRegex(ValueError, '不能引用后代'):
            self.edit('wardrobe', value=draft)

    def test_copy_upwards_leaves_descendant_editable(self):
        draft = self.closet()
        draft['items'].append(piece('shoes', '黑靴'))
        self.edit('wardrobe', value=draft)
        self.edit('copy_closet', 'F1', value='F2')
        before = self.tree
        self.edit('copy_closet', 'F1', value='F2')
        self.assertIs(self.tree, before)
        draft = self.closet()
        self.assertEqual(len(draft['groups']), 2)
        self.assertEqual(sum(i['prompt'] == '黑靴' for i in draft['items']), 2)
        wardrobe.clean(draft, [])
        independent = self.tree.copy_root('F2', '副本', form_id='F4')
        wardrobe.clean(independent.card('F4')['wardrobe'], [])
        draft['mode'] = 'random'
        self.edit('wardrobe', value=draft)
        self.assertEqual(self.closet('F2')['mode'], 'random')
        self.assertEqual(self.closet('F3')['mode'], 'ai_auto')

    def test_context_error_reports_overflow(self):
        from unittest.mock import patch
        from providers import ProviderError, TextAPI
        api = TextAPI({'api_url': 'http://localhost:1234', 'api_model': 'test'}, '')
        with patch('providers.request', side_effect=ProviderError('context_length_exceeded', 400)) as send:
            with self.assertRaisesRegex(ProviderError, '超过模型上下文上限'):
                wardrobe_import.generate(api, '林岚', {}, self.closet(), [], '')
            self.assertEqual(send.call_count, 1)
            self.assertIn('白衬衫', send.call_args.args[1]['messages'][1]['content'])
