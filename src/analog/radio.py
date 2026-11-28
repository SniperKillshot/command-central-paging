"""A radio wired to this machine: page audio out a sound card, keyed by PTT.

For analog paging (two-tone pagers, or voice) on an FM radio or base station
connected directly, rather than through a DVM analog talkgroup. Audio goes
out with aplay (ALSA, Linux) or, where installed, the sounddevice package
(Windows). PTT, chosen per radio:

  serial_rts / serial_dtr   a serial port's RTS or DTR line (most radio
                            interfaces, e.g. a transistor on RTS). Linux needs
                            no packages; elsewhere it needs pyserial.
  cm108                     the GPIO of a CM108/CM119 USB sound interface
                            (/dev/hidrawN, GPIO 3 by default - AIOC, DRA, URI...)
  none                      VOX, or keyed some other way

The radio is keyed, waits ptt_lead_ms for the transmitter (and any repeater)
to come up, plays the page, waits ptt_tail_ms, then unkeys - always, even if
playback fails. One page at a time per radio.
"""
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from typing import Dict, Optional

import numpy as np

from src.audio import dsp
from src.p25.voice import TxResult

logger = logging.getLogger(__name__)

PTT_TYPES = ('serial_rts', 'serial_dtr', 'cm108', 'none')
DEFAULTS = {'device': 'default', 'sample_rate': 48000, 'gain_db': 0.0, 'ptt': {'type': 'none'},
            'ptt_lead_ms': 300, 'ptt_tail_ms': 200, 'max_call_seconds': 120}


class RadioError(RuntimeError):
    pass


# -- PTT ---------------------------------------------------------------------

class NoPTT:
    def set(self, on: bool) -> None:
        pass

    def close(self) -> None:
        pass


class SerialPTT:
    """RTS or DTR of a serial port. Opening a port raises both lines on most
    systems, so both are dropped straight away and only the chosen one is
    used. The port stays open so it isn't re-asserted by reopening."""

    _TIOCMBIS, _TIOCMBIC = 0x5416, 0x5417
    _TIOCM_DTR, _TIOCM_RTS = 0x002, 0x004

    def __init__(self, port: str, line: str, invert: bool = False):
        self.port, self.line, self.invert = port, line, invert
        self._fd = None
        self._serial = None
        if sys.platform.startswith('linux'):
            try:
                self._fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            except OSError as e:
                raise RadioError(f'PTT port {port}: {e.strerror}'
                                 + (' (add this user to the dialout group)' if e.errno == 13 else '')) from e
        else:
            try:
                import serial
            except ImportError as e:
                raise RadioError('serial PTT here needs pyserial (pip install pyserial)') from e
            try:
                self._serial = serial.Serial(port)
            except Exception as e:
                raise RadioError(f'PTT port {port}: {e}') from e
        self._write(self._TIOCM_DTR | self._TIOCM_RTS, False)
        self.set(False)

    def _write(self, bits: int, on: bool) -> None:
        if self._fd is not None:
            import fcntl
            import struct
            fcntl.ioctl(self._fd, self._TIOCMBIS if on else self._TIOCMBIC, struct.pack('I', bits))
        else:
            if bits & self._TIOCM_RTS:
                self._serial.rts = on
            if bits & self._TIOCM_DTR:
                self._serial.dtr = on

    def set(self, on: bool) -> None:
        self._write(self._TIOCM_RTS if self.line == 'rts' else self._TIOCM_DTR, on != self.invert)

    def close(self) -> None:
        try:
            self.set(False)
        finally:
            if self._fd is not None:
                os.close(self._fd)
            if self._serial is not None:
                self._serial.close()


class CM108PTT:
    """GPIO of a CM108-family USB sound chip, via its HID output report (as
    Direwolf and AllStarLink drive it)."""

    def __init__(self, device: str, gpio: int = 3, invert: bool = False):
        if not 1 <= gpio <= 8:
            raise RadioError('cm108 gpio must be 1-8')
        self.device, self.mask, self.invert = device, 1 << (gpio - 1), invert
        if not os.path.exists(device):
            raise RadioError(f'PTT device {device} not found')
        self.set(False)

    def set(self, on: bool) -> None:
        state = self.mask if on != self.invert else 0
        try:
            with open(self.device, 'wb', buffering=0) as f:
                f.write(bytes([0, 0, self.mask, state, 0]))
        except OSError as e:
            raise RadioError(f'PTT device {self.device}: {e.strerror}') from e

    def close(self) -> None:
        self.set(False)


