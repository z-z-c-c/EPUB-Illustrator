"""Card-scoped editing sessions. Only commit writes to a project's working copy."""
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from time import monotonic
from uuid import uuid4

import form_wardrobe
import planner
import tree_cards
import wardrobe
from form_tree import FormTree, POLICIES, SECTIONS, _update_look


@dataclass
class Draft:
    stamp: str
    tree: FormTree
    scenes: list
    history: list
    touched: float


# Accessed under app.LOCK. No model credentials, image data or other characters' drafts.
_drafts = {}
_BINDINGS = ('analyzed_form_id', 'replacement_form_id', 'manual_form_id')


def _position(anchor):
    match = re.fullmatch(r'c(\d+)p(\d+)', anchor or '')
    return tuple(map(int, match.groups())) if match else None


def _interval(node, anchor):
    pos = _position(anchor)
    if pos:
        for row in node.get('intervals', []):
            start, end = _position(row.get('from')), _position(row.get('through'))
            if start and end and start <= pos <= end:
                return row.get('interval_id')


def _interval_labels(node):
    limits = {}
    for row in node.get('intervals', []):
        identity = row.get('interval_id')
        if identity:
            for field in ('from', 'through'):
                anchor = row.get(field)
                pos = _position(anchor)
                if pos:
                    limits.setdefault(identity, {})[pos] = anchor
    return {k: f'{anchors[min(anchors)]} – {anchors[max(anchors)]}' for k, anchors in limits.items()}


def _slots(scenes):
    for scene in scenes:
        for slot in scene['slots']:
            yield (scene['scene_id'], slot['slot_id']), slot


def _current(slot):
    return slot.get('manual_form_id') or slot.get('replacement_form_id') or slot['analyzed_form_id']


def _snapshot(state, key):
    card = state['cards'][key]
    data = card['form_tree']
    forms = data['forms']
    ids = {node['ref']: fid for fid, node in forms.items()}
    ids[''] = data['default_form_id']
    result = []
    for scene in state['scenes']:
        if key not in scene['cast']:
            continue
        original = card.get('initial_form_bindings', {}).get(scene['id'], {})
        slots = []
        for slot, owner in wardrobe.cast_slots(scene, state['cards']).items():
            if owner != key:
                continue
            fid = ids[planner.scene_version_id(scene, slot, key, card)]
            saved = scene.get('tree_bindings', {}).get(slot, {})
            initial = saved.get('analyzed_form_id', original.get(slot, fid))
            row = dict(slot_id=slot, character_id=data['character_id'], analyzed_form_id=initial)
            base = saved.get('replacement_form_id', initial)
            if base not in forms:
                base = fid
            if initial != base:
                row['replacement_form_id'] = base
            if fid != base:
                row['manual_form_id'] = fid
            look = scene.get('looks', {}).get(slot)
            if look:
                row['look'] = dict(look, item_ids=[item['id'] for item in look.get('items', [])])
            slots.append(row)
        result.append(dict(scene_id=scene['id'], title=scene.get('title', ''), chapter=scene['chapter'] + 1,
                           anchor=scene['anchor'], active=scene['active'], slots=slots,
                           candidates=[{'status': 'done'}] if any(c.get('status') == 'done'
                                        for c in scene.get('candidates', [])) else []))
    payload = [state['id'], key, data, card.get('initial_form_tree'), card.get('initial_form_bindings'), result]
    stamp = sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return stamp, result


