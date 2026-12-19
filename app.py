import argparse
import hashlib
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import socket
import threading
import time
import uuid
import webbrowser
import zipfile
from collections import Counter
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, urlsplit
from xml.parsers.expat import ExpatError

import epub
import identities
import planner
import txt_book
import scoring_client
import wardrobe
import wardrobe_import
from providers import (
    DEFAULT_MANUAL_PROMPT_CONCURRENCY, MAX_PROMPT_CONCURRENCY, SCENE_ERROR_LOG, SCENE_RESPONSE_LOG,
    ComfyAPI, ProviderError, ScenePromptError, TextAPI, base_url, prompt_concurrency_mode, prompt_text,
)


ROOT = Path(__file__).resolve().parent
STATIC = ROOT / 'web'
DATA = ROOT / 'data'
WORKER = ThreadPoolExecutor(max_workers=1)
LOCK = threading.RLock()
JOBS = {}
PROJECT_DELETIONS = set()
DEFAULTS = {'api_url': 'https://api.openai.com/v1', 'api_model': '',
            'hq_enabled': True, 'hq_url': scoring_client.DEFAULT_URL,
            'unload_comfy': True, 'unload_scorer': True,
            'comfy_url': 'http://127.0.0.1:8188', 'mode': 'book', 'target': 12, 'group_size': 3,
            'candidate_count': 1, 'preferences': '', 'guide': '', 'guide_name': '',
            'workflow_name': '', 'prompt_skill': None, 'prompt_format': 'danbooru',
            'replace_plot_clothing': True, 'allow_empty_scenes': True, 'prompt_concurrency_mode': 'auto',
            'prompt_concurrency': DEFAULT_MANUAL_PROMPT_CONCURRENCY,
            'log_raw_scene_responses': False,
            'context_window': planner.DEFAULT_CONTEXT_WINDOW, 'context_window_unit': 'M',
            'tokens_per_han_char': planner.DEFAULT_TOKENS_PER_HAN_CHAR,
            'context_split_percent': planner.DEFAULT_CONTEXT_SPLIT_PERCENT, 'workflow': None,
            **dict.fromkeys(planner.AFFIX_FIELDS, ''), 'positive_prefix': planner.DEFAULT_POSITIVE_PREFIX}
ANALYSIS_SETTINGS = ('context_window', 'context_window_unit', 'tokens_per_han_char', 'context_split_percent')
PROMPT_CONCURRENCY_SETTINGS = ('prompt_concurrency_mode', 'prompt_concurrency')
REMEMBER_FIELDS = ('hq_enabled', 'hq_url', 'unload_comfy', 'unload_scorer', 'api_url', 'api_model', 'comfy_url', 'mode', 'target', 'group_size', 'candidate_count',
                   'allow_empty_scenes', 'preferences', 'guide', 'guide_name', 'prompt_skill', 'prompt_format', 'replace_plot_clothing',
                   'workflow', 'workflow_name', *ANALYSIS_SETTINGS, *PROMPT_CONCURRENCY_SETTINGS, *planner.AFFIX_FIELDS)
PERSON_REFERENCE = re.compile(r'(\bPerson[ \t]+)([0-9]+)\b', re.IGNORECASE)


class TaskCancelled(Exception):
    pass


class JobStop(threading.Event):
    def __init__(self):
        super().__init__()
        self.pause = False


def check_cancelled(stop):
    if stop is not None and stop.is_set():
        raise TaskCancelled


def atomic(path, content):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_bytes(content)
    for attempt in range(5):
        try:
            temporary.replace(path)
            break
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.04)


def save(folder, state):
    content = json.dumps(state, ensure_ascii=False, indent=2).encode('utf-8')
    with LOCK:
        atomic(folder / 'project.json', content)


def read(folder, filename='project.json'):
    return json.loads((folder / filename).read_text(encoding='utf-8'))


def update(folder, state, stage, message):
    state['stage'] = stage
    state['message'] = message
    save(folder, state)


def create_project(source, settings=None, *, source_format='epub'):
    if settings is None:
        settings = load_defaults()
        settings_source = 'defaults' if settings else 'initial'
    else:
        settings_source = 'project'
    project_id = uuid.uuid4().hex
    chapter_titles_detected = False
    with TemporaryDirectory(dir=DATA, prefix='.import-') as staging:
        folder = Path(staging)
        original = folder / 'original.epub'
        if isinstance(source, bytes):
            if source_format == 'txt':
                chapters, chapter_titles_detected = txt_book.split_chapters(txt_book.decode(source))
                txt_book.write_epub(original, chapters)
            else:
                original.write_bytes(source)
            book = epub.inspect(original)
            atomic(folder / 'book.json', json.dumps(book, ensure_ascii=False).encode('utf-8'))
        else:
            parent = read(source)
            source_format = parent.get('source_format', 'epub')
            chapter_titles_detected = parent.get('chapter_titles_detected', False)
            shutil.copyfile(source / 'original.epub', original)
            shutil.copyfile(source / 'book.json', folder / 'book.json')
            book = read(folder, 'book.json')
        (folder / 'images').mkdir()
        state = {'id': project_id, 'chapter_count': len(book['chapters']), 'status': 'imported', 'stage': 'setup',
                 'source_format': source_format, 'chapter_titles_detected': chapter_titles_detected,
                 'message': f'{source_format.upper()} 已导入', 'settings': {**DEFAULTS, **settings},
                 'settings_source': settings_source,
                 'exports': [], 'cards': {}, 'scenes': [], 'operation': 'analyze'}
        save(folder, state)
        folder.rename(DATA / project_id)
    return state


def check_project_directory(folder):
    if folder.is_symlink() or folder.resolve() != DATA.resolve() / folder.name or not folder.is_dir():
        raise ValueError('项目目录无效，无法删除。')


def purge_deleted_project(folder):
    match = re.fullmatch(r'\.deleted-([a-f0-9]{32})', folder.name)
    if not match:
        raise ValueError('待清理的项目目录无效。')
    check_project_directory(folder)
    marker = folder.with_suffix('.pending')
    if marker.is_symlink() or not marker.is_file() or marker.read_text(encoding='ascii') != match[1]:
        raise ValueError('没有找到该项目的删除确认记录。')
    shutil.rmtree(folder)
    marker.unlink(missing_ok=True)


def project_settings(value):
    settings = {key: value.get(key, default) for key, default in DEFAULTS.items()}
    # Older settings store only the exact token count.
    if 'context_window_unit' not in value and type(settings['context_window']) is int:
        settings['context_window_unit'] = 'K' if settings['context_window'] < 1_000_000 else 'M'
    settings['prompt_format'] = planner.prompt_style(settings['prompt_format'])
    settings['prompt_concurrency_mode'] = prompt_concurrency_mode(value)
    return settings


def upload_name(value):
    if not isinstance(value, str):
        raise ValueError('文件名格式无效。')
    return value.replace('\\', '/').split('/')[-1].strip()[:255]


def clean_prompt_skill(value):
    if value is None:
        return None
    if not isinstance(value, dict) or not isinstance(value.get('name'), str) or not isinstance(value.get('text'), str):
        raise ValueError('场景提示词 Skill 格式无效。')
    name = upload_name(value['name'])
    if not name.lower().endswith('.md'):
        raise ValueError('请选择 Markdown 格式的 Skill 文件。')
    text = value['text'].removeprefix('\ufeff').strip()
    if not text or '\x00' in text:
        raise ValueError('场景提示词 Skill 须为非空的 UTF-8 Markdown 文件。')
    return {'name': name, 'text': text}


def clean_settings(value):
    settings = project_settings(value)
    settings['prompt_skill'] = clean_prompt_skill(settings['prompt_skill'])
    settings['prompt_concurrency'] = prompt_concurrency(settings['prompt_concurrency'])
    if type(settings['allow_empty_scenes']) is not bool:
        raise ValueError('允许 AI 留空场景必须为勾选或取消勾选。')
    if type(settings['replace_plot_clothing']) is not bool:
        raise ValueError('剧情道具替换开关必须为勾选或取消勾选。')
    if type(settings['log_raw_scene_responses']) is not bool:
        raise ValueError('模型回复记录开关必须为勾选或取消勾选。')
    for name, size in {'api_url': 400, 'api_model': 200, 'comfy_url': 300}.items():
        text = settings[name]
        if not isinstance(text, str) or len(text) > size:
            raise ValueError(f'{name} 的内容太长或格式不正确。')
        settings[name] = text.strip()
    for name in ('preferences', 'guide', *planner.AFFIX_FIELDS):
        if not isinstance(settings[name], str):
            raise ValueError(f'{name} 的内容格式不正确。')
        settings[name] = settings[name].strip()
    settings['api_url'] = base_url(settings['api_url'])
    settings.update(hq_config(settings))
    settings['comfy_url'] = base_url(settings['comfy_url'], local=True)
    if not settings['api_model']:
        raise ValueError('请填写文本模型的 API model ID。')
    if settings['mode'] not in {'book', 'chapter', 'group'}:
        raise ValueError('插图密度或提示词格式无效。')
    for field, limit in [('target', 1000), ('group_size', 200), ('candidate_count', 20)]:
        if type(settings[field]) is not int or not 1 <= settings[field] <= limit:
            raise ValueError(f'{field} 请填写 1～{limit} 的整数。')
    if type(settings['context_window']) is not int or settings['context_window'] < 1:
        raise ValueError('模型上下文上限换算后须为正整数个 token。')
    if settings['context_window_unit'] not in ('K', 'M'):
        raise ValueError('上下文上限单位请选择 K 或 M。')
    ratio = settings['tokens_per_han_char']
    if type(ratio) not in (int, float) or ratio <= 0 or (type(ratio) is float and not math.isfinite(ratio)):
        raise ValueError('每个汉字的估算 token 数须填写大于零的数字。')
    split_percent = settings['context_split_percent']
    if type(split_percent) is not int or not 1 <= split_percent <= 100:
        raise ValueError('分析分割阈值须填写 1～100 的整数百分比。')
    settings['workflow'] = ComfyAPI(settings).workflow
    for field in ('guide', 'workflow'):
        settings[field + '_name'] = upload_name(settings[field + '_name']) if settings[field] else ''
    return settings


def sensitive_workflow(value):
    if isinstance(value, dict):
        for name, item in value.items():
            field = re.sub('[^a-z0-9]', '', name.lower())
            if item and field.endswith(('apikey', 'accesskey', 'secret', 'password', 'authorization',
                                        'token', 'credential', 'credentials', 'privatekey')):
                return True
            if sensitive_workflow(item):
                return True
    elif isinstance(value, list):
        return any(sensitive_workflow(item) for item in value)
    elif isinstance(value, str):
        return bool(re.search(r'(?i)\b(?:bearer\s+\S+|sk-[\w-]{12,}|(?:api[_-]?key|token|password)=\S+)', value))
    return False


