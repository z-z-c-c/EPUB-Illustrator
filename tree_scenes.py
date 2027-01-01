"""Bridge immutable form IDs, scene positions, and the renderer's version references."""
from copy import deepcopy
from uuid import uuid4

import form_wardrobe
from form_tree import FormTree, read_card
import identities
import planner
import tree_cards
import wardrobe


def version(data, fid):
    return '' if fid == data['default_form_id'] else data['forms'][fid]['ref']


def form_id(card, ref):
    data = card['form_tree']
    if not ref:
        return data['default_form_id']
    for fid, node in data['forms'].items():
        if node['ref'] == ref:
            return fid
    raise ValueError('出镜形态已不存在，请重新检查该位置。')


def binding(scene, slot, key, card):
    """Keep a deleted analysis ID for provenance, never as the live fallback."""
    data = card['form_tree']
    actual = form_id(card, planner.scene_version_id(scene, slot, key, card))
    saved = scene.get('tree_bindings', {}).get(slot, {})
    original = card.get('initial_form_bindings', {}).get(scene['id'], {})
    initial = saved.get('analyzed_form_id', original.get(slot, actual))
    base = saved.get('replacement_form_id', initial)
    if base not in data['forms']:
        if saved:
            raise ValueError('原出镜形态已删除，请先为该位置指定替代形态。')
        # A pre-stage-5 save can have only the previous editor's cast_versions.
        base = actual
    row = dict(analyzed_form_id=initial)
    if base != initial:
        row['replacement_form_id'] = base
    if actual != base:
        row['manual_form_id'] = actual
    return row


def base_form(row):
    return row.get('replacement_form_id', row['analyzed_form_id'])


def bind_new(scenes, cards):
    """Run after resolving simultaneous forms. Supplements never rebind older scenes."""
    for key in {k for scene in scenes for k in scene['cast']}:
        card = cards.get(key, {})
        if card.get('form_tree') and 'initial_form_tree' not in card:
            card['initial_form_tree'] = deepcopy(card['form_tree'])
    for scene in scenes:
        for slot, key in wardrobe.cast_slots(scene, cards).items():
            card = cards.get(key, {})
            if not card.get('form_tree'):
                continue
            fid = form_id(card, planner.scene_version_id(scene, slot, key, card))
            initial = card.setdefault('initial_form_bindings', {}).setdefault(scene['id'], {})
            initial.setdefault(slot, fid)
            scene.setdefault('tree_bindings', {}).setdefault(slot, dict(analyzed_form_id=initial[slot]))


def positions(scene, cards):
    result = {}
    for slot, key in wardrobe.cast_slots(scene, cards).items():
        card = cards.get(key, {})
        if card.get('form_tree'):
            row = binding(scene, slot, key, card)
            result[slot] = dict(row, base_version=version(card['form_tree'], base_form(row)))
    return result


def candidate_forms(scene, cards, slots):
    """Snapshot names as well as IDs so old images survive renames, deletions and merges."""
    result = {}
    for slot, row in positions(scene, cards).items():
        key = slots[slot]
        card = cards[key]
        forms = card['form_tree']['forms']
        fid = row.get('manual_form_id', base_form(row))
        path = []
        current = fid
        while current:
            path.append(forms[current]['name'])
            current = forms[current].get('parent_id')
        result[slot] = dict(character=key, form_id=fid, name=card['name'], path=list(reversed(path)))
    return result


def _wardrobe_signature(closet):
    if not closet.get('enabled'):
        return None
    groups = wardrobe.groups(closet)
    labels = {gid: g['label'] for gid, g in groups.items()}
    conflicts = {tuple(sorted((labels[g], labels[other]))) for g, group in groups.items()
                 for other in group.get('conflicts', [])}
    pieces = {item['id']: (labels[item['group']], item['prompt'], item.get('source'))
              for item in closet['items']}
    outfits = [(o['name'], o.get('notes', ''), [pieces[i] for i in o['item_ids']]) for o in closet['outfits']]
    return (closet['mode'], set(labels.values()), conflicts,
            {labels[g] for g in closet['required_groups']}, list(pieces.values()), outfits)