def _view(draft, token=None):
    tree, scenes = draft.tree, draft.scenes
    data = tree.dump()
    forms = data['forms']
    members = {fid: set() for fid in forms}
    rendered = {s['scene_id'] for s in scenes if s['candidates']}
    for (sid, _), slot in _slots(scenes):
        members[_current(slot)].add(sid)
    # Accumulate unique scene IDs per definition, including branches with multiple slots.
    impacts = {}
    for fid, node in forms.items():
        node['resolved'] = profile = tree.resolve(fid)
        node['scene_count'] = len(members[fid])
        info = tree.wardrobe(fid)
        node['effective_wardrobe'] = info.pop('closet')
        node['wardrobe_info'] = info
        for section in SECTIONS:
            for trait, row in profile[section].items():
                source = (row['source'], section, trait)
                count, seen = impacts.get(source, (0, set()))
                seen.update(members[fid])
                impacts[source] = (count + 1, seen)
        for row in profile['private_traits']:
            impacts[(fid, 'private_traits', row['id'])] = (1, members[fid])
    for (source, section, trait), (count, seen) in impacts.items():
        forms[source].setdefault('impact', {}).setdefault(section, {})[trait] = [
            count, len(seen), len(rendered & seen)]
    positions = [dict(scene=s['scene_id'], title=s['title'], chapter=s['chapter'], slot=row['slot_id'],
                      form=_current(row), manual=bool(row.get('manual_form_id')))
                 for s in scenes if s['active'] for row in s['slots']]
    return dict(tree=data, stamp=draft.stamp, draft=token, undo=len(draft.history), positions=positions)


def describe(state, key):
    stamp, scenes = _snapshot(state, key)
    return _view(Draft(stamp, FormTree(state['cards'][key]['form_tree']), scenes, [], monotonic()))


def _load(state, key, body):
    card = state['cards'][key]
    if not card.get('form_tree'):
        raise ValueError('角色没有可编辑的形态树。')
    stamp, scenes = _snapshot(state, key)
    if body.get('stamp') != stamp:
        raise ValueError('形态树或出镜位置已更新，请重新打开角色卡并预览。')
    token = body.get('draft')
    if token is None:
        return Draft(stamp, FormTree(card['form_tree']), scenes, [], monotonic())
    saved = _drafts.get(token) if isinstance(token, str) else None
    if not saved or saved.stamp != stamp:
        raise ValueError('草稿已失效，请重新打开角色卡。')
    return saved


def _assign(tree, scenes, op):
    fid = op.get('id')
    if fid:
        tree.resolve(fid)
    result = deepcopy(scenes)
    for ref, slot in _slots(result):
        if ref == (op.get('scene'), op.get('slot')):
            if fid and fid != slot.get('replacement_form_id', slot['analyzed_form_id']):
                slot['manual_form_id'] = fid
            else:
                slot.pop('manual_form_id', None)
            if slot.get('look') and not _update_look(slot['look'], tree.card(_current(slot))['wardrobe'], None):
                slot['invalidated_look'] = slot.pop('look')
            return result
    raise ValueError('出镜位置不存在。')


def _change(tree, op):
    action, fid = op.get('action'), op.get('id')
    if action in ('add', 'copy'):
        new = uuid4().hex
        if action == 'copy':
            updated = tree.copy_root(fid, op.get('name'), form_id=new)
        else:
            updated = tree.add(op.get('name'), parent=fid, form_id=new)
        data = updated.dump()
        data['forms'][new].update(ref=new, evidence=[])
        return FormTree(data), new
    if action == 'rename':
        name = op.get('name')
        if isinstance(name, str) and tree.dump()['forms'][fid]['name'] == name.strip():
            return tree, fid
        return tree.rename(fid, name), fid
    if action == 'edit':
        return tree.edit(fid, op.get('section'), op.get('trait'), op.get('mode'), op.get('value')), fid
    if action == 'trait':
        return tree.add_trait(fid, op.get('value'), private=op.get('private') is True), fid
    if action == 'convert':
        return tree.convert_trait(fid, op.get('trait'), private=op.get('private') is True), fid
    if action == 'remove':
        return tree.remove_trait(fid, op.get('trait')), fid
    if action == 'policy':
        data = tree.dump()
        field = op.get('field')
        if field not in ('subject_kind', 'form_kind', 'clothing_policy'):
            raise ValueError('无效的形态设置。')
        data['forms'][fid][field] = op.get('value')
        return tree._updated(data), fid
    if action in ('wardrobe', 'collect', 'deny', 'delete_resource', 'closet_setting', 'copy_closet'):
        return form_wardrobe.edit(tree, op), fid
    raise ValueError('不支持该形态操作。')

