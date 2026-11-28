"""Piper voice models run in-process (src/audio/piper_native.py), with
libespeak-ng and onnxruntime faked so these run anywhere."""
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import numpy as np

from src.audio import piper_native as pn
from src.audio.tts import TTS

ID_MAP = {'_': [0], '^': [1], '$': [2], ' ': [3], ',': [8], '.': [10], 'h': [20], 'a': [14], 'ˈ': [120]}


class FakeSession:
    def __init__(self, *a, **k):
        self.runs = []

    def run(self, _outputs, args):
        self.runs.append(args)
        n = int(args['input_lengths'][0])
        return [np.full((1, 1, n * 10), 0.25, dtype=np.float32)]


class FakeEspeak:
    def __init__(self, clauses):
        self._clauses = clauses
        self.voices = []

    def clauses(self, voice, text):
        self.voices.append(voice)
        return self._clauses


def fake_onnxruntime():
    m = types.ModuleType('onnxruntime')
    m.SessionOptions = lambda: types.SimpleNamespace(log_severity_level=0)
    m.InferenceSession = FakeSession
    return m


def write_voice(folder, stem='en_US-test-medium', **extra):
    model = os.path.join(folder, f'{stem}.onnx')
    open(model, 'wb').close()
    cfg = {'audio': {'sample_rate': 22050}, 'espeak': {'voice': 'en-us'}, 'phoneme_id_map': ID_MAP,
           'inference': {'noise_scale': 0.667, 'length_scale': 1.2, 'noise_w': 0.8}, 'num_speakers': 1, **extra}
    with open(model + '.json', 'w', encoding='utf-8') as f:
        json.dump(cfg, f)
    return model


class PhonemeTests(unittest.TestCase):
    def test_clauses_become_sentences(self):
        clauses = [('h(en)a(fr)', ',', False), ('ˈa', '.', True), ('ha', '', False)]
        self.assertEqual(pn.phonemize(clauses), [['h', 'a', ',', ' ', 'ˈ', 'a', '.'], ['h', 'a']])

    def test_decomposes_accents(self):
        self.assertEqual(pn.phonemize([('é', '', True)]), [['e', '́']])

    def test_ids_are_padded_and_bracketed(self):
        self.assertEqual(pn.phoneme_ids(['h', 'a', '?'], ID_MAP), [1, 0, 20, 0, 14, 0, 2])


class VoiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.dict(sys.modules, {'onnxruntime': fake_onnxruntime()})
        p.start()
        self.addCleanup(p.stop)

    def test_one_run_per_sentence_with_the_voice_scales(self):
        voice = pn.PiperVoice(write_voice(self.tmp.name))
        espeak = FakeEspeak([('ha', '.', True), ('a', '.', True)])
        with mock.patch.object(pn.Espeak, 'load', return_value=espeak):
            audio = voice.synthesize('Ha. A.', length_factor=0.5)
        runs = voice.session.runs
        self.assertEqual(len(runs), 2)
        self.assertEqual(espeak.voices, ['en-us'])
        np.testing.assert_allclose(runs[0]['scales'], [0.667, 0.6, 0.8], rtol=1e-5)
        self.assertEqual(runs[0]['input'].tolist(), [[1, 0, 20, 0, 14, 0, 10, 0, 2]])
        self.assertNotIn('sid', runs[0])
        self.assertAlmostEqual(float(np.max(np.abs(audio))), 1.0, places=5)   # peak-normalised
        self.assertEqual(audio.size, (9 + 7) * 10)

    def test_multi_speaker_models_get_speaker_zero(self):
        voice = pn.PiperVoice(write_voice(self.tmp.name, num_speakers=4))
        with mock.patch.object(pn.Espeak, 'load', return_value=FakeEspeak([('a', '', True)])):
            voice.synthesize('a')
        self.assertEqual(voice.session.runs[0]['sid'].tolist(), [0])

    def test_missing_config_and_unsupported_phonemes(self):
        model = os.path.join(self.tmp.name, 'bare.onnx')
        open(model, 'wb').close()
        with self.assertRaises(pn.PiperNativeError):
            pn.PiperVoice(model)
        voice = pn.PiperVoice(write_voice(self.tmp.name, phoneme_type='pinyin'))
        with self.assertRaises(pn.PiperNativeError):
            voice.synthesize('ni hao')

    def test_engine_uses_it_when_there_is_no_piper_command(self):
        write_voice(self.tmp.name)
        tts = TTS({'piper_voices_dir': self.tmp.name})
        eng = tts.engines['piper']
        with mock.patch('shutil.which', return_value=None), \
                mock.patch.object(pn, 'available', return_value=True), \
                mock.patch.object(pn.Espeak, 'load', return_value=FakeEspeak([('ha', '.', True)])), \
                mock.patch.dict(pn._voices, clear=True):
            self.assertTrue(eng.available())
            self.assertEqual([v['id'] for v in eng.voices()], ['en_US-test-medium'])
            audio, rate = tts.synthesize('Ha.', 'piper', 'en_US-test-medium', 200)
        self.assertEqual(rate, 22050)
        self.assertGreater(audio.size, 0)


if __name__ == '__main__':
    unittest.main()
