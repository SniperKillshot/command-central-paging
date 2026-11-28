"""Two-tone (Quik-Call II) paging: the tone table, pager config, timing, and
the tones' accuracy after the P25 vocoder (src/audio/two_tone.py,
src/p25/voice.py known_tone_prefix)."""
import unittest

import numpy as np

from src.audio import dsp
from src.audio.tones import SoundLibrary
from src.audio.two_tone import CAP_CODES, GROUPS, TwoTone, TwoToneError, parse_tone, render_sequence
from src.p25 import voice
from src.p25.imbe import IMBEEncoder
from src.p25.mbe_decoder import decode_to_pcm
from src.p25.pager import P25Pager
from tests.test_p25_voice import FakeTTS

PAGERS = {'pagers': [
    {'id': 'station1', 'name': 'Station 1', 'tones': ['111', '125']},
    {'id': 'station2', 'name': 'Station 2', 'tones': [1555.2, '10-3']},
    {'id': 'all_call', 'name': 'All call', 'tones': ['6-1']},
    {'id': 'both', 'name': 'Stations 1 and 2', 'stack': ['station1', 'station2']},
]}


def line(x):
    """(frequency of the strongest line, its level in dBFS) of a steady stretch."""
    sp = np.abs(np.fft.rfft(x * np.hanning(x.size), 1 << 18)) ** 2
    fr = np.fft.rfftfreq(1 << 18, 1 / dsp.RATE)
    return fr[np.argmax(sp)], 20 * np.log10(np.sqrt(np.mean(x ** 2)))


def over_the_air(audio, track):
    audio = dsp.normalize(audio)          # the level SoundLibrary sends
    lead = dsp.silence(0.5)
    x = np.concatenate([lead, audio, dsp.silence(0.3)])
    t = np.concatenate([np.full((lead.size, 2), np.nan), track, np.full((2400, 2), np.nan)])
    return np.frombuffer(decode_to_pcm(voice.encode_pcm(dsp.to_pcm16(x), t)), dtype=np.int16) / 32768


class ToneTableTests(unittest.TestCase):
    def test_table(self):
        self.assertEqual(len(CAP_CODES), 80)
        self.assertTrue(all(len(t) == 10 for t in GROUPS.values()))
        self.assertEqual((CAP_CODES['110'], CAP_CODES['111'], CAP_CODES['121']), (330.5, 349.0, 600.9))
        self.assertEqual((CAP_CODES['138'], CAP_CODES['189'], CAP_CODES['209']), (288.5, 1092.4, 2468.2))

    def test_parse_forms(self):
        self.assertEqual(parse_tone('111'), 349.0)
        self.assertEqual(parse_tone('1-1'), 349.0)
        self.assertEqual(parse_tone('11-9'), 2468.2)
        self.assertEqual(parse_tone(746.8), 746.8)
        self.assertEqual(parse_tone('349'), 349.0)          # not a code: Hz
        self.assertEqual(parse_tone('1050 Hz'), 1050.0)
        for bad in ('7-1', 'abc', 100, 5000, True, None):
            with self.assertRaises(TwoToneError, msg=repr(bad)):
                parse_tone(bad)


class PagerConfigTests(unittest.TestCase):
    def test_pagers_and_stacks(self):
        tt = TwoTone(PAGERS)
        self.assertEqual(tt.sequence('station1'), [(349.0, 746.8)])
        self.assertEqual(tt.sequence('station2'), [(1555.2, 1598.0)])
        self.assertEqual(tt.sequence('all_call'), [(1153.4,)])
        self.assertEqual(tt.sequence('both'), [(349.0, 746.8), (1555.2, 1598.0)])
        self.assertEqual(tt.sequence('two_tone:111/2468.2'), [(349.0, 2468.2)])
        labels = {p['id']: p['label'] for p in tt.list()}
        self.assertEqual(labels['station1'], 'Station 1 (349 / 746.8 Hz)')
        self.assertTrue(tt.exists('two_tone:1-1') and not tt.exists('two_tone:nope') and not tt.exists('x'))

    def test_bad_config(self):
        for bad in ([{'id': 'a', 'tones': []}], [{'id': 'a', 'tones': [1, 2, 3]}], [{'tones': ['111']}],
                    [{'id': 'a', 'tones': ['111']}, {'id': 'a', 'tones': ['112']}],
                    [{'id': 'a', 'stack': ['b']}], [{'id': 'a', 'stack': ['a']}],
                    [{'id': 'a', 'tones': ['12-1']}]):
            with self.assertRaises(TwoToneError, msg=repr(bad)):
                TwoTone({'pagers': bad})
        with self.assertRaises(TwoToneError):
            TwoTone({'tone_a_ms': -1})


