"""Manual override of Forewarned's level through Home Assistant
(src/home_assistant.py) and its API endpoint."""
import unittest

from src.home_assistant import LEVELS, HAClient, HAError, HAOverride, candidates
from src.web_ui import Services, create_app


class FakeResponse:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class FakeHA:
    """Stands in for requests.Session against Home Assistant's REST API."""

    def __init__(self, entities, token='good'):
        self.states = dict(entities)          # entity_id -> 'on' / 'off'
        self.token = token
        self.calls = []

    def _auth(self, headers):
        return (headers or {}).get('Authorization') == f'Bearer {self.token}'

    def get(self, url, headers=None, timeout=None):
        if not self._auth(headers):
            return FakeResponse(401)
        entity = url.rsplit('/api/states/', 1)[1]
        if entity not in self.states:
            return FakeResponse(404, {'message': 'Entity not found.'})
        return FakeResponse(200, {'entity_id': entity, 'state': self.states[entity]})

    def post(self, url, json=None, headers=None, timeout=None):
        if not self._auth(headers):
            return FakeResponse(401)
        domain, service = url.rsplit('/api/services/', 1)[1].split('/')
        entity = json['entity_id']
        self.calls.append((service, entity))
        if entity not in self.states or not entity.startswith(domain + '.'):
            return FakeResponse(400)
        self.states[entity] = 'on' if service == 'turn_on' else 'off'
        return FakeResponse(200, [])


def mqtt_switches(on=()):
    return {f'switch.forewarned_manual_{lvl}': 'on' if lvl in on else 'off' for lvl in LEVELS}


def helpers(on=()):
    return {f'input_boolean.forewarned_manual_{lvl}': 'on' if lvl in on else 'off' for lvl in LEVELS}


def override(ha, settings=None, token='good'):
    seen = []
    ov = HAOverride(settings or {}, client=HAClient('http://ha:8123', token, session=ha), on_status=seen.append)
    return ov, seen


class HAOverrideTests(unittest.TestCase):
    def test_prefers_the_mqtt_switches_when_both_exist(self):
        ha = FakeHA({**mqtt_switches(), **helpers()})
        ov, _ = override(ha)
        st = ov.refresh()
        self.assertTrue(st['available'])
        self.assertEqual(st['entities']['warning'], 'switch.forewarned_manual_warning')

    def test_falls_back_to_helpers(self):
        ov, _ = override(FakeHA(helpers(on=('watch',))))
        st = ov.refresh()
        self.assertEqual(st['entities']['watch'], 'input_boolean.forewarned_manual_watch')
        self.assertEqual(st['level'], 'watch')

    def test_configured_entity_wins(self):
        ha = FakeHA({**mqtt_switches(), 'input_boolean.my_drill': 'off'})
        ov, _ = override(ha, {'entities': {'emergency': 'input_boolean.my_drill'}})
        self.assertEqual(ov.refresh()['entities']['emergency'], 'input_boolean.my_drill')
        self.assertEqual(candidates('watch', 'x.y')[0], 'x.y')

    def test_highest_level_on_is_the_override(self):
        ov, seen = override(FakeHA(mqtt_switches(on=('advisory', 'warning'))))
        st = ov.refresh()
        self.assertEqual(st['active'], ['advisory', 'warning'])
        self.assertEqual(st['level'], 'warning')
        self.assertEqual(seen[-1]['level'], 'warning')

    def test_set_level_turns_the_new_one_on_before_the_old_one_off(self):
        ha = FakeHA(mqtt_switches(on=('emergency',)))
        ov, _ = override(ha)
        st = ov.set_level('watch')
        self.assertEqual(st['level'], 'watch')
        self.assertEqual(st['active'], ['watch'])
        self.assertEqual(ha.calls[0], ('turn_on', 'switch.forewarned_manual_watch'))
        self.assertIn(('turn_off', 'switch.forewarned_manual_emergency'), ha.calls)

    def test_clear_turns_everything_off(self):
        ha = FakeHA(helpers(on=('advisory', 'warning')))
        ov, _ = override(ha)
        for none in (None, 'none', ''):
            self.assertIsNone(ov.set_level(none)['level'])
        self.assertTrue(all(v == 'off' for v in ha.states.values()))
        self.assertFalse(any(s == 'turn_on' for s, _ in ha.calls))

    def test_bad_level_and_missing_entity(self):
        ha = FakeHA({k: v for k, v in mqtt_switches().items() if 'emergency' not in k})
        ov, _ = override(ha)
        with self.assertRaises(ValueError):
            ov.set_level('apocalypse')
        st = ov.refresh()
        self.assertEqual(st['missing'], ['emergency'])
        with self.assertRaises(HAError):
            ov.set_level('emergency')
        self.assertEqual(ha.calls, [])

    def test_bad_token_is_reported_not_raised_by_refresh(self):
        ov, _ = override(FakeHA(mqtt_switches()), token='wrong')
        st = ov.refresh()
        self.assertFalse(st['available'])
        self.assertIn('refused the token', st['error'])
        with self.assertRaises(HAError):
            ov.set_level('watch')


class OverrideApiTests(unittest.TestCase):
    def client(self, ov=None, api_token=''):
        return create_app(services=Services(override=ov), api_token=api_token).test_client()

    def test_sets_and_clears(self):
        ha = FakeHA(mqtt_switches())
        ov, _ = override(ha)
        c = self.client(ov)
        r = c.post('/api/override', json={'level': 'warning'})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()['level'], 'warning')
        self.assertEqual(ha.states['switch.forewarned_manual_warning'], 'on')
        r = c.post('/api/override', json={'level': 'none'})
        self.assertIsNone(r.get_json()['level'])

    def test_errors(self):
        self.assertEqual(self.client().post('/api/override', json={'level': 'watch'}).status_code, 503)
        ov, _ = override(FakeHA(mqtt_switches()))
        self.assertEqual(self.client(ov).post('/api/override', json={'level': 'nope'}).status_code, 400)
        bad, _ = override(FakeHA(mqtt_switches()), token='wrong')
        self.assertEqual(self.client(bad).post('/api/override', json={'level': 'watch'}).status_code, 502)

    def test_needs_the_api_token_when_set(self):
        ov, _ = override(FakeHA(mqtt_switches()))
        c = self.client(ov, api_token='s3cret')
        self.assertEqual(c.post('/api/override', json={'level': 'watch'}).status_code, 401)
        r = c.post('/api/override', json={'level': 'watch'}, headers={'X-Api-Token': 's3cret'})
        self.assertEqual(r.status_code, 200)


if __name__ == '__main__':
    unittest.main()
