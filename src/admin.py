"""The settings page: two-tone signalling and the automatic paging rules
(what Forewarned's changes page, where, and how), edited from the browser.

Saved changes go in data/settings.json and replace the two_tone: and
alert_routing.rules sections of config.yaml from then on (as the dispatch
tile editor does), and take effect at once - no restart. "Reset" goes back
to config.yaml.
"""
import copy
import logging
import threading
from typing import Any, Dict, List, Optional

from src.audio.two_tone import DEFAULTS as TIMING_DEFAULTS
from src.audio.two_tone import CAP_CODES, GROUPS, TwoTone, TwoToneError
from src.dispatcher import DEFAULT_MESSAGES, render_message
from src.events import EVENT_TYPES, LEVEL_RANK

logger = logging.getLogger(__name__)

MAX_PAGERS = 200
MAX_RULES = 100

EVENTS = {
    'level_changed': {
        'label': "Forewarned's alert level changed",
        'fields': ['level', 'level_upper', 'previous_level', 'direction', 'reason'],
        'sample': {'level': 'warning', 'level_upper': 'WARNING', 'previous_level': 'watch',
                   'direction': 'escalation', 'reason': 'Severe Thunderstorm Warning (severe)'},
    },
    'weather_alert_issued': {
        'label': 'BOM warning issued',
        'fields': ['event', 'event_short', 'headline', 'areas', 'severity', 'urgency', 'onset', 'expires',
                   'description', 'level'],
        'sample': {'event': 'Severe Thunderstorm Warning', 'event_short': 'Severe Thunderstorm Warning',
                   'headline': 'Severe Thunderstorm Warning for damaging winds and large hail',
                   'areas': 'Townsville, Herbert and Lower Burdekin', 'severity': 'Severe', 'urgency': 'Immediate',
                   'onset': '3:00 pm', 'expires': '6:00 pm', 'level': 'warning'},
    },
    'weather_alert_updated': {'label': 'BOM warning updated', 'fields': None, 'sample': None},
    'weather_alert_cleared': {'label': 'BOM warning cancelled or expired', 'fields': None, 'sample': None},
    'eoc_state_changed': {
        'label': 'LDMG (EOC) status changed',
        'fields': ['state', 'state_upper', 'previous_state', 'site', 'level'],
        'sample': {'state': 'lean forward', 'state_upper': 'LEAN FORWARD', 'previous_state': 'alert',
                   'site': 'Townsville LDMG', 'level': 'watch'},
    },
}
for _t in ('weather_alert_updated', 'weather_alert_cleared'):
    EVENTS[_t]['fields'] = EVENTS['weather_alert_issued']['fields']
    EVENTS[_t]['sample'] = EVENTS['weather_alert_issued']['sample']
assert set(EVENTS) == set(EVENT_TYPES)

EOC_STATES = ['alert', 'lean forward', 'stand up', 'stand down', 'inactive']


