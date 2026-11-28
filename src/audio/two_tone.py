"""Two-tone sequential paging (Motorola Quik-Call II) for pagers and radios.

A page is tone A for 1 s then tone B for 3 s, back to back with continuous
phase, or one long tone (8 s) for a single-tone pager. Pages can be stacked
to set off several pagers in one call. Each configured pager becomes an
alert sound, so it can be sent wherever a sound can (routing rules, the
Paging panel, the dispatch console, live talk) and can be followed by a
spoken message.

Tones are given in Hz, or as Quik-Call II codes: the three-digit cap code
digit ("111") or group-tone ("1-1"). Over P25 the blip25 encoder's tone
detector keeps them accurate to about 3% (README, P25 voice paging); check
against a real pager before relying on it.
"""
import re
from typing import Dict, List, Optional, Tuple

import numpy as np

from src.audio.dsp import RATE

# Quik-Call II standard tones by group, tone 0-9, in Hz. The cap code digit
# for each is in CAP_CODES. (Motorola tone groups 1-6, 10 and 11.)
GROUPS: Dict[int, Tuple[float, ...]] = {
    1: (330.5, 349.0, 368.5, 389.0, 410.8, 433.7, 457.9, 483.5, 510.5, 539.0),
    2: (569.1, 600.9, 634.5, 669.9, 707.3, 746.8, 788.5, 832.5, 879.0, 928.1),
    3: (288.5, 296.5, 304.7, 313.8, 953.7, 979.9, 1006.9, 1034.7, 1063.2, 1092.4),
    4: (321.7, 339.6, 358.6, 378.6, 399.8, 422.1, 445.7, 470.5, 496.8, 524.6),
    5: (553.9, 584.8, 617.4, 651.9, 688.3, 726.8, 767.4, 810.2, 855.5, 903.2),
    6: (1122.5, 1153.4, 1185.2, 1217.8, 1251.4, 1285.8, 1321.2, 1357.6, 1395.0, 1433.4),
    10: (1472.9, 1513.5, 1555.2, 1598.0, 1642.0, 1687.2, 1733.7, 1781.5, 1830.5, 1881.0),
    11: (1930.2, 1989.0, 2043.8, 2094.5, 2155.6, 2212.2, 2271.7, 2334.6, 2401.0, 2468.2),
}
_GROUP3_CODES = ('138', '108', '139', '109', '160', '130', '161', '131', '162', '189')
_GROUP_BASE = {1: 110, 2: 120, 4: 140, 5: 150, 6: 190, 10: 170, 11: 200}
CAP_CODES: Dict[str, float] = {}
for _g, _tones in GROUPS.items():
    for _i, _f in enumerate(_tones):
        CAP_CODES[_GROUP3_CODES[_i] if _g == 3 else str(_GROUP_BASE[_g] + _i)] = _f

MIN_HZ, MAX_HZ = 250.0, 3500.0
RAMP_MS = 5                  # raised-cosine ramp on the outer edges only
LEVEL = 0.5                  # generation level; SoundLibrary sets the level sent

DEFAULTS = {'tone_a_ms': 1000, 'tone_b_ms': 3000, 'long_tone_ms': 8000, 'stack_gap_ms': 0}

_ID = re.compile(r'^[A-Za-z0-9_\-]+$')
ADHOC_PREFIX = 'two_tone:'   # sound name for a page not in config: two_tone:349/746.8, two_tone:111/125
STACK_SEP = '+'              # or configured pagers stacked on the fly: two_tone:station_1+station_2


class TwoToneError(ValueError):
    pass


