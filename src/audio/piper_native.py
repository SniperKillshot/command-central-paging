"""Piper voice models run in-process, without the piper-tts package.

piper-tts has no wheels for musl (Alpine), and its sdist leaves out the C
source of the espeak-ng bridge it needs, so it won't install there. What it
does is small: phonemize with libespeak-ng, map phonemes to the model's ids,
run the .onnx model. This does the same with the system libespeak-ng (ctypes)
and onnxruntime (Alpine: apk add py3-onnxruntime), following piper1-gpl's
espeakbridge.c, phoneme_ids.py and voice.py.
"""
import ctypes
import ctypes.util
import json
import logging
import os
import re
import threading
import unicodedata
from typing import Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

PAD, BOS, EOS = '_', '^', '$'

# speak_lib.h
_AUDIO_OUTPUT_SYNCHRONOUS = 2
_INITIALIZE_DONT_EXIT = 0x8000        # report errors instead of exit()ing the process
_CHARS_UTF8 = 1
_PHONEMES_IPA = 0x02
_EE_OK = 0

# clause terminators (translate.h), as espeakbridge.c classifies them
_CLAUSE_TYPE_SENTENCE = 0x00080000
_TERMINATORS = {
    40 | 0x00000000 | _CLAUSE_TYPE_SENTENCE: '.',
    40 | 0x00002000 | _CLAUSE_TYPE_SENTENCE: '?',
    45 | 0x00003000 | _CLAUSE_TYPE_SENTENCE: '!',
    20 | 0x00001000 | 0x00040000: ',',
    30 | 0x00000000 | 0x00040000: ':',
    30 | 0x00001000 | 0x00040000: ';',
}

_LIB_NAMES = ('libespeak-ng.so.1', 'libespeak-ng.so', 'libespeak-ng.dylib', 'libespeak-ng.dll', 'espeak-ng.dll')


class PiperNativeError(RuntimeError):
    pass


