"""Pure unit tests for People monogram prefix stripping, Silver Vault partition, and CNY parsing."""

from __future__ import annotations

from mindweave.core.ids import new_id
from mindweave.modules.people.domain.copy_policy import derive_monogram
from mindweave.modules.people.domain.dispute_ledger import extract_cny_amounts
from mindweave.modules.people.domain.tier_transition import (
    PersonRankEntry,
    partition_dock_and_vault_ids,
)
from mindweave.shared.enums import PersonState, Tier


def test_monogram_prefix_stripping_and_dock_vault_partition() -> None:
    """Verify UX-P0-05 monogram prefix stripping and dock/Silver vault separation."""
    assert derive_monogram("室友赵凯") == "赵"
    assert derive_monogram("阿K") == "K"
    assert derive_monogram("房东王姐") == "王"
    assert derive_monogram("主管陆明") == "陆"
    assert derive_monogram("同事林溪") == "林"
    assert derive_monogram("前任陈某") == "陈"
    assert derive_monogram("学长周叙白") == "周"
    assert derive_monogram("学姐苏晚晴") == "苏"
    assert derive_monogram("老板") == "老"
    assert derive_monogram("沈清秋") == "沈"
    assert derive_monogram("kevin chen") == "K"

    p_gold = new_id()
    p_silver = new_id()
    p_crystal = new_id()
    entries = [
        PersonRankEntry(p_gold, Tier.GOLD, "a0", PersonState.ACTIVE),
        PersonRankEntry(p_silver, Tier.SILVER, "a1", PersonState.ACTIVE),
        PersonRankEntry(p_crystal, Tier.CRYSTAL, "a0", PersonState.ACTIVE),
    ]
    dock_ids, vault_ids = partition_dock_and_vault_ids(entries)
    assert dock_ids == [p_gold, p_crystal]
    assert vault_ids == [p_silver]

    assert extract_cny_amounts("2026-08-19 借款 ¥1,800，另少转水电差额 312元") == [1800.0, 312.0]
