"""Full per-person trees and explicit illustration bindings. No inferred paragraph timeline."""
from collections import defaultdict
from copy import deepcopy

import analysis_tree
from form_timeline import name_key
from novel_analysis import CandidateAnalysis, label, rows, stable_id

SCOPE = 'Record people appearing anywhere in the text and body donors.'

FORMS = """
Read ALL passages, including unillustrated endings. Report characters who appear, even without a
selected scene, and required body donors. Keep observations for evidence. Use the same ID across
characters, observations and cast. Reuse prior_characters[].id for known people.
"characters":[{"id":"C1","name":"name","aliases":[],"last_form_id":"F2","forms":[
{"id":"F1","name":"human","parent_id":null,"appearance":"original appearance"},
{"id":"F2","name":"winged","parent_id":"F1","appearance":"white wings"}]}]
For each returning person start from their last_form_id unless the text indicates otherwise.
Report last_form_id for the last persistent body as of the end of the text, even if the final
appearance has no illustration. A flashback, dream, mirror, projection or passing mention does
not by itself replace that state. Omit absent people. Omit last_form_id for reference-only donors.
No dates or time spans. Do not infer recovery from silence, clothing, occlusion or elapsed time.

Use your judgment to revise the whole forest. For new or changed trees return all nodes in forms,
including old forms. Unchanged trees may omit forms. New ordinary people default to F1.
Keep IDs stable within each person. Change names or parents directly, insert intermediate nodes,
or make separate roots. Use distinct sibling names. Omission never deletes history. To consolidate
identical designs list old IDs in merged_ids on the surviving node. Keep coexisting bodies distinct.
To reassign saved garments list their original_ids on the destination node.
Inherit by anatomy, age, scale and compatible traits and clothing, never by chronology. Distinguish
partial and full transformations, marks, eye changes and injury. Keep the original body. A borrowed
body is a root with body_reference:{"character_id":"C2","form_id":"F1"} pointing to the actual
donor design. Keep consciousness distinct from borrowed bodies. Clear a body link with null.
Give observations for visual evidence at their own paragraph anchors. Include form_id on each
multi-form appearance observation and garment for the actual wearer. Example:
{"id":"C1","name":"name","anchor":"c1p2","form_id":"F2","appearance":"white wings",
"clothes":[{"group":"top","prompt":"linen shirt","form_id":"F2"}]}.
"""

SCENE_FORMS = """
Bind every multi-form cast member at this specific moment via cast_versions:{"C1":"F2"}.
Use the character's own form IDs. Single forms are automatic. Read the passage in context,
including flashbacks. The final last_form_id is not a default for earlier scenes.
For multiple visible bodies of ONE identity give simultaneous_forms:{"C1":[{"id":"F2"},{"id":"F1"}]}
with the primary body first. Keep independent clones on separate IDs.
You may add or revise characters using the same characters schema as turn 1. Return the complete
tree for changes and update last_form_id when needed. Keep all other records by omission.
Supply form_id on additional observations and garments. To clarify clothing use clothing_assignments:
[{"character_id":"C1","anchor":"c1p1","prompt":"exact garment prompt","form_id":"F1"}].
"""


def roster(payload, profiles, available, cost, prior_forms):
    """Prefer complete trees. Drop verbose descriptions before sacrificing any tree nodes."""
    persistent = {name_key(p['name']): p['persistent_id'] for p in profiles if p.get('persistent_id')}

    def owner(key):
        return persistent.get(key) or stable_id('P', key)

    result = []
    for profile in profiles:
        key = name_key(profile['name'])
        entry = {k: profile[k] for k in ('name', 'identity_kind', 'aliases', 'last_chapter',
                 'independent_clone', 'custom_clothing_groups', 'original_clothes') if k in profile}
        entry['narrated_before'] = 'narration' in profile['anchors']
        if profile.get('identity_evidence'):
            entry['identity_evidence'] = profile['identity_evidence']['quote']
        if profile['identity_kind'] == 'named':
            entry['id'] = owner(key)
            forms = []
            prior = (prior_forms or {}).get(key, {})
            last = profile.get('last_form_id') or prior.get('id')
            for node in profile.get('form_designs', {}).values():
                form = dict(id=node['id'], name=node.get('label', node['form']), parent_id=node.get('parent_id'))
                if node.get('appearance'):
                    form['appearance'] = node['appearance']
                if node.get('body_reference'):
                    body = node['body_reference']
                    form['body_reference'] = dict(character_id=owner(name_key(body['name'])), form_id=body['form_id'])
                if not last and node['form'] == prior.get('name'):
                    last = node['id']
                forms.append(form)
            if forms:
                entry['forms'] = forms
            if last:
                entry['last_form_id'] = last
        size = cost(entry)
        if size > available:
            for node in entry.get('forms', []):
                node.pop('appearance', None)
            for field in ('identity_evidence', 'original_clothes', 'custom_clothing_groups'):
                entry.pop(field, None)
            size = cost(entry)
        if size <= available:
            available -= size
            result.append(entry)
    return {**payload, 'prior_characters': result} if result else payload


