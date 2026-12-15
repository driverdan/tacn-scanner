"""Reading trunk-recorder's WAVs (directly: faster-whisper's own decoder, PyAV, isn't used)."""
import wave
from math import gcd

import numpy as np
from scipy.signal import resample_poly


def read_wav(path):
    """16 kHz mono float32 audio from a PCM WAV (trunk-recorder's compressWav must be false)."""
    with wave.open(path) as w:
        rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"{width * 8}-bit WAV not supported")
    audio = np.frombuffer(raw, dtype=np.int16).reshape(-1, ch).mean(axis=1).astype(np.float32) / 32768.0
    if rate != 16000:
        g = gcd(16000, rate)
        audio = resample_poly(audio, 16000 // g, rate // g).astype(np.float32)
    return audio
