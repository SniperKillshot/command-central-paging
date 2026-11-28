"""Analog paging: DVM analog calls (src/analog/dvm.py), radios wired to this
machine (src/analog/radio.py) and their paging backends (src/paging/analog.py)."""
import os
import struct
import sys
import tempfile
import time
import unittest

import numpy as np

from src.analog import dvm as A
from src.analog.radio import CM108PTT, LocalRadio, RadioError, make_ptt
from src.audio import dsp
from src.audio.tones import SoundLibrary
from src.audio.two_tone import TwoTone
from src.dvm import protocol as dvm
from src.p25.pager import P25Pager
from src.paging.analog import DvmAnalogBackend, RadioBackend
from tests.test_dvm_peer import FakeFNE, make_peer, wait_for
from tests.test_p25_voice import FakeTTS

TG = 9001
SRC = 1234567


def ref_encode(pcm: int) -> int:
    """dvmhost AnalogAudio::encodeMuLaw, sample by sample."""
    seg_uend = [0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF]
    pcm >>= 2
    if pcm < 0:
        pcm, mask = -pcm, 0x7F
    else:
        mask = 0xFF
    pcm = min(pcm, 8159) + (0x84 >> 2)
    seg = next((i for i, e in enumerate(seg_uend) if pcm <= e), 8)
    if seg >= 8:
        return 0x7F ^ mask
    return (((seg << 4) | ((pcm >> (seg + 1)) & 0xF)) ^ mask) & 0xFF


class AnalogFNE(FakeFNE):
    def __init__(self, reject=False, **kw):
        self.analog = []
        self.reject = reject
        super().__init__(**kw)

    def _handle(self, frame):
        if frame.func == dvm.Func.PROTOCOL and frame.subfunc == dvm.PROTOCOL_ANALOG:
            self.analog.append((time.monotonic(), frame))
            if self.reject and len(self.analog) == 3:
                body = b'\x00' * 6 + struct.pack('>I', frame.peer_id) + bytes([dvm.ICC_REJECT_TRAFFIC]) \
                    + TG.to_bytes(3, 'big') + b'\x00'
                self.send(dvm.Func.INCALL_CTRL, dvm.PROTOCOL_ANALOG, body, stream_id=frame.stream_id)
            return
        super()._handle(frame)


def strongest(x):
    sp = np.abs(np.fft.rfft(x * np.hanning(x.size), 1 << 18))
    return np.fft.rfftfreq(1 << 18, 1 / dsp.RATE)[np.argmax(sp)]


class CodecTests(unittest.TestCase):
    def test_mulaw_matches_dvmhost(self):
        pcm = np.arange(-32768, 32768, 7, dtype=np.int32)
        self.assertEqual(A.mulaw_encode(pcm), bytes(ref_encode(int(x)) for x in pcm))
        self.assertEqual(A.mulaw_encode(np.array([0]))[0], 0xFF)

    def test_mulaw_round_trip(self):
        x = (np.sin(np.arange(800) * 0.3) * 12000).astype(np.int16)
        y = A.mulaw_decode(A.mulaw_encode(x)).astype(float)
        self.assertLess(np.max(np.abs(y - x)) / 12000, 0.04)

    def test_packet_layout(self):
        pkt = A.packet(SRC, TG, 300, A.VOICE_START, np.zeros(160, np.int16), grant_demand=True)
        self.assertEqual(len(pkt), 352)
        self.assertEqual(pkt[:4], b'ANOD')
        self.assertEqual(pkt[4], 300 % 254)
        self.assertEqual(int.from_bytes(pkt[5:8], 'big'), SRC)
        self.assertEqual(int.from_bytes(pkt[8:11], 'big'), TG)
        self.assertEqual((pkt[14], pkt[15]), (0x80, 0))
        self.assertEqual(pkt[20:180], b'\xff' * 160)
        self.assertEqual(A.packet(SRC, TG, 1, A.VOICE, np.zeros(160), grant_demand=True)[14], 0)
        self.assertEqual(A.packet(SRC, TG, 1, A.TERMINATOR, group=False)[15], 0x42)
        with self.assertRaises(ValueError):
            A.packet(0, TG, 0, A.VOICE, np.zeros(160))