class DirectAnalysis(CandidateAnalysis):
    direct = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The public names can change. Internal references stay stable for existing scenes.
        for key, prior in list(self.prior.items()):
            if 'forms' in prior:
                designs = []
                for row in prior['forms']:
                    node = dict(row, form=row['name'], label=row['name'])
                    node.pop('name')
                    designs.append(node)
                self.prior[key] = dict(prior, form_designs=designs)

    def _catalog(self, key):
        if key in self.design_catalog:
            return self.design_catalog[key]
        return super()._catalog(key)

    def scene_rules(self, data):
        pending = [owner for owner, nodes in self.forest.nodes.items()
                   if len(nodes) > 1 and self.scopes[owner] is None
                   and not self.characters.get(owner, {}).get('last_form_id')]
        if not pending:
            return self.instructions
        return (self.instructions + '\nFor these IDs also report last_form_id in characters if they appeared '
                'in the text, including outside selected frames: ' + ', '.join(pending))

    def _prepare_plan(self, plan):
        plan.pop('ranges', None)
        plan.pop('updates', None)
        plan.setdefault('observations', [])
        self._records(plan)

    def _records(self, data, accepted=()):
        people = {}
        revisions = list(rows(data, 'characters')) if 'characters' in data else []
        for item in [*accepted, *revisions]:
            owner = item.get('id')
            if not label(owner):
                raise ValueError('Each character needs an id')
            person = people.setdefault(owner, {})
            # Turn two may revise one node without losing new nodes from turn one.
            if 'forms' in item and 'forms' in person:
                nodes = {f['id']: f for f in person['forms']}
                for f in rows(item, 'forms'):
                    nodes[f['id']] = {**nodes.get(f['id'], {}), **f}
                item = dict(item, forms=list(nodes.values()))
            person.update(item)
        # Accept flat additions from a shortage retry or a saved older model reply.
        for field in ('forms', 'additional_forms'):
            for form in data.pop(field, []) or []:
                owner = form['character_id']
                people.setdefault(owner, {'id': owner}).setdefault('forms', []).append(form)
        observed = defaultdict(list)
        for row in rows(data, 'observations'):
            observed[row['id']].append(row)
        for scene in data.get('scenes', []):
            for owner in scene['cast']:
                if owner not in observed and owner in self.prior_ids:
                    people.setdefault(owner, {'id': owner, 'anchor': scene['anchor']})
        for owner, person in people.items():
            prior = self.prior.get(self.prior_ids.get(owner), {})
            name = person.get('name') or prior.get('name')
            if not observed[owner] and name:
                anchor = person.get('anchor') or next((scene['anchor'] for scene in data.get('scenes', [])
                                                        if owner in scene['cast']), None)
                if not anchor:
                    anchor = next((pid for pid in reversed(self.ids) if self.cited(pid, name)), self.ids[0])
                row = dict(id=owner, name=name, anchor=anchor, identity_kind=person.get('identity_kind', 'named'))
                data['observations'].append(row)
                observed[owner].append(row)
            if not observed[owner]:
                raise ValueError(f'{owner} needs a name or observation')
            for row in observed[owner]:
                if person.get('name'):
                    row['name'] = person['name']
                elif name:
                    row.setdefault('name', name)
            if person.get('aliases'):
                row = observed[owner][0]
                row['aliases'] = list(dict.fromkeys([*(row.get('aliases') or []), *person['aliases']]))
        data['characters'] = list(people.values())
        self.characters = people

    def _forms(self, data):
        self.catalog, self.form_updates, self.edits = {}, [], defaultdict(list)
        by_owner = defaultdict(list)
        anchors = {row['id']: row['anchor'] for row in data['observations']}
        for owner, name in self.people.items():
            person = self.characters.get(owner, {})
            catalog = self._catalog(name_key(name)) if self.scopes[owner] is None else {}
            existing = {node['id']: node for node in catalog.values()}
            items = list(rows(person, 'forms')) if 'forms' in person else []
            if not items and not existing:
                items = [dict(id=person.get('last_form_id') or 'F1', name='普通形态', parent_id=None)]
            by_owner[owner] = []
            for item in items:
                fid = item.get('id')
                if not label(fid) or (owner, fid) in self.forms:
                    raise ValueError(f'{owner} needs distinct form IDs')
                row = dict(item, character_id=owner, anchor=anchors[owner])
                if 'appearance' in row and not isinstance(row['appearance'], str):
                    row.pop('appearance')
                if item.get('anchor') in self.positions:
                    row['anchor'] = item['anchor']
                self.forms[owner, fid] = row
                by_owner[owner].append((fid, row))
                for source in item.get('merged_ids', []):
                    if source not in existing.get(fid, {}).get('merged_ids', []):
                        self.edits[owner].append(('merge_forms', dict(source_id=source, target_id=fid)))
                for oid in item.get('original_ids', []):
                    self.edits[owner].append(('move_originals', dict(original_id=oid, form_id=fid)))
        self.forest = analysis_tree.Forest(self, by_owner)
        self.form_choices = {}
        for owner, person in self.characters.items():
            if person.get('last_form_id'):
                person['last_form_id'] = self.forest.lookup(owner, person['last_form_id'])

    def _prepare_final(self, selection, data, visible):
        self._records(data, deepcopy(selection['characters']))
        self.validate_characters(data)
        return set(self.people)

    def bind_scene(self, scene, mapped, names):
        for owner, name in names.items():
            nodes = self.forest.nodes[owner]
            bodies = {}
            for value in scene.get('simultaneous_forms', {}).get(owner, []):
                item = value if isinstance(value, dict) else {'id': value}
                fid = self.forest.lookup(owner, item.get('id'))
                anchor = self.nearby_citation(item.get('anchor'), item.get('quote'))
                body = dict(name=nodes[fid]['form'])
                if self.cited(anchor, item.get('quote')) and self.chapters[anchor] == self.chapters[scene['anchor']]:
                    body.update(anchor=anchor, quote=item['quote'])
                bodies[fid] = body
            fid = scene.get('cast_versions', {}).get(owner)
            if not fid:
                if bodies:
                    fid = next(iter(bodies))
                elif len(nodes) == 1:
                    fid = next(iter(nodes))
                else:
                    raise ValueError(f"{scene['anchor']}: give cast_versions for {owner} from {list(nodes)}")
            fid = self.forest.lookup(owner, fid)
            mapped.setdefault('cast_versions', {})[name] = nodes[fid]['form']
            if bodies:
                primary = bodies.pop(fid, dict(name=nodes[fid]['form']))
                bodies = {fid: primary, **bodies}
            if len(bodies) > 1:
                mapped.setdefault('simultaneous_forms', {})[name] = list(bodies.values())

    def finish(self, selection, data, scenes, observations, earlier):
        last = []
        visible = {name for scene in scenes for name in scene['cast']}
        for owner, nodes in self.forest.nodes.items():
            fid = self.characters.get(owner, {}).get('last_form_id')
            if not fid and len(nodes) == 1 and self.people[owner] in visible:
                fid = next(iter(nodes))
            if fid and self.scopes[owner] is None:
                last.append(dict(name=self.people[owner], last_form_id=fid))

        assignments = {(a.get('character_id'), a.get('anchor'), a.get('prompt')): a.get('form_id')
                       for a in data.get('clothing_assignments', [])}
        by_name = {name: owner for owner, name in self.people.items()}
        single_body = {(scene['anchor'], name): ref for scene in scenes
                       for name, ref in scene.get('cast_versions', {}).items()
                       if name not in scene.get('simultaneous_forms', {})}
        for obs in [*observations, *earlier]:
            obs.pop('form_ref', None)  # derive stable references only from resolved IDs
            owner = by_name[obs['name']]
            nodes = self.forest.nodes[owner]
            fid = obs.get('form_id')
            if not fid and len(nodes) == 1:
                fid = next(iter(nodes))
            if fid:
                fid = self.forest.lookup(owner, fid)
                obs['form_ref'] = nodes[fid]['form']
            for item in obs.get('clothes', []):
                item.pop('form_ref', None)
                key = owner, obs['anchor'], item.get('prompt')
                target = item.get('form_id') or assignments.get(key) or fid
                if not target:
                    ref = single_body.get((obs['anchor'], obs['name']))
                    target = next((k for k, node in nodes.items() if node['form'] == ref), None)
                if target:
                    target = self.forest.lookup(owner, target)
                    item.update(form_id=target, form_ref=nodes[target]['form'])
        return dict(scenes=scenes, observations=observations, skipped_scenes=selection.get('skipped_scenes'),
                    earlier_observations=earlier, last_forms=last,
                    identity_scopes={self.people[k]: scope for k, scope in self.scopes.items() if scope},
                    form_designs=self.designs, character_renames=self.renames, form_updates=self.form_updates)