def _restore(card, tree, scenes):
    data = deepcopy(card.get('initial_form_tree', card['form_tree']))
    forms = data['forms']
    before = tree.dump()
    notes = []
    for fid, node in before['forms'].items():
        if fid not in forms:
            notes.append('移除新增形态「' + node['name'] + '」及其自定义内容')
        elif node != forms[fid]:
            original = forms[fid]
            sections = [('名称', ['name']), ('父级', ['parent_id']), ('颜色或体态', ['fields']),
                        ('共享特征', ['shared_traits']), ('私有特征', ['private_traits']),
                        ('衣柜', ['wardrobe']), ('原作服装', ['original_clothes']), ('设置', POLICIES)]
            changed = [title for title, fields in sections if any(node.get(k) != original.get(k) for k in fields)]
            notes.append('还原「' + node['name'] + '」的' + ('、'.join(changed) or '分析资料'))
    for fid in forms.keys() - before['forms'].keys():
        notes.append('找回「' + forms[fid]['name'] + '」')
    data['revision'] = tree.revision
    restored = tree._updated(data)
    result = deepcopy(scenes)
    targets, invalid = {}, []
    changed = {fid for fid in forms.keys() & before['forms'].keys()
               if tree.card(fid) != restored.card(fid)}
    for ref, slot in _slots(result):
        sid, slot_id = ref
        fid = card.get('initial_form_bindings', {}).get(sid, {}).get(slot_id)
        if fid not in forms:
            # A supplementary appearance has no binding in the original analysis.
            fid = next((x for x in (_current(slot), slot['analyzed_form_id']) if x in forms), restored.default)
        if fid in changed or fid != _current(slot) or slot.get('manual_form_id') or slot.get('replacement_form_id'):
            targets[ref] = fid
        slot['analyzed_form_id'] = fid
        slot.pop('replacement_form_id', None)
        slot.pop('manual_form_id', None)
        if ref in targets and slot.get('look') and not _update_look(slot['look'], restored.card(fid)['wardrobe'], None):
            slot['invalidated_look'] = slot.pop('look')
            invalid.append(ref)
    return restored, result, notes, targets, invalid


def _plan(card, tree, scenes, op):
    fid = op.get('id')
    data = tree.dump()
    forms = data['forms']
    pending = set()
    if op['action'] == 'restore':
        after, result, notes, targets, invalid = _restore(card, tree, scenes)
        focus = after.default
    else:
        assignments = {(sid, slot): target for sid, slot, target in op.get('assignments', [])}
        plan = tree.preview_delete(fid, scenes, assignments=assignments)
        targets, invalid = plan.targets, plan.invalid_looks
        pending = set(plan.pending)
        node = forms[fid]
        notes = [f"删除「{node['name']}」及其 {len(node.get('private_traits', []))} 条私有特征"]
        for child in plan.transfers:
            inherited = [name for section in SECTIONS for name in node.get(section, {})
                         if name not in forms[child].get(section, {})]
            resources = sum(len(node.get('wardrobe', {}).get(k, [])) for k in ('items', 'groups', 'outfits'))
            notes.append(f"「{forms[child]['name']}」接管 {len(inherited)} 项外貌定义、"
                         f"{resources} 项衣柜内容和 {len(node.get('original_clothes', []))} 条原作服装")
        if op.get('preview'):
            snapshot, result = plan.preview()
            after = FormTree(snapshot)
        else:
            after, result = plan.apply(tree, scenes)
        focus = plan.default_target or node.get('parent_id') or after.default
    if not op.get('preview'):
        return after, result, focus
    ranges = _interval_labels(forms[fid]) if op['action'] == 'delete' else {}
    rows = []
    for scene in scenes:
        for slot in scene['slots']:
            ref = (scene['scene_id'], slot['slot_id'])
            if ref not in targets and ref not in invalid:
                continue
            current = _current(slot)
            interval = _interval(forms[current], scene['anchor']) if current == fid else None
            rows.append(dict(scene=ref[0], slot=ref[1], title=scene['title'], chapter=scene['chapter'],
                             anchor=scene['anchor'], active=scene['active'], interval=interval,
                             interval_label=ranges.get(interval),
                             source=forms[current]['name'], hidden=current != fid and op['action'] == 'delete',
                             target=None if ref in pending else targets.get(ref, current),
                             assign=ref in targets, invalid=ref in invalid))
    return dict(notes=notes, rows=rows, choices={k: dict(name=v['name'], parent_id=v.get('parent_id'))
                                                for k, v in after.dump()['forms'].items()})


