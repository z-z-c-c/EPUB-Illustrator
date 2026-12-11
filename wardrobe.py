import random
import re
import unicodedata
import uuid

from providers import prompt_text


DEFAULT_GROUPS = (
    {'id': 'hairstyle', 'label': '发型', 'conflicts': [], 'description': '头发本身的造型，例如披发、马尾、辫子。'},
    {'id': 'hair_accessory', 'label': '发饰', 'conflicts': [],
     'description': '夹、绑或固定在发束上的小饰物，例如发卡、发夹、发绳、绑辫子的缎带。'},
    {'id': 'headwear', 'label': '头饰', 'conflicts': [],
     'description': '戴在头上、占用帽子位置的单品，例如帽子、头盔、王冠、花冠和戴在头上的花环。'},
    {'id': 'top', 'label': '上装', 'conflicts': ['one_piece'], 'description': '独立的上半身衣服，例如衬衫、夹克、上衣。'},
    {'id': 'bottom', 'label': '下装', 'conflicts': ['one_piece'], 'description': '独立的下半身衣服，例如裤子和半身裙。'},
    {'id': 'one_piece', 'label': '连身装', 'conflicts': ['top', 'bottom'],
     'description': '上身与下身连成一件的衣服，例如连衣裙、连体裤。'},
    {'id': 'socks', 'label': '袜子', 'conflicts': [], 'description': '袜类，例如短袜、长袜、丝袜、连裤袜。'},
    {'id': 'shoes', 'label': '鞋子', 'conflicts': [], 'description': '外穿鞋类，例如凉鞋、皮鞋、靴子。'},
)
DEFAULT_IDS = {group['id'] for group in DEFAULT_GROUPS}
CROWN = re.compile(r'花冠|王冠|皇冠|[头頭]冠|(?:戴在[头頭]上|[头頭]戴).*花[环環]'
                   r'|花[环環].*戴在[头頭]上|\b(?:(?:flower|floral)\s+crown|tiara|diadem)\b')
HAIR_CLIP = re.compile(r'发夹|发卡|髮夾|髮卡|发绳|發繩|髮繩|发簪|髮簪|\b(?:hair\s+(?:clips?|ties)|hairpins?|barrettes?)\b')


def group_name_key(label):
    return ' '.join(unicodedata.normalize('NFKC', label).casefold().split())


def groups(closet):
    return {row['id']: row for row in (*DEFAULT_GROUPS, *closet.get('groups', []))}


def empty_closet():
    return {'enabled': False, 'mode': 'ai_auto', 'required_groups': [], 'groups': [], 'items': [], 'outfits': []}


def normalize(closet):
    result = {**empty_closet(), **closet}
    if result.pop('require_each_group', False) and 'required_groups' not in closet:
        result['required_groups'] = sorted(groups(result))
    return result


def item_signature(item):
    return item['group'], ' '.join(item['prompt'].casefold().split())


