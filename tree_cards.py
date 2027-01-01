"""Materialize verified designs, then project them for the existing editor and renderer."""
from copy import deepcopy
from uuid import NAMESPACE_OID, uuid4, uuid5

import form_inheritance
import wardrobe
from form_tree import FormTree, FIELDS
from form_timeline import name_key


RULES = """
For characters with form_templates replace the example single profile and return {"forms":{"F1":{...},"F2":{...}}} as the card value.
Use exactly the supplied template IDs. For each ID return the complete single-body profile described
above. No topology changes here. Each template is a drawable form, including parents. Trees share
compatible physical traits and clothing. Inherit by body similarity, never chronology: a werewolf
following a half-dragon need not inherit its horns.
If a feature looks the same or nearly the same, inherit it and reuse the parent's effective wording
exactly. Override it only when the text supports a meaningful visual change. Rephrasing or embellishing
an inherited feature creates an unnecessary override that prevents later edits to the parent's feature
from reaching the child and its descendants.
Each child inherits parent traits unless explicitly removed. List lost traits verbatim in removed_traits.
For a replacement use trait_overrides:{"exact inherited phrase":"replacement phrase"}.
Put features exclusive to this node in private_traits (array of strings); never pass them to descendants.
Use "not applicable" to disable a fixed feature. Do not leak later changes into earlier forms.
Distinct clones get separate cards. Preserve the original body before swaps or possession and describe
only the cited donor version for a borrowed root. Keep partial changes, scars, wings, loss and recovery
at their correct stages. Treat existing_appearance as confirmed designs when supplementing.
"""


def templates(entry):
    return {part['design']['id']: dict(name=part['design']['label'], evidence=part.get('evidence', []),
                                       **{k: v for k, v in part['design'].items()
                                          if k in ('parent_id', 'body_reference', 'appearance')})
            for part in entry.get('observed_versions', {}).values()
            if part.get('design', {}).get('id') and 'group' not in part['design']}


def request(entry):
    data = {k: v for k, v in entry.items() if k not in
            ('original_clothes', 'observed_versions', '_existing_card', 'form_intervals')}
    data['form_templates'] = templates(entry)
    if 'existing_appearance' in data:
        data['existing_appearance'] = {k: v for k, v in data['existing_appearance'].items()
                                       if k != 'default_group'}
    return data


def _field(value):
    if value.strip().casefold() in ('not applicable', '不适用', 'n/a'):
        return {'mode': 'na'}
    return {'mode': 'set', 'value': value}


def _traits(values):
    if not isinstance(values, list) or not all(isinstance(t, str) and t.strip() for t in values):
        raise ValueError('Expected a list of feature descriptions')
    return [t.strip() for t in values]


def _set_profile(node, profile, raw, base):
    node.update({k: profile[k] for k in ('subject_kind', 'form_kind', 'clothing_policy', 'inferred',
                                        'inferred_colors')})
    if node['clothing_policy'] == 'none' and node['form_kind'] == 'humanoid':
        node['clothing_policy'] = 'auto'
    fields = node['fields'] = {}
    for key, value in dict(profile['colors'], body_form=profile['body_form']).items():
        if value and _field(value) != base['fields'].get(key):
            fields[key] = _field(value)
    shared = node['shared_traits'] = {}
    private = _traits(raw.get('private_traits', []))
    node['private_traits'] = [dict(id=uuid4().hex, text=t) for t in private]
    removed = set(_traits(raw.get('removed_traits', [])))
    changes = raw.get('trait_overrides', {})
    if not isinstance(changes, dict):
        raise ValueError('trait_overrides needs an object')
    inherited = {v['value']: k for k, v in base['shared_traits'].items() if v['mode'] == 'set'}
    if changes.keys() - inherited.keys() or removed.intersection(changes):
        raise ValueError('trait_overrides must point to unchanged parent phrases, not removed traits')
    for text, trait in inherited.items():
        if text in removed or text in private:
            shared[trait] = {'mode': 'na'}
        elif text in changes:
            shared[trait] = {'mode': 'set', 'value': _traits([changes[text]])[0]}
    skip = set(inherited) | removed | set(private) | set(changes.values())
    for text in dict.fromkeys(profile['traits']):
        if text not in skip:
            shared[uuid4().hex] = {'mode': 'set', 'value': text}


