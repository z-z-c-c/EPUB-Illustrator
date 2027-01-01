import argparse
import copy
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
from collections import Counter, defaultdict
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import chain, islice
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, quote, urlsplit
from xml.parsers.expat import ExpatError

import epub
import form_inheritance
import form_wardrobe
import form_timeline
import project_upgrade
import tree_cards
import tree_editor
import tree_scenes
import identities
import novel_analysis
import analysis_tree
import planner
import prompt_language as lang
import txt_book
import scoring_client
import wardrobe
import wardrobe_import
from providers import (
    DEFAULT_LOG_RAW_SCENE_RESPONSES, DEFAULT_MANUAL_PROMPT_CONCURRENCY, DEFAULT_REASONING_EFFORT,
    MAX_PROMPT_CONCURRENCY,
    SCENE_ERROR_LOG, SCENE_RESPONSE_LOG, ANALYSIS_USAGE_LOG,
    SCENE_OUTPUT_BASE_TOKENS, SCENE_OUTPUT_TOKENS_PER_SCENE,
    ComfyAPI, ProviderError, ScenePromptError, TextAPI, base_url, parallel_batches, prompt_concurrency_mode, prompt_text,
)


ROOT = Path(__file__).resolve().parent
STATIC = ROOT / 'web'
DATA = ROOT / 'data'
WORKER = ThreadPoolExecutor(max_workers=1)
LOCK = threading.RLock()
JOBS = {}
PROJECT_DELETIONS = set()
DEFAULTS = {'api_url': 'https://api.openai.com/v1', 'api_model': '', 'reasoning_effort': DEFAULT_REASONING_EFFORT,
            'hq_enabled': True, 'hq_url': scoring_client.DEFAULT_URL,
            'unload_comfy': True, 'unload_scorer': True,
            'comfy_url': 'http://127.0.0.1:8188', 'mode': 'book', 'target': 12, 'group_size': 3,
            'candidate_count': 1, 'preferences': '', 'guide': '', 'guide_name': '',
            'prompt_language': 'prefer_en', 'translate_features': True,
            'workflow_name': '', 'prompt_skill': None, 'prompt_format': 'danbooru',
            'replace_plot_clothing': True, 'allow_model_clothing_exclusion': True,
            'allow_empty_scenes': True, 'prompt_concurrency_mode': 'auto',
            'allow_appearance_versions': True,
            'prompt_concurrency': DEFAULT_MANUAL_PROMPT_CONCURRENCY,
            'limit_scene_output': True,
            'scene_output_base_tokens': SCENE_OUTPUT_BASE_TOKENS,
            'scene_output_tokens_per_scene': SCENE_OUTPUT_TOKENS_PER_SCENE,
            'card_concurrency': 4, 'cards_per_batch': 12,
            'identity_concurrency': 4, 'identities_per_batch': 20,
            'log_raw_scene_responses': DEFAULT_LOG_RAW_SCENE_RESPONSES,
            'context_window': planner.DEFAULT_CONTEXT_WINDOW, 'context_window_unit': 'M',
            'tokens_per_han_char': planner.DEFAULT_TOKENS_PER_HAN_CHAR,
            'context_split_percent': planner.DEFAULT_CONTEXT_SPLIT_PERCENT,
            'analysis_batch_scene_limit': planner.DEFAULT_ANALYSIS_BATCH_SCENE_LIMIT, 'workflow': None,
            **dict.fromkeys(planner.AFFIX_FIELDS, ''), 'positive_prefix': planner.DEFAULT_POSITIVE_PREFIX}
ANALYSIS_SETTINGS = ('context_window', 'context_window_unit', 'tokens_per_han_char', 'context_split_percent',
                     'analysis_batch_scene_limit')
PROMPT_CONCURRENCY_SETTINGS = ('prompt_concurrency_mode', 'prompt_concurrency')
SCENE_OUTPUT_SETTINGS = ('limit_scene_output', 'scene_output_base_tokens', 'scene_output_tokens_per_scene')
CARD_SETTINGS = ('card_concurrency', 'cards_per_batch')
BATCH_CONCURRENCY_FIELDS = {'identity_audit': 'identity_concurrency', 'character_cards': 'card_concurrency'}
IDENTITY_SETTINGS = ('identity_concurrency', 'identities_per_batch')
TEXT_API_SETTINGS = ('api_url', 'api_model', 'reasoning_effort')
REMEMBER_FIELDS = ('hq_enabled', 'hq_url', 'unload_comfy', 'unload_scorer', *TEXT_API_SETTINGS, 'comfy_url', 'mode', 'target', 'group_size', 'candidate_count',
                   'allow_empty_scenes', 'allow_appearance_versions', 'preferences', 'guide', 'guide_name',
                   'prompt_skill', 'prompt_format', 'prompt_language', 'translate_features',
                   'replace_plot_clothing', 'allow_model_clothing_exclusion',
                   'workflow', 'workflow_name', *ANALYSIS_SETTINGS, *PROMPT_CONCURRENCY_SETTINGS, *CARD_SETTINGS,
                   *IDENTITY_SETTINGS,
                   *SCENE_OUTPUT_SETTINGS, *planner.AFFIX_FIELDS)
PERSON_REFERENCE = re.compile(r'(\bPerson[ \t]+|人物[ \t]*)([0-9]+)(?![0-9])', re.IGNORECASE)


class TaskCancelled(Exception):
    pass


class JobStop(threading.Event):
    def __init__(self):
        super().__init__()
        self.pause = False
        self.scene_limit = None
        self.concurrency = {}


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
    with LOCK:
        # A running worker owns a separate state snapshot. Preserve live edits on every save.
        job = JOBS.get(folder.name)
        if job and job.concurrency:
            state['settings'].update(job.concurrency)
        atomic(folder / 'project.json', json.dumps(state, ensure_ascii=False, indent=2).encode('utf-8'))


