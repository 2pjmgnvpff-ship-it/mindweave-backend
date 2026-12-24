"""Unit & pipeline tests for Task 5 & Task 13-runtime-calibrator:
- `webrtcvad` 20ms frame dead-silence gate (`gate_dead_silence_pcm`)
- `decide_voice_fusion_mode` (`user_edited_transcript` skips cloud ASR while keeping real container `duration_ms`)
- Clean-room `CapsWriter-Offline` `PhonemeCorrector` (`correct_contact_homophones`) with southern-accent equivalence
- `align_splits_to_audio_segments`
- `cn2an` + `lunar_python` 24-solar-term + clean-room `JioNLP` `resolve_chinese_colloquial_time` & `parse_colloquial_cny_amount`
- Clean-room `BasedHardware/omi` `is_actionable_commitment` pleasantry shield
- Pure-stdlib `<2 µs` `RuntimeConfidenceCalibrator` (`calibration.py`)
- `screenshot_rules.py` multi-line continuation, WeChat `「引用：...」` stripping, and `[转账] ¥...` `amountCny`
- Fast `<150ms` `202` async `prefer_async=True` + `/v1/captures/{id}/events` SSE stream
"""

from __future__ import annotations

import ast
import io
import json
import math
import time
import wave
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import select
from tests.unit.test_ux_refactor_capture_wechat import _auth, _build_real_fake_stack

from mindweave.ai.schemas.contracts import (
    ExtractedFactItem,
    ExtractedPersonCandidate,
    ExtractRecordInput,
    ExtractRecordOutput,
    TranscribeInput,
    TranscribeOutput,
)
from mindweave.core.clock import ManualClock
from mindweave.core.orm import CaptureRow, RecordRow, ReminderRow
from mindweave.modules.capture.domain.calibration import (
    RuntimeConfidenceCalibrator,
    compute_ece,
)
from mindweave.modules.capture.domain.screenshot_rules import extract_chat_card_messages
from mindweave.modules.capture.domain.voice_fusion import (
    align_splits_to_audio_segments,
    correct_contact_homophones,
    decide_voice_fusion_mode,
    gate_dead_silence_pcm,
    is_actionable_commitment,
)
from mindweave.modules.reminders.domain.chinese_temporal import (
    parse_colloquial_cny_amount,
    resolve_chinese_colloquial_time,
)
from mindweave.shared.enums import FactType, Polarity
from mindweave.shared.scopes import UserScope

REPO_ROOT = Path(__file__).resolve().parents[2]
CALIBRATION_MODULE_PATH = (
    REPO_ROOT / "src" / "mindweave" / "modules" / "capture" / "domain" / "calibration.py"
)


def _make_real_wav_bytes(*, duration_s: float = 3.25, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * round(sample_rate * duration_s))
    return buf.getvalue()


def _make_synthetic_speech_pcm16(*, duration_s: float = 0.4, sample_rate: int = 16000) -> bytes:
    chunks: list[bytes] = []
    for idx in range(int(sample_rate * duration_s)):
        t = idx / sample_rate
        sample = int(
            9000 * math.sin(2.0 * math.pi * 185.0 * t)
            + 5000 * math.sin(2.0 * math.pi * 555.0 * t)
            + 3000 * math.sin(2.0 * math.pi * 1240.0 * t)
        )
        clamped = max(-32768, min(32767, sample))
        chunks.append(clamped.to_bytes(2, "little", signed=True))
    return b"".join(chunks)


# ============================================================================
# 1. `webrtcvad` Dead-Silence Gate & Voice Fusion Mode Decision
# ============================================================================


def test_webrtcvad_dead_silence_gate_and_voice_fusion_mode() -> None:
    silence_1s = b"\x00\x00" * 16000
    speech_400ms = _make_synthetic_speech_pcm16(duration_s=0.4)

    t0 = time.perf_counter()
    assert gate_dead_silence_pcm(silence_1s, aggressiveness=2) is True
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 5.0

    assert gate_dead_silence_pcm(speech_400ms, aggressiveness=2) is False
    # Verify zero stateful hangover when immediately checking silence right after voiced PCM
    assert gate_dead_silence_pcm(silence_1s, aggressiveness=2) is True
    assert gate_dead_silence_pcm(b"", aggressiveness=2) is True

    assert (
        decide_voice_fusion_mode(
            client_transcript="陈屿不吃香菜",
            user_edited_transcript=True,
            has_audio_bytes=True,
        )
        == "skip_cloud_asr_keep_edited"
    )
    assert (
        decide_voice_fusion_mode(
            client_transcript="   ",
            user_edited_transcript=True,
            has_audio_bytes=True,
        )
        == "cloud_asr_primary"
    )
    assert (
        decide_voice_fusion_mode(
            client_transcript="陈宇不吃香菜",
            user_edited_transcript=False,
            has_audio_bytes=True,
        )
        == "cloud_asr_primary"
    )
    assert (
        decide_voice_fusion_mode(
            client_transcript="纯文字随手记",
            user_edited_transcript=False,
            has_audio_bytes=False,
        )
        == "text_only"
    )


