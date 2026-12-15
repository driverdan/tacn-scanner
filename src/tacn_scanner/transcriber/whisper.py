"""Running Whisper: loading the model on the GPU or the CPU, and transcribing with the settings tuned for radio."""
import os

import numpy as np

from tacn_scanner.transcriber.console import log
from tacn_scanner.transcriber.prompts import DEFAULT_PROMPT


def gpu_compute_types():
    """The compute types CTranslate2 can run on this machine's GPU; empty if it has no usable GPU.

    CTranslate2 calls every GPU "cuda": NVIDIA with the PyPI wheel, AMD with its ROCm wheel."""
    try:
        import ctranslate2
        if ctranslate2.get_cuda_device_count() < 1:
            return set()
        return set(ctranslate2.get_supported_compute_types("cuda"))
    except Exception as e:  # a GPU build without its runtime libraries, a driver that won't start, ...
        log(f"warning: GPU check failed: {e!r}")
        return set()


def whisper_model_class():
    """faster-whisper's WhisperModel with its word alignment guarded (imported here, not at the top,
    so --healthcheck and --help don't load it)."""
    from faster_whisper import WhisperModel

    class Model(WhisperModel):
        def find_alignment(self, tokenizer, text_tokens, *args, **kwargs):
            # When the speech left after VAD is a few ms over a 30 s window, the last window is a
            # frame or two long. Whisper still decodes text for it (a hallucination), its alignment
            # comes back empty, and faster-whisper 1.2.1 then raises IndexError indexing the empty
            # array. No words for that window is the right answer: tx_words() then drops its text.
            try:
                return super().find_alignment(tokenizer, text_tokens, *args, **kwargs)
            except IndexError:
                return [[] for _ in text_tokens]

    return Model


def load_model(name, compute_type=None, threads=None, device="auto"):
    """Load Whisper on the GPU or the CPU; `model.model.device` ("cuda" or "cpu") says which it is.

    device "auto" uses the GPU if there is one and Whisper actually runs on it, else the CPU.
    "gpu" fails instead of falling back. compute_type None means float16 on a GPU (float32 if it
    can't do float16) and int8 on the CPU; a given one is used on either."""
    WhisperModel = whisper_model_class()
    if device != "cpu":
        types = gpu_compute_types()
        try:
            if not types:
                raise RuntimeError("no GPU that CTranslate2 can use")
            ct = compute_type or ("float16" if "float16" in types else "float32")
            log(f"loading whisper model {name} on the GPU ({ct})...")
            model = WhisperModel(name, device="cuda", compute_type=ct)
            # A GPU can load the model and still fail on the first real work (unsupported chip,
            # not enough memory), so run a second of noise through the whole pipeline first.
            noise = np.random.default_rng(0).normal(0, 0.01, 16000).astype(np.float32)
            transcribe(model, noise, vad_filter=False, word_timestamps=True)
            log("whisper ready (GPU)")
            return model
        except Exception as e:
            if device != "auto":
                raise
            log(f"GPU not used ({e}); falling back to the CPU")
            model = None  # free whatever was loaded before loading again
    threads = threads or max(1, (os.cpu_count() or 4) // 2)
    ct = compute_type or "int8"
    log(f"loading whisper model {name} on the CPU ({ct}, {threads} threads)...")
    model = WhisperModel(name, device="cpu", compute_type=ct, cpu_threads=threads)
    log("whisper ready (CPU)")
    return model


def transcribe(model, audio16k, prompt=DEFAULT_PROMPT, beam_size=5, word_timestamps=False, **overrides):
    """Run Whisper on 16 kHz float32 audio with the settings tuned for radio traffic; returns segments.

    `overrides` replace or add faster-whisper transcribe() options (evaluation's `score --set` uses this)."""
    opts = dict(
        language="en", beam_size=beam_size, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
        initial_prompt=prompt, condition_on_previous_text=False,
        no_speech_threshold=0.6, log_prob_threshold=-1.0, word_timestamps=word_timestamps,
    )
    opts.update(overrides)
    segments, _ = model.transcribe(audio16k, **opts)
    return list(segments)