def add_originals(card, tree, clothes):
    """Attach new citations to their owners without resetting user-edited wardrobes."""
    forms = tree['forms']
    if not clothes:
        return False
    seen_ids = set()
    existing_citations = set()
    for fid, node in forms.items():
        for item in node.get('original_clothes', []):
            seen_ids.add((fid, item['original_id']))
            existing_citations.add((fid, item.get('anchor'), wardrobe.item_signature(item)))
    changed = False
    for item in clothes:
        fid = item.get('form_id')
        if fid is None and len(forms) == 1:
            fid = tree['default_form_id']
        if fid not in forms:
            raise ValueError('Missing original clothing owner')
        item = dict(item, original_id=item.get('original_id', item['id']))
        if ((fid, item['original_id']) in seen_ids or
                (fid, item.get('anchor'), wardrobe.item_signature(item)) in existing_citations):
            continue
        seen_ids.add((fid, item['original_id']))
        forms[fid].setdefault('original_clothes', []).append(item)
        card.setdefault('original_clothes', []).append(item)
        changed = True
    return changed


def build(character, entry, reply, parse_profile):
    observed = entry['observed_versions']
    by_id = {v['design']['id']: (ref, v) for ref, v in observed.items()}
    if len(by_id) != len(observed):
        raise ValueError('Form IDs conflict after identity resolution')
    profiles = reply.get('forms')
    if not isinstance(profiles, dict) or profiles.keys() != by_id.keys():
        raise ValueError('Return a forms object with exactly the requested form_templates IDs')
    existing = entry.get('_existing_card')
    card = deepcopy(existing) if existing else {
        k: v for k, v in entry.items() if k not in ('observed_versions', 'earlier_scene', 'existing_appearance')}
    data = deepcopy(card.get('form_tree', dict(character_id=character, name=entry['name'], revision=0, forms={})))
    forms = data['forms']
    for fid, (ref, part) in by_id.items():
        if fid in forms or fid in data.get('retired_form_ids', []):
            raise ValueError('Supplements must not overwrite an existing or retired form')
        design = part['design']
        node = forms[fid] = dict(name=design['label'], parent_id=design.get('parent_id'), ref=ref,
                                 provisional=design.get('provisional', False),
                                 evidence=part.get('evidence', []), merged_refs=design.get('merged_refs', []),
                                 merged_ids=design.get('merged_ids', []))
        body = design.get('body_reference')
        if body:
            node['body_reference'] = dict(character_id=body['character'], form_id=body['form_id'])
    if not existing:
        data['default_form_id'] = next((k for k, v in forms.items() if not v.get('parent_id')), None)
    else:
        data['revision'] += 1
    tree = FormTree(data)
    pending = list(tree.children(None))
    resolved = {}
    for fid in pending:
        node = forms[fid]
        base = resolved.get(node['parent_id'], {'fields': {}, 'shared_traits': {}})
        if fid in by_id:
            raw = profiles[fid]
            if not isinstance(raw, dict):
                raise ValueError('A form profile must be an object')
            profile = parse_profile(raw)
            profile['subject_kind'] = raw.get('subject_kind', 'individual')
            _set_profile(node, profile, raw, base)
        resolved[fid] = {field: {**base[field], **node.get(field, {})} for field in ('fields', 'shared_traits')}
        pending.extend(tree.children(fid))
    refs = {name_key(node['ref']): fid for fid, node in forms.items()}
    for span in entry.get('form_intervals', []):
        fid = refs.get(name_key(span['form']))
        if fid is None:
            raise ValueError('An interval references an unknown form')
        if fid in by_id:
            forms[fid].setdefault('intervals', []).append(deepcopy(span))
    if not existing and 'original_clothes' in entry:
        card['original_clothes'] = []
    originals = entry.get('original_clothes', [])
    if len(forms) > 1:
        # Keep ambiguous items as evidence without putting them into an arbitrary wardrobe.
        unassigned = [item for item in originals if not item.get('form_id')]
        if unassigned:
            card.setdefault('unassigned_originals', []).extend(unassigned)
        originals = [item for item in originals if item.get('form_id')]
    add_originals(card, data, originals)
    card['form_tree'] = FormTree(data).dump()
    project(card, only=set(by_id) if existing else None)
    return card


