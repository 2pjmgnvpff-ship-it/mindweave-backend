"""Pure domain currency extraction, countermeasure parsing, and Markdown/text synthesis for Silver Dispute Ledgers.

Upgraded with:
1. `cn2an` colloquial spoken CNY amount fallback (`"欠了一千八百五" -> Decimal("1850.00")`,
   `"转了三千二" -> Decimal("3200.00")`, `"三百一十二块五" -> Decimal("312.50")`).
2. Strict `GB 45438-2025` Appendix E 7-field ASCII `"AIGC"` provenance envelope on synthesized
   ledger exports while leaving raw user-uploaded documentary evidence SHA-256 digests 100% untouched.

Zero framework, database, HTTP, or vendor SDK imports (enforced by `.importlinter`).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

import cn2an

from mindweave.shared.aigc_provenance import build_gb45438_aigc_envelope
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

_TWO_PLACES = Decimal("0.01")

_CURRENCY_SYMBOL_RE = re.compile(r"[¥￥]\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?")
# Supports both `312元` / `312.50块` and spoken trailing tenths like `312块5` / `312元5角`
_CURRENCY_UNIT_RE = re.compile(
    r"(?<![0-9.-])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.([0-9]{1,2}))?\s*(?:元|块钱|块)"
    r"(?:\s*([1-9])(?:\s*(?:角|毛))?(?![0-9]))?(?![/月年天时])"
)
_DEBT_CONTEXT_RE = re.compile(
    r"(?:借了|借的|借给|借我|借款|欠了|欠我|欠他|欠她|欠款|转了|转给|转我|转账|"
    r"少转(?:了)?|差额|押金|垫付(?:了)?|房租|水电(?:费)?|还了|付了|赔了)"
    r"\s*([0-9]{2,7}(?:\.[0-9]{1,2})?)(?![0-9年月日号点时分秒:-])"
)
_BARE_CN_SPOKEN_AMOUNT_RE = re.compile(r"^[零一二两三四五六七八九十百千万亿点元块角毛\s]+$")
_CN_NUMERAL_TRIGGER_RE = re.compile(r"[一二两三四五六七八九十百千万亿]")
_CN_SPOKEN_MONEY_SPAN_RE = re.compile(
    r"(?:"
    r"(?:借了|借的|借给|借我|借款|欠了|欠我|欠他|欠她|欠款|转了|转给|转我|转账|"
    r"少转(?:了)?|差额|押金|垫付(?:了)?|房租|水电(?:费)?|还了|付了|赔了)"
    r"\s*[一二两三四五六七八九十百千万亿零点]{2,12}(?:\s*(?:元|块钱|块)(?:\s*[一二三四五六七八九](?:\s*(?:角|毛))?)?)?"
    r"|"
    r"(?<![0-9])[一二两三四五六七八九十百千万亿零点]{2,12}\s*(?:元|块钱|块)(?:\s*[一二三四五六七八九](?:\s*(?:角|毛))?)?"
    r")"
)
_RUNNING_TOTAL_CUE_RE = re.compile(
    r"(?:一共|总共|合计|共计|总计|加起来(?:一共|共)?)\s*[¥￥]?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)"
)
_NEW_DISTINCT_CHARGE_RE = re.compile(
    r"(?:又借|再次借|再借|另借|新增借款|新借|第二笔|第三笔|额外垫付|又垫付|另垫付|又欠|再欠|另转)"
)
_FOLLOWUP_REFERENCE_CUE_RE = re.compile(
    r"(?:之前|上次|先前|原先|早先|那笔|这笔|上回|问过|催|什么时候转|什么时候还|"
    r"借的|加上|一共|合计|总共|共计|总计|退租|清算|核对|"
    r"还是没还|还没还|仍未还|仍未归还|依然未还|还是没转|还没转|仍未转|仍欠|依然欠|"
    r"逾期|装傻|拖延|未归还)"
)
_BILLING_PERIOD_RE = re.compile(
    r"(?:(?:20[0-9]{2}年)?\s*(?:1[0-2]|0?[1-9])月(?!\s*[0-9]{1,2}[日号])|"
    r"第[一二三四五六七八九十0-9]+(?:期|个月|季度)|Q[1-4])"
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


def _quantize_cny(raw_str: str) -> Decimal | None:
    try:
        dec = Decimal(raw_str).quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None
    return dec if dec > Decimal("0.00") else None


def _scan_numeric_cny_decimals(candidate_text: str) -> list[Decimal]:
    found: list[Decimal] = []
    covered_spans: list[tuple[int, int]] = []

    def _overlaps(span: tuple[int, int]) -> bool:
        s0, e0 = span
        return any(s0 < e1 and s1 < e0 for s1, e1 in covered_spans)

    def _append_parts(
        span: tuple[int, int],
        whole: str,
        frac: str | None,
        spoken_tenth: str | None = None,
    ) -> None:
        if _overlaps(span):
            return
        cleaned = whole.replace(",", "")
        if frac:
            val_str = f"{cleaned}.{frac}"
        elif spoken_tenth:
            val_str = f"{cleaned}.{spoken_tenth}0"
        else:
            val_str = cleaned
        dec = _quantize_cny(val_str)
        if dec is not None:
            covered_spans.append(span)
            if dec not in found:
                found.append(dec)

    for m in _CURRENCY_SYMBOL_RE.finditer(candidate_text):
        _append_parts(m.span(), m.group(1), m.group(2))

    for m in _CURRENCY_UNIT_RE.finditer(candidate_text):
        _append_parts(m.span(), m.group(1), m.group(2), m.group(3))

    for m in _DEBT_CONTEXT_RE.finditer(candidate_text):
        _append_parts(m.span(1), m.group(1), None)

    return found


def extract_cny_decimals(
    text: str,
    card_meta: Mapping[str, Any] | None = None,
) -> list[Decimal]:
    """Extract deduplicated positive CNY `Decimal('0.00')` amounts, including `cn2an` colloquial speech."""
    if card_meta:
        for key in ("amountCny", "amount"):
            raw_val = card_meta.get(key)
            if isinstance(raw_val, int | float | Decimal) and not isinstance(raw_val, bool):
                dec = _quantize_cny(str(raw_val))
                if dec is not None:
                    return [dec]

    if not text:
        return []

    direct = _scan_numeric_cny_decimals(text)
    if not _CN_NUMERAL_TRIGGER_RE.search(text):
        return direct

    merged = list(direct)
    # Only convert isolated spoken Chinese money spans (never blind-transforming Arabic digits
    # adjacent to idioms like `312一共2112`, which would falsely concatenate `312` + `1` -> `3121`!).
    for span_match in _CN_SPOKEN_MONEY_SPAN_RE.finditer(text):
        try:
            transformed_span = str(cn2an.transform(span_match.group(0), "cn2an"))
        except Exception:
            transformed_span = ""
        if not transformed_span:
            continue
        for dec in _scan_numeric_cny_decimals(transformed_span):
            if dec not in merged:
                merged.append(dec)

    if not merged and _BARE_CN_SPOKEN_AMOUNT_RE.fullmatch(text.strip()):
        try:
            bare = str(cn2an.transform(text.strip(), "cn2an")).strip()
        except Exception:
            bare = ""
        if re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", bare):
            dec = _quantize_cny(bare)
            if dec is not None:
                merged.append(dec)

    return merged


def parse_colloquial_cny_amount(text: str) -> Decimal | None:
    """Parse the primary colloquial Chinese CNY amount (e.g. `'欠了一千八百五' -> Decimal('1850.00')`)."""
    extracted = extract_cny_decimals(text)
    return extracted[0] if extracted else None


def extract_cny_amounts(text: str, card_meta: Mapping[str, Any] | None = None) -> list[float]:
    """Extract deduplicated positive CNY amounts (`¥1,800`, `312元`, `欠了一千八百五`) as rounded floats."""
    return [round(float(d), 2) for d in extract_cny_decimals(text, card_meta=card_meta)]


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
    aigc: dict[str, str] = field(default_factory=dict)


def filter_entry_principal_decimals(text: str, amounts: Sequence[float | Decimal]) -> list[Decimal]:
    """Exclude derived running-total summaries (e.g., `合计2112元` == 1800 + 312) within a single entry."""
    running_sum_vals: set[Decimal] = set()
    for m in _RUNNING_TOTAL_CUE_RE.finditer(text or ""):
        d = _quantize_cny(m.group(1).replace(",", ""))
        if d is not None:
            running_sum_vals.add(d)

    entry_decs: list[Decimal] = []
    for raw_amt in amounts:
        d = _quantize_cny(str(raw_amt))
        if d is not None:
            entry_decs.append(d)

    if not running_sum_vals or len(entry_decs) < 2:
        return entry_decs

    principals: list[Decimal] = []
    for dec in entry_decs:
        if dec in running_sum_vals:
            other_sum = sum((x for x in entry_decs if x != dec), Decimal("0.00"))
            if dec == other_sum:
                continue
        principals.append(dec)
    return principals


def compute_entry_amount_total(text: str, amounts: Sequence[float | Decimal]) -> float:
    """Compute a single dispute ledger entry's non-double-counted CNY total."""
    principals = filter_entry_principal_decimals(text, amounts)
    return round(float(sum(principals, Decimal("0.00"))), 2)


