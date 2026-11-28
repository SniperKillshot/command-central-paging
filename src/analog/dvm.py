"""Analog (FM) voice calls over the DVM FNE, as dvmconsole and dvmbridge send them.

DVM carries analog audio as its own protocol (PROTOCOL_ANALOG): 20 ms frames
of 160 G.711 u-law samples at 8 kHz, so tones arrive exactly as generated -
there is no vocoder in the way. A dvmbridge in analog mode on an FM radio or
repeater keys up and plays the call, which is how two-tone pages reach
analog pagers. Packet layout from dvmhost BaseNetwork::createAnalog_Message
(also fnecore's AnalogVoicePacketCodec):

  0-3   "ANOD"
  4     audio sequence (0-253, wraps)
  5-7   source ID      8-10  destination ID (24-bit, big-endian)
  14    control: 0x80 = grant demand (first frame)
  15    frame type: 0 VOICE_START, 1 VOICE, 2 TERMINATOR; | 0x40 private call
  20-179  160 u-law samples
  (352 bytes with dvmhost's trailer and padding)
"""
import logging
import time
from typing import Optional

import numpy as np

from src.dvm import protocol as dvm
from src.p25.voice import TxResult

logger = logging.getLogger(__name__)

TAG = b'ANOD'
PACKET_LENGTH = 352
AUDIO_OFFSET = 20
FRAME = 160
FRAME_SECONDS = 0.02

VOICE_START, VOICE, TERMINATOR = 0, 1, 2
FLAG_PRIVATE = 0x40
CONTROL_GRANT_DEMAND = 0x80
SEQ_WRAP = 254

_SEG_END = np.array([0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF])
_BIAS, _CLIP = 0x84, 8159


def mulaw_encode(pcm: np.ndarray) -> bytes:
    """int16 -> G.711 u-law, exactly as dvmhost's AnalogAudio::encodeMuLaw."""
    x = np.asarray(pcm, dtype=np.int32) >> 2
    mask = np.where(x < 0, 0x7F, 0xFF)
    mag = np.minimum(np.abs(x), _CLIP) + (_BIAS >> 2)
    seg = np.searchsorted(_SEG_END, mag)            # first segment end >= mag
    code = (seg << 4) | ((mag >> (seg + 1)) & 0x0F)
    code = np.where(seg >= 8, 0x7F, code)
    return (code ^ mask).astype(np.uint8).tobytes()


def mulaw_decode(data: bytes) -> np.ndarray:
    u = (~np.frombuffer(data, dtype=np.uint8)).astype(np.int32) & 0xFF
    t = (((u & 0x0F) << 3) + _BIAS) << ((u & 0x70) >> 4)
    return np.where(u & 0x80, _BIAS - t, t - _BIAS).astype(np.int16)


def packet(src_id: int, dst_id: int, seq: int, frame_type: int, samples=None,
           group: bool = True, grant_demand: bool = False) -> bytes:
    if not (0 < src_id <= 0xFFFFFF and 0 < dst_id <= 0xFFFFFF):
        raise ValueError('analog source and destination IDs must be 1-16777215')
    b = bytearray(PACKET_LENGTH)
    b[0:4] = TAG
    b[4] = seq % SEQ_WRAP
    b[5:8] = src_id.to_bytes(3, 'big')
    b[8:11] = dst_id.to_bytes(3, 'big')
    b[14] = CONTROL_GRANT_DEMAND if grant_demand and frame_type == VOICE_START else 0
    b[15] = frame_type | (0 if group else FLAG_PRIVATE)
    if frame_type != TERMINATOR:
        audio = mulaw_encode(samples)
        if len(audio) != FRAME:
            raise ValueError('analog frames are 160 samples')
        b[AUDIO_OFFSET:AUDIO_OFFSET + FRAME] = audio
    return bytes(b)


class AnalogCall:
    """One analog group call to a talkgroup, sent in real time (20 ms frames)."""

    def __init__(self, peer, src_id: int, dst_id: int, grant_demand: bool = True,
                 max_seconds: float = 120.0):
        self.peer = peer
        self.src_id = int(src_id)
        self.dst_id = int(dst_id)
        self.grant_demand = grant_demand
        self.max_seconds = max_seconds

    def transmit(self, pcm: np.ndarray) -> TxResult:
        pcm = np.asarray(pcm, dtype=np.int16)
        n = -(-pcm.size // FRAME)
        if n * FRAME_SECONDS > self.max_seconds:
            n = int(self.max_seconds / FRAME_SECONDS)
            logger.warning(f'Analog call trimmed to the {self.max_seconds:.0f}s limit')
        frames = np.zeros(n * FRAME, dtype=np.int16)
        frames[:min(pcm.size, n * FRAME)] = pcm[:n * FRAME]
        if not self.peer.connected:
            reason = self.peer.status.get('last_error') or self.peer.state.value.replace('_', ' ')
            return TxResult(False, 'failed', f'not connected to the FNE ({reason})')

        stream_id = self.peer.new_stream_id()
        logger.info(f'Analog call start: TG {self.dst_id} from {self.src_id}, {n * FRAME_SECONDS:.1f}s, stream {stream_id}')
        t0 = time.monotonic()
        sent = 0
        try:
            for k in range(n):
                delay = t0 + k * FRAME_SECONDS - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                if not self.peer.connected:
                    return self._end(stream_id, False, 'FNE connection lost mid-call', t0, sent, terminate=False)
                refusal = self.peer.call_refusal(stream_id)
                if refusal:
                    return self._end(stream_id, False, f'FNE {refusal}', t0, sent)
                pkt = packet(self.src_id, self.dst_id, k, VOICE_START if k == 0 else VOICE,
                             frames[k * FRAME:(k + 1) * FRAME], grant_demand=self.grant_demand)
                if not self.peer.send(dvm.Func.PROTOCOL, dvm.PROTOCOL_ANALOG, pkt, stream_id, k):
                    return self._end(stream_id, False, 'network send failed', t0, sent)
                sent += 1
            delay = t0 + n * FRAME_SECONDS - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            time.sleep(0.05)     # a reject for the last frames can still arrive
            refusal = self.peer.call_refusal(stream_id)
            if refusal:
                return self._end(stream_id, False, f'FNE {refusal}', t0, sent)
            return self._end(stream_id, True, f'{n * FRAME_SECONDS:.1f}s analog call to TG {self.dst_id}', t0, sent)
        finally:
            self.peer.forget_call(stream_id)

    def _end(self, stream_id, ok, detail, t0, frames, terminate=True) -> TxResult:
        if terminate and self.peer.connected:
            self.peer.send(dvm.Func.PROTOCOL, dvm.PROTOCOL_ANALOG,
                           packet(self.src_id, self.dst_id, frames, TERMINATOR), stream_id, dvm.END_OF_CALL_SEQ)
        (logger.info if ok else logger.warning)(f'Analog call end: TG {self.dst_id}: {detail}')
        return TxResult(ok, 'sent' if ok else 'failed', detail, time.monotonic() - t0, frames)