class DvmAnalogTests(unittest.TestCase):
    def setUp(self):
        self.fne = self.peer = None

    def tearDown(self):
        if self.peer:
            self.peer.stop()
        if self.fne:
            self.fne.close()

    def connect(self, **kw):
        self.fne = AnalogFNE(**kw)
        self.peer = make_peer(self.fne)
        self.peer.start()
        self.assertTrue(wait_for(lambda: self.peer.connected))

    def backend(self, **settings):
        pager = P25Pager({'source_id': SRC, 'lead_in_ms': 200, 'tail_ms': 100}, FakeTTS(),
                         SoundLibrary('', TwoTone({'pagers': [{'id': 'st1', 'tones': ['111', '125']}]})),
                         lambda: {'engine': 'fake', 'voice': 'v1'})
        return DvmAnalogBackend(settings, dvm_peer=self.peer, renderer=pager)

    def test_two_tone_page_goes_out_exact(self):
        self.connect()
        r = self.backend().send({'talkgroup': str(TG)}, '', sound='st1')
        self.assertTrue(r.success, r.detail)
        self.assertTrue(wait_for(lambda: self.fne.analog and self.fne.analog[-1][1].payload[15] & 0x0F == A.TERMINATOR))
        times, frames = zip(*self.fne.analog)
        p = [f.payload for f in frames]
        self.assertEqual([x[15] for x in p[:2]], [A.VOICE_START, A.VOICE])
        self.assertEqual(p[0][14], A.CONTROL_GRANT_DEMAND)
        self.assertTrue(all(x[14] == 0 for x in p[1:]))
        self.assertEqual(frames[-1].seq, dvm.END_OF_CALL_SEQ)
        self.assertEqual(len({f.stream_id for f in frames}), 1)
        self.assertTrue(all(int.from_bytes(x[8:11], 'big') == TG and int.from_bytes(x[5:8], 'big') == SRC for x in p))
        self.assertAlmostEqual(float(np.median(np.diff(times[:-1]))), 0.02, delta=0.006)
        audio = np.concatenate([A.mulaw_decode(x[20:180]) for x in p[:-1]]).astype(float)
        lead = int(0.2 * dsp.RATE)
        self.assertAlmostEqual(strongest(audio[lead + 800:lead + 7200]), 349.0, delta=0.5)        # no vocoder:
        self.assertAlmostEqual(strongest(audio[lead + 9000:lead + 30000]), 746.8, delta=0.5)      # exact tones

    def test_rejection_and_not_connected(self):
        r = DvmAnalogBackend({}, dvm_peer=None, renderer=None).send({'talkgroup': TG}, 'hi')
        self.assertFalse(r.success)
        self.connect(reject=True)
        r = self.backend().send({'talkgroup': TG}, 'one two three four five six')
        self.assertFalse(r.success)
        self.assertIn('rejected', r.detail)
        self.assertTrue(wait_for(lambda: self.fne.analog[-1][1].payload[15] & 0x0F == A.TERMINATOR))


class FakePTT:
    def __init__(self, log):
        self.log = log

    def set(self, on):
        self.log.append('key' if on else 'unkey')

    def close(self):
        self.log.append('close')


class RadioTests(unittest.TestCase):
    def radio(self, log, fail=False, **settings):
        def player(pcm, rate, device, timeout):
            log.append(('play', round(pcm.size / rate, 2), rate, device))
            if fail:
                raise RadioError('device busy')
        r = LocalRadio('base', {'device': 'plughw:1,0', 'ptt_lead_ms': 250, 'ptt_tail_ms': 150, **settings},
                       player=player, clock=lambda s: log.append(('wait', s)))
        r._ptt = FakePTT(log)
        return r

    def test_keys_waits_plays_and_unkeys(self):
        log = []
        result = self.radio(log).transmit(np.zeros(dsp.RATE * 2))
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(log, ['key', ('wait', 0.25), ('play', 2.0, 48000, 'plughw:1,0'), ('wait', 0.15), 'unkey'])

    def test_unkeys_when_playback_fails(self):
        log = []
        result = self.radio(log, fail=True).transmit(np.zeros(800))
        self.assertFalse(result.ok)
        self.assertIn('device busy', result.detail)
        self.assertEqual(log[-1], 'unkey')

    def test_bad_ptt_is_reported_not_raised(self):
        r = LocalRadio('x', {'ptt': {'type': 'serial_rts'}})
        self.assertIn('needs a port', r.problem())
        self.assertFalse(r.transmit(np.zeros(800)).ok)
        with self.assertRaises(RadioError):
            make_ptt({'type': 'carrier_pigeon'})

    def test_cm108_report(self):
        with tempfile.TemporaryDirectory() as d:
            dev = os.path.join(d, 'hidraw9')
            open(dev, 'wb').close()
            ptt = CM108PTT(dev, gpio=3)
            ptt.set(True)
            with open(dev, 'rb') as f:
                self.assertEqual(f.read(), bytes([0, 0, 4, 4, 0]))
            ptt.close()
            with open(dev, 'rb') as f:
                self.assertEqual(f.read(), bytes([0, 0, 4, 0, 0]))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux serial ioctls')
    def test_serial_port_errors_are_clear(self):
        with self.assertRaises(RadioError):
            make_ptt({'type': 'serial_rts', 'port': '/dev/does-not-exist'})

    def test_backend_pages_through_the_named_radio(self):
        log = []
        radio = self.radio(log)
        pager = P25Pager({'lead_in_ms': 0, 'tail_ms': 0}, FakeTTS(), SoundLibrary(''),
                         lambda: {'engine': 'fake', 'voice': 'v1'})
        result = RadioBackend({}, renderer=pager, radios={'base': radio}).send({'radio': 'base'}, 'Turn out')
        self.assertTrue(result.success, result.detail)
        self.assertIn('key', log)
        self.assertFalse(RadioBackend({}, renderer=pager, radios={}).send({'radio': 'nope'}, 'x').success)


if __name__ == '__main__':
    unittest.main()
