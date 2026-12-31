"""Versioned, single-character form snapshots. All edits produce a validated new snapshot."""
from collections import defaultdict, deque
from copy import deepcopy
from uuid import uuid4

import form_wardrobe


FIELDS = ('hair_color', 'eye_color', 'skin_color', 'body_form')
SECTIONS = ('fields', 'shared_traits')
POLICIES = {'subject_kind': 'individual', 'form_kind': 'unknown', 'clothing_policy': 'auto',
            'preserve_trait_repetitions': False}


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('编号、名称和已填写的特征必须是非空字符串。')
    return value


def _definition(value):
    return {'mode': 'set', 'value': _text(value)}


def _validate_node(character, node):
    if not isinstance(node, dict):
        raise ValueError('形态节点格式错误。')
    _text(node.get('name'))
    if any(node.get(key, character) != character for key in ('character_id', 'parent_character_id')):
        raise ValueError('形态不能跨角色继承。')
    if (node.get('subject_kind', 'individual') not in ('individual', 'group')
            or node.get('form_kind', 'unknown') not in ('unknown', 'humanoid', 'nonhumanoid')
            or node.get('clothing_policy', 'auto') not in ('auto', 'grounded', 'none')
            or type(node.get('preserve_trait_repetitions', False)) is not bool):
        raise ValueError('主体类型、形态或服装策略无效。')
    if 'body_reference' in node:
        ref = node['body_reference']
        if (node.get('parent_id') is not None or not isinstance(ref, dict)
                or _text(ref.get('character_id')) == character):
            raise ValueError('借身必须是引用其他角色的根节点。')
        _text(ref.get('form_id'))
    for section in SECTIONS:
        definitions = node.get(section, {})
        if not isinstance(definitions, dict):
            raise ValueError('外貌定义格式错误。')
        for key, entry in definitions.items():
            _text(key)
            if section == 'fields' and key not in FIELDS:
                raise ValueError('未知固定属性。')
            if not isinstance(entry, dict) or entry.get('mode') not in ('set', 'na'):
                raise ValueError('属性状态必须是 set 或 na。')
            if entry['mode'] == 'set':
                _text(entry.get('value'))
            elif 'value' in entry:
                raise ValueError('不适用的属性不应携带值。')
    if not isinstance(node.get('private_traits', []), list):
        raise ValueError('私有特征格式错误。')
    for row in node.get('private_traits', []):
        if not isinstance(row, dict):
            raise ValueError('私有特征格式错误。')
        _text(row.get('id'))
        _text(row.get('text'))


def read_card(character_id, card):
    """Import the released single card, or reopen a saved tree. Never mutate the project."""
    if not isinstance(card, dict) or card.get('character_id', character_id) != character_id:
        raise ValueError('角色卡格式或所属角色错误。')
    if any(key in card for key in ('form_groups', 'appearance_versions', 'appearance_groups')):
        raise ValueError('无法将开发版多形态数据当作正式版单卡读取。')
    if 'forms' in card or 'default_form_id' in card:
        return FormTree(card)
    generated = card.get('traits', [card.get('english')])
    override = card.get('override')
    if not isinstance(generated, list) or not generated or (override is not None and not isinstance(override, dict)):
        raise ValueError('原角色外貌格式无效。')
    for text in generated:
        _text(text)
    traits = generated if override is None else override.get('traits')
    tag = '' if override is None else override.get('tag', '')
    if not isinstance(traits, list) or not isinstance(tag, str) or not (traits or tag.strip()):
        raise ValueError('用户外貌格式无效。')
    root = {'name': '普通形态', 'parent_id': None, 'provisional': True, 'preserve_trait_repetitions': True,
            'shared_traits': {f'T{i}': _definition(t) for i, t in enumerate(traits, 1)},
            'wardrobe': form_wardrobe.import_closet(card),
            'original_clothes': form_wardrobe.import_originals(card)}
    root.update({k: card[k] for k in POLICIES if k in card})
    return FormTree({'character_id': character_id, 'name': card.get('name'), 'revision': 0,
                     'tag': tag, 'legacy_card': card, 'default_form_id': 'F1', 'forms': {'F1': root}})


