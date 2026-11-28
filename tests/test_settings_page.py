"""The settings page (src/admin.py): two-tone pagers and automatic paging
rules edited from the browser, applied at once and kept in settings.json."""
import os
import tempfile
import unittest

from src.admin import Admin
from src.audio.tones import SoundLibrary
from src.audio.two_tone import TwoTone
from src.dispatcher import Dispatcher
from src.events import AlertEvent
from src.paging.base import PageResult
from src.settings_store import SettingsStore
from src.web_ui import Services, create_app

DESTS = [{'id': 'p25-ops', 'name': 'P25 Ops', 'backend': 'p25', 'talkgroup': '1001'},
         {'id': 'fire-analog', 'name': 'Fire (analog)', 'backend': 'dvm_analog', 'talkgroup': '9001'}]
CONFIG_TWO_TONE = {'pagers': [{'id': 'patchy', 'name': 'Patchy', 'tones': [625.0, 1062.5]}]}
CONFIG_RULES = [
    {'name': 'Escalation', 'events': 'level_changed', 'match': {'min_level': 'warning', 'direction': 'escalation'},
     'destinations': ['p25-ops'], 'message': 'Alert level raised to {level_upper}.'},
    {'name': 'Storms', 'events': ['weather_alert_issued'], 'match': {'event_contains': ['severe thunderstorm']},
     'destinations': ['p25-ops'], 'sound': 'hi_lo'},
    {'name': 'Brigade', 'enabled': False, 'events': ['level_changed'], 'destinations': ['fire-analog'],
     'sound': 'patchy', 'message': ''},
]


class FakeBackend:
    def __init__(self):
        self.sent = []

    def send(self, destination, message, sound=None, voice=None, audio=None):
        self.sent.append((destination['id'], sound, message))
        return PageResult(True, 'sent', 'ok')


class SettingsPageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, 'settings.json')
        self.make()

    def tearDown(self):
        self.dispatcher.shutdown()
        self.tmp.cleanup()

    def make(self):
        self.store = SettingsStore(self.path, {})
        self.admin = Admin(self.store, CONFIG_TWO_TONE, CONFIG_RULES)
        self.sounds = SoundLibrary('', TwoTone(self.admin.two_tone_settings()))
        self.backend = FakeBackend()
        self.dispatcher = Dispatcher(self.admin.rules(), DESTS, {'p25': self.backend, 'dvm_analog': self.backend},
                                     sound_exists=self.sounds.exists)
        self.admin.sounds, self.admin.dispatcher = self.sounds, self.dispatcher

    def client(self, token=''):
        return create_app(services=Services(admin=self.admin), api_token=token).test_client()

    # -- signalling -----------------------------------------------------------------

    def test_pagers_saved_apply_at_once_and_persist(self):
        s = self.admin.signalling()
        self.assertEqual(s['pagers'], [{'id': 'patchy', 'name': 'Patchy', 'tones': ['625.0', '1062.5']}])
        self.assertFalse(s['saved'])
        out = self.admin.save_signalling({'pagers': [
            {'id': 'patchy', 'name': 'Patchy', 'tones': ['625.0', '1062.5']},
            {'id': 'station_1', 'name': 'Station 1', 'tones': ['111', '125']},
            {'id': 'all_call', 'name': 'All call', 'tones': ['6-1']},
            {'id': 'both', 'name': 'Both', 'stack': ['patchy', 'station_1']},
        ], 'timing': {'tone_a_ms': 1000, 'tone_b_ms': 3000, 'long_tone_ms': 8000, 'stack_gap_ms': 250}})
        self.assertTrue(out['saved'])
        self.assertEqual(self.sounds.two_tone.sequence('station_1'), [(349.0, 746.8)])   # in use straight away
        self.assertEqual(self.sounds.two_tone.timing['stack_gap_ms'], 250)
        self.assertTrue(self.sounds.exists('both'))
        self.dispatcher.shutdown()
        self.make()                                                                     # a restart
        self.assertEqual(sorted(self.sounds.two_tone.pagers), ['all_call', 'both', 'patchy', 'station_1'])
        self.admin.reset_signalling()
        self.assertEqual(list(self.sounds.two_tone.pagers), ['patchy'])
        self.assertFalse(self.admin.signalling()['saved'])

    def test_bad_pagers_are_refused_and_nothing_changes(self):
        for bad in ([{'id': 'a', 'tones': ['abc']}], [{'id': 'a', 'tones': []}],
                    [{'id': 'a', 'tones': ['111']}, {'id': 'a', 'tones': ['112']}],
                    [{'id': 'bad id!', 'tones': ['111']}], [{'id': 'a', 'stack': ['ghost']}]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.admin.save_signalling({'pagers': bad})
        self.assertEqual(list(self.sounds.two_tone.pagers), ['patchy'])

    def test_a_pager_a_rule_uses_cannot_be_removed(self):
        self.admin.save_routing({'rules': [{'name': 'Brigade', 'events': ['level_changed'],
                                            'destinations': ['fire-analog'], 'pagers': ['patchy'], 'message': ''}]})
        with self.assertRaises(ValueError) as e:
            self.admin.save_signalling({'pagers': []})
        self.assertIn('Brigade', str(e.exception))

    # -- routing rules ------------------------------------------------------------------

    def test_config_rules_shown_for_editing(self):
        r = self.admin.routing()
        esc, storms, brigade = r['rules']
        self.assertEqual(esc['events'], ['level_changed'])
        self.assertEqual(esc['conditions'], [{'field': 'level', 'op': 'at_least', 'values': ['warning']},
                                             {'field': 'direction', 'op': 'is', 'values': ['escalation']}])
        self.assertEqual(storms['conditions'], [{'field': 'event', 'op': 'contains', 'values': ['severe thunderstorm']}])
        self.assertEqual((storms['sound'], storms['pagers'], storms['message']), ('hi_lo', [], None))
        self.assertEqual((brigade['sound'], brigade['pagers'], brigade['message'], brigade['enabled']),
                         ('', ['patchy'], '', False))
        self.assertEqual([p['id'] for p in r['pagers']], ['patchy'])
        self.assertNotIn('patchy', [t['id'] for t in r['alert_tones']])
        self.assertEqual({e['id'] for e in r['events']},
                         {'level_changed', 'weather_alert_issued', 'weather_alert_updated',
                          'weather_alert_cleared', 'eoc_state_changed'})

    def test_round_trip_keeps_the_rules_the_same(self):
        def norm(rules):        # a single value and a one-item list match the same
            return [{**r, 'match': {k: v if isinstance(v, list) or k == 'min_level' else [v]
                                    for k, v in (r.get('match') or {}).items()}} for r in rules]
        before = norm(self.dispatcher.rules)
        self.admin.save_routing({'rules': self.admin.routing()['rules']})
        self.assertEqual(norm(self.dispatcher.rules), before)

    def test_saved_rules_page_straight_away(self):
        self.admin.save_routing({'rules': [{
            'name': 'LDMG stand up', 'events': ['eoc_state_changed'],
            'conditions': [{'field': 'state', 'op': 'is', 'values': ['stand up']}],
            'destinations': ['p25-ops', 'fire-analog'], 'pagers': ['patchy'],
            'message': 'LDMG is now {state_upper}.'}]})
        n = self.dispatcher.handle([AlertEvent('eoc_state_changed', {'state': 'lean forward', 'state_upper': 'LEAN FORWARD'}),
                                    AlertEvent('eoc_state_changed', {'state': 'stand up', 'state_upper': 'STAND UP'})])
        self.assertEqual(n, 2)
        self.dispatcher.shutdown()
        self.assertEqual(self.backend.sent, [('p25-ops', 'patchy', 'LDMG is now STAND UP.'),
                                             ('fire-analog', 'patchy', 'LDMG is now STAND UP.')])

    def test_bad_rules_are_refused(self):
        for bad, why in (({'name': '', 'events': ['level_changed'], 'destinations': ['p25-ops']}, 'name'),
                         ({'name': 'x', 'events': [], 'destinations': ['p25-ops']}, 'events'),
                         ({'name': 'x', 'events': ['level_changed'], 'destinations': []}, 'destinations'),
                         ({'name': 'x', 'events': ['level_changed'], 'destinations': ['nowhere']}, 'unknown destination'),
                         ({'name': 'x', 'events': ['level_changed'], 'destinations': ['p25-ops'], 'pagers': ['ghost']}, 'ghost'),
                         ({'name': 'x', 'events': ['level_changed'], 'destinations': ['p25-ops'], 'message': ''}, 'no sound')):
            with self.assertRaises(ValueError, msg=why) as e:
                self.admin.save_routing({'rules': [bad]})
            self.assertIn(why, str(e.exception))
        with self.assertRaises(ValueError):
            self.admin.save_routing({'rules': [{'name': 'a', 'events': ['level_changed'], 'destinations': ['p25-ops']}] * 2})
        self.assertEqual(len(self.dispatcher.rules), 2)          # unchanged (Brigade is disabled)

    def test_reset_goes_back_to_config(self):
        self.admin.save_routing({'rules': []})
        self.assertEqual(self.dispatcher.rules, [])
        self.admin.reset_routing()
        self.assertEqual([r['name'] for r in self.dispatcher.rules], ['Escalation', 'Storms'])

    def test_preview(self):
        self.assertEqual(self.admin.preview({'event': 'level_changed', 'message': 'Now {level_upper}. {reason}.'})['text'],
                         'Now WARNING. Severe Thunderstorm Warning (severe).')
        self.assertIn('Townsville', self.admin.preview({'event': 'weather_alert_issued', 'message': None})['text'])

    def test_api(self):
        c = self.client(token='tok')
        self.assertEqual(c.get('/settings').status_code, 200)
        self.assertEqual(c.get('/api/settings/routing').status_code, 200)
        self.assertEqual(c.post('/api/settings/routing', json={'rules': []}).status_code, 401)
        r = c.post('/api/settings/signalling', json={'pagers': [{'id': 'x', 'tones': ['nope']}]},
                   headers={'X-Api-Token': 'tok'})
        self.assertEqual(r.status_code, 400)
        self.assertIn('nope', r.get_json()['error'])
        r = c.post('/api/settings/routing', json={'rules': []}, headers={'X-Api-Token': 'tok'})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()['saved'])
        r = c.post('/api/settings/routing/preview', json={'event': 'eoc_state_changed', 'message': '{state_upper}'})
        self.assertEqual(r.get_json()['text'], 'LEAN FORWARD')


if __name__ == '__main__':
    unittest.main()
