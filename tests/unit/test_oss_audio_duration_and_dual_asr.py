"""Unit tests for in-memory OSS audio duration probing (`tinytag` + `ebmlite`),
`filetype` magic-byte normalization (`video/webm -> audio/webm`, `audio/x-wav -> audio/wav`),
and Organ-3 ASR hotword & segment plumbing (Task 4)."""

from __future__ import annotations

import ast
import io
import wave
from pathlib import Path
from typing import Any

import ebmlite
import pytest

from mindweave.ai.adapters.base import AdapterCallRequest
from mindweave.ai.adapters.gemini import GeminiAdapter
from mindweave.modules.capture.domain.audio_duration import probe_audio_duration_ms
from mindweave.modules.capture.domain.media_sniffer import (
    InvalidMediaFormatError,
    sniff_audio_magic,
    validate_and_sniff_audio,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
AUDIO_DURATION_PATH = (
    REPO_ROOT / "src" / "mindweave" / "modules" / "capture" / "domain" / "audio_duration.py"
)


def _make_wav_bytes(*, duration_s: float = 2.35, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    frame_count = round(sample_rate * duration_s)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * frame_count)
    return buf.getvalue()


def _mp4_box(box_type: bytes, payload: bytes) -> bytes:
    return (len(payload) + 8).to_bytes(4, "big") + box_type + payload


def _make_m4a_bytes(*, duration_ms: int = 3750, timescale: int = 1000) -> bytes:
    duration_ticks = round((duration_ms / 1000.0) * timescale)
    ftyp = _mp4_box(b"ftyp", b"M4A " + (0).to_bytes(4, "big") + b"M4A mp42isom")
    mvhd_v0 = (
        b"\x00\x00\x00\x00"
        + (0).to_bytes(4, "big")
        + (0).to_bytes(4, "big")
        + timescale.to_bytes(4, "big")
        + duration_ticks.to_bytes(4, "big")
        + b"\x00" * 80
    )
    moov = _mp4_box(b"moov", _mp4_box(b"mvhd", mvhd_v0))
    return ftyp + moov


def _make_flac_bytes(*, sample_rate: int = 48000, total_samples: int = 96000) -> bytes:
    # FLAC header: "fLaC" + metadata block header (last-block=1, type=0 STREAMINFO, len=34)
    block_header = bytes([0x80, 0x00, 0x00, 34])
    min_max_block = (4096).to_bytes(2, "big") + (4096).to_bytes(2, "big")
    min_max_frame = (0).to_bytes(3, "big") + (0).to_bytes(3, "big")
    # 20 bits sample_rate | 3 bits (channels-1=0) | 5 bits (bps-1=15) | 36 bits total_samples = 64 bits
    packed_64 = (
        ((sample_rate & 0xFFFFF) << 44) | (0 << 41) | (15 << 36) | (total_samples & 0xFFFFFFFFF)
    )
    streaminfo = min_max_block + min_max_frame + packed_64.to_bytes(8, "big") + (b"\x00" * 16)
    return b"fLaC" + block_header + streaminfo


def _make_simple_block(*, track_number: int = 1, relative_timecode_ms: int = 0) -> bytes:
    vint_track = bytes([0x80 | (track_number & 0x7F)])
    rel_tc = int(relative_timecode_ms).to_bytes(2, "big", signed=True)
    return vint_track + rel_tc + b"\x80\x00\x00"


def _make_webm_bytes(
    *,
    header_duration: float | None,
    timecode_scale: int = 1_000_000,
    clusters: list[tuple[int, list[int]]] | None = None,
) -> bytes:
    schema = ebmlite.loadSchema("matroska.xml")
    info_dict: dict[str, Any] = {"TimecodeScale": timecode_scale}
    if header_duration is not None:
        info_dict["Duration"] = float(header_duration)

    segment_children: list[dict[str, Any]] = [{"Info": [info_dict]}]
    for cluster_tc, block_offsets in clusters or []:
        cluster_dict: dict[str, Any] = {"Timecode": cluster_tc}
        if block_offsets:
            cluster_dict["SimpleBlock"] = [
                _make_simple_block(relative_timecode_ms=off) for off in block_offsets
            ]
        segment_children.append({"Cluster": [cluster_dict]})

    ebml_tree = {
        "EBML": [
            {
                "EBMLVersion": 1,
                "EBMLReadVersion": 1,
                "EBMLMaxIDLength": 4,
                "EBMLMaxSizeLength": 8,
                "DocType": "webm",
                "DocTypeVersion": 4,
                "DocTypeReadVersion": 2,
            }
        ],
        "Segment": segment_children,
    }
    return bytes(schema.encodes(ebml_tree))


def test_audio_duration_module_uses_zero_struct_unpack_and_zero_tempfile() -> None:
    src = AUDIO_DURATION_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_names.add(node.module.split(".")[0])

    assert "struct" not in imported_names
    assert "tempfile" not in imported_names
    assert "struct.unpack" not in src


def test_probe_audio_duration_ms_across_wav_m4a_flac_and_streaming_webm() -> None:
    wav_bytes = _make_wav_bytes(duration_s=2.35)
    assert probe_audio_duration_ms(wav_bytes, "audio/wav") == 2350

    m4a_bytes = _make_m4a_bytes(duration_ms=3750)
    assert probe_audio_duration_ms(m4a_bytes, "audio/mp4") == 3750

    flac_bytes = _make_flac_bytes(sample_rate=48000, total_samples=96000)
    assert probe_audio_duration_ms(flac_bytes, "audio/flac") == 2000

    # WebM with explicit Segment -> Info -> Duration * TimecodeScale
    webm_with_header = _make_webm_bytes(header_duration=4850.0, timecode_scale=1_000_000)
    assert probe_audio_duration_ms(webm_with_header, "audio/webm") == 4850

    # Browser MediaRecorder streaming WebM where Info.Duration is ABSENT:
    # falls back to max(Cluster.Timecode + SimpleBlock_offset) = 3000 + 2450 = 5450 ms
    streaming_webm = _make_webm_bytes(
        header_duration=None,
        timecode_scale=1_000_000,
        clusters=[(0, [0, 600, 1200]), (3000, [0, 1100, 2450])],
    )
    assert probe_audio_duration_ms(streaming_webm, "audio/webm") == 5450

    # Truncated synthetic 28-byte stub never crashes
    assert probe_audio_duration_ms(b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81stub", "audio/webm") == 0
    assert probe_audio_duration_ms(b"", "audio/webm") == 0


def test_filetype_sniffer_normalizes_video_webm_and_x_wav_and_rejects_non_audio() -> None:
    real_webm = _make_webm_bytes(header_duration=1200.0)
    assert sniff_audio_magic(real_webm) == ("audio/webm", "webm")

    real_wav = _make_wav_bytes(duration_s=0.25)
    assert sniff_audio_magic(real_wav) == ("audio/wav", "wav")

    real_flac = _make_flac_bytes()
    info_flac = validate_and_sniff_audio(real_flac, max_bytes=1024 * 1024)
    assert info_flac.mime_type == "audio/flac"
    assert info_flac.extension == "flac"

    real_m4a = _make_m4a_bytes(duration_ms=1500)
    assert sniff_audio_magic(real_m4a) == ("audio/mp4", "m4a")

    with pytest.raises(InvalidMediaFormatError):
        sniff_audio_magic(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRnot-audio")


@pytest.mark.asyncio
async def test_gemini_transcribe_1_injects_friend_roster_hotwords_and_parses_segments() -> None:
    captured_calls: list[dict[str, Any]] = []

    class _FakeModelsApi:
        async def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
            captured_calls.append({"model": model, "contents": contents, "config": config})

            class _Usage:
                prompt_token_count = 120
                candidates_token_count = 45
                thoughts_token_count = 0

            class _Resp:
                text = (
                    '{"segments": ['
                    '{"start_ms": 0, "end_ms": 2100, "speaker": "Speaker 1", "text": "陈屿不能吃香菜"},'
                    '{"start_ms": 2100, "end_ms": 4850, "speaker": "Speaker 1", "text": "满子冬至前一天晚八点带球筒"}'
                    "]}"
                )
                usage_metadata = _Usage()

            return _Resp()

    class _FakeAio:
        models = _FakeModelsApi()

    class _FakeGenaiClient:
        aio = _FakeAio()

    adapter = GeminiAdapter(api_key="test-key", client=_FakeGenaiClient())
    webm_bytes = _make_webm_bytes(header_duration=4850.0)
    resp = await adapter.complete(
        AdapterCallRequest(
            task="transcribe_voice",
            model="gemini-transcribe-1",
            prompt="请转写此段语音",
            media_bytes=webm_bytes,
            media_mime_type="audio/webm",
            custom_vocabulary=("陈屿", "满子", "阿宁"),
        )
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["model"] == "gemini-transcribe-1"
    atc = getattr(captured_calls[0]["config"], "audio_transcription_config", None)
    assert atc is not None
    assert list(atc.custom_vocabulary or []) == ["陈屿", "满子", "阿宁"]
    assert atc.diarization is True
    assert atc.word_timestamp is True
    assert len(resp.transcript_segments) == 2
    assert resp.transcript_segments[0].start_ms == 0
    assert resp.transcript_segments[0].end_ms == 2100
    assert "陈屿" in resp.transcript_segments[0].text
    assert resp.transcript_segments[1].end_ms == 4850


@pytest.mark.asyncio
async def test_openai_compatible_qwen3_asr_flash_sends_base64_input_audio_and_parses_emotion() -> (
    None
):
    import json as _json

    import httpx

    from mindweave.ai.adapters.openai_compatible import OpenAICompatibleAdapter

    outbound_payloads: list[dict[str, Any]] = []

    def _mock_handler(req: httpx.Request) -> httpx.Response:
        outbound_payloads.append(_json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "model": "qwen3-asr-flash",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "满子说最近搬家太累了",
                            "annotations": [
                                {
                                    "start_ms": 120,
                                    "end_ms": 3480,
                                    "text": "满子说最近搬家太累了",
                                    "emotion": "sad",
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 95, "completion_tokens": 18},
            },
        )

    adapter = OpenAICompatibleAdapter(
        provider_name="dashscope",
        api_key="test-cn-key",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        transport=httpx.MockTransport(_mock_handler),
    )
    wav_bytes = _make_wav_bytes(duration_s=1.2)
    resp = await adapter.complete(
        AdapterCallRequest(
            task="transcribe_voice",
            model="qwen3-asr-flash",
            prompt="请准确转写录音内容",
            media_bytes=wav_bytes,
            media_mime_type="audio/wav",
            custom_vocabulary=("陈屿", "满子"),
        )
    )

    assert len(outbound_payloads) == 1
    sent_msgs = outbound_payloads[0]["messages"]
    assert sent_msgs[0]["role"] == "system"
    assert "陈屿" in sent_msgs[0]["content"] and "满子" in sent_msgs[0]["content"]
    user_parts = sent_msgs[1]["content"]
    audio_part = next(p for p in user_parts if p["type"] == "input_audio")
    assert audio_part["input_audio"]["data"].startswith("data:audio/wav;base64,")
    assert "http://" not in audio_part["input_audio"]["data"]
    assert "https://" not in audio_part["input_audio"]["data"]

    assert resp.text == "满子说最近搬家太累了"
    assert len(resp.transcript_segments) == 1
    assert resp.transcript_segments[0].emotion == "sad"
    assert resp.transcript_segments[0].start_ms == 120
    assert resp.transcript_segments[0].end_ms == 3480