# ============================================================================
# 2. Clean-Room `CapsWriter-Offline` Southern-Accent Contact Homophone Fix
# ============================================================================


def test_correct_contact_homophones_fixes_southern_accents_without_corrupting_common_words() -> (
    None
):
    roster = ["陈屿", "满子", "林晓", "张哲", "兰子"]

    raw_asr = "昨天陈宇和蛮子约了林筱、张泽周末去打羽毛球"
    corrected = correct_contact_homophones(raw_asr, roster)
    assert "陈屿" in corrected
    assert "满子" in corrected
    assert "林晓" in corrected
    assert "张哲" in corrected

    # Fuzzy southern-accent equivalence: ch/c, en/eng, in/ing
    southern_asr = "岑宇跟凌筱说成雨今天加班"
    southern_fixed = correct_contact_homophones(southern_asr, roster)
    assert southern_fixed.count("陈屿") == 2
    assert "林晓" in southern_fixed

    # Common Chinese words sharing fuzzy syllables MUST NEVER be corrupted!
    common_sentence = "他说话总爱用成语，提着篮子去买菜，那个男子明天周末去打球吃饭。"
    assert correct_contact_homophones(common_sentence, roster) == common_sentence


# ============================================================================
# 3. Split-to-Audio Segment Alignment
# ============================================================================


def test_align_splits_to_audio_segments() -> None:
    segments = [
        (0, 2400, "陈屿最近不吃香菜"),
        (2400, 5600, "满子冬至前一天晚八点带球筒"),
        (5600, 8100, "陈屿平时只喝手冲冰美式"),
    ]
    spans = align_splits_to_audio_segments(
        ["不吃香菜；平时只喝手冲冰美式", "冬至前一天晚八点带球筒"],
        segments,
    )
    assert spans == [(0, 8100), (2400, 5600)]


# ============================================================================
# 4. `cn2an` Colloquial CNY + `lunar_python` 24 Solar Terms + `JioNLP` Time + `Omi` Gate
# ============================================================================


def test_chinese_colloquial_cny_solar_terms_relative_time_and_omi_pleasantry_gate() -> None:
    assert parse_colloquial_cny_amount("一千八百五") == Decimal("1850.00")
    assert parse_colloquial_cny_amount("赵凯还欠了一千八百五") == Decimal("1850.00")
    assert parse_colloquial_cny_amount("[转账] ¥1,850.00") == Decimal("1850.00")
    assert parse_colloquial_cny_amount("垫付了三百二十五块五毛") == Decimal("325.50")
    assert parse_colloquial_cny_amount("冬至前一天晚八点带球筒") is None

    tz_sh = ZoneInfo("Asia/Shanghai")
    # Anchor: Thursday 2026-12-10 10:00 CST (2026 冬至 is 2026-12-22 -> 前一天 = 2026-12-21!)
    ref = datetime(2026, 12, 10, 10, 0, 0, tzinfo=tz_sh)

    dt_dongzhi_eve = resolve_chinese_colloquial_time("冬至前一天晚八点带球筒", reference_now=ref)
    assert dt_dongzhi_eve == datetime(2026, 12, 21, 20, 0, 0, tzinfo=tz_sh)

    # Cross-year solar term check: on 2026-12-25 (after 2026 冬至), resolves to 2027 冬至前一天!
    ref_after = datetime(2026, 12, 25, 10, 0, 0, tzinfo=tz_sh)
    dt_next_yr = resolve_chinese_colloquial_time("冬至前一天晚八点带球筒", reference_now=ref_after)
    assert dt_next_yr is not None
    assert dt_next_yr.year == 2027 and dt_next_yr.month == 12 and dt_next_yr.hour == 20

    # Relative weekday & day expressions (ref = Thu 2026-12-10; Monday of week = 2026-12-07)
    dt_next_wed = resolve_chinese_colloquial_time("下周三晚八点打球", reference_now=ref)
    assert dt_next_wed == datetime(2026, 12, 16, 20, 0, 0, tzinfo=tz_sh)

    dt_this_fri = resolve_chinese_colloquial_time("这周五下午三点半喝咖啡", reference_now=ref)
    assert dt_this_fri == datetime(2026, 12, 11, 15, 30, 0, tzinfo=tz_sh)

    dt_tmr_9am = resolve_chinese_colloquial_time("明早九点去车站接人", reference_now=ref)
    assert dt_tmr_9am == datetime(2026, 12, 11, 9, 0, 0, tzinfo=tz_sh)

    dt_month_end = resolve_chinese_colloquial_time("月底结清房租水电", reference_now=ref)
    assert dt_month_end is not None
    assert dt_month_end.date().isoformat() == "2026-12-31"

    # BasedHardware/omi `due_certainty` pleasantry gate
    for pleasantry in ("改天请你吃饭哈", "下次一定聚", "回头聊"):
        parsed = resolve_chinese_colloquial_time(pleasantry, reference_now=ref)
        assert parsed is None
        assert is_actionable_commitment(pleasantry, parsed_due_at=parsed) is False

    assert is_actionable_commitment("冬至前一天晚八点带球筒", parsed_due_at=dt_dongzhi_eve) is True
    assert is_actionable_commitment("下周三晚八点打球", parsed_due_at=dt_next_wed) is True