def _closet_preview(before, after, scenes):
    forms = before.dump()['forms']
    affected, lost, invalid = [], [], []
    changed = {}
    for fid, node in forms.items():
        old, new = before.wardrobe(fid)['closet'], after.wardrobe(fid)['closet']
        if old == new:
            continue
        affected.append(node['name'])
        remaining = {o['id'] for o in new['outfits']}
        lost.extend(node['name'] + ' · ' + o['name'] for o in old['outfits'] if o['id'] not in remaining)
        changed[fid] = (old, new)
    for scene in scenes:
        for slot in scene['slots']:
            fid, look = _current(slot), slot.get('look')
            if not look or fid not in changed:
                continue
            old, new = changed[fid]
            if (old['enabled'] and not new['enabled']) or not form_wardrobe.valid_look(look, new):
                invalid.append(scene['title'] + ' · ' + slot['slot_id'])
    return dict(affected=affected, outfits=lost, invalid=invalid, changed=before is not after)


def request(state, body):
    key = body.get('character')
    if not isinstance(key, str) or key not in state['cards']:
        raise ValueError('角色不存在。')
    op = body.get('op')
    if not isinstance(op, dict) or op.keys() - {
            'action', 'name', 'id', 'section', 'trait', 'mode', 'value', 'field', 'private', 'assignments', 'preview', 'scene', 'slot'}:
        raise ValueError('无效的形态编辑请求。')
    draft = _load(state, key, body)
    tree, scenes, history = draft.tree, draft.scenes, draft.history[:]
    action = op.get('action')
    try:
        if action == 'undo':
            if not history:
                raise ValueError('没有可以撤销的操作。')
            tree, scenes, focus = history.pop()
        else:
            if action in ('delete', 'restore'):
                plan = _plan(state['cards'][key], tree, scenes, op)
                if op.get('preview'):
                    return plan
                tree, scenes, focus = plan
            elif action == 'assign':
                scenes = _assign(tree, scenes, op)
                focus = op.get('id') or tree.default
            else:
                tree, focus = _change(tree, op)
                if op.get('preview'):
                    if action not in ('wardrobe', 'collect', 'deny', 'delete_resource', 'closet_setting', 'copy_closet'):
                        raise ValueError('不支持的衣柜预览。')
                    return _closet_preview(draft.tree, tree, scenes)
            if tree is draft.tree and scenes == draft.scenes:
                return dict(_view(draft, body.get('draft')), focus=focus)
            history.append((draft.tree, draft.scenes, op.get('id') or draft.tree.default))
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError('无效的形态编号、属性或分配。') from error
    now = monotonic()
    token = uuid4().hex
    updated = Draft(draft.stamp, tree, scenes, history[-2:], now)
    view = dict(_view(updated, token), focus=focus)
    for old in list(_drafts):
        if old == body.get('draft') or now - _drafts[old].touched > 86400:
            del _drafts[old]
    _drafts[token] = updated
    return view


