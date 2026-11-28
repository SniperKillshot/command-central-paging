"""Manual override of Forewarned's alert level, through Home Assistant.

Forewarned takes a manual override from four on/off entities in Home
Assistant, one per level; the highest one that is on wins (see Forewarned's
MANUAL_SWITCHES.md). Which entities they are depends on how Forewarned runs:

    MQTT on   switch.forewarned_manual_<level>          (Forewarned creates them;
                                                         a toggle applies at once)
    MQTT off  input_boolean.forewarned_manual_<level>   (helpers made by hand;
                                                         applied on Forewarned's
                                                         next periodic check)

HAOverride finds whichever exist, polls their state, and sets an override by
turning one on and the rest off, through Home Assistant's REST API:

    GET  /api/states/<entity_id>                   header Authorization: Bearer <token>
    POST /api/services/<domain>/turn_on|turn_off   {"entity_id": "<entity_id>"}
"""
import logging
import threading
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

LEVELS = ('advisory', 'watch', 'warning', 'emergency')     # lowest to highest
TIMEOUT = 5
POLL_SECONDS = 5
RESOLVE_RETRY_SECONDS = 60


class HAError(Exception):
    pass


def candidates(level: str, configured: Optional[str] = None) -> List[str]:
    """Entity IDs to try for a level: the configured one first, then the MQTT
    switch (the one Forewarned acts on at once), then the helper."""
    out = [configured] if configured else []
    for e in (f'switch.forewarned_manual_{level}', f'input_boolean.forewarned_manual_{level}'):
        if e not in out:
            out.append(e)
    return out


class HAClient:
    """Minimal client for Home Assistant's REST API."""

    def __init__(self, base_url: str, token: str, session: Optional[requests.Session] = None,
                 timeout: float = TIMEOUT):
        self.base_url = base_url.rstrip('/')
        self.token = token
        self.session = session or requests.Session()
        self.timeout = timeout

    def _headers(self) -> Dict[str, str]:
        return {'Authorization': f'Bearer {self.token}', 'Content-Type': 'application/json'}

    def _check(self, r: requests.Response, what: str) -> None:
        if r.status_code == 401:
            raise HAError('Home Assistant refused the token (home_assistant.token)')
        if r.status_code >= 400:
            raise HAError(f'{what}: HTTP {r.status_code}')

    def state(self, entity_id: str) -> Optional[str]:
        """The entity's state ('on', 'off', ...), or None if it doesn't exist."""
        try:
            r = self.session.get(f'{self.base_url}/api/states/{entity_id}', headers=self._headers(),
                                 timeout=self.timeout)
        except requests.RequestException as e:
            raise HAError(f'Home Assistant unreachable at {self.base_url}: {e}') from e
        if r.status_code == 404:
            return None
        self._check(r, f'reading {entity_id}')
        return str((r.json() or {}).get('state'))

    def turn(self, entity_id: str, on: bool) -> None:
        domain = entity_id.split('.', 1)[0]
        service = 'turn_on' if on else 'turn_off'
        try:
            r = self.session.post(f'{self.base_url}/api/services/{domain}/{service}',
                                  json={'entity_id': entity_id}, headers=self._headers(), timeout=self.timeout)
        except requests.RequestException as e:
            raise HAError(f'Home Assistant unreachable at {self.base_url}: {e}') from e
        self._check(r, f'{domain}.{service} {entity_id}')


