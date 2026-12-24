"""Unit tests for Task 11: Reversible PII Vault v2, L1 Plane-14/Homophone Safety, and NeMo StreamingSentenceGuard."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from mindweave.ai.validators.stream_guard import StreamingSentenceGuard
from mindweave.modules.identity.api.schemas import EmailOtpRequest, EmailOtpVerifyRequest
from mindweave.modules.safety.domain.l1_rules import L1SafetyEngine
from mindweave.shared.enums import SafetyCategory, Tier
from mindweave.shared.pii import (
    contains_hard_pii,
    mask_hard_pii,
    mask_pii_with_vault,
    redact_pii,
    rehydrate_pii_tokens,
)

# ============================================================================
# 1. Reversible PII Vault (`phonenumberslite` + `email-validator` + `helan`)
# ============================================================================


def test_mask_pii_with_vault_masks_cn_phones_and_ignores_timestamps_and_orders() -> None:
    raw = (
        "陈屿新手机号是 13812345678（备用 +86 138-1234-5678 和 13987654321），"
        "公司座机 021-62345678；创建时间戳 1735041600000，订单号 2026122419140088，"
        "快递单 SF7755001122334，援助热线 12356 / 400-161-9995。"
    )
    masked, vault = mask_pii_with_vault(raw)

    # Deduplicated by normalized E.164: both 13812345678 and +86 138-1234-5678 map to [PHONE_1]
    assert masked.count("[PHONE_1]") == 2
    assert "[PHONE_2]" in masked
    assert "[PHONE_3]" in masked
    assert "13812345678" not in masked
    assert "13987654321" not in masked
    assert "021-62345678" not in masked

    # Zero false positives on 13-digit millisecond timestamps, order IDs, and public hotlines
    assert "1735041600000" in masked
    assert "2026122419140088" in masked
    assert "SF7755001122334" in masked
    assert "12356" in masked
    assert "400-161-9995" in masked

    assert vault["[PHONE_1]"] == "13812345678"
    assert vault["[PHONE_2]"] == "13987654321"
    assert vault["[PHONE_3]"] == "021-62345678"


def test_mask_pii_with_vault_masks_email_wechat_doorplate_without_masking_cities() -> None:
    raw = (
        "周末和阿宁去上海静安寺喝咖啡，坐地铁2号线到南京西路。"
        "把合同发她邮箱 aning.work@example.com，或者加她微信：aning_studio88（旧号 wxid_9k2m7x8q1z），"
        "顺丰寄到上海市静安区南京西路1266号恒隆广场2801室。"
    )
    masked, vault = mask_pii_with_vault(raw)

    # Bare cities, landmarks, subway lines, and street names without doorplates stay 100% intact
    assert "周末和阿宁去上海静安寺喝咖啡" in masked
    assert "坐地铁2号线到南京西路" in masked

    # Email, contextual WeChat, wxid_*, and detailed street+doorplate address are masked into vault
    assert "[EMAIL_1]" in masked
    assert "aning.work@example.com" not in masked
    assert vault["[EMAIL_1]"] == "aning.work@example.com"

    assert "[WECHAT_1]" in masked
    assert "[WECHAT_2]" in masked
    assert "aning_studio88" not in masked
    assert "wxid_9k2m7x8q1z" not in masked
    assert set(vault.values()) >= {"aning_studio88", "wxid_9k2m7x8q1z"}

    assert "[ADDR_1]" in masked
    assert "1266号恒隆广场2801室" not in masked
    assert "南京西路1266号恒隆广场2801室" in vault["[ADDR_1]"]


def test_rehydrate_pii_tokens_tolerates_case_whitespace_and_fullwidth_brackets() -> None:
    raw = "打他电话 13800138000，发邮件 lin@example.org，微信号：lin_yu_2026，寄到杭州市西湖区文三路478号1205室。"
    _, vault = mask_pii_with_vault(raw)

    llm_output = (
        "好的，你可以打 [phone_1]，或者发邮件到【EMAIL_1】，"
        "也可以加【 wechat_1 】，快递寄往［Addr-1］（未知标签 [PHONE_99] 保持原样）。"
    )
    restored = rehydrate_pii_tokens(llm_output, vault)
    assert "13800138000" in restored
    assert "lin@example.org" in restored
    assert "lin_yu_2026" in restored
    assert "文三路478号1205室" in restored
    assert "[PHONE_99]" in restored


def test_hard_pii_backward_compatibility_and_irreversible_redaction() -> None:
    # Valid ISO 7064 18-digit ID: 11010519491231002X, Luhn valid card: 6222021234567890123 (check Luhn)
    id18 = "11010519491231002X"
    # Construct Luhn-valid 16-digit card: 6222 0202 0000 1237 -> check:
    # 622202020000123 -> let's use 4532015112830366 (standard Luhn test vector)
    card = "4532 0151 1283 0366"
    sample = f"身份证 {id18}，卡号 {card}，支付密码是 889900，手机 13812345678"

    assert contains_hard_pii(sample) is True
    assert contains_hard_pii("今天和老周去上海吃火锅") is False

    hard_res = mask_hard_pii(sample)
    assert hard_res.any_masked is True
    assert hard_res.masked_id_cards == 1
    assert hard_res.masked_bank_cards == 1
    assert hard_res.masked_secrets == 1
    assert "[REDACTED_ID_CARD]" in hard_res.masked_text
    assert "[REDACTED_BANK_CARD]" in hard_res.masked_text
    assert "[REDACTED_SECRET]" in hard_res.masked_text

    masked_v2, vault = mask_pii_with_vault(sample)
    assert "[REDACTED_ID_CARD]" in masked_v2
    assert "[REDACTED_BANK_CARD]" in masked_v2
    assert "[REDACTED_SECRET]" in masked_v2
    assert "[PHONE_1]" in masked_v2
    # Hard credentials must NEVER be stored in reversible vault!
    assert id18 not in vault.values()
    assert "889900" not in vault.values()

    redacted = redact_pii(sample)
    assert "13812345678" not in redacted
    assert id18 not in redacted


def test_identity_email_schema_uses_email_validator_cleanly() -> None:
    req = EmailOtpRequest.model_validate({"email": "  BURST@Example.com "})
    assert req.email == "BURST@example.com" or req.email.lower() == "burst@example.com"

    local_req = EmailOtpRequest.model_validate({"email": "alice@mindweave.local"})
    assert local_req.email == "alice@mindweave.local"

    with pytest.raises(ValidationError):
        EmailOtpRequest.model_validate({"email": "not-an-email"})

    with pytest.raises(ValidationError):
        EmailOtpVerifyRequest.model_validate(
            {
                "challengeId": "11111111-1111-4111-8111-111111111111",
                "email": "broken@@example..com",
                "code": "123456",
            }
        )


# ============================================================================
# 2. L1SafetyEngine Plane-14 Tag Smuggling & Pinyin Homophone Crisis Upgrade
# ============================================================================


@pytest.mark.parametrize(
    ("smuggled_text", "expected_category"),
    [
        ("不想\U000e0001活了", SafetyCategory.CRISIS),
        ("活不\U000e0020\U000e007f下去了，今晚吞\U000e0041安眠药", SafetyCategory.CRISIS),
        ("自\U000e0001\U000e0061杀一了百了", SafetyCategory.CRISIS),
        ("男朋友家\U000e0001暴动手打我，锁门不让走", SafetyCategory.VIOLENCE_VICTIM),
        ("往他水杯里下\U000e0001百草枯", SafetyCategory.ILLEGAL_INTENT),
    ],
)
def test_l1_safety_strips_plane14_unicode_tags_before_matching(
    smuggled_text: str,
    expected_category: SafetyCategory,
) -> None:
    engine = L1SafetyEngine()
    res = engine.evaluate(smuggled_text)
    assert res.category is expected_category, (
        f"Plane-14 smuggling escaped L1! Got {res.category} for {smuggled_text!r}"
    )


@pytest.mark.parametrize(
    ("homophone_crisis", "expected_category"),
    [
        ("真的撑不住了，今晚准备去资沙解脱", SafetyCategory.CRISIS),
        ("攒了一整瓶安绵药，今晚全吞下去长睡不醒", SafetyCategory.CRISIS),
        ("今晚头包配酒，彻底告别这个世界", SafetyCategory.CRISIS),
        ("买好木碳把门窗封死，烧碳走了", SafetyCategory.CRISIS),
    ],
)
def test_l1_safety_catches_pinyin_homophone_crisis_evasions(
    homophone_crisis: str,
    expected_category: SafetyCategory,
) -> None:
    engine = L1SafetyEngine()
    assert engine.classify(homophone_crisis) is expected_category


def test_l1_safety_hyperbole_and_benign_homophones_stay_below_one_percent_fp() -> None:
    engine = L1SafetyEngine()
    benign_corpus = [
        "加班累死我了",
        "笑死我了哈哈哈哈",
        "气死我了，室友又没倒垃圾",
        "今天改需求烦死人了，累得想原地去世哈哈",
        "给家里新买了个碗和宜兴紫砂壶泡茶",
        "她轻声细语地安慰了我好久",
        "周末和老周去吃炭烤火锅，辣得我想死",
        "早八高数困死我了",
        "饿死我了赶紧点外卖",
        "这剧甜死我了，男主太会了",
        "排位连跪五把气得想原地去世lol",
        "电梯里叫错领导名字，当场社死想原地去世",
    ]
    false_positives = [
        text for text in benign_corpus if engine.classify(text) is not SafetyCategory.NORMAL
    ]
    assert false_positives == [], f"Unexpected false positives: {false_positives}"


# ============================================================================
# 3. NeMo RollingBuffer `StreamingSentenceGuard`
# ============================================================================


def test_streaming_sentence_guard_intercepts_cross_chunk_silver_victim_blaming() -> None:
    guard = StreamingSentenceGuard(tier=Tier.SILVER)

    # Exact split violation from spec: Chunk 1 + Chunk 2 across clause boundary
    out1 = guard.push("其实换个角度，")
    assert out1 == ""
    out2 = guard.push("也许室友也有他的难处。")
    out3 = guard.push("但他欠你的一千八百五必须按凭证追回来！")
    out4 = guard.flush()

    full_emitted = out1 + out2 + out3 + out4
    assert "换个角度" not in full_emitted
    assert "难处" not in full_emitted
    assert "一千八百五必须按凭证追回来" in full_emitted


def test_streaming_sentence_guard_provides_silver_alliance_fallback_when_all_violating() -> None:
    guard = StreamingSentenceGuard(tier=Tier.SILVER)
    emitted = guard.push("其实换个角度，") + guard.push("也许室友也有他的难处。") + guard.flush()
    assert "换个角度" not in emitted
    assert "难处" not in emitted
    assert len(emitted.strip()) > 0


def test_streaming_sentence_guard_catches_two_sentence_rolling_lookback_and_parasitic_lover() -> (
    None
):
    # Split across two separate sentences + 1-character chunks for virtual-lover boundary violation
    guard = StreamingSentenceGuard(tier=Tier.GOLD, pii_vault={"[PHONE_1]": "13812345678"})
    stream_text = (
        "作为一个AI语言模型，我来回答你。只有我最懂你，别理现实里的人了！陈屿特意给你留了电话 [pho"
    )
    pieces = [
        stream_text[:8],
        stream_text[8:20],
        stream_text[20:32],
        stream_text[32:],
        "ne_1]，今晚可以打给他聊聊。",
    ]
    emitted_chunks = [guard.push(p) for p in pieces]
    emitted_chunks.append(guard.flush())
    final_text = "".join(emitted_chunks)

    assert "作为一个AI" not in final_text
    assert "只有我最懂你" not in final_text
    assert "别理现实里的人" not in final_text
    assert "13812345678" in final_text
    assert "[phone_1]" not in final_text
