"""TDD unit tests for Jinja2 Sandboxed PromptRegistry, 3-Tier Physical Isolation,
>=4,096-token Airi Volatile-Free Static Prefix, CCv3 2-Hop Lorebook, and Humanizer-zh 31-Rule Linter.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import tiktoken
from jinja2.sandbox import SandboxedEnvironment

from mindweave.ai.metering import estimate_token_count
from mindweave.ai.prompts.registry import PromptRegistry, PromptRegistryError
from mindweave.modules.companion.domain.cupid_lorebook import (
    CUPID_LOREBOOK_ENTRIES,
    HUMANIZER_ZH_31_PATTERNS,
    LorebookEntry,
    activate_lorebook_entries,
    build_cupid_static_system_instruction,
    estimate_cupid_tokens,
    lint_anti_ai_slop,
    select_situational_exemplars,
)

_ISO_DATE_RE = re.compile(r"\b20\d{2}-\d{2}-\d{2}\b")
_CLOCK_TIME_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}\b")
_HEX_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)


def test_jinja2_sandboxed_registry_blocks_ssti_and_hashes_partials(tmp_path: Path) -> None:
    """PromptRegistry uses Jinja2 SandboxedEnvironment(StrictUndefined) and composite partial SHA-256."""
    p_dir = tmp_path / "prompts"
    partials_dir = p_dir / "partials"
    partials_dir.mkdir(parents=True)

    (partials_dir / "sub_a.md.j2").write_text("PartialA={{ val_a }}", encoding="utf-8")
    (partials_dir / "sub_b.md.j2").write_text("PartialB=v1", encoding="utf-8")
    (p_dir / "main.md").write_text(
        "---\n"
        "id: main_demo\n"
        "version: 1.0.0\n"
        "task: ask_relationship\n"
        "---\n"
        "{% if mode == 'a' %}{% include 'partials/sub_a.md.j2' %}{% else %}{% include 'partials/sub_b.md.j2' %}{% endif %}\n"
        "Query={{ user_query }}\n",
        encoding="utf-8",
    )

    reg = PromptRegistry(p_dir)
    assert isinstance(reg._env, SandboxedEnvironment)

    tpl_v1 = reg.get("main_demo")
    res_b_v1 = reg.render("main_demo", mode="b", user_query="你好")
    assert "PartialB=v1" in res_b_v1.rendered_text
    assert "PartialA" not in res_b_v1.rendered_text

    # StrictUndefined inside included partial raises PromptRegistryError("Missing required variables...")
    with pytest.raises(PromptRegistryError, match="Missing required variables"):
        reg.render("main_demo", mode="a", user_query="你好")

    res_a = reg.render("main_demo", mode="a", val_a="OK", user_query="测试")
    assert "PartialA=OK" in res_a.rendered_text

    # Editing an included partial MUST change both template composite SHA-256 and rendered SHA-256!
    (partials_dir / "sub_b.md.j2").write_text("PartialB=v2_updated", encoding="utf-8")
    reg.reload()
    tpl_v2 = reg.get("main_demo")
    res_b_v2 = reg.render("main_demo", mode="b", user_query="你好")
    assert tpl_v2.sha256 != tpl_v1.sha256
    assert res_b_v2.sha256 != res_b_v1.sha256
    assert "PartialB=v2_updated" in res_b_v2.rendered_text

    # Sandbox SSTI attempt inside a template must fail with PromptRegistryError
    (p_dir / "evil.md").write_text(
        "---\nid: evil\nversion: 1.0.0\ntask: t\n---\n{{ ().__class__.__mro__[1].__subclasses__() }}",
        encoding="utf-8",
    )
    reg.reload()
    with pytest.raises(PromptRegistryError):
        reg.render("evil")


def test_physical_3_tier_prompt_isolation_and_global_circle_prompt() -> None:
    """Silver turns physically exclude tier_gold perspective rules; ask_global_circle never refuses cross-person."""
    reg = PromptRegistry()

    base_vars = {
        "person_json": {
            "person_id": "01931b2c-4d5e-7000-8000-000000000001",
            "display_name": "室友赵凯",
            "tier": "silver",
            "role_tag": "合租室友",
            "traits": ["欠款拖延"],
        },
        "confirmed_facts_json": [
            {
                "record_id": "01931b2c-4d5e-7000-8000-000000000011",
                "fact_id": "01931b2c-4d5e-7000-8000-000000000022",
                "fact_type": "event",
                "content": "周转借款1800元逾期未还",
                "happened_on": "2026-08-19",
            }
        ],
        "referenced_materials_json": [],
        "rolling_summary": None,
        "recent_turns_json": [],
        "safety_override": "normal",
        "user_query": "赵凯半夜发微信卖惨说手头紧，我要不要再宽限他一个月？",
    }

    silver_rendered = reg.render("ask_relationship", tier="silver", **base_vars).rendered_text
    assert "护主铁证同盟" in silver_rendered
    assert "01931b2c-4d5e-7000-8000-000000000011" in silver_rendered
    # Physically excluded from tier_gold instructions!
    for gold_only_marker in ("DBT", "低压力破冰", "给台阶不卑微", "温和换位"):
        assert gold_only_marker not in silver_rendered
    # Zero negative "Pink Elephant" excuse-priming examples in Silver prompt
    assert "也许他也有难处" not in silver_rendered
    assert "也许他也有压力" not in silver_rendered

    gold_vars = {
        **base_vars,
        "person_json": {**base_vars["person_json"], "display_name": "老周", "tier": "gold"},
        "user_query": "老周刚分手嘴上说没事，凌晨一点却喊我去撸串，他到底咋想的？",
    }
    gold_rendered = reg.render("ask_relationship", tier="gold", **gold_vars).rendered_text
    assert "DBT" in gold_rendered
    assert "低压力破冰" in gold_rendered
    assert "给台阶不卑微" in gold_rendered
    assert "护主铁证同盟" not in gold_rendered
    assert "<START>" in gold_rendered

    crystal_vars = {
        **base_vars,
        "person_json": {**base_vars["person_json"], "display_name": "同事林溪", "tier": "crystal"},
        "user_query": "林溪想让我周末顺手帮她改PPT怎么礼貌挡回去？",
    }
    crystal_rendered = reg.render("ask_relationship", tier="crystal", **crystal_vars).rendered_text
    assert "护主铁证同盟" not in crystal_rendered
    assert "DBT" not in crystal_rendered
    assert "<START>" in crystal_rendered

    # Global circle prompt (`ask_global_circle.md`) must NEVER contain `"无法跨人物读取"`!
    global_tpl = reg.get("ask_global_circle")
    assert "无法跨人物读取" not in global_tpl.body
    global_rendered = reg.render(
        "ask_global_circle",
        person_json={
            "person_id": "01931b2c-4d5e-7000-8000-000000000099",
            "display_name": "全部好友",
            "tier": "crystal",
            "role_tag": "全局友圈速览",
            "traits": ["人物档案：阿宁（芒果过敏）", "人物档案：老周（戒酒三个月）"],
        },
        confirmed_facts_json=[
            {
                "record_id": "01931b2c-4d5e-7000-8000-000000000031",
                "fact_id": "01931b2c-4d5e-7000-8000-000000000032",
                "fact_type": "taboo",
                "content": "【阿宁】对芒果严重过敏",
                "happened_on": "2026-10-12",
            }
        ],
        referenced_materials_json=[],
        rolling_summary=None,
        recent_turns_json=[],
        safety_override="normal",
        user_query="周末叫阿宁和老周一起聚餐吃火锅有什么忌口要注意？",
    ).rendered_text
    assert "无法跨人物读取" not in global_rendered
    assert "阿宁" in global_rendered
    assert "01931b2c-4d5e-7000-8000-000000000031" in global_rendered


@pytest.mark.parametrize(
    ("tier", "is_global"),
    [
        ("gold", False),
        ("crystal", False),
        ("silver", False),
        ("crystal", True),
    ],
)
def test_cupid_static_system_instruction_exceeds_4200_tokens_and_is_volatile_free(
    tier: str,
    is_global: bool,
) -> None:
    """Airi volatile-free prefix rule: >= 4,200 tokens, deterministic, 0 dates/timestamps/UUIDs."""
    prefix_1 = build_cupid_static_system_instruction(tier=tier, is_global=is_global)
    prefix_2 = build_cupid_static_system_instruction(tier=tier, is_global=is_global)
    assert prefix_1 == prefix_2

    # Must exceed >= 4,096 implicit cache floor (and >= 4,200 safety margin) across estimators!
    assert estimate_cupid_tokens(prefix_1) >= 4200
    assert estimate_token_count(prefix_1) >= 4200
    enc = tiktoken.get_encoding("o200k_base")
    assert len(enc.encode(prefix_1)) >= 4200

    # Zero volatile timestamps, ISO dates, or hex UUIDs
    assert _ISO_DATE_RE.findall(prefix_1) == []
    assert _CLOCK_TIME_RE.findall(prefix_1) == []
    assert _HEX_UUID_RE.findall(prefix_1) == []

    # Tier & scope isolation inside static prefix
    if tier == "silver":
        assert "护主铁证同盟" in prefix_1
        assert "温和换位" not in prefix_1
        assert "低压力破冰" not in prefix_1
    if is_global:
        assert "无法跨人物读取" not in prefix_1

    # Positive Cupid exemplars inside the static prefix itself must be 100% free of AI slop!
    assert lint_anti_ai_slop(prefix_1) == []


def test_ccv3_lorebook_8_scenarios_constant_anchor_and_2hop_recursive_activation() -> None:
    """CCv3 Lorebook covers 8 youth social scenarios with constant anchor + 2-hop scan_depth=2."""
    situational = [e for e in CUPID_LOREBOOK_ENTRIES if not e.constant]
    constants = [e for e in CUPID_LOREBOOK_ENTRIES if e.constant]
    assert len(situational) == 8
    assert len(constants) >= 1
    assert all(isinstance(e, LorebookEntry) for e in CUPID_LOREBOOK_ENTRIES)

    # 1. Verify all 8 scenarios can be activated cleanly
    probes = [
        ("老周刚分手半夜一点喊我去撸串", "gold", "late_night_breakup_skewers"),
        ("满子今天发了朋友圈却一直已读不回我消息", "gold", "bestie_read_no_reply_misunderstanding"),
        ("合租室友公摊水电费一直不好意思催", "crystal", "roommate_money_boundary_tug"),
        ("周末叫阿宁满子老周一起聚餐火锅排雷忌口", "gold", "group_dining_taboo_matchmaking"),
        ("暧昧对象冷战两周突然发消息问在吗", "gold", "ex_ambiguous_sudden_ping"),
        ("同事在周会上当着主管面把延期锅甩给我", "crystal", "workplace_friend_scapegoat_defense"),
        ("下周闺蜜过生日纪念日送什么礼物走心", "gold", "birthday_anniversary_thoughtful_gift"),
        ("赵凯欠款一千八违约赖账不还怎么靠转账回单取证", "silver", "silver_default_debt_evidence"),
    ]
    for q, tier, expected_id in probes:
        active = activate_lorebook_entries(q, tier=tier, max_entries=2)
        active_ids = [e.id for e in active if not e.constant]
        assert expected_id in active_ids, (
            f"Expected {expected_id} for query={q!r}, got {active_ids}"
        )

    # 2. Verify true 2-hop recursive keyword activation:
    # Query mentions ONLY birthday gift ("过生日送什么惊喜礼物"), zero mention of dining/allergy;
    # Hop-1 (`birthday_anniversary_thoughtful_gift`) contains cake/restaurant allergy cue -> Hop-2 activates `group_dining_taboo_matchmaking`!
    hop_entries = activate_lorebook_entries(
        "下周挚友过生日想准备个惊喜礼物",
        tier="gold",
        max_entries=2,
    )
    hop_ids = [e.id for e in hop_entries if not e.constant]
    assert hop_ids[0] == "birthday_anniversary_thoughtful_gift"
    assert "group_dining_taboo_matchmaking" in hop_ids

    # 3. Verify scan_depth=2 recent_context activation when current query is brief ("那我该怎么回他？")
    rendered_ctx = select_situational_exemplars(
        "那我该怎么回他微信？",
        tier="gold",
        recent_context="user: 老周刚分手半夜喊我去吃烧烤撸串\nassistant: 他嘴硬着呢",
        max_entries=2,
    )
    assert "常驻" in rendered_ctx or "Constant" in rendered_ctx
    assert "撸串" in rendered_ctx or "烧烤" in rendered_ctx or "嘴硬" in rendered_ctx
    assert lint_anti_ai_slop(rendered_ctx) == []

    # 4. Silver tier must NEVER activate Gold warm reconciliation exemplars
    silver_lore = activate_lorebook_entries(
        "他刚分手半夜突然发消息已读不回还欠款不还",
        tier="silver",
        max_entries=3,
    )
    for entry in silver_lore:
        assert "silver" in entry.allowed_tiers


def test_humanizer_zh_31_patterns_and_unslop_code_span_safety() -> None:
    """Humanizer-zh 31 Chinese AI-slop rules + unslop code-span-safe performative-balance detection."""
    assert len(HUMANIZER_ZH_31_PATTERNS) == 31

    slop_samples = [
        "总而言之，你们的友谊还是非常深厚的。",
        "值得注意的是，他最近工作压力确实比较大。",
        "一方面你要理解他的难处，另一方面你也要表达自己的诉求。",
        "作为AI，我无法替你做出最终决定。",
        "真正的友谊是一场双向奔赴的旅程！",
        "他这次特意留了画册，真是情绪价值拉满！",
        "我非常理解你的感受，换作是我也会难过。",
        "他不仅记得你的口味，而且还提前订好了位置。",
        "这并不是因为你太敏感，而是因为你太在乎这段关系了。",
        "建议你找个合适的时间与他进行沟通和进行交流。",
        "建立清晰的边界在合租关系中至关重要。",
        "这种沟通方式能够为你们的关系赋能并形成闭环。",
        "让我们一起深呼吸，试着与自己和解，拥抱内在的小孩。",
        "希望这对你有帮助！如果你还有其他问题，随时告诉我。",
        "祝你早日走出阴霾，拥抱美好的明天！",
    ]
    for sample in slop_samples:
        hits = lint_anti_ai_slop(sample)
        assert hits, f"Expected Humanizer-zh violation on {sample!r}, got []"

    # Code-span safety (`unslop` MIT): slop quoted inside inline backticks or fenced blocks is ignored!
    code_wrapped = (
        "别发那种像客服一样的 `我非常理解你的感受，总而言之希望这对你有帮助`，\n"
        "```text\n一方面...另一方面... 作为AI 值得注意的是 情绪价值拉满\n```\n"
        "你就直接发：「刚忙完看到消息，那家潮汕砂锅粥还开着，要不要下楼喝一碗？」"
    )
    assert lint_anti_ai_slop(code_wrapped) == []

    # Authentic colloquial Chinese Cupid best-friend reply has 0 false positives
    natural_cupid = (
        "老周那句「早翻篇了」你听听就行——他现在体检转氨酶偏高连酒都不敢沾，"
        "大凌晨一点专门摇你去撸串，摆明了是一个人待着憋得慌想找你坐会儿，又拉不下脸卖惨。"
        "你别直接戳破他失恋，顺手带两瓶冰镇乌龙茶过去最对路。"
    )
    assert lint_anti_ai_slop(natural_cupid) == []
