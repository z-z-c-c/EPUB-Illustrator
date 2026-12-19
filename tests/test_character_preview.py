import copy
import unittest
from unittest.mock import patch

import app
import providers
import wardrobe


class CharacterPreviewTests(unittest.TestCase):
    def setUp(self):
        self.closet = wardrobe.empty_closet()
        self.closet.update(items=[dict(id='a' * 32, group='top', prompt='green shirt'),
                                  dict(id='b' * 32, group='bottom', prompt='gray pants')],
                           outfits=[dict(id='c' * 32, name='Everyday', notes='',
                                         item_ids=['a' * 32, 'b' * 32])])
        self.body = dict(character='alice', appearance=dict(tag='#alice', traits=['silver hair']),
                         wardrobe=self.closet, seed=123, view='front', look=dict(outfit_id='c' * 32))
        self.card = dict(name='Alice', traits=['brown hair'])

    def candidate(self):
        return app.preview_candidate(app.DEFAULTS, self.card, self.body)

    def test_outfit_and_draft_appearance(self):
        original = copy.deepcopy(self.body)
        for view, direction in app.PREVIEW_VIEWS.items():
            self.body['view'] = view
            candidate = self.candidate()
            for text in ('#alice', 'silver hair', 'green shirt', 'gray pants', direction):
                self.assertIn(text, candidate['positive'])
            self.assertNotIn('brown hair', candidate['positive'])
            self.assertNotIn('Person 1', candidate['positive'])
            self.assertIn('exactly one person', candidate['positive'])
            self.assertIn('plain light background', candidate['positive'])
            self.assertEqual(candidate['seed'], 123)
        self.assertEqual(self.closet, original['wardrobe'])
        self.assertNotIn('override', self.card)

    def test_auto_outfit_without_wardrobe(self):
        self.body.pop('wardrobe')
        self.body['look'] = 'auto'
        self.card['wardrobe'] = self.closet
        original = copy.deepcopy(self.card)
        with self.assertRaises(ValueError):
            self.candidate()
        self.body['outfit'] = 'blue cotton jacket, black trousers, white shoes'
        for view in app.PREVIEW_VIEWS:
            self.body['view'] = view
            text = self.candidate()['positive']
            self.assertIn(self.body['outfit'], text)
            self.assertIn('silver hair', text)
            self.assertNotIn('green shirt', text)
        self.assertEqual(original, self.card)

    def test_preview_design_avoids_duplicates(self):
        def ask(system, payload, validate):
            self.assertEqual(payload['previous'], ['blue suit'])
            self.assertEqual(payload['appearance'], self.body['appearance'])
            for invalid in [None, {}, {'outfit': ' '}, {'outfit': 'Blue  Suit'}]:
                with self.assertRaises(ValueError):
                    validate(invalid)
            return validate({'outfit': ' red jacket, gray pants, black boots '})

        with patch.object(app.TextAPI, 'ask', side_effect=ask):
            result = app.wardrobe_import.design_preview_outfit(
                app.TextAPI(app.DEFAULTS, ''), 'Alice', self.body['appearance'], ['blue suit'])
        self.assertEqual(result['outfit'], 'red jacket, gray pants, black boots')

    def test_separates_and_invalid_options(self):
        self.body['look'] = [dict(id='a' * 32)]
        text = self.candidate()['positive']
        self.assertIn('green shirt', text)
        self.assertNotIn('gray pants', text)
        for field, value in [('view', 'unknown'), ('seed', -1), ('look', [dict(id='missing')])]:
            with patch.dict(self.body, {field: value}), self.assertRaises(ValueError):
                self.candidate()

    def test_temporary_workflow_only(self):
        workflow = {
            '1': dict(class_type='CLIPTextEncode', inputs=dict(text='')),
            '2': dict(class_type='CLIPTextEncode', inputs=dict(text='')),
            '3': dict(class_type='KSampler', inputs=dict(seed=1, positive=['1', 0], negative=['2', 0],
                                                       latent_image=['6', 0], cfg=1)),
            '6': dict(class_type='EmptyFlux2LatentImage', inputs=dict(width=1024, height=1024, batch_size=1)),
            '4': dict(class_type='SaveImage', inputs=dict(images=['5', 0], filename_prefix='original')),
        }
        api = providers.ComfyAPI(dict(comfy_url='http://127.0.0.1:8188', workflow=workflow))
        with patch.object(providers, 'request', return_value={'prompt_id': 'job'}) as send:
            api.submit(self.candidate(), 'preview', preview=True)
            graph = send.call_args.args[1]['prompt']
            self.assertEqual(graph['4'], dict(class_type='PreviewImage', inputs=dict(images=['5', 0])))
            self.assertEqual(graph['3']['inputs']['seed'], 123)
            self.assertEqual(graph['3']['inputs']['cfg'], 1)
            self.assertEqual(graph['6']['inputs'], dict(width=768, height=1152, batch_size=1))
            self.assertEqual(workflow['4']['class_type'], 'SaveImage')
            api.submit(self.candidate(), 'normal')
            self.assertEqual(send.call_args.args[1]['prompt']['4']['inputs']['filename_prefix'], 'normal')
            self.assertEqual(send.call_args.args[1]['prompt']['6']['inputs'], dict(width=1024, height=1024, batch_size=1))
            workflow['6']['inputs']['width'] = ['7', 0]
            api.submit(self.candidate(), 'preview', preview=True)
            self.assertEqual(send.call_args.args[1]['prompt']['6'], workflow['6'])
