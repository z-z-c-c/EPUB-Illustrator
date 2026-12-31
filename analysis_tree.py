"""Batch-local tree edits. Never write a previous batch while a model response is provisional."""
from collections import defaultdict
from copy import deepcopy

from form_timeline import name_key
from form_tree import FormTree


def _id(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Supply a nonempty character, form or resource ID')
    return value


def _index(catalog):
    by_ref = {name_key(d['form']): d['id'] for d in catalog.values()}
    result = {}
    for design in catalog.values():
        node = deepcopy(design)
        node.setdefault('label', node['form'])
        if 'parent_id' not in node:
            node['parent_id'] = by_ref[name_key(node['parent'])] if node.get('parent') else None
        for field in ('group', 'group_id', 'group_provisional'):
            node.pop(field, None)
        result[node['id']] = node
    return result


class Forest:
    def __init__(self, turn, by_owner):
        self.turn = turn
        self.nodes = {}
        self.old = {}
        self.local = {}
        self.redirects = defaultdict(dict)
        self.moves = {}
        self.inputs = {}
        for owner, rows in by_owner.items():
            person = turn.people[owner]
            catalog = turn._catalog(name_key(person)) if turn.scopes[owner] is None else {}
            nodes = self.nodes[owner] = _index(catalog)
            self.old[owner] = deepcopy(nodes)
            reserved = {name_key(d['form']) for d in nodes.values()}
            retired = {i for d in nodes.values() for i in d.get('merged_ids', [])}
            if turn.scopes[owner] is None:
                retired.update(turn.prior.get(name_key(person), {}).get('unavailable_form_ids', []))
            for fid, row in rows:
                if 'parent_character_id' in row and row['parent_character_id'] != owner:
                    raise ValueError('A parent must belong to this character')
                if row.get('parent_name') or 'group_id' in row:
                    raise ValueError('Use parent_id, never a parent label or group')
                if fid in retired:
                    raise ValueError(f'{fid} has been merged or retired. Use a current or fresh form ID')
                previous = nodes.get(fid)
                if catalog and owner not in turn.prior_ids and not turn.direct:
                    prior = turn.prior.get(name_key(person), {}).get('prior_form', {})
                    if any(span.get('from') == 'BATCH_START' for span in row['ranges']) and prior:
                        matches = [d for d in catalog.values() if d['form'] == prior['name']]
                    else:
                        matches = [d for d in catalog.values()
                                   if name_key(d['label']) == name_key(row.get('name') or '')]
                    if len(matches) == 1:
                        previous = nodes[matches[0]['id']]
                if previous and turn.direct:
                    node = previous
                    if row.get('name') and row['name'] != previous['label']:
                        node.update(label=_id(row['name']), provisional=False)
                elif previous:
                    if row.get('name') and row['name'] != previous['label'] and not any(
                            op == 'rename_forms' and edit.get('id') == fid and edit.get('name') == row['name']
                            for op, edit in turn.edits[owner]):
                        raise ValueError(f'{owner}/{fid} is already assigned. Use a new ID or rename_forms')
                    row['name'] = previous['label']
                    node = previous
                else:
                    if not row.get('name') and len(rows) == 1 and not catalog:
                        row['name'] = '普通形态'
                    label = _id(row.get('name'))
                    ref = label
                    if name_key(ref) in reserved:
                        ref += '·' + fid
                    while name_key(ref) in reserved:
                        ref += '·2'
                    reserved.add(name_key(ref))
                    node = nodes[fid] = dict(id=fid, form=ref, label=label, parent_id=row.get('parent_id'),
                                             provisional=label == '普通形态' and not catalog and len(rows) == 1)
                self.local[owner, fid] = node['id']
                self.inputs[owner, node['id']] = row
                if row.get('appearance'):
                    node['appearance'] = row['appearance']
        for owner, nodes in self.nodes.items():
            for fid, node in list(nodes.items()):
                row = self.inputs.get((owner, fid), {})
                if 'parent_id' in row:
                    parent = row['parent_id']
                    if turn.direct or fid not in self.old[owner]:
                        node['parent_id'] = self.lookup(owner, parent) if parent is not None else None
                    elif parent != node['parent_id']:
                        raise ValueError('Use reparent with evidence to change an existing parent')
                if turn.direct and 'body_reference' in row and row['body_reference'] is None:
                    node.pop('body_reference', None)
                if row.get('body_reference') is not None:
                    body = self._body(owner, row['body_reference'], row['anchor'])
                    old = node.get('body_reference')
                    if not turn.direct and fid in self.old[owner] and (not old or
                            (body['name'], body['form']) != (old['name'], old['form'])):
                        raise ValueError('Cannot replace an established body')
                    node['body_reference'] = body
        for owner in self.nodes:
            self._apply(owner, turn.edits[owner])
        self._validate()
        self._publish()

    def lookup(self, owner, fid):
        _id(fid)
        actual = self.local.get((owner, fid), fid)
        if self.turn.direct and actual not in self.nodes[owner]:
            actual = next((k for k, d in self.nodes[owner].items() if actual in d.get('merged_ids', [])), actual)
        if actual not in self.nodes[owner]:
            raise ValueError(f'{owner} unknown form {fid}')
        return actual

    def _body(self, owner, body, anchor):
        if not isinstance(body, dict):
            raise ValueError('body_reference requires character_id and form_id')
        donor, source = _id(body.get('character_id')), _id(body.get('form_id'))
        if donor in self.nodes:
            name = self.turn.people[donor]
            source = self.lookup(donor, source)
            node = self.nodes[donor][source]
            anchor = self.inputs.get((donor, source), {}).get('anchor', anchor)
        elif donor in self.turn.prior_ids:
            key = self.turn.prior_ids[donor]
            name = self.turn.prior[key]['name']
            node = _index(self.turn._catalog(key)).get(source)
            if not node:
                raise ValueError('Unknown borrowed body form_id')
        else:
            raise ValueError('Unknown borrowed body character_id')
        if name_key(name) == name_key(self.turn.people[owner]):
            raise ValueError('Borrowed bodies require a different character')
        return dict(name=name, form=node['form'], form_id=source, anchor=anchor)

    def _apply(self, owner, actions):
        nodes = self.nodes[owner]
        merged = {}
        seen = set()
        person = self.turn.people[owner]
        for op, change in actions:
            if any(change.get(field, owner) != owner for field in (
                    'character_id', 'parent_character_id', 'source_character_id', 'target_character_id')):
                raise ValueError('Tree operations cannot reference a different character')
            key = 'source_id' if op == 'merge_forms' else 'form_id' if op == 'move_originals' else 'id'
            fid = self.lookup(owner, change.get(key))
            if (op, fid) in seen and op != 'move_originals':
                raise ValueError(f'Duplicate {op} for {fid}')
            seen.add((op, fid))
            node = nodes[fid]
            if not self.turn.direct and not (op == 'rename_forms' and node.get('provisional')):
                if not self.turn.cited(change.get('anchor'), change.get('quote')):
                    raise ValueError(f'{op} needs exact evidence in this batch')
            if op == 'rename_forms':
                node.update(label=_id(change.get('name')), provisional=False)
            elif op == 'reparent':
                if 'parent_id' not in change:
                    raise ValueError('reparent requires parent_id (null for a root)')
                parent = change['parent_id']
                node['parent_id'] = self.lookup(owner, parent) if parent is not None else None
            elif op == 'merge_forms':
                merged[fid] = self.lookup(owner, change.get('target_id'))
            elif op == 'move_originals':
                oid = _id(change.get('original_id'))
                known = self.turn.prior.get(name_key(person), {}).get('original_clothes', [])
                if (owner, oid) in self.moves or not any(item['original_id'] == oid for item in known):
                    raise ValueError('Use a unique existing original_id of this character')
                self.moves[owner, oid] = fid
        for source, target in merged.items():
            seen = {source}
            while target in merged:
                if target in seen:
                    raise ValueError('Circular form merge')
                seen.add(target)
                target = merged[target]
            merged[source] = target
            old, new = nodes[source], nodes[target]
            if any(old.get('body_reference', {}).get(k) != new.get('body_reference', {}).get(k)
                   for k in ('name', 'form')):
                raise ValueError('Cannot merge designs with different body sources')
            self.redirects[owner][name_key(old['form'])] = new['form']
            new.setdefault('merged_ids', []).extend([source, *old.get('merged_ids', [])])
            new.setdefault('merged_refs', []).extend([old['form'], *old.get('merged_refs', [])])
            if new.get('parent_id') == source:
                new['parent_id'] = old.get('parent_id')
        for source in merged:
            del nodes[source]
        for node in nodes.values():
            parent = node['parent_id']
            node['parent_id'] = merged.get(parent, parent)
        for pair, fid in self.local.items():
            if pair[0] == owner:
                self.local[pair] = merged.get(fid, fid)
        for pair, fid in self.moves.items():
            if pair[0] == owner:
                self.moves[pair] = merged.get(fid, fid)
        if merged:
            for result in self.turn.history:
                for scene in result['scenes']:
                    for name, bodies in scene.get('simultaneous_forms', {}).items():
                        if name_key(name) == name_key(person):
                            refs = {self.redirect(owner, b['name']) for b in bodies}
                            if len(refs) < len(bodies):
                                raise ValueError('Cannot merge different bodies seen together')

    def redirect(self, owner, ref):
        return name_key(self.redirects[owner].get(name_key(ref), ref))

    def _validate(self):
        links = {}
        all_nodes = {k: _index(self.turn._catalog(k))
                     for k in self.turn.design_catalog.keys() | self.turn.prior.keys()}
        all_nodes.update({name_key(self.turn.people[o]): rows for o, rows in self.nodes.items()})
        for owner, nodes in self.nodes.items():
            if not nodes:
                raise ValueError('A character needs at least one form')
            forms = {}
            for fid, node in nodes.items():
                parent = node['parent_id']
                forms[fid] = dict(name=node['label'], parent_id=parent)
                if parent is not None:
                    if node.get('body_reference'):
                        raise ValueError('A borrowed body must be a root')
                    node['parent'] = nodes[parent]['form']
                else:
                    node.pop('parent', None)
            FormTree(dict(character_id=owner, name=self.turn.people[owner], revision=0,
                          default_form_id=next(iter(forms)), forms=forms))
        for person, nodes in all_nodes.items():
            for fid, node in nodes.items():
                body = node.get('body_reference')
                if body:
                    donor = (name_key(body['name']) if body.get('name')
                             else self.turn.prior_ids.get(body.get('character_id')))
                    options = all_nodes.get(donor, {})
                    if not body.get('name') and donor and body.get('form_id') in options:
                        body.update(name=self.turn.prior[donor]['name'], form=options[body['form_id']]['form'])
                    source = next((item for item in options.values() if body['form'] in
                                   [item['form'], *item.get('merged_refs', [])]), None)
                    if not source:
                        raise ValueError('Borrowed body source missing after update')
                    body.update(form=source['form'], form_id=source['id'])
                    links[person, fid] = donor, source['id']
                elif node.get('parent_id'):
                    links[person, fid] = person, node['parent_id']
        from novel_analysis import check_parents
        check_parents(links)

    def _publish(self):
        for owner, nodes in self.nodes.items():
            name = self.turn.people[owner]
            for fid, node in nodes.items():
                self.turn.references[owner, fid] = node['form']
                if ((fid in self.old[owner] and node != self.old[owner][fid])
                        or (fid not in self.old[owner] and node.get('merged_ids'))):
                    self.turn.form_updates.append(dict(name=name, **node))
            for (who, oid), target in self.moves.items():
                if who == owner:
                    self.turn.form_updates.append(dict(name=name, original_id=oid, form_id=target,
                                                       form_ref=nodes[target]['form']))
        for (owner, local), fid in self.local.items():
            node = self.nodes[owner][fid]
            self.turn.references[owner, local] = node['form']
            row = self.turn.forms[owner, local]
            if fid == local:
                row['name'] = node['label']
            self.turn.designs.append(dict(name=self.turn.people[owner], anchor=row['anchor'], **node))

    def assign_clothes(self, observations, scenes=None):
        for obs in observations:
            owner = obs.get('id')
            if not owner:
                owner = next(k for k, v in self.turn.people.items() if v == obs['name'])
            anchor = obs['anchor']
            for item in obs.get('clothes', []):
                if not isinstance(item, dict):
                    raise ValueError('Each garment must be an object')
                fid = item.get('form_id')
                if fid is not None:
                    if anchor in self.turn.positions and (owner, fid) not in self.turn.accepted_ids:
                        fid = self.turn._resolve_id(owner, fid, scene=anchor)
                    fid = self.lookup(owner, fid)
                else:
                    if scenes is None:
                        continue
                    refs = {s['form'] for s in self.turn.ranges if s['name'] == self.turn.people[owner]
                            and anchor in self.turn.positions and self.turn.positions[s['from']]
                            <= self.turn.positions[anchor] <= self.turn.positions[s['through']]}
                    if not refs and scenes:
                        refs = {s['cast_versions'][self.turn.people[owner]] for s in scenes
                                if s['anchor'] == anchor and self.turn.people[owner] in s.get('cast_versions', {})}
                    options = [n for n, d in self.nodes[owner].items() if not refs or d['form'] in refs]
                    if len(options) != 1:
                        raise ValueError(f'{owner} clothing at {anchor} needs a unique form_id')
                    fid = options[0]
                item['form_id'] = fid
                if scenes is not None:
                    item['form_ref'] = self.nodes[owner][fid]['form']


def apply_history(changes, results, profiles):
    """Called only after turn two. Update all history before the single atomic checkpoint write."""
    for change in changes:
        owner = name_key(change['name'])
        if owner not in profiles:
            continue  # A new tree has no earlier records to update.
        profile = profiles[owner]
        if 'original_id' in change:
            for item in profile.get('original_clothes', []):
                if item['original_id'] == change['original_id']:
                    item['form_id'] = change['form_id']
            for result in results:
                for row in result['observations']:
                    if name_key(row['name']) == owner:
                        for item in row.get('clothes', []):
                            if item.get('original_id') == change['original_id']:
                                item['form_id'] = change['form_id']
                                item['form_ref'] = change['form_ref']
            continue
        ref = change['form']
        aliases = {name_key(v) for v in [ref, *change.get('merged_refs', [])]}

        def matches(value):
            return name_key(value) in aliases

        catalog = profile['form_designs']
        for key in aliases - {name_key(ref)}:
            catalog.pop(key, None)
        catalog[name_key(ref)] = {k: v for k, v in change.items() if k != 'name'}
        for other in profiles.values():
            for design in other.get('form_designs', {}).values():
                body = design.get('body_reference')
                if body and name_key(body['name']) == owner and matches(body['form']):
                    body.update(form=ref, form_id=change['id'])
        if profile.get('last_form_id') in change.get('merged_ids', ()):
            profile['last_form_id'] = change['id']
        if 'appearance_versions' in profile:
            profile['appearance_versions'] = list(dict.fromkeys(
                ref if matches(v) else v for v in profile['appearance_versions']))
        for item in profile.get('original_clothes', []):
            if item['form_id'] in change.get('merged_ids', []):
                item['form_id'] = change['id']
        for result in results:
            for design in result.get('form_designs', []):
                if name_key(design['name']) == owner:
                    if matches(design['form']):
                        design.pop('parent', None)
                        design.pop('body_reference', None)
                        design.update(change)
                    elif matches(design.get('parent', '')):
                        design.update(parent=ref, parent_id=change['id'])
                body = design.get('body_reference')
                if body and name_key(body['name']) == owner and matches(body['form']):
                    body.update(form=ref, form_id=change['id'])
            for state in result.get('last_forms', ()):
                if name_key(state['name']) == owner and state['last_form_id'] in change.get('merged_ids', []):
                    state['last_form_id'] = change['id']
            for span in result.get('form_ranges', []):
                if name_key(span['name']) == owner and matches(span['form']):
                    span['form'] = ref
            for obs in result['observations']:
                if name_key(obs['name']) != owner:
                    continue
                version = obs.get('appearance_version')
                if version and matches(version['name']):
                    version['name'] = ref
                for garment in obs.get('clothes', []):
                    if garment.get('form_id') in change.get('merged_ids', []):
                        garment.update(form_id=change['id'], form_ref=ref)
            for scene in result['scenes']:
                for name, version in scene.get('cast_versions', {}).items():
                    if name_key(name) == owner and matches(version):
                        scene['cast_versions'][name] = name_key(ref)
                for name, bodies in scene.get('simultaneous_forms', {}).items():
                    if name_key(name) == owner:
                        for body in bodies:
                            if matches(body['name']):
                                body['name'] = ref