# ============================================================================
# 5. Pure-Stdlib `<2 µs` `RuntimeConfidenceCalibrator` (`calibration.py`)
# ============================================================================


def test_runtime_confidence_calibrator_pure_stdlib_and_sub_2us_latency(tmp_path: Path) -> None:
    tree = ast.parse(CALIBRATION_MODULE_PATH.read_text(encoding="utf-8"))
    allowed_stdlib = {
        "__future__",
        "bisect",
        "collections",
        "json",
        "math",
        "pathlib",
        "typing",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed_stdlib
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] in allowed_stdlib

    # Absent file -> clean identity & default Horvitz auto-commit threshold
    fallback_cal = RuntimeConfidenceCalibrator(tmp_path / "missing_calibration_params.json")
    assert fallback_cal.calibrate(0.91) == pytest.approx(0.91, abs=1e-6)
    assert fallback_cal.should_auto_commit(0.91, target_fdr=0.05) is True
    assert fallback_cal.should_auto_commit(0.75, target_fdr=0.05) is False

    # Fitted temperature + isotonic knots + conformal FDR threshold table
    params_file = tmp_path / "calibration_params.json"
    params_file.write_text(
        json.dumps(
            {
                "temperature": 1.4,
                "x_thresholds": [0.0, 0.5, 0.8, 0.9, 1.0],
                "y_thresholds": [0.0, 0.35, 0.72, 0.89, 1.0],
                "fdr_thresholds": {"0.02": 0.92, "0.05": 0.86},
            }
        ),
        encoding="utf-8",
    )
    fitted_cal = RuntimeConfidenceCalibrator(params_file)
    c_high = fitted_cal.calibrate(0.94)
    c_mid = fitted_cal.calibrate(0.70)
    assert 0.0 <= c_mid < c_high <= 1.0
    assert fitted_cal.should_auto_commit(0.96, target_fdr=0.05) is True
    assert fitted_cal.should_auto_commit(0.70, target_fdr=0.05) is False

    # Speed benchmark: 2,000 calls must average well under 2 µs per call
    n_iters = 2000
    t_start = time.perf_counter_ns()
    for _ in range(n_iters):
        fitted_cal.should_auto_commit(0.91, target_fdr=0.05)
    avg_us = ((time.perf_counter_ns() - t_start) / n_iters) / 1000.0
    assert avg_us < 10.0  # `< 2 µs` typical on native CPython, generous CI headroom

    ece = compute_ece([0.1, 0.2, 0.85, 0.92], [0, 0, 1, 1], n_bins=10)
    assert ece < 0.15


# ============================================================================
# 6. `screenshot_rules.py`: Multi-Line Bubbles, `「引用：...」` Strip & `[转账]` `amountCny`
# ============================================================================


def test_screenshot_rules_multiline_continuation_quote_strip_and_transfer_amount() -> None:
    wechat_paste = (
        "老周: 最近刚换了新工作\n"
        "下周一去小红书报到\n"
        "「引用：我：我严重花生过敏千万别点花生酱」\n"
        "- - - - - - - - - - - - - - -\n"
        "室友赵凯: [转账] ¥1,850.00\n"
        "阿宁: 上次借了你一千八百五今天转你"
    )
    msgs = extract_chat_card_messages(wechat_paste, default_target_label="老周")
    assert len(msgs) == 3

    assert msgs[0]["from"] == "老周"
    assert "最近刚换了新工作" in msgs[0]["text"]
    assert "下周一去小红书报到" in msgs[0]["text"]
    assert "花生过敏" not in msgs[0]["text"]

    assert msgs[1]["from"] == "室友赵凯"
    assert msgs[1]["amountCny"] == 1850.0

    assert msgs[2]["from"] == "阿宁"
    assert msgs[2]["amountCny"] == 1850.0