def make_ptt(cfg: Dict):
    cfg = cfg or {}
    kind = cfg.get('type', 'none')
    if kind not in PTT_TYPES:
        raise RadioError(f"unknown ptt type '{kind}' (known: {', '.join(PTT_TYPES)})")
    invert = bool(cfg.get('invert', False))
    if kind in ('serial_rts', 'serial_dtr'):
        if not cfg.get('port'):
            raise RadioError(f'ptt {kind} needs a port (e.g. /dev/ttyS0, /dev/ttyUSB0, COM3)')
        return SerialPTT(cfg['port'], kind[-3:], invert)
    if kind == 'cm108':
        return CM108PTT(cfg.get('device') or '/dev/hidraw0', int(cfg.get('gpio', 3)), invert)
    return NoPTT()


# -- audio out ----------------------------------------------------------------

def play(pcm16: np.ndarray, rate: int, device: str, timeout: float) -> None:
    """Play int16 mono audio, blocking until it has finished."""
    aplay = shutil.which('aplay')
    if aplay:
        cmd = [aplay, '-q', '-D', device or 'default', '-t', 'raw', '-f', 'S16_LE', '-r', str(rate), '-c', '1', '-']
        try:
            r = subprocess.run(cmd, input=np.asarray(pcm16, dtype='<i2').tobytes(), capture_output=True,
                               timeout=timeout, check=False)
        except subprocess.TimeoutExpired as e:
            raise RadioError('audio output timed out') from e
        if r.returncode != 0:
            raise RadioError(f"aplay: {r.stderr.decode(errors='replace').strip()[-200:] or 'failed'}")
        return
    try:
        import sounddevice as sd
    except ImportError as e:
        raise RadioError('no audio output: needs aplay (alsa-utils) or the sounddevice package') from e
    dev = None if device in (None, '', 'default') else (int(device) if str(device).isdigit() else device)
    try:
        sd.play(np.asarray(pcm16, dtype=np.int16), rate, device=dev, blocking=True)
    except Exception as e:
        raise RadioError(f'audio output: {e}') from e


class LocalRadio:
    def __init__(self, radio_id: str, settings: Dict, player=play, clock=time.sleep):
        self.id = radio_id
        self.settings = {**DEFAULTS, **(settings or {})}
        self.name = self.settings.get('name') or radio_id
        self._play = player
        self._sleep = clock
        self._lock = threading.Lock()
        self._ptt = None
        self._ptt_error: Optional[str] = None
        try:
            self._ptt = make_ptt(self.settings.get('ptt'))
        except RadioError as e:
            self._ptt_error = str(e)
            logger.error(f"Radio '{radio_id}': {e} - it can't be keyed until that is fixed")

    def problem(self) -> Optional[str]:
        return self._ptt_error

    def transmit(self, audio: np.ndarray) -> TxResult:
        """audio: 8 kHz float, as P25Pager.render_with_tones makes it."""
        if self._ptt_error:
            return TxResult(False, 'failed', self._ptt_error)
        s = self.settings
        rate = int(s['sample_rate'])
        max_s = float(s['max_call_seconds'])
        if audio.size / dsp.RATE > max_s:
            logger.warning(f"Radio '{self.id}': page trimmed to the {max_s:.0f}s limit")
            audio = audio[:int(max_s * dsp.RATE)]
        out = dsp.apply_gain_db(audio, float(s['gain_db']))
        if rate != dsp.RATE:
            out = dsp.resample(out, dsp.RATE, rate)
        pcm = dsp.to_pcm16(out)
        secs = pcm.size / rate
        if not self._lock.acquire(timeout=max_s + 10):
            return TxResult(False, 'failed', f'{self.name} is busy')
        t0 = time.monotonic()
        try:
            logger.info(f"Radio '{self.id}': keying for {secs:.1f}s")
            try:
                self._ptt.set(True)
            except (RadioError, OSError) as e:
                return TxResult(False, 'failed', f'PTT failed: {e}')
            try:
                self._sleep(float(s['ptt_lead_ms']) / 1000)
                self._play(pcm, rate, s['device'], secs + 15)
                self._sleep(float(s['ptt_tail_ms']) / 1000)
            except RadioError as e:
                return TxResult(False, 'failed', str(e), time.monotonic() - t0)
            finally:
                try:
                    self._ptt.set(False)
                except (RadioError, OSError) as e:
                    logger.error(f"Radio '{self.id}': could not unkey: {e}")
            return TxResult(True, 'sent', f'{secs:.1f}s on {self.name}', time.monotonic() - t0)
        finally:
            self._lock.release()

    def close(self) -> None:
        if self._ptt:
            self._ptt.close()