def _extract_billing_periods(text: str) -> frozenset[str]:
    return frozenset("".join(m.group(0).split()) for m in _BILLING_PERIOD_RE.finditer(text or ""))


def _compute_deduplicated_ledger_total(ordered: Sequence[DisputeLedgerEntry]) -> float:
    """Compute exact CNY total across chronological narrative entries without double-counting.

    Rules:
    - Running-sum totals preceded by `一共`/`总共`/`合计`/`共计` equal to the sum of prior/sibling
      items are treated as derived summaries rather than additive line items.
    - Genuine follow-up / chase re-mentions (`之前`, `上次`, `问过`, `催`, `什么时候转`, `借的`,
      `还是没还`, `加上`, `退租清算`) of an already recorded principal are deduplicated.
    - Legitimately distinct recurring charges on distinct dates or distinct billing periods
      (e.g. `1月房租1800元未转`, `2月房租1800元未转`, `3月房租1800元未转`) without follow-up cues,
      as well as explicitly distinct new charges (`又借`, `再借`, `新增借款`, `第二笔`), ARE summed.
    - Duplicate corroborating notes/receipts on the exact same `happened_on` date with the same
      amount and no distinct billing period or new-charge cue are deduplicated.
    """
    counted: list[Decimal] = []
    seen_by_amount: dict[Decimal, list[tuple[str, frozenset[str]]]] = {}

    for entry in ordered:
        combined_text = f"{entry.title} {entry.summary}".strip()
        running_sum_vals: set[Decimal] = set()
        for m in _RUNNING_TOTAL_CUE_RE.finditer(combined_text):
            d = _quantize_cny(m.group(1).replace(",", ""))
            if d is not None:
                running_sum_vals.add(d)

        entry_decs = filter_entry_principal_decimals(combined_text, entry.amounts)
        has_followup_cue = bool(_FOLLOWUP_REFERENCE_CUE_RE.search(combined_text))
        is_explicit_new_charge = (
            bool(_NEW_DISTINCT_CHARGE_RE.search(combined_text)) and not has_followup_cue
        )
        entry_periods = _extract_billing_periods(combined_text)
        prior_total = sum(counted, Decimal("0.00"))

        for dec in entry_decs:
            if dec in running_sum_vals and prior_total > Decimal("0.00") and dec == prior_total:
                continue

            prior_occurrences = seen_by_amount.get(dec)
            if prior_occurrences is not None:
                if is_explicit_new_charge:
                    should_count = True
                elif has_followup_cue:
                    should_count = False
                elif entry_periods and all(
                    entry_periods.isdisjoint(prev_periods) for _, prev_periods in prior_occurrences
                ):
                    should_count = True
                elif all(prev_date != entry.happened_on for prev_date, _ in prior_occurrences):
                    should_count = True
                else:
                    should_count = False

                if not should_count:
                    continue

            counted.append(dec)
            seen_by_amount.setdefault(dec, []).append((entry.happened_on, entry_periods))

    return round(float(sum(counted, Decimal("0.00"))), 2)


