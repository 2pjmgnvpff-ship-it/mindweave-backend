"""Unit tests for the MindWeave Raw Multi-Modal Inbox Drill, Photo-Back Ticket Pairing,
Silver Shield Zero-Photo Boundary Guard, Bi-Temporal Reversal, and 10/10 Anti-AI-Slop Audit.
"""

from __future__ import annotations

import json
import re
import statistics
from pathlib import Path

from PIL import Image

from mindweave.modules.capture.application.inbox_drill import run_raw_inbox_drill
from mindweave.modules.capture.domain.photo_ticket import (
    build_photo_ticket_metadata,
    format_clip_duration,
    parse_ticket_date_parts,
    resolve_back_source_label,
)
from mindweave.modules.people.domain.copy_policy import (
    FORBIDDEN_UI_DEV_PHRASES,
    MAX_CONTEXT_SUB_LEN,
    MAX_NAME_CN_LEN,
    MAX_ROLE_TAG_LEN,
    MAX_SHORT_MEMO_LEN,
    validate_css_object_position,
    validate_face_zone,
)
from mindweave.shared.enums import Tier

REPO_ROOT = Path(__file__).resolve().parents[2]
CORPUS_PATH = REPO_ROOT / "tests" / "fixtures" / "raw_inbox_youth_corpus.json"
EVAL_PATH = REPO_ROOT / "tests" / "fixtures" / "eval_youth_friendship_v2.jsonl"
ASSETS_DIR = REPO_ROOT / "src" / "mindweave" / "webapp" / "assets" / "v16"
SEED_BUNDLE_PATH = ASSETS_DIR / "seed_bundle.json"

AI_SLOP_PHRASES = (
    "岁月静好",
    "温柔以待",
    "双向奔赴",
    "情绪价值",
    "治愈瞬间",
    "人间烟火",
    "满眼星辰",
    "灵魂契合",
    "不负韶华",
    "如约而至",
    "娓娓道来",
    "轻声哄一句",
    "笑盈盈",
    "贴心守护",
    "岁月温柔",
    "暖桌瓷壶",
    "夜话柔光",
    "午后日光",
    "清晨纱帘",
    "系统自动归档",
    "AI 提炼卡片",
    "温情伴读",
    "不卑不亢",
)

MEMO_KEYWORDS = (
    "备忘",
    "前发",
    "交入园",
    "切图规范",
    "水电表",
    "转房租",
    "保留回单",
    "提前买",
    "提前 1 天",
    "提前 7 天",
    "复盘会前",
    "PDF",
    "终稿",
    "血糖",
    "护膝",
    "绝不约",
    "带保温杯",
    "提醒",
    "待办",
    "准时",
)

SPOKEN_MARKERS = (
    "哈哈",
    "笑死",
    "其实",
    "就是",
    "反正",
    "突然",
    "结果",
    "本来",
    "顺便",
    "不是",
    "说实话",
    "哎",
    "吧",
    "嘛",
    "呢",
    "哦",
    "呃",
    "就",
    "然后",
)

PEER_FRIEND_ROLE_KEYWORDS = (
    "闺蜜",
    "挚友",
    "朋友",
    "搭子",
    "室友",
    "合租",
    "暧昧",
    "心动",
    "损友",
    "宿舍",
    "旧友",
    "同学",
    "死党",
    "饭搭子",
    "球友",
    "乐队",
    "群像",
)


def _iter_bundle_texts(bundle: dict) -> list[str]:
    texts: list[str] = []
    for p in bundle.get("personas", []):
        for key in ("role", "stage_cue", "vibe_line"):
            if isinstance(p.get(key), str):
                texts.append(p[key])
        desc = p.get("persona_description") or {}
        if isinstance(desc.get("summary"), str):
            texts.append(desc["summary"])
        for f in desc.get("facts") or []:
            if isinstance(f.get("text"), str):
                texts.append(f["text"])
        for bucket in ("voice_memos", "photo_records", "shield_logs"):
            for item in p.get(bucket) or []:
                for fld in (
                    "title",
                    "transcript",
                    "body",
                    "caption",
                    "back_text",
                    "fact",
                    "countermeasure",
                    "summary",
                    "text",
                ):
                    if isinstance(item.get(fld), str):
                        texts.append(item[fld])
        for chat in p.get("chat_records") or []:
            if isinstance(chat.get("title"), str):
                texts.append(chat["title"])
            for msg in chat.get("messages") or []:
                if isinstance(msg.get("text"), str):
                    texts.append(msg["text"])
        for ca_key in ("short", "text"):
            ca = p.get("care_anchor") or {}
            if isinstance(ca.get(ca_key), str):
                texts.append(ca[ca_key])
        for cd in p.get("care_days") or []:
            if isinstance(cd.get("title"), str):
                texts.append(cd["title"])
        cupid = p.get("cupid") or {}
        if isinstance(cupid.get("letter"), str):
            texts.append(cupid["letter"])
        for pr in cupid.get("prompts") or []:
            if isinstance(pr, str):
                texts.append(pr)
    return texts