class TimingTests(unittest.TestCase):
    def test_lengths(self):
        self.assertEqual(render_sequence([(349.0, 746.8)])[0].size, 4 * dsp.RATE)
        self.assertEqual(render_sequence([(1153.4,)])[0].size, 8 * dsp.RATE)
        y, tr = render_sequence([(349.0, 746.8), (600.9,)], {'stack_gap_ms': 500, 'long_tone_ms': 2000})
        self.assertEqual(y.size, int(6.5 * dsp.RATE))
        self.assertTrue(np.isnan(tr[4 * dsp.RATE + 100, 0]))

    def test_continuous_phase_and_outer_ramps_only(self):
        y, tr = render_sequence([(349.0, 746.8)])
        self.assertLess(abs(y[0]), 1e-6)
        self.assertLess(abs(y[-1]), 0.01)
        switch = dsp.RATE
        # no jump at A -> B: steps there are no bigger than the B tone's own
        step = np.abs(np.diff(y))
        self.assertLessEqual(step[switch - 3:switch + 3].max(), step[switch + 100:switch + 400].max() + 1e-9)
        self.assertGreater(abs(y[switch - 20:switch + 20]).max(), 0.4)          # not ramped down at the switch
        self.assertAlmostEqual(tr[switch - 1, 0], 349.0, delta=2)                # each tone snapped on its own
        self.assertAlmostEqual(tr[switch + 1, 0], 746.8, delta=4)

    def test_sound_library_offers_the_pagers(self):
        lib = SoundLibrary('', TwoTone(PAGERS))
        two = [s for s in lib.list() if s['source'] == 'two-tone']
        self.assertEqual([s['id'] for s in two], ['station1', 'station2', 'all_call', 'both'])
        self.assertTrue(lib.exists('both') and lib.exists('two_tone:349/746.8'))
        y, _ = lib.render_with_tones('station1')
        self.assertAlmostEqual(20 * np.log10(dsp.active_rms(y)), dsp.PAGE_LEVEL_DB, delta=0.5)

    def test_tones_then_message(self):
        tts = FakeTTS()
        pager = P25Pager({'lead_in_ms': 500, 'sound_gap_ms': 400, 'tail_ms': 300}, tts,
                         SoundLibrary('', TwoTone(PAGERS)), lambda: {'engine': 'fake', 'voice': 'v1'})
        audio = pager.render('Structure fire', sound='station1')
        self.assertEqual([c[0] for c in tts.calls], ['Structure fire'])
        self.assertGreater(audio.size / dsp.RATE, 0.5 + 4.0 + 0.4)


@unittest.skipUnless(getattr(IMBEEncoder, 'native', False), 'needs the blip25 vocoder')
class OverTheAirTests(unittest.TestCase):
    """The blip25 tone detector alone rounds tones to a 31.25 Hz raster (up to
    4.5% off below 500 Hz; 1555.2 and 1598.0 Hz both come out at 1580 Hz).
    Known-tone coding keeps every Quik-Call II tone within about 0.6%."""

    def check_pair(self, a, b, tol_pct=0.8):
        out = over_the_air(*render_sequence([(a, b)]))
        fa, la = line(out[int(0.7 * dsp.RATE):int(1.4 * dsp.RATE)])
        fb, lb = line(out[int(2.0 * dsp.RATE):int(4.3 * dsp.RATE)])
        self.assertLess(abs(fa - a) / a * 100, tol_pct, f'A {a} -> {fa:.1f}')
        self.assertLess(abs(fb - b) / b * 100, tol_pct, f'B {b} -> {fb:.1f}')
        return (fa, la), (fb, lb)

    def test_low_and_high_tones(self):
        (_, la), (_, lb) = self.check_pair(288.5, 2468.2)
        self.assertAlmostEqual(la, dsp.PAGE_LEVEL_DB, delta=2.5)
        self.assertAlmostEqual(lb, dsp.PAGE_LEVEL_DB, delta=2.5)
        self.check_pair(349.0, 746.8)
        self.check_pair(422.1, 788.5)

    def test_neighbouring_tones_stay_apart(self):
        (fa, _), (fb, _) = self.check_pair(1555.2, 1598.0)
        self.assertGreater(fb - fa, 30)

    def test_tone_frames_are_cached_and_speech_is_left_to_blip25(self):
        y, tr = render_sequence([(349.0, 746.8)])
        frames = voice.pcm_to_frames(dsp.to_pcm16(np.concatenate([y, dsp.silence(2)])),
                                     np.concatenate([tr, np.full((2 * dsp.RATE, 2), np.nan)]))
        prefix = voice.known_tone_prefix(frames)
        self.assertEqual(prefix, 200 + voice.KNOWN_TONE_TAIL)
        self.assertEqual(voice.known_tone_prefix([(f[0], None) for f in frames]), 0)
        first = voice.encode_pcm(dsp.to_pcm16(y), tr)
        self.assertEqual(voice.encode_pcm(dsp.to_pcm16(y), tr), first)

    def test_prepared_tones_are_what_a_page_with_a_message_uses(self):
        pager = P25Pager({}, FakeTTS(), SoundLibrary('', TwoTone(PAGERS)), lambda: {'engine': 'fake', 'voice': 'v1'})
        voice._KNOWN_TONE_CACHE.clear()
        pager.prepare_sounds(['station1'])
        self.assertEqual(len(voice._KNOWN_TONE_CACHE), 1)
        audio, tones = pager.render_with_tones('Structure fire, 12 Main Street', 'station1')
        frames = voice.pcm_to_frames(dsp.to_pcm16(audio), tones)
        key = voice._cache_key(frames, voice.known_tone_prefix(frames))
        self.assertIn(key, voice._KNOWN_TONE_CACHE)


if __name__ == '__main__':
    unittest.main()