def build_dispute_ledger_export(
    *,
    person_id: UUID,
    person_name: str,
    role_tag: str,
    tier: Tier,
    generated_at: datetime,
    entries: Sequence[DisputeLedgerEntry],
) -> BuiltDisputeLedger:
    """Assemble chronological entries, deduplicated CNY total, SHA-256 manifest, Markdown, and GB 45438 AIGC label."""
    from dataclasses import replace

    raw_ordered = sorted(
        entries, key=lambda e: (e.happened_on, e.recorded_at.isoformat(), str(e.id))
    )
    ordered: list[DisputeLedgerEntry] = []
    for entry in raw_ordered:
        combined_text = f"{entry.title} {entry.summary}".strip()
        effective_total = compute_entry_amount_total(combined_text, entry.amounts)
        if effective_total != entry.amount_total:
            ordered.append(replace(entry, amount_total=effective_total))
        else:
            ordered.append(entry)
    total_amount = _compute_deduplicated_ledger_total(ordered)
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

    rendered_markdown = "\n".join(md_lines).strip() + "\n"
    rendered_plain = "\n".join(txt_lines).strip()
    md_sha256 = hashlib.sha256(rendered_markdown.encode("utf-8")).hexdigest()[:32]
    aigc_envelope = build_gb45438_aigc_envelope(
        content_id=f"ledger-{person_id}",
        content_sha256=md_sha256,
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
        markdown=rendered_markdown,
        plain_text=rendered_plain,
        aigc=aigc_envelope,
    )
