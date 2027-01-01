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

    def test_one_armed_preview_preserves_traits_without_assuming_paired_limbs(self):
        for mode, trait, framing in [('english_only', 'only one arm', 'entire silhouette in frame'),
                                     ('prefer_zh', '仅有右臂', '全身轮廓完整入镜')]:
            self.body['appearance']['traits'] = [trait]
            for view in app.PREVIEW_VIEWS:
                with self.subTest(mode=mode, view=view):
                    self.body['view'] = view
                    settings = dict(app.DEFAULTS, prompt_language=mode, translate_features=False)
                    result = app.preview_candidate(settings, self.card, self.body)
                    self.assertIn(trait, result['positive'])
                    self.assertIn(framing, result['positive'])
                    self.assertNotRegex(result['positive'], r'\barms\b|both feet|双臂|双脚')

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

    def test_no_outfit_adds_literal_prompt_without_wardrobe(self):
        self.card['wardrobe'] = {**self.closet, 'enabled': True}
        self.body.pop('wardrobe')
        self.body['look'] = 'none'
        for view in app.PREVIEW_VIEWS:
            with self.subTest(view=view):
                self.body['view'] = view
                candidate = self.candidate()
                self.assertTrue(candidate['positive'].endswith('silver hair, no clothing'))
                self.assertNotIn('green shirt', candidate['positive'])
                self.assertNotIn('no clothing', candidate['negative'])

    def test_nonhuman_body_preview_uses_full_silhouette(self):
        self.body['appearance'].update(body_form='drifting cloud with horns', form_kind='nonhumanoid',
                                       clothing_policy='none')
        self.body['look'] = 'none'
        candidate = self.candidate()
        positive = candidate['positive']
        self.assertEqual(candidate['preview_size'], (1024, 1024))
        self.assertIn('view from the front', positive)
        self.assertLess(positive.index('drifting cloud with horns, silver hair, no clothing'),
                        positive.index('full silhouette in frame'))
        self.assertNotIn('reference object', positive)
        self.assertNotIn('both feet', positive)
        self.body['view'] = 'left'
        self.assertIn('view from the left', self.candidate()['positive'])
        self.body['body_preview'] = False
        standard = self.candidate()
        self.assertIn('entire silhouette in frame', standard['positive'])
        self.assertNotIn('preview_size', standard)

    def test_group_preview_uses_the_unsaved_subject_kind(self):
        self.body.update(subject_kind='group', view='back', look='none')
        result = self.candidate()
        self.assertIn('view from behind, whole group together in frame', result['positive'])
        self.assertIn('group, #alice, silver hair', result['positive'])
        self.assertNotIn('exactly one person', result['positive'])
        self.assertNotIn('multiple people', result['negative'])
        self.assertNotIn('subject_kind', self.card)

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

    def test_preview_design_lets_a_group_keep_a_uniform(self):
        previous = ['深蓝制服外套']
        with patch.object(app.TextAPI, 'ask') as ask:
            def return_uniform(system, payload, validate):
                self.assertEqual(payload['subject_kind'], 'group')
                self.assertIn('自行判断成员各自穿衣还是统一着装', system)
                self.assertNotIn('只给一套确定的穿搭', system)
                return validate({'outfit': previous[0]})

            ask.side_effect = return_uniform
            result = app.wardrobe_import.design_preview_outfit(
                app.TextAPI(app.DEFAULTS, ''), '宫廷卫队', self.body['appearance'], previous, subject_kind='group')
        self.assertEqual(result, {'outfit': previous[0]})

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
            self.body['body_preview'] = True
            api.submit(self.candidate(), 'preview-body', preview=True)
            graph = send.call_args.args[1]['prompt']
            self.assertEqual(graph['6']['inputs'], dict(width=1024, height=1024, batch_size=1))
            self.body['body_preview'] = False
            api.submit(self.candidate(), 'normal')
            self.assertEqual(send.call_args.args[1]['prompt']['4']['inputs']['filename_prefix'], 'normal')
            self.assertEqual(send.call_args.args[1]['prompt']['6']['inputs'], dict(width=1024, height=1024, batch_size=1))
            workflow['6']['inputs']['width'] = ['7', 0]
            api.submit(self.candidate(), 'preview', preview=True)
            self.assertEqual(send.call_args.args[1]['prompt']['6'], workflow['6'])
