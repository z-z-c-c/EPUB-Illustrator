from copy import deepcopy
import unittest

import app
import planner
import tree_cards
import tree_editor


def example():
    forms = {
        'F1': dict(name='人形', ref='human', parent_id=None, evidence=[],
                   fields={'hair_color': dict(mode='set', value='black hair')},
                   shared_traits={'T': dict(mode='set', value='pointed ears')}),
        'F2': dict(name='半龙形态', ref='dragon', parent_id='F1', evidence=[],
                   fields={'eye_color': dict(mode='set', value='golden eyes')},
                   intervals=[{'from': 'c1p1', 'through': 'c1p3', 'interval_id': 'R1'},
                              {'from': 'c1p5', 'through': 'c1p6', 'interval_id': 'R2'}]),
        'F3': dict(name='异色瞳', ref='eyes', parent_id='F2', evidence=[],
                   private_traits=[dict(id='P', text='scar on cheek')]),
    }
    data = dict(character_id='C', name='林岚', default_form_id='F1', revision=0, forms=forms)
    card = dict(name='林岚', form_tree=data, initial_form_tree=deepcopy(data),
                initial_form_bindings={'S': {'C': 'F2', 'C @2': 'F3'}})
    tree_cards.project(card)
    scene = dict(id='S', cast=['C'], cast_counts={'C': 2}, cast_versions={'C': 'dragon', 'C @2': 'eyes'},
                 title='林间相遇', anchor='c1p1', chapter=0, active=True, candidates=[dict(status='done')])
    return dict(id='test', cards={'C': card}, scenes=[scene])