class HAOverride:
    """Reads and sets Forewarned's manual override switches, polling them in
    the background so the dashboard shows changes made elsewhere too."""

    def __init__(self, settings: Dict[str, Any], client: Optional[HAClient] = None,
                 on_status: Optional[Callable[[Dict[str, Any]], None]] = None,
                 poll_seconds: float = POLL_SECONDS):
        s = settings or {}
        self.client = client or HAClient(str(s.get('base_url') or ''), str(s.get('token') or ''))
        self.configured = {lvl: e for lvl, e in (s.get('entities') or {}).items() if lvl in LEVELS and e}
        self.on_status = on_status
        self.poll_seconds = poll_seconds
        self.entities: Dict[str, str] = {}          # level -> entity found in HA
        self._resolved_at: Optional[datetime] = None
        self._lock = threading.Lock()                # one set or poll at a time
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.status: Dict[str, Any] = {'enabled': True, 'available': False, 'level': None, 'active': [],
                                       'entities': {}, 'missing': list(LEVELS), 'error': None,
                                       'checked': None, 'url': self.client.base_url}

    # -- reading ------------------------------------------------------------------

    def _resolve(self) -> None:
        found = {}
        for lvl in LEVELS:
            for e in candidates(lvl, self.configured.get(lvl)):
                if self.client.state(e) is not None:
                    found[lvl] = e
                    break
        if found != self.entities:
            if found:
                logger.info('Manual override entities: ' + ', '.join(found[lvl] for lvl in LEVELS if lvl in found))
            missing = [lvl for lvl in LEVELS if lvl not in found]
            if missing:
                logger.warning(f"Manual override: no Home Assistant entity for {', '.join(missing)} "
                               "(see Forewarned's MANUAL_SWITCHES.md)")
        self.entities = found
        self._resolved_at = datetime.now()

    def _due_resolve(self) -> bool:
        if self._resolved_at is None:
            return True
        if len(self.entities) < len(LEVELS):
            return (datetime.now() - self._resolved_at).total_seconds() >= RESOLVE_RETRY_SECONDS
        return False

    def refresh(self) -> Dict[str, Any]:
        with self._lock:
            return self._refresh()

    def _refresh(self) -> Dict[str, Any]:
        try:
            if self._due_resolve():
                self._resolve()
            active = []
            for lvl, e in self.entities.items():
                st = self.client.state(e)
                if st is None:                       # deleted since: look again next time
                    self._resolved_at = None
                elif st == 'on':
                    active.append(lvl)
            active.sort(key=LEVELS.index)
            self._update(available=bool(self.entities), active=active, error=None)
        except HAError as e:
            if self.status.get('error') != str(e):
                logger.warning(f'Manual override: {e}')
            self._update(available=False, error=str(e))
        return dict(self.status)

    def _update(self, **fields) -> None:
        self.status.update(fields)
        active = self.status['active']
        self.status['level'] = active[-1] if active else None
        self.status['entities'] = dict(self.entities)
        self.status['missing'] = [lvl for lvl in LEVELS if lvl not in self.entities]
        self.status['checked'] = datetime.now().isoformat(timespec='seconds')
        if self.on_status:
            self.on_status(dict(self.status))

    # -- setting -----------------------------------------------------------------

    def set_level(self, level: Optional[str]) -> Dict[str, Any]:
        """Turn the override for this level on and the others off; None or
        'none' clears it. The new level is switched on before the old one is
        switched off, so Forewarned never sees a gap with no override."""
        level = None if level in (None, '', 'none') else str(level).lower()
        if level is not None and level not in LEVELS:
            raise ValueError(f"unknown level '{level}' (use one of: none, {', '.join(LEVELS)})")
        with self._lock:
            if self._resolved_at is None or (level and level not in self.entities):
                self._resolve()
            if level and level not in self.entities:
                raise HAError(f"no Home Assistant entity for the {level} override "
                              f"(tried {', '.join(candidates(level, self.configured.get(level)))})")
            if level:
                self.client.turn(self.entities[level], True)
            for lvl, e in self.entities.items():
                if lvl != level:
                    self.client.turn(e, False)
            logger.info(f"Manual override {'set to ' + level.upper() if level else 'cleared'}")
            return self._refresh()

    # -- background ---------------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name='ha-override', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        logger.info(f'Manual override via Home Assistant at {self.client.base_url}, polled every {self.poll_seconds:.0f}s')
        while not self._stop.is_set():
            self.refresh()
            self._stop.wait(self.poll_seconds)
