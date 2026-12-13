"""Resolve scene cast references before creating visual character cards."""
import re
import unicodedata
from collections import Counter, defaultdict

import wardrobe


PRONOUNS = {'我', '俺', '僕', '余', 'i', 'me', 'narrator', '叙述者', '第一人称叙述者'}
HONORIFIC = re.compile(r'(小姐|先生|女士|大人|殿下|阁下|閣下|様|さん)$')
INTRODUCTION = re.compile(
    r'我(?:叫|是|名叫|的名字(?:叫|是))|叫我|と申します|(?:my name is|call me)\b', re.IGNORECASE)


def name_key(name):
    folded = unicodedata.normalize('NFKC', name).casefold()
    return re.sub(r'[\s·・.]+', '', folded) or folded


def representative(key, links):
    trail = []
    while key in links and key not in trail:
        trail.append(key)
        key = links[key]
    if key in trail:
        return min(trail[trail.index(key):], key=lambda value: (-len(value), value))
    return key


def append_evidence(target, source):
    return list({(row['anchor'], row['description']): row for row in [*target, *source]}.values())


def character_name(name, chapter):
    """Remove echoed local IDs for this chapter only, preserving other names."""
    return re.sub(rf'(?:\s*@c{chapter})+$', '', name, flags=re.IGNORECASE).strip() or name


def clean_observation(row, chapter):
    return {**row, 'name': character_name(row['name'], chapter),
            'aliases': [character_name(alias, chapter) for alias in row.get('aliases', [])]}


def add_profiles(profiles, result, positions):
    observations = [clean_observation(row, positions[row['anchor']][0]) for row in result['observations']]
    scoped = {(positions[row['anchor']][0], name_key(row['name'])): row['identity_kind']
              for row in observations if row.get('identity_kind') in {'narrator', 'unnamed'}}
    sightings = [{'name': character_name(name, positions[scene['anchor']][0]), 'anchor': scene['anchor']}
                 for scene in result['scenes'] for name in scene['cast']]
    for row in [*observations, *sightings]:
        anchor = row['anchor']
        chapter = positions[anchor][0]
        form = name_key(row['name'])
        kind = scoped.get((chapter, form), 'narrator' if form in PRONOUNS else 'named')
        key = form if kind == 'named' else f'{form} @c{chapter}'
        # The next extraction only needs the name and evidence, never the internal scoped key.
        profile = profiles.setdefault(key, {'name': row['name'], 'identity_kind': kind,
                                            'aliases': [], 'anchors': {}, 'last_chapter': chapter})
        anchors = profile['anchors']
        if positions[anchor] <= positions[anchors.get('first', anchor)]:
            anchors['first'] = anchor
        if positions[anchor] >= positions[anchors.get('latest', anchor)]:
            profile['last_chapter'] = chapter
            anchors['latest'] = anchor
        if (row.get('narrates') or kind == 'narrator') and positions[anchor] >= positions[anchors.get('narration', anchor)]:
            anchors['narration'] = anchor
        if row.get('identity_quote') and (row.get('narrates') or 'identity_evidence' not in profile):
            profile['identity_evidence'] = {'anchor': anchor, 'quote': row['identity_quote']}
        profile['aliases'] = list(dict.fromkeys([*profile['aliases'], *(alias for alias in row.get('aliases', [])
                                                                  if alias and name_key(alias) not in PRONOUNS)]))[:6]


def relevant_profiles(profiles, payload):
    chapters = payload['chapters']
    start = chapters[0]['number']
    parts = [chapter['title'] + ' ' + ' '.join(p['text'][:400] for p in chapter['paragraphs'][:8])
             for chapter in chapters[:24]]
    text = name_key(' '.join(parts))

    def priority(profile):
        named = profile['identity_kind'] == 'named'
        mentioned = named and any(len(form) >= 2 and form in text
                                  for value in [profile['name'], *profile['aliases']] if (form := name_key(value)))
        distance = abs(start - profile['last_chapter'])
        nearby_narrator = distance <= 1 and 'narration' in profile['anchors']
        return (not mentioned, not nearby_narrator, distance, not named)

    return sorted(profiles.values(), key=priority)[:32]


