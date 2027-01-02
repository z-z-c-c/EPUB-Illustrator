import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app
import planner
import prompt_language as lang
import wardrobe
import wardrobe_import
from test_scene_quotas import Model
from test_tree_scenes import fixture


class LanguageTests(unittest.TestCase):
    def setUp(self):
        self.settings = dict(app.DEFAULTS, api_model='test')
        self.card = dict(name='A', traits=['银发'], language_pairs=lang.generated({'银发': 'silver hair'}))
        self.body = dict(character='a', appearance=dict(tag='#tag', traits=['银发', '蓝眼睛']),
                         look='auto', outfit='蓝外套', seed=1, view='front')
        self.scene = dict(id='s', cast=['a'], positive='room', negative='blur', candidates=[],
                          active=True, selected='', skipped=False, chapter=0, anchor='c1p1', title='', summary='')
        self.state = dict(settings=self.settings, cards={'a': self.card}, scenes=[self.scene])
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def test_setup_validation_and_lock(self):
        settings = app.clean_settings(dict(api_model='test'))
        self.assertTrue(lang.bilingual(settings))
        self.assertEqual(settings['prompt_language'], 'prefer_en')
        self.assertTrue(app.reusable_settings(settings)['translate_features'])
        zh = app.clean_settings(dict(api_model='test', prompt_language='prefer_zh'))
        self.assertFalse(zh['translate_features'])
        self.assertEqual(zh['positive_prefix'], lang.ZH_PREFIX)
        for invalid in [dict(prompt_language='automatic'), dict(translate_features=1)]:
            with self.assertRaises(ValueError):
                app.clean_settings({**settings, **invalid})
        for change in [dict(prompt_language='english_only'), dict(translate_features=False)]:
            with self.assertRaises(ValueError):
                app.apply_prompt_settings(self.state, change)
        self.assertEqual(self.settings, settings)

    def test_old_project_never_opts_into_translation(self):
        self.state['status'] = 'ready'
        for field in ('prompt_language', 'translate_features'):
            del self.settings[field]
        app.save(self.folder, self.state)
        self.assertFalse(app.read(self.folder)['settings']['translate_features'])

    def test_default_and_custom_groups(self):
        for gid, en in lang.GROUP_EN.items():
            phrase = lang.absence(gid, '组', self.settings, str)
            self.assertEqual(phrase, '' if gid == 'hairstyle' else 'not wearing ' + en)
        for mode in lang.MODES:
            settings = dict(self.settings, prompt_language=mode, translate_features=False)
            self.assertEqual(lang.absence('x', '手套', settings, str),
                             '不穿手套' if mode == 'prefer_zh' else 'not wearing 手套')
        self.card['wardrobe'] = dict(groups=[dict(id='x', label='手套', conflicts=[])])
        self.card['language_pairs'].update(lang.generated({'手套': 'gloves'}))
        self.scene.update(looks={'a': dict(items=[dict(id='i', group='x', prompt='白手套')])},
                          wardrobe_adjustments={'a': {'i': {'state': 'not_worn'}}})
        app.enqueue(self.state, self.scene, 1)
        candidate = self.scene['candidates'][0]
        self.assertIn('not wearing gloves', candidate['positive'])
        self.card['language_pairs']['手套']['en'] = 'changed'
        self.assertIn(dict(zh='手套', en='gloves'), candidate['language_pairs']['a'])

    def test_all_preview_modes(self):
        for mode, enabled in [('prefer_zh', False), ('prefer_en', False), ('prefer_en', True),
                              ('english_only', False), ('english_only', True)]:
            settings = dict(self.settings, prompt_language=mode, translate_features=enabled, positive_prefix='')
            translate = Mock(return_value=lang.generated({'蓝眼睛': 'blue eyes', '蓝外套': 'blue coat'}))
            card = copy.deepcopy(self.card)
            preview = app.preview_candidate(settings, card, self.body, translate=translate)
            strict = enabled and mode == 'english_only'
            self.assertEqual(translate.call_count, int(strict))
            self.assertIn('silver hair' if enabled else '银发', preview['positive'])
            self.assertIn('blue eyes, blue coat' if strict else '蓝眼睛, 蓝外套', preview['positive'])
            self.assertIn('正面' if mode == 'prefer_zh' else 'front view', preview['positive'])
            self.assertIn('#tag', preview['positive'])
            app.preview_candidate(settings, card, dict(self.body, view='left'), translate=translate)
            self.assertEqual(translate.call_count, int(strict))

    def test_auto_outfit_translates_in_one_call(self):
        api = Model(dict(outfit='蓝外套', outfit_en='blue coat',
                         translations={'t0': dict(zh='蓝眼睛', en='blue eyes')}))
        result = wardrobe_import.design_preview_outfit(api, 'A', self.body['appearance'], [],
                                                      settings=self.settings, pairs=self.card['language_pairs'])
        self.assertEqual(len(api.requests), 1)
        self.assertEqual(api.requests[0][1]['translate'], {'t0': dict(text='蓝眼睛', kind='trait')})
        self.card['language_pairs'].update(result['language_pairs'])
        preview = app.preview_candidate(self.settings, self.card, self.body)
        self.assertIn('silver hair, blue eyes, blue coat', preview['positive'])
        self.assertEqual(result['outfit'], '蓝外套')

    def test_generated_dual_wardrobe(self):
        api = Model(dict(text='[新组]\n手套\n[散装]\n手套 = 白手套', translations={'手套': 'gloves', '白手套': 'white gloves'}))
        result = wardrobe_import.generate(api, 'A', self.body['appearance'], wardrobe.empty_closet(), [], '',
                                          settings=self.settings)
        self.assertEqual(result['language_pairs']['手套']['en'], 'gloves')
        self.assertEqual(result['preview']['items'][0]['prompt'], '白手套')

    def test_batch_and_resume_after_failure(self):
        self.settings['card_concurrency'] = 1
        self.card['traits'] = ['银发', 'blue eyes', 'blue eyes', *[f'特征{i}' for i in range(48)]]
        self.scene['enqueue_after_translation'] = 1
        calls = []

        def translate(api, batch, settings, name):
            calls.append(batch)
            if len(calls) == 2:
                raise ValueError('interrupted')
            return {source: dict(zh='中文', en='translated') for source in batch}

        with patch.object(lang, 'translate', side_effect=translate):
            with self.assertRaises(ValueError):
                app.translate_for_render(self.folder, self.state, None, None)
            saved = app.read(self.folder)
            self.assertFalse(saved['scenes'][0]['candidates'])
            app.translate_for_render(self.folder, saved, None, None)
            app.translate_for_render(self.folder, saved, None, None)
        self.assertEqual([len(batch) for batch in calls], [48, 1, 1])
        self.assertNotIn('银发', calls[0])
        self.assertIn('blue eyes', calls[0])
        self.assertEqual(calls[1], calls[2])
        candidate, = saved['scenes'][0]['candidates']
        self.assertNotIn('特征', candidate['positive'])
        self.assertIn('translated', candidate['positive'])

    def test_form_tree_uses_translation_once_per_shared_phrase(self):
        state = fixture()
        state['settings'] = self.settings
        seen = []

        def translate(api, values, settings, name):
            seen.extend(values)
            return {s: dict(zh='示例', en='test') for s in values}

        with patch.object(lang, 'translate', side_effect=translate):
            app.translate_for_render(self.folder, state, None, None)
            app.enqueue(state, state['scenes'][0], 1)
        self.assertEqual(seen.count('black hair'), 1)
        self.assertIn('test', state['scenes'][0]['candidates'][-1]['positive'])

    def test_protected_values_and_bad_responses(self):
        self.settings['protected_terms'] = 'my_trigger'
        source = '(银发:1.2) <lora:abc:1> $' + '{var} my_trigger BREAK'
        data, validate = lang.translation_request({source: 'trait'}, self.settings)
        masked = data['translate']['t0']['text']
        self.assertIn('my_trigger', masked)  # Legacy keyword settings are ignored.
        self.assertNotIn('<lora:', masked)
        self.assertNotIn(':1.2', masked)
        self.assertNotIn('${var}', masked)
        self.assertNotIn('BREAK', masked)
        result = validate(dict(translations={'t0': dict(zh=masked, en=masked.replace('银发', 'silver hair'))}))
        self.assertEqual(result[source]['en'], source.replace('银发', 'silver hair'))
        for bad in [{}, {'t0': dict(zh=masked, en=masked)}, {'t0': dict(zh=masked, en='silver hair')}]:
            with self.assertRaises(ValueError):
                validate(dict(translations=bad))

    def test_visible_lettering_in_english_translations(self):
        source = '刻有“接引”的金色令牌'
        strict = dict(self.settings, prompt_language='english_only')
        for text in ['gold token engraved "接引"', 'gold token with 接引 characters', 'gold token marked 「接引」']:
            for settings in (self.settings, strict):
                _, validate = lang.translation_request({source: 'item'}, settings)
                response = dict(translations={'t0': dict(zh=source, en=text)})
                if settings is strict:
                    with self.assertRaises(ValueError):
                        validate(response)
                else:
                    self.assertEqual(validate(response)[source]['en'], text)
        for invalid in ['金色令牌', 'gold 令牌 engraved "接引"', '"金色令牌"']:
            with self.assertRaises(ValueError):
                lang.generated({source: invalid}, settings=self.settings)

    def test_scene_lettering_modes_and_citations(self):
        book = dict(chapters=[dict(title='书', paragraphs=[dict(id='c1p1', text='举起接引令牌')])])
        item = dict(kind='held', prompt='刻有“接引”的令牌', prompt_en='token engraved "接引"',
                    anchor='c1p1', quote='接引令牌')
        actor = dict(position='left', action='waves', props=[], wardrobe_adjustments={},
                     camera_view='front view', head_view='front view', clothing=[], plot_items=[item])
        row = dict(positive='room', negative='blur', people={'a': actor})
        api = Mock()
        api.ask_scene_prompts.side_effect = lambda system, payload, validate: validate('s', row)

        def draft():
            return planner.choose_prompts(api, [self.scene], book, {'a': self.card}, self.settings)

        result = draft()
        self.assertIn('Preserve Chinese inscriptions', api.ask_scene_prompts.call_args.args[0])
        self.assertIn('token engraved "接引"', planner.compose({**self.scene, **result}, {'a': self.card},
                                                             self.settings)[0])
        self.settings['prompt_language'] = 'english_only'
        with self.assertRaises(ValueError):
            draft()
        self.assertIn('Use English only', api.ask_scene_prompts.call_args.args[0])
        item['prompt_en'] = 'token engraved "Welcome"'
        self.assertEqual(draft()['plot_items']['a'][0]['quote'], '接引令牌')
        for target, field, value in [(row, 'positive', 'sign "接引"'), (row, 'negative', '模糊'),
                                     (actor, 'action', 'shows 接引'), (actor, 'props', ['令牌'])]:
            with patch.dict(target, {field: value}), self.assertRaises(ValueError):
                draft()
        self.settings['translate_features'] = False
        with self.assertRaises(ValueError):
            draft()
        item['prompt'] = item.pop('prompt_en')
        self.assertEqual(draft()['plot_items']['a'][0]['quote'], '接引令牌')
        self.settings['prompt_language'] = 'prefer_zh'
        item['prompt'] = '刻有“接引”的令牌'
        self.assertEqual(draft()['plot_items']['a'][0]['prompt'], item['prompt'])

    def test_scene_pairs_and_chinese_composition(self):
        class SceneAPI:
            def ask_scene_prompts(self, system, payload, validate):
                person = dict(position='left', action='waves', props=[], wardrobe_adjustments={},
                              camera_view='front view', head_view='front view',
                              clothing=[dict(group='top', prompt='外套', prompt_en='coat')],
                              plot_items=[dict(kind='held', prompt='地图', prompt_en='map',
                                               anchor='c1p1', quote='地图')])
                return {'s': validate('s', dict(positive='room', negative='blur', people={'a': person}))}

        book = dict(chapters=[dict(title='书', paragraphs=[dict(id='c1p1', text='举起地图')])])
        draft = planner.choose_prompts(SceneAPI(), [self.scene], book, {'a': self.card}, self.settings)
        self.scene.update(draft['s'])
        app.enqueue(self.state, self.scene, 1)
        candidate = self.scene['candidates'][0]
        self.assertIn('silver hair, coat, waves, map', candidate['positive'])
        self.assertEqual({r['zh'] for r in candidate['language_pairs']['a']}, {'银发', '外套', '地图'})
        self.settings.update(prompt_language='prefer_zh', prompt_format='structured')
        chinese = planner.compose(self.scene, {'a': self.card}, self.settings)[0]
        for phrase in ('人物1', '视角: 正面', '外貌: 银发, 外套', '道具: 地图'):
            self.assertIn(phrase, chinese)

    def test_direct_card_pairs_and_missing_pair(self):
        row = dict(body_form='高挑', colors=dict(hair_color='银发', eye_color='不适用', skin_color='不适用'),
                   traits=['尖耳'], inferred=False, inferred_colors=[],
                   translations={'高挑': 'tall', '银发': 'silver hair', '尖耳': 'pointed ears'})
        api = Model(dict(cards={'a': row}), dict(cards={'a': row}))
        entries = {'a': dict(name='A')}
        card = planner.cards_for(api, entries, self.settings)['a']
        self.assertIn('translations', api.requests[0][0])
        self.assertIn('tall, silver hair, pointed ears', planner.compose(self.scene, {'a': card}, self.settings)[0])
        del row['translations']['尖耳']
        with self.assertRaises(ValueError):
            planner.cards_for(api, entries, self.settings)
