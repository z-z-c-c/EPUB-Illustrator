"""Resource references for form snapshots. No import, model calls or project writes."""
from copy import deepcopy
from uuid import uuid4

import wardrobe


KINDS = {'group': 'groups', 'item': 'items', 'outfit': 'outfits'}


def import_originals(card):
    originals = deepcopy(card.get('original_clothes', []))
    if not isinstance(originals, list):
        raise ValueError('原作服装列表无效。')
    for row in originals:
        if not isinstance(row, dict):
            raise ValueError('原作服装格式无效。')
        row.setdefault('original_id', row.get('id'))
    return originals


def import_closet(card):
    if not isinstance(card.get('wardrobe', {}), dict):
        raise ValueError('旧衣柜格式无效。')
    raw = deepcopy(card.get('wardrobe', {}))
    for row in _rows(raw, 'groups'):
        _id(row.get('id'))
    result = wardrobe.normalize(raw)
    result['enabled_here'] = result.pop('enabled')
    return result


def _id(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('衣柜资源编号无效。')
    return value


def _ids(row, key):
    values = row.get(key, [])
    if not isinstance(values, list):
        raise ValueError(f'衣柜引用 {key} 必须是列表。')
    return [_id(x) for x in values]


def _rows(row, key):
    values = row.get(key, [])
    if not isinstance(values, list) or not all(isinstance(x, dict) for x in values):
        raise ValueError(f'衣柜条目 {key} 无效。')
    return values


def validate(forms, order, ancestors):
    owners = {kind: {} for kind in KINDS}
    for key in order:
        node = forms[key]
        originals = set()
        for row in _rows(node, 'original_clothes'):
            oid = _id(row.get('original_id'))
            if oid in originals:
                raise ValueError('节点内原作编号重复。')
            originals.add(oid)
        closet = node.get('wardrobe', {})
        if (not isinstance(closet, dict) or type(closet.get('enabled_here', False)) is not bool
                or type(closet.get('disabled_here', False)) is not bool
                or (closet.get('enabled_here') and closet.get('disabled_here'))):
            raise ValueError('形态衣柜格式错误。')
        if not closet:
            continue
        path = set(ancestors(key))
        for kind, collection in KINDS.items():
            for row in _rows(closet, collection):
                rid = _id(row.get('id'))
                if rid in owners[kind] or (kind == 'group' and rid in wardrobe.DEFAULT_IDS):
                    raise ValueError('同角色衣柜资源编号重复。')
                owners[kind][rid] = key

        def check(kind, rid):
            if kind == 'group' and rid in wardrobe.DEFAULT_IDS:
                return
            if kind not in owners or owners[kind].get(rid) not in path:
                raise ValueError(f'衣柜引用不存在或不在继承链中：{rid}')

        for group in closet.get('groups', []):
            for gid in _ids(group, 'conflicts'):
                check('group', gid)
                if gid == group['id']:
                    raise ValueError('互斥组不能引用自身。')
        for gid in _ids(closet, 'required_groups'):
            check('group', gid)
        for item in closet.get('items', []):
            check('group', _id(item.get('group')))
        for outfit in closet.get('outfits', []):
            members = _ids(outfit, 'item_ids')
            if not members or len(members) != len(set(members)):
                raise ValueError('套装为空或包含重复散件。')
            for rid in members:
                check('item', rid)
        for rule in _rows(closet, 'deny'):
            kind, rid = _id(rule.get('kind')), _id(rule.get('id'))
            if kind == 'source':
                if rid not in path or rid == key:
                    raise ValueError('只能否决祖先来源。')
            else:
                check('outfit' if kind == 'outfit_items' else kind, rid)


def enabled_sources(forms, path):
    """Only the current form can veto its activation. Ancestor vetoes do not propagate."""
    if forms[path[0]].get('wardrobe', {}).get('disabled_here'):
        return []
    return [key for key in reversed(path) if forms[key].get('wardrobe', {}).get('enabled_here')]


def resolve(forms, path):
    """Read all ancestor resources, then apply only this node's filters."""
    result = wardrobe.empty_closet()
    owners = {kind: {} for kind in KINDS}
    enabled = enabled_sources(forms, path)
    for key in reversed(path):
        local = forms[key].get('wardrobe', {})
        if key == path[0] and 'mode' in local:
            result['mode'] = local['mode']
        if 'required_groups' in local:
            result['required_groups'] = deepcopy(local['required_groups'])
        for kind, collection in KINDS.items():
            for row in local.get(collection, []):
                result[collection].append(deepcopy(row))
                owners[kind][row['id']] = key
    result['enabled'] = bool(enabled)
    blocked = {kind: set() for kind in KINDS}
    outfits = {o['id']: o for o in result['outfits']}
    for rule in forms[path[0]].get('wardrobe', {}).get('deny', []):
        kind, rid = rule['kind'], rule['id']
        if kind == 'source':
            for resource, table in owners.items():
                blocked[resource].update(i for i, owner in table.items() if owner == rid)
        elif kind == 'outfit_items':
            blocked['outfit'].add(rid)
            blocked['item'].update(outfits[rid]['item_ids'])
        else:
            blocked[kind].add(rid)
    result['groups'] = [g for g in result['groups'] if g['id'] not in blocked['group']]
    for group in result['groups']:
        if 'conflicts' in group:
            group['conflicts'] = [gid for gid in group['conflicts'] if gid not in blocked['group']]
    missing = [gid for gid in result['required_groups'] if gid in blocked['group']]
    result['required_groups'] = [gid for gid in result['required_groups'] if gid not in blocked['group']]
    result['items'] = [i for i in result['items']
                       if i['id'] not in blocked['item'] and i['group'] not in blocked['group']]
    signatures = {}
    for item in result['items']:
        item.setdefault('source', 'original' if item.get('original_id') else 'user')
        # Only disambiguate copies. Preserve the released single-card format.
        if item.get('prompt'):
            prior = signatures.setdefault(wardrobe.item_signature(item), item)
            if prior is not item:
                for row in (prior, item):
                    row['source_form'] = owners['item'][row['id']]
    available = {i['id'] for i in result['items']}
    result['outfits'] = [o for o in result['outfits']
                         if o['id'] not in blocked['outfit'] and available.issuperset(o['item_ids'])]
    settings = {'required_groups': next((k for k in path if 'required_groups' in forms[k].get('wardrobe', {})), None)}
    return {'closet': result, 'owners': owners, 'enabled_by': enabled, 'unavailable_required': missing,
            'settings': settings}


def new_ids(closet):
    return {kind: {r['id']: ('custom-' if kind == 'group' else '') + uuid4().hex
                   for r in closet.get(collection, [])} for kind, collection in KINDS.items()}


def remap(closet, mapping, removed=None):
    """Update definitions and nested references on a private transaction copy."""
    for kind, collection in KINDS.items():
        for row in closet.get(collection, []):
            row['id'] = mapping[kind].get(row['id'], row['id'])
    groups = mapping['group']
    for group in closet.get('groups', []):
        if 'conflicts' in group:
            group['conflicts'] = [groups.get(g, g) for g in group['conflicts']]
    if 'required_groups' in closet:
        closet['required_groups'] = [groups.get(g, g) for g in closet['required_groups']]
    for item in closet.get('items', []):
        item['group'] = groups.get(item['group'], item['group'])
    for outfit in closet.get('outfits', []):
        outfit['item_ids'] = [mapping['item'].get(i, i) for i in outfit['item_ids']]
    if 'deny' in closet:
        rules = []
        for rule in closet['deny']:
            kind, rid = rule['kind'], rule['id']
            if kind == 'source' and rid == removed:
                # The receiving child already owned unrelated resources.
                rules.extend({'kind': k, 'id': i} for k, ids in mapping.items() for i in ids.values())
            else:
                ids = mapping.get('outfit' if kind == 'outfit_items' else kind, {})
                rules.append(dict(rule, id=ids.get(rid, rid)))
        closet['deny'] = rules


def copy_root(closet):
    result = deepcopy(closet)
    result['enabled_here'] = result.pop('enabled')
    # Identical pieces from separate ancestors now share a single independent owner.
    kept = {}
    aliases = {}
    for item in result['items']:
        signature = wardrobe.item_signature(item)
        aliases[item['id']] = kept.setdefault(signature, item)['id']
    result['items'] = list(kept.values())
    for outfit in result['outfits']:
        outfit['item_ids'] = [aliases[i] for i in outfit['item_ids']]
    remap(result, new_ids(result))
    for item in result['items']:
        item['source'] = 'user'
        for field in ('original_id', 'anchor', 'anchors', 'source_form'):
            item.pop(field, None)
    return result


def transfer(source, forms, branch, removed):
    """Give a direct child its own resources and rewrite references throughout its branch."""
    old = source.get('wardrobe', {})
    child = forms[branch[0]]
    mapping = new_ids(old)
    if source.get('original_clothes'):
        child['original_clothes'] = deepcopy(source['original_clothes']) + child.get('original_clothes', [])
    if not old:
        for key in branch:
            remap(forms[key].get('wardrobe', {}), mapping, removed)
        return mapping
    local = child.setdefault('wardrobe', {})
    for collection in KINDS.values():
        if old.get(collection):
            local[collection] = deepcopy(old[collection]) + local.get(collection, [])
    if old.get('enabled_here'):
        # Pass a deleted source through locally disabled nodes to the next enabled level.
        disabled = set()
        for key in branch:
            if key != branch[0] and forms[key].get('parent_id') not in disabled:
                continue
            target = forms[key].setdefault('wardrobe', {})
            if target.get('disabled_here'):
                disabled.add(key)
            else:
                target['enabled_here'] = True
    if 'required_groups' in old:
        local.setdefault('required_groups', deepcopy(old['required_groups']))
    # Older wardrobes identified a restored item by matching the original's ID.
    for item in local.get('items', []):
        if item['id'] in mapping['item'] and item.get('source') == 'original':
            item.setdefault('original_id', item['id'])
    for key in branch:
        remap(forms[key].get('wardrobe', {}), mapping, removed)
        for row in forms[key].get('original_clothes', []):
            if row.get('group') in mapping['group']:
                row['group'] = mapping['group'][row['group']]
    return mapping


def path_to_root(forms, fid):
    path = []
    while fid is not None:
        path.append(fid)
        fid = forms[fid].get('parent_id')
    return path


def _rules(closet, kind, rid, deny):
    rule = {'kind': kind, 'id': rid}
    if deny:
        if rule not in closet.setdefault('deny', []):
            closet['deny'].append(rule)
    elif rule in closet.get('deny', []):
        closet['deny'].remove(rule)


def set_rule(forms, fid, kind, rid, deny):
    path = path_to_root(forms, fid)
    info = resolve(forms, path)
    if kind == 'source':
        if rid not in path[1:]:
            raise ValueError('只能否决祖先形态的衣柜。')
    else:
        resource = 'outfit' if kind == 'outfit_items' else kind
        owner = info['owners'].get(resource, {}).get(rid)
        if not owner or (owner == fid and deny):
            raise ValueError('只能否决继承的服装组、散件或套装。')
    _rules(forms[fid].setdefault('wardrobe', {}), kind, rid, deny)


def _delete(forms, removed):
    """Remove real dependencies across all branches. A local veto never calls this."""
    for node in forms.values():
        closet = node.get('wardrobe', {})
        removed['item'].update(i['id'] for i in closet.get('items', []) if i['group'] in removed['group'])
    for node in forms.values():
        closet = node.get('wardrobe', {})
        removed['outfit'].update(o['id'] for o in closet.get('outfits', [])
                                 if removed['item'].intersection(o['item_ids']))
    for node in forms.values():
        closet = node.get('wardrobe', {})
        for kind, collection in KINDS.items():
            if collection in closet:
                closet[collection] = [r for r in closet[collection] if r['id'] not in removed[kind]]
        for group in closet.get('groups', []):
            if 'conflicts' in group:
                group['conflicts'] = [g for g in group['conflicts'] if g not in removed['group']]
        if 'required_groups' in closet:
            closet['required_groups'] = [g for g in closet['required_groups'] if g not in removed['group']]
        if 'deny' in closet:
            closet['deny'] = [r for r in closet['deny'] if r['id'] not in removed.get(
                'outfit' if r['kind'] == 'outfit_items' else r['kind'], ())]


def remove(forms, fid, kind, rid):
    info = resolve(forms, path_to_root(forms, fid))
    if kind not in KINDS or rid not in info['owners'][kind]:
        raise ValueError('要删除的衣柜资源不存在。')
    removed = {k: set() for k in KINDS}
    removed[kind].add(rid)
    _delete(forms, removed)


def write_effective(forms, fid, value):
    """Split an edited effective closet back into its owners without materializing inheritance."""
    path = path_to_root(forms, fid)
    info = resolve(forms, path)
    old, owners = info['closet'], info['owners']
    if not isinstance(value, dict) or type(value.get('enabled')) is not bool:
        raise ValueError('衣柜开关无效。')
    # Drafts can temporarily have no complete outfit. Validate the final mode at save.
    submitted = deepcopy(value)
    for item in _rows(submitted, 'items'):
        item['source_form'] = owners['item'].get(item.get('id'), fid)
    clean = wardrobe.clean(dict(submitted, enabled=False), [])
    for item in clean['items']:
        item.pop('source_form', None)
    local = forms[fid].setdefault('wardrobe', {})
    if value['enabled'] != old['enabled'] and not local.get('disabled_here'):
        local['enabled_here'] = value['enabled']
    for setting in ('mode', 'required_groups'):
        if clean[setting] != old[setting]:
            local[setting] = clean[setting]
            if setting == 'required_groups':
                local[setting] = sorted(set(local[setting] + info['unavailable_required']))

    removed = {k: set() for k in KINDS}
    visible = {kind: {r['id'] for r in old[collection]} for kind, collection in KINDS.items()}
    # Store conflicts on the deeper group so ancestors never reference children.
    incoming = {g['id']: g for g in clean['groups']}
    levels = {k: i for i, k in enumerate(path)}
    # When a child edits an inherited outfit, its newly created pieces belong
    # to the outfit's owner. Never make a parent depend on an existing child item.
    destinations = {kind: dict(table) for kind, table in owners.items()}
    def require(kind, rid, owner):
        current = destinations[kind].get(rid, fid)
        if levels[current] < levels[owner]:
            if rid in owners[kind]:
                raise ValueError('来源套装不能引用后代自有的散件或服装组，请在本形态新建套装。')
            destinations[kind][rid] = owner

    for outfit in clean['outfits']:
        owner = owners['outfit'].get(outfit['id'], fid)
        for item in outfit['item_ids']:
            require('item', item, owner)
    for item in clean['items']:
        if item['group'] not in wardrobe.DEFAULT_IDS:
            require('group', item['group'], destinations['item'].get(item['id'], fid))
    for gid, group in incoming.items():
        for other in list(group['conflicts']):
            if other in incoming and levels[destinations['group'].get(other, fid)] < levels[destinations['group'].get(gid, fid)]:
                group['conflicts'].remove(other)
                if gid not in incoming[other]['conflicts']:
                    incoming[other]['conflicts'].append(gid)
    for kind, collection in KINDS.items():
        previous = {r['id']: r for r in old[collection]}
        rows = {r['id']: r for r in clean[collection]}
        removed[kind] = previous.keys() - rows.keys()
        for rid, row in rows.items():
            if rid not in previous:
                if rid in owners[kind]:
                    raise ValueError('隐藏的资源不能作为新条目覆盖。')
                target_id = destinations[kind].get(rid, fid)
                forms[target_id].setdefault('wardrobe', {}).setdefault(collection, []).append(row)
                continue
            owner = forms[owners[kind][rid]]['wardrobe']
            if kind == 'item' and all(row[k] == previous[rid][k] for k in ('group', 'prompt')):
                continue
            if row == previous[rid]:
                continue
            target = next(r for r in owner[collection] if r['id'] == rid)
            if kind == 'group':
                hidden = set(target.get('conflicts', [])) - visible['group'] - wardrobe.DEFAULT_IDS
                row['conflicts'] = sorted(hidden.union(row['conflicts']))
            # Keep original_id and evidence attached even when a user edits the description.
            if kind == 'item' and target.get('source') == 'original':
                target.setdefault('original_id', rid)
            target.update(row)
    if any(removed.values()):
        _delete(forms, removed)


def restore_originals(forms):
    """Repopulate only live owners. Never copy evidence into an unrelated branch."""
    used = {r['id'] for node in forms.values() for collection in ('items', 'groups')
            for r in node.get('wardrobe', {}).get(collection, [])}
    order = sorted((k for k in forms if forms[k].get('original_clothes')),
                   key=lambda k: len(path_to_root(forms, k)))
    for fid in order:
        path = path_to_root(forms, fid)
        if not enabled_sources(forms, path):
            continue
        local = forms[fid].setdefault('wardrobe', {})
        groups = {g['id']: g for g in wardrobe.DEFAULT_GROUPS}
        for owner in reversed(path):
            groups.update({g['id']: g for g in forms[owner].get('wardrobe', {}).get('groups', [])})
        names = {wardrobe.group_name_key(g['label']): gid for gid, g in groups.items()}
        items = local.setdefault('items', [])
        linked = {i.get('original_id', i['id']): i for i in items}
        signatures = {wardrobe.item_signature(i): i for i in items}
        created = set()
        pairs = []
        for original in forms[fid]['original_clothes']:
            oid = original['original_id']
            gid = original['group']
            item = linked.get(oid)
            if gid not in groups:
                label = original.get('group_label')
                if not label:
                    raise ValueError('原作服装缺少自定义组名。')
                key = wardrobe.group_name_key(label)
                gid = names.get(key)
                if not gid:
                    gid = original['group'] if original['group'] not in used else 'custom-' + uuid4().hex
                    group = dict(id=gid, label=label, conflicts=[])
                    local.setdefault('groups', []).append(group)
                    groups[gid] = group
                    names[key] = gid
                    created.add(gid)
                    used.add(gid)
            if gid in created:
                pairs.extend((gid, label) for label in original.get('group_conflicts', []))
            signature = wardrobe.item_signature(dict(group=gid, prompt=original['prompt']))
            if item is None:
                item = signatures.get(signature)
                if item is not None:
                    item.setdefault('original_id', oid)
                    continue
                rid = oid if oid not in used else uuid4().hex
                item = dict(id=rid, original_id=oid)
                items.append(item)
                used.add(rid)
            elif wardrobe.item_signature(item) == signature and item.get('source') == 'user':
                continue
            elif signatures.get(signature, item) is not item:
                # A hand-made duplicate should remain intact.
                continue
            elif 'prompt' in item:
                signatures.pop(wardrobe.item_signature(item), None)
            item.update(group=gid, prompt=original['prompt'], source='original', anchor=original['anchor'],
                        original_id=oid)
            signatures[signature] = item
            linked[oid] = item
        for gid, label in pairs:
            other = names.get(wardrobe.group_name_key(label), label if label in groups else None)
            if other and other != gid and other not in groups[gid]['conflicts']:
                groups[gid]['conflicts'].append(other)


def check_outfits(tree, forms, *, saving=False):
    for fid, node in forms.items():
        info = tree.wardrobe(fid)
        closet = info['closet']
        if saving and closet['enabled'] and closet['mode'] == 'ai_outfit' and not closet['outfits']:
            raise ValueError(f"「{node['name']}」没有可用套装，请解除否决、补齐套装或切换选衣方式。")
        definitions = wardrobe.groups(closet)
        for resources, label, kind in ((definitions.values(), 'label', '服装组'), (closet['outfits'], 'name', '套装')):
            names = set()
            for row in resources:
                name = wardrobe.group_name_key(row[label])
                if name in names:
                    raise ValueError(f"「{node['name']}」的{kind}重名，请先修改「{row[label]}」的名称。")
                names.add(name)
        for look in wardrobe.outfit_looks(closet).values():
            try:
                wardrobe.validate_set(look['items'], definitions)
            except ValueError as error:
                raise ValueError(f"「{node['name']}」的套装「{look['outfit_name']}」无效。{error}") from None


def edit(tree, op):
    data = tree.dump()
    forms, fid, action = data['forms'], op['id'], op['action']
    node = forms[fid]
    value = op.get('value')
    field = op.get('field')
    if action == 'wardrobe':
        write_effective(forms, fid, value)
    elif action == 'collect':
        restore_originals(forms)
    elif action == 'deny':
        if type(value) is not bool:
            raise ValueError('否决状态必须是布尔值。')
        set_rule(forms, fid, field, op['trait'], value)
    elif action == 'delete_resource':
        remove(forms, fid, field, op['trait'])
    elif action == 'clear_local':
        local = node.get('wardrobe', {})
        items = {item['id'] for item in local.get('items', [])}
        outfits = {outfit['id'] for outfit in local.get('outfits', [])}
        if items or outfits:
            _delete(forms, {'item': items, 'outfit': outfits, 'group': set()})
    elif action == 'closet_setting':
        if field == 'activation' or (field == 'enabled_here' and type(value) is bool):
            if field == 'enabled_here':
                value = 'on' if value else 'inherit'
            if value not in ('on', 'inherit', 'deny'):
                raise ValueError('衣柜开启方式无效。')
            local = node.setdefault('wardrobe', {})
            local['enabled_here'] = value == 'on'
            if value == 'deny':
                local['disabled_here'] = True
            else:
                local.pop('disabled_here', None)
        elif field == 'required_groups':
            if value == 'inherit':
                node.get('wardrobe', {}).pop(field, None)
            elif value == 'local':
                node.setdefault('wardrobe', {})[field] = tree.wardrobe(fid)['closet'][field]
            else:
                raise ValueError('选衣设置无效。')
        else:
            raise ValueError('未知的衣柜设置。')
    elif action == 'copy_closet':
        if value == fid:
            raise ValueError('请选择其他形态的衣柜。')
        source = tree.wardrobe(value)['closet']
        target = tree.wardrobe(fid)['closet']
        # A copy into an ancestor will also be visible on its donor branch.
        descendants = [n.get('wardrobe', {}) for k, n in forms.items()
                       if k != fid and fid in path_to_root(forms, k)]
        copied = wardrobe.copy_preview(source, target, [], shared=True, reserved=descendants)
        if copied['changed']:
            write_effective(forms, fid, copied['wardrobe'])
    else:
        raise ValueError('未知衣柜操作。')
    updated = tree._updated(data)
    check_outfits(updated, forms)
    return updated


def valid_look(look, closet):
    if not look:
        return True
    selected = look.get('item_ids', [])
    if look.get('outfit_id'):
        outfit = next((o for o in closet['outfits'] if o['id'] == look['outfit_id']), None)
        if not outfit or set(outfit['item_ids']) != set(selected):
            return False
    by_id = {i['id']: i for i in closet['items']}
    by_id.update({i['id']: i for i in look.get('items', []) if i.get('source') == 'temporary'})
    try:
        wardrobe.validate_set([by_id[i] for i in selected], wardrobe.groups(closet))
    except (KeyError, ValueError):
        return False
    return True