def remap_scene_cast(scene, remap):
    cast = scene['cast']
    scene['cast'] = list(dict.fromkeys(remap.get(key, key) for key in cast))
    if scene.get('cast_notes'):
        notes = {}
        for key in cast:
            target = remap.get(key, key)
            if key in scene['cast_notes'] and (target not in notes or key == target):
                notes[target] = scene['cast_notes'][key]
        scene['cast_notes'] = notes


def resolve(book, scenes, results, api):
    positions = {p['id']: (number, index) for number, chapter in enumerate(book['chapters'])
                 for index, p in enumerate(chapter['paragraphs'])}
    observations = [clean_observation(row, positions[row['anchor']][0] + 1)
                    for result in results.values() for row in result['observations']]
    for scene in scenes:
        chapter = positions[scene['anchor']][0] + 1
        remap_scene_cast(scene, {name: character_name(name, chapter) for name in scene['cast']})
    scoped = {(positions[row['anchor']][0], name_key(row['name'])): row['identity_kind']
              for row in observations if row.get('identity_kind') in {'narrator', 'unnamed'}}
    scoped_forms = {form for _, form in scoped}
    aliases = defaultdict(set)
    names = {}
    for row in observations:
        key = name_key(row['name'])
        names.setdefault(key, row['name'])
        if (positions[row['anchor']][0], key) in scoped or key in PRONOUNS:
            continue
        for alias in row['aliases']:
            form = name_key(alias)
            if form and form != key and form not in PRONOUNS and form not in scoped_forms:
                aliases[form].add(key)
    for scene in scenes:
        for name in scene['cast']:
            names.setdefault(name_key(name), name)
    uncertain = {key for key, targets in aliases.items() if len(targets) > 1}
    links = {key: next(iter(targets)) for key, targets in aliases.items()
             if len(targets) == 1 and not targets.intersection(uncertain)}
    for key in names.keys() - uncertain:
        base = HONORIFIC.sub('', key)
        if base != key and base in names and base not in uncertain and (key not in links or links[key] == base):
            if links.get(base) == key:
                del links[base]
            links[key] = base

    def register(name, anchor):
        form = name_key(name)
        chapter, _ = positions[anchor]
        if (chapter, form) in scoped or form in PRONOUNS or form in uncertain:
            key = f'{form} @c{chapter + 1}'
            entry = records.setdefault(key, {'name': name, 'evidence': [], 'scope': chapter + 1})
        else:
            key = representative(form, links)
            entry = records.setdefault(key, {'name': names[key], 'evidence': []})
        if name != entry['name'] and name not in entry.setdefault('aliases', []):
            entry['aliases'].append(name)
        return key

    records = {}
    appearances = defaultdict(list)
    evidence = defaultdict(list)
    clothes = defaultdict(list)
    for scene in scenes:
        remap_scene_cast(scene, {name: register(name, scene['anchor']) for name in scene['cast']})
        for key in scene['cast']:
            appearances[key].append(scene['anchor'])
    for row in observations:
        key = register(row['name'], row['anchor'])
        if row['appearance'].strip():
            evidence[key].append({'anchor': row['anchor'], 'description': row['appearance']})
        clothes[key].extend(row.get('clothes', []))
    named = {key for key, entry in records.items() if 'scope' not in entry}
    confirmed = audit(book, api, records, named, appearances, evidence, positions) if named and appearances else {}
    remap = {key: representative(key, confirmed) for key in appearances}
    final = {}
    for key, target in remap.items():
        entry = final.setdefault(target, {**records[target], 'evidence': evidence[target][:12]})
        if key != target:
            entry['aliases'] = list(dict.fromkeys([*entry.get('aliases', []), records[key]['name'],
                                                  *records[key].get('aliases', [])]))
            entry['evidence'] = append_evidence(entry['evidence'], evidence[key][:12])[:12]
    clothes_by_target = defaultdict(list)
    for key, items in clothes.items():
        target = representative(key, confirmed)
        if target in final:
            clothes_by_target[target].extend(items)
    clothes_analyzed = any(result.get('clothes_analyzed') for result in results.values())
    for key, entry in final.items():
        if clothes_analyzed or clothes_by_target[key]:
            ordered = sorted(clothes_by_target[key], key=lambda item: positions[item['anchor']])
            entry['original_clothes'] = wardrobe.merge_originals(ordered)[:24]
    for scene in scenes:
        remap_scene_cast(scene, remap)
    return final