class FormTree:
    def __init__(self, data):
        if not isinstance(data, dict) or not isinstance(data.get('forms'), dict):
            raise ValueError('缺少形态树。')
        self._data = deepcopy(data)
        self._forms = self._data['forms']
        self.character = _text(data.get('character_id'))
        _text(data.get('name'))
        if not isinstance(data.get('tag', ''), str):
            raise ValueError('角色标签格式无效。')
        self.default = _text(data.get('default_form_id'))
        self.revision = data.get('revision')
        if self.default not in self._forms or type(self.revision) is not int or self.revision < 0:
            raise ValueError('默认形态或版本无效。')
        retired = data.get('retired_form_ids', [])
        if not isinstance(retired, list) or any(_text(key) in self._forms for key in retired):
            raise ValueError('已删除的形态编号不能复用。')
        self._children = defaultdict(list)
        names = set()
        for key, node in self._forms.items():
            _text(key)
            _validate_node(self.character, node)
            parent = node.get('parent_id')
            if parent is not None and _text(parent) not in self._forms:
                raise ValueError(f'形态 {key} 的父节点不存在。')
            name = (parent, node['name'].strip().casefold())
            if name in names:
                raise ValueError(f'同级形态重名：{node["name"]}')
            names.add(name)
            self._children[parent].append(key)
        # Breadth first, including all roots. A component without a root contains a cycle.
        self._order = list(self._descendants(None))
        if len(self._order) != len(self._forms):
            raise ValueError('形态不能循环继承。')
        self._profiles = {}
        self._index_traits()
        form_wardrobe.validate(self._forms, self._order, self._ancestors)

    def _index_traits(self):
        owners = {}
        private = set()
        for key in self._order:
            node = self._forms[key]
            for trait in node.get('shared_traits', {}):
                if trait in owners and owners[trait] not in self._ancestors(key):
                    raise ValueError('共享特征编号不能在无关分支重复创建。')
                owners.setdefault(trait, key)
            for row in node.get('private_traits', []):
                if row['id'] in private:
                    raise ValueError('私有特征编号重复。')
                private.add(row['id'])
        if private.intersection(owners):
            raise ValueError('私有特征不能引用共享特征编号。')
        self._trait_ids = set(owners) | private

    def dump(self):
        return deepcopy(self._data)

    def _node(self, key):
        if _text(key) not in self._forms:
            raise ValueError(f'形态 {key} 不存在。')
        return self._forms[key]

    def children(self, key):
        """Only real nodes. A nonempty list for a node enables its virtual base view."""
        if key is not None:
            self._node(key)
        return tuple(self._children.get(key, ()))

    def _descendants(self, key):
        queue = deque(self._children.get(key, ()))
        while queue:
            current = queue.popleft()
            yield current
            queue.extend(self._children.get(current, ()))

    def _ancestors(self, key):
        while key is not None:
            yield key
            key = self._node(key).get('parent_id')

    def _profile(self, key):
        # Cache belongs to one snapshot only. Never pass private traits to the next node.
        self._node(key)
        pending = []
        for current in self._ancestors(key):
            if current in self._profiles:
                break
            pending.append(current)
        for current in reversed(pending):
            node = self._forms[current]
            parent = self._profiles.get(node.get('parent_id'), {})
            profile = {field: node.get(field, default if field == 'clothing_policy' else parent.get(field, default))
                       for field, default in POLICIES.items()}
            for section in SECTIONS:
                profile[section] = {**parent.get(section, {}), **{
                    k: dict(v, source=current) for k, v in node.get(section, {}).items()}}
            profile['private_traits'] = node.get('private_traits', [])
            self._profiles[current] = profile
        return self._profiles[key]

    def resolve(self, key):
        return deepcopy(self._profile(key))

    def wardrobe(self, key):
        self._node(key)
        return form_wardrobe.resolve(self._forms, list(self._ancestors(key)))

    def card(self, key):
        """Project onto planner.card_appearance's existing flat card format."""
        profile = self._profile(key)
        fields = {k: row['value'] for k, row in profile['fields'].items() if row['mode'] == 'set'}
        traits = [row['value'] for row in profile['shared_traits'].values() if row['mode'] == 'set']
        traits.extend(row['text'] for row in profile['private_traits'])
        return {'name': self._data['name'], 'tag': self._data.get('tag', ''), 'traits': traits,
                'body_form': fields.pop('body_form', ''), 'colors': fields,
                **{field: profile[field] for field in POLICIES},
                'wardrobe': self.wardrobe(key)['closet'],
                'original_clothes': deepcopy(self._forms[key].get('original_clothes', []))}

    def _updated(self, data):
        if data == self._data:
            return self
        data['revision'] = self.revision + 1
        return FormTree(data)

    def _insert(self, node, form_id):
        key = uuid4().hex if form_id is None else _text(form_id)
        if key in self._forms:
            raise ValueError('形态编号已存在。')
        data = self.dump()
        data['forms'][key] = node
        return self._updated(data)

    def add(self, name, *, parent=None, form_id=None):
        return self._insert({'name': name, 'parent_id': parent}, form_id)

    def rename(self, key, name):
        self._node(key)
        data = self.dump()
        data['forms'][key].update(name=_text(name).strip(), provisional=False)
        return self._updated(data)

    def copy_root(self, key, name, *, form_id=None):
        profile = self._profile(key)
        node = {'name': name, 'parent_id': None, **{field: profile[field] for field in POLICIES}}
        for section in SECTIONS:
            node[section] = {}
            for trait, row in profile[section].items():
                new = trait if section == 'fields' else uuid4().hex
                node[section][new] = {k: v for k, v in row.items() if k != 'source'}
        node['private_traits'] = [dict(row, id=uuid4().hex) for row in profile['private_traits']]
        node['wardrobe'] = form_wardrobe.copy_root(self.wardrobe(key)['closet'])
        return self._insert(node, form_id)

    def edit(self, key, section, trait, mode, value=None):
        """source edits the provider; set and na create local decisions; inherit clears one."""
        if section == 'private_traits':
            if mode not in ('set', 'source'):
                raise ValueError('私有特征不能继承或设为不适用。')
            self._node(key)
            data = self.dump()
            for row in data['forms'][key].get(section, []):
                if row['id'] == trait:
                    row['text'] = _text(value)
                    return self._updated(data)
            raise ValueError('当前节点没有该私有特征。')
        if section not in SECTIONS:
            raise ValueError('未知属性类别。')
        current = self._profile(key)[section].get(trait)
        if section == 'shared_traits' and not current:
            raise ValueError('请先添加共享特征。')
        data = self.dump()
        if mode == 'source':
            if not current or current['mode'] != 'set':
                raise ValueError('没有可编辑的来源值。')
            key = current['source']
            mode = 'set'
        local = data['forms'][key].setdefault(section, {})
        if mode == 'inherit':
            if trait not in local:
                return self
            if section == 'shared_traits':
                return self.remove_trait(key, trait)
            del local[trait]
        elif mode == 'set':
            local[trait] = _definition(value if value is not None else (current or {}).get('value'))
        elif mode == 'na':
            local[trait] = {'mode': 'na'}
        else:
            raise ValueError('未知继承状态。')
        return self._updated(data)

    def add_trait(self, key, text, *, private=False, trait_id=None):
        self._node(key)
        trait = uuid4().hex if trait_id is None else _text(trait_id)
        if trait in self._trait_ids:
            raise ValueError('特征编号重复。')
        data = self.dump()
        node = data['forms'][key]
        if private:
            node.setdefault('private_traits', []).append({'id': trait, 'text': _text(text)})
        else:
            node.setdefault('shared_traits', {})[trait] = _definition(text)
        return self._updated(data)

    def _remove_local(self, forms, key, trait):
        node = forms[key]
        local = node.get('shared_traits', {})
        if trait not in local:
            raise ValueError('请在特征来源处操作。')
        del local[trait]
        parent = node.get('parent_id')
        if parent and trait in self._profile(parent)['shared_traits']:
            return
        # Once the defining slot disappears, a surviving override starts its own branch.
        replacements = {}
        for child in self._descendants(key):
            entry = forms[child]
            replacement = replacements.get(entry['parent_id'])
            changes = entry.get('shared_traits', {})
            if trait in changes:
                if not replacement and changes[trait]['mode'] == 'na':
                    del changes[trait]
                else:
                    replacement = replacement or uuid4().hex
                    entry['shared_traits'] = _remap_traits(changes, {trait: replacement})
            replacements[child] = replacement

    def remove_trait(self, key, trait):
        self._node(key)
        data = self.dump()
        node = data['forms'][key]
        for i, row in enumerate(node.get('private_traits', [])):
            if row['id'] == trait:
                node['private_traits'].pop(i)
                return self._updated(data)
        self._remove_local(data['forms'], key, trait)
        return self._updated(data)

    def convert_trait(self, key, trait, *, private):
        self._node(key)
        data = self.dump()
        node = data['forms'][key]
        if private:
            row = node.get('shared_traits', {}).get(trait)
            if not row or row['mode'] != 'set':
                raise ValueError('只能转换本形态定义的可见特征。')
            self._remove_local(data['forms'], key, trait)
            parent = node.get('parent_id')
            if parent and trait in self._profile(parent)['shared_traits']:
                node['shared_traits'][trait] = {'mode': 'na'}
                trait = uuid4().hex
            node.setdefault('private_traits', []).append({'id': trait, 'text': row['value']})
        else:
            for i, row in enumerate(node.get('private_traits', [])):
                if row['id'] == trait:
                    node['private_traits'].pop(i)
                    node.setdefault('shared_traits', {})[trait] = _definition(row['text'])
                    break
            else:
                raise ValueError('私有特征不存在。')
        return self._updated(data)

    def impact(self, key, section, trait, scenes=()):
        profile = self._profile(key)
        if section == 'private_traits' and any(row['id'] == trait for row in profile[section]):
            provider, affected = key, [key]
        elif section in SECTIONS and trait in profile[section]:
            provider = profile[section][trait]['source']
            affected = [k for k in self._order
                        if self._profile(k)[section].get(trait, {}).get('source') == provider]
        else:
            raise ValueError('待查询的特征不存在。')
        members = set(affected)
        slots = [ref for ref, slot in self._slots(scenes) if self._slot_form(slot) in members]
        scene_ids = list(dict.fromkeys(scene for scene, _ in slots))
        rendered = {scene['scene_id'] for scene in scenes if any(
            candidate.get('status') == 'done' for candidate in scene.get('candidates', []))}
        return {'source': provider, 'forms': affected, 'slots': slots, 'scenes': scene_ids,
                'rendered': [s for s in scene_ids if s in rendered]}

    def _slots(self, scenes):
        seen = set()
        for scene in scenes:
            for slot in scene['slots']:
                ref = (_text(scene['scene_id']), _text(slot['slot_id']))
                if ref in seen:
                    raise ValueError('出镜位置重复。')
                seen.add(ref)
                if slot['character_id'] == self.character:
                    yield ref, slot

    def _slot_form(self, slot, *, manual=True):
        fields = ('replacement_form_id', 'simultaneous_form_id', 'analyzed_form_id', 'interval_form_id')
        if manual:
            fields = ('manual_form_id', *fields)
        key = next((slot[f] for f in fields if slot.get(f) is not None), self.default)
        self._node(key)
        return key

    def _appearance(self, key):
        profile = self._profile(key)
        return ({k: (v['mode'], v.get('value')) for k, v in profile['fields'].items()},
                [(v['mode'], v.get('value')) for v in profile['shared_traits'].values()],
                profile['private_traits'], [profile[field] for field in POLICIES])

    def _detach(self, key):
        source = self._node(key)
        parent = source.get('parent_id')
        children = self.children(key)
        siblings = [x for x in self.children(parent) if x != key]
        choices = children or siblings or ([parent] if parent else [])
        if not choices:
            raise ValueError('不能删除最后一个形态。')
        data = self.dump()
        forms = data['forms']
        del forms[key]
        data.setdefault('retired_form_ids', []).append(key)
        if self.default == key:
            data['default_form_id'] = choices[0]
        previous = self._profile(parent)['shared_traits'] if parent else {}
        introduced = source.get('shared_traits', {}).keys() - previous.keys()
        transfers = {}
        for child in children:
            node = forms[child]
            node['parent_id'] = parent
            for policy in POLICIES:
                if policy != 'clothing_policy' and policy in source:
                    node.setdefault(policy, source[policy])
            for section in SECTIONS:
                if source.get(section):
                    node[section] = {**source[section], **node.get(section, {})}
            branch = [child, *self._descendants(child)]
            mapping = {trait: uuid4().hex for trait in introduced}
            for current in branch:
                if mapping and 'shared_traits' in forms[current]:
                    changes = forms[current]['shared_traits']
                    forms[current]['shared_traits'] = _remap_traits(changes, mapping)
            resources = form_wardrobe.transfer(source, forms, branch, key)
            transfers[child] = {'traits': mapping, 'resources': resources, 'branch': branch}
        after = self._updated(data)
        for current in forms:
            if self._appearance(current) != after._appearance(current):
                raise ValueError(f'删除会改变保留形态 {current} 的外貌。')
        return after, choices[0] if len(choices) == 1 else None, transfers

    def preview_delete(self, key, scenes=(), *, assignments=None):
        """Assignments are keyed by (scene_id, slot_id). Hidden fallbacks count too."""
        after, default, transfers = self._detach(key)
        return DeletionPlan(self, after, key, scenes, assignments or {}, default, transfers)


