"""Dispatch console: talkgroup tiles with live activity, and paging them.

The tiles come from, in order:
  1. dispatch.talkgroups (name, colour and order chosen there)
  2. paging destinations with backend p25 not already listed
     (until the tiles are edited in the browser, which lists them explicitly)
  3. any other talkgroup the FNE reports active (dispatch.show_fne_talkgroups)

The dispatch settings start from config.yaml; once the tiles are edited on
the console they are saved in the settings store and override it.

A tile's name is, in order: the name set for it (config or the editor), the
p25 destination's name, the talkgroup's name on the FNE (from its REST API,
src/dvm/rest.py), or "TG <n>". A name left as "TG <n>" counts as no name, so
the FNE's name shows instead.

A tile that matches a p25 destination pages through that destination (so
its own voice and name apply); any other talkgroup gets a destination made
on the fly. Everything goes through the dispatcher, so console pages queue
with automatic ones and show in the page history.
"""
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np

from src.audio import dsp
from src.p25.crypto import ALGO_NAMES
from src.state import snapshot

logger = logging.getLogger(__name__)

MAX_TALK_SECONDS = 60
MAX_TILES = 100
MAX_NAME = 40
COLORS = ('blue', 'green', 'amber', 'red', 'purple', 'teal', 'grey')


def _tgid(v) -> Optional[int]:
    try:
        tg = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return tg if 1 <= tg <= 0xFFFF else None