def render_inputs(state, keys):
    """Compare what each position will draw, ignoring label changes and rekeyed resources."""
    cache = {}
    inputs = {}
    for scene in state['scenes']:
        if not scene['active'] or scene.get('skipped') or not keys.intersection(scene['cast']):
            continue
        settings = state.get('settings', {})
        styling = planner.scene_styling(
            scene, state['cards'], replace_plot_clothing=settings.get('replace_plot_clothing', True),
            allow_model_clothing_exclusion=settings.get('allow_model_clothing_exclusion', True))
        for slot, key in wardrobe.cast_slots(scene, state['cards']).items():
            if key not in keys:
                continue
            card = state['cards'][key]
            ref = planner.scene_version_id(scene, slot, key, card)
            if (key, ref) not in cache:
                effective = planner.card_for_version(card, ref)
                profile = planner.card_profile(effective)
                closet = effective['wardrobe']
                cache[key, ref] = (effective['subject_kind'],
                                   profile['form_kind'], profile['clothing_policy'],
                                   _wardrobe_signature(closet) if profile['clothing_policy'] == 'auto' else None)
            kind, shape, policy, options = cache[key, ref]
            row = styling[slot]
            if row['look'] and row['look'].get('mode') == 'manual':
                options = 'manual'
            inputs[scene['id'], slot] = (kind, shape, policy, options, row['appearance'], row['props'])
    return inputs


def affected_scenes(state, changes, edit, forced=()):
    """Keep whole-card redraw semantics for legacy cards and explicit redraw requests."""
    if not isinstance(changes, dict):
        raise ValueError('角色卡修改格式无效。')
    keys = {k for k in changes if state['cards'].get(k, {}).get('form_tree')}
    keys = tree_cards.edit_scope(state['cards'], keys)
    before = render_inputs(state, keys)
    changed = edit(state, changes)
    after = render_inputs(state, keys)
    affected = {ref[0] for ref in before.keys() | after.keys() if before.get(ref) != after.get(ref)}
    whole = (changed - keys).union(forced)
    return [s['id'] for s in state['scenes'] if s['active'] and not s.get('skipped')
            and (s['id'] in affected or whole.intersection(s['cast']))]


def store_binding(scene, slot, row):
    """A manual choice hides the analysis evidence, it does not erase it."""
    saved = scene.setdefault('tree_bindings', {}).get(slot, {})
    record = dict(row)
    if record.get('manual_form_id') == base_form(record):
        record.pop('manual_form_id')
    for field in ('cast_form_evidence', 'cast_form_fallback', 'cast_form_pending'):
        if field in saved:
            record[field] = saved[field]
        values = scene.get(field, {})
        if record.get('manual_form_id') or record.get('replacement_form_id'):
            if slot in values:
                record[field] = values.pop(slot)
        elif field in record:
            scene.setdefault(field, {})[slot] = record.pop(field)
    scene['tree_bindings'][slot] = record


def _as_tree(key, card):
    if card.get('form_tree'):
        return card['form_tree']
    data = read_card(key, card).dump()
    root = data['forms'][data['default_form_id']]
    root.update(ref=uuid4().hex, evidence=card.get('evidence', []))
    profile = planner.editable_card(card)
    root.update({k: profile[k] for k in ('form_kind', 'clothing_policy')})
    root['shared_traits'] = {f'T{i}': dict(mode='set', value=text)
                             for i, text in enumerate(profile['traits'], 1)}
    root['fields'] = {k: dict(mode='set', value=v) for k, v in
                      dict(profile.get('colors', {}), body_form=profile['body_form']).items() if v}
    return data