# ============================================================================
# 1. Pure Domain Unit Tests for `photo_ticket.py`
# ============================================================================


def test_photo_ticket_domain_helpers_and_silver_shield_block() -> None:
    assert format_clip_duration(8) == "00:08"
    assert format_clip_duration("00:06") == "00:06"
    assert format_clip_duration(None) is None

    y, m, d, short_md, hhmm = parse_ticket_date_parts("2026-11-15T23:55:00+08:00")
    assert (y, m, d, short_md, hhmm) == ("2026", "11", "15", "11·15", "23:55")

    assert resolve_back_source_label("photo_upload", paired_modalities=["voice_recording"]) == (
        "语音+照片归档"
    )
    assert resolve_back_source_label("video_clip_upload", media_type="video_clip") == "短视频配文"

    # Gold video clip builds full TicketMeta + camelCase cardMeta
    gold_ticket = build_photo_ticket_metadata(
        tier=Tier.GOLD,
        captured_at="2026-11-11",
        location="育音堂",
        media_type="video_clip",
        duration_sec=8,
        paired_back_text="和阿宁挤在调音台左边看安可",
        source_capture_id="cap_021",
        input_modality="video_clip_upload",
    )
    assert gold_ticket is not None
    assert gold_ticket.media_type == "video_clip"
    assert gold_ticket.duration == "00:08"
    assert gold_ticket.ticket_meta.to_dict() == {
        "year": "2026",
        "month": "11",
        "day": "11",
        "location": "育音堂",
        "media_type": "video_clip",
        "duration": "00:08",
    }
    cm = gold_ticket.to_card_meta_dict()
    assert cm["backText"] == "和阿宁挤在调音台左边看安可"
    assert cm["backSource"] == "短视频配文"
    assert cm["ticketMeta"]["duration"] == "00:08"

    # Silver Shield STRICTLY refuses photo/video ticket creation!
    silver_ticket = build_photo_ticket_metadata(
        tier=Tier.SILVER,
        captured_at="2026-11-16",
        location="合租客厅",
        media_type="photo",
        paired_back_text="室友赵凯水电账单拍照",
        source_capture_id="cap_silver_test",
    )
    assert silver_ticket is None


# ============================================================================
# 2. Full Raw-Inbox Drill Determinism, Provenance & Multi-Person Disambiguation
# ============================================================================


def test_raw_inbox_drill_deterministic_and_matches_committed_seed_bundle() -> None:
    fresh = run_raw_inbox_drill(CORPUS_PATH, assets_dir=ASSETS_DIR)
    committed = json.loads(SEED_BUNDLE_PATH.read_text(encoding="utf-8"))
    assert fresh == committed, (
        "Committed src/mindweave/webapp/assets/v16/seed_bundle.json drifted from "
        "scripts/run_raw_inbox_drill.py output — re-run scripts/run_raw_inbox_drill.py!"
    )

    trace = fresh["ingestion_trace"]
    assert trace["total_raw_captures"] == 44
    assert trace["modality_counts"] == {
        "voice_recording": 8,
        "quick_text": 11,
        "wechat_chat_paste": 11,
        "photo_upload": 11,
        "video_clip_upload": 3,
    }
    assert fresh["persona_count"] == 10
    assert fresh["core_persona_count"] == 8