def _remap_traits(changes, mapping):
    return {mapping.get(key, key): row for key, row in changes.items()}


class DeletionPlan:
    """Dry run. An incomplete or stale preview can never be applied."""
    def __init__(self, before, after, key, scenes, assignments, default, transfers):
        self._before = before
        self._after = after
        self._before_scenes = deepcopy(scenes)
        self._scenes = deepcopy(scenes)
        self.transfers = transfers
        self.default_target = default
        self.targets = {}
        pending = []
        self.invalid_looks = []
        maps = {k: info['resources'] for info in transfers.values() for k in info['branch']}
        closets = {}
        for ref, slot in before._slots(self._scenes):
            current = before._slot_form(slot)
            base = before._slot_form(slot, manual=False)
            if key in (current, base):
                target = assignments.get(ref, default)
                self.targets[ref] = target
                if target is None:
                    pending.append(ref)
                    continue
                after._node(target)
                if (before._profile(key)['subject_kind'] != after._profile(target)['subject_kind']
                        and ref not in assignments):
                    pending.append(ref)
                    continue
                if base == key:
                    slot['replacement_form_id'] = target
                if slot.get('manual_form_id') == key:
                    slot['manual_form_id'] = target
            resolved = after._slot_form(slot)
            after._slot_form(slot, manual=False)
            if (current == key or resolved in maps) and slot.get('look'):
                if resolved not in closets:
                    closets[resolved] = after.wardrobe(resolved)['closet']
                if not _update_look(slot['look'], closets[resolved], maps.get(resolved)):
                    self.invalid_looks.append(ref)
                    slot['invalidated_look'] = slot.pop('look')
        self._pending = tuple(pending)
        if set(assignments) - self.targets.keys():
            raise ValueError('不能替换不受此次删除影响的出镜位置。')

    @property
    def pending(self):
        return list(self._pending)

    def preview(self):
        return self._after.dump(), deepcopy(self._scenes)

    def apply(self, current, scenes=()):
        if (current.revision != self._before.revision or current._data != self._before._data
                or scenes != self._before_scenes):
            raise ValueError('形态树或出镜位置已更新，请重新预览。')
        if self._pending:
            raise ValueError('还有出镜位置未确认分配。')
        return self._after, deepcopy(self._scenes)


def _update_look(look, closet, mapping):
    """Retain a valid selection, or leave the original intact for the reassignment UI."""
    mapped = deepcopy(look)
    if mapping:
        if 'item_ids' in mapped:
            mapped['item_ids'] = [mapping['item'].get(i, i) for i in mapped['item_ids']]
        if 'outfit_id' in mapped:
            mapped['outfit_id'] = mapping['outfit'].get(mapped['outfit_id'], mapped['outfit_id'])
    if mapped.get('outfit_id') and mapped['outfit_id'] not in {o['id'] for o in closet['outfits']}:
        return False
    if not {i['id'] for i in closet['items']}.issuperset(mapped.get('item_ids', [])):
        return False
    look.update(mapped)
    return True
