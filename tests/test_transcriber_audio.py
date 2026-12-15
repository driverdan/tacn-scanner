"""transcriber/audio.py: reading WAVs."""
import wave

import numpy as np
import pytest

from tacn_scanner.transcriber.audio import read_wav


def write_wav(path, samples, rate=16000, channels=1, width=2):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(np.asarray(samples, dtype=np.int16 if width == 2 else np.uint8).tobytes())


def test_read_wav_mono_16k_is_scaled_to_plus_minus_one(tmp_path):
    write_wav(tmp_path / "a.wav", [0, 16384, -32768, 32767])
    audio = read_wav(str(tmp_path / "a.wav"))
    assert audio.dtype == np.float32
    np.testing.assert_allclose(audio, [0, 0.5, -1, 32767 / 32768])


def test_read_wav_stereo_is_averaged(tmp_path):
    write_wav(tmp_path / "s.wav", [1000, 3000, -2000, 0], channels=2)  # frames (1000, 3000), (-2000, 0)
    np.testing.assert_allclose(read_wav(str(tmp_path / "s.wav")), np.array([2000, -1000]) / 32768)


@pytest.mark.parametrize("rate", [8000, 44100])
def test_read_wav_resamples_to_16k(tmp_path, rate):
    t = np.arange(rate) / rate  # one second of a 440 Hz tone
    write_wav(tmp_path / "r.wav", (np.sin(2 * np.pi * 440 * t) * 10000).astype(np.int16), rate=rate)
    audio = read_wav(str(tmp_path / "r.wav"))
    assert audio.dtype == np.float32
    assert len(audio) == 16000
    assert 0.25 < np.abs(audio[2000:14000]).max() < 0.35  # the tone survives at its level


def test_read_wav_refuses_8_bit(tmp_path):
    write_wav(tmp_path / "b.wav", [128, 129], width=1)
    with pytest.raises(ValueError, match="8-bit"):
        read_wav(str(tmp_path / "b.wav"))


def test_read_wav_truncated_header_raises_what_process_retries_on(tmp_path):
    write_wav(tmp_path / "t.wav", [0] * 100)
    data = (tmp_path / "t.wav").read_bytes()
    (tmp_path / "t.wav").write_bytes(data[:20])
    with pytest.raises((EOFError, wave.Error)):
        read_wav(str(tmp_path / "t.wav"))
