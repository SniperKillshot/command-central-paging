"""Analog paging backends: the page (alert sound or two-tone tones, then the
spoken message) as plain FM audio, with no vocoder.

  dvm_analog  an analog call to a talkgroup on the DVM FNE; a dvmbridge in
              analog mode keys its radio and plays it (src/analog/dvm.py).
              Settings: the dvm_analog: config section.
  radio       a radio wired to this machine (src/analog/radio.py); the
              destination names it with radio: <id> from the radios: list.

Both render the audio as P25 pages do (P25Pager.render_with_tones), so
lead-in, sounds, two-tone pagers and voices work the same.
"""
import logging

from src.analog.dvm import AnalogCall
from src.audio import dsp
from src.audio.tones import exact_tones
from src.audio.tts import TTSError
from src.paging.base import PageResult, PagingBackend

logger = logging.getLogger(__name__)


def _render(renderer, message, sound, voice, audio):
    """8 kHz float audio, with tones at their exact frequencies (no vocoder)."""
    if renderer is None:
        raise ValueError('no audio renderer')
    with exact_tones():
        return renderer.render_with_tones(message, sound, voice, audio)[0]


class DvmAnalogBackend(PagingBackend):
    name = 'dvm_analog'

    def send(self, destination, message, sound=None, voice=None, audio=None):
        target = destination.get('talkgroup') or '?'
        peer = self.context.get('dvm_peer')
        renderer = self.context.get('renderer')
        if peer is None:
            return PageResult(False, 'failed', f'DVM FNE connection not enabled (dvm.enabled) - analog TG {target} was not paged')
        src = int(self.settings.get('source_id') or (renderer.settings.get('source_id') if renderer else 0) or 0)
        if not src:
            return PageResult(False, 'failed', 'no source ID (dvm_analog.source_id or p25.source_id)')
        try:
            tg = int(target)
        except (TypeError, ValueError):
            return PageResult(False, 'failed', f'analog destination needs a numeric talkgroup, not {target!r}')
        try:
            pcm = _render(renderer, message, sound, voice or destination.get('voice'), audio)
        except (TTSError, KeyError, ValueError) as e:
            return PageResult(False, 'failed', f'could not produce audio: {e}')
        pcm = dsp.apply_gain_db(pcm, float(self.settings.get('gain_db', 0)) + float(destination.get('gain_db', 0)))
        call = AnalogCall(peer, src, tg, grant_demand=bool(self.settings.get('grant_demand', True)),
                          max_seconds=float(self.settings.get('max_call_seconds', 120)))
        result = call.transmit(dsp.to_pcm16(pcm))
        if not result.ok:
            logger.warning(f'[ANALOG NOT SENT] talkgroup {tg}: {result.detail}')
            return PageResult(False, 'failed', f'{result.detail} - analog TG {tg} was not paged')
        return PageResult(True, 'sent', result.detail)


class RadioBackend(PagingBackend):
    name = 'radio'

    def send(self, destination, message, sound=None, voice=None, audio=None):
        radios = self.context.get('radios') or {}
        rid = destination.get('radio')
        radio = radios.get(rid)
        if radio is None:
            known = ', '.join(radios) or 'none configured'
            return PageResult(False, 'failed', f"unknown radio '{rid}' (radios: {known})")
        try:
            pcm = _render(self.context.get('renderer'), message, sound, voice or destination.get('voice'), audio)
        except (TTSError, KeyError, ValueError) as e:
            return PageResult(False, 'failed', f'could not produce audio: {e}')
        pcm = dsp.apply_gain_db(pcm, float(destination.get('gain_db', 0)))
        result = radio.transmit(pcm)
        if not result.ok:
            logger.warning(f'[RADIO NOT SENT] {radio.name}: {result.detail}')
            return PageResult(False, 'failed', f'{result.detail} - {radio.name} was not keyed')
        return PageResult(True, 'sent', result.detail)
