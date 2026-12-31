"""Materialize verified designs, then project them for the existing editor and renderer."""
from copy import deepcopy
from uuid import uuid4

import form_inheritance
import wardrobe
from form_tree import FormTree, FIELDS
from form_timeline import name_key


RULES = """
For characters with form_templates replace the example single profile and return {"forms":{"F1":{...},"F2":{...}}} as the card value.
Use exactly the supplied template IDs. For each ID return the complete single-body profile described
above. No topology changes here. Each template is a drawable form, including parents. Trees share
compatible physical traits and clothing. Inherit by body similarity, never chronology: a werewolf
following a half-dragon need not inherit its horns. Reuse unchanged phrases exactly. Each child
inherits parent traits unless explicitly removed. List lost traits verbatim in removed_traits.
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


def pin_bodies(cards, keys):
    """Read from the exact donor snapshot, even when donors were generated in later batches."""
    waiting = {(key, fid) for key in keys for fid, node in cards[key].get('form_tree', {}).get('forms', {}).items()
               if node.get('body_reference') and not node.get('body_pinned')}
    updates = {key: deepcopy(cards[key]) for key in {owner for owner, _ in waiting}}
    roots = {key: {fid for owner, fid in waiting if owner == key} for key in updates}
    while waiting:
        before = len(waiting)
        for key, fid in list(waiting):
            node = updates[key]['form_tree']['forms'][fid]
            body = node['body_reference']
            donor, src = body['character_id'], body['form_id']
            data = updates.get(donor, cards.get(donor, {})).get('form_tree', {})
            if src not in data.get('forms', {}):
                raise ValueError('借身来源形态不存在。')
            current = src
            while current and (donor, current) not in waiting:
                current = data['forms'][current]['parent_id']
            if current:
                continue
            source = FormTree(data).resolve(src)
            for field in ('subject_kind', 'form_kind', 'clothing_policy'):
                node[field] = source[field]
            node['fields'] = {k: {a: b for a, b in v.items() if a != 'source'}
                              for k, v in source['fields'].items()}
            ids = {v.get('value'): k for k, v in node['shared_traits'].items() if v['mode'] == 'set'}
            node['shared_traits'] = {ids.get(v.get('value'), uuid4().hex):
                                     {a: b for a, b in v.items() if a != 'source'}
                                     for v in source['shared_traits'].values()}
            node['private_traits'] = [dict(row, id=uuid4().hex) for row in source['private_traits']]
            node['body_pinned'] = True
            waiting.remove((key, fid))
        if before == len(waiting):
            raise ValueError('借身来源循环。')
    for key, card in updates.items():
        if 'initial_form_tree' in card:
            new_ids = roots[key]
            tree = FormTree(card['form_tree'])
            queue = list(new_ids)
            for fid in queue:
                queue.extend(tree.children(fid))
            new_ids.update(queue)
            for group in card['form_groups'].values():
                for fid in new_ids:
                    group['forms'].pop(card['form_tree']['forms'][fid]['ref'], None)
            card['form_groups'] = {k: g for k, g in card['form_groups'].items() if g['forms']}
            project(card, only=new_ids)
        else:
            project(card)
    cards.update(updates)