def project(card, only=None):
    """Temporary bridge. Group boundaries must never determine the actual tree topology."""
    tree = FormTree(card['form_tree'])
    forms = card['form_tree']['forms']
    versions = {fid: '' if fid == tree.default else node['ref'] for fid, node in forms.items()}
    aliases = card.setdefault('appearance_version_aliases', {})
    variants = card.setdefault('appearance_versions', {})
    groups = card.setdefault('form_groups', {})
    if only is None:
        groups.clear()
        variants.clear()
        aliases.clear()
    order = list(tree.children(None))
    for fid in order:
        order.extend(tree.children(fid))
        if only is not None and fid not in only:
            continue
        node = forms[fid]
        version = versions[fid]
        for ref in [node['ref'], *node.get('merged_refs', [])]:
            aliases[name_key(ref)] = version
        actual = tree.card(fid)
        profile = {k: actual[k] for k in ('traits', 'body_form', 'form_kind', 'clothing_policy', 'subject_kind')}
        profile['colors'] = {k: actual['colors'].get(k, 'not applicable') for k in FIELDS if k != 'body_form'}
        profile['inferred'] = node.get('inferred', False)
        profile['inferred_colors'] = node.get('inferred_colors', [])
        if version:
            variants[version] = dict(name=node['name'], profile=profile, evidence=node['evidence'])
        else:
            card.update(profile, default_appearance_name=node['name'])
        parent = versions.get(node.get('parent_id'))
        group = next((g for g in groups.values() if parent in g['forms']), None)
        if group and (group['subject_kind'] != profile['subject_kind']
                      or group['shared']['form_kind'] != profile['form_kind']
                      or any(name_key(variants[v]['name'] if v else card['default_appearance_name'])
                             == name_key(node['name']) for v in group['forms'])):
            group = None
        if group is None:
            parent = None
            label = node['name']
            while any(name_key(g['name']) == name_key(label) for g in groups.values()):
                label += ' 2'
            shared = {k: profile[k] for k in ('body_form', 'form_kind', 'colors')}
            private = {row['text'] for row in node.get('private_traits', [])}
            shared['traits'] = [{'id': uuid4().hex, 'text': t} for t in profile['traits'] if t not in private]
            group = groups[uuid4().hex] = dict(name=label, shared=shared, forms={}, subject_kind=profile['subject_kind'])
        base = form_inheritance.resolve(group, parent)
        change = form_inheritance.differences(base, profile)
        change.update(wardrobe=actual['wardrobe'], clothing_policy=profile['clothing_policy'])
        if parent is not None:
            change['parent'] = parent
        group['forms'][version] = change


def linked_cards(cards, keys):
    """Include indirect borrowers when comparing render inputs for a batch of edits."""
    linked = set(keys)
    while True:
        more = {key for key, card in cards.items() if key not in linked
                and any(node.get('body_reference', {}).get('character_id') in linked
                        for node in card.get('form_tree', {}).get('forms', {}).values())}
        if not more:
            return linked
        linked.update(more)


def edit_scope(cards, keys):
    """A field edited through a reference can change its donor and every other borrower."""
    scope = set(keys)
    pending = list(scope)
    for key in pending:
        for node in cards[key].get('form_tree', {}).get('forms', {}).values():
            donor = node.get('body_reference', {}).get('character_id')
            if donor in cards and donor not in scope:
                pending.append(donor)
                scope.add(donor)
    return linked_cards(cards, scope)


