"""Unit tests for Task 7 (Domain & Encrypted Repo): Clean-room MIT `PeerRepresentationCard`,
`people-context` >=2 first-hand `RecordRow` evidence lock, `langmem` debounced reflection cursor,
DEK envelope encryption with AAD binding, and `MemGuard/Airi` 4-bucket flat-Markdown rendering."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mindweave.core.crypto import CryptoError, EnvelopeCipher, EnvKekProvider
from mindweave.core.ids import new_id
from mindweave.modules.memory.domain.peer_representation import (
    PeerCardValidationError,
    PeerRepresentationCard,
    RawEpisodeBullet,
    ReflectionCursorState,
    TraitClaim,
    format_memguard_four_buckets,
    should_schedule_peer_dream,
    validate_first_hand_peer_card,
)
from mindweave.modules.memory.domain.profile_slots import ProfileSlotEntry
from mindweave.modules.memory.infra.repository import (
    decrypt_peer_representation_card,
    encrypt_peer_representation_card,
)


def test_cleanroom_peer_card_accepts_laozhou_first_hand_contrasts_and_blocks_honcho_agpl() -> None:
    rec_flag = f"rec_{new_id()}"
    rec_liver = f"rec_{new_id()}"
    rec_bbq = f"rec_{new_id()}"
    allowed = {rec_flag, rec_liver, rec_bbq}

    card = PeerRepresentationCard(
        surface_persona="嘴硬心热、爱立健身戒夜宵 flag 的东北损友，重义气不爱卖惨",
        behavioral_contrasts=(
            TraitClaim(
                claim="三月立flag彻底戒碳水戒烧烤，失恋深夜却主动摇人下楼吃东北烧烤，且因转氨酶高全程配冰可乐滴酒不沾",
                evidence_record_ids=(rec_flag, rec_liver, rec_bbq),
                confidence=0.93,
            ),
        ),
        unspoken_needs=(
            TraitClaim(
                claim="越难过嘴上越说早翻篇了，深夜突然约重口味宵夜其实是想找熟人陪着待一会儿",
                evidence_record_ids=(rec_flag, rec_bbq),
                confidence=0.89,
            ),
        ),
        landmines=(
            TraitClaim(
                claim="体检转氨酶偏高严禁劝酒，聚餐应主动准备冰可乐或无酒精姜啤给足台阶",
                evidence_record_ids=(rec_liver, rec_bbq),
                confidence=0.95,
            ),
        ),
        source_cursor_seq=12,
        generated_at=datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC),
    )

    verified = validate_first_hand_peer_card(card, allowed_person_record_ids=allowed)
    assert len(verified.behavioral_contrasts) == 1
    assert len(verified.behavioral_contrasts[0].evidence_record_ids) == 3

    # Verify clean-room source file contains zero Honcho AGPL references/imports
    domain_src = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "mindweave"
        / "modules"
        / "memory"
        / "domain"
        / "peer_representation.py"
    ).read_text(encoding="utf-8")
    assert "from honcho" not in domain_src.lower()
    assert "import honcho" not in domain_src.lower()


def test_validate_first_hand_peer_card_rejects_single_duplicate_cross_person_and_ai_summary_ids() -> (
    None
):
    rec_1 = f"rec_{new_id()}"
    rec_2 = f"rec_{new_id()}"
    rec_other_person = f"rec_{new_id()}"
    allowed = {rec_1, rec_2}
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)

    # 1. Fewer than 2 citations -> rejected
    card_single = PeerRepresentationCard(
        surface_persona="安静慢热",
        behavioral_contrasts=(
            TraitClaim(claim="回消息慢但做事靠谱", evidence_record_ids=(rec_1,)),
        ),
        unspoken_needs=(),
        landmines=(),
        source_cursor_seq=3,
        generated_at=now,
    )
    with pytest.raises(PeerCardValidationError, match=">= 2"):
        validate_first_hand_peer_card(card_single, allowed_person_record_ids=allowed)

    # 2. Duplicate same record ID [rec_1, rec_1] -> only 1 distinct record -> rejected!
    card_dup = PeerRepresentationCard(
        surface_persona="安静慢热",
        behavioral_contrasts=(
            TraitClaim(claim="回消息慢但做事靠谱", evidence_record_ids=(rec_1, rec_1)),
        ),
        unspoken_needs=(),
        landmines=(),
        source_cursor_seq=3,
        generated_at=now,
    )
    with pytest.raises(PeerCardValidationError, match="distinct"):
        validate_first_hand_peer_card(card_dup, allowed_person_record_ids=allowed)

    # 3. Cross-person RecordRow ID -> rejected!
    card_cross = PeerRepresentationCard(
        surface_persona="安静慢热",
        behavioral_contrasts=(
            TraitClaim(
                claim="混入了其他好友的记录",
                evidence_record_ids=(rec_1, rec_other_person),
            ),
        ),
        unspoken_needs=(),
        landmines=(),
        source_cursor_seq=3,
        generated_at=now,
    )
    with pytest.raises(PeerCardValidationError):
        validate_first_hand_peer_card(card_cross, allowed_person_record_ids=allowed)

    # 4. Second-hand AI summary / chat message ID -> rejected!
    card_summary = PeerRepresentationCard(
        surface_persona="安静慢热",
        behavioral_contrasts=(),
        unspoken_needs=(
            TraitClaim(
                claim="引用了二阶AI对话摘要产生自循环",
                evidence_record_ids=(rec_1, "summary_thread_001"),
            ),
        ),
        landmines=(),
        source_cursor_seq=3,
        generated_at=now,
    )
    with pytest.raises(PeerCardValidationError):
        validate_first_hand_peer_card(card_summary, allowed_person_record_ids=allowed)


def test_langmem_debounced_reflection_cursor_waits_for_quiet_window_and_min_records() -> None:
    t0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
    cursor = ReflectionCursorState(source_cursor_seq=10, last_reflected_at=t0)

    # Active burst (only 2 minutes elapsed < 10 min quiet window) -> hold off
    assert (
        should_schedule_peer_dream(
            cursor,
            latest_record_seq=13,
            new_confirmed_records_since_cursor=3,
            last_activity_at=t0 + timedelta(minutes=8),
            now=t0 + timedelta(minutes=10),
            quiet_debounce_seconds=600,
            min_new_records=2,
        )
        is False
    )

    # Quiet window elapsed (>= 10 min) AND >= 2 new confirmed first-hand records -> fire!
    assert (
        should_schedule_peer_dream(
            cursor,
            latest_record_seq=13,
            new_confirmed_records_since_cursor=3,
            last_activity_at=t0 + timedelta(minutes=8),
            now=t0 + timedelta(minutes=19),
            quiet_debounce_seconds=600,
            min_new_records=2,
        )
        is True
    )

    # Only 1 new record (< min_new_records=2) -> skip unnecessary LLM dream pass
    assert (
        should_schedule_peer_dream(
            cursor,
            latest_record_seq=11,
            new_confirmed_records_since_cursor=1,
            last_activity_at=t0 + timedelta(minutes=5),
            now=t0 + timedelta(minutes=30),
            quiet_debounce_seconds=600,
            min_new_records=2,
        )
        is False
    )


def test_dek_envelope_encryption_and_aad_isolation_for_peer_card() -> None:
    kek = EnvKekProvider(kek_hex="11" * 32, kek_id="kek-test-v1")
    cipher = EnvelopeCipher(kek)
    user_a = new_id()
    user_b = new_id()
    person_1 = new_id()
    person_2 = new_id()

    wrapped_a, kek_id = cipher.generate_wrapped_dek(user_a)
    dek_a = cipher.load_dek(user_id=user_a, wrapped_dek=wrapped_a, kek_id=kek_id)
    wrapped_b, _ = cipher.generate_wrapped_dek(user_b)
    dek_b = cipher.load_dek(user_id=user_b, wrapped_dek=wrapped_b, kek_id=kek_id)

    rec_a = f"rec_{new_id()}"
    rec_b = f"rec_{new_id()}"
    card = PeerRepresentationCard(
        surface_persona="表面松弛克制，实则极重细节",
        behavioral_contrasts=(
            TraitClaim(
                claim="白天隔三小时才回微信，却专门拍下旧书店绝版建筑画册留着下次带过来",
                evidence_record_ids=(rec_a, rec_b),
            ),
        ),
        unspoken_needs=(),
        landmines=(),
        source_cursor_seq=5,
        generated_at=datetime(2026, 12, 24, 14, 0, 0, tzinfo=UTC),
    )

    ciphertext = encrypt_peer_representation_card(
        cipher,
        dek_a,
        user_id=user_a,
        person_id=person_1,
        card=card,
    )
    assert "建筑画册".encode() not in ciphertext
    assert rec_a.encode("utf-8") not in ciphertext

    roundtripped = decrypt_peer_representation_card(
        cipher,
        dek_a,
        ciphertext,
        user_id=user_a,
        person_id=person_1,
    )
    assert roundtripped == card

    # Cross-person AAD transplantation fails AES-256-GCM authentication
    with pytest.raises(CryptoError):
        decrypt_peer_representation_card(
            cipher,
            dek_a,
            ciphertext,
            user_id=user_a,
            person_id=person_2,
        )

    # Cross-tenant DEK fails AES-256-GCM authentication
    with pytest.raises(CryptoError):
        decrypt_peer_representation_card(
            cipher,
            dek_b,
            ciphertext,
            user_id=user_b,
            person_id=person_1,
        )


def test_format_memguard_four_buckets_isolates_views_and_saves_over_28pct_tokens() -> None:
    person_id = new_id()
    t0 = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
    now = datetime(2026, 12, 24, 9, 0, 0, tzinfo=UTC)  # 23 days later

    id_1 = new_id()
    id_2 = new_id()
    id_3 = new_id()
    rec_1 = f"rec_{id_1}"
    rec_2 = f"rec_{id_2}"
    rec_3 = f"rec_{id_3}"

    episodes = [
        RawEpisodeBullet(
            record_id=rec_1,
            happened_on="2026-03-14",
            kind="chat",
            summary="从今天起戒碳水戒夜宵，谁再叫我吃烧烤我跟谁急",
        ),
        RawEpisodeBullet(
            record_id=rec_2,
            happened_on="2026-11-14",
            kind="voice",
            summary="上周体检转氨酶偏高医生让戒酒三个月，火锅局一滴酒没碰",
        ),
        RawEpisodeBullet(
            record_id=rec_3,
            happened_on="2026-11-15",
            kind="voice",
            summary="刚分手半夜十一点半发语音喊下楼吃东北烧烤，配两罐冰可乐没碰酒",
        ),
    ]

    slots = [
        ProfileSlotEntry(
            fact_id=new_id(),
            person_id=person_id,
            topic="dietary",
            sub_topic="allergy",
            value="体检转氨酶偏高禁酒三个月",
            valid_at=t0,
            created_at=t0,
            source_record_id=id_2,
        ),
        ProfileSlotEntry(
            fact_id=new_id(),
            person_id=person_id,
            topic="career",
            sub_topic="employer",
            value="在字节做产品经理",
            valid_at=t0 - timedelta(days=120),
            invalid_at=t0 - timedelta(days=10),
            created_at=t0 - timedelta(days=120),
            expired_at=t0 - timedelta(days=10),
            source_record_id=id_1,
        ),
        ProfileSlotEntry(
            fact_id=new_id(),
            person_id=person_id,
            topic="career",
            sub_topic="employer",
            value="跳槽去小红书做增长",
            valid_at=t0 - timedelta(days=10),
            created_at=t0 - timedelta(days=10),
            source_record_id=id_3,
        ),
        ProfileSlotEntry(
            fact_id=new_id(),
            person_id=person_id,
            topic="state",
            sub_topic="recent_mood",
            value="月初通宵加班失眠烦躁",
            valid_at=t0,  # 23 days ago > 14-day TTL -> aged into Bucket-3!
            created_at=t0,
            source_record_id=id_2,
        ),
    ]

    peer_card = PeerRepresentationCard(
        surface_persona="嘴硬心软重义气，难过时绝不主动卖惨",
        behavioral_contrasts=(
            TraitClaim(
                claim="嘴上立戒夜宵flag，深夜情绪撑不住时会约东北烧烤但严格守住戒酒医嘱",
                evidence_record_ids=(rec_1, rec_2, rec_3),
            ),
        ),
        unspoken_needs=(
            TraitClaim(
                claim="深夜约串不是真馋烧烤，是想找不用端着的老友陪坐一会",
                evidence_record_ids=(rec_1, rec_3),
            ),
        ),
        landmines=(
            TraitClaim(
                claim="转氨酶恢复期禁酒，点冰可乐或姜啤别提酒局",
                evidence_record_ids=(rec_2, rec_3),
            ),
        ),
        source_cursor_seq=8,
        generated_at=now,
    )

    rendered = format_memguard_four_buckets(
        raw_episodes=episodes,
        profile_slots=slots,
        peer_card=peer_card,
        now=now,
        allowed_person_record_ids={rec_1, rec_2, rec_3},
    )

    assert "[Bucket-1 Immutable Raw Episodes]" in rendered
    assert "[Bucket-2 Active Profile Slots]" in rendered
    assert "[Bucket-3 Aged/Superseded History]" in rendered
    assert "[Bucket-4 Evidence-Locked Peer Card]" in rendered

    # Verify Bucket-2 has active employer & allergy, while old employer & aged 23d mood moved to Bucket-3!
    b2_part = rendered.split("[Bucket-2 Active Profile Slots]")[1].split(
        "[Bucket-3 Aged/Superseded History]"
    )[0]
    b3_part = rendered.split("[Bucket-3 Aged/Superseded History]")[1].split(
        "[Bucket-4 Evidence-Locked Peer Card]"
    )[0]

    assert "跳槽去小红书做增长" in b2_part
    assert "体检转氨酶偏高禁酒三个月" in b2_part
    assert "在字节做产品经理" not in b2_part
    assert "月初通宵加班失眠烦躁" not in b2_part

    assert "在字节做产品经理" in b3_part
    assert "月初通宵加班失眠烦躁" in b3_part

    # Compare against verbose JSON serialization of the same four structures (-28%+ compactness)
    verbose_json = json.dumps(
        {
            "bucket_1_immutable_raw_episodes": [
                {
                    "record_id": e.record_id,
                    "happened_on": e.happened_on,
                    "record_kind": e.kind,
                    "immutable_episode_summary": e.summary,
                    "review_state": "normal",
                }
                for e in episodes
            ],
            "bucket_2_and_3_profile_slots": [
                {
                    "fact_id": str(s.fact_id),
                    "person_id": str(s.person_id),
                    "topic": s.topic,
                    "sub_topic": s.sub_topic,
                    "slot_key": s.slot_key,
                    "value": s.value,
                    "valid_at": s.valid_at.isoformat(),
                    "invalid_at": s.invalid_at.isoformat() if s.invalid_at else None,
                    "created_at": s.created_at.isoformat() if s.created_at else None,
                    "expired_at": s.expired_at.isoformat() if s.expired_at else None,
                    "source_record_id": str(s.source_record_id),
                }
                for s in slots
            ],
            "bucket_4_evidence_locked_peer_card": peer_card.model_dump(mode="json"),
        },
        ensure_ascii=False,
        indent=2,
    )
    assert len(rendered) <= int(len(verbose_json) * 0.72)


def test_dream_peer_card_prompt_exists_with_cleanroom_first_hand_evidence_rules() -> None:
    prompt_path = Path(__file__).resolve().parents[2] / "prompts" / "dream_peer_card.md"
    assert prompt_path.is_file()
    text = prompt_path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "id: dream_peer_card" in text
    assert "behavioral_contrasts" in text
    assert "unspoken_needs" in text
    assert "landmines" in text
    assert "honcho" not in text.lower()