class DispatchConsole:
    def __init__(self, settings: Dict[str, Any], destinations: List[Dict[str, Any]], dispatcher=None,
                 sounds=None, live=None, store=None, names=None, keys=None, radio_aliases=None):
        """radio_aliases: callable rid -> alias or None (the FNE peer's synced
        alias table); names: FNEDirectory (REST) for talkgroup names and, as a
        fallback, aliases."""
        self.config = settings or {}
        self.radio_aliases = radio_aliases
        self.keys = keys           # KeyStore: talkgroups sent encrypted
        self.names = names         # FNEDirectory: talkgroup names and radio aliases, if enabled
        self.store = store         # SettingsStore: tile setup saved from the browser
        self.destinations = destinations or []
        self.dispatcher = dispatcher
        self.sounds = sounds
        self.live = live           # LiveTalk, if there is an FNE connection

    @property
    def settings(self) -> Dict[str, Any]:
        saved = self.store.get('dispatch') if self.store else {}
        return {**self.config, **saved}

    def fne_name(self, tg: int) -> Optional[str]:
        return self.names.name(tg) if self.names else None

    def alias(self, rid) -> Optional[str]:
        """A radio's alias: the FNE peer's synced table first, then the REST API's."""
        found = self.radio_aliases(rid) if self.radio_aliases else None
        return found or (self.names.alias(rid) if self.names else None)

    def with_alias(self, call: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """A copy of a call with the talking radio's alias (src_alias) added."""
        if not call:
            return call
        return {**call, 'src_alias': self.alias(call.get('src_id'))}

    def _alert_sounds(self) -> List[Dict[str, str]]:
        """Sounds for the alert tone buttons: everything but two-tone pagers,
        which have their own Signalling control (pagers())."""
        return [x for x in self.sounds.list() if x.get('source') != 'two-tone'] if self.sounds else []

    def pagers(self) -> List[Dict[str, str]]:
        """Two-tone (Quik-Call II) pagers for the Signalling targets list."""
        two = getattr(self.sounds, 'two_tone', None)
        return [{k: p[k] for k in ('id', 'name', 'tones')} for p in two.list()] if two else []

    def signalling(self, sound: Optional[str], pagers) -> Optional[str]:
        """The sound to send first: the chosen two-tone pagers, stacked in one
        call, if any (in place of an alert tone), else the alert tone."""
        if not pagers:
            return sound
        two = getattr(self.sounds, 'two_tone', None)
        if two is None:
            raise ValueError('two-tone paging is not available')
        if isinstance(pagers, str):
            pagers = [p for p in pagers.split(',') if p.strip()]
        return two.stack_name(list(pagers))

    def sound_label(self, sound: str) -> str:
        """How a sent sound reads in the activity list: two-tone pages by
        their pagers' names."""
        two = getattr(self.sounds, 'two_tone', None)
        named = two.describe(sound) if two else None
        return f'QCII {named}' if named else sound

    def tones(self) -> List[Dict[str, str]]:
        """Alert sound buttons: dispatch.tones in that order. An empty list in
        config.yaml means every sound; one saved from the browser means none."""
        if self.sounds is None:
            return []
        available = {s['id']: s for s in self._alert_sounds()}
        s = self.settings
        wanted = s.get('tones') or ([] if s.get('tones_explicit') else list(available))
        return [{'id': i, 'label': available[i]['label']} for i in wanted if i in available]

    # -- editing the tiles from the browser ---------------------------------------

    def editor(self) -> Dict[str, Any]:
        """Everything the tile editor needs."""
        dvm = snapshot().get('dvm') or {}
        tiles = [t for t in self.talkgroups(dvm) if t['source'] != 'fne']
        listed = {t['tgid'] for t in tiles}
        s = self.settings
        return {
            # name: the tile's own name ('' = none); default: what shows without one
            'talkgroups': [{'id': t['tgid'], 'name': t['custom_name'], 'default_name': t['default_name'],
                            'color': t['color']} for t in tiles],
            'show_fne_talkgroups': bool(s.get('show_fne_talkgroups', True)),
            'tones': [t['id'] for t in self.tones()],
            'available_tones': self._alert_sounds(),
            'colors': list(COLORS),
            'fne_talkgroups': [{'id': t['tgid'], 'name': self.fne_name(t['tgid']) or ''}
                               for t in dvm.get('active_talkgroups') or [] if t['tgid'] not in listed],
            'fne_names': self.names.status if self.names else None,
            'saved_in_browser': bool(self.store and self.store.get('dispatch')),
        }

    def save_layout(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Validate and save a tile setup from the editor. Raises ValueError."""
        if self.store is None:
            raise ValueError('settings storage is not available')
        rows = data.get('talkgroups')
        if not isinstance(rows, list):
            raise ValueError('talkgroups must be a list')
        if len(rows) > MAX_TILES:
            raise ValueError(f'at most {MAX_TILES} tiles')
        tiles, seen = [], set()
        for n, row in enumerate(rows, 1):
            if not isinstance(row, dict):
                raise ValueError(f'tile {n}: bad entry')
            tg = _tgid(row.get('id'))
            if tg is None:
                raise ValueError(f"tile {n}: '{row.get('id')}' is not a talkgroup number (1-65535)")
            if tg in seen:
                raise ValueError(f'talkgroup {tg} is on more than one tile')
            seen.add(tg)
            name = ' '.join(str(row.get('name') or '').split())[:MAX_NAME]     # '' = use the default
            color = row.get('color') if row.get('color') in COLORS else None
            tiles.append({'id': tg, 'name': name, 'color': color})
        available = [x['id'] for x in self._alert_sounds()]
        tones = data.get('tones', [])
        if not isinstance(tones, list) or any(t not in available for t in tones):
            raise ValueError('unknown alert sound in tones')
        values = {
            'talkgroups': tiles,
            'show_fne_talkgroups': bool(data.get('show_fne_talkgroups', True)),
            'tones': list(dict.fromkeys(tones)),
            'tones_explicit': True,
            'include_destinations': False,     # the list now names every tile itself
        }
        self.store.update('dispatch', values)
        logger.info(f"Dispatch tiles saved from the console: {len(tiles)} tile(s)")
        return self.editor()

    def reset_layout(self) -> Dict[str, Any]:
        """Forget the browser-saved setup and go back to config.yaml."""
        if self.store is not None:
            self.store.clear('dispatch')
            logger.info('Dispatch tiles reset to config.yaml')
        return self.editor()

    # -- talkgroups -------------------------------------------------------------

    def talkgroups(self, dvm: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        settings = self.settings
        tiles: Dict[int, Dict[str, Any]] = {}
        by_tg = {}
        for d in self.destinations:
            tg = _tgid(d.get('talkgroup'))
            if d.get('backend') == 'p25' and tg and tg not in by_tg:
                by_tg[tg] = d

        for t in settings.get('talkgroups') or []:
            tg = _tgid(t.get('id', t.get('tgid')) if isinstance(t, dict) else t)
            if tg is None:
                logger.warning(f"dispatch.talkgroups: skipping bad entry {t!r}")
                continue
            t = t if isinstance(t, dict) else {}
            dest = by_tg.get(tg)
            tiles.setdefault(tg, {
                'tgid': tg, 'custom_name': self._own_name(t.get('name'), tg),
                'color': t.get('color') if t.get('color') in COLORS else None,
                'destination': (dest or {}).get('id'), 'source': 'config',
            })
        if settings.get('include_destinations', True):
            for tg, dest in by_tg.items():
                tiles.setdefault(tg, {'tgid': tg, 'custom_name': '', 'color': None,
                                      'destination': dest['id'], 'source': 'destination'})
        fne = {t['tgid']: t for t in (dvm or {}).get('active_talkgroups') or []}
        if settings.get('show_fne_talkgroups', True):
            for tg in sorted(fne):
                tiles.setdefault(tg, {'tgid': tg, 'custom_name': '', 'color': None,
                                      'destination': None, 'source': 'fne'})
        for tg, tile in tiles.items():
            dest_name = self._own_name((by_tg.get(tg) or {}).get('name'), tg)
            tile['default_name'] = dest_name or self.fne_name(tg) or f'TG {tg}'
            tile['name'] = tile['custom_name'] or tile['default_name']
            hit = self.keys.for_talkgroup(tg) if self.keys else None
            tile['secure'] = ALGO_NAMES.get(hit[0]) if hit else None     # sent encrypted with this
        for tile in tiles.values():
            info = fne.get(tile['tgid'])
            tile['on_fne'] = info is not None
            tile['affiliated'] = bool(info and info.get('affiliated'))
        return list(tiles.values())

    @staticmethod
    def _own_name(name, tg: int) -> str:
        """A name someone set, or '' - "TG <n>" is the placeholder, not a name."""
        name = ' '.join(str(name or '').split())
        return '' if name.upper().replace(' ', '') == f'TG{tg}' else name

    def _destination(self, tg: int, name: str, dest_id: Optional[str]) -> Dict[str, Any]:
        for d in self.destinations:
            if d['id'] == dest_id:
                return d
        return {'id': f'tg-{tg}', 'name': name, 'backend': 'p25', 'talkgroup': str(tg)}

    # -- state ------------------------------------------------------------------

    def state(self) -> Dict[str, Any]:
        snap = snapshot()
        dvm = snap.get('dvm') or {}
        tiles = self.talkgroups(dvm)
        by_tg = {t['tgid']: t for t in tiles}
        for t in tiles:
            t.update(rx=None, tx=None, live=False, last_rx=None, last_page=None)

        for call in reversed(dvm.get('recent_calls') or []):
            if call.get('dst_id') in by_tg:
                by_tg[call['dst_id']]['last_rx'] = self.with_alias(call)
        for call in dvm.get('calls') or []:
            if call.get('dst_id') in by_tg:
                by_tg[call['dst_id']]['rx'] = self.with_alias(call)
        for job in (self.dispatcher.jobs() if self.dispatcher else []):
            t = by_tg.get(_tgid(job.get('talkgroup')))
            if t and t['tx'] != 'sending':
                t['tx'] = job['state']
        live = self.live.active() if self.live else None
        for tg in (live or {}).get('talkgroups', []):
            if tg in by_tg:
                by_tg[tg]['tx'] = 'sending'
                by_tg[tg]['live'] = True
        for d in reversed(snap.get('dispatches') or []):
            t = by_tg.get(_tgid(d.get('talkgroup')))
            if t:
                t['last_page'] = {k: d.get(k) for k in ('timestamp', 'success', 'status', 'detail', 'message', 'sound')}

        fw = snap.get('forewarned') or {}
        return {
            'now': datetime.now().isoformat(timespec='milliseconds'),
            'talkgroups': tiles,
            'tones': self.tones(),
            'pagers': self.pagers(),
            'live': live,
            'live_available': self.live is not None,
            'fne': {k: dvm.get(k) for k in ('enabled', 'connected', 'state', 'last_error', 'master', 'rtt_ms')},
            'fne_names': self.names.status if self.names else None,
            'alert': {'level': (fw.get('local_alert_state') or {}).get('level', 'none'),
                      'reason': (fw.get('local_alert_state') or {}).get('reason', ''),
                      'reachable': fw.get('reachable', False)},
            'activity': self._activity(dvm, snap.get('dispatches') or [], by_tg),
        }

    def _radio(self, rid) -> str:
        alias = self.alias(rid)
        return f'{alias} ({rid})' if alias else f'RID {rid}'

    def _activity(self, dvm, dispatches, by_tg) -> List[Dict[str, Any]]:
        """Recent calls heard and pages sent, newest first."""
        items = []
        for c in (dvm.get('calls') or []) + (dvm.get('recent_calls') or []):
            tile = by_tg.get(c.get('dst_id'))
            items.append({'kind': 'rx', 'time': c.get('started'), 'tgid': c.get('dst_id'),
                          'name': tile['name'] if tile else (self.fne_name(c.get('dst_id') or 0)
                                                             or f"TG {c.get('dst_id')}"),
                          'text': self._radio(c.get('src_id')), 'active': c.get('active', False),
                          'ended': c.get('ended')})
        for d in dispatches[:20]:
            items.append({'kind': 'tx', 'time': d.get('timestamp'), 'tgid': _tgid(d.get('talkgroup')),
                          'name': d.get('destination'), 'ok': d.get('success'),
                          'text': (f"[{self.sound_label(d['sound'])}] " if d.get('sound') else '') + (d.get('message') or ''),
                          'detail': d.get('detail')})
        items.sort(key=lambda i: i.get('time') or '', reverse=True)
        return items[:30]

    # -- paging -----------------------------------------------------------------

    def _targets(self, talkgroups) -> List[Dict[str, Any]]:
        if not isinstance(talkgroups, list) or not talkgroups:
            raise ValueError('select at least one talkgroup')
        tiles = {t['tgid']: t for t in self.talkgroups(snapshot().get('dvm'))}
        out = []
        for v in talkgroups:
            tg = _tgid(v)
            if tg is None:
                raise ValueError(f"'{v}' is not a talkgroup number (1-65535)")
            tile = tiles.get(tg, {'name': self.fne_name(tg) or f'TG {tg}', 'destination': None})
            out.append(self._destination(tg, tile['name'], tile.get('destination')))
        return out

    def live_start(self, talkgroups, sound: Optional[str] = None, pagers=None):
        """Start a live call to these talkgroups; returns the LiveSession."""
        from src.p25.live import LiveError
        if self.live is None:
            raise LiveError('live talk needs the DVM FNE connection (dvm.enabled)')
        sound = self.signalling(sound, pagers)
        targets = [{'tgid': _tgid(d['talkgroup']), 'name': d.get('name', d['id'])}
                   for d in self._targets(talkgroups)]
        return self.live.start(targets, sound)

    def page(self, talkgroups, message: str = '', sound: Optional[str] = None, pagers=None) -> int:
        """Queue a page (alert sound or two-tone pagers, and/or a spoken
        message) to each talkgroup."""
        if self.dispatcher is None:
            raise RuntimeError('paging not configured')
        sound = self.signalling(sound, pagers)
        targets = self._targets(talkgroups)
        for dest in targets:
            self.dispatcher.manual_to(dest, message, sound, source='Dispatch console')
        return len(targets)

    def talk(self, talkgroups, pcm16: bytes, rate: int, sound: Optional[str] = None, pagers=None) -> int:
        """Queue recorded speech (little-endian 16-bit mono at `rate`) to each
        talkgroup, optionally after an alert sound or two-tone pagers."""
        if self.dispatcher is None:
            raise RuntimeError('paging not configured')
        sound = self.signalling(sound, pagers)
        if not 8000 <= rate <= 192000:
            raise ValueError(f'unsupported sample rate {rate}')
        x = np.frombuffer(pcm16[:len(pcm16) // 2 * 2], dtype='<i2').astype(np.float64) / 32768
        if x.size < rate * 0.3:
            raise ValueError('recording too short - hold the talk button while speaking')
        if x.size > rate * MAX_TALK_SECONDS:
            raise ValueError(f'recording longer than {MAX_TALK_SECONDS}s')
        audio = dsp.resample(x, rate, dsp.RATE)
        targets = self._targets(talkgroups)
        for dest in targets:
            self.dispatcher.manual_to(dest, '', sound, source='Dispatch console', audio=audio)
        return len(targets)