def _values(node):
    return {**node.get('fields', {}), **node.get('shared_traits', {}),
            **{r['id']: r['text'] for r in node.get('private_traits', [])},
            **{k: node.get(k) for k in ('subject_kind', 'form_kind')}}


def keep_local_edits(previous, node):
    """Preserve customizations made before references supported write-through edits."""
    before, after = _values(previous), _values(node)
    local = set(node.get('body_local', ()))
    local.update(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    if local:
        node['body_local'] = sorted(local)


def _write_trait(tree, fid, key, before, after):
    if key in ('subject_kind', 'form_kind'):
        data = tree.dump()
        data['forms'][fid][key] = after
        return FormTree(data)
    if key in FIELDS:
        if after is None:
            return tree.edit(fid, 'fields', key, 'inherit')
        return tree.edit(fid, 'fields', key, after['mode'], after.get('value'))
    if after is None:
        return tree.remove_trait(fid, key)
    private = isinstance(after, str)
    value = after if private else after.get('value')
    if before is None:
        return tree.add_trait(fid, value, private=private, trait_id=key)
    if private != isinstance(before, str):
        tree = tree.convert_trait(fid, key, private=private)
    if private:
        return tree.edit(fid, 'private_traits', key, 'set', value)
    return tree.edit(fid, 'shared_traits', key, after['mode'], value)


def _write_through(writable, key, target, field, start, end):
    """Follow stable trait IDs to the defining node, including chained references."""
    while True:
        root = writable(key)['forms'][target]
        ref = root.get('body_reference')
        if not ref:
            return
        key, target = ref['character_id'], ref['form_id']
        data = writable(key)
        if target not in data['forms']:
            return  # Deleted in this batch. Keep the edited snapshot.
        legacy = field in root.get('body_local', [])
        if legacy:
            root['body_local'].remove(field)
        if field not in FIELDS and field not in ('subject_kind', 'form_kind'):
            mapping = root['body_trait_ids']
            source = next((src for src, local in mapping.items() if local == field), None)
            if source is None:
                if end is None:
                    return
                source = uuid4().hex
                mapping[source] = field
                start = None
            field = source
        tree = FormTree(data)
        section = 'fields' if field in FIELDS else 'shared_traits'
        entry = tree.resolve(target)[section].get(field)
        if entry:
            target = entry['source']
        if data['forms'][target].get('body_reference'):
            continue
        current = _values(data['forms'][target]).get(field)
        if current == end:
            return
        if legacy:
            start = current
        if current != start:
            raise ValueError('同一来源特征被同时修改，请统一后保存。')
        result = _write_trait(tree, target, field, start, end)
        data.update(result.dump())
        return


def save_body_edits(cards, previous, changed):
    """Apply only edited slots after all drafts have committed, then refresh projections."""
    updates = {}

    def writable(key):
        if key not in updates:
            updates[key] = deepcopy(cards[key])
        return updates[key]['form_tree']

    for owner in changed:
        old = previous[owner].get('form_tree', {}).get('forms', {})
        for fid, node in cards[owner].get('form_tree', {}).get('forms', {}).items():
            if fid not in old or 'body_trait_ids' not in node or not node.get('body_reference'):
                continue
            before, after = _values(old[fid]), _values(node)
            for trait in before.keys() | after.keys():
                start, end = before.get(trait), after.get(trait)
                if start == end:
                    continue
                _write_through(writable, owner, fid, trait, start, end)
    for key, card in updates.items():
        data = card['form_tree']
        if data != cards[key]['form_tree']:
            data['revision'] = cards[key]['form_tree']['revision'] + 1
            project(card)
    combined = {**cards, **updates}
    affected = sync_bodies(combined, linked_cards(combined, changed | updates.keys()))
    modified = affected | {k for k in updates if combined[k] != cards[k]}
    cards.update({k: combined[k] for k in modified})
    return modified


def _match_slots(node, source):
    """Match pre-existing child overrides once. Later edits use IDs, including renamed traits."""
    by_text = {row.get('value'): key for key, row in node.get('shared_traits', {}).items()}
    by_text.update({row['text']: row['id'] for row in node.get('private_traits', [])})
    ids = {}
    for key, row in source['shared_traits'].items():
        if row.get('value') in by_text:
            ids[key] = by_text.pop(row.get('value'))
    for row in source['private_traits']:
        if row['text'] in by_text:
            ids[row['id']] = by_text.pop(row['text'])
    return ids


def _refresh_root(data, fid, source):
    node = data['forms'][fid]
    ids = node['body_trait_ids']
    local = set(node.get('body_local', ()))

    def slot(key):
        if key not in ids:
            ids[key] = uuid5(NAMESPACE_OID, f"{data['character_id']}:{fid}:{key}").hex
        return ids[key]

    for field in ('subject_kind', 'form_kind'):
        if field not in local:
            node[field] = source[field]
    for section in ('fields', 'shared_traits'):
        values = {}
        for key, row in source[section].items():
            target = key if section == 'fields' else slot(key)
            if target not in local:
                values[target] = {k: v for k, v in row.items() if k != 'source'}
        previous = node.get(section, {})
        values.update({k: v for k, v in previous.items() if k in local})
        if section == 'shared_traits' and previous.keys() - values.keys():
            # A child that overrode the deleted slot now owns its definition.
            tree = FormTree(data)
            for removed in previous.keys() - values.keys():
                tree._remove_local(data['forms'], fid, removed)
        node[section] = values
    private = [dict(row, id=slot(row['id'])) for row in source['private_traits']
               if slot(row['id']) not in local]
    private.extend(row for row in node.get('private_traits', []) if row['id'] in local)
    node['private_traits'] = private


def sync_bodies(cards, keys):
    """Refresh the editor/renderer projections in dependency order, keeping wardrobes local."""
    waiting = {(key, fid) for key in keys for fid, node in cards[key].get('form_tree', {}).get('forms', {}).items()
               if node.get('body_reference')}
    updates = {key: deepcopy(cards[key]) for key in {owner for owner, _ in waiting}}
    while waiting:
        before = len(waiting)
        for key, fid in list(waiting):
            card = updates[key]
            data = card['form_tree']
            node = data['forms'][fid]
            body = node['body_reference']
            donor, src = body['character_id'], body['form_id']
            donor_card = updates.get(donor, cards.get(donor, {}))
            donor_tree = donor_card.get('form_tree', {})
            if src not in donor_tree.get('forms', {}):
                if 'body_trait_ids' not in node and not node.get('body_pinned'):
                    raise ValueError('外貌引用来源形态不存在。')
                # The materialized values become a standalone snapshot on source deletion.
                for field in ('body_reference', 'body_pinned', 'body_trait_ids', 'body_local'):
                    node.pop(field, None)
                waiting.remove((key, fid))
                continue
            current = src
            while current and (donor, current) not in waiting:
                current = donor_tree['forms'][current]['parent_id']
            if current:
                continue
            source = FormTree(donor_tree).resolve(src)
            if 'body_trait_ids' not in node:
                original = card.get('initial_form_tree', {}).get('forms', {}).get(fid)
                baseline = source
                if node.pop('body_pinned', False) and original:
                    keep_local_edits(original, node)
                    first = donor_card.get('initial_form_tree', {})
                    if src in first.get('forms', {}):
                        baseline = FormTree(first).resolve(src)
                node['body_trait_ids'] = _match_slots(original or node, baseline)
                node.setdefault('clothing_policy', source['clothing_policy'])
            _refresh_root(data, fid, source)
            waiting.remove((key, fid))
        if before == len(waiting):
            raise ValueError('借身来源循环。')
    changed = {}
    for key, card in updates.items():
        if card['form_tree'] != cards[key]['form_tree']:
            card['form_tree']['revision'] += 1
            project(card)
            changed[key] = card
    cards.update(changed)
    return set(changed)