def parse_tone(value) -> float:
    """Hz from a number or string in Hz ("349", "349.0 Hz"), a Quik-Call II
    code ("111") or group-tone ("1-1")."""
    if isinstance(value, bool):
        raise TwoToneError(f'bad tone {value!r}')
    if isinstance(value, (int, float)):
        hz = float(value)
    else:
        s = str(value).strip()
        m = re.fullmatch(r'(\d{1,2})\s*-\s*(\d)', s)
        if m:
            group, tone = int(m.group(1)), int(m.group(2))
            if group not in GROUPS:
                raise TwoToneError(f"no Quik-Call II tone group {group} (groups: {', '.join(map(str, GROUPS))})")
            return GROUPS[group][tone]
        if s in CAP_CODES:          # codes are 108-209, below any tone in Hz
            return CAP_CODES[s]
        try:
            hz = float(s.lower().removesuffix('hz').strip())
        except ValueError:
            raise TwoToneError(f'bad tone {value!r} (Hz, a code like "111", or group-tone like "1-1")') from None
    if not MIN_HZ <= hz <= MAX_HZ:
        raise TwoToneError(f'tone {hz:g} Hz is outside {MIN_HZ:g}-{MAX_HZ:g} Hz')
    return hz


def _ms(settings: Dict, key: str) -> float:
    v = settings.get(key, DEFAULTS[key])
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise TwoToneError(f'{key} must be a number of milliseconds') from None
    if v < 0 or v > 30000:
        raise TwoToneError(f'{key} must be 0-30000 ms')
    return v


class TwoTone:
    """The configured pagers (config.yaml two_tone:)."""

    def __init__(self, settings: Optional[Dict] = None):
        settings = settings or {}
        self.timing = {k: _ms(settings, k) for k in DEFAULTS}
        self.pagers: Dict[str, Dict] = {}
        raw = settings.get('pagers') or []
        for p in raw:
            if not isinstance(p, dict) or not _ID.match(str(p.get('id', ''))):
                raise TwoToneError(f'two_tone pager needs an id (letters, digits, _ and -): {p!r}')
            if p['id'] in self.pagers:
                raise TwoToneError(f"two_tone pager '{p['id']}' is listed twice")
            self.pagers[str(p['id'])] = p
        self._resolved = {pid: self._resolve(pid, ()) for pid in self.pagers}

    def _resolve(self, pid: str, seen) -> List[Tuple[float, ...]]:
        """[(A, B) or (A,)] for a pager; a stack is the pagers it lists, in order."""
        if pid in seen:
            raise TwoToneError(f"two_tone pager '{pid}' stacks itself")
        p = self.pagers[pid]
        if p.get('stack'):
            out = []
            for other in p['stack']:
                if other not in self.pagers:
                    raise TwoToneError(f"two_tone pager '{pid}' stacks unknown pager '{other}'")
                out += self._resolve(other, (*seen, pid))
            return out
        tones = p.get('tones')
        if not isinstance(tones, (list, tuple)) or len(tones) not in (1, 2):
            raise TwoToneError(f"two_tone pager '{pid}' needs tones: [A, B] or [A] (single long tone)")
        return [tuple(parse_tone(t) for t in tones)]

    def exists(self, name: str) -> bool:
        if name in self.pagers:
            return True
        try:
            return bool(name.startswith(ADHOC_PREFIX) and self.sequence(name))
        except TwoToneError:
            return False

    def sequence(self, name: str) -> List[Tuple[float, ...]]:
        if name in self._resolved:
            return self._resolved[name]
        if name.startswith(ADHOC_PREFIX):
            rest = name[len(ADHOC_PREFIX):]
            ids = rest.split(STACK_SEP)
            if rest in self.pagers or (len(ids) > 1 and all(i in self.pagers for i in ids)):
                return [pair for i in ids for pair in self._resolved[i]]       # pagers stacked on the fly
            parts = [x for x in rest.split('/') if x.strip()]
            if len(parts) not in (1, 2):
                raise TwoToneError(f"'{name}': give one or two tones, e.g. {ADHOC_PREFIX}349/746.8")
            return [tuple(parse_tone(x) for x in parts)]
        raise KeyError(f"unknown two-tone pager '{name}'")

    def list(self) -> List[Dict[str, str]]:
        out = []
        for pid, p in self.pagers.items():
            seq = self._resolved[pid]
            tones = ', '.join(' / '.join(f'{f:g}' for f in pair) for pair in seq)
            name = str(p.get('name') or pid)
            out.append({'id': pid, 'label': f'{name} ({tones} Hz)', 'name': name, 'tones': f'{tones} Hz',
                        'source': 'two-tone'})
        return out

    def describe(self, name: str) -> Optional[str]:
        """A readable name for a two-tone sound ("Patchy + All call",
        "349 / 746.8 Hz"), or None if it isn't one."""
        if name in self.pagers:
            return str(self.pagers[name].get('name') or name)
        if not name.startswith(ADHOC_PREFIX) or not self.exists(name):
            return None
        ids = name[len(ADHOC_PREFIX):].split(STACK_SEP)
        if all(i in self.pagers for i in ids):
            return ' + '.join(str(self.pagers[i].get('name') or i) for i in ids)
        return ', '.join(' / '.join(f'{f:g}' for f in pair) for pair in self.sequence(name)) + ' Hz'

    def stack_name(self, ids) -> str:
        """The sound name for these pagers sent together in one call: in
        config order (so the same choice always encodes, and caches, the
        same), each once. Raises TwoToneError for an unknown pager."""
        if not isinstance(ids, (list, tuple)) or not ids:
            raise TwoToneError('choose at least one two-tone pager')
        unknown = [str(i) for i in ids if i not in self.pagers]
        if unknown:
            raise TwoToneError(f"unknown two-tone pager(s): {', '.join(unknown)}")
        chosen = [pid for pid in self.pagers if pid in set(ids)]
        return chosen[0] if len(chosen) == 1 else ADHOC_PREFIX + STACK_SEP.join(chosen)

    def render(self, name: str) -> Tuple[np.ndarray, np.ndarray]:
        """(8 kHz float audio, tone track) for a pager or ad hoc two_tone: name."""
        return render_sequence(self.sequence(name), self.timing)