def clean(value, originals):
    if (not isinstance(value, dict) or type(value.get('enabled')) is not bool
            or value.get('mode') not in ('ai', 'ai_outfit', 'ai_auto', 'random')):
        raise ValueError('衣柜开关或选择方式无效。')
    custom = value.get('groups')
    items = value.get('items')
    if not isinstance(custom, list) or len(custom) > 16 or not isinstance(items, list) or len(items) > 120:
        raise ValueError('每张角色卡最多支持 16 个自定义组和 120 个衣柜条目。')

    custom_groups = []
    group_ids = set(DEFAULT_IDS)
    labels = {group['label'].casefold() for group in DEFAULT_GROUPS}
    for row in custom:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not isinstance(row.get('label'), str):
            raise ValueError('自定义组格式无效。')
        group_id, label = row['id'], row['label'].strip()
        if not re.fullmatch(r'custom-[a-f\d]{32}', group_id) or group_id in group_ids:
            raise ValueError('自定义组编号无效或重复。')
        if not label or label.casefold() in labels:
            raise ValueError('组名不能为空或重复。')
        group_ids.add(group_id)
        labels.add(label.casefold())
        custom_groups.append({'id': group_id, 'label': label, 'conflicts': row.get('conflicts', [])})
    for row in custom_groups:
        conflicts = row['conflicts']
        if not isinstance(conflicts, list) or any(
            not isinstance(other, str) or other not in group_ids or other == row['id'] for other in conflicts
        ):
            raise ValueError(f'「{row["label"]}」的互斥组无效。')
        row['conflicts'] = sorted(set(conflicts))

    originals_by_id = {item['id']: item for item in originals}
    definitions = groups({'groups': custom_groups})
    entries = []
    ids = set()
    descriptions = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('衣柜条目格式无效。')
        item_id, group = item.get('id'), item.get('group')
        if not isinstance(item_id, str) or not re.fullmatch(r'[a-f\d]{32}', item_id) or item_id in ids:
            raise ValueError('衣柜条目编号无效或重复。')
        if not isinstance(group, str) or group not in group_ids:
            raise ValueError('衣柜条目引用了不存在的组。')
        prompt = item.get('prompt')
        if not isinstance(prompt, str) or not prompt.strip():
            label = definitions[group]['label']
            raise ValueError(f'「{label}」的服装描述不能为空。')
        prompt = prompt.strip()
        signature = item_signature({'group': group, 'prompt': prompt})
        if signature in descriptions:
            raise ValueError(f'同一组有重复条目「{prompt}」。')
        descriptions.add(signature)
        ids.add(item_id)
        entry = {'id': item_id, 'group': group, 'prompt': prompt, 'source': 'user'}
        original = originals_by_id.get(item_id)
        if original and original['prompt'] == prompt and (
            original['group'] == group or (
                original.get('group_label') and
                group_name_key(original['group_label']) == group_name_key(definitions[group]['label'])
            )
        ):
            entry.update(source='original', anchor=original['anchor'])
        entries.append(entry)
    if 'require_each_group' in value and type(value['require_each_group']) is not bool:
        raise ValueError('强制选衣开关无效。')
    legacy_required = list(group_ids) if value.get('require_each_group') else []
    required = value.get('required_groups', legacy_required)
    if not isinstance(required, list) or any(not isinstance(key, str) or key not in group_ids for key in required):
        raise ValueError('强制选择引用了未知服装组。')
    outfits = clean_outfits(value.get('outfits', []), {item['id']: item for item in entries}, definitions)
    if value['enabled'] and value['mode'] == 'ai_outfit' and not outfits:
        raise ValueError('「AI 选整套」至少需要一套服装。')
    return {'enabled': value['enabled'], 'mode': value['mode'], 'required_groups': sorted(set(required)),
            'groups': custom_groups, 'items': entries, 'outfits': outfits}


def clean_outfits(value, items, definitions):
    if not isinstance(value, list):
        raise ValueError('整套服装格式无效。')
    outfits = []
    ids = set()
    names = set()
    for row in value:
        if not isinstance(row, dict):
            raise ValueError('整套服装格式无效。')
        key, notes, item_ids = row.get('id'), row.get('notes', ''), row.get('item_ids')
        name = row.get('name')
        if not isinstance(name, str) or not name.strip():
            raise ValueError('请填写套装名称，或删除未完成的套装。')
        name = name.strip()
        if not isinstance(key, str) or not re.fullmatch(r'[a-f\d]{32}', key) or key in ids:
            raise ValueError('套装编号无效或重复。')
        if name.casefold() in names:
            raise ValueError(f'已有名为「{name}」的套装。')
        if not isinstance(notes, str):
            raise ValueError(f'「{name}」的适用场景须填写文字。')
        if not isinstance(item_ids, list) or not item_ids or any(
                not isinstance(item_id, str) or item_id not in items for item_id in item_ids):
            raise ValueError(f'「{name}」至少要有一件有效衣柜条目，请检查套装。')
        try:
            validate_set([items[item_id] for item_id in item_ids], definitions)
        except ValueError as error:
            raise ValueError(f'「{name}」{error}') from None
        ids.add(key)
        names.add(name.casefold())
        outfits.append({'id': key, 'name': name, 'notes': notes.strip(), 'item_ids': item_ids})
    return outfits


def outfit_looks(closet):
    items = {item['id']: item for item in closet['items']}
    return {row['id']: {'outfit_id': row['id'], 'outfit_name': row['name'],
                        'items': [items[item_id] for item_id in row['item_ids']]}
            for row in closet.get('outfits', [])}


def compatible(group, used, definitions):
    return group not in used and all(
        group not in definitions[other]['conflicts'] and other not in definitions[group]['conflicts']
        for other in used
    )


def available(closet):
    definitions = groups(closet)
    user_groups = {item['group'] for item in closet['items'] if item['source'] != 'original'}
    # Keep original items as a fallback for required groups that lack a user item.
    required_original_groups = set(normalize(closet)['required_groups']) - user_groups
    return [item for item in closet['items']
            if item['source'] != 'original' or item['group'] in required_original_groups
            or compatible(item['group'], user_groups, definitions)]


