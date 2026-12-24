"""Pure domain currency extraction, countermeasure parsing, and Markdown/text synthesis for Silver Dispute Ledgers.

Zero framework, database, HTTP, or vendor SDK imports (enforced by `.importlinter`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from mindweave.shared.enums import Tier

DOCUMENTARY_EVIDENCE_KINDS: frozenset[str] = frozenset(
    {
        "transfer_receipt",
        "utility_bill",
        "chat_evidence",
        "contract",
        "documentary_receipt",
        "receipt",
        "evidence",
    }
)

_CURRENCY_SYMBOL_RE = re.compile(r"[¥￥]\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?")
_CURRENCY_UNIT_RE = re.compile(
    r"(?<![0-9.-])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?\s*(?:元|块钱|块)(?![/月年天时])"
)
_DEBT_CONTEXT_RE = re.compile(
    r"(?:借了|借给|借款|欠我|欠款|少转|差额|押金|垫付|转账)\s*([0-9]{2,6}(?:\.[0-9]{1,2})?)(?![0-9年月日号:-])"
)
_COUNTERMEASURE_CLAUSE_RE = re.compile(
    r"([^。；;\n]*(?:已存|已截存|已留痕|电子回单|书面|录音|合同|凭证|催还|结清|拒绝|退租|报修|账单)[^。；;\n]*)"
)


def is_documentary_evidence_card_meta(card_meta: Mapping[str, Any] | None) -> bool:
    """Return True if `card_meta` marks a record as documentary boundary evidence."""
    if not card_meta:
        return False
    if bool(card_meta.get("isEvidence")) or bool(card_meta.get("isDocumentaryEvidence")):
        return True
    rec_kind = str(card_meta.get("recordKind") or "").strip().lower()
    if rec_kind == "evidence":
        return True
    ev_kind = str(card_meta.get("evidenceKind") or "").strip().lower()
    return ev_kind in DOCUMENTARY_EVIDENCE_KINDS


def extract_cny_amounts(text: str, card_meta: Mapping[str, Any] | None = None) -> list[float]:
    """Extract deduplicated positive CNY amounts (`¥1,800`, `312元`, `借款 1800`) from an entry."""
    if card_meta:
        for key in ("amountCny", "amount"):
            raw_val = card_meta.get(key)
            if isinstance(raw_val, int | float) and not isinstance(raw_val, bool) and raw_val > 0:
                return [round(float(raw_val), 2)]

    if not text:
        return []

    found: list[float] = []

    def _append_num(whole: str, frac: str | None) -> None:
        cleaned = whole.replace(",", "")
        val_str = f"{cleaned}.{frac}" if frac else cleaned
        try:
            num = round(float(val_str), 2)
        except ValueError:
            return
        if num > 0 and num not in found:
            found.append(num)

    for m in _CURRENCY_SYMBOL_RE.finditer(text):
        _append_num(m.group(1), m.group(2))

    for m in _CURRENCY_UNIT_RE.finditer(text):
        _append_num(m.group(1), m.group(2))

    if not found:
        for m in _DEBT_CONTEXT_RE.finditer(text):
            _append_num(m.group(1), None)

    return found


def format_cny_amount(amount: float) -> str:
    """Format a CNY float cleanly as `¥1,800.00`."""
    return f"¥{amount:,.2f}"


def extract_countermeasure(text: str, card_meta: Mapping[str, Any] | None = None) -> str | None:
    """Extract explicit or textual boundary countermeasure note for a ledger entry."""
    if card_meta:
        raw_cm = card_meta.get("countermeasure")
        if isinstance(raw_cm, str) and raw_cm.strip():
            return raw_cm.strip()[:160]
    match = _COUNTERMEASURE_CLAUSE_RE.search(text or "")
    if match:
        clause = match.group(1).strip(" ，,、()（）:：-")
        if clause:
            return clause[:160]
    return None


@dataclass(frozen=True, slots=True)
class DisputeLedgerEntry:
    id: UUID
    record_id: UUID | None
    kind: str
    happened_on: str
    recorded_at: datetime
    title: str
    summary: str
    amounts: list[float]
    amount_total: float
    countermeasure: str | None
    is_evidence: bool
    evidence_kind: str | None
    evidence_sha256: str | None
    evidence_ingested_at: str | None
    media_url: str | None


@dataclass(frozen=True, slots=True)
class DisputeEvidenceManifestItem:
    material_id: UUID
    title: str
    happened_on: str
    evidence_kind: str
    evidence_sha256: str | None
    evidence_ingested_at: str | None
    media_url: str | None


@dataclass(frozen=True, slots=True)
class BuiltDisputeLedger:
    person_id: UUID
    person_name: str
    role_tag: str
    tier: Tier
    generated_at: datetime
    currency: str
    total_amount: float
    formatted_total_amount: str
    entry_count: int
    evidence_count: int
    entries: list[DisputeLedgerEntry]
    evidence_manifest: list[DisputeEvidenceManifestItem]
    countermeasures: list[str]
    markdown: str
    plain_text: str


def build_dispute_ledger_export(
    *,
    person_id: UUID,
    person_name: str,
    role_tag: str,
    tier: Tier,
    generated_at: datetime,
    entries: Sequence[DisputeLedgerEntry],
) -> BuiltDisputeLedger:
    """Assemble chronological entries, summed CNY total, SHA-256 manifest, Markdown, and plain text."""
    ordered = sorted(entries, key=lambda e: (e.happened_on, e.recorded_at.isoformat(), str(e.id)))
    total_amount = round(sum(e.amount_total for e in ordered), 2)
    formatted_total = format_cny_amount(total_amount)

    manifest: list[DisputeEvidenceManifestItem] = []
    countermeasures: list[str] = []
    for item in ordered:
        if item.countermeasure and item.countermeasure not in countermeasures:
            countermeasures.append(item.countermeasure)
        if item.is_evidence and item.record_id is not None:
            manifest.append(
                DisputeEvidenceManifestItem(
                    material_id=item.record_id,
                    title=item.title,
                    happened_on=item.happened_on,
                    evidence_kind=item.evidence_kind or "documentary_receipt",
                    evidence_sha256=item.evidence_sha256,
                    evidence_ingested_at=item.evidence_ingested_at,
                    media_url=item.media_url,
                )
            )

    gen_str = generated_at.strftime("%Y-%m-%d %H:%M UTC")
    role_suffix = f"（{role_tag}）" if role_tag else ""

    md_lines = [
        f"# {person_name}{role_suffix} · 边界留痕与客观凭证时间线",
        "",
        f"- **导出时间**：{gen_str}",
        f"- **记录笔数**：{len(ordered)} 条（含加密书证附件 {len(manifest)} 份）",
        f"- **涉及金额合计**：**{formatted_total}**",
        "",
        "## 一、按时间正序事实与账务明细",
        "",
    ]
    txt_lines = [
        f"【{person_name}{role_suffix} · 边界留痕与客观凭证清单】",
        f"导出时间：{gen_str}",
        f"记录笔数：{len(ordered)} 条（书证附件 {len(manifest)} 份） | 涉及金额合计：{formatted_total}",
        "",
    ]

    if not ordered:
        md_lines.append("_暂无边界留痕记录。_")
        txt_lines.append("暂无边界留痕记录。")
    else:
        for idx, e in enumerate(ordered, start=1):
            amt_badge = f" · 金额 {format_cny_amount(e.amount_total)}" if e.amount_total > 0 else ""
            ev_badge = " · [已附加密书证]" if e.is_evidence else ""
            md_lines.append(f"{idx}. **{e.happened_on}** | **{e.title}**{amt_badge}{ev_badge}")
            md_lines.append(f"   - 事实摘要：{e.summary}")
            if e.countermeasure:
                md_lines.append(f"   - 应对与凭证：{e.countermeasure}")
            if e.evidence_sha256:
                md_lines.append(
                    f"   - 书证 SHA-256：`{e.evidence_sha256}`（入库：{e.evidence_ingested_at or '-'}）"
                )
            txt_lines.append(
                f"{idx}. [{e.happened_on}] {e.title}{amt_badge}{ev_badge}：{e.summary}"
            )

    if manifest:
        md_lines.extend(["", "## 二、客观书证附件哈希清单（SHA-256）", ""])
        txt_lines.extend(["", "【书证附件 SHA-256 校验清单】"])
        for m_idx, mf in enumerate(manifest, start=1):
            sha_label = mf.evidence_sha256 or "pending"
            md_lines.append(
                f"- 附件 {m_idx}：{mf.happened_on} · {mf.title} (`{mf.evidence_kind}`) — SHA-256 `{sha_label}`"
            )
            txt_lines.append(
                f"- 附件 {m_idx}：{mf.happened_on} {mf.title} ({mf.evidence_kind}) SHA-256={sha_label}"
            )

    return BuiltDisputeLedger(
        person_id=person_id,
        person_name=person_name,
        role_tag=role_tag,
        tier=tier,
        generated_at=generated_at,
        currency="CNY",
        total_amount=total_amount,
        formatted_total_amount=formatted_total,
        entry_count=len(ordered),
        evidence_count=len(manifest),
        entries=ordered,
        evidence_manifest=manifest,
        countermeasures=countermeasures,
        markdown="\n".join(md_lines).strip() + "\n",
        plain_text="\n".join(txt_lines).strip(),
    )