class _Graft:
    """Use one mapping for the live tree, its recovery copy, and all dependent slots."""
    def __init__(self):
        self.forms, self.traits, self.intervals = {}, {}, {}
        self.resources = {kind: {} for kind in form_wardrobe.KINDS}

    def form(self, fid):
        if fid is None:
            return None
        return self.forms.setdefault(fid, 'F' + uuid4().hex)

    def attach(self, target, source):
        data = deepcopy(target)
        forms = data['forms']
        roots = {n['name'].casefold() for n in forms.values() if not n.get('parent_id')}
        for node in source['forms'].values():
            for kind, mapping in form_wardrobe.new_ids(node.get('wardrobe', {})).items():
                for old, new in mapping.items():
                    self.resources[kind].setdefault(old, new)
        for old, node in deepcopy(source['forms']).items():
            fid = self.form(old)
            node['parent_id'] = self.form(node.get('parent_id'))
            if not node['parent_id']:
                label = node['name']
                n = 1
                while node['name'].casefold() in roots:
                    suffix = source['name'] if n == 1 else f"{source['name']} {n}"
                    node['name'] = f'{label}（{suffix}）'
                    n += 1
                roots.add(node['name'].casefold())
            node['ref'] = fid.lower()
            node.pop('merged_refs', None)
            if node.get('merged_ids'):
                node['merged_ids'] = [self.form(i) for i in node['merged_ids']]
            for field in ('character_id', 'parent_character_id'):
                if field in node:
                    node[field] = data['character_id']
            node['shared_traits'] = {self.traits.setdefault(k, uuid4().hex): v
                                     for k, v in node.get('shared_traits', {}).items()}
            for trait in node.get('private_traits', []):
                trait['id'] = self.traits.setdefault(trait['id'], uuid4().hex)
            if 'body_trait_ids' in node:
                node['body_trait_ids'] = {src: self.traits.setdefault(local, uuid4().hex)
                                          for src, local in node['body_trait_ids'].items()}
            if 'body_local' in node:
                node['body_local'] = [self.traits.get(k, k) for k in node['body_local']]
            for span in node.get('intervals', []):
                if span.get('interval_id'):
                    span['interval_id'] = self.intervals.setdefault(span['interval_id'], uuid4().hex)
                span.update(form=node['ref'], name=data['name'])
            for item in node.get('original_clothes', []):
                item.update(form_id=fid, form_ref=node['ref'])
                item['group'] = self.group(item['group'])
            closet = node.get('wardrobe', {})
            form_wardrobe.remap(closet, self.resources)
            for rule in closet.get('deny', []):
                if rule['kind'] == 'source':
                    rule['id'] = self.form(rule['id'])
            forms[fid] = node
        data.setdefault('retired_form_ids', []).extend(self.form(i) for i in source.get('retired_form_ids', []))
        data['revision'] += 1
        return FormTree(data).dump()

    def group(self, gid):
        return self.resources['group'].get(gid, gid)

    def move_look(self, scene, slot):
        items = self.resources['item']
        for field in ('looks', 'clothing'):
            look = scene.get(field, {}).get(slot, {})
            if look.get('outfit_id'):
                look['outfit_id'] = self.resources['outfit'][look['outfit_id']]
            for item in look.get('items', []):
                item['id'] = items.get(item['id'], item['id'])
                item['group'] = self.group(item['group'])
                if item.get('source_form'):
                    item['source_form'] = self.form(item['source_form'])
        for item in scene.get('plot_items', {}).get(slot, []):
            if item.get('group'):
                item['group'] = self.group(item['group'])
        for field in ('manual_wardrobe_adjustments', 'wardrobe_adjustments'):
            if slot in scene.get(field, {}):
                scene[field][slot] = {items.get(k, k): v for k, v in scene[field][slot].items()}
        if slot in scene.get('hidden_wardrobe', {}):
            scene['hidden_wardrobe'][slot] = [items.get(k, k) for k in scene['hidden_wardrobe'][slot]]


def merge_conflict(state, source, target):
    cards = state['cards']
    for key, other in ((source, target), (target, source)):
        if cards[key].get('independent_clone'):
            return '独立分身须保留独立角色卡。'
        for field in ('form_tree', 'initial_form_tree'):
            nodes = cards[key].get(field, {}).get('forms', {})
            if any(n.get('body_reference', {}).get('character_id') == other for n in nodes.values()):
                return '借身角色与身体来源须保留独立角色卡。'
    if any(target in scene['cast'] and source in scene['cast'] for scene in state['scenes']):
        return '两个角色曾独立同幕出镜，合并会丢失身份，请保留两张卡。'