def validate_set(items, definitions):
    used = set()
    for item in items:
        group = item['group']
        if group not in definitions:
            raise ValueError('搭配包含已删除的组，请重新选择该条目。')
        if group in used:
            raise ValueError(f'「{definitions[group]["label"]}」最多选择一项。')
        for other in used:
            if not compatible(group, {other}, definitions):
                raise ValueError(f'「{definitions[group]["label"]}」与「{definitions[other]["label"]}」互斥。')
        used.add(group)


def inferred_group(group, prompt):
    if group == 'hair_accessory':
        name = group_name_key(prompt)
        if CROWN.search(name) and not HAIR_CLIP.search(name):
            return 'headwear'
    return group


def plot_group(item, definitions):
    group = item.get('group', '')
    if group not in definitions:
        label = group_name_key(item.get('group_label', ''))
        group = next((key for key, row in definitions.items() if group_name_key(row['label']) == label), '')
    return group if item.get('group_override') else inferred_group(group, item.get('prompt', ''))


def apply_plot_items(closet, items, plot, *, free_text=False, fill_required=False, replace_conflicts=True):
    definitions = groups(closet)
    mapped = {row['id']: plot_group(row, definitions) for row in plot if row['kind'] == 'worn'}
    locked = [row for row in plot if row.get('enabled', True) and mapped.get(row['id'])]
    locked_ids = {row['id'] for row in locked}
    worn, held, report = [], [], []
    for row in plot:
        group = mapped.get(row['id'], '')
        removed = []
        if not row.get('enabled', True):
            status = 'unverified' if row.get('unverified') else 'disabled'
        elif row['kind'] == 'held':
            held.append(row['prompt'])
            status = 'applied'
        elif row['kind'] == 'independent':
            worn.append(row['prompt'])
            status = 'applied'
        elif not group:
            status = 'unmapped'
        elif free_text:
            status = 'ungrouped_clothing'
        elif any(other['id'] != row['id'] and not compatible(group, {mapped[other['id']]}, definitions)
                 for other in locked):
            status = 'conflict'
        else:
            conflicts = [item for item in items if not compatible(item['group'], {group}, definitions)]
            different = [item['prompt'] for item in conflicts
                         if item['group'] != group or group_name_key(item['prompt']) != group_name_key(row['prompt'])]
            if different and not replace_conflicts:
                status = 'wardrobe_conflict'
            else:
                if replace_conflicts or not conflicts:
                    items = [item for item in items if item not in conflicts]
                    items.append({'id': row['id'], 'group': group, 'prompt': row['prompt'], 'source': 'plot'})
                removed = different
                status = 'applied'
        report.append({**row, 'resolved_group': group, 'status': status, 'removed': removed})

    if replace_conflicts and fill_required and any(row['id'] in locked_ids and row['status'] == 'applied' for row in report):
        required = set(normalize(closet)['required_groups'])
        reserved = {item['group'] for item in items if item.get('source') == 'plot' or item['group'] in required}
        additions = []
        for item in available(closet):
            group = item['group']
            if group in required and compatible(group, reserved, definitions):
                additions.append(item)
                reserved.add(group)
        if additions:
            added_groups = {item['group'] for item in additions}
            items = [item for item in items if compatible(item['group'], added_groups, definitions)] + additions
    validate_set(items, definitions)
    return items, worn, held, report


def fill_groups(choices, definitions, items=(), required=(), *, random_optional=False):
    chosen = {item['group']: item for item in items}
    options = {}
    for item in choices:
        if compatible(item['group'], chosen, definitions):
            options.setdefault(item['group'], []).append(item)
    order = list(options)
    random.shuffle(order)
    order.sort(key=lambda group: group not in required)
    for group in order:
        if not compatible(group, chosen, definitions):
            continue
        if not random_optional or group in required or random.choice((True, False)):
            chosen[group] = random.choice(options[group])
    return chosen


def random_look(closet, previous=None):
    mode = closet['mode']
    definitions = groups(closet)
    pieces = available(closet) if mode != 'ai_outfit' else []
    outfits = list(outfit_looks(closet).values()) if mode != 'ai' else []
    required = set(normalize(closet)['required_groups'])
    old_ids = {item['id'] for item in previous['items']} if previous else set()
    old_outfit = previous.get('outfit_id') if previous else None
    look = {'items': []}
    for _ in range(8 if previous else 1):
        if outfits and (not pieces or random.choice((True, False))):
            look = random.choice(outfits)
        else:
            chosen = fill_groups(pieces, definitions, required=required, random_optional=True)
            selected = [chosen[group] for group in definitions if group in chosen]
            look = {'items': selected or ([random.choice(pieces)] if pieces else [])}
        if look.get('outfit_id') != old_outfit or {item['id'] for item in look['items']} != old_ids:
            break
    return {'mode': 'random', **look}


