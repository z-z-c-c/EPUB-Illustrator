"""One-time compatibility for released flat projects and their hash-only checkpoints."""
from copy import deepcopy
import json
import math

from form_tree import FormTree, read_card
import planner
import tree_cards
import tree_scenes
import wardrobe


VERSION = 1
RELEASE = 'c225038'


def localize_clothing_settings(state):
    """Freeze previously inherited choices in memory until the next normal save."""
    for card in state.get('cards', {}).values():
        for field in ('form_tree', 'initial_form_tree'):
            data = card.get(field)
            if not data:
                continue
            tree = FormTree(data)
            forms = data['forms']
            pending = list(tree.children(None))
            for fid in pending:
                pending.extend(tree.children(fid))
                node = forms[fid]
                if not node.get('parent_id'):
                    continue
                parent = forms[node['parent_id']]
                if 'clothing_policy' in parent:
                    node.setdefault('clothing_policy', parent['clothing_policy'])
                if 'mode' in parent.get('wardrobe', {}):
                    node.setdefault('wardrobe', {}).setdefault('mode', parent['wardrobe']['mode'])
    state['local_clothing_settings'] = True


def required(state):
    if not isinstance(state, dict):
        raise ValueError('项目文件应为 JSON 对象，原文件已保留。')
    if 'form_tree_version' in state:
        if type(state['form_tree_version']) is not int or state['form_tree_version'] != VERSION:
            raise ValueError('无法识别该项目的形态树版本，请使用对应版本的程序。')
        return False
    # Early development builds already have this setting and their own storage format.
    if not all(key in state for key in ('id', 'operation', 'chapter_count')):
        return False
    if not isinstance(state.get('settings'), dict):
        raise ValueError('无法读取项目设置，原文件已保留。')
    return 'allow_appearance_versions' not in state['settings']


def single(key, old):
    if not isinstance(old, dict) or any(k in old for k in (
            'form_tree', 'initial_form_tree', 'appearance_versions', 'form_groups', 'appearance_groups',
            'forms', 'default_form_id', 'colors', 'body_form', 'default_appearance_name')):
        raise ValueError('发现非正式版单卡结构，不能按单形态转换。')
    data = read_card(key, old).dump()
    original = data.pop('legacy_card')
    root = data['forms'][data['default_form_id']]
    root.update(ref='普通形态', evidence=deepcopy(old.get('evidence', [])),
                inferred=old.get('inferred', False))
    card = dict(old, form_tree=data, initial_form_tree=deepcopy(data), released_card=original,
                preserve_trait_repetitions=True)
    tree_cards.project(card)
    visible = old.get('override') or old
    expected = ', '.join(filter(None, [data['tag'], *planner.original_card_traits(visible)]))
    if planner.card_appearance(planner.card_for_version(card, '')) != expected:
        raise ValueError('转换前后的外貌不一致。')
    return card


def convert(state, defaults):
    if not required(state):
        return state
    if (type(state['chapter_count']) is not int or not isinstance(state.get('cards'), dict)
            or not isinstance(state.get('scenes'), list) or not isinstance(state.get('exports'), list)
            or not all(k in state for k in ('status', 'stage', 'message'))):
        raise ValueError('项目结构不完整，无法安全转换。')
    updated = deepcopy(state)
    updated['settings'] = {**defaults, **state['settings']}
    for key, old in state['cards'].items():
        try:
            updated['cards'][key] = single(key, old)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ValueError(f'角色「{key}」无法迁移，原文件已保留。{error}') from error
    ids = set()
    partial = state['operation'] in ('analyze', 'initial') and state['status'] not in ('ready', 'review_cards')
    for scene in updated['scenes']:
        if (not isinstance(scene, dict) or not isinstance(scene.get('id'), str) or scene['id'] in ids
                or not scene['id'] or not isinstance(scene.get('anchor'), str) or not scene['anchor']
                or type(scene.get('chapter')) is not int or not 0 <= scene['chapter'] < state['chapter_count']
                or type(scene.get('active')) is not bool or type(scene.get('skipped')) is not bool
                or not isinstance(scene.get('cast'), list) or not isinstance(scene.get('candidates'), list)
                or any(not isinstance(c, dict) or not c.get('id') or not c.get('status') for c in scene['candidates'])
                or not all(isinstance(k, str) and k for k in scene['cast'])
                or any(k in scene for k in ('cast_versions', 'tree_bindings', 'simultaneous_forms'))):
            raise ValueError('出镜数据缺失、重复或来自未发布的多形态版本。')
        ids.add(scene['id'])
        if set(scene['cast']) - updated['cards'].keys() and not partial:
            raise ValueError(f'场景 {scene["id"]} 引用未知角色。')
        if wardrobe.cast_slots(scene, state['cards']) != wardrobe.cast_slots(scene, updated['cards']):
            raise ValueError('转换会改变出镜位置，原文件已保留。')
    tree_scenes.bind_new(updated['scenes'], updated['cards'])
    updated.update(form_tree_version=VERSION, migrated_from=RELEASE, local_clothing_settings=True)
    return updated