class Espeak:
    """The bits of libespeak-ng Piper uses. espeak-ng is not thread safe and
    must be initialised once, so there is one of these, behind a lock."""

    _instance: Optional['Espeak'] = None
    _instance_lock = threading.Lock()

    def __init__(self, lib):
        self.lib = lib
        self.lock = threading.Lock()
        lib.espeak_Initialize.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        lib.espeak_Initialize.restype = ctypes.c_int
        lib.espeak_SetVoiceByName.argtypes = [ctypes.c_char_p]
        lib.espeak_SetVoiceByName.restype = ctypes.c_int
        lib.espeak_TextToPhonemesWithTerminator.argtypes = [
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        lib.espeak_TextToPhonemesWithTerminator.restype = ctypes.c_char_p
        data_dir = os.environ.get('ESPEAK_DATA_PATH')
        if lib.espeak_Initialize(_AUDIO_OUTPUT_SYNCHRONOUS, 0, data_dir.encode() if data_dir else None,
                                 _INITIALIZE_DONT_EXIT) < 0:
            raise PiperNativeError('espeak-ng failed to initialise (is espeak-ng-data installed?)')

    @classmethod
    def load(cls) -> 'Espeak':
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls(_load_library())
            return cls._instance

    def clauses(self, voice: str, text: str) -> List[Tuple[str, str, bool]]:
        """[(IPA phonemes, terminator punctuation, ends a sentence)] per clause."""
        with self.lock:
            if self.lib.espeak_SetVoiceByName(voice.encode()) != _EE_OK:
                raise PiperNativeError(f"espeak-ng has no voice '{voice}'")
            buf = ctypes.create_string_buffer(text.encode('utf-8'))
            ptr = ctypes.c_void_p(ctypes.addressof(buf))
            out = []
            while ptr.value:
                term = ctypes.c_int(0)
                ph = self.lib.espeak_TextToPhonemesWithTerminator(
                    ctypes.byref(ptr), _CHARS_UTF8, _PHONEMES_IPA, ctypes.byref(term))
                t = term.value & 0x000FFFFF
                out.append(((ph or b'').decode('utf-8', errors='replace'), _TERMINATORS.get(t, ''),
                            (t & _CLAUSE_TYPE_SENTENCE) == _CLAUSE_TYPE_SENTENCE))
            return out


def _load_library():
    names = list(_LIB_NAMES)
    found = ctypes.util.find_library('espeak-ng')
    if found:
        names.insert(0, found)
    for name in names:
        try:
            lib = ctypes.CDLL(name)
        except OSError:
            continue
        if hasattr(lib, 'espeak_TextToPhonemesWithTerminator'):
            return lib
    raise PiperNativeError('libespeak-ng 1.52 or later not found')


def phonemize(clauses: List[Tuple[str, str, bool]]) -> List[List[str]]:
    """Clauses from Espeak.clauses -> phonemes per sentence (phonemize_espeak.py)."""
    sentences, current = [], []
    for phonemes, terminator, end in clauses:
        phonemes = re.sub(r'\([^)]+\)', '', phonemes) + terminator     # drop (lang) switch flags
        if terminator in (',', ':', ';'):
            phonemes += ' '
        current.extend(unicodedata.normalize('NFD', phonemes))
        if end:
            sentences.append(current)
            current = []
    if current:
        sentences.append(current)
    return sentences


def phoneme_ids(phonemes: List[str], id_map: Dict[str, List[int]]) -> List[int]:
    """phoneme_ids.py: BOS, then each known phoneme followed by PAD, then EOS."""
    ids = list(id_map[BOS]) + list(id_map[PAD])
    for p in phonemes:
        if p in id_map:
            ids.extend(id_map[p])
            ids.extend(id_map[PAD])
    ids.extend(id_map[EOS])
    return ids


def onnxruntime_available() -> bool:
    try:
        import onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def available() -> bool:
    if not onnxruntime_available():
        return False
    try:
        Espeak.load()
        return True
    except Exception:
        return False


class PiperVoice:
    def __init__(self, model_path: str):
        import onnxruntime
        cfg_path = model_path + '.json'
        if not os.path.exists(cfg_path):
            raise PiperNativeError(f'{os.path.basename(cfg_path)} is missing (each voice needs its .onnx.json)')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        self.sample_rate = int(cfg['audio']['sample_rate'])
        self.phoneme_type = cfg.get('phoneme_type', 'espeak')
        self.espeak_voice = (cfg.get('espeak') or {}).get('voice', 'en-us')
        self.id_map = cfg['phoneme_id_map']
        inf = cfg.get('inference') or {}
        self.noise_scale = float(inf.get('noise_scale', 0.667))
        self.length_scale = float(inf.get('length_scale', 1.0))
        self.noise_w = float(inf.get('noise_w', 0.8))
        self.num_speakers = int(cfg.get('num_speakers', 1))
        opts = onnxruntime.SessionOptions()
        opts.log_severity_level = 3
        self.session = onnxruntime.InferenceSession(model_path, sess_options=opts,
                                                    providers=['CPUExecutionProvider'])

    def _sentences(self, text: str) -> List[List[str]]:
        if self.phoneme_type == 'text':
            return [list(unicodedata.normalize('NFD', text))]
        if self.phoneme_type != 'espeak':
            raise PiperNativeError(f"voices of phoneme type '{self.phoneme_type}' need the piper-tts package")
        return phonemize(Espeak.load().clauses(self.espeak_voice, text))

    def synthesize(self, text: str, length_factor: float = 1.0) -> np.ndarray:
        """Float audio at self.sample_rate, each sentence peak-normalised as piper does."""
        chunks = []
        scales = np.array([self.noise_scale, self.length_scale * length_factor, self.noise_w], dtype=np.float32)
        for sentence in self._sentences(text):
            ids = phoneme_ids(sentence, self.id_map)
            args = {'input': np.array([ids], dtype=np.int64),
                    'input_lengths': np.array([len(ids)], dtype=np.int64),
                    'scales': scales}
            if self.num_speakers > 1:
                args['sid'] = np.array([0], dtype=np.int64)
            audio = np.asarray(self.session.run(None, args)[0], dtype=np.float32).squeeze()
            peak = float(np.max(np.abs(audio))) if audio.size else 0.0
            chunks.append(audio / peak if peak > 1e-8 else np.zeros_like(audio))
        return np.clip(np.concatenate(chunks), -1.0, 1.0) if chunks else np.zeros(0, dtype=np.float32)


_voices: Dict[str, PiperVoice] = {}
_voices_lock = threading.Lock()


def load_voice(model_path: str) -> PiperVoice:
    """Loaded models are kept (a medium voice is ~60 MB) - pages shouldn't wait on loading."""
    key = os.path.abspath(model_path)
    with _voices_lock:
        v = _voices.get(key)
        if v is None:
            v = _voices[key] = PiperVoice(model_path)
            logger.info(f'Piper voice loaded: {os.path.basename(model_path)}')
        return v