def render_sequence(seq: List[Tuple[float, ...]], timing: Optional[Dict] = None) -> Tuple[np.ndarray, np.ndarray]:
    timing = {**DEFAULTS, **(timing or {})}
    gap = np.zeros(int(RATE * timing['stack_gap_ms'] / 1000))
    parts, tracks = [], []
    for i, pair in enumerate(seq):
        if i and gap.size:
            parts.append(gap)
            tracks.append(np.full((gap.size, 2), np.nan))
        y, tr = _page(pair, timing)
        parts.append(y)
        tracks.append(tr)
    return np.concatenate(parts), np.concatenate(tracks)


def _page(pair: Tuple[float, ...], timing: Dict) -> Tuple[np.ndarray, np.ndarray]:
    """One pager's tones: A then B with no gap and continuous phase (the
    switch is a plain frequency change), ramped at the outer edges only."""
    from src.audio.tones import _snap
    pair = tuple(_snap(f)[0] for f in pair)      # one after the other, so each on its own pitch
    if len(pair) == 2:
        lengths = [int(RATE * timing['tone_a_ms'] / 1000), int(RATE * timing['tone_b_ms'] / 1000)]
    else:
        lengths = [int(RATE * timing['long_tone_ms'] / 1000)]
    freqs = np.concatenate([np.full(n, f) for n, f in zip(lengths, pair)])
    y = np.sin(2 * np.pi * np.cumsum(freqs) / RATE) * LEVEL
    n = min(int(RATE * RAMP_MS / 1000), y.size // 2)
    if n:
        ramp = 0.5 - 0.5 * np.cos(np.linspace(0, np.pi, n))
        y[:n] *= ramp
        y[-n:] *= ramp[::-1]
    track = np.full((freqs.size, 2), np.nan)
    track[:, 0] = freqs
    return y, track