class Admin:
    def __init__(self, store, config_two_tone: Dict, config_rules: List[Dict], sounds=None,
                 dispatcher=None, pager=None, live=None):
        self.store = store
        self.config_two_tone = copy.deepcopy(config_two_tone or {})
        self.config_rules = copy.deepcopy(config_rules or [])
        self.sounds = sounds
        self.dispatcher = dispatcher
        self.pager = pager
        self.live = live
        self._lock = threading.Lock()

    # -- what is in force ---------------------------------------------------------

    def two_tone_settings(self) -> Dict:
        saved = self.store.get('two_tone') if self.store else {}
        return saved if saved.get('saved') else self.config_two_tone

    def rules(self) -> List[Dict]:
        saved = self.store.get('alert_routing') if self.store else {}
        return saved['rules'] if saved.get('saved') else self.config_rules

    # -- signalling -----------------------------------------------------------------

    def signalling(self) -> Dict[str, Any]:
        tt = self.two_tone_settings()
        pagers = []
        for p in tt.get('pagers') or []:
            row = {'id': p.get('id', ''), 'name': p.get('name', '')}
            if p.get('stack'):
                row['stack'] = list(p['stack'])
            else:
                row['tones'] = [str(t) for t in p.get('tones') or []]
            pagers.append(row)
        return {
            'pagers': pagers,
            'timing': {k: tt.get(k, v) for k, v in TIMING_DEFAULTS.items()},
            'saved': bool(self.store and self.store.get('two_tone').get('saved')),
            'groups': {str(g): list(t) for g, t in GROUPS.items()},     # for showing what "1-1" or "111" is
            'codes': dict(CAP_CODES),
        }

    def save_signalling(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Validate, apply and keep a new set of two-tone pagers. Raises ValueError."""
        if self.store is None or self.sounds is None:
            raise ValueError('settings storage is not available')
        pagers = data.get('pagers')
        if not isinstance(pagers, list) or len(pagers) > MAX_PAGERS:
            raise ValueError(f'pagers must be a list (at most {MAX_PAGERS})')
        clean = []
        for n, p in enumerate(pagers, 1):
            if not isinstance(p, dict):
                raise ValueError(f'pager {n}: bad entry')
            row = {'id': str(p.get('id') or '').strip(), 'name': ' '.join(str(p.get('name') or '').split())[:60]}
            if p.get('stack'):
                row['stack'] = [str(x) for x in p['stack']]
            else:
                row['tones'] = [_tone_value(t) for t in (p.get('tones') or []) if str(t).strip()]
            clean.append(row)
        timing = data.get('timing') or {}
        settings = {'pagers': clean, **{k: timing.get(k, v) for k, v in TIMING_DEFAULTS.items()}}
        try:
            new = TwoTone(settings)
        except TwoToneError as e:
            raise ValueError(str(e)) from e
        with self._lock:
            # rules that page a pager about to disappear would stop working
            self._check_rules_still_valid(new)
            self._apply_two_tone(new)
            self.store.clear('two_tone')
            self.store.update('two_tone', {**settings, 'saved': True})
        logger.info(f'Two-tone pagers saved from the settings page: {len(new.pagers)}')
        return self.signalling()

    def reset_signalling(self) -> Dict[str, Any]:
        with self._lock:
            new = TwoTone(self.config_two_tone)
            self._check_rules_still_valid(new)
            self._apply_two_tone(new)
            self.store.clear('two_tone')
        return self.signalling()

    def _check_rules_still_valid(self, new: TwoTone) -> None:
        for r in self.rules():
            sound = r.get('sound')
            if not sound or r.get('enabled', True) is False:
                continue
            if self.sounds.two_tone.exists(sound) and not new.exists(sound):
                raise ValueError(f"routing rule '{r.get('name')}' sends '{sound}' - change that rule first")

    def _apply_two_tone(self, new: TwoTone) -> None:
        old = self.sounds.two_tone
        self.sounds.two_tone = new
        if self.live is not None:
            self.live.clear_cache()
        changed = [pid for pid in new.pagers if pid not in old.pagers or new.sequence(pid) != old.sequence(pid)]
        if self.dispatcher is not None:
            self.dispatcher.set_rules(self.rules())
        if changed and self.pager is not None:
            threading.Thread(target=self.pager.prepare_sounds, args=(changed, self.live),
                             name='two-tone-prepare', daemon=True).start()

    # -- automatic paging rules ---------------------------------------------------

    def routing(self) -> Dict[str, Any]:
        sounds = self.sounds.list() if self.sounds else []
        return {
            'rules': [_rule_for_editor(r, self.sounds) for r in self.rules()],
            'saved': bool(self.store and self.store.get('alert_routing').get('saved')),
            'events': [{'id': t, 'label': EVENTS[t]['label'], 'fields': EVENTS[t]['fields'],
                        'default_message': DEFAULT_MESSAGES[t]} for t in EVENT_TYPES],
            'levels': list(LEVEL_RANK),
            'eoc_states': EOC_STATES,
            'destinations': [{'id': d['id'], 'name': d.get('name') or d['id'], 'backend': d.get('backend', 'mock')}
                             for d in (self.dispatcher.destinations.values() if self.dispatcher else [])],
            'alert_tones': [{'id': s['id'], 'label': s['label']} for s in sounds if s.get('source') != 'two-tone'],
            'pagers': [{'id': s['id'], 'name': s.get('name', s['id'])} for s in sounds if s.get('source') == 'two-tone'],
        }

    def save_routing(self, data: Dict[str, Any]) -> Dict[str, Any]:
        if self.store is None or self.dispatcher is None:
            raise ValueError('settings storage is not available')
        rules = data.get('rules')
        if not isinstance(rules, list) or len(rules) > MAX_RULES:
            raise ValueError(f'rules must be a list (at most {MAX_RULES})')
        clean, names = [], set()
        for i, r in enumerate(rules):
            rule = self.dispatcher.check_rule(_rule_from_editor(r, i, self.sounds), i)
            if rule['name'] in names:
                raise ValueError(f"two rules are called '{rule['name']}'")
            names.add(rule['name'])
            clean.append(rule)
        with self._lock:
            self.dispatcher.set_rules(clean)
            self.store.clear('alert_routing')
            self.store.update('alert_routing', {'rules': clean, 'saved': True})
        logger.info(f'Routing rules saved from the settings page: {len(clean)}')
        return self.routing()

    def reset_routing(self) -> Dict[str, Any]:
        with self._lock:
            self.dispatcher.set_rules(self.config_rules)
            self.store.clear('alert_routing')
        return self.routing()

    def preview(self, data: Dict[str, Any]) -> Dict[str, str]:
        """The message an editor rule would send, filled from sample data."""
        event = data.get('event')
        if event not in EVENTS:
            raise ValueError('unknown event type')
        template = data.get('message')
        if template is None or template == '':
            template = DEFAULT_MESSAGES[event]
        return {'text': render_message(str(template)[:2000], EVENTS[event]['sample'])}


def _tone_value(t):
    """Tones from the browser arrive as text: keep codes as text, Hz as numbers."""
    s = str(t).strip()
    try:
        return float(s) if '.' in s or len(s) != 3 else s
    except ValueError:
        return s


def _rule_for_editor(rule: Dict, sounds=None) -> Dict:
    """A rule as the editor shows it: conditions as rows, and its sound split
    into an alert tone or QCII (two-tone) targets."""
    conditions = []
    for key, value in (rule.get('match') or {}).items():
        values = value if isinstance(value, list) else [value]
        if key == 'min_level':
            conditions.append({'field': 'level', 'op': 'at_least', 'values': [str(values[0])]})
        elif key.endswith('_contains'):
            conditions.append({'field': key[:-len('_contains')], 'op': 'contains', 'values': [str(v) for v in values]})
        else:
            conditions.append({'field': key, 'op': 'is', 'values': [str(v) for v in values]})
    on = rule.get('events', rule.get('on', rule.get(True, [])))
    sound = rule.get('sound') or ''
    pagers: List[str] = []
    two = getattr(sounds, 'two_tone', None)
    if sound and two is not None:
        rest = sound[len('two_tone:'):] if sound.startswith('two_tone:') else sound
        ids = rest.split('+')
        if all(i in two.pagers for i in ids):
            pagers, sound = ids, ''
    return {
        'name': rule.get('name', ''),
        'enabled': rule.get('enabled', True) is not False,
        'events': on if isinstance(on, list) else [on],
        'conditions': conditions,
        'destinations': list(rule.get('destinations') or []),
        'sound': sound,
        'pagers': pagers,
        'message': rule.get('message'),          # None = the default for the event; '' = sound only
    }


def _rule_from_editor(r: Dict, i: int, sounds) -> Dict:
    if not isinstance(r, dict):
        raise ValueError(f'rule {i + 1}: bad entry')
    name = ' '.join(str(r.get('name') or '').split())[:80]
    if not name:
        raise ValueError(f'rule {i + 1}: give it a name')
    match: Dict[str, Any] = {}
    for c in r.get('conditions') or []:
        field = str(c.get('field') or '').strip()
        values = [str(v).strip() for v in (c.get('values') or []) if str(v).strip()]
        if not field or not values:
            continue
        if c.get('op') == 'at_least':
            if values[0].lower() not in LEVEL_RANK:
                raise ValueError(f"'{name}': unknown level '{values[0]}'")
            match['min_level'] = values[0].lower()
        elif c.get('op') == 'contains':
            match[f'{field}_contains'] = values
        else:
            match[field] = values
    pagers = r.get('pagers') or []
    sound = r.get('sound') or None
    if pagers:
        two = getattr(sounds, 'two_tone', None)
        if two is None:
            raise ValueError('two-tone paging is not available')
        try:
            sound = two.stack_name(list(pagers))
        except TwoToneError as e:
            raise ValueError(f"'{name}': {e}") from e
    rule = {'name': name, 'events': list(r.get('events') or []), 'destinations': list(r.get('destinations') or [])}
    if r.get('enabled', True) is False:
        rule['enabled'] = False
    if match:
        rule['match'] = match
    if sound:
        rule['sound'] = sound
    message = r.get('message')
    if message is not None:
        rule['message'] = str(message)[:2000]
    return rule