def backup(path, raw, write):
    """Never overwrite a previous backup, including after an interrupted write."""
    target = path.with_suffix('.before-form-tree.json')
    if target.exists():
        if target.read_bytes() != raw:
            raise ValueError(f'{target.name} 已存在且内容不同，未覆盖项目或备份。')
    else:
        write(target, raw)


def _pack(payload, settings, early=False, profiles=False):
    # Exact released instruction costs, including JSON suffix and framing. No old prompt
    # is sent to a model. Each pair counts ASCII tokens and non-ASCII characters.
    # Reconstruct historical digests only. Never use this for new requests.
    ratio = settings.get('tokens_per_han_char', planner.DEFAULT_TOKENS_PER_HAN_CHAR)
    window = settings.get('context_window', planner.DEFAULT_CONTEXT_WINDOW)
    budget = window * settings.get('context_split_percent', planner.DEFAULT_CONTEXT_SPLIT_PERCENT) // 100
    # The release rounded each non-ASCII run separately (one quote, or
    # two single quotes and one two-character example).
    fixed = 2384 if payload['scene_request'].get('allow_empty_scenes', True) else 2164
    budget -= 1680 + math.ceil(ratio) if early else fixed + 2 * math.ceil(ratio) + math.ceil(2 * ratio)

    def tokens(value):
        return planner.estimate_tokens(json.dumps(value, ensure_ascii=False), ratio)

    envelope = dict(payload, chapters=[])
    content = budget - tokens(envelope)
    reserve = min(1200, content // 10) if content > 0 and not early else 0
    if tokens(payload) <= budget - (reserve if profiles else 0):
        return [payload]
    limit = content + 2 - reserve
    if limit <= 0:
        return []
    pieces = [part for ch in payload['chapters'] for part in planner.split_chapter(ch, limit, tokens)]
    return [dict(envelope, chapters=batch) for batch in planner.balance_batches(pieces, limit)]


def release_batches(book, settings, remaining):
    """Recreate the insertion order and chapter boundaries used to key c225038 requests."""
    mode = settings['mode']
    chapters = book['chapters']
    request = dict(mode=mode, target=settings['target'], chapter_count=len(chapters))
    if not settings.get('allow_empty_scenes', True):
        request['allow_empty_scenes'] = False
    if mode == 'group':
        request['chapters_per_group'] = settings['group_size']
    records = []
    for first, last, target in planner.quotas(mode, settings['target'], settings['group_size'], len(chapters)):
        for index in range(first, last):
            chapter = chapters[index]
            paragraphs = remaining.get(index, chapter['paragraphs'])
            if paragraphs:
                records.append(dict(number=index + 1, title=chapter['title'], scene_group=first + 1,
                                    group_target=target, group_candidate_limit=target + min(8, max(2, target // 4)) if target else 0,
                                    paragraphs=[{k: p[k] for k in ('id', 'text', 'offset') if k in p}
                                                for p in paragraphs]))
    if not records:
        return
    payload = dict(chapters=records, preferences=settings['preferences'], scene_request=request)
    yield from _pack(payload, settings)
    # The release could resume an even earlier layout, repacking only the outstanding part.
    for part in _pack(payload, settings, early=True):
        yield part
        yield from _pack(part, settings, profiles=True)