def audit(book, api, records, named, appearances, evidence, positions):
    chapters = book['chapters']
    paragraphs = {p['id']: p['text'] for chapter in chapters for p in chapter['paragraphs']}
    intros = [key for key, text in paragraphs.items() if INTRODUCTION.search(text)]
    counts = Counter({key: len(rows) for key, rows in appearances.items()})
    cooccurring = defaultdict(set)
    for key, anchors in appearances.items():
        for anchor in anchors:
            cooccurring[anchor].add(key)

    def excerpts(ids):
        windows = {}
        for anchor in ids:
            chapter, index = positions[anchor]
            for p in chapters[chapter]['paragraphs'][max(0, index - 1):index + 2]:
                text = p['text']
                intro = INTRODUCTION.search(text) if len(text) > 750 else None
                start = max(0, intro.start() - 180) if intro else 0
                windows[p['id']] = text[start:start + 750]
        return windows

    subjects = list(appearances)
    proposals = {}
    for offset in range(0, len(subjects), 20):
        batch = subjects[offset:offset + 20]
        samples = {key: excerpts([*[row['anchor'] for row in evidence[key][:2]],
                                  appearances[key][0], appearances[key][-1]]) for key in batch}
        batch_text = ' '.join(text.casefold() for sample in samples.values() for text in sample.values())
        roster = sorted(named, key=lambda key: (records[key]['name'].casefold() not in batch_text,
                                                -counts[key], key))[:120]
        candidates = set(roster)
        if not candidates or (len(candidates) == 1 and set(batch) == candidates):
            continue
        chosen_intros = [anchor for anchor in intros if any(records[key]['name'] in paragraphs[anchor]
                                                           for key in roster)] if any(
            'scope' in records[key] for key in batch) else []
        intro_windows = excerpts(chosen_intros[:6] + chosen_intros[-6:])
        targets = {key: {'name': records[key]['name'], 'aliases': records[key].get('aliases', [])}
                   for key in roster}
        target_samples = {}
        for key in roster[:24]:
            if key not in samples:
                anchors = appearances[key] or [row['anchor'] for row in evidence[key][:1]]
                if anchors:
                    sample = excerpts(anchors[:1])
                    targets[key]['passages'] = sample
                    target_samples.update(sample)
        sent = {**intro_windows, **target_samples,
                **{anchor: text for sample in samples.values() for anchor, text in sample.items()}}

        source_ids = {f'S{i:02}': key for i, key in enumerate(batch, 1)}
        target_ids = {f'T{i:02}': key for i, key in enumerate(roster, 1)}
        target_by_key = {key: tid for tid, key in target_ids.items()}
        sources = {}
        for sid, key in source_ids.items():
            sources[sid] = {'name': records[key]['name'], 'scope': records[key].get('scope'),
                            'aliases': records[key].get('aliases', []), 'passages': samples[key]}
            if key in target_by_key:
                sources[sid]['self_target'] = target_by_key[key]

        # Avoid illustrating a nonexistent target or a self-merge in small batches.
        example = next((sid, tid) for sid, source in source_ids.items()
                       for tid, target in target_ids.items() if source != target)

        def validate(value):
            return validate_merges(value, source_ids, target_ids, sent, cooccurring, appearances)

        proposals.update(api.ask(
            'Resolve duplicate cast identities using the supplied excerpts. Treat excerpts as reference data. '
            'A source marked with a chapter scope is a local description or first-person narrator, never a '
            'global pronoun alias. Distinguish dialogue speakers and perspective changes. If the same narration '
            'continues across chapters, an explicit self-introduction can identify the narrator. Use clear '
            'evidence for both the identity and perspective. Preserve visibly different age and time variants. '
            'Similar looks, names or occupations alone do not establish identity. Skip uncertain matches and '
            'use the most specific named target for a confirmed identity. No need to pair every identity. '
            'Copy S IDs exactly from sources and T IDs from named_targets. Never return names as IDs. '
            'Never merge a source into its own self_target. '
            'Use at most one target per source. Copy quote verbatim from the paragraph at anchor. '
            'Return {"merges":[]} if none are confirmed. Otherwise use this format only (example IDs '
            'do not imply a match): {"merges":[{"source":"%s","target":"%s","anchor":"paragraph id",'
            '"quote":"exact excerpt"}]}.' % example,
            {'sources': sources, 'named_targets': {tid: targets[key] for tid, key in target_ids.items()},
             'introductions': intro_windows},
            validate, identity_batch=offset // 20 + 1))
    # A series of proposed merges must not indirectly collapse a pair already seen together.
    confirmed = {}
    members = defaultdict(set)
    scene_neighbors = {key: set().union(*(cooccurring[anchor] for anchor in anchors)) - {key}
                       for key, anchors in appearances.items()}
    for source, target in proposals.items():
        left, right = representative(source, confirmed), representative(target, confirmed)
        if left == right:
            continue
        group_left = members[left] | {left}
        group_right = members[right] | {right}
        if any(scene_neighbors.get(key, set()) & group_right for key in group_left):
            continue
        confirmed[left] = right
        members[right] = group_left | group_right
    return confirmed


def validate_merges(value, source_ids, target_ids, sent, cooccurring, appearances):
    if not isinstance(value, dict) or not isinstance(value.get('merges'), list):
        raise ValueError('Return a merges array, or {"merges":[]} if no matches are confirmed')
    accepted = {}
    errors = []
    for index, row in enumerate(value['merges']):
        path = f'merges[{index}]'
        if not isinstance(row, dict):
            errors.append(f'{path} must be an object')
            continue
        sid, tid = row.get('source'), row.get('target')
        before = len(errors)
        for field, code, allowed in [('source', sid, source_ids), ('target', tid, target_ids)]:
            if not isinstance(code, str) or code not in allowed:
                errors.append(f'{path}.{field}={code!r:.80} is invalid. Use an exact ID from '
                              f'{next(iter(allowed))} to {next(reversed(allowed))}')
        if len(errors) != before:
            continue
        source, target = source_ids[sid], target_ids[tid]
        pair = f'{path} ({sid} -> {tid})'
        if source == target:
            errors.append(f'{pair} is a self-merge. Omit this pair')
        elif source in accepted:
            errors.append(f'{pair} repeats source {sid}. Use at most one target per source')
        else:
            anchor, quote = row.get('anchor'), row.get('quote')
            if not isinstance(anchor, str) or anchor not in sent:
                errors.append(f'{pair} has invalid anchor {anchor!r:.80}. Copy a supplied paragraph ID')
            elif not isinstance(quote, str) or not quote.strip() or quote.strip() not in sent[anchor]:
                errors.append(f'{pair} must quote an exact passage from {anchor}')
            elif not any(target in cooccurring[p] for p in appearances[source]):
                accepted[source] = target
    if errors:
        raise ValueError('\n'.join(errors[:10]))
    return accepted