class TreeEditorTests(unittest.TestCase):
    def setUp(self):
        self.state = example()
        self.view = tree_editor.describe(self.state, 'C')

    def send(self, action, fid='F2', **args):
        result = tree_editor.request(self.state, dict(character='C', stamp=self.view['stamp'],
                                     draft=self.view['draft'], op=dict(action=action, id=fid, **args)))
        if not args.get('preview'):
            self.view = result
        return result

    def save(self):
        changes = {k: self.view[k] for k in ('stamp', 'draft')}
        return app.Handler.edit_cards(None, self.state, {'C': changes})

    def test_clothing_policy_is_local(self):
        field = 'clothing_policy'
        self.send('policy', 'F1', field=field, value='grounded')
        self.assertEqual(self.view['tree']['forms']['F2']['resolved'][field], 'auto')
        self.send('policy', 'F2', field=field, value='grounded')
        self.send('policy', 'F1', field=field, value='auto')
        self.assertEqual(self.view['tree']['forms']['F2']['resolved'][field], 'grounded')
        self.assertEqual(self.view['tree']['forms']['F3']['resolved'][field], 'auto')
        with self.assertRaises(ValueError):
            self.send('closet_setting', field=field, value='inherit')

    def test_source_and_impact(self):
        self.assertEqual(self.view['tree']['forms']['F1']['impact']['fields']['hair_color'], [3, 1, 1])
        self.send('edit', 'F3', section='fields', trait='hair_color', mode='source', value='red hair')
        preview = self.send('restore', preview=True)
        self.assertEqual({r['slot'] for r in preview['rows']}, {'C', 'C @2'})
        self.assertEqual(self.state['cards']['C']['form_tree']['revision'], 0)
        self.assertEqual(self.save(), {'C'})
        card = self.state['cards']['C']
        self.assertEqual(planner.card_for_version(card, 'dragon')['override']['colors']['hair_color'], 'red hair')
        self.assertEqual(card['initial_form_tree']['forms']['F1']['fields']['hair_color']['value'], 'black hair')

    def test_allowed_nodes_and_permissions(self):
        self.send('add', None, name='独立形态')
        child = self.send('add', 'F3', name='幼年')['focus']
        clone = self.send('copy', child, name='独立副本')['focus']
        self.assertIsNone(self.view['tree']['forms'][clone]['parent_id'])
        for action in ('reparent', 'borrow', 'insert'):
            with self.assertRaises(ValueError):
                self.send(action)
        with self.assertRaises(ValueError):
            self.send('add', None, name='借身', body_reference={})
        with self.assertRaises(ValueError):
            app.Handler.edit_cards(None, self.state, {'C': {'form_groups': {}}})
        self.save()
        self.assertEqual(len(self.state['cards']['C']['appearance_versions']), 5)

    def test_preview_delete_undo_and_stale(self):
        original = deepcopy(self.state)
        plan = self.send('delete', preview=True)
        self.assertEqual(plan['rows'][0]['target'], 'F3')
        self.assertEqual(self.state, original)
        self.assertEqual(self.send('delete')['undo'], 1)
        self.assertEqual(self.view['positions'][0]['form'], 'F3')
        self.assertEqual(self.send('undo')['undo'], 0)
        self.assertEqual(self.view['positions'][0]['form'], 'F2')
        self.state['scenes'][0]['cast_versions']['C'] = ''
        with self.assertRaises(ValueError):
            self.send('delete')

    def test_assignment_groups_and_default_deletion(self):
        self.state['scenes'] = [dict(deepcopy(self.state['scenes'][0]), id=str(i), anchor='c1p' + str(i))
                                for i in (1, 2, 3, 5, 6, 9)]
        self.view = tree_editor.describe(self.state, 'C')
        self.send('add', name='另一分支')
        plan = self.send('delete', preview=True)
        self.assertEqual(len(plan['rows']), 6)
        self.assertTrue(all('interval' not in r and 'interval_label' not in r for r in plan['rows']))
        with self.assertRaises(ValueError):
            self.send('delete')
        self.send('delete', assignments=[[r['scene'], r['slot'], 'F1'] for r in plan['rows']])
        self.save()
        for scene in self.state['scenes']:
            self.assertEqual(scene['cast_versions'], {'C': '', 'C @2': 'eyes'})
        self.view = tree_editor.describe(self.state, 'C')
        self.send('delete', 'F1', assignments=[[r['scene'], 'C', 'F3'] for r in plan['rows']])
        self.save()
        card = self.state['cards']['C']
        self.assertEqual(card['form_tree']['default_form_id'], 'F3')
        self.assertEqual(self.state['scenes'][0]['cast_versions']['C @2'], '')

    def test_closet_deletion_rebinds_manual_look_and_undo(self):
        card = self.state['cards']['C']
        item = dict(id='I', group='G', prompt='blue dress')
        card['form_tree']['forms']['F2']['wardrobe'] = dict(
            enabled_here=True, groups=[dict(id='G', label='裙装')], items=[item])
        tree_cards.project(card)
        scene = self.state['scenes'][0]
        scene['looks'] = {'C': dict(mode='manual', items=[item])}
        scene['manual_wardrobe_adjustments'] = {'C': {'I': 'hidden'}}
        self.view = tree_editor.describe(self.state, 'C')
        self.send('delete')
        self.send('undo')
        self.assertFalse(self.save())
        self.send('delete')
        self.save()
        transferred = scene['looks']['C']['items'][0]
        self.assertNotEqual(transferred['group'], 'G')
        self.assertIn(transferred['id'], scene['manual_wardrobe_adjustments']['C'])
        self.assertEqual(scene['cast_versions']['C'], 'eyes')

    def test_restore_and_two_undos(self):
        for name in ['一', '二', '三']:
            self.send('rename', name=name)
        self.send('undo')
        self.send('undo')
        self.assertEqual(self.view['tree']['forms']['F2']['name'], '一')
        with self.assertRaises(ValueError):
            self.send('undo')
        self.send('assign', 'F1', scene='S', slot='C')
        self.assertTrue(self.send('restore', preview=True)['notes'])
        self.send('restore')
        self.assertEqual(self.view['positions'][0]['form'], 'F2')
        self.send('undo')
        self.assertEqual(self.view['positions'][0]['form'], 'F1')
        self.save()
        self.state['scenes'].append(dict(deepcopy(self.state['scenes'][0]), id='supplement'))
        self.view = tree_editor.describe(self.state, 'C')
        self.send('restore')
        self.save()
        self.assertEqual(len(self.state['scenes']), 2)
        self.assertEqual(self.state['scenes'][0]['candidates'], [dict(status='done')])
        self.assertEqual(self.state['scenes'][0]['cast_versions']['C'], 'dragon')