def test_raw_inbox_drill_100pct_traceability_and_eval_grounding() -> None:
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    valid_cap_ids = {c["capture_id"] for c in corpus["captures"]}
    bundle = json.loads(SEED_BUNDLE_PATH.read_text(encoding="utf-8"))

    # Every trace event references a real capture_id
    traced_ids = {e["capture_id"] for e in bundle["ingestion_trace"]["events"]}
    assert traced_ids == valid_cap_ids

    # Every archived card, fact, care_day, and cross_person_ref traces back to a valid capture_id
    for p in bundle["personas"]:
        for bucket in ("voice_memos", "chat_records", "photo_records", "shield_logs", "care_days"):
            for item in p.get(bucket) or []:
                assert item.get("source_capture_id") in valid_cap_ids, (
                    f"{p['id']}.{bucket}.{item.get('id')} missing valid source_capture_id"
                )
        for f in p["persona_description"]["facts"]:
            assert f.get("source_capture_id") in valid_cap_ids
        for xref in p.get("cross_person_refs") or []:
            assert xref.get("source_capture_id") in valid_cap_ids

        # Every referenced hero & photo WebP exists on disk and is lightweight (<120KB)
        if p.get("hero_key"):
            hero_file = ASSETS_DIR / f"{p['hero_key']}.webp"
            assert hero_file.is_file(), f"Missing hero asset {hero_file}"
            assert hero_file.stat().st_size <= 120 * 1024
            with Image.open(hero_file) as im:
                assert im.width > 0 and im.height > 0

        for ph in p.get("photo_records") or []:
            slug = ph["media_slug"]
            assert ph["photo_key"] == slug
            assert ph["asset"] == f"/assets/v16/{slug}.webp"
            assert ph["photo_url"] == f"/assets/v16/{slug}.webp"
            photo_file = ASSETS_DIR / f"{slug}.webp"
            assert photo_file.is_file(), f"Missing photo asset {photo_file}"
            assert photo_file.stat().st_size <= 120 * 1024

    # All 60 eval cases cite valid raw capture IDs present in the drill trace
    eval_lines = [
        json.loads(line)
        for line in EVAL_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(eval_lines) == 60
    for case in eval_lines:
        cids = case.get("source_capture_ids") or []
        assert len(cids) >= 1, f"Eval case {case['id']} missing source_capture_ids"
        assert set(cids).issubset(valid_cap_ids), f"Eval case {case['id']} cites unknown capture"


def test_multi_person_splitting_and_bitemporal_preference_reversal() -> None:
    bundle = json.loads(SEED_BUNDLE_PATH.read_text(encoding="utf-8"))
    by_id = {p["id"]: p for p in bundle["personas"]}
    splits_by_cap = {s["capture_id"]: s for s in bundle["ingestion_trace"]["multi_person_splits"]}

    # 1. cap_031 KTV 3-person voice memo splits cleanly across dazhuang, laozhou, aning
    assert "cap_031" in splits_by_cap
    ktv = splits_by_cap["cap_031"]
    assert ktv["primary_persona_id"] == "dazhuang"
    assert set(ktv["routed_persona_ids"]) == {"dazhuang", "laozhou", "aning"}
    assert any("转氨酶" in c for c in ktv["clauses_by_persona"]["laozhou"])
    assert any("胶片机" in c for c in ktv["clauses_by_persona"]["aning"])
    assert all("胶片机" not in c for c in ktv["clauses_by_persona"]["dazhuang"])
    assert all("转氨酶" not in c for c in ktv["clauses_by_persona"]["dazhuang"])

    # laozhou received active transaminase alcohol taboo fact from cap_031
    lz_facts = [f["text"] for f in by_id["laozhou"]["persona_description"]["facts"]]
    assert any("转氨酶" in f for f in lz_facts)
    assert any(x["source_capture_id"] == "cap_031" for x in by_id["laozhou"]["cross_person_refs"])
    assert any(x["source_capture_id"] == "cap_031" for x in by_id["aning"]["cross_person_refs"])

    # 2. cap_010 mom oranges splits cross-refs to laozhou and aning while photo stays on mom
    assert "cap_010" in splits_by_cap
    assert splits_by_cap["cap_010"]["primary_persona_id"] == "mom"
    assert set(splits_by_cap["cap_010"]["routed_persona_ids"]) == {"mom", "laozhou", "aning"}

    # 3. Real bi-temporal preference reversal on laozhou (March quit-carbs -> Nov BBQ)
    reversals = bundle["ingestion_trace"]["temporal_reversals"]
    assert len(reversals) == 1
    rev = reversals[0]
    assert rev["persona_id"] == "laozhou"
    assert rev["superseded_capture_id"] == "cap_001"
    assert rev["new_capture_id"] == "cap_033"
    assert "戒碳水" in rev["old_content"]
    assert "东北烧烤" in rev["new_content"]
    # Zero false reversals on manzi
    assert by_id["manzi"]["temporal_updates"] == []


def test_photo_and_video_back_ticket_archival() -> None:
    bundle = json.loads(SEED_BUNDLE_PATH.read_text(encoding="utf-8"))
    all_photos = [ph for p in bundle["personas"] for ph in (p.get("photo_records") or [])]
    assert len(all_photos) == 14

    video_clips = [ph for ph in all_photos if ph.get("media_type") == "video_clip"]
    assert len(video_clips) == 3
    for vc in video_clips:
        assert vc["duration"] is not None and re.match(r"^\d{2}:\d{2}$", vc["duration"])
        assert vc["ticket_meta"]["media_type"] == "video_clip"
        assert vc["ticket_meta"]["duration"] == vc["duration"]

    for ph in all_photos:
        assert ph["back_text"] and len(ph["back_text"]) >= 20
        assert ph["back_source"] in ("随手拍配文", "语音+照片归档", "微信配图", "短视频配文")
        assert len(ph["back_source_capture_ids"]) >= 1
        tm = ph["ticket_meta"]
        assert re.match(r"^20\d{2}$", tm["year"])
        assert re.match(r"^\d{2}$", tm["month"])
        assert re.match(r"^\d{2}$", tm["day"])
        assert tm["location"]
        assert isinstance(ph["palette"], list) and len(ph["palette"]) == 3

    # Verify linked voice+photo pairing (`cap_022` + `cap_023`)
    aning_photos = {
        ph["source_capture_id"]: ph
        for ph in next(p for p in bundle["personas"] if p["id"] == "aning")["photo_records"]
    }
    assert aning_photos["cap_022"]["back_source"] == "语音+照片归档"
    assert aning_photos["cap_022"]["back_source_capture_ids"] == ["cap_022", "cap_023"]


def test_silver_shield_strips_adversarial_photo_upload_in_drill(tmp_path: Path) -> None:
    """Inject a photo upload targeting 室友赵凯 and verify the drill strips media & logs a block."""
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    corpus["captures"].append(
        {
            "capture_id": "cap_adv_silver_photo",
            "captured_at": "2026-11-19T10:00:00+08:00",
            "input_modality": "photo_upload",
            "route_hint": "global",
            "raw_text": None,
            "raw_chat_lines": None,
            "chat_context": None,
            "media_type": "photo",
            "media_slug": "yf_susu_cafe",
            "media_asset_path": "assets/v16/yf_susu_cafe.webp",
            "media_duration_sec": None,
            "paired_back_text": "室友赵凯水电费账单核对记录，退租前统一书面清算",
            "paired_back_source": "随手拍配文",
            "linked_capture_id": None,
            "photo_taken_date": "2026-11-19",
            "location_hint": "合租账单",
            "is_boundary_evidence": True,
        }
    )
    tmp_corpus = tmp_path / "adversarial_corpus.json"
    tmp_corpus.write_text(json.dumps(corpus, ensure_ascii=False), encoding="utf-8")

    out = run_raw_inbox_drill(tmp_corpus, assets_dir=ASSETS_DIR)
    zk = next(p for p in out["personas"] if p["id"] == "zhaokai")
    assert zk["tier"] == "silver"
    assert zk["shield"] is True
    assert zk["hero_key"] is None
    assert zk["photo_records"] == []
    assert zk["stage_prints"] == []
    assert len(zk["shield_logs"]) == 5
    blocks = out["ingestion_trace"]["silver_shield_blocks"]
    assert len(blocks) == 1
    assert blocks[0]["capture_id"] == "cap_adv_silver_photo"
    assert blocks[0]["reason"] == "silver_tier_photo_forbidden"


# ============================================================================
# 3. 10/10 Anti-AI-Slop + Invariant I6 Copy Policy + API Field Validation
# ============================================================================


def test_seed_bundle_passes_all_10_anti_ai_slop_and_copy_policy_gates() -> None:
    bundle = json.loads(SEED_BUNDLE_PATH.read_text(encoding="utf-8"))
    personas = bundle["personas"]
    core = [p for p in personas if not p.get("is_stress_edge")]

    # 1. Peer friend ratio >= 70%
    peer_count = sum(
        1 for p in core if any(kw in (p.get("role") or "") for kw in PEER_FRIEND_ROLE_KEYWORDS)
    )
    assert peer_count / len(core) >= 0.70

    # 2. Memo/todo ratio <= 20%
    memo_cards = 0
    total_cards = 0
    for p in personas:
        for bucket in ("voice_memos", "photo_records", "chat_records", "shield_logs"):
            for item in p.get(bucket) or []:
                total_cards += 1
                if item.get("intent_bucket") not in ("life_slice", "light_clue", "boundary_log"):
                    txt = json.dumps(item, ensure_ascii=False)
                    if any(kw in txt for kw in MEMO_KEYWORDS):
                        memo_cards += 1
        if p.get("care_anchor"):
            total_cards += 1
            ca_txt = json.dumps(p["care_anchor"], ensure_ascii=False)
            if any(kw in ca_txt for kw in MEMO_KEYWORDS):
                memo_cards += 1
        for _ in p.get("care_days") or []:
            total_cards += 1
            memo_cards += 1
    assert memo_cards / max(1, total_cards) <= 0.20

    # 3. Zero AI-slop phrases AND zero Invariant I6 forbidden dev phrases
    all_texts = _iter_bundle_texts(bundle)
    for t in all_texts:
        for slop in AI_SLOP_PHRASES:
            assert slop not in t, f"AI-slop phrase {slop!r} found in {t!r}"
        for banned in FORBIDDEN_UI_DEV_PHRASES:
            assert banned not in t, f"Invariant I6 forbidden phrase {banned!r} found in {t!r}"

    # 4-6. WeChat authenticity stats (median <= 16 chars, no-period >= 75%, burst >= 50%)
    msg_lens: list[int] = []
    no_period = 0
    burst_chats = 0
    total_chats = 0
    for p in personas:
        for cr in p.get("chat_records") or []:
            msgs = cr.get("messages") or []
            if not msgs:
                continue
            total_chats += 1
            prev_sender = None
            has_burst = False
            for m in msgs:
                txt = (m.get("text") or "").strip()
                if not txt or txt == "[图片]":
                    continue
                msg_lens.append(len(txt))
                if not txt.endswith("。"):
                    no_period += 1
                sender = m.get("sender") or m.get("from") or m.get("side")
                if sender is not None and sender == prev_sender:
                    has_burst = True
                prev_sender = sender
            if has_burst:
                burst_chats += 1
    assert statistics.median(msg_lens) <= 16.0
    assert no_period / len(msg_lens) >= 0.75
    assert burst_chats / total_chats >= 0.50

    # 7. Voice spoken spontaneity >= 80%
    voice_total = 0
    voice_spoken = 0
    for p in personas:
        for vm in p.get("voice_memos") or []:
            voice_total += 1
            txt = vm.get("transcript") or ""
            if sum(1 for mk in SPOKEN_MARKERS if mk in txt) >= 2:
                voice_spoken += 1
            assert isinstance(vm["duration"], int) and vm["duration"] > 0
    assert voice_spoken / voice_total >= 0.80

    # 8. Non-portrait hero diversity >= 30%
    non_portrait = sum(
        1
        for p in personas
        if p.get("hero_photo_style") not in ("studio_portrait", "candid_portrait", None)
        or not p.get("hero_key")
    )
    assert non_portrait / len(personas) >= 0.30

    # 9. Zero forced lunar countdowns on peer friends (only mom has lunar_label)
    for p in personas:
        is_peer = any(kw in (p.get("role") or "") for kw in PEER_FRIEND_ROLE_KEYWORDS)
        if is_peer:
            for cd in p.get("care_days") or []:
                assert not cd.get("lunar_label"), f"Peer {p['id']} has forced lunar_label"
    mom = next(p for p in personas if p["id"] == "mom")
    assert mom["care_days"][0]["lunar_label"] == "冬月十四"

    # 10. Silver Shield zero portrait + API field & visualTokens contract validation
    silver_personas = [p for p in personas if p.get("shield") or p.get("tier") == "silver"]
    assert len(silver_personas) == 1
    zk = silver_personas[0]
    assert zk["hero_key"] is None and zk["hero_url"] is None
    assert zk["photo_records"] == [] and zk["stage_prints"] == []
    assert len(zk["shield_logs"]) >= 2

    # Validate POST /v1/persons field limits & visualTokens syntax for every persona
    for p in personas:
        assert len(p["name"]) <= MAX_NAME_CN_LEN
        role_tail = (p.get("role") or "").split("·")[-1].strip() or "手帐人物"
        assert len(role_tail) <= MAX_ROLE_TAG_LEN
        assert len(p.get("stage_cue") or "") <= MAX_CONTEXT_SUB_LEN
        assert len(p["persona_description"]["summary"]) <= MAX_SHORT_MEMO_LEN
        for sp in p.get("stage_prints") or []:
            validate_face_zone(sp["faceZone"])
            validate_css_object_position(sp["deskFocus"], field_name="deskFocus")
            validate_css_object_position(sp["phoneFocus"], field_name="phoneFocus")
