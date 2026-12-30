"""Replay evidence-backed form changes in reading order, independently of image selection."""
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, replace


def name_key(name):
    folded = unicodedata.normalize('NFKC', name).casefold()
    return re.sub(r'[\s·・.]+', '', folded) or folded


ACTIONS = {'set_base', 'enter', 'replace', 'exit', 'reset', 'confirm', 'scene_only',
           'flashback', 'resume', 'check'}
NEEDS_FORM = {'set_base', 'enter', 'replace', 'confirm', 'scene_only', 'flashback'}
BREAK_CUE = re.compile(
    r'次日|翌日|隔天|第二天|[数几多一二三四五六七八九十\d]+[天日月年]后|战斗结束|战后|恢复常态|'
    r'解除.{0,8}(?:变身|化身|龙化|形态)|收起.{0,5}(?:双翼|翅膀|银翼)|恢复.{0,4}(?:原貌|人身|人形)|'
    r'变回|變回|化回|退去.{0,5}形态|revert(?:ed|s)? to|'
    r'\b(?:next (?:day|morning)|(?:days?|months?|years?) later|after the battle|returned to normal)\b', re.I)


@dataclass(frozen=True)
class State:
    base: dict | None = None
    stack: tuple = ()
    suspended: 'State | None' = None
    check: dict | None = None
    changed: str = ''

    @property
    def current(self):
        return self.stack[-1] if self.stack else self.base

    def advance(self, event):
        """An exit names the layer being removed, never the form to restore."""
        action, anchor = event['action'], event['anchor']
        form = name_key(event.get('form', ''))
        stack = self.stack
        check = event if event.get('inferred') else None
        if action == 'review':
            # Apply in reading order, after concurrent reviews. A correction to an active
            # layer must leave the underlying age/body available for a later exit.
            if any(row and name_key(row['form']) == form for row in (self.base, *stack)):
                action = 'confirm'
            elif event.get('temporary'):
                action = 'enter'
            else:
                action = 'replace' if stack else 'set_base'
        if action == 'scene_only':
            return self
        if action == 'flashback':
            return State(event, suspended=self, changed=anchor, check=check)
        if action == 'resume':
            if self.suspended is None:
                return replace(self, check=event)
            return replace(self.suspended, changed=anchor, check=check or self.suspended.check)
        if action == 'check':
            return replace(self, check=event)
        if action == 'observe':
            # A description alone does not prove a change to a different form.
            if self.current and name_key(self.current['form']) != form:
                return replace(self, check=event)
            action = 'confirm'
        if action == 'set_base':
            return State(event, suspended=self.suspended, changed=anchor, check=check)
        if action == 'confirm':
            for index in range(len(stack) - 1, -1, -1):
                if name_key(stack[index]['form']) == form:
                    confirmed = {**stack[index], **event, 'inferred': bool(event.get('inferred'))}
                    if 'source_anchor' not in event:
                        confirmed.pop('source_anchor', None)
                    return replace(self, stack=(*stack[:index], confirmed), changed=anchor, check=check)
            if not stack or (self.base and name_key(self.base['form']) == form):
                return State(event, suspended=self.suspended, changed=anchor, check=check)
            # Unknown relationship to this stack. Never invent a permanent baseline.
            return replace(self, check=event)
        if action in ('enter', 'replace'):
            if stack and (action == 'replace' or name_key(stack[-1]['form']) == form):
                stack = stack[:-1]
            layer = {**event, 'entered_at': anchor}
            if action == 'replace' and not self.stack:
                layer['unverified_replace'] = True
            stack = (*stack, layer)
        elif action == 'exit':
            if 'review_start' in event and (not stack or stack[-1]['entered_at'] != event['review_start']):
                return self  # A later explicit change superseded this particular reviewed interval.
            if not stack or (form and form != name_key(stack[-1]['form'])):
                return replace(self, check=event)
            stack = stack[:-1]
        elif action == 'reset':
            stack = ()
        return replace(self, stack=stack, check=check, changed=anchor)

    def context(self):
        current = self.current
        info = {'base_form': self.base['form'] if self.base else None,
                'temporary_forms': [{k: row[k] for k in ('form', 'entered_at', 'duration_hint') if k in row}
                                    for row in self.stack],
                'last_confirmed_at': self.changed}
        if current:
            info.update(name=current['form'], anchor=current['anchor'], quote=current['quote'],
                        at_boundary=not self.check)
        if self.check:
            info['needs_check'] = self.check['anchor']
        elif self.stack and self.stack[0].get('unverified_replace'):
            info['at_boundary'] = False
            info['needs_check'] = self.stack[0]['entered_at']
        if self.suspended:
            info['return_to'] = self.suspended.current['form'] if self.suspended.current else None
        return info


STALE_BASE_CHAPTERS = 5