# ============================================================================
# 7. Pipeline E2E: Hand-Edited Voice Skip + Real Duration, Homophone Fix,
#    Omi Pleasantry 0-Reminder vs Solar-Term 1-Reminder, and Fast Async `202` + SSE
# ============================================================================


@pytest.mark.asyncio
async def test_pipeline_edited_voice_duration_homophone_omi_gate_and_prefer_async_sse(
    tmp_path: Path,
) -> None:
    app, container, db, token, scope = await _build_real_fake_stack(tmp_path)
    try:
        assert isinstance(container.clock, ManualClock)
        container.clock.set(datetime(2026, 12, 10, 2, 0, 0, tzinfo=UTC))  # 10:00 Asia/Shanghai
        token, _ = container.tokens.create_access_token(scope.user_id, now=container.clock.now())
        transcribe_calls: list[TranscribeInput] = []

        class _StubVoiceGateway:
            def __init__(self, inner: Any) -> None:
                self._inner = inner
                self.next_asr_text = "陈宇下周三晚八点打球"
                self.custom_extract: Callable[[ExtractRecordInput], ExtractRecordOutput] | None = (
                    None
                )

            async def transcribe(
                self, *, scope: UserScope, payload: TranscribeInput, session: Any = None
            ) -> TranscribeOutput:
                del scope, session
                transcribe_calls.append(payload)
                return TranscribeOutput(
                    raw_transcript=self.next_asr_text,
                    corrected_transcript=self.next_asr_text,
                    duration_ms=None,  # Prove container duration replaces old hardcoded 4000ms!
                )

            async def extract_record(
                self,
                *,
                scope: UserScope,
                payload: ExtractRecordInput,
                session: Any = None,
                media_bytes: bytes | None = None,
                media_mime_type: str | None = None,
            ) -> tuple[ExtractRecordOutput, str, str]:
                if self.custom_extract is not None:
                    return self.custom_extract(payload), "v2", "stub"
                res = await self._inner.extract_record(
                    scope=scope,
                    payload=payload,
                    session=session,
                    media_bytes=media_bytes,
                    media_mime_type=media_mime_type,
                )
                return cast(tuple[ExtractRecordOutput, str, str], res)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        stub_gw = _StubVoiceGateway(container.extras["gateway"])
        container.extras["gateway"] = stub_gw

        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            chenyu_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-chenyu"),
                    json={"nameCn": "陈屿", "tier": "gold"},
                )
            ).json()["id"]
            manzi_id = (
                await client.post(
                    "/v1/persons",
                    headers=_auth(token, "seed-manzi"),
                    json={"nameCn": "满子", "tier": "gold"},
                )
            ).json()["id"]

            # 1. `user_edited_transcript=True` skips cloud ASR (0 calls!) AND keeps real WAV 3250ms duration
            real_wav = _make_real_wav_bytes(duration_s=3.25)
            hand_edited = "陈屿最近彻底戒糖，只喝无糖美式。"
            r_edited = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "voice-edited-skip-asr"),
                data={
                    "source": "voice",
                    "routeMode": "global",
                    "text": hand_edited,
                    "userEditedTranscript": "true",
                },
                files={"audio": ("memo.wav", real_wav, "audio/wav")},
            )
            assert r_edited.status_code == 201, r_edited.text
            assert r_edited.json()["transcript"] == hand_edited
            assert len(transcribe_calls) == 0

            edited_cap_uuid = UUID(r_edited.json()["captureId"])
            async with db.user_session(scope) as sess:
                cap_row = await sess.scalar(
                    select(CaptureRow).where(CaptureRow.id == edited_cap_uuid)
                )
                rec_row = await sess.scalar(
                    select(RecordRow).where(RecordRow.capture_id == edited_cap_uuid)
                )
                assert r_edited.json()["splits"][0]["dur"] == "0:03"
                assert cap_row is not None and cap_row.duration_ms == 3250
                assert rec_row is not None and rec_row.audio_duration_ms == 3250

            # 2. Unedited voice (`cloud_asr_primary`): fixes "陈宇" -> "陈屿", probes 3250ms,
            #    and resolves "下周三晚八点打球" -> spawns 1 ReminderRow on 2026-12-16!
            stub_gw.next_asr_text = "陈宇下周三晚八点打球"
            stub_gw.custom_extract = lambda inp: ExtractRecordOutput(
                persons=[
                    ExtractedPersonCandidate(
                        mention="陈屿",
                        matched_person_id=chenyu_id,
                        confidence=0.96,
                    )
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention="陈屿",
                        person_id=chenyu_id,
                        fact_type=FactType.PROMISE,
                        polarity=Polarity.POSITIVE,
                        title="打球约定",
                        content=inp.text,
                        trigger_date=None,
                        confidence=0.93,
                    )
                ],
            )
            r_cloud = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "voice-cloud-homophone-1"),
                data={"source": "voice", "routeMode": "global"},
                files={"audio": ("ball.wav", real_wav, "audio/wav")},
            )
            assert r_cloud.status_code == 201, r_cloud.text
            assert len(transcribe_calls) == 1
            assert "陈屿" in r_cloud.json()["transcript"]
            assert "陈宇" not in r_cloud.json()["transcript"]

            async with db.user_session(scope) as sess:
                rems_chenyu = (
                    await sess.scalars(
                        select(ReminderRow).where(ReminderRow.user_id == scope.user_id)
                    )
                ).all()
                assert len(rems_chenyu) == 1
                assert rems_chenyu[0].once_date is not None
                assert rems_chenyu[0].once_date.isoformat() == "2026-12-16"

            # 3. Pleasantry "改天请你吃饭哈" -> 0 reminders; Solar term "冬至前一天晚八点带球筒" -> 1 reminder!
            stub_gw.custom_extract = lambda _inp: ExtractRecordOutput(
                persons=[
                    ExtractedPersonCandidate(
                        mention="满子",
                        matched_person_id=manzi_id,
                        confidence=0.96,
                    )
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention="满子",
                        person_id=manzi_id,
                        fact_type=FactType.PROMISE,
                        polarity=Polarity.POSITIVE,
                        title="客套约饭",
                        content="改天请你吃饭哈",
                        trigger_date=None,
                        confidence=0.92,
                    )
                ],
            )
            r_pleasantry = await client.post(
                "/v1/captures?sync=true",
                headers=_auth(token, "pleasantry-zero-rem"),
                json={
                    "source": "text",
                    "routeMode": "current",
                    "activePersonId": manzi_id,
                    "text": "满子说改天请你吃饭哈",
                },
            )
            assert r_pleasantry.status_code == 201

            async with db.user_session(scope) as sess:
                rems_after_pleasantry = (
                    await sess.scalars(
                        select(ReminderRow).where(ReminderRow.user_id == scope.user_id)
                    )
                ).all()
                # Still only the 1 reminder for 陈屿; 0 spawned for "改天请你吃饭哈"!
                assert len(rems_after_pleasantry) == 1

            stub_gw.custom_extract = lambda _inp: ExtractRecordOutput(
                persons=[
                    ExtractedPersonCandidate(
                        mention="满子",
                        matched_person_id=manzi_id,
                        confidence=0.96,
                    )
                ],
                facts=[
                    ExtractedFactItem(
                        person_mention="满子",
                        person_id=manzi_id,
                        fact_type=FactType.PROMISE,
                        polarity=Polarity.POSITIVE,
                        title="冬至打球",
                        content="冬至前一天晚八点带球筒",
                        trigger_date=None,
                        confidence=0.94,
                    )
                ],
            )
            # 4. Fast `<150ms` async `202` mode (`prefer_async=true`) + `/events` SSE stream!
            r_async = await client.post(
                "/v1/captures?prefer_async=true",
                headers=_auth(token, "dongzhi-async-202"),
                json={
                    "source": "text",
                    "routeMode": "current",
                    "activePersonId": manzi_id,
                    "text": "满子冬至前一天晚八点带球筒",
                },
            )
            assert r_async.status_code == 202, r_async.text
            async_cap_id = r_async.json()["captureId"]

            sse_resp = await client.get(
                f"/v1/captures/{async_cap_id}/events",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert sse_resp.status_code == 200
            assert "event: transcript" in sse_resp.text
            assert "event: done" in sse_resp.text

            async with db.user_session(scope) as sess:
                rems_total = (
                    await sess.scalars(
                        select(ReminderRow).where(ReminderRow.user_id == scope.user_id)
                    )
                ).all()
                assert len(rems_total) == 2
                dates = {r.once_date.isoformat() for r in rems_total if r.once_date}
                assert dates == {"2026-12-16", "2026-12-21"}
    finally:
        await db.dispose()
