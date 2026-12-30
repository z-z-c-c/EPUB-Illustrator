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
        if not isinstance(closet, dict) or type(closet.get('enabled_here', False)) is not bool:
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


def resolve(forms, path):
    """Read all ancestor resources, then apply only this node's filters."""
    result = wardrobe.empty_closet()
    owners = {kind: {} for kind in KINDS}
    enabled = []
    for key in reversed(path):
        local = forms[key].get('wardrobe', {})
        if local.get('enabled_here'):
            enabled.append(key)
        for setting in ('required_groups', 'mode'):
            if setting in local:
                result[setting] = deepcopy(local[setting])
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
    for item in result['items']:
        item.setdefault('source', 'original' if item.get('original_id') else 'user')
    available = {i['id'] for i in result['items']}
    result['outfits'] = [o for o in result['outfits']
                         if o['id'] not in blocked['outfit'] and available.issuperset(o['item_ids'])]
    return {'closet': result, 'owners': owners, 'enabled_by': enabled, 'unavailable_required': missing}


def _new_ids(closet):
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
    remap(result, _new_ids(result))
    for item in result['items']:
        item['source'] = 'user'
        for field in ('original_id', 'anchor', 'anchors'):
            item.pop(field, None)
    return result


def transfer(source, forms, branch, removed):
    """Give a direct child its own resources and rewrite references throughout its branch."""
    old = source.get('wardrobe', {})
    child = forms[branch[0]]
    mapping = _new_ids(old)
    if source.get('original_clothes'):
        child['original_clothes'] = deepcopy(source['original_clothes']) + child.get('original_clothes', [])
    if not old:
        return mapping
    local = child.setdefault('wardrobe', {})
    for collection in KINDS.values():
        if old.get(collection):
            local[collection] = deepcopy(old[collection]) + local.get(collection, [])
    if old.get('enabled_here'):
        local['enabled_here'] = True
    for field in ('mode', 'required_groups'):
        if field in old:
            local.setdefault(field, deepcopy(old[field]))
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
