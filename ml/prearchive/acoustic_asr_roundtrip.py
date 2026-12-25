"""Step B1 (`A100 80GB`) Acoustic TTS -> Room-Reverb & Ambient Noise -> Zero-Hotword GPU ASR.

Transforms `T1_noisy_voice_asr` `clean_speech_script` candidates through a genuine physical
acoustic degradation round-trip:
1. Async multi-speaker Mandarin TTS (`edge_tts`, 7 `zh-CN-*` neural voices, `+10%..+35%` rate,
   `asyncio.Semaphore(24)`);
2. Band-limited restaurant chatter / subway rumble / street-wind room impulse response mixing
   (`SNR 6..16 dB`) via `numpy` + `scipy.signal`;
3. Zero-hotword GPU transcription via `faster_whisper.WhisperModel("Systran/faster-whisper-medium",
   device="cuda", compute_type="float16")` with `initial_prompt=None, hotwords=None` so rare
   contact names and rapid clauses exhibit natural acoustic homophone & punctuation collapse.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import hashlib
import importlib
import io
import json
import math
import re
import shutil
import sys
import wave
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal, Protocol

import numpy as np
import numpy.typing as npt
import pypinyin
from ml.prearchive.schemas import PreArchiveCandidate, SplitLiteral
from pydantic import BaseModel, ConfigDict

TARGET_SAMPLE_RATE = 16000

MANDARIN_TTS_VOICES: tuple[str, ...] = (
    "zh-CN-XiaoxiaoNeural",
    "zh-CN-YunxiNeural",
    "zh-CN-YunjianNeural",
    "zh-CN-XiaoyiNeural",
    "zh-CN-YunyangNeural",
    "zh-CN-liaoning-XiaobeiNeural",
    "zh-CN-shaanxi-XiaoniNeural",
)

AcousticEnvironmentLiteral = Literal[
    "restaurant_chatter",
    "subway_rumble",
    "street_wind_room",
]

ACOUSTIC_ENVIRONMENTS: tuple[AcousticEnvironmentLiteral, ...] = (
    "restaurant_chatter",
    "subway_rumble",
    "street_wind_room",
)

TtsCallable = Callable[[str, str, str], Awaitable[bytes]]


class AsrCallable(Protocol):
    def __call__(
        self,
        pcm_16k: npt.NDArray[np.float32],
        *,
        initial_prompt: str | None = None,
        hotwords: str | None = None,
    ) -> str: ...


class _ScipySignalModule(Protocol):
    def butter(
        self,
        order: int,
        critical: float | tuple[float, float],
        /,
        *,
        btype: str = ...,
        output: str = ...,
        fs: float = ...,
    ) -> Any: ...

    def sosfilt(self, sos: Any, x: npt.NDArray[np.float32]) -> npt.NDArray[np.float64]: ...

    def fftconvolve(
        self,
        in1: npt.NDArray[np.float32],
        in2: npt.NDArray[np.float32],
        mode: str = ...,
    ) -> npt.NDArray[np.float64]: ...

    def resample_poly(
        self,
        x: npt.NDArray[np.float32],
        up: int,
        down: int,
    ) -> npt.NDArray[np.float64]: ...


def _scipy_signal() -> _ScipySignalModule:
    mod: Any = importlib.import_module("scipy.signal")
    return mod  # type: ignore[no-any-return]


class AcousticRoundtripSummary(BaseModel):
    """Telemetry summary emitted by `run_acoustic_asr_roundtrip`."""

    model_config = ConfigDict(extra="forbid")

    bundle_dir: str
    total_t1_processed: int
    cached_hits: int
    acoustic_roundtrip_count: int
    fallback_phonetic_count: int
    mean_snr_db: float


_COMMON_PINYIN_HOMOPHONE_MAP: dict[str, str] = {
    "yu": "宇",
    "qi": "七",
    "chi": "尺",
    "zhi": "之",
    "jie": "杰",
    "yi": "一",
    "jia": "佳",
    "qing": "青",
    "tang": "堂",
    "xing": "星",
    "he": "河",
    "mu": "木",
    "ye": "也",
    "ning": "宁",
    "xi": "西",
    "lin": "林",
    "shen": "审",
    "zhou": "周",
    "chen": "陈",
    "lu": "路",
    "wen": "文",
    "su": "苏",
    "xu": "许",
}

_PUNCT_COLLAPSE_RE = re.compile(r"[，,。！？!?；;：:、]+")


def fallback_phonetic_asr_degrade(clean_script: str, *, seed: int) -> str:
    """Deterministic `pypinyin` homophone + punctuation collapse fallback ONLY if remote TTS fails."""
    collapsed = _PUNCT_COLLAPSE_RE.sub(" ", clean_script.strip())
    chars = list(collapsed)
    for idx, ch in enumerate(chars):
        if "\u4e00" <= ch <= "\u9fff" and ((idx + seed) % 11 == 2):
            py_list = pypinyin.lazy_pinyin(ch, style=pypinyin.Style.NORMAL)
            if py_list:
                rep = _COMMON_PINYIN_HOMOPHONE_MAP.get(py_list[0].lower())
                if rep and rep != ch:
                    chars[idx] = rep
    return re.sub(r"\s+", " ", "".join(chars)).strip()


def _synthesize_room_impulse_response(
    *,
    sample_rate: int,
    environment: AcousticEnvironmentLiteral,
    rng: np.random.Generator,
) -> npt.NDArray[np.float32]:
    """Build a causal early-reflections + exponential diffuse decay room impulse response."""
    rt60 = {
        "restaurant_chatter": 0.24,
        "subway_rumble": 0.34,
        "street_wind_room": 0.16,
    }[environment]
    n_rir = max(64, int(sample_rate * rt60))
    rir = np.zeros(n_rir, dtype=np.float32)
    rir[0] = 1.0

    # Early wall/ceiling/table reflections (6..38 ms)
    for tap_ms, gain in ((7.5, 0.26), (14.0, -0.18), (23.5, 0.13), (34.0, -0.09)):
        idx = int(sample_rate * (tap_ms / 1000.0))
        if idx < n_rir:
            rir[idx] += np.float32(gain)

    # Late exponential reverberant tail (-60 dB at rt60)
    tail_start = min(n_rir - 1, int(sample_rate * 0.012))
    t_tail = np.arange(n_rir - tail_start, dtype=np.float32) / float(sample_rate)
    decay = np.exp(-6.907755 * t_tail / float(rt60)).astype(np.float32)
    diffuse = rng.standard_normal(n_rir - tail_start).astype(np.float32) * np.float32(0.035)
    rir[tail_start:] += diffuse * decay

    norm = float(np.sqrt(np.sum(np.square(rir))))
    if norm > 1e-6:
        rir = (rir / np.float32(norm)).astype(np.float32)
    return rir


def _synthesize_ambient_noise(
    n_samples: int,
    *,
    sample_rate: int,
    environment: AcousticEnvironmentLiteral,
    rng: np.random.Generator,
) -> npt.NDArray[np.float32]:
    """Generate realistic band-limited restaurant babble, subway rumble, or gusty street noise."""
    sp = _scipy_signal()
    white = rng.standard_normal(n_samples).astype(np.float32)
    t = np.arange(n_samples, dtype=np.float32) / float(sample_rate)

    if environment == "restaurant_chatter":
        sos_babble = sp.butter(4, (240.0, 3400.0), btype="bandpass", output="sos", fs=sample_rate)
        babble = sp.sosfilt(sos_babble, white).astype(np.float32)
        env_mod = (
            0.65
            + 0.25 * np.sin(2.0 * np.pi * 3.7 * t + float(rng.uniform(0.0, 6.28)))
            + 0.15 * np.sin(2.0 * np.pi * 6.1 * t + float(rng.uniform(0.0, 6.28)))
        ).astype(np.float32)
        return (babble * env_mod).astype(np.float32)

    if environment == "subway_rumble":
        sos_low = sp.butter(4, (45.0, 380.0), btype="bandpass", output="sos", fs=sample_rate)
        sos_hiss = sp.butter(3, (850.0, 2800.0), btype="bandpass", output="sos", fs=sample_rate)
        low_rumble = sp.sosfilt(sos_low, white).astype(np.float32)
        cabin_hiss = sp.sosfilt(sos_hiss, rng.standard_normal(n_samples).astype(np.float32)).astype(
            np.float32
        )
        rail_thump = (0.25 * np.sin(2.0 * np.pi * 72.0 * t)).astype(np.float32) * (
            0.5 + 0.5 * np.sin(2.0 * np.pi * 1.4 * t)
        ).astype(np.float32)
        return (0.72 * low_rumble + 0.22 * cabin_hiss + rail_thump).astype(np.float32)

    # street_wind_room
    sos_wind = sp.butter(3, (55.0, 750.0), btype="bandpass", output="sos", fs=sample_rate)
    sos_urban = sp.butter(3, (220.0, 2100.0), btype="bandpass", output="sos", fs=sample_rate)
    wind = sp.sosfilt(sos_wind, white).astype(np.float32)
    gust = (0.6 + 0.4 * np.sin(2.0 * np.pi * 0.85 * t + float(rng.uniform(0.0, 6.28)))).astype(
        np.float32
    )
    urban = sp.sosfilt(sos_urban, rng.standard_normal(n_samples).astype(np.float32)).astype(
        np.float32
    )
    return (0.65 * wind * gust + 0.35 * urban).astype(np.float32)


def mix_ambient_noise_and_reverb(
    clean_pcm: npt.NDArray[np.float32],
    *,
    sample_rate: int = TARGET_SAMPLE_RATE,
    snr_db: float = 10.0,
    environment: AcousticEnvironmentLiteral = "restaurant_chatter",
    seed: int = 20261225,
) -> tuple[npt.NDArray[np.float32], float]:
    """Convolve `clean_pcm` with a room IR and mix band-limited ambient noise at exact `snr_db`."""
    if not (6.0 <= snr_db <= 16.0):
        raise ValueError(f"snr_db must be within [6.0, 16.0], got {snr_db}")
    if clean_pcm.ndim != 1 or clean_pcm.size == 0:
        raise ValueError("clean_pcm must be a non-empty 1D mono float32 waveform")

    sp = _scipy_signal()
    rng = np.random.default_rng(seed)
    x = np.asarray(clean_pcm, dtype=np.float32)
    n_samples = int(x.shape[0])

    rir = _synthesize_room_impulse_response(
        sample_rate=sample_rate,
        environment=environment,
        rng=rng,
    )
    reverbed = sp.fftconvolve(x, rir, mode="full")[:n_samples].astype(np.float32)

    noise_raw = _synthesize_ambient_noise(
        n_samples,
        sample_rate=sample_rate,
        environment=environment,
        rng=rng,
    )

    sig_power = float(np.mean(np.square(reverbed, dtype=np.float64))) + 1e-10
    noise_power = float(np.mean(np.square(noise_raw, dtype=np.float64))) + 1e-10
    target_noise_power = sig_power / math.pow(10.0, float(snr_db) / 10.0)
    scale = math.sqrt(target_noise_power / noise_power)
    scaled_noise = (noise_raw * np.float32(scale)).astype(np.float32)

    mixed = (reverbed + scaled_noise).astype(np.float32)
    peak = float(np.max(np.abs(mixed)))
    if peak > 0.98:
        gain = np.float32(0.98 / peak)
        mixed = (mixed * gain).astype(np.float32)
        reverbed = (reverbed * gain).astype(np.float32)
        scaled_noise = (scaled_noise * gain).astype(np.float32)

    final_sig_p = float(np.mean(np.square(reverbed, dtype=np.float64))) + 1e-12
    final_noi_p = float(np.mean(np.square(scaled_noise, dtype=np.float64))) + 1e-12
    measured_snr = 10.0 * math.log10(final_sig_p / final_noi_p)
    return mixed, round(measured_snr, 3)


def _decode_wav_bytes_to_16k_mono(audio_bytes: bytes) -> npt.NDArray[np.float32]:
    with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
        n_ch = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if sampwidth == 2:
        pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / np.float32(32768.0)
    elif sampwidth == 4:
        pcm = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / np.float32(2147483648.0)
    else:
        pcm = (
            np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - np.float32(128.0)
        ) / np.float32(128.0)

    if n_ch > 1:
        pcm = pcm.reshape(-1, n_ch).mean(axis=1).astype(np.float32)

    if sr != TARGET_SAMPLE_RATE and pcm.size > 0:
        sp = _scipy_signal()
        g = math.gcd(TARGET_SAMPLE_RATE, sr)
        pcm = sp.resample_poly(pcm, TARGET_SAMPLE_RATE // g, sr // g).astype(np.float32)
    return pcm


def _decode_with_pyav_sync(audio_bytes: bytes) -> npt.NDArray[np.float32]:
    """In-process compressed audio decoder via `av` (PyAV, bundled with `faster-whisper`)."""
    av_mod: Any = importlib.import_module("av")
    pcm_chunks: list[npt.NDArray[np.float32]] = []
    with av_mod.open(io.BytesIO(audio_bytes)) as container:
        resampler = av_mod.AudioResampler(
            format="flt",
            layout="mono",
            rate=TARGET_SAMPLE_RATE,
        )
        for frame in container.decode(audio=0):
            resampled = resampler.resample(frame)
            frames_list = resampled if isinstance(resampled, list) else [resampled]
            for rframe in frames_list:
                if rframe is not None:
                    arr = np.asarray(rframe.to_ndarray(), dtype=np.float32).reshape(-1)
                    if arr.size > 0:
                        pcm_chunks.append(arr)
        flushed = resampler.resample(None)
        flushed_list = flushed if isinstance(flushed, list) else [flushed]
        for rframe in flushed_list:
            if rframe is not None:
                arr = np.asarray(rframe.to_ndarray(), dtype=np.float32).reshape(-1)
                if arr.size > 0:
                    pcm_chunks.append(arr)
    if not pcm_chunks:
        raise RuntimeError("PyAV decoded 0 audio samples from payload")
    return np.concatenate(pcm_chunks).astype(np.float32, copy=False)


async def decode_audio_bytes_to_16k_mono(audio_bytes: bytes) -> npt.NDArray[np.float32]:
    """Decode WAV or MP3 (`edge_tts`) bytes into `16,000 Hz` mono `float32` PCM (`ffmpeg` or `PyAV`)."""
    if not audio_bytes:
        raise ValueError("Cannot decode empty audio payload")
    if audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        return _decode_wav_bytes_to_16k_mono(audio_bytes)

    ffmpeg_err: str | None = None
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin is not None:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-f",
            "f32le",
            "-ac",
            "1",
            "-ar",
            str(TARGET_SAMPLE_RATE),
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_bytes, err_bytes = await proc.communicate(audio_bytes)
        if proc.returncode == 0 and out_bytes:
            return np.frombuffer(out_bytes, dtype=np.float32).copy()
        ffmpeg_err = f"rc={proc.returncode}: {err_bytes.decode('utf-8', errors='replace').strip()}"

    try:
        return await asyncio.to_thread(_decode_with_pyav_sync, audio_bytes)
    except Exception as av_exc:
        raise RuntimeError(
            f"Compressed audio decode failed (ffmpeg={ffmpeg_err!r}, pyav={av_exc!r})"
        ) from av_exc


async def synthesize_edge_tts_bytes(text: str, voice: str, rate: str) -> bytes:
    """Synthesize Mandarin speech asynchronously via `edge_tts` with 3-attempt retry."""
    edge_tts_mod: Any = importlib.import_module("edge_tts")
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            comm = edge_tts_mod.Communicate(text=text, voice=voice, rate=rate)
            chunks: list[bytes] = []
            async for item in comm.stream():
                if isinstance(item, dict) and item.get("type") == "audio":
                    data = item.get("data")
                    if isinstance(data, bytes | bytearray):
                        chunks.append(bytes(data))
            audio = b"".join(chunks)
            if audio:
                return audio
            raise RuntimeError("edge_tts returned 0 audio bytes")
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                await asyncio.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"edge_tts synthesis failed after 3 attempts: {last_exc}") from last_exc


class FasterWhisperZeroHotwordTranscriber:
    """`faster-whisper` transcriber enforcing `initial_prompt=None, hotwords=None` + CPU `int8` fallback."""

    def __init__(
        self,
        *,
        model_name: str = "Systran/faster-whisper-medium",
        device: str = "cuda",
        compute_type: str = "float16",
    ) -> None:
        self._model_name = model_name
        self._device = device
        self._compute_type = compute_type
        fw_mod: Any = importlib.import_module("faster_whisper")
        try:
            self._model: Any = fw_mod.WhisperModel(
                model_name,
                device=device,
                compute_type=compute_type,
            )
        except Exception as exc:
            if device == "cpu":
                raise
            print(
                f"[MindWeave Step B1] WARNING: faster-whisper {device}/{compute_type} init failed "
                f"({type(exc).__name__}: {exc}); falling back to CPU int8...",
                file=sys.stderr,
            )
            self._device = "cpu"
            self._compute_type = "int8"
            self._model = fw_mod.WhisperModel(
                model_name,
                device="cpu",
                compute_type="int8",
            )

    def _run_transcribe_once(self, pcm_16k: npt.NDArray[np.float32]) -> str:
        segments, _info = self._model.transcribe(
            pcm_16k,
            language="zh",
            beam_size=3,
            vad_filter=True,
            initial_prompt=None,
            hotwords=None,
            condition_on_previous_text=False,
        )
        parts = [str(seg.text).strip() for seg in segments if str(seg.text).strip()]
        return " ".join(parts).strip()

    def __call__(
        self,
        pcm_16k: npt.NDArray[np.float32],
        *,
        initial_prompt: str | None = None,
        hotwords: str | None = None,
    ) -> str:
        if initial_prompt is not None or hotwords is not None:
            raise ValueError(
                "Zero-hotword acoustic round-trip strictly forbids initial_prompt or hotwords!"
            )
        try:
            return self._run_transcribe_once(pcm_16k)
        except Exception as exc:
            if self._device == "cpu":
                raise
            print(
                f"[MindWeave Step B1] WARNING: faster-whisper {self._device} execution failed "
                f"({type(exc).__name__}: {exc}); switching to CPU int8 and retrying...",
                file=sys.stderr,
            )
            fw_mod: Any = importlib.import_module("faster_whisper")
            self._model = None
            gc.collect()
            self._device = "cpu"
            self._compute_type = "int8"
            self._model = fw_mod.WhisperModel(
                self._model_name,
                device="cpu",
                compute_type="int8",
            )
            return self._run_transcribe_once(pcm_16k)

    def close(self) -> None:
        self._model = None
        gc.collect()


def _load_acoustic_cache(cache_path: Path | None) -> dict[str, dict[str, Any]]:
    if cache_path is None or not cache_path.is_file():
        return {}
    cached: dict[str, dict[str, Any]] = {}
    for line in cache_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if isinstance(row, dict) and isinstance(row.get("candidate_id"), str):
            cached[row["candidate_id"]] = row
    return cached


ALL_SPLITS: tuple[SplitLiteral, ...] = ("train", "val", "holdout")


def _read_split_candidates_sync(split_file: Path) -> list[PreArchiveCandidate] | None:
    if not split_file.is_file():
        return None
    return [
        PreArchiveCandidate.model_validate_json(ln)
        for ln in split_file.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]


def _atomic_write_split_candidates_sync(
    split_file: Path,
    rows: list[PreArchiveCandidate],
) -> None:
    tmp_split = split_file.with_suffix(".jsonl.tmp")
    tmp_split.write_text(
        "\n".join(c.model_dump_json() for c in rows) + "\n",
        encoding="utf-8",
    )
    tmp_split.replace(split_file)


def _append_cache_line_sync(cache_path: Path, entry: dict[str, Any]) -> None:
    with cache_path.open("a", encoding="utf-8") as cfh:
        cfh.write(json.dumps(entry, ensure_ascii=False) + "\n")


async def run_acoustic_asr_roundtrip(
    *,
    bundle_dir: Path,
    cache_path: Path | None = None,
    whisper_model: str = "Systran/faster-whisper-medium",
    device: str = "cuda",
    compute_type: str = "float16",
    concurrency: int = 24,
    max_fallback_ratio: float = 0.25,
    tts_fn: TtsCallable | None = None,
    asr_fn: AsrCallable | None = None,
) -> AcousticRoundtripSummary:
    """Run TTS -> room reverb/noise (`6..16 dB`) -> zero-hotword ASR across all `T1` candidates."""
    candidates_dir = bundle_dir / "candidates"
    has_dir = await asyncio.to_thread(candidates_dir.is_dir)
    if not has_dir:
        raise FileNotFoundError(f"Candidates directory not found: {candidates_dir}")

    active_tts = synthesize_edge_tts_bytes if tts_fn is None else tts_fn
    owns_whisper = asr_fn is None
    whisper_inst: FasterWhisperZeroHotwordTranscriber | None = None
    if owns_whisper:
        whisper_inst = FasterWhisperZeroHotwordTranscriber(
            model_name=whisper_model,
            device=device,
            compute_type=compute_type,
        )
        active_asr: AsrCallable = whisper_inst
    else:
        assert asr_fn is not None
        active_asr = asr_fn

    cached = await asyncio.to_thread(_load_acoustic_cache, cache_path)
    if cache_path is not None:
        await asyncio.to_thread(cache_path.parent.mkdir, parents=True, exist_ok=True)
    cache_lock = asyncio.Lock()
    asr_lock = asyncio.Lock()
    sem = asyncio.Semaphore(max(1, concurrency))

    total_t1 = 0
    cache_hits = 0
    acoustic_ok = 0
    fallback_cnt = 0
    logged_first_error = False
    snr_values: list[float] = []

    async def _process_t1(seq_idx: int, cand: PreArchiveCandidate) -> PreArchiveCandidate:
        nonlocal total_t1, cache_hits, acoustic_ok, fallback_cnt, logged_first_error
        cid = cand.candidate_id
        clean_script = (cand.clean_speech_script or cand.input_text).strip()

        if cid in cached:
            hit = cached[cid]
            total_t1 += 1
            cache_hits += 1
            mode = str(hit.get("acoustic_mode", "tts_noise_whisper"))
            if mode == "fallback_phonetic":
                fallback_cnt += 1
            else:
                acoustic_ok += 1
            snr_val = float(hit.get("snr_db", 10.0))
            snr_values.append(snr_val)
            new_meta = {**cand.extra_meta, **hit.get("meta_patch", {})}
            return cand.model_copy(
                update={
                    "clean_speech_script": clean_script,
                    "input_text": str(hit["transcript"]),
                    "extra_meta": new_meta,
                }
            )

        seed_int = int.from_bytes(hashlib.sha256(cid.encode("utf-8")).digest()[:4], byteorder="big")
        voice = MANDARIN_TTS_VOICES[(seq_idx * 3) % len(MANDARIN_TTS_VOICES)]
        rate_pct = 10 + (seq_idx * 7 + (seed_int % 5)) % 26  # +10% .. +35%
        rate_str = f"+{rate_pct}%"
        env_kind = ACOUSTIC_ENVIRONMENTS[seq_idx % len(ACOUSTIC_ENVIRONMENTS)]
        target_snr = round(6.5 + ((seq_idx * 11 + seed_int) % 91) * 0.1, 2)  # 6.5..15.5 dB

        async with sem:
            acoustic_mode = "tts_noise_whisper"
            transcript = ""
            measured_snr = target_snr
            try:
                raw_audio = await active_tts(clean_script, voice, rate_str)
                clean_pcm = await decode_audio_bytes_to_16k_mono(raw_audio)
                mixed_pcm, measured_snr = await asyncio.to_thread(
                    mix_ambient_noise_and_reverb,
                    clean_pcm,
                    sample_rate=TARGET_SAMPLE_RATE,
                    snr_db=target_snr,
                    environment=env_kind,
                    seed=seed_int,
                )
                async with asr_lock:
                    transcript = await asyncio.to_thread(
                        active_asr,
                        mixed_pcm,
                        initial_prompt=None,
                        hotwords=None,
                    )
                if len(transcript.strip()) < max(4, int(len(clean_script) * 0.35)):
                    boosted_snr = min(16.0, target_snr + 4.0)
                    mixed_hi, measured_snr = await asyncio.to_thread(
                        mix_ambient_noise_and_reverb,
                        clean_pcm,
                        sample_rate=TARGET_SAMPLE_RATE,
                        snr_db=boosted_snr,
                        environment=env_kind,
                        seed=seed_int + 1,
                    )
                    async with asr_lock:
                        transcript = await asyncio.to_thread(
                            active_asr,
                            mixed_hi,
                            initial_prompt=None,
                            hotwords=None,
                        )
                if not transcript.strip():
                    raise RuntimeError("ASR returned empty transcript")
            except Exception as exc:
                if not logged_first_error:
                    logged_first_error = True
                    print(
                        f"[MindWeave Step B1] WARNING: first T1 acoustic round-trip error on "
                        f"{cid} ({type(exc).__name__}: {exc}); falling back to phonetic degrade.",
                        file=sys.stderr,
                    )
                acoustic_mode = "fallback_phonetic"
                transcript = fallback_phonetic_asr_degrade(clean_script, seed=seed_int)

        meta_patch = {
            "acoustic_mode": acoustic_mode,
            "asr_voice": voice,
            "asr_rate": rate_str,
            "asr_noise_env": env_kind,
            "asr_snr_db": measured_snr,
        }
        cache_entry = {
            "candidate_id": cid,
            "transcript": transcript,
            "acoustic_mode": acoustic_mode,
            "snr_db": measured_snr,
            "meta_patch": meta_patch,
        }
        async with cache_lock:
            total_t1 += 1
            if acoustic_mode == "fallback_phonetic":
                fallback_cnt += 1
            else:
                acoustic_ok += 1
            snr_values.append(measured_snr)
            cached[cid] = cache_entry
            if cache_path is not None:
                await asyncio.to_thread(_append_cache_line_sync, cache_path, cache_entry)

        return cand.model_copy(
            update={
                "clean_speech_script": clean_script,
                "input_text": transcript,
                "extra_meta": {**cand.extra_meta, **meta_patch},
            }
        )

    try:
        for split in ALL_SPLITS:
            split_file = candidates_dir / f"{split}.jsonl"
            rows = await asyncio.to_thread(_read_split_candidates_sync, split_file)
            if rows is None:
                continue
            t1_indices = [i for i, c in enumerate(rows) if c.task_family == "T1_noisy_voice_asr"]
            if not t1_indices:
                continue

            updated_t1 = await asyncio.gather(
                *(_process_t1(seq_i, rows[r_idx]) for seq_i, r_idx in enumerate(t1_indices))
            )
            for r_idx, upd_cand in zip(t1_indices, updated_t1, strict=True):
                rows[r_idx] = upd_cand

            await asyncio.to_thread(_atomic_write_split_candidates_sync, split_file, rows)
    finally:
        if whisper_inst is not None:
            whisper_inst.close()

    if total_t1 >= 10 and (fallback_cnt / float(total_t1)) > max_fallback_ratio:
        raise RuntimeError(
            f"Acoustic ASR round-trip fallback ratio {fallback_cnt}/{total_t1} "
            f"({fallback_cnt / float(total_t1):.1%}) exceeded max_fallback_ratio={max_fallback_ratio:.0%}"
        )

    mean_snr = round(sum(snr_values) / len(snr_values), 3) if snr_values else 0.0
    return AcousticRoundtripSummary(
        bundle_dir=str(bundle_dir),
        total_t1_processed=total_t1,
        cached_hits=cache_hits,
        acoustic_roundtrip_count=acoustic_ok,
        fallback_phonetic_count=fallback_cnt,
        mean_snr_db=mean_snr,
    )


async def _async_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Step B1: Acoustic TTS -> ambient reverb/noise -> zero-hotword faster-whisper."
    )
    parser.add_argument("--bundle-dir", type=Path, required=True)
    parser.add_argument("--cache-path", type=Path, default=None)
    parser.add_argument("--whisper-model", default="Systran/faster-whisper-medium")
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--compute-type", default="float16")
    parser.add_argument("--concurrency", type=int, default=24)
    args = parser.parse_args(argv)

    summary = await run_acoustic_asr_roundtrip(
        bundle_dir=args.bundle_dir,
        cache_path=args.cache_path,
        whisper_model=args.whisper_model,
        device=args.device,
        compute_type=args.compute_type,
        concurrency=args.concurrency,
    )
    print(json.dumps(summary.model_dump(), ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_async_main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