def read(folder, filename='project.json'):
    path = folder / filename
    if filename != 'project.json':
        return json.loads(path.read_text(encoding='utf-8'))
    with LOCK:
        raw = path.read_bytes()
        state = json.loads(raw)
        settings = state.get('settings', {})
        # Projects started before language selection must not acquire paid translation jobs.
        if state.get('status') != 'imported' and 'api_model' in settings and 'prompt_language' not in settings:
            settings.update(prompt_language='prefer_en', translate_features=False)
        if 'context_split_percent' in settings:
            settings['context_split_percent'] = planner.split_percent(settings['context_split_percent'])
        if project_upgrade.required(state):
            updated = project_upgrade.convert(state, project_settings(state['settings']))
            project_upgrade.backup(path, raw, atomic)
            save(folder, updated)
            return updated
        if 'form_tree_version' in state and not state.get('local_clothing_settings'):
            project_upgrade.localize_clothing_settings(state)
        cards = state.get('cards', {})
        linked = {key for key, card in cards.items()
                  if any(node.get('body_pinned') or 'body_trait_ids' in node
                         for node in card.get('form_tree', {}).get('forms', {}).values())}
        if linked:
            tree_cards.sync_bodies(cards, linked)
        return state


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
        state = {'id': project_id, 'form_tree_version': project_upgrade.VERSION, 'local_clothing_settings': True,
                 'chapter_count': len(book['chapters']), 'status': 'imported', 'stage': 'setup',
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
    settings['context_split_percent'] = planner.split_percent(settings['context_split_percent'])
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


def positive_integer(value, label):
    if type(value) is not int or value < 1:
        raise ValueError(f'{label}须填写正整数。')
    return value


def batch_concurrency(value, label):
    if type(value) is not int or not 1 <= value <= MAX_PROMPT_CONCURRENCY:
        raise ValueError(f'{label}须填写 1～{MAX_PROMPT_CONCURRENCY} 的整数。')
    return value


def validate_scene_output_settings(settings):
    if type(settings['limit_scene_output']) is not bool:
        raise ValueError('限制撰写提示词的输出上限必须为勾选或取消勾选。')
    base = settings['scene_output_base_tokens']
    if type(base) is not int or base < 0:
        raise ValueError('首轮输出基础开销须填写非负整数。')
    positive_integer(settings['scene_output_tokens_per_scene'], '首轮输出每幕开销')


def validate_reasoning_effort(value):
    if value not in ('', 'none', 'low', 'medium', 'high', 'max'):
        raise ValueError('文本模型思考强度无效。')


def clean_settings(value):
    settings = project_settings(value)
    validate_reasoning_effort(settings['reasoning_effort'])
    lang.validate_settings(settings)
    if lang.chinese(settings) and 'positive_prefix' not in value:
        settings['positive_prefix'] = lang.ZH_PREFIX
    settings['prompt_skill'] = clean_prompt_skill(settings['prompt_skill'])
    settings['prompt_concurrency'] = prompt_concurrency(settings['prompt_concurrency'])
    for field, label in (('card_concurrency', '整理角色卡并发'), ('identity_concurrency', '角色称谓核对并发')):
        settings[field] = batch_concurrency(settings[field], label)
    for field, label in (('cards_per_batch', '每批角色卡数'), ('identities_per_batch', '每批核对角色数'),
                         ('analysis_batch_scene_limit', '每批分析幕数上限')):
        settings[field] = positive_integer(settings[field], label)
    validate_scene_output_settings(settings)
    if type(settings['allow_empty_scenes']) is not bool:
        raise ValueError('允许 AI 留空场景必须为勾选或取消勾选。')
    if type(settings['allow_appearance_versions']) is not bool:
        raise ValueError('允许角色拥有多种形态必须为勾选或取消勾选。')
    if type(settings['replace_plot_clothing']) is not bool:
        raise ValueError('剧情道具替换开关必须为勾选或取消勾选。')
    if type(settings['allow_model_clothing_exclusion']) is not bool:
        raise ValueError('允许模型排除服装必须为勾选或取消勾选。')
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


def legacy_analysis(folder, book):
    legacy_file = folder / 'analysis.json'
    legacy = read(folder, legacy_file.name) if legacy_file.exists() else {}
    remaining = {}
    # Checkpoints written by older versions use chapter and chunk indexes.
    legacy_chapters = {key.partition(':')[0] for key in legacy}
    for index, chapter in enumerate(book['chapters']):
        if str(index + 1) in legacy_chapters:
            remaining[index] = [paragraph for part, paragraphs in enumerate(planner.legacy_chunks(chapter['paragraphs']))
                                if f'{index + 1}:{part}' not in legacy for paragraph in paragraphs]
    return legacy, remaining


def analysis_requests(book, settings, remaining, supplement, **options):
    if supplement is None:
        return planner.analysis_batches(book, settings, remaining, **options)
    missing = list(supplement.items())
    return [batch for offset in range(0, len(missing), 4) for batch in planner.analysis_batches(
        book, settings, remaining, supplement=dict(missing[offset:offset + 4]), **options)]


def analysis_checkpoint_key(payload, attempt):
    content = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    if attempt:
        content = attempt.encode('ascii') + b'\0' + content
    return hashlib.sha256(content).hexdigest()


def analysis_scope(payload, attempt):
    return {'attempt': attempt,
            'targets': {str(ch['scene_group']): ch['group_target'] for ch in payload['chapters']},
            'spans': [[paragraph['id'], paragraph.get('offset', 0), len(paragraph['text'])]
                      for ch in payload['chapters'] for paragraph in ch['paragraphs']]}


def migrate_analysis_scopes(folder, state, book, cached, remaining, supplement):
    # Hash-only checkpoints can be matched using the settings that produced the requests.
    released = state.get('migrated_from') == project_upgrade.RELEASE
    unmatched = sum('analysis_scope' not in row and bool(row.get('supplement')) == (supplement is not None)
                    and not (released and row.get('supplement')) for row in cached.values())
    if not unmatched:
        return
    attempt = state.get('supplement_attempt') if supplement is not None else None
    covered = defaultdict(list)
    for row in cached.values():
        scope = row.get('analysis_scope')
        if scope is not None and scope['attempt'] == attempt and bool(row.get('supplement')) == (supplement is not None):
            for anchor, offset, length in scope['spans']:
                covered[anchor].append((offset, offset + length))
    changed = False
    previous_remaining = remaining if supplement is None else None
    layouts = ({'legacy_protocol': True}, {'previous_layout': True}, {'limit_scenes': False}, {})
    requests = chain.from_iterable(analysis_requests(book, state['settings'], previous_remaining, supplement, **layout)
                                   for layout in layouts)
    if released and supplement is None:
        backup = folder / 'project.before-form-tree.json'
        original = read(folder, backup.name)['settings'] if backup.exists() else state['settings']
        requests = project_upgrade.release_batches(book, original, remaining)
    for payload in requests:
        row = cached.get(analysis_checkpoint_key(payload, attempt))
        if row is None and payload.get('analysis_version') == 9:
            row = cached.get(analysis_checkpoint_key(dict(payload, analysis_version=8), attempt))
        if row is not None and 'analysis_scope' not in row:
            scope = analysis_scope(payload, attempt)
            if any(first < offset + length and offset < last for anchor, offset, length in scope['spans']
                   for first, last in covered.get(anchor, ())):
                continue
            if released:
                # Old fragments shared a quota. Reconcile their results together after loading.
                anchors = {pid for pid, _, _ in scope['spans']}
                if any(s['anchor'] not in anchors for s in row['scenes']):
                    raise ValueError('旧分析缓存中的场景不属于对应批次，已保留原文件。')
                scope.update(targets={}, released=True)
            row['analysis_scope'] = scope
            for anchor, offset, length in scope['spans']:
                covered[anchor].append((offset, offset + length))
            changed = True
            unmatched -= 1
            if not unmatched:
                break
    if unmatched and released:
        raise ValueError('无法核对旧分析缓存的分批范围，已保留原文件。请检查小说和原分析设置。')
    if changed:
        path = folder / 'analysis-batches.json'
        if released:
            project_upgrade.backup(path, path.read_bytes(), atomic)
        atomic(path, json.dumps(cached, ensure_ascii=False).encode('utf-8'))


def remaining_analysis(book, remaining, used_spans):
    unread = {}
    for index, chapter in enumerate(book['chapters']):
        paragraphs = []
        for paragraph in remaining.get(index, chapter['paragraphs']):
            anchor, text = paragraph['id'], paragraph['text']
            if anchor not in used_spans:
                paragraphs.append(paragraph)
                continue
            offset = paragraph.get('offset', 0)
            cursor, end = offset, offset + len(text)
            for first, last in sorted(used_spans[anchor]):
                if first >= end:
                    break
                if first > cursor:
                    paragraphs.append({**paragraph, 'offset': cursor, 'text': text[cursor - offset:first - offset]})
                cursor = max(cursor, last)
                if cursor >= end:
                    break
            if cursor < end:
                paragraphs.append({**paragraph, 'offset': cursor, 'text': text[cursor - offset:]})
        unread[index] = paragraphs
    return unread


def boundary_forms(result, positions):
    scope = result.get('analysis_scope')
    if not scope or not scope['spans']:
        return None
    anchor, offset, length = scope['spans'][-1]
    candidates = defaultdict(set)
    for row in result.get('form_ranges', ()):
        if row.get('local_through', row['through']) == anchor and row.get('named') and row.get('continues', True):
            candidates[identities.name_key(row['name'])].add((row['form'], row['anchor'], row['quote']))

    # Only older analyses need to infer the last state from individual observations.
    # A cited design with no interval (e.g. a borrowed body) is not a new active state.
    last_observed = defaultdict(set)
    for row in result['observations'] if 'form_designs' not in result else ():
        form = row.get('appearance_version')
        if form and row.get('identity_kind', 'named') == 'named':
            name = identities.name_key(row['name'])
            last_observed[name].add((form['name'], row['anchor'], form['quote']))

    forms = {}
    for name in candidates.keys() | last_observed.keys():
        confirmed = candidates[name]
        states = confirmed or last_observed[name]
        latest = max(positions[source] for _, source, _ in states)
        latest_states = {(form, source, quote) for form, source, quote in states if positions[source] == latest}
        if len({identities.name_key(form) for form, _, _ in confirmed or latest_states}) != 1:
            continue
        form, source, quote = min(latest_states)
        forms[name] = {'name': form, 'anchor': source, 'quote': quote,
                       'at_boundary': bool(confirmed) or source == anchor}
    if result.get('interval_analysis'):
        for design in result.get('form_designs', ()):
            current = forms.get(identities.name_key(design['name']))
            if current and current['name'] == design['form']:
                current.update(id=design.get('id'), label=design.get('label', design['form']))
    return (anchor, offset + length), forms


def form_handoffs(result, positions):
    """First visible moment, or an earlier explicit range, for each named character."""
    named = {identities.name_key(obs['name']) for obs in result['observations']
             if obs.get('identity_kind') == 'named'}
    starts = {}
    for scene in result['scenes']:
        for name in scene['cast']:
            key = identities.name_key(name)
            if key in named:
                starts[key] = min(starts.get(key, scene['anchor']), scene['anchor'], key=positions.get)
    for span in result['form_ranges']:
        key = identities.name_key(span['name'])
        if span.get('named') and key in starts:
            starts[key] = min(starts[key], span['from'], key=positions.get)
    aliases = defaultdict(set)
    for obs in result['observations']:
        key = identities.name_key(obs['name'])
        if key in starts:
            for alias in obs.get('aliases', ()):
                aliases[identities.name_key(alias)].add(key)
    for alias, owners in aliases.items():
        if len(owners) == 1:
            starts.setdefault(alias, starts[next(iter(owners))])
    return starts


def extract_book(folder, state, book, api, stop, *, supplement=None, known_observations=()):
    legacy, remaining = legacy_analysis(folder, book) if supplement is None else ({}, {})

    results_file = folder / 'analysis-batches.json'
    cached = read(folder, results_file.name) if results_file.exists() else {}
    migrate_analysis_scopes(folder, state, book, cached, remaining, supplement)
    results = dict(legacy)
    settings = state['settings']
    positions = {p['id']: (number, index) for number, chapter in enumerate(book['chapters'], 1)
                 for index, p in enumerate(chapter['paragraphs'])}
    attempt = state.get('supplement_attempt') if supplement is not None else None
    completed = {key: result for key, result in cached.items() if 'analysis_scope' in result
                 and bool(result.get('supplement')) == (supplement is not None)
                 and result['analysis_scope']['attempt'] == attempt}
    allocated = Counter()
    covered = defaultdict(list)
    for key in sorted(completed, key=lambda key: (*positions[completed[key]['analysis_scope']['spans'][0][0]],
                                                  completed[key]['analysis_scope']['spans'][0][1])):
        result = completed[key]
        if 'form_designs' in result and 'form_ranges' in result and not result.get('interval_analysis'):
            # The previous two-turn format already stored ranges alongside events.
            result = {field: value for field, value in result.items() if field != 'form_events'}
            result['interval_analysis'] = True
        results[key] = result
        scope = result['analysis_scope']
        allocated.update({int(group): target for group, target in scope['targets'].items()})
        for anchor, offset, length in scope['spans']:
            covered[anchor].append((offset, offset + length))
    if supplement is None and state.get('migrated_from') == project_upgrade.RELEASE:
        # The released automatic second pass selected additional anchors on already read text.
        # Include its results once, without charging their passages to a later manual attempt.
        for key, row in cached.items():
            if row.get('supplement') and 'analysis_scope' not in row:
                results[key] = row
        for key, row in results.items():
            if key not in completed or row['analysis_scope'].get('released'):
                results[key] = dict(row, released_single=True)
        # Chapter chunks, hash checkpoints and automatic supplements shared each quota.
        old = {key: row for key, row in results.items() if row.get('released_single')}
        if old:
            for first, _, _, skipped, used, _ in planner.scene_quotas(book, old, settings):
                allocated[first + 1] += len(used) + skipped
    if covered:
        remaining = remaining_analysis(book, remaining, covered)
    paragraphs = [(p['id'], len(p['text'])) for ch in book['chapters'] for p in ch['paragraphs']]
    preceding = {next_anchor: (anchor, end) for (anchor, end), (next_anchor, _) in zip(paragraphs, paragraphs[1:])}
    profiles, boundaries = {}, {}
    open_batches = {}
    pending_file = folder / 'analysis-pending.json'

    def record_profiles(result):
        if supplement is None:
            novel_analysis.upgrade_saved_designs(result)
        if result.get('tree_analysis') and 'last_forms' not in result:
            first_span = result['analysis_scope']['spans'][0]
            for span in result['form_ranges']:
                span.setdefault('interval_id', novel_analysis.stable_id(
                    'R', attempt, first_span, span['name'], span['from'], span.get('from_offset', 0)))
        identities.add_profiles(profiles, result, positions)
        if 'last_forms' in result:
            return
        boundary = boundary_forms(result, positions)
        if boundary is None:
            return
        point, legacy_forms = boundary
        first, offset, _ = result['analysis_scope']['spans'][0]
        previous = (first, offset) if offset else preceding.get(first)
        prior, states = boundaries.pop(previous, ({}, {}))
        if result.get('interval_analysis'):
            # Only a selected appearance can replace a carry. An absent character
            # advances to this boundary without acquiring a new scene or citation.
            starts = form_handoffs(result, positions)
            absent = {key: form for key, form in prior.items() if key not in starts and form.get('at_boundary')}
            renewed = {(identities.name_key(row['name']), identities.name_key(row['form'])): row
                       for row in result['form_ranges'] if row.get('named') and row.get('continued_from_prior')}
            pending = [row for row in result['form_ranges'] if row.get('named') and row.get('continues')]
            for row in open_batches.pop(previous, ()):
                key = identities.name_key(row['name'])
                continuation = renewed.get((key, identities.name_key(row['form'])))
                if continuation is not None:
                    if row.get('interval_id'):
                        continuation['interval_id'] = row['interval_id']
                    continue
                # Preserve the original interval for scene binding and checkpoint replay.
                row.setdefault('local_through', row['through'])
                if key not in starts:
                    row.update(through=point[0], end_offset=point[1])
                    pending.append(row)
                else:
                    # end_before and the new start share one boundary. "through" is
                    # inclusive, so it must refer to the preceding paragraph/fragment.
                    start = starts[key]
                    end = previous if start == first else preceding[start]
                    row.update(through=end[0], end_offset=end[1], end_before=start, continues=False)
                    if start == first and offset:
                        row['end_before_offset'] = offset
            open_batches[point] = pending
            boundaries[point] = {**absent, **legacy_forms}, {}
            for name, profile in profiles.items():
                state_at_end = boundaries[point][0].get(name, {})
                if state_at_end.get('id'):
                    profile['last_form_id'] = state_at_end['id']
                else:
                    profile.pop('last_form_id', None)
            return
        # Older checkpoints encoded changes as actions.
        for event in result.get('form_events', ()):
            if not event['named']:
                continue
            key = identities.name_key(event['name'])
            legacy_forms.pop(key, None)
            old = states.get(key, form_timeline.State())
            states[key] = old.advance(event)
        for key, state in states.items():
            if state.current:
                legacy_forms[key] = state.context()
        boundaries[point] = legacy_forms, states

    for result in results.values():
        record_profiles(result)
    if known_observations:
        identities.add_profiles(profiles, {'scenes': [], 'observations': known_observations}, positions)
    def earlier_passages(labels, before):
        """Find short first mentions locally for names in the provisional roster."""
        if not labels:
            return
        pattern = re.compile('|'.join(re.escape(name) for name in sorted(labels, key=lambda s: (-len(s), s))))
        remaining = dict.fromkeys(labels, 2)
        for chapter in book['chapters']:
            for paragraph in chapter['paragraphs']:
                pid, text = paragraph['id'], paragraph['text']
                if pid == before or not remaining:
                    return
                for match in pattern.finditer(text):
                    name = match[0]
                    if name in remaining:
                        remaining[name] -= 1
                        if not remaining[name]:
                            del remaining[name]
                        yield pid, text[max(0, match.start() - 100):match.end() + 240]
                        break

    def extract_batches(batches, activity):
        for index, payload in enumerate(batches, 1):
            check_cancelled(stop)
            key = analysis_checkpoint_key(payload, attempt)
            result = cached.get(key)
            if result is None:
                numbers = sorted({chapter['number'] for chapter in payload['chapters']})
                label = '第 ' + '、'.join(map(str, numbers)) + ' 章' if len(numbers) <= 4 else (
                    f'第 {numbers[0]}～{numbers[-1]} 章')
                update(folder, state, 'planning', f'{activity}第 {index} / {len(batches)} 批（{label}）')
                paragraph = payload['chapters'][0]['paragraphs'][0]
                anchor, offset = paragraph['id'], paragraph.get('offset', 0)
                previous = (anchor, offset) if offset else preceding.get(anchor)
                prior, _ = boundaries.get(previous, ({}, {}))
                active = {name for name, form in prior.items() if form.get('at_boundary')}
                if planner.direct_bindings(payload):
                    active.update(k for k, p in profiles.items() if p.get('last_form_id'))
                roster = identities.relevant_profiles(profiles, payload, active) if profiles else []
                history = {}
                if settings.get('allow_appearance_versions') and not planner.direct_bindings(payload):
                    for profile in roster:
                        name = identities.name_key(profile['name'])
                        current = prior.get(name, {}).get('name', '')
                        earlier = [row for label, row in profile.get('form_evidence', {}).items()
                                   if label != identities.name_key(current)
                                   and positions[row['anchor']] < positions[anchor]]
                        if earlier:
                            history[name] = sorted(earlier, key=lambda row: positions[row['anchor']], reverse=True)
                request = planner.with_character_profiles(payload, roster, settings, prior_forms=prior,
                                                          form_history=history)
                catalog = {key: item['form_designs'] for key, item in profiles.items()
                           if item.get('form_designs') and item['identity_kind'] == 'named'}
                request_key = analysis_checkpoint_key(request, attempt)
                pending = read(folder, pending_file.name) if pending_file.exists() else {}

                def save_selection(data):
                    atomic(pending_file, json.dumps({'key': request_key, 'selection': data},
                                                    ensure_ascii=False).encode('utf-8'))

                def phase_progress(phase, session):
                    check_cancelled(stop)
                    step = '选幕与角色档案' if phase == 'candidates' else '场景与出镜关联'
                    retry = ' · 重建会话' if session == 2 else ''
                    update(folder, state, 'planning', f'{activity}第 {index} / {len(batches)} 批（{label}）· {step}{retry}')

                saved = pending.get('selection') if pending.get('key') == request_key else None
                result = planner.extract(api, request, batch_number=index, batch_total=len(batches),
                                         settings=settings, saved=saved, save=save_selection, progress=phase_progress,
                                         design_catalog=catalog, local_prior=prior, history=results.values(),
                                         earlier_passages=lambda labels: earlier_passages(labels, anchor))
            if key not in results:
                if 'analysis_scope' not in result:
                    cached[key] = {**result, 'analysis_scope': analysis_scope(payload, attempt)}
                renames = result.get('character_renames')
                if renames:
                    # Only a validated final turn can publish a new primary name. The history
                    # and the new result are written in the same atomic checkpoint below.
                    for earlier in results.values():
                        identities.apply_character_names(earlier, renames)
                    for owner, pair in renames.items():
                        old, new = map(identities.name_key, (pair['old'], pair['new']))
                        profile = profiles.pop(old)
                        profile.update(name=pair['new'], persistent_id=owner)
                        profile['aliases'] = list(dict.fromkeys(a for a in [*profile['aliases'], pair['old']]
                                                               if identities.name_key(a) != new))
                        profiles[new] = profile
                        for current, states in boundaries.values():
                            for mapping in (current, states):
                                if old in mapping:
                                    mapping[new] = mapping.pop(old)
                        for other in profiles.values():
                            for design in other.get('form_designs', {}).values():
                                body = design.get('body_reference')
                                if body and identities.name_key(body.get('name', '')) == old:
                                    body['name'] = pair['new']
                changes = result.get('form_updates', ())
                analysis_tree.apply_history(changes, results.values(), profiles)
                for change in changes:
                    if 'form' not in change:
                        continue
                    owner = identities.name_key(change['name'])
                    for boundary, _ in boundaries.values():
                        active = boundary.get(owner)
                        if active and active['name'] in [change['form'], *change.get('merged_refs', [])]:
                            active.update(name=change['form'], id=change['id'], label=change['label'])
                results[key] = cached[key]
                record_profiles(results[key])
                # Commit the new batch and its predecessor's end markers together.
                atomic(results_file, json.dumps(cached, ensure_ascii=False).encode('utf-8'))
                pending_file.unlink(missing_ok=True)

    excluded = covered
    if any(row.get('released_single') for row in results.values()):
        excluded = {scene['anchor'] for row in results.values() for scene in row['scenes']}
        excluded.update(pid for row in completed.values() if not row['analysis_scope'].get('released')
                        for pid, _, _ in row['analysis_scope']['spans'])
    batches = analysis_requests(book, settings, remaining, supplement, allocated=allocated, covered_anchors=excluded)
    extract_batches(batches, '正在分析' if supplement is None else '正在补提取场景')
    return results


def analyze_book(folder, state, book, api, stop):
    settings = state['settings']
    if not state.get('groups'):
        update(folder, state, 'planning', '正在计算小说分析批次')
        results = extract_book(folder, state, book, api, stop)
        check_cancelled(stop)
        groups, scenes = planner.select(book, results, settings)
        evidence = resolve_scene_identities(folder, state, book, scenes, results, api, stop)
        check_cancelled(stop)
        state.update(groups=groups, scenes=scenes, evidence=evidence)
        save(folder, state)
    collect_character_cards(folder, state, api, stop, state['evidence'])
    if settings.get('allow_appearance_versions'):
        planner.resolve_body_references(state['cards'], state['cards'])
        finalize_scene_forms(state['scenes'], state['cards'])
        tree_scenes.bind_new(state['scenes'], state['cards'])
        save(folder, state)


def live_batch_limit(stop, settings, field):
    configured = settings.get(field, DEFAULTS[field])
    return getattr(stop, 'concurrency', {}).get(field, configured)


def resolve_scene_identities(folder, state, book, scenes, results, api, stop, *, supplement=False):
    settings = state['settings']
    activity = '正在核对补提取场景的角色称谓' if supplement else '正在核对跨章节的角色称谓'

    def progress(completed, total):
        update(folder, state, 'identity_audit', f'{activity}（已完成 {completed} / {total} 批）')

    def form_progress(completed, total):
        update(folder, state, 'identity_audit', f'正在核对本幕角色形态（已完成 {completed} / {total} 批）')

    def transition_progress(completed, total):
        update(folder, state, 'identity_audit', f'正在核对角色形态变化与恢复（已完成 {completed} / {total} 批）')

    resolved = identities.resolve(
        book, scenes, results, api, allow_appearance_versions=settings.get('allow_appearance_versions', True),
        known_cards=state['cards'] if supplement else None, form_progress=form_progress,
        transition_progress=transition_progress,
        batch_size=settings.get('identities_per_batch', DEFAULTS['identities_per_batch']),
        limit=lambda: live_batch_limit(stop, settings, 'identity_concurrency'),
        progress=progress, stopped=lambda: stop is not None and stop.is_set())
    # Persist only audited event changes. Keep other attempts and the original provider logs intact.
    reviewed = {key: result['form_events'] for key, result in results.items()
                if any('transition_review' in event for event in result.get('form_events', ()))}
    path = folder / 'analysis-batches.json'
    if reviewed and path.exists():
        cached = read(folder, path.name)
        changed = False
        for key, events in reviewed.items():
            if key in cached and cached[key].get('form_events') != events:
                cached[key]['form_events'] = events
                changed = True
        if changed:
            atomic(path, json.dumps(cached, ensure_ascii=False).encode('utf-8'))
    return resolved


def collect_character_cards(folder, state, api, stop, evidence, *, supplement=False):
    settings = state['settings']
    cards = {} if supplement else state['cards']
    pending = [key for key in evidence if key not in cards]
    if not pending:
        return cards
    batch_size = settings.get('cards_per_batch', DEFAULTS['cards_per_batch'])
    batch_total = (len(pending) + batch_size - 1) // batch_size
    total = len(cards) + len(pending)
    activity = '正在整理补提取角色卡' if supplement else '正在整理角色卡'

    def progress():
        update(folder, state, 'character_cards', f'{activity}（已完成 {len(cards)} / {total} 张）')

    def generate(offset):
        entries = {key: evidence[key] for key in pending[offset:offset + batch_size]}
        if state.get('form_tree_version') and settings.get('allow_appearance_versions'):
            # An interrupted single-card analysis has evidence but no templates.
            for key, entry in entries.items():
                if not entry.get('observed_versions'):
                    default = dict(design=dict(id='F1', label='普通形态', provisional=True),
                                   evidence=entry.get('evidence', []))
                    entries[key] = dict(entry, observed_versions={'普通形态': default})
        return planner.cards_for(api, entries, settings, batch_number=offset // batch_size + 1,
                                 batch_total=batch_total, supplement=supplement)

    check_cancelled(stop)
    progress()
    for result in parallel_batches(range(0, len(pending), batch_size), generate,
                                   lambda: live_batch_limit(stop, settings, 'card_concurrency'),
                                   stopped=lambda: stop is not None and stop.is_set()):
        cards.update(result)
        progress()
    check_cancelled(stop)
    return cards


def missing_scene_counts(state):
    active = Counter(scene['group'] for scene in state['scenes'] if scene['active'])
    return {g['id']: g['target'] - active[g['id']] for g in state.get('groups', []) if g['target'] > active[g['id']]}


def allow_supplement(state):
    return not state['settings'].get('allow_appearance_versions', True)


def supplement_requests(state, book):
    existing = {scene['anchor'] for scene in state['scenes']}
    settings = state['settings']
    missing = missing_scene_counts(state)
    quotas = planner.quotas(settings['mode'], settings['target'], settings['group_size'], len(book['chapters']))
    groups = {g['id']: g for g in state['groups']}
    requested = {}
    for number, count in missing.items():
        first, end, _ = quotas[number]
        ids = {p['id'] for chapter in book['chapters'][first:end] for p in chapter['paragraphs']}
        if available := len(ids - existing):
            requested[first] = {'target': min(count, available), 'anchors': ids & existing}
    return requested


def supplement_scenes(folder, state, book, api, stop):
    settings = state['settings']
    missing = missing_scene_counts(state)
    groups = {g['id']: g for g in state['groups']}
    existing = {scene['anchor'] for scene in state['scenes']}
    requested = supplement_requests(state, book)
    known = identities.card_observations(state['scenes'], state['cards'])
    results = extract_book(folder, state, book, api, stop, supplement=requested, known_observations=known)
    plan, proposed = planner.select(book, results, settings)
    new_scenes = []
    added = Counter()
    for scene in proposed:
        group = scene['group']
        if group not in missing or added[group] >= missing[group] or scene['anchor'] in existing:
            continue
        added[group] += 1
        existing.add(scene['anchor'])
        new_scenes.append(scene)
    evidence = resolve_scene_identities(folder, state, book, new_scenes, results, api, stop,
                                        supplement=True) if new_scenes else {}
    matched_versions = {}
    evidence = identities.reuse_cards(new_scenes, evidence, state['cards'], matched_versions=matched_versions)
    for key, entry in matched_versions.items():
        card = state['cards'][key]
        known = planner.appearance_version_names(card)
        known.update(card.get('appearance_version_aliases', {}))
        novel = {name: version for name, version in entry['observed_versions'].items() if name not in known}
        forms = card.get('form_tree', {}).get('forms', {})
        if forms:
            known_ids = set(forms) | {i for node in forms.values() for i in node.get('merged_ids', [])}
            novel = {ref: part for ref, part in entry['observed_versions'].items()
                     if part.get('design', {}).get('id') not in known_ids}
        if novel and settings.get('allow_appearance_versions'):
            parents = {}
            for version in novel.values():
                design = version.get('design', {})
                parent = design.get('parent')
                parent_id = design.get('parent_id')
                if parent_id in forms:
                    source = tree_scenes.version(card['form_tree'], parent_id)
                    parent = parent or forms[parent_id]['ref']
                elif parent:
                    source = planner.confirmed_appearance_version(card, identities.name_key(parent))
                else:
                    continue
                if source is not None:
                    profile = planner.editable_card(planner.card_for_version(card, source))
                    private = {t['text'] for t in forms.get(parent_id, {}).get('private_traits', [])}
                    profile['traits'] = [t for t in profile['traits'] if t not in private]
                    parents[parent] = profile
            default_group = card.get('form_groups', {}).get(planner.form_group_id(card, ''), {})
            evidence[key] = {**entry, 'observed_versions': novel,
                             **({'_existing_card': card} if card.get('form_tree') else {}),
                             'existing_appearance': {'default_name': card.get('default_appearance_name'),
                                                     'default': planner.editable_card(planner.card_for_version(card, '')),
                                                     'parents': parents, 'default_group': default_group.get('name', ''),
                                                     'version_names': [part['name'] for part in
                                                                       card.get('appearance_versions', {}).values()]}}
    check_cancelled(stop)
    cards = collect_character_cards(folder, state, api, stop, evidence, supplement=True)
    check_cancelled(stop)
    for key in cards.keys() & state['cards'].keys():
        existing = copy.deepcopy(state['cards'][key])
        generated = cards[key]
        if generated.get('form_tree') and existing.get('form_tree'):
            continue
        if generated.get('language_pairs'):
            existing['language_pairs'] = {**generated['language_pairs'], **existing.get('language_pairs', {})}
        known = planner.appearance_version_names(existing)
        variants = existing.setdefault('appearance_versions', {})
        remap = {'': ''}
        for version, part in generated['appearance_versions'].items():
            design = evidence[key]['observed_versions'][version].get('design')
            label = f"{design['group']} / {part['name']}" if design else part['name']
            target = known.get(identities.name_key(label), version)
            remap[version] = target
            if target:
                variants.setdefault(target, part)
        existing.setdefault('default_appearance_name', generated['default_appearance_name'])
        existing.setdefault('appearance_version_aliases', {}).update(
            {source: remap[target] for source, target in generated['appearance_version_aliases'].items()})
        if variants:
            planner.add_supplement_forms(existing, evidence[key]['observed_versions'])
        cards[key] = existing
    for key, entry in matched_versions.items():
        if key not in cards and entry.get('original_clothes') and state['cards'][key].get('form_tree'):
            existing = copy.deepcopy(state['cards'][key])
            if tree_cards.add_originals(existing, existing['form_tree'], entry['original_clothes']):
                existing['form_tree']['revision'] += 1
                cards[key] = existing
    combined = {**state['cards'], **cards}
    if settings.get('allow_appearance_versions'):
        planner.resolve_body_references(combined, cards)
        finalize_scene_forms(new_scenes, combined)
        for key in {k for scene in new_scenes for k in scene['cast']} - cards.keys():
            if combined[key].get('form_tree'):
                cards[key] = combined[key] = copy.deepcopy(combined[key])
        tree_scenes.bind_new(new_scenes, combined)
    records = dict(state.get('evidence', {}))
    for key, entry in evidence.items():
        entry.pop('_existing_card', None)
        previous = records.get(key)
        if previous and combined[key].get('form_tree'):
            records[key] = {**previous,
                            'observed_versions': {**previous.get('observed_versions', {}),
                                                  **entry.get('observed_versions', {})},
                            'evidence': identities.append_evidence(previous.get('evidence', []), entry.get('evidence', []))}
        else:
            records[key] = entry
    for key in cards.keys() & records.keys():
        if combined[key].get('form_tree'):
            records[key] = dict(records[key], original_clothes=combined[key].get('original_clothes', []))
    skipped = 0
    for group, count in missing.items():
        extra = min(plan[group]['skipped_scenes'], count - added[group])
        groups[group]['target'] -= extra
        groups[group]['skipped_scenes'] = groups[group].get('skipped_scenes', 0) + extra
        skipped += extra
    state['scenes'].extend(new_scenes)
    state['cards'].update({key: combined[key] for key in cards})
    state['evidence'] = records
    state['supplement_result'] = {'added': sum(added.values()), 'skipped': skipped}


def apply_scene_draft(state, scene, draft):
    scene.pop('refresh_plot_items', None)
    scene.pop('refresh_form_wardrobe', None)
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
    total = len(scenes) if total is None else total
    ready = total - len(scenes)
    batches = planner.scene_prompt_batches(scenes)
    groups = iter(batches)
    limiter = api.scene_limit
    # Threads are created lazily. The live limiter gates submission and individual requests.
    limit = min(MAX_PROMPT_CONCURRENCY, len(batches))
    errors = {}
    stop_queuing = False
    cancelled = False
    update(folder, state, 'prompting', f'正在撰写提示词（已就绪 {ready} / {total} 幕）')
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
            activity = limiter.wait_message() or '正在撰写提示词'
            message = f'{activity}（并发上限 {limiter.parallelism()}，已就绪 {ready} / {total} 幕）'
            if completed or state['message'] != message:
                update(folder, state, 'prompting', message)
    if cancelled:
        raise TaskCancelled
    if errors:
        detail = '\n'.join(f'{", ".join(ids)}：{message}' for message, ids in errors.items())
        raise ProviderError(f'还有 {total - ready} 幕提示词未完成，可恢复剩余场景。\n{detail}')


def current_candidate(scene, candidate):
    return candidate.get('card_revision', 0) == scene.get('card_revision', 0)


def needs_cast_refresh(scene, cards):
    people = scene.get('people', {})
    slots = wardrobe.cast_slots(scene, cards)
    if scene.get('refresh_form_wardrobe') or any(key not in people for key in slots):
        return True
    looks = scene.get('looks', {})
    missing = (planner.card_for_scene(scene, slot, root, cards) for slot, root in slots.items() if slot not in looks)
    return any(card.get('wardrobe', {}).get('enabled') and planner.card_profile(card)['clothing_policy'] == 'auto'
               for card in missing)


def schedule_scene_redraw(state, scene, *, pending_count=None, rewrite_manual=False):
    scene.pop('vision_job', None)
    scene.pop('enqueue_after_translation', None)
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


def schedule_card_redraws(state, ids):
    selected = set(ids)
    for scene in state['scenes']:
        if scene['id'] in selected:
            schedule_scene_redraw(state, scene)


def reset_cast_staging(scene, slots):
    for field in ('cast_versions', 'tree_bindings', 'looks', 'clothing', 'plot_items', 'hidden_wardrobe', 'wardrobe_adjustments',
                  'manual_wardrobe_adjustments', 'cast_form_pending', 'cast_form_fallback', 'cast_form_evidence'):
        entries = scene.get(field, {})
        for key in entries.keys() - slots.keys():
            entries.pop(key)
    scene.pop('people', None)
    scene.pop('preserve_cast_directions', None)
    if scene.get('manual_prompt'):
        scene['rewrite_manual_prompt'] = True


def refresh_scene_versions(state, scene, slots):
    for slot in slots:
        for field, manual in (('looks', 'mode'), ('clothing', 'manual')):
            values = scene.get(field, {})
            if values.get(slot, {}).get(manual) not in ('manual', True):
                values.pop(slot, None)
        scene.get('wardrobe_adjustments', {}).pop(slot, None)
        scene.get('hidden_wardrobe', {}).pop(slot, None)
    scene.pop('model_clothing_exclusion_analyzed', None)
    if scene['active'] and state['operation'] not in {'analyze', 'supplement', 'review_cards'}:
        schedule_scene_redraw(state, scene)


def invalidate_form_wardrobe(scene, slot, previous, updated, *, moved=False):
    closet_changed = moved or previous.get('wardrobe') != updated.get('wardrobe')
    policy_changed = planner.card_profile(previous)['clothing_policy'] != planner.card_profile(updated)['clothing_policy']
    if not (closet_changed or policy_changed):
        return
    looks = scene.get('looks', {})
    if closet_changed or looks.get(slot, {}).get('mode') != 'manual':
        looks.pop(slot, None)
    clothing = scene.get('clothing', {})
    if moved or not clothing.get(slot, {}).get('manual'):
        clothing.pop(slot, None)
    for field in ('hidden_wardrobe', 'wardrobe_adjustments', 'manual_wardrobe_adjustments'):
        scene.get(field, {}).pop(slot, None)
    scene['refresh_form_wardrobe'] = True


def edit_grouped_card(state, key, change):
    cards = state['cards']
    card = cards[key]
    if not card.get('appearance_versions') and 'traits' in change and 'form_groups' not in change:
        # Older clients send a flat edit for a single drawable form.
        appearance = planner.card_override(change, allow_empty_colors=True)
        current = planner.card_for_version(card, '')
        flat = {**planner.editable_card(current), **appearance, 'name': card['name'],
                'wardrobe': change.get('wardrobe', current['wardrobe']),
                'subject_kind': change.get('subject_kind', current['subject_kind']),
                'default_appearance_name': card['default_appearance_name']}
        planner.add_form_groups(flat, [''])
        group_id = planner.form_group_id(card, '')
        group = next(iter(flat['form_groups'].values()))
        group['name'] = card['form_groups'][group_id]['name']
        change = {'form_groups': {group_id: group}, 'tag': appearance['tag']}
    if change.keys() - {'form_groups', 'tag', 'subject_kind'}:
        raise ValueError('形态组角色请在对应组内编辑外貌和衣柜。')
    previous_tag = (card.get('override') or {}).get('tag', '')
    tag = change.get('tag', previous_tag)
    if not isinstance(tag, str):
        raise ValueError('人物标签格式无效。')
    updated = {**card}
    if 'form_groups' in change:
        updated['form_groups'] = planner.checked_form_groups(change['form_groups'], card)
    if tag.strip() != previous_tag:
        updated['override'] = {**planner.editable_card(card), 'tag': tag.strip()}
    versions = ['', *card['appearance_versions']]
    before = {version: planner.card_for_version(card, version) for version in versions}
    after = {version: planner.card_for_version(updated, version) for version in versions}
    moved = {version for version in versions
             if planner.form_group_id(card, version) != planner.form_group_id(updated, version)}
    previous_cards = {**cards, key: dict(card)}
    kind_changes = {version for version in versions if before[version]['subject_kind'] != after[version]['subject_kind']}
    card.update(updated)
    for scene in state['scenes']:
        if key not in scene['cast']:
            continue
        slots = wardrobe.cast_slots(scene, cards)
        if kind_changes and slots != wardrobe.cast_slots(scene, previous_cards):
            reset_cast_staging(scene, slots)
        for slot, root in slots.items():
            if root == key:
                version = planner.scene_version_id(scene, slot, key, card)
                invalidate_form_wardrobe(scene, slot, before[version], after[version])
                if version in kind_changes:
                    scene.get('people', {}).pop(slot, None)
    return bool(moved or kind_changes) or any(planner.editable_card(before[version]) != planner.editable_card(after[version])
                              or before[version]['wardrobe'] != after[version]['wardrobe'] for version in versions)


def set_card_subject_kind(state, key, kind):
    cards = state['cards']
    card = cards[key]
    if kind == card.get('subject_kind', 'individual'):
        return False
    card['subject_kind'] = kind
    for scene in state['scenes']:
        if key not in scene['cast']:
            continue
        if scene.get('cast_counts', {}).get(key, 1) > 1:
            reset_cast_staging(scene, wardrobe.cast_slots(scene, cards))
        else:
            scene.get('people', {}).pop(key, None)
    return True


def bind_simultaneous_forms(scene, cards):
    requested = scene.pop('simultaneous_forms', {})
    if not requested:
        return False
    resolved = {}
    for key, bodies in requested.items():
        if key not in cards or key not in scene['cast']:
            continue
        versions = {}
        for body in bodies:
            version = planner.confirmed_appearance_version(cards[key], identities.name_key(body['name']))
            if version is not None:
                versions.setdefault(version, body)
        if not versions:
            scene.setdefault('cast_form_fallback', {})[key] = True
            continue
        # The primary slot of a collective is never multiplied. Prefer the individual
        # first if a character and a collective manifestation coexist.
        ordered = sorted(versions, key=lambda v: planner.form_subject_kind(cards[key], v) == 'group')
        if planner.form_subject_kind(cards[key], ordered[0]) == 'group':
            ordered = ordered[:1]
        resolved[key] = iter([(v, versions[v]) for v in ordered])
        if len(ordered) > 1:
            scene.setdefault('cast_counts', {})[key] = len(ordered)
        else:
            scene.get('cast_counts', {}).pop(key, None)
    # Derive collision-safe slots only after all aliases and counts have settled.
    for slot, key in wardrobe.cast_slots(scene).items():
        if key in resolved:
            version, body = next(resolved[key])
            scene.setdefault('cast_versions', {})[slot] = version
            if body.get('quote'):
                scene.setdefault('cast_form_evidence', {})[slot] = {
                    'source': 'simultaneous', 'anchor': body['anchor'], 'quote': body['quote']}
    return True


def finalize_scene_forms(scenes, cards):
    changed = False
    for scene in scenes:
        if bind_simultaneous_forms(scene, cards):
            changed = True
        refs = scene.get('cast_versions', {})
        fallback = {**scene.get('cast_form_pending', {}), **scene.get('cast_form_fallback', {})}
        proofs = scene.get('cast_form_evidence', {})
        if not (refs or fallback or proofs):
            continue
        bound, defaults, evidence = {}, {}, {}
        for slot, key in wardrobe.cast_slots(scene, cards).items():
            if slot in fallback or key in fallback:
                defaults[slot] = True
                continue
            ref = refs.get(slot, refs.get(key))
            if ref is None:
                continue
            version = planner.confirmed_appearance_version(cards[key], ref)
            if version is None:
                defaults[slot] = True
                continue
            bound[slot] = version
            if slot in proofs or key in proofs:
                evidence[slot] = proofs.get(slot, proofs.get(key))
        for field, value in (('cast_versions', bound), ('cast_form_pending', {}), ('cast_form_fallback', defaults),
                             ('cast_form_evidence', evidence)):
            if value != scene.get(field, {}):
                changed = True
                if value:
                    scene[field] = value
                else:
                    scene.pop(field, None)
    return changed


def set_scene_versions(state, scene, changes):
    cards = state['cards']
    slots = wardrobe.cast_slots(scene, cards)
    if not isinstance(changes, dict) or changes.keys() - slots.keys():
        raise ValueError('包含不存在的出镜位置。')
    changes = dict(changes)
    positions = tree_scenes.positions(scene, cards)
    for slot in changes.keys() & positions.keys():
        if changes[slot] is None:
            changes[slot] = positions[slot]['base_version']
    if any(
        not isinstance(value, str) or (value and value not in cards[slots[key]].get('appearance_versions', {}))
        for key, value in changes.items()
    ):
        raise ValueError('请选择该角色已有的外貌版本。')
    current = {slot: planner.scene_version_id(scene, slot, key, cards[key]) for slot, key in slots.items()}
    changed = {slot: key for slot, key in changes.items() if current[slot] != key}
    for slot in changed.keys() & positions.keys():
        owner = slots[slot]
        row = tree_scenes.binding(scene, slot, owner, cards[owner])
        if changes[slot] == positions[slot]['base_version']:
            row.pop('manual_form_id', None)
        else:
            row['manual_form_id'] = tree_scenes.form_id(cards[owner], changes[slot])
        tree_scenes.store_binding(scene, slot, row)
    # Explicitly pin the other positions before changing the primary fallback.
    for slot in positions:
        if slots[slot] in changed and slot not in changes:
            scene.setdefault('cast_versions', {})[slot] = current[slot]
    for field, removed in (('cast_form_pending', changes.keys() - positions.keys()),
                           ('cast_form_fallback', changes.keys() - positions.keys()),
                           ('cast_form_evidence', changed.keys() - positions.keys())):
        if field in scene:
            keep = {key: value for key, value in scene[field].items() if key not in removed}
            if keep:
                scene[field] = keep
            else:
                scene.pop(field)
    if changes:
        scene.setdefault('cast_versions', {}).update(changes)
    if changed:
        for slot, version in changed.items():
            card = cards[slots[slot]]
            previous = current[slot]
            if slot in positions:
                if scene.get('people'):
                    scene['preserve_cast_directions'] = True
                old = planner.card_for_version(card, previous)
                new = planner.card_for_version(card, version)
                look = scene.get('looks', {}).get(slot)
                if look and look.get('mode') == 'manual':
                    check = dict(look, item_ids=[i['id'] for i in look['items']])
                    if ((old['wardrobe']['enabled'] and not new['wardrobe']['enabled']) or
                            not form_wardrobe.valid_look(check, new['wardrobe'])):
                        scene['looks'].pop(slot)
                        scene.get('manual_wardrobe_adjustments', {}).pop(slot, None)
                if old['wardrobe'] != new['wardrobe'] or planner.card_profile(old) != planner.card_profile(new):
                    scene['refresh_form_wardrobe'] = True
                continue
            if planner.form_subject_kind(card, previous) != planner.form_subject_kind(card, version):
                scene.get('people', {}).pop(slot, None)
            if card.get('form_groups'):
                invalidate_form_wardrobe(scene, slot, planner.card_for_version(card, previous),
                                         planner.card_for_version(card, version),
                                         moved=planner.form_group_id(card, previous) != planner.form_group_id(card, version))
        current_slots = wardrobe.cast_slots(scene, cards)
        if current_slots != slots:
            reset_cast_staging(scene, current_slots)
        refresh_scene_versions(state, scene, changed)


def affected_form_slots(state, card_key, source):
    card = state['cards'].get(card_key) if isinstance(card_key, str) else None
    variants = card.get('appearance_versions', {}) if card else {}
    if (not card or not card.get('default_appearance_name') or not isinstance(source, str)
            or (source and source not in variants)):
        raise ValueError('外貌版本不存在。')
    affected = []
    for scene in state['scenes']:
        if card_key not in scene['cast']:
            continue
        slots = [slot for slot, key in wardrobe.cast_slots(scene, state['cards']).items()
                 if key == card_key and planner.scene_version_id(scene, slot, key, card) == source]
        if slots:
            affected.append((scene, slots))
    return card, variants, affected


def change_appearance_version(state, card_key, source, body):
    card, variants, affected = affected_form_slots(state, card_key, source)
    if body.get('delete') is not True:
        label = body.get('name')
        group_id = planner.form_group_id(card, source)
        others = [part['name'] for key, part in variants.items()
                  if key != source and planner.form_group_id(card, key) == group_id]
        if source and planner.form_group_id(card, '') == group_id:
            others.append(card['default_appearance_name'])
        if (not isinstance(label, str) or not label.strip()
                or identities.name_key(label.strip()) in {identities.name_key(name) for name in others}):
            raise ValueError('形态名称不能为空或在同组内重复。')
        previous_name = variants[source]['name'] if source else card['default_appearance_name']
        card.setdefault('appearance_version_aliases', {}).setdefault(identities.name_key(previous_name), source)
        if source:
            version = variants[source]
            version['name'] = label.strip()
            if 'appearance' in body:
                change = body['appearance']
                if not isinstance(change, dict):
                    raise ValueError('外貌格式无效。')
                if card.get('form_groups'):
                    raise ValueError('请在形态组里编辑该形态的专属特征。')
                previous_kind = planner.form_subject_kind(card, source)
                kind = change.get('subject_kind', previous_kind)
                if kind not in ('individual', 'group'):
                    raise ValueError('请选择该形态的出镜主体。')
                original = planner.editable_card(version['profile'], original=True)
                profile = planner.card_override({**original, **(version.get('override') or {}), **change, 'tag': ''})
                if profile == original:
                    version.pop('override', None)
                else:
                    version['override'] = profile
                if kind != previous_kind:
                    version['subject_kind'] = kind
                for scene, slots in affected:
                    if kind != previous_kind:
                        reset_cast_staging(scene, wardrobe.cast_slots(scene, state['cards']))
                    refresh_scene_versions(state, scene, slots)
        else:
            card['default_appearance_name'] = label.strip()
        return len(affected)

    replacement = body.get('replacement')
    if replacement is None and source and not affected:
        replacement = ''
    if (not isinstance(replacement, str) or replacement == source
            or (replacement and replacement not in variants)):
        raise ValueError('请选择替代的外貌版本。')
    if ('affected' in body and body['affected'] != len(affected) or
            'scene_ids' in body and body['scene_ids'] != [scene['id'] for scene, _ in affected]):
        raise ValueError('受影响的幕数已变化，请刷新后再删除。')
    source_group = planner.form_group_id(card, source)
    target_group = planner.form_group_id(card, replacement)
    old_kind = planner.form_subject_kind(card, source)
    new_kind = planner.form_subject_kind(card, replacement)
    previous_slots = {scene['id']: wardrobe.cast_slots(scene, state['cards']) for scene, _ in affected} if old_kind != new_kind else {}
    if source_group is not None:
        old_card, new_card = planner.card_for_version(card, source), planner.card_for_version(card, replacement)
        for group_id in {source_group, target_group} - {None}:
            group = card['form_groups'][group_id]
            group.setdefault('subject_kind', planner.group_subject_kind(card, group))
        for scene, slots in affected:
            for slot in slots:
                invalidate_form_wardrobe(scene, slot, old_card, new_card, moved=source_group != target_group)
        form_inheritance.flatten_children(card['form_groups'][source_group], source)
        card['form_groups'][source_group]['forms'].pop(source)
        references = card.get('body_references', {})
        references.pop(source, None)
        if not source:
            forms = card['form_groups'][target_group]['forms']
            forms[''] = forms.pop(replacement)
            for change in forms.values():
                if change.get('parent') == replacement:
                    change['parent'] = ''
            if replacement in references:
                references[''] = references.pop(replacement)
    aliases = card.setdefault('appearance_version_aliases', {})
    if source:
        deleted = variants.pop(source)
        aliases.setdefault(identities.name_key(deleted['name']), replacement)
        aliases[source] = replacement
        for key, value in list(aliases.items()):
            if value == source:
                aliases[key] = replacement
    else:
        promoted = variants.pop(replacement)
        tag = (card.get('override') or {}).get('tag', '')
        for part in variants.values():
            if 'subject_kind' not in part['profile']:
                part.setdefault('subject_kind', card.get('subject_kind', 'individual'))
        aliases.setdefault(identities.name_key(card['default_appearance_name']), '')
        aliases[replacement] = ''
        for key, value in list(aliases.items()):
            if value == replacement:
                aliases[key] = ''
        card.update(promoted['profile'], default_appearance_name=promoted['name'], subject_kind=new_kind)
        card.pop('override', None)
        if tag or promoted.get('override'):
            card['override'] = {**planner.editable_card(card), **(promoted.get('override') or {}), 'tag': tag}
        replacement = ''
    for scene, slots in affected:
        scene.setdefault('cast_versions', {}).update(dict.fromkeys(slots, replacement))
        for slot in slots:
            scene.get('cast_form_evidence', {}).pop(slot, None)
            if old_kind != new_kind:
                scene.get('people', {}).pop(slot, None)
        if scene['id'] in previous_slots:
            updated_slots = wardrobe.cast_slots(scene, state['cards'])
            if previous_slots[scene['id']] != updated_slots:
                reset_cast_staging(scene, updated_slots)
        refresh_scene_versions(state, scene, slots)
    return len(affected)


def remap_scene_group(item, source_groups, target_groups):
    source_group = wardrobe.plot_group(item, source_groups)
    if source_group:
        item = {**item, 'group': source_group, 'group_label': source_groups[source_group]['label']}
    target_group = wardrobe.plot_group(item, target_groups)
    label = target_groups[target_group]['label'] if target_group else item.get('group_label', '')
    return {**item, 'group': target_group, 'group_label': label}


def merge_scene_directions(scene, source, target, cards, *, target_version=None):
    original_slots = wardrobe.cast_slots(scene, cards)
    identities.remap_scene_cast(scene, {source: target})
    if target_version is not None and target not in original_slots:
        scene.setdefault('cast_versions', {})[target] = target_version
    current = defaultdict(list)
    for number, (slot, card) in enumerate(wardrobe.cast_slots(scene, cards).items(), 1):
        current[card].append((slot, str(number)))
    occurrences = Counter()
    mapped = {}
    old_numbers = {slot: str(number) for number, slot in enumerate(original_slots, 1)}
    for slot, card in original_slots.items():
        destinations = current[target if card == source else card]
        mapped[slot] = destinations[min(occurrences[card], len(destinations) - 1)]
        occurrences[card] += 1
    replacements = {old_numbers[slot]: number for slot, (_, number) in mapped.items()}

    def renumber(text):
        return PERSON_REFERENCE.sub(lambda match: match[1] + replacements.get(match[2], match[2]), text)

    saved = scene.get('people', {})
    people = {}
    for slot in sorted(original_slots, key=lambda key: original_slots[key] == source):
        row = saved.get(slot)
        new_key, number = mapped[slot]
        if row is None or new_key in people:
            continue
        # A direction addressing a slot collapsed into this one would become self-directed.
        if any(match[2] != old_numbers[slot] and replacements.get(match[2]) == number
               for text in (row['position'], row['action'], *row['props']) for match in PERSON_REFERENCE.finditer(text)):
            continue
        people[new_key] = {**row, 'position': renumber(row['position']), 'action': renumber(row['action']),
                           'props': [renumber(prop) for prop in row['props']]}
    if 'people' in scene:
        scene['people'] = people
    scene['positive'] = renumber(scene['positive'])
    scene['negative'] = renumber(scene['negative'])
    if people:
        scene['preserve_cast_directions'] = True
    else:
        scene.pop('preserve_cast_directions', None)
    return {slot: key for slot, (key, _) in mapped.items()}


def merge_scene_into_form(scene, cards, source, target, version):
    original = wardrobe.cast_slots(scene, cards)
    old_versions = scene.get('cast_versions', {})
    old_form_notes = {field: scene.get(field, {})
                      for field in ('cast_form_pending', 'cast_form_fallback', 'cast_form_evidence')}
    old_source_groups = {slot: wardrobe.groups(planner.card_for_scene(scene, slot, source, cards).get('wardrobe', {}))
                         for slot, root in original.items() if root == source}
    mapped = merge_scene_directions(scene, source, target, cards, target_version=version)
    surviving = {old: new for old, new in mapped.items() if original[old] != source}
    absorbed = {old: new for old, new in mapped.items() if original[old] == source}
    target_slots = {mapped[old] for old, root in original.items() if root == target}
    adopted = set(absorbed.values()) - target_slots
    versions = {new: old_versions.get(old, old_versions.get(original[old], '')) for old, new in surviving.items()
                if old in old_versions or original[old] in old_versions}
    scene['cast_versions'] = {**versions, **dict.fromkeys(adopted, version)}
    for field, notes in old_form_notes.items():
        kept = {new: notes[old] for old, new in surviving.items() if old in notes}
        if kept:
            scene[field] = kept
        else:
            scene.pop(field, None)

    for field in ('looks', 'clothing', 'hidden_wardrobe', 'wardrobe_adjustments', 'manual_wardrobe_adjustments'):
        if field in scene:
            rows = scene[field]
            scene[field] = {new: rows[old] for old, new in surviving.items() if old in rows}
    if 'plot_items' in scene:
        previous = scene['plot_items']
        plot = {new: list(previous[old]) for old, new in surviving.items() if old in previous}
        for old, new in absorbed.items():
            if not previous.get(old):
                continue
            target_groups = wardrobe.groups(planner.card_for_scene(scene, new, target, cards).get('wardrobe', {}))
            items = plot.setdefault(new, [])
            signatures = {(item['kind'], wardrobe.plot_group(item, target_groups) or
                           wardrobe.group_name_key(item.get('group_label') or item.get('group') or ''),
                           wardrobe.group_name_key(item['prompt'])) for item in items}
            for item in previous[old]:
                if item['kind'] in {'worn', 'removed'}:
                    item = remap_scene_group(item, old_source_groups[old], target_groups)
                signature = (item['kind'], item.get('group') or wardrobe.group_name_key(item.get('group_label') or ''),
                             wardrobe.group_name_key(item['prompt']))
                if signature not in signatures:
                    items.append(item)
                    signatures.add(signature)
        scene['plot_items'] = plot
    if adopted:
        scene['refresh_form_wardrobe'] = True
    current_slots = wardrobe.cast_slots(scene, cards)
    if current_slots.keys() != set(mapped.values()):
        reset_cast_staging(scene, current_slots)


def existing_narrator_matches(folder, state, target):
    if not isinstance(target, str) or target not in state['cards'] or state['cards'][target].get('scope'):
        raise ValueError('请先选择要保留的全局角色。')
    book = read(folder, 'book.json')
    positions = {p['id']: (i, j) for i, chapter in enumerate(book['chapters'])
                 for j, p in enumerate(chapter['paragraphs'])}
    observations = []
    for filename in ('analysis.json', 'analysis-batches.json'):
        if (folder / filename).is_file():
            for result in read(folder, filename).values():
                for row in result['observations']:
                    if row['anchor'] in positions:
                        observations.append(identities.clean_observation(row, positions[row['anchor']][0] + 1))
    matches = identities.narrator_matches(state['cards'], state['scenes'], observations, positions)
    return [key for key, dest in matches.items() if dest == target
            and not tree_scenes.merge_conflict(state, key, target)]


def merge_character(state, source, target, target_version=None):
    cards = state['cards']
    if (not isinstance(source, str) or not isinstance(target, str) or source == target
            or source not in cards or target not in cards):
        raise ValueError('请选择两张不同的角色卡。')
    absorbed, kept = cards[source], cards[target]
    if absorbed.get('form_tree') or kept.get('form_tree'):
        tree_scenes.merge(state, source, target)
        return
    if target_version is not None and (not isinstance(target_version, str) or
                                       target_version and target_version not in kept.get('appearance_versions', {})):
        raise ValueError('请选择要保留角色已有的目标形态。')
    if absorbed.get('language_pairs'):
        kept['language_pairs'] = {**absorbed['language_pairs'], **kept.get('language_pairs', {})}
    kept['aliases'] = list(dict.fromkeys(name for name in
                          [*kept.get('aliases', []), absorbed['name'], *absorbed.get('aliases', [])]
                          if name != kept['name']))
    kept['evidence'] = identities.append_evidence(kept.get('evidence', []), absorbed.get('evidence', []))
    if 'original_clothes' in kept or 'original_clothes' in absorbed:
        kept['original_clothes'] = wardrobe.merge_originals(
            kept.get('original_clothes', []), absorbed.get('original_clothes', []))
    state.setdefault('merged_cards', {})[source] = {'target': target, 'card': absorbed}
    if 'evidence' in state:
        state['evidence'].pop(source, None)
        state['evidence'][target] = {key: kept[key] for key in ('name', 'aliases', 'evidence', 'original_clothes')
                                     if key in kept}
    for scene in state['scenes']:
        if source not in scene['cast']:
            continue
        if target_version is not None:
            merge_scene_into_form(scene, cards, source, target, target_version)
            if scene['active'] and state['operation'] not in {'analyze', 'supplement', 'review_cards'}:
                schedule_scene_redraw(state, scene)
            continue
        original = wardrobe.cast_slots(scene, cards)
        source_groups = wardrobe.groups(planner.card_for_scene(scene, source, source, cards).get('wardrobe', {}))
        moved_slots = merge_scene_directions(scene, source, target, cards)
        target_groups = wardrobe.groups(planner.card_for_scene(scene, target, target, cards).get('wardrobe', {}))
        for old, new in moved_slots.items():
            if old == original[old] or old == new:
                continue
            for field in ('clothing', 'plot_items', 'hidden_wardrobe', 'wardrobe_adjustments', 'manual_wardrobe_adjustments'):
                rows = scene.get(field, {})
                if old in rows:
                    rows.setdefault(new, rows.pop(old))
            scene.get('looks', {}).pop(old, None)
        scene.get('looks', {}).pop(source, None)
        hidden = scene.get('hidden_wardrobe', {})
        if source in hidden:
            hidden[target] = list(dict.fromkeys([*hidden.get(target, []), *hidden.pop(source)]))
        for field in ('wardrobe_adjustments', 'manual_wardrobe_adjustments'):
            adjustments = scene.get(field, {})
            if source in adjustments:
                adjustments[target] = {**adjustments.pop(source), **adjustments.get(target, {})}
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
                if item['kind'] in {'worn', 'removed'}:
                    item = remap_scene_group(item, source_groups, target_groups)
                items.append(item)
            unique = {}
            for item in items:
                group = (wardrobe.plot_group(item, target_groups)
                         or wardrobe.group_name_key(item.get('group_label') or item.get('group') or ''))
                unique.setdefault((item['kind'], group, wardrobe.group_name_key(item['prompt'])), item)
            plot[target] = list(unique.values())
        if scene['active'] and state['operation'] not in {'analyze', 'supplement', 'review_cards'}:
            schedule_scene_redraw(state, scene)
    del cards[source]


def check_language_lock(settings, choices):
    for field in ('prompt_language', 'translate_features'):
        if field in choices and choices[field] != settings.get(field, DEFAULTS[field]):
            raise ValueError('项目已启动，不能更改绘图语言或自动翻译设置。')


def apply_prompt_settings(state, choices):
    if not isinstance(choices, dict):
        raise ValueError('提示词设置格式无效。')
    check_language_lock(state['settings'], choices)
    settings = project_settings(state['settings'])
    if 'reasoning_effort' in choices:
        validate_reasoning_effort(choices['reasoning_effort'])
        settings['reasoning_effort'] = choices['reasoning_effort']
    if 'prompt_concurrency_mode' in choices:
        settings['prompt_concurrency_mode'] = prompt_concurrency_mode(choices)
    if 'prompt_concurrency' in choices:
        settings['prompt_concurrency'] = prompt_concurrency(choices['prompt_concurrency'])
    settings.update({field: choices[field] for field in SCENE_OUTPUT_SETTINGS if field in choices})
    validate_scene_output_settings(settings)
    if 'replace_plot_clothing' in choices:
        if type(choices['replace_plot_clothing']) is not bool:
            raise ValueError('剧情道具替换开关必须为勾选或取消勾选。')
        settings['replace_plot_clothing'] = choices['replace_plot_clothing']
    if 'allow_model_clothing_exclusion' in choices:
        if type(choices['allow_model_clothing_exclusion']) is not bool:
            raise ValueError('允许模型排除服装必须为勾选或取消勾选。')
        settings['allow_model_clothing_exclusion'] = choices['allow_model_clothing_exclusion']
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
    if (style_changed or skill_changed) and state['operation'] not in {'analyze', 'supplement', 'review_cards'}:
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
    allow_exclusion = settings.get('allow_model_clothing_exclusion', True)
    styling = planner.scene_styling(scene, state['cards'], settings=settings, replace_plot_clothing=replace_plot_clothing,
                                    allow_model_clothing_exclusion=allow_exclusion)
    if scene.get('plot_items'):
        scene['plot_items'] = planner.with_temporary_plot_groups(scene['plot_items'], styling)
    positive, negative = planner.compose(scene, state['cards'], settings, styling=styling)
    looks = {key: row['look'] for key, row in styling.items() if row['look'] is not None}
    clothing = {key: row['clothing'] for key, row in styling.items() if row['clothing']}
    plot = {key: row['plot'] for key, row in styling.items() if row['plot']}
    slots = wardrobe.cast_slots(scene, state['cards'])
    decisions = {key: planner.wardrobe_decisions(scene, key, allow_exclusion) for key in slots}
    forms = tree_scenes.candidate_forms(scene, state['cards'], slots)
    for _ in range(count):
        candidate = {'id': uuid.uuid4().hex, 'seed': secrets.randbits(48), 'status': 'waiting',
                     'attempts': 0, 'positive': positive, 'negative': negative,
                     'affixes': [settings.get(field, DEFAULTS[field]) for field in planner.AFFIX_FIELDS],
                     'replace_plot_clothing': replace_plot_clothing,
                     'allow_model_clothing_exclusion': allow_exclusion,
                     'card_revision': scene.get('card_revision', 0)}
        if lang.bilingual(settings):
            candidate['language_pairs'] = {slot: list(row['pairs'].values())
                                           for slot, row in styling.items() if row.get('pairs')}
        if forms:
            candidate['cast_forms'] = forms
        if looks:
            candidate['looks'] = looks
        if clothing:
            candidate['clothing'] = clothing
        if plot:
            candidate['plot_items'] = plot
        if scene.get('hidden_wardrobe'):
            candidate['hidden_wardrobe'] = {key: list(ids) for key, ids in scene['hidden_wardrobe'].items()}
        if scene.get('cast_counts') or forms:
            candidate['cast_slots'] = list(slots.items())
        if any(decisions.values()):
            candidate['wardrobe_adjustments'] = decisions
        scene['candidates'].append(copy.deepcopy(candidate))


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
    if state.get('operation') == 'rerender' and not state.get('rerender_score', True):
        return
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
                    settings = {**state['settings'], 'replace_plot_clothing': candidate.get('replace_plot_clothing', True),
                                'allow_model_clothing_exclusion': candidate.get('allow_model_clothing_exclusion', True)}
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


def preview_candidate(settings, card, body, *, translate=None):
    view, seed = body.get('view'), body.get('seed')
    if not isinstance(view, str) or view not in PREVIEW_VIEWS:
        raise ValueError('请选择有效的预览角度。')
    if type(seed) is not int or not 0 <= seed < 2**48:
        raise ValueError('预览种子无效。')
    key, look = body['character'], body['look']
    use_wardrobe = look not in ('auto', 'none')
    if not use_wardrobe:
        closet = wardrobe.empty_closet()
    else:
        closet = wardrobe.clean(body['wardrobe'], card.get('original_clothes', []))
        closet['enabled'] = True
    appearance = planner.card_override(body['appearance'], allow_empty_colors=bool(card.get('form_groups')))
    profile = planner.card_profile({**card, 'override': appearance})
    body_preview = body.get('body_preview', profile['form_kind'] == 'nonhumanoid')
    if type(body_preview) is not bool:
        raise ValueError('角色预览构图无效。')
    subject_kind = body.get('subject_kind', card.get('subject_kind', 'individual'))
    if subject_kind not in ('individual', 'group'):
        raise ValueError('请选择个体或群体。')
    cards = {key: {**card, 'subject_kind': subject_kind,
                   'override': {**appearance, 'clothing_policy': 'auto'}, 'wardrobe': closet}}
    cards[key].pop('form_groups', None)
    body_framing = body_preview and subject_kind == 'individual'
    view_text = {'front': 'view from the front', 'left': 'view from the left',
                 'right': 'view from the right', 'back': 'view from behind'}[view]
    if subject_kind == 'group':
        positive = (f'wide shot, {view_text}, whole group together in frame, '
                    'natural arrangement, neutral setting, soft diffuse light')
        negative = 'isolated figure, multiple views, split screen, text'
    elif body_framing:
        positive = (f'wide shot, {view_text}, single subject, full silhouette in frame from end to end, '
                    'clear unobstructed body outline, natural pose and proportions for the described anatomy, '
                    'neutral background, soft diffuse light')
        negative = 'duplicate subject, lineup, multiple views, split screen, cropped silhouette, text'
    else:
        positive = ('solo, exactly one person standing alone, centered full-body portrait, '
                    f'{PREVIEW_VIEWS[view]}, natural standing pose suited to the described anatomy, '
                    'single figure filling 85% of the frame height, entire silhouette in frame, '
                    'plain light background, soft studio lighting')
        negative = ('multiple people, duplicate character, lineup, multiple views, character sheet, '
                    'split screen, cropped silhouette, text')
    if lang.chinese(settings):
        direction = {'front': '正面', 'left': '面向画面左侧的正侧面', 'right': '面向画面右侧的正侧面',
                     'back': '背面，背对镜头，不露脸'}[view]
        if subject_kind == 'group':
            positive = f'远景，{direction}，群体完整入镜，自然排列，中性背景，柔和散射光'
            negative = '孤立个体，多视图，分屏，文字'
        elif body_framing:
            positive = f'远景，{direction}，单一主体，全貌完整入镜，轮廓清晰无遮挡，姿势和比例自然，中性背景，柔和散射光'
            negative = '重复主体，列队，多视图，分屏，轮廓裁切，文字'
        else:
            positive = f'单人居中全身像，{direction}，站姿自然，符合角色的身体结构，人物占画面高度的85%，全身轮廓完整入镜，浅色纯背景，柔和影棚光'
            negative = '多人，重复角色，列队，多视图，分屏，角色设定表，人物轮廓裁切，文字'
    scene = {
        'cast': [key],
        # Leave people unset so compose appends one appearance without a numbered cast label.
        'positive': positive,
        'negative': negative,
    }
    if use_wardrobe:
        scene['looks'] = wardrobe.manual_looks(scene, cards, {key: look})
    elif look == 'none':
        cards[key]['override']['clothing_policy'] = 'none'
    else:
        scene['clothing'] = {key: {'text': wardrobe_import.preview_outfit_text(body.get('outfit'))}}
    if translate and lang.bilingual(settings) and settings['prompt_language'] == 'english_only':
        values = {**lang.appearance_values(appearance), **lang.scene_values(scene, key)}
        pairs = cards[key].setdefault('language_pairs', {})
        missing = lang.pending(values, pairs, settings)
        if missing:
            pairs.update(translate(missing))
    positive, negative = planner.compose(scene, cards, settings, appearance_first=body_framing, preview=True)
    candidate = {'seed': seed, 'positive': positive, 'negative': negative}
    if body_framing:
        candidate['preview_size'] = (1024, 1024)
    return candidate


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
        allow_exclusion = settings.get('allow_model_clothing_exclusion', True)

        def expected(replace, exclusion):
            styling = planner.scene_styling(scene, state['cards'], settings=settings, replace_plot_clothing=replace,
                                            allow_model_clothing_exclusion=exclusion)
            looks = {key: row['look'] for key, row in styling.items() if row['look'] is not None}
            positive, negative = planner.compose(scene, state['cards'], settings, styling=styling)
            return looks, positive, negative

        looks, positive, negative = expected(replace_plot_clothing, allow_exclusion)
        candidate = next((item for item in completed if item.get('looks', {}) == looks
                          and (item.get('positive'), item.get('negative')) == (positive, negative)), None)
        if candidate is None and state['operation'] in {'initial', 'render_initial'}:
            # A first-pass candidate can have settings from before the task was paused.
            affixes = [settings.get(field, DEFAULTS[field]) for field in planner.AFFIX_FIELDS]
            choices = {(replace_plot_clothing, allow_exclusion): (looks, positive, negative)}
            for item in completed:
                flags = (item.get('replace_plot_clothing', True), item.get('allow_model_clothing_exclusion', True))
                if flags not in choices:
                    choices[flags] = expected(*flags)
                saved_looks, expected_positive, expected_negative = choices[flags]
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
    state.pop('rerender_score', None)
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


def translate_for_render(folder, state, api, stop):
    settings = state['settings']
    if not lang.bilingual(settings):
        return
    cards = state['cards']
    scope = state.get('rerender_ids')
    needed = {}
    for scene in state['scenes']:
        if scope is not None and scene['id'] not in scope:
            continue
        for slot, key in wardrobe.cast_slots(scene, cards).items():
            values = needed.setdefault(key, {})
            known = scene.get('language_pairs', {}).get(slot, {})
            values.update({s: k for s, k in lang.scene_values(scene, slot).items() if s not in known})
    batches = []
    for key, card in cards.items():
        if scope is not None and key not in needed:
            continue
        values = needed.get(key, {})
        for version in ('', *card.get('appearance_versions', {})):
            current = planner.card_for_version(card, version)
            values.update(lang.appearance_values({**current, **(current.get('override') or {})}))
            values.update(lang.wardrobe_values(current.get('wardrobe', {})))
        pairs = card.setdefault('language_pairs', {})
        missing = list(lang.pending(values, pairs, settings).items())
        for i in range(0, len(missing), 48):
            batches.append((card, dict(missing[i:i+48])))

    def translate(entry):
        card, batch = entry
        return card, lang.translate(api, batch, settings, card['name'])

    if batches:
        check_cancelled(stop)
        update(folder, state, 'feature_translation', f'正在翻译角色特征与服装（0 / {len(batches)} 批）')
        results = parallel_batches(batches, translate, lambda: live_batch_limit(stop, settings, 'card_concurrency'),
                                   stopped=lambda: stop is not None and stop.is_set())
        for index, (card, translated) in enumerate(results, 1):
            card['language_pairs'].update(translated)
            update(folder, state, 'feature_translation', f'正在翻译角色特征与服装（{index} / {len(batches)} 批）')
        check_cancelled(stop)
    for scene in state['scenes']:
        if count := scene.get('enqueue_after_translation'):
            enqueue(state, scene, count)
            scene.pop('enqueue_after_translation')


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
        with LOCK:
            state['settings'].update(stop.concurrency)
            api = TextAPI(state['settings'], key, lambda: check_cancelled(stop),
                          scene_log_dir=folder)
            stop.scene_limit = api.scene_limit
        if operation in {'analyze', 'supplement'}:
            if operation == 'supplement':
                supplement_scenes(folder, state, book, api, stop)
            else:
                analyze_book(folder, state, book, api, stop)
            review_ready = True
            return
        update(folder, state, 'connection', '正在连接本地 ComfyUI')
        comfy = ComfyAPI(state['settings'])
        comfy.check()
        if operation == 'initial':
            analyze_book(folder, state, book, api, stop)
        translate_for_render(folder, state, api, stop)
        rerender_ids = state.get('rerender_ids')
        for scene in state['scenes']:
            candidates = [item for item in scene['candidates'] if current_candidate(scene, item)]
            if (scene['active'] and not scene['skipped'] and 'people' not in scene and scene['cast']
                    and not scene.get('manual_prompt') and (rerender_ids is None or scene['id'] in rerender_ids)
                    and not (state.get('migrated_from') and scene.get('positive'))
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
                    update(folder, state, 'prompting', '正在为备用场景撰写提示词')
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
            state.pop('rerender_score', None)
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
                    state.pop('supplement_attempt', None)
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
        elif state['operation'] == 'supplement':
            state.pop('supplement_attempt', None)
            state.update(status='review_cards', operation='review_cards')
            message = '已取消补提取，可以继续检查角色卡。'
        elif state['operation'] == 'rerender':
            skipped = set(state.pop('rerender_skipped', []))
            redraw_ids = state.pop('rerender_ids', [])
            state.pop('rerender_counts', None)
            state.pop('rerender_score', None)
            single_scene = state.pop('rerender_scope', None) == 'scene'
            for scene in state['scenes']:
                if single_scene and scene['id'] not in redraw_ids:
                    continue
                if scene['id'] in skipped:
                    scene['skipped'] = True
                scene.pop('vision_job', None)
                scene.pop('enqueue_after_translation', None)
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


def change_running_concurrency(folder, state, body):
    with LOCK:
        job = JOBS.get(folder.name)
        if job is None or job.is_set() or state['status'] not in {'queued', 'running'}:
            raise ValueError('任务已停止，请在恢复任务或提示词设置中调整并发。')
        phase = body.get('stage', 'prompting')
        if 'stage' in body and phase != state.get('stage'):
            raise ValueError('任务阶段已改变，请重新打开并发设置。')
        if phase in BATCH_CONCURRENCY_FIELDS:
            field = BATCH_CONCURRENCY_FIELDS[phase]
            changes = {field: batch_concurrency(body.get(field), '并发上限')}
        elif phase == 'prompting':
            if 'prompt_concurrency_mode' not in body:
                raise ValueError('请选择并发模式。')
            mode = prompt_concurrency_mode(body)
            count = body.get('prompt_concurrency') if mode == 'manual' else state['settings'].get(
                'prompt_concurrency', DEFAULT_MANUAL_PROMPT_CONCURRENCY)
            changes = {'prompt_concurrency_mode': mode, 'prompt_concurrency': prompt_concurrency(count)}
        else:
            raise ValueError('当前阶段无法调整并发。')
        state['settings'].update(changes)
        atomic(folder / 'project.json', json.dumps(state, ensure_ascii=False, indent=2).encode('utf-8'))
        job.concurrency.update(changes)
        if phase == 'prompting' and job.scene_limit is not None:
            job.scene_limit.reconfigure(changes)
        return changes


def project_listing(path):
    # Listing must never migrate a project or let a damaged file hide other projects.
    try:
        return summary(json.loads(path.read_bytes()))
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        return dict(id=path.parent.name, project_name='无法读取项目文件', status='error')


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
    concurrency_field = BATCH_CONCURRENCY_FIELDS.get(stage)
    adjustable_stage = stage if status == 'running' and (concurrency_field or stage == 'prompting') else None
    return {**{key: state[key] for key in ('id', 'chapter_count', 'exports', 'operation')},
            'project_name': state.get('project_name', ''), 'source_format': state.get('source_format', 'epub'),
            'status': status, 'stage': stage, 'message': message, 'progress': progress, 'can_cancel': can_cancel,
            'live_prompt_limit': job.scene_limit.parallelism() if job and job.scene_limit else None,
             'can_adjust_prompt_concurrency': status == 'running' and stage == 'prompting',
            'adjustable_concurrency_stage': adjustable_stage,
            'live_batch_limit': live_batch_limit(job, state['settings'], concurrency_field) if concurrency_field else None,
            'can_edit_paused_cards': can_edit_cards,
            'can_edit_cards': can_edit_cards or (job is None and status == 'ready' and bool(state['cards'])), 'can_pause_to_edit': can_pause_to_edit,
            'can_merge_cards': job is None and status in {'review_cards', 'paused', 'error', 'canceled', 'ready'}
                               and len(state['cards']) > 1,
            'can_edit_prompts': job is None and status != 'imported',
            'can_delete': job is None}


def diagnostic_files(folder):
    return [name for name in (SCENE_ERROR_LOG, SCENE_RESPONSE_LOG, ANALYSIS_USAGE_LOG) if (folder / name).is_file()]


REVIEW_PAGE_SIZES = {10, 20, 50, 100}
REVIEW_FILTERS = {'all', 'redrawn', 'selected', 'unselected', 'skipped', 'plot_pending', 'form_pending'}


def review_stats(scenes, scoring_enabled):
    selected = scored = images = 0
    can_apply = False
    for scene in scenes:
        if not scene['active']:
            continue
        picked = bool(scene['selected']) and not scene['skipped']
        selected += picked
        latest = [item for item in completed_images(scene) if current_candidate(scene, item)]
        done = sum(scoring_client.valid(item.get('hq')) for item in latest)
        scored += done
        images += len(latest)
        if scoring_enabled and picked and not can_apply and not scene.get('manual_selection') and latest and done == len(latest):
            winner = hq_winner(scene)
            can_apply = winner['id'] != scene['selected']
    return {'selected': selected, 'scored': scored, 'images': images, 'can_apply': can_apply}


def scene_plot_status(scene, cards, settings):
    if not any(scene.get('plot_items', {}).values()):
        return {}
    styling = planner.scene_styling(scene, cards, replace_plot_clothing=settings.get('replace_plot_clothing', True),
                                    allow_model_clothing_exclusion=settings.get('allow_model_clothing_exclusion', True))
    return {key: value['plot'] for key, value in styling.items() if value['plot']}


def scene_wardrobe_items(scene, person):
    clothing = scene.get('clothing', {}).get(person, {})
    look = scene.get('looks', {}).get(person, clothing)
    items = {item['id']: item for item in look.get('items', []) + scene.get('plot_items', {}).get(person, [])}
    if look is clothing and clothing.get('text'):
        items['free_text'] = {}
    return items


def review_slice(scenes, last_redraw, query, plot_status=None):
    try:
        page = int(query.get('page', ['1'])[0])
        size = int(query.get('page_size', ['20'])[0])
    except ValueError:
        raise ValueError('页码或每页幕数无效。') from None
    filter_name = query.get('filter', ['all'])[0]
    if page < 1 or size not in REVIEW_PAGE_SIZES or filter_name not in REVIEW_FILTERS:
        raise ValueError('页码、筛选或每页幕数无效。')
    focus = query.get('focus_scene', [''])[0]
    all_scenes = scenes
    redrawn = set(last_redraw['ids']) if last_redraw else set()
    if not focus and 'redraw_export' in query and query['redraw_export'][0] != (last_redraw or {}).get('export', ''):
        filter_name, page = ('redrawn' if redrawn else 'all'), 1
    if filter_name == 'redrawn' and not redrawn:
        filter_name = 'all'
    if filter_name == 'redrawn':
        scenes = [scene for scene in scenes if scene['id'] in redrawn]
    elif filter_name == 'skipped':
        scenes = [scene for scene in scenes if scene['skipped']]
    elif filter_name == 'plot_pending':
        scenes = [scene for scene in scenes if plot_status is not None and any(
            item['status'] not in {'applied', 'disabled'}
            for items in plot_status(scene).values() for item in items)]
    elif filter_name == 'form_pending':
        scenes = [scene for scene in scenes if scene.get('cast_form_pending')]
    elif filter_name in {'selected', 'unselected'}:
        scenes = [scene for scene in scenes if not scene['skipped']
                  and bool(scene['selected']) == (filter_name == 'selected')]
    if focus:
        index = next((i for i, scene in enumerate(scenes) if scene['id'] == focus), None)
        if index is None and filter_name != 'all':
            index = next((i for i, scene in enumerate(all_scenes) if scene['id'] == focus), None)
            if index is not None:
                scenes, filter_name = all_scenes, 'all'
        if index is not None:
            page = index // size + 1
    total = len(scenes)
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    return scenes[(page - 1) * size:page * size], {
        'page': page, 'page_size': size, 'pages': pages, 'total': total, 'filter': filter_name,
    }


def review_scene_rows(folder, scenes, cards, settings):
    if not scenes:
        return []
    book = read(folder, 'book.json')
    anchors = {s['anchor'] for s in scenes}
    chapters = {i: book['chapters'][i] for i in {s['chapter'] for s in scenes}}
    texts = {p['id']: p['text'] for chapter in chapters.values() for p in chapter['paragraphs'] if p['id'] in anchors}
    rows = []
    for scene in scenes:
        row = {**scene, 'text': texts[scene['anchor']][:2000],
               'chapter_title': chapters[scene['chapter']]['title']}
        if any(scene.get('plot_items', {}).values()):
            row['plot_status'] = scene_plot_status(scene, cards, settings)
        row['wardrobe_status'] = {}
        row['cast_slots'] = list(wardrobe.cast_slots(scene, cards).items())
        fallback = {**row.pop('cast_form_pending', {}), **row.get('cast_form_fallback', {})}
        if fallback:
            row['cast_form_fallback'] = {slot: True for slot, key in row['cast_slots'] if slot in fallback or key in fallback}
        resolved = {slot: planner.scene_version_id(scene, slot, key, cards[key])
                    for slot, key in row['cast_slots'] if key in cards and
                    (cards[key].get('default_appearance_name') or slot in row.get('cast_form_fallback', {}))}
        if resolved:
            row['resolved_cast_versions'] = resolved
        row['tree_positions'] = tree_scenes.positions(scene, cards)
        row['cast_subject_kinds'] = {slot: planner.form_subject_kind(cards[key], planner.scene_version_id(scene, slot, key, cards[key]))
                                     for slot, key in row['cast_slots'] if key in cards}
        for key, _ in row['cast_slots']:
            decisions = planner.wardrobe_decisions(scene, key, settings.get('allow_model_clothing_exclusion', True),
                                                  include_manual=False)
            if decisions:
                items = scene_wardrobe_items(scene, key)
                row['wardrobe_status'][key] = {item: value for item, value in decisions.items() if item in items}
        winner = hq_winner(scene) if settings['hq_enabled'] else None
        row['hq_recommended'] = winner['id'] if winner else None
        rows.append(row)
    return rows


def details(folder, state, review_query=None):
    scenes = sorted((s for s in state['scenes'] if s['active']),
                    key=lambda s: (s['chapter'], int(s['anchor'].split('p')[1])))
    saved_cards = state['cards']
    first_seen = dict.fromkeys(key for scene in scenes for key in scene['cast'] if key in saved_cards)
    unseen = sorted(saved_cards.keys() - first_seen.keys(), key=lambda key: (saved_cards[key]['name'].casefold(), key))
    card_order = [*first_seen, *unseen]
    cards = {key: {**card, 'traits': planner.original_card_traits(card),
                   'appearance': planner.card_appearance(planner.card_for_version(card, '')),
                    'editable_appearance': planner.editable_card(card),
                    'original_appearance': planner.editable_card(card, original=True),
                   'subject_kind': card.get('subject_kind', 'individual'),
                   'wardrobe': wardrobe.normalize(card.get('wardrobe', {}))}
             for key, card in saved_cards.items()}
    overview = summary(state)
    for character, card in cards.items():
        if card.get('form_tree') and (state['status'] == 'review_cards' or overview['can_edit_cards']):
            card['tree_view'] = tree_editor.describe(state, character)
        if card.get('form_groups'):
            groups = {}
            for key, group in card['form_groups'].items():
                shared = {field: value for field, value in group['shared'].items() if field != 'clothing_policy'}
                forms = {version: planner.group_form_overrides(group, change) for version, change in group['forms'].items()}
                groups[key] = {'name': group['name'], 'shared': shared, 'forms': forms,
                               'subject_kind': planner.group_subject_kind(card, group)}
                if not forms and 'wardrobe' in group:
                    groups[key]['wardrobe'] = group['wardrobe']
            card['form_groups'] = groups
    if any(card.get('default_appearance_name') for card in cards.values()):
        for scene in state['scenes']:
            refs = {(key, planner.scene_version_id(scene, slot, key, cards[key]))
                    for slot, key in wardrobe.cast_slots(scene, cards).items()
                    if cards.get(key, {}).get('default_appearance_name')}
            for key, version in refs:
                cards[key].setdefault('appearance_version_counts', Counter())[version] += 1
    last_redraw = state.get('last_redraw')
    if last_redraw and state['exports'] and last_redraw['export'] == state['exports'][0]['filename']:
        last_redraw = None
    output = {**overview, 'settings': project_settings(state['settings']), 'cards': cards,
              'card_order': card_order, 'scenes': [],
              'wardrobe_groups': wardrobe.DEFAULT_GROUPS, 'last_redraw': last_redraw}
    output['hq_warning'] = state.get('hq_warning', '')
    output['allow_supplement'] = allow_supplement(state)
    output['supplement_result'] = state.get('supplement_result')
    output['settings_source'] = state.get('settings_source', 'initial')
    output['scene_logs'] = diagnostic_files(folder)
    if output['source_format'] == 'txt' and output['status'] == 'imported':
        book = read(folder, 'book.json')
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
    if output['status'] == 'ready' and review_query is not None:
        output['review_stats'] = review_stats(scenes, output['settings']['hq_enabled'])
        scenes, output['review_page'] = review_slice(scenes, last_redraw, review_query, lambda scene:
            scene_plot_status(scene, cards, output['settings']))
    output['scenes'] = review_scene_rows(folder, scenes, cards, output['settings'])
    return output


class DesktopServer(ThreadingHTTPServer):
    def __init__(self, *args, **kwargs):
        self.tabs = set()
        self.deadline = None
        self.active = 0
        self.stopping = False
        self.keep_alive = False
        super().__init__(*args, **kwargs)

    def touch(self, tab, event):
        if event == 'close':
            self.tabs.discard(tab)
            if not self.tabs:
                self.deadline = time.monotonic() + 5  # Allow a page reload.
        else:
            self.tabs.add(tab)
            self.deadline = None

    def service_actions(self):
        if self.keep_alive or self.stopping or self.deadline is None or not LOCK.acquire(False):
            return
        try:
            if self.tabs or time.monotonic() < self.deadline or self.active or JOBS or PROJECT_DELETIONS:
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
        try:
            self.dispatch(self.get_request)
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
            self.json_reply({'error': f'无法读取项目。{error}'}, 400)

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
        url = urlsplit(self.path)
        path = url.path
        if path in {'/', '/app.js', '/wardrobe.js', '/tree-editor.js', '/style.css'}:
            return self.file_reply(STATIC / ('index.html' if path == '/' else path[1:]))
        if path == '/api/projects':
            with LOCK:
                return self.json_reply([project_listing(file)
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
            state = read(folder) if tail is None else json.loads((folder / 'project.json').read_bytes())
            if tail is None:
                query = parse_qs(url.query, keep_blank_values=True)
                try:
                    value = details(folder, state, query if 'page' in query else None)
                except ValueError as error:
                    return self.json_reply({'error': str(error)}, 400)
            elif tail == 'progress':
                value = summary(state)
                value['scene_logs'] = diagnostic_files(folder)
        if tail is None or tail == 'progress':
            return self.json_reply(value)
        if re.fullmatch(r'images/[a-f0-9]{32}\.(png|jpg)', tail):
            return self.file_reply(folder / tail)
        if tail in {SCENE_ERROR_LOG, SCENE_RESPONSE_LOG, ANALYSIS_USAGE_LOG}:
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
                r'(start|supplement|reset-defaults|resume|pause|cancel|new-task|rename|delete|cards|merge-characters|tree-editor|appearance-version|prompt-settings|prompt-concurrency|workflow|diagnostics|preview-character|preview-outfit|preview-wardrobe|copy-form-wardrobe|generate-wardrobe|generate|rerender|scene|hq|hq-test|hq-settings|apply-hq|export)',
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
                if action == 'prompt-concurrency':
                    changes = change_running_concurrency(folder, state, body)
                    return self.json_reply({**summary(state), 'changes': changes})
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
                    diagnostics = state['settings'].get('log_raw_scene_responses', DEFAULT_LOG_RAW_SCENE_RESPONSES)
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
                elif action == 'supplement':
                    if not allow_supplement(state):
                        raise ValueError('多形态项目不支持补提取缺幕。')
                    if state['status'] != 'review_cards' or not missing_scene_counts(state):
                        raise ValueError('只有分析完成且仍有缺幕时才能补提取。')
                    self.edit_cards(state, body.get('cards', {}))
                    state.pop('supplement_result', None)
                    state['operation'] = 'supplement'
                    state['supplement_attempt'] = uuid.uuid4().hex
                    start(folder, state, key.strip())
                elif action == 'resume':
                    if summary(state)['status'] not in {'paused', 'error', 'canceled'}:
                        raise ValueError('当前没有可恢复的任务。')
                    connection = body.get('settings', {})
                    settings = dict(state['settings'])
                    check_language_lock(settings, connection)
                    for name in (*TEXT_API_SETTINGS, 'comfy_url', *SCENE_OUTPUT_SETTINGS,
                                 *PROMPT_CONCURRENCY_SETTINGS, *ANALYSIS_SETTINGS, *CARD_SETTINGS, *IDENTITY_SETTINGS):
                        if name in connection:
                            settings[name] = connection[name]
                    settings = clean_settings(settings)
                    if state['operation'] == 'initial' and not any(s['candidates'] for s in state['scenes']):
                        state['operation'] = 'analyze'
                    if state['operation'] not in {'analyze', 'supplement'}:
                        ComfyAPI(settings).require_workflow()
                    if 'cards' in body or 'redraw_cards' in body:
                        self.edit_paused_cards(state, body)
                    if (state['operation'] in {'analyze', 'supplement'} and
                            any(settings[name] != state['settings'].get(name) for name in ANALYSIS_SETTINGS) and
                            (folder / 'analysis-batches.json').is_file()):
                        book = read(folder, 'book.json')
                        requested = supplement_requests(state, book) if state['operation'] == 'supplement' else None
                        _, unread = legacy_analysis(folder, book) if requested is None else ({}, {})
                        migrate_analysis_scopes(folder, state, book, read(folder, 'analysis-batches.json'),
                                                unread, requested)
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
                    changed = tree_scenes.affected_scenes(state, body.get('cards', {}), self.edit_cards)
                    if state['operation'] not in {'analyze', 'supplement', 'review_cards'}:
                        schedule_card_redraws(state, changed)
                    target = body.get('target')
                    if body.get('same_name') is True:
                        sources = existing_narrator_matches(folder, state, target)
                        if 'sources' not in body:
                            return self.json_reply({'sources': sources})
                        if not sources or body['sources'] != sources:
                            raise ValueError('同名角色列表已变化，请重新核对。')
                        for source in sources:
                            merge_character(state, source, target, body.get('target_version'))
                    else:
                        merge_character(state, body.get('source'), target, body.get('target_version'))
                    save(folder, state)
                elif action == 'tree-editor':
                    self.wardrobe_card(state, body)
                    return self.json_reply(tree_editor.request(state, body))
                elif action == 'appearance-version':
                    if state['cards'].get(body.get('character'), {}).get('form_tree'):
                        raise ValueError('请使用形态树编辑器调整该角色。')
                    if state['status'] != 'review_cards' and not summary(state)['can_edit_cards']:
                        raise ValueError('请在可编辑角色卡的状态下调整外貌版本。')
                    if body.get('preview_delete') is True:
                        _, _, affected = affected_form_slots(state, body.get('character'), body.get('version'))
                        scenes = [{'id': scene['id'], 'title': scene['title'], 'chapter': scene['chapter'] + 1,
                                   'active': scene['active'], 'slots': len(slots)} for scene, slots in affected]
                        return self.json_reply({'scenes': scenes})
                    changed = tree_scenes.affected_scenes(state, body.get('cards', {}), self.edit_cards)
                    affected = change_appearance_version(state, body.get('character'), body.get('version'), body)
                    if state['operation'] not in {'analyze', 'supplement', 'review_cards'}:
                        schedule_card_redraws(state, changed)
                    save(folder, state)
                    return self.json_reply({'affected': affected})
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
                elif action == 'copy-form-wardrobe':
                    card = self.wardrobe_card(state, body)
                    if not card.get('form_groups'):
                        raise ValueError('请选择有形态组的角色。')
                    return self.json_reply(wardrobe.copy_preview(body.get('source'), body.get('target'),
                                                                 card.get('original_clothes', [])))
                elif action in {'cards', 'generate'}:
                    if action == 'cards' and body.get('redraw_changes') is True:
                        if state['status'] != 'ready':
                            raise ValueError('请在全书出图完成后使用改卡重绘。')
                        ids = tree_scenes.affected_scenes(state, body.get('cards', {}), self.edit_cards)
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
                    scene = self.edit_scene(folder, state, body)
                    if body.get('review_update') is True:
                        settings = project_settings(state['settings'])
                        row = review_scene_rows(folder, [scene], state['cards'], settings)[0]
                        return self.json_reply({'scene': row, 'review_stats': review_stats(
                            state['scenes'], settings['hq_enabled'])})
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

    def cache_pairs(self, folder, person, pairs):
        # Previews can finish while the user edits other cards. Only merge the source-keyed cache.
        with LOCK:
            if folder.name in JOBS:
                raise ValueError('当前项目正在运行，请等待。')
            latest = read(folder)
            cache = latest['cards'][person].setdefault('language_pairs', {})
            for source, pair in pairs.items():
                cache.setdefault(source, pair)
            save(folder, latest)
            return {source: cache[source] for source in pairs}

    def preview_character(self, folder, body):
        with LOCK:
            if folder.name in JOBS:
                return self.json_reply({'error': '当前项目正在运行，请等待。'}, 409)
            if not (folder / 'project.json').is_file():
                return self.json_reply({'error': '项目不存在。'}, 404)
            state = read(folder)
        card = self.wardrobe_card(state, body)
        settings = state['settings']
        added = {}

        def translate(values):
            connection = body.get('settings', {})
            if not isinstance(connection, dict):
                raise ValueError('文本 API 连接设置无效。')
            config = {**settings, **{name: connection[name] for name in TEXT_API_SETTINGS if name in connection}}
            api = TextAPI(clean_settings(config), body.get('key', '').strip() or os.environ.get('OPENAI_API_KEY', ''))
            pairs = lang.translate(api, values, settings, card['name'])
            added.update(self.cache_pairs(folder, body['character'], pairs))
            return added

        candidate = preview_candidate(settings, card, body, translate=translate)
        if body.get('prepare_only') is True:
            return self.json_reply({'language_pairs': added})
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
                                       TEXT_API_SETTINGS if name in connection}})
        saved = card.get('override') or {'traits': planner.original_card_traits(card), 'tag': ''}
        appearance = planner.card_override(body.get('appearance', saved), allow_empty_colors=bool(card.get('form_groups')))
        api = TextAPI(settings, key or os.environ.get('OPENAI_API_KEY', ''))
        try:
            if preview:
                subject_kind = body.get('subject_kind', card.get('subject_kind', 'individual'))
                result = wardrobe_import.design_preview_outfit(
                    api, card['name'], appearance, body.get('previous', []), subject_kind=subject_kind,
                    settings=settings, pairs=card.get('language_pairs', {}))
            else:
                result = wardrobe_import.generate(api, card['name'], appearance, body.get('wardrobe'),
                                                  card.get('original_clothes', []), body.get('preferences', ''),
                                                  settings=settings)
            if result.get('language_pairs'):
                result['language_pairs'] = self.cache_pairs(folder, body['character'], result['language_pairs'])
        except ProviderError as error:
            if error.status == 401:
                raise ProviderError(f'文本模型鉴权失败，请检查 API Key 是否与当前 API 地址匹配。{error}', 401) from None
            raise
        return self.json_reply(result)

    def edit_cards(self, state, changes):
        cards = state['cards']
        previous_cards = cards.copy()
        if not isinstance(changes, dict) or changes.keys() - cards.keys():
            raise ValueError('包含未知角色或角色卡格式无效。')
        changed = set()
        for key, change in changes.items():
            card = cards[key]
            if not isinstance(change, dict):
                raise ValueError(f'{card["name"]}：角色卡格式无效。')
            if card.get('form_tree'):
                if change and tree_editor.commit(state, key, change, sync=False):
                    changed.add(key)
                continue
            subject_kind = change.get('subject_kind', card.get('subject_kind', 'individual'))
            if subject_kind not in ('individual', 'group'):
                raise ValueError(f'{card["name"]}：请选择个体或群体。')
            if card.get('form_groups'):
                try:
                    appearance_changed = edit_grouped_card(state, key, change)
                except ValueError as error:
                    raise ValueError(f'{card["name"]}：{error}') from None
                kind_changed = set_card_subject_kind(state, key, subject_kind)
                if appearance_changed or kind_changed:
                    changed.add(key)
                continue
            if not {'tag', 'traits'} <= change.keys() <= (
                    {'tag', 'traits', 'colors', 'wardrobe', 'subject_kind'} | planner.CARD_PROFILE_DEFAULTS.keys()):
                raise ValueError(f'{card["name"]}：角色卡格式无效。')
            previous_profile = planner.card_profile(card)
            change = {**previous_profile, **change}
            try:
                same_appearance = all(change.get(field) == value for field, value in planner.editable_card(card).items())
                if same_appearance:
                    override = planner.editable_card(card)
                elif 'colors' in card or 'colors' in card.get('override', {}) or 'colors' in change:
                    override = planner.card_override({**change, 'colors': change.get('colors')})
                else:
                    override = planner.card_override(change)
                if 'wardrobe' in change:
                    previous = wardrobe.normalize(card.get('wardrobe', {}))
                    updated = wardrobe.clean(change['wardrobe'], card.get('original_clothes', []))
                    if previous != updated:
                        card['wardrobe'] = updated
                        if previous['enabled'] or updated['enabled']:
                            changed.add(key)
                            for scene in state['scenes']:
                                for slot, card_key in wardrobe.cast_slots(scene, cards).items():
                                    if card_key == key:
                                        scene.get('looks', {}).pop(slot, None)
            except ValueError as error:
                raise ValueError(f'{card["name"]}：{error}') from None
            if 'colors' in override:
                original = planner.editable_card(card, original=True)
                saved = planner.editable_card(card)
            else:
                original = {'tag': '', 'traits': planner.original_card_traits(card),
                            **planner.card_profile(card, original=True)}
                saved = {**(card.get('override') or original), **previous_profile}
            if override != saved:
                changed.add(key)
                if override['clothing_policy'] != previous_profile['clothing_policy']:
                    for scene in state['scenes']:
                        for slot, card_key in wardrobe.cast_slots(scene, cards).items():
                            if card_key != key:
                                continue
                            for field, flag in (('looks', 'mode'), ('clothing', 'manual')):
                                entries = scene.get(field, {})
                                if entries.get(slot, {}).get(flag) not in (True, 'manual'):
                                    entries.pop(slot, None)
                if override == original:
                    card.pop('override', None)
                else:
                    card['override'] = {field: value for field, value in override.items()
                                        if field not in previous_profile or original[field] != value}
            if set_card_subject_kind(state, key, subject_kind):
                changed.add(key)
        if changed:
            # Validate all submitted drafts against their original stamps before updating dependents.
            changed.update(tree_cards.save_body_edits(cards, previous_cards, changed))
        return changed

    def edit_paused_cards(self, state, body):
        if not summary(state)['can_edit_paused_cards']:
            raise ValueError('请先暂停任务并等角色卡生成后再编辑。')
        redraw = body.get('redraw_cards', [])
        if not isinstance(redraw, list) or any(not isinstance(key, str) or key not in state['cards'] for key in redraw):
            raise ValueError('包含未知的重绘角色。')
        changed = tree_scenes.affected_scenes(state, body.get('cards', {}), self.edit_cards, redraw)
        if state['operation'] not in {'analyze', 'supplement'}:
            schedule_card_redraws(state, changed)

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
        return scene

    def edit_scene_prompt(self, state, scene, body):
        cards = state['cards']
        if 'cast_versions' in body:
            set_scene_versions(state, scene, body['cast_versions'])
        slots = wardrobe.cast_slots(scene, cards)
        edited_prompt = 'positive' in body or 'negative' in body
        if edited_prompt:
            for field in ('positive', 'negative'):
                if field in body:
                    scene[field] = prompt_text(body[field])
            scene['manual_prompt'] = True
            scene.pop('rewrite_manual_prompt', None)
        if 'people' in body:
            scene['people'] = planner.cast_directions(body['people'], slots)
        slot_cards = {slot: planner.card_for_scene(scene, slot, key, cards) for slot, key in slots.items()}
        if 'looks' in body:
            scene['looks'] = wardrobe.manual_looks(scene, cards, body['looks'], slot_cards=slot_cards)
        if 'plot_items' in body:
            scene['plot_items'] = planner.edit_plot_items(scene, state['cards'], body['plot_items'])
        if 'clothing' in body:
            clothing = body['clothing']
            if not isinstance(clothing, dict) or clothing.keys() - slots.keys():
                raise ValueError('服装描述包含未知角色。')
            edited = {}
            for key, value in clothing.items():
                if slot_cards[key].get('wardrobe', {}).get('enabled'):
                    raise ValueError('启用自定义衣柜的角色请通过本幕搭配编辑服装。')
                edited[key] = {'text': planner.clothing_text(value), 'manual': True}
            scene.setdefault('clothing', {}).update(edited)
            for key in edited:
                scene.get('looks', {}).pop(key, None)
        if 'hidden_wardrobe' in body:
            changes = body['hidden_wardrobe']
            if not isinstance(changes, dict) or changes.keys() - slots.keys():
                raise ValueError('镜头可见性包含未知角色。')
            for key, ids in changes.items():
                allowed = scene_wardrobe_items(scene, key)
                if not isinstance(ids, list) or any(not isinstance(item, str) or item not in allowed for item in ids):
                    raise ValueError('镜头可见性包含未采用的单品。')
                scene.setdefault('hidden_wardrobe', {})[key] = list(dict.fromkeys(ids))
        if 'manual_wardrobe_adjustments' in body:
            changes = body['manual_wardrobe_adjustments']
            if not isinstance(changes, dict) or changes.keys() - slots.keys():
                raise ValueError('服装调整包含未知角色。')
            for key, decisions in changes.items():
                allowed = scene_wardrobe_items(scene, key)
                if not isinstance(decisions, dict) or any(
                        item not in allowed or decision not in ('visible', 'out_of_frame', 'not_worn') or
                        (decision == 'not_worn' and (item == 'free_text' or allowed[item].get('kind') == 'held'))
                        for item, decision in decisions.items()):
                    raise ValueError('服装调整包含未采用的单品或不适用的状态。')
                scene.setdefault('manual_wardrobe_adjustments', {})[key] = decisions
        if 'cast_counts' in body:
            counts = body['cast_counts']
            groups = {key for key in scene['cast'] if planner.card_for_scene(scene, key, key, cards).get('subject_kind') == 'group'}
            if (not isinstance(counts, dict) or counts.keys() - set(scene['cast']) or
                    any(type(n) is not int or n < 1 or
                        (n > 1 and key in groups) for key, n in counts.items())):
                raise ValueError('请为本幕角色填写有效的出镜数量。')
            previous = scene.get('cast_counts', {})
            counts = {**{key: n for key, n in previous.items() if key in groups},
                      **{key: n for key, n in counts.items() if n > 1}}
            if counts != previous:
                scene['cast_counts'] = counts
                reset_cast_staging(scene, wardrobe.cast_slots(scene, cards))
                if state['status'] == 'ready':
                    schedule_scene_redraw(state, scene, rewrite_manual=True)
                return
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
        score = body.get('score', True)
        if type(score) is not bool:
            raise ValueError('重绘后自动评分必须为勾选或取消勾选。')
        state['rerender_ids'] = list(dict.fromkeys(ids))
        state['rerender_counts'] = dict.fromkeys(state['rerender_ids'], count)
        state['rerender_score'] = score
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
                    for person, card_key in wardrobe.cast_slots(scene, state['cards']).items():
                        card = planner.card_for_scene(scene, person, card_key, state['cards'])
                        closet = card.get('wardrobe', {})
                        if closet.get('enabled') and closet['items'] and planner.card_profile(card)['clothing_policy'] == 'auto':
                            previous = looks.get(person, {})
                            looks[person] = wardrobe.random_look(closet, previous)
                            allow_exclusion = state['settings'].get('allow_model_clothing_exclusion', True)
                            decisions = planner.wardrobe_decisions(scene, person, allow_exclusion)
                            hidden_groups = {item['group'] for item in previous.get('items', [])
                                             if decisions.get(item['id'], {}).get('state') == 'out_of_frame'}
                            if allow_exclusion and hidden_groups:
                                model = scene.setdefault('wardrobe_adjustments', {}).setdefault(person, {})
                                for item in looks[person]['items']:
                                    if item['group'] in hidden_groups:
                                        model.setdefault(item['id'], {'state': 'out_of_frame'})
                    scene['looks'] = looks
            if edit.get('detect_plot') is True:
                scene['refresh_plot_items'] = True
                schedule_scene_redraw(state, scene, rewrite_manual=True)
            elif (needs_cast_refresh(scene, state['cards']) or
                  (state['settings'].get('allow_model_clothing_exclusion', True) and
                   scene.get('model_clothing_exclusion_analyzed') is False)):
                schedule_scene_redraw(state, scene)
            if scene.get('card_redraw_count'):
                scene['card_redraw_count'] = count
            else:
                # Even with unchanged prompts, only this batch competes for HQ selection.
                scene['card_revision'] = scene.get('card_revision', 0) + 1
                if card_edit and scene['selected']:
                    scene['selection_before_card_redraw'] = scene['selected']
                if lang.bilingual(state['settings']):
                    scene['enqueue_after_translation'] = count
                else:
                    enqueue(state, scene, count)
        state['operation'] = 'rerender'
        start(folder, state, key)


def serve(server, no_browser):
    url = f'http://127.0.0.1:{server.server_port}'
    print(f'EPUB Illustrator is available at {url}', flush=True)
    if not no_browser:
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
            raise SystemExit(f'无法监听端口 {args.port}，请检查是否已启动小说插图。{exc}') from exc
        serve(server, args.no_browser)