def transition_cases(scenes, events, positions):
    """Find suspect changes before binding scenes. Combine both warnings for the same change."""
    appearances = defaultdict(list)
    for scene in sorted(scenes, key=lambda row: positions[row['anchor']]):
        for key in scene['cast']:
            appearances[key].append(scene['anchor'])
    histories = defaultdict(list)
    for key, event in events:
        if key in appearances:
            histories[key].append(event)

    cases = []
    for key, rows in histories.items():
        state = State()
        # A flashback has a separate base and independent provisional changes.
        suspended = []
        pending = None
        for event in sorted(rows, key=lambda row: positions[row['anchor']]):
            action = event['action']
            before = state
            state = state.advance(event)
            if action == 'flashback':
                suspended.append(pending)
                pending = None
                continue
            if action == 'resume' and suspended:
                pending = suspended.pop()
                continue
            if action == 'scene_only':
                continue
            if not before.stack and state.stack:
                pending = dict(key=key, base=before.base, change=event, history=[], reasons=[])
                if action == 'replace':
                    pending['reasons'].append('replace_without_temporary_form')
                    cases.append(pending)
            elif pending:
                pending['history'].append(event)
                if not state.stack:
                    if before.base and action in ('exit', 'reset'):
                        pending['return'] = event
                        start = positions[pending['change']['anchor']][0]
                        if positions[event['anchor']][0] - start >= STALE_BASE_CHAPTERS:
                            if not pending['reasons']:
                                cases.append(pending)
                            pending['reasons'].append('return_to_long_absent_base')
                    pending = None

    for case in cases:
        ids = appearances[case['key']]
        for field in ('change', 'return'):
            if field in case:
                pos = positions[case[field]['anchor']]
                index = bisect_left(ids, pos, key=positions.__getitem__)
                if index >= len(ids):
                    continue
                if (field == 'change' and 'return' in case
                        and positions[ids[index]] >= positions[case['return']['anchor']]):
                    continue
                case[field + '_scene'] = ids[index]
    return cases


def snapshots(scenes, events, positions):
    """Each slot gets its own immutable state. A one-shot override never changes the next slot."""
    schedule = defaultdict(list)
    for key, event in events:
        schedule[key].append((positions[event['anchor']], event.get('offset', 0), 0, event))
    for scene in scenes:
        for key in scene['cast']:
            if key in schedule:
                schedule[key].append((positions[scene['anchor']], scene.get('offset', 0), 1, scene))

    result = {}
    for key, rows in schedule.items():
        state = State()
        override = None
        for _, _, is_scene, row in sorted(rows, key=lambda item: item[:3]):
            anchor = row['anchor']
            if not is_scene:
                if row['action'] == 'scene_only':
                    override = row
                else:
                    state = state.advance(row)
            elif override and override['anchor'] == anchor:
                result[key, anchor] = State(override, changed=anchor)
            elif state.current:
                result[key, anchor] = state
    return result


def review_points(scenes, states, positions, batch_ids, paragraphs):
    """Soft checks only. Time passing alone cannot pop a transformation."""
    if not states:
        return {}, {}
    last, points, transitions = {}, {}, {}
    breaks = [(positions[pid], pid) for pid, text in paragraphs.items() if BREAK_CUE.search(text)] if any(
        state.stack for state in states.values()) else []
    previous = {}
    for scene in sorted(scenes, key=lambda row: positions[row['anchor']]):
        anchor = scene['anchor']
        chapter = positions[anchor][0]
        for key in scene['cast']:
            state = states.get((key, anchor))
            if not state:
                continue
            if state.check:
                marker = (state.changed, state.check['anchor'])
            else:
                marker = (state.changed, None)
            if key not in last or last[key][0] != marker:
                last[key] = (marker, positions[state.changed][0], set(), batch_ids.get(state.changed), True)
            _, since, blocks, batch, first = last[key]
            block = scene.get('time_block')
            if block:
                blocks.add(block)
            reason = None
            if state.stack:
                first_pos = max(positions[state.changed], previous.get(key, positions[state.changed]))
                left = bisect_right(breaks, first_pos, key=lambda row: row[0])
                right = bisect_right(breaks, positions[anchor], key=lambda row: row[0])
                if left < right:
                    transitions[key, anchor] = [pid for _, pid in breaks[max(left, right - 3):right]]
            previous[key] = positions[anchor]
            if first and state.check:
                reason = 'uncertain change'
            elif state.stack and anchor != state.changed:
                if (key, anchor) in transitions or BREAK_CUE.search(scene.get('summary', '')):
                    reason = 'possible return to normal'
                elif batch is not None and batch_ids.get(anchor, batch) != batch:
                    reason = 'transformation carried across batches'
                elif chapter - since >= 5 or len(blocks) >= 3:
                    reason = 'long unconfirmed transformation'
            if reason:
                points[key, anchor] = reason
                since, blocks = chapter, set()
            last[key] = (marker, since, blocks, batch_ids.get(anchor, batch), False)
    return points, transitions
