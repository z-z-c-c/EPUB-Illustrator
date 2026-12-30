"""Resolve appearance inheritance. Wardrobes and clothing policy always belong to the leaf."""
import uuid


def resolve(group, version):
    chain = []
    seen = set()
    while version is not None:
        if version in seen or version not in group['forms']:
            raise ValueError('形态只能继承同组的其他形态，且不能循环继承。')
        seen.add(version)
        change = group['forms'][version]
        chain.append(change)
        version = change.get('parent')
    profile = dict(group['shared'])
    for change in reversed(chain):
        if 'body_form' in change:
            profile['body_form'] = change['body_form']
        profile['colors'] = {**profile['colors'], **change.get('colors', {})}
        hidden = set(change.get('hidden_traits', ()))
        traits = [row for row in profile['traits'] if row['id'] not in hidden]
        ids = change.get('trait_ids', ())
        for i, text in enumerate(change.get('traits', ())):
            traits.append({'id': ids[i] if i < len(ids) else None, 'text': text})
        profile['traits'] = traits
    return profile


def differences(base, appearance, *, ids=None):
    """Encode a full profile relative to its parent, preserving IDs referenced by descendants."""
    change = {}
    if appearance['body_form'] != base['body_form']:
        change['body_form'] = appearance['body_form']
    colors = {key: value for key, value in appearance['colors'].items() if value != base['colors'].get(key)}
    if colors:
        change['colors'] = colors
    hidden = [row['id'] for row in base['traits'] if row['text'] not in appearance['traits']]
    if hidden:
        change['hidden_traits'] = hidden
    shared = {row['text'] for row in base['traits']}
    extra = [text for text in dict.fromkeys(appearance['traits']) if text not in shared]
    if extra:
        change['traits'] = extra
        change['trait_ids'] = [(ids or {}).get(text) or uuid.uuid4().hex for text in extra]
    return change


def flatten_children(group, source):
    """Detach direct children before removing their parent. Keep their visible appearance."""
    for version, change in group['forms'].items():
        if change.get('parent') != source:
            continue
        profile = resolve(group, version)
        ids = {row['text']: row['id'] for row in profile['traits']}
        profile['traits'] = list(ids)
        group['forms'][version] = {
            **{k: change[k] for k in ('wardrobe', 'clothing_policy') if k in change},
            **differences(group['shared'], profile, ids=ids)}