def merge(state, source, target):
    """Merge disjoint identities without flattening either tree or touching candidate history."""
    conflict = merge_conflict(state, source, target)
    if conflict:
        raise ValueError(conflict)
    cards = state['cards']
    old, kept = cards[source], deepcopy(cards[target])
    if old.get('language_pairs'):
        kept['language_pairs'] = {**old['language_pairs'], **kept.get('language_pairs', {})}
    scenes = [scene for scene in state['scenes'] if source in scene['cast']]
    donor, base = _as_tree(source, old), _as_tree(target, kept)
    graft = _Graft()
    data = kept['form_tree'] = graft.attach(base, donor)
    kept['initial_form_tree'] = graft.attach(kept.get('initial_form_tree', base), old.get('initial_form_tree', donor))
    initial = kept.setdefault('initial_form_bindings', {})
    kept['aliases'] = list(dict.fromkeys(n for n in [*kept.get('aliases', []), old['name'], *old.get('aliases', [])]
                                         if n != kept['name']))
    kept['evidence'] = identities.append_evidence(kept.get('evidence', []), old.get('evidence', []))
    kept['original_clothes'] = [item for n in data['forms'].values() for item in n.get('original_clothes', [])]
    tree_cards.project(kept)
    patches = []
    for scene in scenes:
        # Preserve position order and handle keys that already contain a suffix like " @2".
        slots = wardrobe.cast_slots(scene, cards)
        patch = deepcopy(scene)
        identities.remap_scene_cast(patch, {source: target})
        new_slots = wardrobe.cast_slots(patch, {**cards, target: kept})
        if list(new_slots.values()) != [target if k == source else k for k in slots.values()]:
            raise ValueError('合并会改变出镜位置，请检查角色数量。')
        mapping = dict(zip(slots, new_slots))
        for field in ('cast_versions', 'cast_form_evidence', 'cast_form_pending', 'cast_form_fallback',
                      'people', 'looks', 'clothing', 'language_pairs', 'plot_items', 'hidden_wardrobe', 'wardrobe_adjustments',
                      'manual_wardrobe_adjustments', 'tree_bindings'):
            if field in scene:
                patch[field] = {mapping.get(k, k): deepcopy(v) for k, v in scene[field].items()}
        for slot, owner in slots.items():
            if owner != source:
                continue
            dest = mapping[slot]
            row = binding(scene, slot, source, old) if old.get('form_tree') else dict(
                analyzed_form_id=donor['default_form_id'])
            row = {k: graft.form(v) for k, v in row.items()}
            current = row.get('manual_form_id', base_form(row))
            patch.setdefault('cast_versions', {})[dest] = version(data, current)
            store_binding(patch, dest, row)
            saved = old.get('initial_form_bindings', {}).get(scene['id'], {}).get(slot)
            initial.setdefault(scene['id'], {})[dest] = graft.form(saved) if saved else row['analyzed_form_id']
            graft.move_look(patch, dest)
        patches.append(patch)
    # Both form and trait IDs move with the donor.
    for owner, card in cards.items():
        if owner in (source, target):
            continue
        for field in ('form_tree', 'initial_form_tree'):
            for node in card.get(field, {}).get('forms', {}).values():
                body = node.get('body_reference')
                if body and body['character_id'] == source:
                    body.update(character_id=target, form_id=graft.form(body['form_id']))
                    if 'body_trait_ids' in node:
                        node['body_trait_ids'] = {graft.traits.get(k, k): v
                                                  for k, v in node['body_trait_ids'].items()}
    cards[target] = kept
    del cards[source]
    for scene, patch in zip(scenes, patches):
        scene.update(patch)
    state.setdefault('merged_cards', {})[source] = dict(target=target, card=old, form_ids=graft.forms,
                                                       resources=graft.resources)
    if 'evidence' in state:
        state['evidence'].pop(source, None)
        state['evidence'][target] = {k: kept[k] for k in ('name', 'aliases', 'evidence', 'original_clothes')}
    return scenes