def model_look(closet, selected, pieces, outfits):
    if isinstance(selected, str) and selected in outfits:
        return {'mode': 'ai', **outfits[selected]}
    if not pieces or not isinstance(selected, list) or any(
            not isinstance(key, str) or key not in pieces for key in selected
    ):
        raise ValueError('请选择允许的套装或衣柜条目。')
    items = [pieces[key] for key in selected]
    definitions = groups(closet)
    validate_set(items, definitions)
    required = set(normalize(closet)['required_groups'])
    if required:
        filled = fill_groups((item for item in pieces.values() if item['group'] in required), definitions,
                             (item for item in items if item['group'] in required))
        for item in items:
            if compatible(item['group'], filled, definitions):
                filled[item['group']] = item
        completed = [filled[group] for group in definitions if group in filled]
        if {item['id'] for item in completed} != {item['id'] for item in items}:
            return {'mode': 'ai_completed', 'items': completed}
    if not items:
        raise ValueError('请从可用衣柜中挑选适合本幕的搭配。')
    return {'mode': 'ai', 'items': items}


def manual_looks(scene, cards, changes):
    if not isinstance(changes, dict) or changes.keys() - set(scene['cast']):
        raise ValueError('搭配中包含未出场的角色。')
    looks = dict(scene.get('looks', {}))
    for key, requested in changes.items():
        closet = cards[key].get('wardrobe', empty_closet())
        if isinstance(requested, dict) and requested.keys() == {'outfit_id'}:
            outfit_id = requested['outfit_id']
            outfits = outfit_looks(closet) if closet['enabled'] else {}
            if not isinstance(outfit_id, str) or outfit_id not in outfits:
                raise ValueError('场景搭配包含不存在的套装。')
            looks[key] = {'mode': 'manual', **outfits[outfit_id]}
            continue
        if not isinstance(requested, list) or len(requested) > len(DEFAULT_GROUPS) + 16:
            raise ValueError('场景搭配格式无效。')
        definitions = groups(closet)
        base = looks.get(key, {}) if closet['enabled'] else looks.get(key, scene.get('clothing', {}).get(key, {}))
        known = {item['id']: item for item in base.get('items', [])}
        if closet['enabled']:
            known.update({item['id']: item for item in closet['items']})
        items = []
        for entry in requested:
            if isinstance(entry, dict) and set(entry) == {'id'} and isinstance(entry['id'], str) and entry['id'] in known:
                items.append(known[entry['id']])
            elif isinstance(entry, dict) and set(entry) == {'group', 'prompt'} and isinstance(entry['group'], str):
                items.append({'id': uuid.uuid4().hex, 'group': entry['group'],
                              'prompt': prompt_text(entry['prompt']), 'source': 'temporary'})
            else:
                raise ValueError('搭配包含未知条目，请刷新后重新选择。')
        validate_set(items, definitions)
        looks[key] = {'mode': 'manual', 'items': items}
    return looks


def original_items(rows, anchor):
    if not isinstance(rows, list):
        return []
    items = []
    for row in rows[:12]:
        if not isinstance(row, dict):
            continue
        group, prompt = row.get('group'), row.get('prompt')
        if not isinstance(group, str) or not isinstance(prompt, str) or not prompt.strip():
            continue
        item = {'id': uuid.uuid4().hex, 'prompt': prompt.strip()[:160].rstrip(),
                'source': 'original', 'anchor': anchor}
        if group == 'custom':
            label = row.get('group_label')
            if not isinstance(label, str) or not label.strip() or len(label.strip()) > 32:
                continue
            label = ' '.join(label.split())
            key = group_name_key(label)
            group = next((entry['id'] for entry in DEFAULT_GROUPS
                          if key in (entry['id'], group_name_key(entry['label']))), None)
            if group is None:
                group = 'custom-' + uuid.uuid5(uuid.NAMESPACE_OID, 'epub-illustrator:original-group:' + key).hex
                item['group_label'] = label
        group = inferred_group(group, item['prompt'])
        if (group in DEFAULT_IDS and group != 'hairstyle') or 'group_label' in item:
            items.append({**item, 'group': group})
    return items


def merge_originals(*lists):
    items = {}
    for rows in lists:
        for item in rows:
            items.setdefault(item_signature(item), item)
    return list(items.values())