def reusable_settings(settings):
    values = {name: settings[name] for name in REMEMBER_FIELDS if name in settings}
    if sensitive_workflow(values.get('workflow')):
        values.update(workflow=None, workflow_name='')
    return values


def load_defaults():
    try:
        record = read(DATA, 'defaults.json')
        if not isinstance(record, dict) or record.get('version') != 1 or not isinstance(record.get('settings'), dict):
            return {}
        return reusable_settings(clean_settings(record['settings']))
    except (OSError, ValueError, TypeError, RecursionError):
        return {}


def remember_defaults(settings):
    values = reusable_settings(settings)
    record = json.dumps({'version': 1, 'settings': values}, ensure_ascii=False)
    atomic(DATA / 'defaults.json', record.encode('utf-8'))
    if settings['workflow'] and not values['workflow']:
        return '工作流可能含有凭证，仅保存在本项目中，下次导入需重新选择。'
    return ''


def prompt_concurrency(value):
    if type(value) is not int or not 1 <= value <= MAX_PROMPT_CONCURRENCY:
        raise ValueError(f'并发数量须填写 1～{MAX_PROMPT_CONCURRENCY} 的整数。')
    return value


def extract_book(folder, state, book, api, stop):
    legacy_file = folder / 'analysis.json'
    legacy = read(folder, legacy_file.name) if legacy_file.exists() else {}
    remaining = {}
    # Checkpoints written by older versions use chapter and chunk indexes.
    legacy_chapters = {key.partition(':')[0] for key in legacy}
    for index, chapter in enumerate(book['chapters']):
        if str(index + 1) in legacy_chapters:
            remaining[index] = [paragraph for part, paragraphs in enumerate(planner.legacy_chunks(chapter['paragraphs']))
                                if f'{index + 1}:{part}' not in legacy for paragraph in paragraphs]

    results_file = folder / 'analysis-batches.json'
    cached = read(folder, results_file.name) if results_file.exists() else {}
    results = dict(legacy)
    settings = state['settings']
    legacy_layout = any(not result.get('profiles_analyzed') for result in cached.values())
    positions = {p['id']: (number, index) for number, chapter in enumerate(book['chapters'], 1)
                 for index, p in enumerate(chapter['paragraphs'])}
    profiles = {}
    for result in legacy.values():
        identities.add_profiles(profiles, result, positions)

    def extract_batches(batches, activity):
        for index, payload in enumerate(batches, 1):
            check_cancelled(stop)
            content = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            key = hashlib.sha256(content).hexdigest()
            # An older checkpoint used less instruction overhead; repack only unfinished work if needed.
            parts = (planner.pack_analysis(payload, settings, profiles_expected=bool(profiles))
                     if legacy_layout and key not in cached else [payload])
            for part in parts:
                check_cancelled(stop)
                part_key = key if part is payload else hashlib.sha256(
                    json.dumps(part, ensure_ascii=False).encode('utf-8')).hexdigest()
                if part_key not in cached:
                    numbers = sorted({chapter['number'] for chapter in part['chapters']})
                    label = '第 ' + '、'.join(map(str, numbers)) + ' 章' if len(numbers) <= 4 else (
                        f'第 {numbers[0]}～{numbers[-1]} 章')
                    update(folder, state, 'planning', f'{activity}第 {index} / {len(batches)} 批（{label}）')
                    roster = identities.relevant_profiles(profiles, part) if profiles else []
                    request = planner.with_character_profiles(part, roster, settings)
                    cached[part_key] = planner.extract(api, request)
                    atomic(results_file, json.dumps(cached, ensure_ascii=False).encode('utf-8'))
                if part_key not in results:
                    results[part_key] = cached[part_key]
                    identities.add_profiles(profiles, results[part_key], positions)

    extract_batches(planner.analysis_batches(book, settings, remaining, legacy_layout=legacy_layout), '正在分析')
    missing = list(planner.group_shortfalls(book, results, settings).items())
    # One focused pass per shortage, packing at most four affected quotas together.
    batches = []
    for offset in range(0, len(missing), 4):
        batches.extend(planner.analysis_batches(
            book, settings, supplement=dict(missing[offset:offset + 4]), legacy_layout=legacy_layout))
    extract_batches(batches, '正在补提取场景')
    return results


def analyze_book(folder, state, book, api, stop):
    settings = state['settings']
    if not state.get('groups'):
        update(folder, state, 'planning', '正在计算小说分析批次')
        results = extract_book(folder, state, book, api, stop)
        check_cancelled(stop)
        groups, scenes = planner.select(book, results, settings)
        update(folder, state, 'planning', '正在核对跨章节的角色称谓')
        evidence = identities.resolve(book, scenes, results, api)
        check_cancelled(stop)
        state.update(groups=groups, scenes=scenes, evidence=evidence)
        save(folder, state)
    pending = [key for key in state['evidence'] if key not in state['cards']]
    for offset in range(0, len(pending), 12):
        update(folder, state, 'planning', f'正在整理角色卡（已完成 {len(state["cards"])} 张）')
        entries = {key: state['evidence'][key] for key in pending[offset:offset+12]}
        state['cards'].update(planner.cards_for(api, entries, settings))
        save(folder, state)


def apply_scene_draft(state, scene, draft):
    rewrite_manual = scene.pop('rewrite_manual_prompt', False)
    preserve_cast = scene.pop('preserve_cast_directions', False)
    if scene.get('manual_prompt') and not rewrite_manual:
        draft.pop('positive', None)
        draft.pop('negative', None)
        preserve_cast = True
    else:
        scene.pop('manual_prompt', None)
    if preserve_cast and not rewrite_manual and scene.get('people'):
        draft['people'].update(scene['people'])
    scene.update(draft)
    count = scene.pop('card_redraw_count', 0)
    if count:
        if state.get('rerender_scope') != 'scene' and scene['selected']:
            scene['selection_before_card_redraw'] = scene['selected']
        enqueue(state, scene, count)
        if 'rerender_ids' not in state:
            redraw_ids = state.setdefault('card_redraw_ids', [])
            if scene['id'] not in redraw_ids:
                redraw_ids.append(scene['id'])