def commit(state, key, change):
    if change.keys() - {'draft', 'stamp', 'tag', 'closet'}:
        raise ValueError('请使用形态树编辑器修改该角色。')
    draft = _load(state, key, change)
    tree = draft.tree
    if 'closet' in change:
        value = change['closet']
        if not isinstance(value, dict) or value.get('id') not in tree.dump()['forms']:
            raise ValueError('衣柜归属无效。')
        tree, _ = _change(tree, dict(value, action='wardrobe'))
    card = state['cards'][key]
    tag = change.get('tag', (card.get('override') or {}).get('tag', ''))
    if not isinstance(tag, str):
        raise ValueError('人物标签格式无效。')
    old = card['form_tree']
    data = tree.dump()
    data['revision'] = old['revision']
    original = _snapshot(state, key)[1]
    old_forms = {ref: _current(slot) for ref, slot in _slots(original)}
    if data == old and original == draft.scenes and tag.strip() == (card.get('override') or {}).get('tag', ''):
        return False
    form_wardrobe.check_outfits(tree, data['forms'], saving=True)
    data['revision'] += 1
    updated = deepcopy(card)
    updated.setdefault('initial_form_tree', old)
    if 'initial_form_bindings' not in updated:
        bindings = updated['initial_form_bindings'] = {}
        for (sid, slot), row in _slots(original):
            bindings.setdefault(sid, {})[slot] = row['analyzed_form_id']
    updated['form_tree'] = data
    updated.pop('override', None)
    tree_cards.project(updated)
    if tag.strip():
        updated['override'] = {**planner.editable_card(updated), 'tag': tag.strip()}
    cards = {**state['cards'], key: updated}
    saved = {s['id']: s for s in state['scenes']}
    patches = {}
    for snapshot in draft.scenes:
        sid = snapshot['scene_id']
        previous = saved[sid]
        scene = patches[sid] = deepcopy(previous)
        for row in snapshot['slots']:
            slot = row['slot_id']
            fid = _current(row)
            version = '' if fid == tree.default else data['forms'][fid]['ref']
            scene.setdefault('tree_bindings', {})[slot] = {k: row[k] for k in _BINDINGS if k in row}
            scene.setdefault('cast_versions', {})[slot] = version
            if old_forms[sid, slot] != fid:
                for field in ('cast_form_pending', 'cast_form_fallback', 'cast_form_evidence'):
                    scene.get(field, {}).pop(slot, None)
            closet = tree.card(fid)['wardrobe']
            previous_card = planner.card_for_scene(previous, slot, key, state['cards'])
            previous_closet = previous_card['wardrobe']
            if (closet != previous_closet or
                    tree.resolve(fid)['clothing_policy'] != planner.card_profile(previous_card)['clothing_policy']):
                scene['refresh_form_wardrobe'] = True
                if not scene.get('clothing', {}).get(slot, {}).get('manual'):
                    scene.get('clothing', {}).pop(slot, None)
            if 'look' not in row and 'invalidated_look' not in row:
                continue
            look = deepcopy(row.get('look'))
            if (not look or (previous_closet.get('enabled') and not closet['enabled'])
                    or not form_wardrobe.valid_look(look, closet)):
                for field in ('manual_wardrobe_adjustments', 'wardrobe_adjustments', 'hidden_wardrobe'):
                    scene.get(field, {}).pop(slot, None)
                scene.get('looks', {}).pop(slot, None)
                scene['refresh_form_wardrobe'] = True
                continue
            # A transfer can change the group ID as well as the item and outfit IDs.
            items = {item['id']: item for item in closet['items']}
            items.update({i['id']: i for i in look.get('items', []) if i.get('source') == 'temporary'})
            if look.get('outfit_id'):
                look['outfit_name'] = wardrobe.outfit_looks(closet)[look['outfit_id']]['outfit_name']
            ids = look.pop('item_ids')
            remap = {item['id']: new for item, new in zip(look.get('items', []), ids)}
            look['items'] = [items[i] for i in ids]
            scene['looks'][slot] = look
            for field in ('manual_wardrobe_adjustments', 'wardrobe_adjustments'):
                changes = scene.get(field, {}).get(slot)
                if changes:
                    scene[field][slot] = {remap.get(k, k): v for k, v in changes.items()}
            hidden = scene.get('hidden_wardrobe', {}).get(slot)
            if hidden:
                scene['hidden_wardrobe'][slot] = [remap.get(k, k) for k in hidden]
        if wardrobe.cast_slots(scene, cards) != wardrobe.cast_slots(previous, state['cards']):
            raise ValueError('主体类型变化会改变出镜位置数量，请先检查同幕多个位置的形态。')
    state['cards'][key] = updated
    for sid, patch in patches.items():
        saved[sid].update(patch)
    return True