def write_scene_prompts(folder, state, book, api, scenes, *, total=None):
    if not scenes:
        return
    scenes = sorted(scenes, key=lambda scene: (scene['chapter'], int(scene['anchor'].rsplit('p', 1)[-1])))
    total = len(scenes) if total is None else total
    ready = total - len(scenes)
    groups = (scenes[offset:offset+4] for offset in range(0, len(scenes), 4))
    limiter = api.scene_limit
    limit = min(limiter.maximum, (len(scenes) + 3) // 4)
    errors = {}
    stop_queuing = False
    cancelled = False
    update(folder, state, 'planning', f'正在撰写提示词（已就绪 {ready} / {total} 幕）')
    with ThreadPoolExecutor(max_workers=limit) as pool:
        def submit(group):
            return pool.submit(planner.choose_prompts, api, group, book, state['cards'], state['settings'])

        pending = {}
        while True:
            if not stop_queuing:
                available = max(0, limiter.parallelism() - len(pending))
                pending.update((submit(group), group) for group in islice(groups, available))
            if not pending:
                break
            completed, _ = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            for future in completed:
                group = pending.pop(future)
                try:
                    prompts = future.result()
                except ScenePromptError as error:
                    prompts = error.results
                    errors.setdefault(str(error), []).extend(error.scene_ids)
                    stop_queuing = stop_queuing or error.request_failed
                except TaskCancelled:
                    cancelled = stop_queuing = True
                    continue
                for scene in group:
                    if scene['id'] in prompts:
                        apply_scene_draft(state, scene, prompts[scene['id']])
                ready += len(prompts)
            activity = '文本 API 限流，等待后自动继续' if limiter.waiting() else '正在撰写提示词'
            message = f'{activity}（已就绪 {ready} / {total} 幕）'
            if completed or state['message'] != message:
                update(folder, state, 'planning', message)
    if cancelled:
        raise TaskCancelled
    if errors:
        detail = '\n'.join(f'{", ".join(ids)}：{message}' for message, ids in errors.items())
        raise ProviderError(f'还有 {total - ready} 幕提示词未完成，可恢复剩余场景。\n{detail}')


def current_candidate(scene, candidate):
    return candidate.get('card_revision', 0) == scene.get('card_revision', 0)


def needs_cast_refresh(scene, cards):
    people = scene.get('people', {})
    if any(key not in people for key in scene['cast']):
        return True
    looks = scene.get('looks', {})
    return any(key not in looks and cards[key].get('wardrobe', {}).get('enabled') for key in scene['cast'])


def schedule_scene_redraw(state, scene, *, pending_count=None, rewrite_manual=False):
    scene.pop('vision_job', None)
    scene.pop('recommended', None)
    scene.pop('needs_review', None)
    if rewrite_manual:
        scene.pop('preserve_cast_directions', None)
        if scene.get('manual_prompt'):
            scene['rewrite_manual_prompt'] = True
    rerender_ids = state.get('rerender_ids')
    if not scene.get('card_redraw_count'):
        counts = state.get('rerender_counts')
        requested = counts.get(scene['id']) if counts is not None else None
        if counts is None and pending_count is None and scene['id'] in (rerender_ids or ()):
            # Older saved redraws only recorded the candidates still in the queue.
            pending_count = sum(item['status'] in {'waiting', 'submitted'} and current_candidate(scene, item)
                                for item in scene['candidates'])
        scene['card_revision'] = scene.get('card_revision', 0) + 1
        scene['card_redraw_count'] = requested or pending_count or state['settings']['candidate_count']
    if (rerender_ids is not None and state.get('rerender_scope') != 'scene'
            and not scene['skipped'] and scene['id'] not in rerender_ids):
        rerender_ids.append(scene['id'])


def schedule_card_redraws(state, keys):
    for scene in state['scenes']:
        if scene['active'] and keys.intersection(scene['cast']):
            schedule_scene_redraw(state, scene)


def remap_scene_group(item, source_groups, target_groups):
    source_group = wardrobe.plot_group(item, source_groups)
    if source_group:
        item = {**item, 'group': source_group, 'group_label': source_groups[source_group]['label']}
    target_group = wardrobe.plot_group(item, target_groups)
    label = target_groups[target_group]['label'] if target_group else item.get('group_label', '')
    return {**item, 'group': target_group, 'group_label': label}


def merge_scene_directions(scene, source, target):
    original_cast = scene['cast']
    mapped_cast = [target if key == source else key for key in original_cast]
    identities.remap_scene_cast(scene, {source: target})
    people = scene.get('people', {})
    absorbed = people.pop(source, None)
    if target in original_cast:
        numbers = {key: str(number) for number, key in enumerate(scene['cast'], 1)}
        replacements = {str(number): numbers[key] for number, key in enumerate(mapped_cast, 1)}

        def renumber(text):
            return PERSON_REFERENCE.sub(lambda match: match[1] + replacements.get(match[2], match[2]), text)

        def refers_to(row, key):
            number = str(original_cast.index(key) + 1)
            return any(match[2] == number for text in (row['position'], row['action'], *row['props'])
                       for match in PERSON_REFERENCE.finditer(text))

        # A direction addressing the other card would address itself after the merge.
        if target in people and refers_to(people[target], source):
            people.pop(target)
        if absorbed is not None and refers_to(absorbed, target):
            absorbed = None
        if absorbed is not None:
            people.setdefault(target, absorbed)
        for key, row in people.items():
            people[key] = {'position': renumber(row['position']), 'action': renumber(row['action']),
                           'props': [renumber(prop) for prop in row['props']]}
        scene['positive'] = renumber(scene['positive'])
        scene['negative'] = renumber(scene['negative'])
    elif absorbed is not None:
        people[target] = absorbed
    if people:
        scene['preserve_cast_directions'] = True
    else:
        scene.pop('preserve_cast_directions', None)


def merge_character(state, source, target):
    cards = state['cards']
    if (not isinstance(source, str) or not isinstance(target, str) or source == target
            or source not in cards or target not in cards):
        raise ValueError('请选择两张不同的角色卡。')
    absorbed, kept = cards[source], cards[target]
    source_groups = wardrobe.groups(absorbed.get('wardrobe', {}))
    target_groups = wardrobe.groups(kept.get('wardrobe', {}))
    kept['aliases'] = list(dict.fromkeys(name for name in
                          [*kept.get('aliases', []), absorbed['name'], *absorbed.get('aliases', [])]
                          if name != kept['name']))
    kept['evidence'] = identities.append_evidence(kept.get('evidence', []), absorbed.get('evidence', []))
    if 'original_clothes' in kept or 'original_clothes' in absorbed:
        kept['original_clothes'] = wardrobe.merge_originals(
            kept.get('original_clothes', []), absorbed.get('original_clothes', []))
    state.setdefault('merged_cards', {})[source] = {'target': target, 'card': cards.pop(source)}
    if 'evidence' in state:
        state['evidence'].pop(source, None)
        state['evidence'][target] = {key: kept[key] for key in ('name', 'aliases', 'evidence', 'original_clothes')
                                     if key in kept}
    for scene in state['scenes']:
        if source not in scene['cast']:
            continue
        merge_scene_directions(scene, source, target)
        scene.get('looks', {}).pop(source, None)
        if 'clothing' in scene:
            clothes = scene['clothing']
            absorbed_clothing = clothes.pop(source, None)
            if absorbed_clothing is not None and (target not in clothes or (
                    absorbed_clothing.get('manual') and not clothes[target].get('manual'))):
                if 'items' in absorbed_clothing:
                    compatible = {}
                    for item in absorbed_clothing['items']:
                        moved = remap_scene_group(item, source_groups, target_groups)
                        group = moved['group']
                        if group and wardrobe.compatible(group, compatible, target_groups):
                            compatible[group] = moved
                    absorbed_clothing = {**absorbed_clothing, 'items': list(compatible.values())}
                clothes[target] = absorbed_clothing
        plot = scene.get('plot_items', {})
        if source in plot:
            items = list(plot.get(target, []))
            for item in plot.pop(source):
                if item['kind'] == 'worn':
                    item = remap_scene_group(item, source_groups, target_groups)
                items.append(item)
            unique = {}
            for item in items:
                group = (wardrobe.plot_group(item, target_groups)
                         or wardrobe.group_name_key(item.get('group_label') or item.get('group') or ''))
                unique.setdefault((item['kind'], group, wardrobe.group_name_key(item['prompt'])), item)
            plot[target] = list(unique.values())
        if scene['active'] and state['operation'] not in {'analyze', 'review_cards'}:
            schedule_scene_redraw(state, scene)


def apply_prompt_settings(state, choices):
    if not isinstance(choices, dict):
        raise ValueError('提示词设置格式无效。')
    settings = project_settings(state['settings'])
    if 'prompt_concurrency_mode' in choices:
        settings['prompt_concurrency_mode'] = prompt_concurrency_mode(choices)
    if 'prompt_concurrency' in choices:
        settings['prompt_concurrency'] = prompt_concurrency(choices['prompt_concurrency'])
    if 'replace_plot_clothing' in choices:
        if type(choices['replace_plot_clothing']) is not bool:
            raise ValueError('剧情道具替换开关必须为勾选或取消勾选。')
        settings['replace_plot_clothing'] = choices['replace_plot_clothing']
    old_style = settings['prompt_format']
    settings['prompt_format'] = planner.prompt_style(choices.get('prompt_format', old_style))
    for name in planner.AFFIX_FIELDS:
        if name in choices:
            if not isinstance(choices[name], str):
                raise ValueError('固定前后缀必须是文字。')
            settings[name] = choices[name].strip()
    old_skill = settings['prompt_skill']
    if 'prompt_skill' in choices:
        settings['prompt_skill'] = clean_prompt_skill(choices['prompt_skill'])
    style_changed = settings['prompt_format'] != old_style
    skill_changed = (old_skill or {}).get('text') != (settings['prompt_skill'] or {}).get('text')
    state['settings'] = settings
    if (style_changed or skill_changed) and state['operation'] not in {'analyze', 'review_cards'}:
        current_batch = list(state['rerender_ids']) if 'rerender_ids' in state else None
        for scene in state['scenes']:
            if scene['active'] and (style_changed or not scene.get('manual_prompt')):
                schedule_scene_redraw(state, scene, rewrite_manual=style_changed)
        if current_batch is not None:
            state['rerender_ids'] = current_batch


def prepare_card_redraws(folder, state, comfy, stop):
    rerender_ids = state.get('rerender_ids')
    single_scene = state.get('rerender_scope') == 'scene'
    scenes = [s for s in state['scenes'] if s['active'] and (single_scene or not s['skipped']) and s.get('card_redraw_count')
              and (rerender_ids is None or s['id'] in rerender_ids)]
    for scene in scenes:
        for candidate in scene['candidates']:
            check_cancelled(stop)
            if current_candidate(scene, candidate) or candidate['status'] not in {'waiting', 'submitted'}:
                continue
            if not settle_candidate(folder, state, comfy, candidate):
                candidate['status'] = 'superseded'
            save(folder, state)
    return scenes


def enqueue(state, scene, count):
    settings = state['settings']
    replace_plot_clothing = settings.get('replace_plot_clothing', True)
    styling = planner.scene_styling(scene, state['cards'], replace_plot_clothing=replace_plot_clothing)
    positive, negative = planner.compose(scene, state['cards'], settings, styling=styling)
    looks = {key: row['look'] for key, row in styling.items() if row['look'] is not None}
    clothing = {key: row['clothing'] for key, row in styling.items() if row['clothing']}
    plot = {key: row['plot'] for key, row in styling.items() if row['plot']}
    for _ in range(count):
        candidate = {'id': uuid.uuid4().hex, 'seed': secrets.randbits(48), 'status': 'waiting',
                     'attempts': 0, 'positive': positive, 'negative': negative,
                     'affixes': [settings.get(field, DEFAULTS[field]) for field in planner.AFFIX_FIELDS],
                     'replace_plot_clothing': replace_plot_clothing,
                     'card_revision': scene.get('card_revision', 0)}
        if looks:
            candidate['looks'] = looks
        if clothing:
            candidate['clothing'] = clothing
        if plot:
            candidate['plot_items'] = plot
        scene['candidates'].append(candidate)


def hq_config(settings):
    flags = {key: settings.get(key, DEFAULTS[key]) for key in ('hq_enabled', 'unload_comfy', 'unload_scorer')}
    if any(type(value) is not bool for value in flags.values()):
        raise ValueError('评分或卸载开关无效。')
    url = settings.get('hq_url', scoring_client.DEFAULT_URL)
    return {**flags, 'hq_url': scoring_client.normalize(url)}


def change_hq(state, values):
    old = hq_config(state['settings'])
    new = hq_config({**old, **values})
    if old['hq_url'] != new['hq_url']:
        for scene in state['scenes']:
            for c in scene['candidates']:
                cache = c.setdefault('scores_by_url', {})
                if scoring_client.valid(c.get('hq')):
                    cache[old['hq_url']] = c.pop('hq')
                restored = cache.pop(new['hq_url'], None)
                if scoring_client.valid(restored):
                    c['hq'] = restored
                if not cache:
                    c.pop('scores_by_url', None)
    state['settings'].update(new)
    state.pop('hq_warning', None)
    return new


def completed_images(scene):
    return [c for c in scene['candidates'] if c['status'] == 'done' and c.get('file')]


def hq_winner(scene):
    pool = [c for c in completed_images(scene) if current_candidate(scene, c)]
    if not pool or any(not scoring_client.valid(c.get('hq')) for c in pool):
        return None
    # Break ties in favor of the existing selection.
    return max(pool, key=lambda c: (c['hq'], c['id'] == scene.get('selected')))


# Manual backfills and automatic reviews must not unload each other's model.
SCORING_LOCK = threading.Lock()


@contextmanager
def scoring_batch(folder, settings, warnings, stop=None):
    config = hq_config(settings)
    started = False

    def score(filename):
        nonlocal started
        if not started and config['unload_comfy']:
            try:
                comfy = ComfyAPI({'comfy_url': settings.get('comfy_url', DEFAULTS['comfy_url'])})
                if comfy.release_if_idle():
                    # /free only queues the release. Give the worker time to collect caches.
                    for _ in range(12):
                        check_cancelled(stop)
                        time.sleep(0.25)
                else:
                    warnings.append('ComfyUI 队列有任务，已跳过卸载。')
            except (ProviderError, ValueError, OSError) as exc:
                warnings.append(f'未能释放 ComfyUI 模型，已继续评分。{exc}')
        check_cancelled(stop)
        started = True
        return scoring_client.score(folder, filename, config['hq_url'])

    while not SCORING_LOCK.acquire(timeout=0.25):
        check_cancelled(stop)
    try:
        try:
            yield score
        finally:
            if started and config['unload_scorer']:
                try:
                    scoring_client.unload(config['hq_url'])
                except scoring_client.Unavailable as exc:
                    warnings.append(f'未能主动卸载评分模型。{exc}')
    finally:
        SCORING_LOCK.release()


def review_hq(folder, state, stop):
    scope = state.get('rerender_ids')
    state.pop('hq_warning', None)
    config = hq_config(state.get('settings', {}))
    if not config['hq_enabled']:
        return
    scenes = [s for s in state['scenes'] if s['active'] and (scope is None or s['id'] in scope)]
    scenes = [scene for scene in scenes if sum(
        current_candidate(scene, image) for image in completed_images(scene)) > 1]
    if not scenes:
        return
    warnings = []
    with scoring_batch(folder, state.get('settings', {}), warnings, stop) as score:
        review_scenes(folder, state, scenes, stop, score, warnings)
    if warnings:
        state['hq_warning'] = ' '.join(warnings)
        save(folder, state)


def review_scenes(folder, state, scenes, stop, score, warnings):
    for index, scene in enumerate(scenes, 1):
        check_cancelled(stop)
        pending = [c for c in completed_images(scene) if current_candidate(scene, c)
                   and not scoring_client.valid(c.get('hq'))]
        if pending:
            update(folder, state, 'hq', f'正在评分「{scene["title"]}」（{index}/{len(scenes)} 幕）')
            for candidate in pending:
                check_cancelled(stop)
                try:
                    candidate['hq'] = score(candidate['file'])
                except scoring_client.Unavailable as exc:
                    warnings.append(f'{exc} 已保留现有选图，可在全书插图页补评。')
                    return
        winner = hq_winner(scene)
        # Selection of eligible scenes and chapter quotas is handled by select_image.
        if winner and scene['selected'] and not scene['skipped'] and not scene.get('manual_selection'):
            scene['selected'] = winner['id']
        if pending:
            save(folder, state)


def apply_hq(state):
    if not state.get('settings', {}).get('hq_enabled', True):
        raise ValueError('请先启用美学评分。')
    changed = 0
    for scene in state['scenes']:
        if not scene['active'] or scene['skipped'] or not scene['selected'] or scene.get('manual_selection'):
            continue
        winner = hq_winner(scene)
        if winner and scene['selected'] != winner['id']:
            scene['selected'] = winner['id']
            changed += 1
    return changed


def fill_hq(folder):
    # Never hold the project lock during HTTP inference. Merge only scores by
    # immutable image filename so concurrent manual edits cannot be lost.
    with LOCK:
        state = read(folder)
        if folder.name in JOBS or state['status'] != 'ready':
            raise ValueError('请等生成任务完成后再补评。')
        config = hq_config(state.get('settings', {}))
        if not config['hq_enabled']:
            raise ValueError('请先启用美学评分。')
        names = [c['file'] for s in state['scenes'] if s['active'] for c in completed_images(s)
                 if current_candidate(s, c) and not scoring_client.valid(c.get('hq'))]
    scores = {}
    warnings = []
    if names:
        with scoring_batch(folder, state.get('settings', {}), warnings) as score:
            for name in names:
                try:
                    scores[name] = score(name)
                except scoring_client.Unavailable as exc:
                    warnings.append(str(exc))
                    break
    warning = ' '.join(warnings)
    with LOCK:
        state = read(folder)
        if folder.name in JOBS or state['status'] != 'ready':
            raise ValueError('项目已开始生成，请等完成后再补评。')
        if config != hq_config(state.get('settings', {})):
            raise ValueError('评分配置已更改，请重新补评。')
        for scene in state['scenes']:
            for c in completed_images(scene):
                if c['file'] in scores:
                    c['hq'] = scores[c['file']]
        if warning:
            state['hq_warning'] = warning
        else:
            state.pop('hq_warning', None)
        save(folder, state)
    return {'scores': scores, 'warning': warning}


def candidate_server(state, comfy, candidate):
    url = candidate.get('comfy_url', comfy.url)
    return comfy if url == comfy.url else ComfyAPI({**state['settings'], 'comfy_url': url})


def remove_prompt_affixes(text, prefix, suffix):
    if prefix:
        text = text.removeprefix(prefix + '\n')
    if suffix:
        text = text.removesuffix('\n' + suffix)
    return text


def image_render(folder, state, comfy, scene, candidate, stop):
    deadline = time.monotonic() + 30 * 60
    if not candidate.get('prompt_id'):
        # Older versions counted rejected submissions without recording a ComfyUI job ID.
        candidate['attempts'] = min(candidate['attempts'], len(candidate.get('previous_prompt_ids', [])))
    server = candidate_server(state, comfy, candidate) if candidate.get('prompt_id') else comfy
    while candidate['attempts'] < 2 or candidate.get('prompt_id'):
        check_cancelled(stop)
        if not candidate.get('prompt_id'):
            affixes = [state['settings'].get(field, DEFAULTS[field]) for field in planner.AFFIX_FIELDS]
            if candidate.get('affixes') != affixes:
                if candidate.get('affixes') is not None:
                    for field, offset in (('positive', 0), ('negative', 2)):
                        body = remove_prompt_affixes(candidate[field], *candidate['affixes'][offset:offset + 2])
                        candidate[field] = '\n'.join(filter(None, [affixes[offset], body, affixes[offset + 1]]))
                else:
                    snapshot = {**scene, 'looks': candidate.get('looks', {})}
                    settings = {**state['settings'], 'replace_plot_clothing': candidate.get('replace_plot_clothing', True)}
                    candidate['positive'], candidate['negative'] = planner.compose(snapshot, state['cards'], settings)
                candidate['affixes'] = affixes
            candidate['attempts'] += 1
            save(folder, state)
            label = f'epub-illustrator/{state["id"][:12]}/{scene["id"]}-{candidate["id"]}'
            try:
                candidate['prompt_id'] = comfy.submit(candidate, label)
                candidate['comfy_url'] = comfy.url
                server = comfy
            except ProviderError as error:
                candidate['attempts'] -= 1
                save(folder, state)
                if error.status in {400, 404, 422}:
                    raise ValueError(f'工作流提交被拒绝。{error}') from None
                raise
            candidate['status'] = 'submitted'
            save(folder, state)
        check_cancelled(stop)
        prompt_id = candidate['prompt_id']
        try:
            image = server.result(prompt_id)
            if image is None:
                check_cancelled(stop)
                if not server.pending(prompt_id):
                    image = server.result(prompt_id)
                    if image is None:
                        raise ProviderError('ComfyUI 队列和历史中没有该任务。', status=422)
        except ProviderError as error:
            check_cancelled(stop)
            if error.status != 422:
                raise
            candidate.setdefault('previous_prompt_ids', []).append(candidate.pop('prompt_id'))
            candidate['error'] = str(error)
            save(folder, state)
            continue
        if image is not None:
            store_image(folder, candidate, image)
            save(folder, state)
            return
        if time.monotonic() > deadline:
            raise ProviderError('等待 ComfyUI 超过 30 分钟。恢复时会继续查询当前任务。')
        stop.wait(2)
    candidate['status'] = 'failed'
    save(folder, state)


def store_image(folder, candidate, image):
    data, media = image
    suffix = '.png' if media == 'image/png' else '.jpg'
    filename = candidate['id'] + suffix
    atomic(folder / 'images' / filename, data)
    candidate.update(status='done', file=filename, media=media)
    candidate.pop('error', None)


def settle_candidate(folder, state, comfy, candidate):
    prompt_id = candidate.get('prompt_id')
    if not prompt_id:
        return False
    comfy = candidate_server(state, comfy, candidate)
    if not comfy.cancel(prompt_id):
        try:
            image = comfy.result(prompt_id)
        except ProviderError as error:
            if error.status != 422:
                raise
        else:
            if image is not None:
                store_image(folder, candidate, image)
                return True
    candidate.setdefault('previous_prompt_ids', []).append(candidate.pop('prompt_id'))
    return False


PREVIEW_VIEWS = {
    'front': 'front view, face and body facing the viewer, looking straight ahead',
    'left': 'strict side profile, face and body pointing to the left edge of the image',
    'right': 'strict side profile, face and body pointing to the right edge of the image',
    'back': 'rear view, back to the viewer, facing away, face hidden',
}


def preview_candidate(settings, card, body):
    view, seed = body.get('view'), body.get('seed')
    if not isinstance(view, str) or view not in PREVIEW_VIEWS:
        raise ValueError('请选择有效的预览角度。')
    if type(seed) is not int or not 0 <= seed < 2**48:
        raise ValueError('预览种子无效。')
    key = body['character']
    auto_outfit = body['look'] == 'auto'
    if auto_outfit:
        closet = wardrobe.empty_closet()
    else:
        closet = wardrobe.clean(body['wardrobe'], card.get('original_clothes', []))
        closet['enabled'] = True
    cards = {key: {**card, 'override': planner.card_override(body['appearance']), 'wardrobe': closet}}
    scene = {
        'cast': [key],
        # Leave people unset so compose appends one appearance without a numbered cast label.
        'positive': ('solo, exactly one person standing alone, centered full-body portrait, '
                     f'{PREVIEW_VIEWS[view]}, standing upright, arms relaxed at sides, '
                     'single figure filling 85% of the frame height, entire head and both feet visible, '
                     'plain light background, soft studio lighting'),
        'negative': ('multiple people, duplicate character, lineup, multiple views, character sheet, '
                     'split screen, cropped head, cropped feet, text'),
    }
    if auto_outfit:
        scene['clothing'] = {key: {'text': wardrobe_import.preview_outfit_text(body.get('outfit'))}}
    else:
        scene['looks'] = wardrobe.manual_looks(scene, cards, {key: body['look']})
    positive, negative = planner.compose(scene, cards, settings)
    return {'seed': seed, 'positive': positive, 'negative': negative}


def select_image(folder, state, scene):
    previous = scene.get('selection_before_card_redraw')
    # Only the selection recorded before a card redraw may be replaced here.
    # Keep its lock until a matching new image is available.
    if scene['skipped'] or (scene['selected'] and scene['selected'] != previous):
        return
    completed = [item for item in scene['candidates'] if item['status'] == 'done' and current_candidate(scene, item)]
    candidate = None
    if completed:
        settings = state['settings']
        replace_plot_clothing = settings.get('replace_plot_clothing', True)

        def expected(replace):
            styling = planner.scene_styling(scene, state['cards'], replace_plot_clothing=replace)
            looks = {key: row['look'] for key, row in styling.items() if row['look'] is not None}
            positive, negative = planner.compose(scene, state['cards'], settings, styling=styling)
            return looks, positive, negative

        looks, positive, negative = expected(replace_plot_clothing)
        candidate = next((item for item in completed if item.get('looks', {}) == looks
                          and (item.get('positive'), item.get('negative')) == (positive, negative)), None)
        if candidate is None and state['operation'] in {'initial', 'render_initial'}:
            # A first-pass candidate can have settings from before the task was paused.
            affixes = [settings.get(field, DEFAULTS[field]) for field in planner.AFFIX_FIELDS]
            choices = {replace_plot_clothing: (looks, positive, negative)}
            for item in completed:
                replace = item.get('replace_plot_clothing', True)
                if replace not in choices:
                    choices[replace] = expected(replace)
                saved_looks, expected_positive, expected_negative = choices[replace]
                saved_affixes = item.get('affixes') or affixes
                if (item.get('looks', {}) == saved_looks
                        and remove_prompt_affixes(item['positive'], *saved_affixes[:2])
                        == remove_prompt_affixes(expected_positive, *affixes[:2])
                        and remove_prompt_affixes(item['negative'], *saved_affixes[2:])
                        == remove_prompt_affixes(expected_negative, *affixes[2:])):
                    candidate = item
                    break
    if candidate is None:
        if previous and not scene['selected']:
            scene['selected'] = previous
            save(folder, state)
        return
    if state['operation'] == 'rerender' and not previous:
        group = state['groups'][scene['group']]
        occupied = sum(bool(item['selected']) for item in state['scenes']
                       if item['group'] == group['id'] and item['active'] and not item['skipped'])
        if occupied >= group['target']:
            return
    scene['selected'] = candidate['id']
    scene.pop('manual_selection', None)
    scene.pop('selection_before_card_redraw', None)
    save(folder, state)


def finished_book(folder, state, book, stop=None):
    selections = []
    for scene in sorted(state['scenes'], key=lambda s: (s['chapter'], s['id'])):
        if not scene['active'] or not scene['selected'] or scene['skipped']:
            continue
        image = next(item for item in scene['candidates'] if item['id'] == scene['selected'])
        selections.append((scene, folder / 'images' / image['file'], image['media']))
    version = len(state['exports']) + 1
    filename = f'illustrated-{version:03}.epub'
    epub.export(folder / 'original.epub', folder / filename, book, selections, state['id'][:12],
                lambda: check_cancelled(stop))
    target = sum(group['target'] for group in state['groups'])
    state['exports'].append({'filename': filename, 'count': len(selections), 'target': target})
    state['status'] = 'ready'
    state['operation'] = 'idle'
    state.pop('rerender_skipped', None)
    redraw_ids = state.pop('rerender_ids', [])
    state.pop('rerender_counts', None)
    card_redraw_ids = state.pop('card_redraw_ids', [])
    if version > 1 and (redraw_ids or card_redraw_ids):
        state['last_redraw'] = {'ids': redraw_ids or card_redraw_ids, 'export': filename}
    for scene in state['scenes']:
        scene.pop('selection_before_card_redraw', None)
    update(folder, state, 'complete', f'已导出 {len(selections)} / {target} 张插图。')


def paint_scene(folder, state, comfy, scene, stop):
    check_cancelled(stop)
    single_scene = state.get('rerender_scope') == 'scene'
    if scene['skipped'] and not single_scene:
        return
    for index, candidate in enumerate(scene['candidates'], 1):
        if current_candidate(scene, candidate) and candidate['status'] in {'waiting', 'submitted'}:
            update(folder, state, 'drawing', f'正在绘制「{scene["title"]}」第 {index} 张')
            image_render(folder, state, comfy, scene, candidate, stop)
    check_cancelled(stop)
    if not single_scene:
        select_image(folder, state, scene)


def run(folder, key, stop):
    state = None
    review_ready = False
    try:
        with LOCK:
            if JOBS.get(folder.name) is not stop:
                return
            state = read(folder)
            state['status'] = 'running'
            update(folder, state, 'connection', '正在准备任务')
        check_cancelled(stop)
        book = read(folder, 'book.json')
        operation = state['operation']
        api = TextAPI(state['settings'], key, lambda: check_cancelled(stop),
                      scene_log_dir=folder)
        if operation == 'analyze':
            analyze_book(folder, state, book, api, stop)
            review_ready = True
            return
        update(folder, state, 'connection', '正在连接本地 ComfyUI')
        comfy = ComfyAPI(state['settings'])
        comfy.check()
        if operation == 'initial':
            analyze_book(folder, state, book, api, stop)
        rerender_ids = state.get('rerender_ids')
        for scene in state['scenes']:
            candidates = [item for item in scene['candidates'] if current_candidate(scene, item)]
            if (scene['active'] and not scene['skipped'] and 'people' not in scene and scene['cast']
                    and not scene.get('manual_prompt') and (rerender_ids is None or scene['id'] in rerender_ids)
                    and candidates and all(item['status'] == 'waiting' for item in candidates)):
                schedule_scene_redraw(state, scene, pending_count=len(candidates))
        redraws = prepare_card_redraws(folder, state, comfy, stop)
        if operation in {'initial', 'render_initial'}:
            active = [s for s in state['scenes'] if s['active'] and not s['skipped']]
            unwritten = [s for s in active if not s['positive'] and not s.get('card_redraw_count')]
            write_scene_prompts(folder, state, book, api, redraws + unwritten, total=len(active))
            for group in state['groups']:
                scenes = [item for item in state['scenes'] if item['group'] == group['id']]
                for scene in scenes:
                    if scene['active']:
                        if not scene['candidates']:
                            enqueue(state, scene, state['settings']['candidate_count'])
                        paint_scene(folder, state, comfy, scene, stop)
                passed = sum(bool(scene['selected']) for scene in scenes if scene['active'])
                for scene in scenes:
                    if passed >= group['target']:
                        break
                    if scene['active']:
                        continue
                    update(folder, state, 'planning', '正在为备用场景撰写提示词')
                    scene.update(planner.choose_prompts(api, [scene], book, state['cards'], state['settings'])[scene['id']])
                    scene['active'] = True
                    enqueue(state, scene, state['settings']['candidate_count'])
                    paint_scene(folder, state, comfy, scene, stop)
                    passed += bool(scene['selected'])
        else:
            write_scene_prompts(folder, state, book, api, redraws)
            scope = set(rerender_ids) if rerender_ids is not None else None
            for scene in state['scenes']:
                if scene['active'] and (scope is None or scene['id'] in scope):
                    paint_scene(folder, state, comfy, scene, stop)
        check_cancelled(stop)
        review_hq(folder, state, stop)
        check_cancelled(stop)
        if state.get('rerender_scope') == 'scene':
            state.pop('rerender_ids', None)
            state.pop('rerender_counts', None)
            state.pop('rerender_scope', None)
            state.update(status='ready', operation='idle')
            update(folder, state, 'complete', '本幕重绘完成，候选图已追加。')
            return
        update(folder, state, 'export', '正在导出带图 EPUB')
        finished_book(folder, state, book, stop)
    except TaskCancelled:
        pass
    except Exception as error:
        if state is None or stop.is_set():
            return
        state['status'] = 'error'
        message = str(error) or type(error).__name__
        if key:
            message = message.replace(key, '[API Key]')
        update(folder, state, state['stage'], message)
    finally:
        finish_job(folder, state, stop, review_ready)


def finish_job(folder, state, stop, review_ready):
    with LOCK:
        if JOBS.get(folder.name) is not stop:
            return
        if state is None or not stop.is_set() or state['status'] == 'ready':
            try:
                if review_ready:
                    state.update(status='review_cards', operation='review_cards')
                    update(folder, state, 'cards', '分析完成，可以检查角色卡。')
            finally:
                JOBS.pop(folder.name)
            return
    finish_stop(folder, state, stop.pause)


def pending_candidates(state):
    return [item for scene in state['scenes'] for item in scene['candidates']
            if item['status'] in {'waiting', 'submitted'}]


def finish_stop(folder, state, pause):
    warnings = []
    message = None
    try:
        for candidate in pending_candidates(state):
            if not candidate.get('prompt_id'):
                continue
            try:
                if settle_candidate(folder, state, ComfyAPI(state['settings']), candidate):
                    continue
            except (ProviderError, ValueError) as error:
                warnings.append(str(error))
                continue
            candidate.update(status='waiting', attempts=0)
            candidate.pop('error', None)

        state['status'] = 'paused' if pause else 'canceled'
        message = '已暂停任务，可以修改角色卡。' if pause else '已取消任务，已完成的进度已保留。'
        if pause:
            if warnings:
                message += f'\n无法确认 ComfyUI 已停止。{warnings[0]} 已保留该请求供恢复时处理。'
        elif warnings:
            message += f'\n无法确认 ComfyUI 已停止。{warnings[0]} 可以重试取消。'
        elif state['operation'] == 'rerender':
            skipped = set(state.pop('rerender_skipped', []))
            redraw_ids = state.pop('rerender_ids', [])
            state.pop('rerender_counts', None)
            single_scene = state.pop('rerender_scope', None) == 'scene'
            for scene in state['scenes']:
                if single_scene and scene['id'] not in redraw_ids:
                    continue
                if scene['id'] in skipped:
                    scene['skipped'] = True
                scene.pop('vision_job', None)
                previous_selection = scene.pop('selection_before_card_redraw', None)
                if not scene['selected'] and previous_selection:
                    scene['selected'] = previous_selection
                scene['candidates'] = [item for item in scene['candidates']
                                       if item['status'] not in {'waiting', 'submitted'}]
            state.update(status='ready', operation='idle')
            message = '已取消重绘，已完成的候选图和导出文件已保留。'
    finally:
        with LOCK:
            try:
                if message is not None:
                    update(folder, state, 'paused' if pause else 'canceled', message)
            finally:
                JOBS.pop(folder.name, None)


def request_stop(folder, state, pause):
    job = JOBS.get(folder.name)
    info = summary(state)
    if not info['can_pause_to_edit' if pause else 'can_cancel']:
        return
    if job is not None and state['status'] == 'running':
        job.pause = pause
        job.set()
        return
    # Replacing the queued worker's token prevents it from claiming this project.
    stop = JobStop()
    stop.pause = pause
    stop.set()
    JOBS[folder.name] = stop
    if any(candidate.get('prompt_id') for candidate in pending_candidates(state)):
        threading.Thread(target=finish_stop, args=(folder, state, pause), daemon=True).start()
    else:
        finish_stop(folder, state, pause)


def start(folder, state, key):
    state['settings'].pop('vision', None)
    stop = JobStop()
    state['status'] = 'queued'
    update(folder, state, 'queue', '已加入本地任务队列')
    JOBS[state['id']] = stop
    WORKER.submit(run, folder, key or os.environ.get('OPENAI_API_KEY', ''), stop)


def summary(state):
    job = JOBS.get(state['id'])
    status = state['status']
    stage = state['stage']
    message = state['message']
    if job is not None and job.is_set() and status != 'ready':
        status = 'pausing' if job.pause else 'canceling'
        stage = status
        message = '正在暂停任务并保存进度。' if job.pause else '正在停止任务并保存已完成的进度。'
    elif status in {'running', 'queued'} and job is None:
        status = 'paused'
    candidates = [item for scene in state['scenes'] for item in scene['candidates'] if current_candidate(scene, item)]
    progress = [sum(item['status'] == 'done' for item in candidates), len(candidates),
                sum(item['status'] == 'failed' for item in candidates)]
    retry_cancel = status == 'canceled' and job is None and any(item.get('prompt_id') for item in pending_candidates(state))
    can_cancel = status in {'queued', 'running', 'paused', 'error'} or retry_cancel
    can_edit_cards = status in {'paused', 'error', 'canceled'} and bool(state['cards'])
    can_pause_to_edit = job is not None and status in {'running', 'queued'} and bool(state['cards'])
    return {**{key: state[key] for key in ('id', 'chapter_count', 'exports', 'operation')},
            'project_name': state.get('project_name', ''), 'source_format': state.get('source_format', 'epub'),
            'status': status, 'stage': stage, 'message': message, 'progress': progress, 'can_cancel': can_cancel,
            'can_edit_paused_cards': can_edit_cards,
            'can_edit_cards': can_edit_cards or (job is None and status == 'ready' and bool(state['cards'])), 'can_pause_to_edit': can_pause_to_edit,
            'can_merge_cards': job is None and status in {'review_cards', 'paused', 'error', 'canceled', 'ready'}
                               and len(state['cards']) > 1,
            'can_edit_prompts': job is None and status != 'imported',
            'can_delete': job is None}


def diagnostic_files(folder):
    return [name for name in (SCENE_ERROR_LOG, SCENE_RESPONSE_LOG) if (folder / name).is_file()]


def details(folder, state):
    book = read(folder, 'book.json')
    texts = {p['id']: p['text'] for chapter in book['chapters'] for p in chapter['paragraphs']}
    scenes = sorted((s for s in state['scenes'] if s['active']),
                    key=lambda s: (s['chapter'], int(s['anchor'].split('p')[1])))
    cards = {key: {**card, 'traits': planner.original_card_traits(card),
                   'appearance': planner.card_appearance(card),
                   'wardrobe': wardrobe.normalize(card.get('wardrobe', {}))}
             for key, card in state['cards'].items()}
    last_redraw = state.get('last_redraw')
    if last_redraw and state['exports'] and last_redraw['export'] == state['exports'][0]['filename']:
        last_redraw = None
    output = {**summary(state), 'settings': project_settings(state['settings']), 'cards': cards, 'scenes': [],
              'wardrobe_groups': wardrobe.DEFAULT_GROUPS, 'last_redraw': last_redraw}
    output['hq_warning'] = state.get('hq_warning', '')
    output['settings_source'] = state.get('settings_source', 'initial')
    output['scene_logs'] = diagnostic_files(folder)
    if output['source_format'] == 'txt' and output['status'] == 'imported':
        output['chapter_preview'] = {'detected': state.get('chapter_titles_detected', False),
                                     'titles': [chapter['title'] for chapter in book['chapters']]}
    groups = state.get('groups', [])
    output['target'] = sum(group['target'] for group in groups)
    if groups:
        active_counts = Counter(scene['group'] for scene in scenes)
        exceptions = []
        for group in groups:
            skipped = group.get('skipped_scenes', 0)
            missing = max(0, group['target'] - active_counts[group['id']])
            if skipped or missing:
                exceptions.append({'group': group['id'] + 1, 'first': group.get('first_chapter'),
                                   'last': group.get('last_chapter'), 'skipped': skipped, 'missing': missing})
        output['scene_exceptions'] = exceptions
        if state['settings']['mode'] == 'chapter':
            output['chapters_below_scene_target'] = [row['group'] for row in exceptions if row['missing']]
    for scene in scenes:
        row = {**scene, 'text': texts[scene['anchor']][:2000],
               'chapter_title': book['chapters'][scene['chapter']]['title']}
        if any(scene.get('plot_items', {}).values()):
            styling = planner.scene_styling(scene, cards,
                                            replace_plot_clothing=output['settings']['replace_plot_clothing'])
            row['plot_status'] = {key: value['plot'] for key, value in styling.items() if value['plot']}
        winner = hq_winner(scene) if output['settings']['hq_enabled'] else None
        row['hq_recommended'] = winner['id'] if winner else None
        output['scenes'].append(row)
    return output


def instance_id():
    return hashlib.sha256(f'{ROOT}\0{DATA}'.encode()).hexdigest()


class DesktopServer(ThreadingHTTPServer):
    def __init__(self, *args, **kwargs):
        self.instance = instance_id()
        self.tabs = {}
        self.deadline = None
        self.active = 0
        self.stopping = False
        self.keep_alive = False
        super().__init__(*args, **kwargs)

    def touch(self, tab, event):
        now = time.monotonic()
        if event == 'close':
            self.tabs.pop(tab, None)
        else:
            self.tabs[tab] = now + 180
        self.deadline = now + 5

    def service_actions(self):
        if self.keep_alive or self.stopping or self.deadline is None or not LOCK.acquire(False):
            return
        try:
            now = time.monotonic()
            self.tabs = {key: expiry for key, expiry in self.tabs.items() if expiry > now}
            if self.tabs or now < self.deadline or self.active or JOBS or PROJECT_DELETIONS:
                return
            self.stopping = True
        finally:
            LOCK.release()
        # shutdown waits for serve_forever, so it must run on another thread.
        threading.Thread(target=self.shutdown, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def dispatch(self, method):
        if not isinstance(self.server, DesktopServer):
            return method()
        with LOCK:
            if self.server.stopping:
                return self.json_reply({'error': '程序正在退出。'}, 503)
            self.server.active += 1
        try:
            return method()
        finally:
            with LOCK:
                self.server.active -= 1

    def do_GET(self):
        self.dispatch(self.get_request)

    def do_POST(self):
        self.dispatch(self.post_request)


    def log_message(self, format, *args):
        pass

    def reply(self, code, content, mime):
        self.send_response(code)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(content)

    def json_reply(self, value, code=200):
        self.reply(code, json.dumps(value, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')

    def file_reply(self, path, download=None):
        if not path.is_file():
            return self.json_reply({'error': '文件不存在。'}, 404)
        try:
            source = path.open('rb')
        except FileNotFoundError:
            return self.json_reply({'error': '文件不存在。'}, 404)
        with source:
            self.send_response(200)
            self.send_header('Content-Type', mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
            self.send_header('Content-Length', str(os.fstat(source.fileno()).st_size))
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Cache-Control', 'no-store')
            if download:
                self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(download))
            self.end_headers()
            shutil.copyfileobj(source, self.wfile)

    def allowed(self):
        address = self.headers.get('Host')
        port = self.server.server_port
        return address in {f'127.0.0.1:{port}', f'localhost:{port}'}

    def get_request(self):
        if not self.allowed():
            return self.json_reply({'error': '请使用本机地址访问。'}, 403)
        path = urlsplit(self.path).path
        if path == '/api/instance' and isinstance(self.server, DesktopServer):
            with LOCK:
                if self.server.deadline is not None:
                    self.server.deadline = time.monotonic() + 15
            return self.json_reply({'instance': self.server.instance})
        if path == '/' and isinstance(self.server, DesktopServer):
            with LOCK:
                self.server.deadline = time.monotonic() + 180
        if path in {'/', '/app.js', '/wardrobe.js', '/style.css'}:
            return self.file_reply(STATIC / ('index.html' if path == '/' else path[1:]))
        if path == '/api/projects':
            with LOCK:
                return self.json_reply([summary(json.loads(file.read_text(encoding='utf-8')))
                                        for file in sorted(DATA.glob('*/project.json'), reverse=True)
                                        if re.fullmatch(r'[a-f0-9]{32}', file.parent.name)])
        match = re.fullmatch(r'/api/projects/([a-f0-9]{32})(?:/(.*))?', path)
        if not match:
            return self.json_reply({'error': '页面不存在。'}, 404)
        project, tail = match.groups()
        folder = DATA / project
        with LOCK:
            if not (folder / 'project.json').is_file():
                return self.json_reply({'error': '项目不存在。'}, 404)
            state = read(folder)
            if tail is None:
                value = details(folder, state)
            elif tail == 'progress':
                value = summary(state)
                value['scene_logs'] = diagnostic_files(folder)
        if tail is None or tail == 'progress':
            return self.json_reply(value)
        if re.fullmatch(r'images/[a-f0-9]{32}\.(png|jpg)', tail):
            return self.file_reply(folder / tail)
        if tail in {SCENE_ERROR_LOG, SCENE_RESPONSE_LOG}:
            return self.file_reply(folder / tail, tail)
        if tail in {item['filename'] for item in state['exports']}:
            return self.file_reply(folder / tail, f'project-{project[:8]}-{tail}')
        return self.json_reply({'error': '文件不存在。'}, 404)

    def payload(self, limit):
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= limit:
            raise ValueError('请求没有内容或文件超过大小上限。')
        return self.rfile.read(length)

    def post_request(self):
        if not self.allowed() or self.headers.get('Origin') not in {None, 'http://' + self.headers.get('Host', '')}:
            return self.json_reply({'error': '请从本机应用页面发起操作。'}, 403)
        path = urlsplit(self.path).path
        try:
            tab = re.fullmatch(r'/api/tabs/([a-f0-9]{32})/(ping|close)', path)
            if tab and isinstance(self.server, DesktopServer):
                with LOCK:
                    self.server.touch(*tab.groups())
                return self.json_reply({})
            if path == '/api/import':
                source_format = {'application/epub+zip': 'epub', 'text/plain': 'txt'}.get(
                    self.headers.get_content_type())
                if source_format is None:
                    raise ValueError('请选择 EPUB 或 TXT 文件。')
                state = create_project(self.payload(120 * 1024 * 1024), source_format=source_format)
                return self.json_reply(summary(state), 201)
            match = re.fullmatch(
                r'/api/projects/([a-f0-9]{32})/'
                r'(start|reset-defaults|resume|pause|cancel|new-task|rename|delete|cards|merge-characters|prompt-settings|workflow|diagnostics|preview-character|preview-outfit|preview-wardrobe|generate-wardrobe|generate|rerender|scene|hq|hq-test|hq-settings|apply-hq|export)',
                path)
            if not match:
                return self.json_reply({'error': '页面不存在。'}, 404)
            if self.headers.get_content_type() != 'application/json':
                raise ValueError('需要 JSON 请求。')
            project, action = match.groups()
            folder = DATA / project
            body = json.loads(self.payload(3 * 1024 * 1024))
            if not isinstance(body, dict):
                raise ValueError('请求格式无效。')
            key = body.get('key', '')
            if not isinstance(key, str) or len(key) > 4096:
                raise ValueError('API Key 格式无效。')
            if action == 'hq-test':
                try:
                    return self.json_reply(scoring_client.health(body.get('hq_url')))
                except scoring_client.Unavailable as exc:
                    return self.json_reply({'error': str(exc)}, 502)
            if action == 'hq':
                if not (folder / 'project.json').is_file():
                    return self.json_reply({'error': '项目不存在。'}, 404)
                return self.json_reply(fill_hq(folder))
            if action == 'new-task':
                return self.new_task(folder)
            if action == 'preview-character':
                return self.preview_character(folder, body)
            if action in {'generate-wardrobe', 'preview-outfit'}:
                return self.generate_wardrobe(folder, body, key.strip(), preview=action == 'preview-outfit')
            if action == 'delete':
                return self.delete_project(folder, body)
            with LOCK:
                if not (folder / 'project.json').is_file():
                    return self.json_reply({'error': '项目不存在。'}, 404)
                state = read(folder)
                if action in {'pause', 'cancel'}:
                    request_stop(folder, state, pause=action == 'pause')
                    return self.json_reply(summary(state))
                if project in JOBS:
                    return self.json_reply({'error': '当前项目还在批量运行。'}, 409)
                if action == 'hq-settings':
                    config = change_hq(state, body)
                    save(folder, state)
                    return self.json_reply(config)
                if action == 'reset-defaults':
                    if state['status'] != 'imported':
                        raise ValueError('只能在分析小说前恢复初始设置。')
                    (DATA / 'defaults.json').unlink(missing_ok=True)
                    diagnostics = state['settings'].get('log_raw_scene_responses', False)
                    state['settings'] = {**DEFAULTS, 'log_raw_scene_responses': diagnostics}
                    state['settings_source'] = 'initial'
                    save(folder, state)
                    return self.json_reply(details(folder, state))
                if action == 'start':
                    if state['status'] != 'imported':
                        raise ValueError('这个项目已经启动。可以恢复或重绘。')
                    state['settings'] = clean_settings(body.get('settings', {}))
                    state['operation'] = 'analyze'
                    start(folder, state, key.strip())
                    try:
                        warning = remember_defaults(state['settings'])
                    except OSError:
                        warning = '任务已启动，但无法保存下次导入的设置，请检查数据目录。'
                    return self.json_reply({**summary(state), 'defaults_warning': warning})
                elif action == 'resume':
                    if summary(state)['status'] not in {'paused', 'error', 'canceled'}:
                        raise ValueError('当前没有可恢复的任务。')
                    connection = body.get('settings', {})
                    settings = dict(state['settings'])
                    for name in ('api_url', 'api_model', 'comfy_url', *PROMPT_CONCURRENCY_SETTINGS, *ANALYSIS_SETTINGS):
                        if name in connection:
                            settings[name] = connection[name]
                    settings = clean_settings(settings)
                    if state['operation'] == 'initial' and not any(s['candidates'] for s in state['scenes']):
                        state['operation'] = 'analyze'
                    if state['operation'] != 'analyze':
                        ComfyAPI(settings).require_workflow()
                    if 'cards' in body or 'redraw_cards' in body:
                        self.edit_paused_cards(state, body)
                    old_comfy_url = state['settings']['comfy_url']
                    if old_comfy_url != settings['comfy_url']:
                        for candidate in pending_candidates(state):
                            if candidate.get('prompt_id'):
                                candidate.setdefault('comfy_url', old_comfy_url)
                    state['settings'] = settings
                    start(folder, state, key.strip())
                elif action == 'merge-characters':
                    if not summary(state)['can_merge_cards']:
                        raise ValueError('请在可编辑角色卡的状态下合并角色。')
                    changed = self.edit_cards(state, body.get('cards', {}))
                    if state['operation'] not in {'analyze', 'review_cards'}:
                        schedule_card_redraws(state, changed)
                    merge_character(state, body.get('source'), body.get('target'))
                    save(folder, state)
                elif action == 'prompt-settings':
                    if not summary(state)['can_edit_prompts']:
                        raise ValueError('请暂停任务后修改提示词设置。')
                    apply_prompt_settings(state, body)
                    save(folder, state)
                elif action == 'workflow':
                    comfy = ComfyAPI({**state['settings'], 'workflow': body.get('workflow')})
                    comfy.require_workflow()
                    state['settings']['workflow_name'] = upload_name(body.get('workflow_name', ''))
                    state['settings']['workflow'] = comfy.workflow
                    save(folder, state)
                    return self.json_reply({'workflow': comfy.workflow})
                elif action == 'diagnostics':
                    enabled = body.get('log_raw_scene_responses')
                    if type(enabled) is not bool:
                        raise ValueError('模型回复记录开关必须为勾选或取消勾选。')
                    state['settings']['log_raw_scene_responses'] = enabled
                    save(folder, state)
                    return self.json_reply({'log_raw_scene_responses': enabled})
                elif action == 'preview-wardrobe':
                    card = self.wardrobe_card(state, body)
                    result = wardrobe_import.preview(body.get('text'), body.get('wardrobe'), card.get('original_clothes', []),
                                                     body.get('resolutions', {}))
                    return self.json_reply(result)
                elif action in {'cards', 'generate'}:
                    if action == 'cards' and body.get('redraw_changes') is True:
                        if state['status'] != 'ready':
                            raise ValueError('请在全书出图完成后使用改卡重绘。')
                        changed = self.edit_cards(state, body.get('cards', {}))
                        ids = [scene['id'] for scene in state['scenes']
                               if scene['active'] and not scene['skipped'] and changed.intersection(scene['cast'])]
                        if ids:
                            self.rerender(folder, state, {'ids': ids, 'count': state['settings']['candidate_count']},
                                          key.strip(), card_edit=True)
                        else:
                            save(folder, state)
                        return self.json_reply({**summary(state), 'redraw_count': len(ids)})
                    if action == 'cards' and state['status'] == 'ready':
                        self.edit_cards(state, body.get('cards', {}))
                    elif action == 'cards' and state['status'] != 'review_cards':
                        self.edit_paused_cards(state, body)
                    else:
                        if state['status'] != 'review_cards':
                            raise ValueError('请先完成小说分析并检查角色卡。')
                        if action == 'generate':
                            if not any(scene['active'] for scene in state['scenes']):
                                raise ValueError('没有可绘制的场景，请调整设置后开始新任务。')
                            ComfyAPI(state['settings']).require_workflow()
                        self.edit_cards(state, body.get('cards', {}))
                    if action == 'generate':
                        for scene in state['scenes']:
                            scene.update(positive='', negative='')
                            scene.pop('people', None)
                        state['operation'] = 'render_initial'
                        start(folder, state, key.strip())
                    else:
                        save(folder, state)
                elif action == 'apply-hq':
                    if state['status'] != 'ready':
                        raise ValueError('请等生成任务完成。')
                    changed = apply_hq(state)
                    if changed:
                        save(folder, state)
                    return self.json_reply({'changed': changed})
                elif action == 'scene':
                    self.edit_scene(folder, state, body)
                elif action == 'rename':
                    name = body.get('name')
                    if not isinstance(name, str) or len(name.strip()) > 60 or re.search(r'[\x00-\x1f\x7f]', name):
                        raise ValueError('项目名称请输入最多 60 个字符的单行文字。')
                    state['project_name'] = name.strip()
                    save(folder, state)
                elif action == 'rerender':
                    self.rerender(folder, state, body, key.strip())
                elif action == 'export':
                    if not state['exports']:
                        raise ValueError('请先完成首轮生成。')
                    finished_book(folder, state, read(folder, 'book.json'))
                return self.json_reply(summary(state))
        except (ValueError, KeyError, IndexError, TypeError, zipfile.BadZipFile, ExpatError) as error:
            return self.json_reply({'error': str(error) or '文件或请求格式无效。'}, 400)
        except ProviderError as error:
            return self.json_reply({'error': str(error)}, 502)
        except OSError as error:
            return self.json_reply({'error': str(error)}, 500)

    def delete_project(self, folder, body):
        project = folder.name
        if body.get('confirm') != project:
            raise ValueError('请确认要删除的项目。')
        pending = DATA / f'.deleted-{project}'
        marker = pending.with_suffix('.pending')
        with LOCK:
            if project in JOBS:
                return self.json_reply({'error': '项目正在运行，请等待任务结束，或先暂停或取消任务。'}, 409)
            if project in PROJECT_DELETIONS:
                return self.json_reply({'error': '项目正在删除，请稍候。'}, 409)
            if pending.exists() or pending.is_symlink():
                if folder.exists():
                    raise ValueError('待清理目录与当前项目发生冲突，无法删除。')
                check_project_directory(pending)
            elif (folder / 'project.json').is_file():
                check_project_directory(folder)
                if marker.exists() or marker.is_symlink():
                    if marker.is_symlink() or not marker.is_file() or marker.read_text(encoding='ascii') != project:
                        raise ValueError('删除记录路径已被占用，无法删除。')
                else:
                    with marker.open('x', encoding='ascii') as record:
                        record.write(project)
                try:
                    folder.rename(pending)
                except OSError:
                    marker.unlink(missing_ok=True)
                    raise
            else:
                if not marker.is_symlink() and marker.is_file() and marker.read_text(encoding='ascii') == project:
                    marker.unlink()
                return self.json_reply({'deleted': True})
            PROJECT_DELETIONS.add(project)
        try:
            purge_deleted_project(pending)
        except OSError:
            return self.json_reply({'error': '项目已移出列表。关闭正在使用项目文件的窗口后，可重试清理。'}, 500)
        finally:
            with LOCK:
                PROJECT_DELETIONS.discard(project)
        return self.json_reply({'deleted': True})

    def new_task(self, folder):
        with LOCK:
            if not (folder / 'project.json').is_file():
                return self.json_reply({'error': '项目不存在。'}, 404)
            source = read(folder)
            info = summary(source)
            empty_review = info['status'] == 'review_cards' and not any(s['active'] for s in source['scenes'])
            if not empty_review and info['status'] != 'canceling' and info['stage'] != 'canceled':
                return self.json_reply({'error': '请先取消当前任务。'}, 409)
            previous_settings = project_settings(source['settings'])
            settings = reusable_settings(previous_settings)
        return self.json_reply(summary(create_project(folder, settings)), 201)

    def preview_character(self, folder, body):
        with LOCK:
            if folder.name in JOBS:
                return self.json_reply({'error': '当前项目正在运行，请等待。'}, 409)
            if not (folder / 'project.json').is_file():
                return self.json_reply({'error': '项目不存在。'}, 404)
            state = read(folder)
        card = self.wardrobe_card(state, body)
        candidate = preview_candidate(state['settings'], card, body)
        comfy = ComfyAPI(state['settings'])
        job = comfy.submit(candidate, 'character-preview', preview=True)
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            result = comfy.result(job)
            if result is not None:
                data, mime = result
                return self.reply(200, data, mime)
            time.sleep(.5)
        raise ProviderError('角色预览等待超时，请检查 ComfyUI 队列。')

    def wardrobe_card(self, state, body):
        if state['status'] != 'review_cards' and not summary(state)['can_edit_cards']:
            raise ValueError('请在检查角色卡时生成或导入服装。')
        person = body.get('character')
        if not isinstance(person, str) or person not in state['cards']:
            raise ValueError('找不到指定的角色。')
        return state['cards'][person]

    def generate_wardrobe(self, folder, body, key, *, preview=False):
        with LOCK:
            if not (folder / 'project.json').is_file():
                return self.json_reply({'error': '项目不存在。'}, 404)
            if folder.name in JOBS:
                return self.json_reply({'error': '当前项目正在运行，请等待。'}, 409)
            state = read(folder)
            card = self.wardrobe_card(state, body)
            connection = body.get('settings', {})
            if not isinstance(connection, dict):
                raise ValueError('文本 API 连接设置无效。')
            settings = clean_settings({**state['settings'], **{name: connection[name] for name in
                                       ('api_url', 'api_model') if name in connection}})
        saved = card.get('override') or {'traits': planner.original_card_traits(card), 'tag': ''}
        appearance = planner.card_override(body.get('appearance', saved))
        api = TextAPI(settings, key or os.environ.get('OPENAI_API_KEY', ''))
        try:
            if preview:
                result = wardrobe_import.design_preview_outfit(api, card['name'], appearance, body.get('previous', []))
            else:
                result = wardrobe_import.generate(api, card['name'], appearance, body.get('wardrobe'),
                                                  card.get('original_clothes', []), body.get('preferences', ''))
        except ProviderError as error:
            if error.status == 401:
                raise ProviderError(f'文本模型鉴权失败，请检查 API Key 是否与当前 API 地址匹配。{error}', 401) from None
            raise
        return self.json_reply(result)

    def edit_cards(self, state, changes):
        if not isinstance(changes, dict) or changes.keys() - state['cards'].keys():
            raise ValueError('包含未知角色或角色卡格式无效。')
        changed = set()
        for key, change in changes.items():
            card = state['cards'][key]
            if not isinstance(change, dict) or not {'tag', 'traits'} <= change.keys() <= {'tag', 'traits', 'wardrobe'}:
                raise ValueError(f'{card["name"]}：角色卡格式无效。')
            try:
                override = planner.card_override(change)
                if 'wardrobe' in change:
                    previous = wardrobe.normalize(card.get('wardrobe', {}))
                    updated = wardrobe.clean(change['wardrobe'], card.get('original_clothes', []))
                    if previous != updated:
                        card['wardrobe'] = updated
                        if previous['enabled'] or updated['enabled']:
                            changed.add(key)
                            for scene in state['scenes']:
                                scene.get('looks', {}).pop(key, None)
            except ValueError as error:
                raise ValueError(f'{card["name"]}：{error}') from None
            original = {'traits': planner.original_card_traits(card), 'tag': ''}
            if override != card.get('override', original):
                changed.add(key)
                if override == original:
                    card.pop('override', None)
                else:
                    card['override'] = override
        return changed

    def edit_paused_cards(self, state, body):
        if not summary(state)['can_edit_paused_cards']:
            raise ValueError('请先暂停任务并等角色卡生成后再编辑。')
        redraw = body.get('redraw_cards', [])
        if not isinstance(redraw, list) or any(not isinstance(key, str) or key not in state['cards'] for key in redraw):
            raise ValueError('包含未知的重绘角色。')
        changed = self.edit_cards(state, body.get('cards', {}))
        if state['operation'] != 'analyze':
            schedule_card_redraws(state, changed.union(redraw))

    def edit_scene(self, folder, state, body):
        scene = next((item for item in state['scenes'] if item['active'] and item['id'] == body.get('id')), None)
        if scene is None:
            raise ValueError('场景不存在。')
        if body.get('unlock') is True:
            scene.pop('manual_selection', None)
        if 'selected' in body:
            image = next((item for item in scene['candidates'] if item['id'] == body['selected']
                          and item['status'] == 'done'), None)
            if image is None:
                raise ValueError('候选图不存在或尚未完成。')
            scene['selected'], scene['skipped'] = image['id'], False
            scene['manual_selection'] = True
        if 'skipped' in body:
            scene['skipped'] = bool(body['skipped'])
        self.edit_scene_prompt(state, scene, body)
        save(folder, state)

    def edit_scene_prompt(self, state, scene, body):
        edited_prompt = 'positive' in body or 'negative' in body
        if edited_prompt:
            for field in ('positive', 'negative'):
                if field in body:
                    scene[field] = prompt_text(body[field])
            scene['manual_prompt'] = True
            scene.pop('rewrite_manual_prompt', None)
        if 'people' in body:
            scene['people'] = planner.cast_directions(body['people'], scene['cast'])
        if 'looks' in body:
            scene['looks'] = wardrobe.manual_looks(scene, state['cards'], body['looks'])
        if 'plot_items' in body:
            scene['plot_items'] = planner.edit_plot_items(scene, state['cards'], body['plot_items'])
        if 'clothing' in body:
            clothing = body['clothing']
            if not isinstance(clothing, dict) or clothing.keys() - set(scene['cast']):
                raise ValueError('服装描述包含未知角色。')
            edited = {}
            for key, value in clothing.items():
                if state['cards'][key].get('wardrobe', {}).get('enabled'):
                    raise ValueError('启用自定义衣柜的角色请通过本幕搭配编辑服装。')
                edited[key] = {'text': planner.clothing_text(value), 'manual': True}
            scene.setdefault('clothing', {}).update(edited)
            for key in edited:
                scene.get('looks', {}).pop(key, None)
        if (edited_prompt and scene.get('card_redraw_count') and not needs_cast_refresh(scene, state['cards'])
                and not any(item['status'] in {'waiting', 'submitted'} for item in scene['candidates'])):
            scene.pop('card_redraw_count')
            scene.pop('preserve_cast_directions', None)

    def rerender(self, folder, state, body, key, *, card_edit=False):
        if state['status'] != 'ready':
            raise ValueError('请先完成首轮生成或恢复任务。')
        ComfyAPI(state['settings']).require_workflow()
        ids, count = body.get('ids'), body.get('count')
        if not isinstance(ids, list) or not ids or any(not isinstance(scene_id, str) for scene_id in ids) \
                or type(count) is not int or not 1 <= count <= 20:
            raise ValueError('请勾选需要重绘的场景，并填写每幕 1～20 张。')
        scenes = [s for s in state['scenes'] if s['active'] and s['id'] in ids]
        if len(scenes) != len(set(ids)):
            raise ValueError('有一个场景不存在。')
        scope = body.get('scope', 'batch')
        if scope not in ('batch', 'scene') or (scope == 'scene' and len(scenes) != 1):
            raise ValueError('单幕重绘只能选择一幕。')
        edits = body.get('edits', {})
        if not isinstance(edits, dict) or edits.keys() - set(ids):
            raise ValueError('重绘设置包含未知场景。')
        state['rerender_ids'] = list(dict.fromkeys(ids))
        state['rerender_counts'] = dict.fromkeys(state['rerender_ids'], count)
        if scope == 'scene':
            state['rerender_scope'] = scope
        else:
            state['rerender_skipped'] = [scene['id'] for scene in scenes if scene['skipped']]
        for scene in scenes:
            if scope == 'batch':
                scene['skipped'] = False
            edit = edits.get(scene['id'], {})
            if not isinstance(edit, dict):
                raise ValueError('重绘设置格式无效。')
            if edit:
                self.edit_scene_prompt(state, scene, edit)
                if edit.get('shuffle') is True:
                    looks = dict(scene.get('looks', {}))
                    for person in scene['cast']:
                        closet = state['cards'][person].get('wardrobe', {})
                        if closet.get('enabled') and closet['items']:
                            looks[person] = wardrobe.random_look(closet, looks.get(person))
                    scene['looks'] = looks
            if edit.get('detect_plot') is True:
                schedule_scene_redraw(state, scene, rewrite_manual=True)
            elif needs_cast_refresh(scene, state['cards']):
                schedule_scene_redraw(state, scene)
            if scene.get('card_redraw_count'):
                scene['card_redraw_count'] = count
            else:
                # Even with unchanged prompts, only this batch competes for HQ selection.
                scene['card_revision'] = scene.get('card_revision', 0) + 1
                if card_edit and scene['selected']:
                    scene['selection_before_card_redraw'] = scene['selected']
                enqueue(state, scene, count)
        state['operation'] = 'rerender'
        start(folder, state, key)


def same_instance(port):
    client = HTTPConnection('127.0.0.1', port, timeout=2)
    try:
        client.request('GET', '/api/instance')
        response = client.getresponse()
        if response.status != 200:
            return False
        data = json.loads(response.read(1024))
        return isinstance(data, dict) and data.get('instance') == instance_id()
    except (OSError, HTTPException, ValueError):
        return False
    finally:
        client.close()


def serve(server, no_browser):
    url = f'http://127.0.0.1:{server.server_port}'
    print(f'EPUB Illustrator is available at {url}', flush=True)
    if not no_browser:
        server.deadline = time.monotonic() + 180
        threading.Timer(0.4, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        os._exit(0)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8767)
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--keep-alive', action='store_true', help='关闭网页后继续运行')
    parser.add_argument('--data-dir', type=Path, default=DATA)
    args = parser.parse_args()
    DATA = args.data_dir.resolve()
    DATA.mkdir(parents=True, exist_ok=True)
    for pending in DATA.glob('.deleted-*'):
        if not pending.is_dir():
            continue
        try:
            purge_deleted_project(pending)
        except (OSError, ValueError) as error:
            print(f'待删除的项目文件暂时无法清理（{pending.name}）：{error}', flush=True)
    # On Windows SO_REUSEADDR can send new requests to stale copies of this app.
    server = DesktopServer(('127.0.0.1', args.port), Handler, bind_and_activate=False)
    server.keep_alive = args.keep_alive
    with server:
        if os.name == 'nt':
            server.allow_reuse_address = False
            server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            server.server_bind()
            server.server_activate()
        except OSError as exc:
            if same_instance(args.port):
                if not args.no_browser:
                    webbrowser.open(f'http://127.0.0.1:{args.port}')
                raise SystemExit(0)
            raise SystemExit(f'无法监听端口 {args.port}，请检查是否已启动小说插图。{exc}') from exc
        serve(server, args.no_browser)
