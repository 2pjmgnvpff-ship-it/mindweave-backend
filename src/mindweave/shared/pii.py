"""Deterministic pre-LLM PII masker and reversible PII Vault v2 (PIA v0.2 Shield 3).

Combines:
1. Irreversible hard-credential redaction: 18-digit mainland ID card (ISO 7064 checksum,
   including space/hyphen-segmented input), Luhn-valid 16-19 digit bank cards, and explicit
   password/PIN literals (`[REDACTED_ID_CARD]`, `[REDACTED_BANK_CARD]`, `[REDACTED_SECRET]`).
2. Reversible contact & doorplate PII Vault (`PiiVaultMap`):
   - `phonenumbers` (`phonenumberslite`) `PhoneNumberMatcher(..., "CN")` E.164-deduplicated
     `[PHONE_k]` masking with zero false positives on 13-digit Unix millisecond timestamps,
     order/waybill numbers, or public 400/800/short crisis hotlines.
   - `email_validator` RFC 5322 syntax validation for `[EMAIL_k]`.
   - Clean-room `helan` (`MIT`) contextual WeChat ID rules (`[WECHAT_k]`) and dual-anchored
     street + doorplate rules (`[ADDR_k]`, never masking bare city or landmark names).
   - Case, whitespace, hyphen, and full-width bracket tolerant `rehydrate_pii_tokens`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

import phonenumbers
from email_validator import EmailNotValidError, validate_email
from phonenumbers import Leniency, PhoneNumberFormat, PhoneNumberMatcher, PhoneNumberType

type PiiVaultMap = dict[str, str]

_ID18_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID18_CHECKSUM = "10X98765432"

# Candidate 18-char mainland resident ID (contiguous or 6-8-4 space/hyphen segmented)
_ID18_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"([1-9]\d{5}[\s-]?(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])[\s-]?\d{3}[\dXx])"
    r"(?![0-9A-Za-z])"
)

# Candidate 16-19 digit bank card (right-guarded against trailing 0-9/X/x to prevent ID collision)
_BANK_CARD_RE = re.compile(
    r"(?<![0-9A-Za-z])([3-6]\d{3}(?:[\s-]?\d{4}){3}(?:[\s-]?\d{1,3})?)(?![0-9A-Za-z])"
)

# Explicit password / PIN / CVV disclosure in prose
_PASSWORD_RE = re.compile(
    r"((?:密码|开机密码|锁屏密码|支付密码|银行卡密码|取款密码|PIN码|口令)\s*(?:是|为|改为|[：:=])\s*)"
    r"([^\s，,。；;！!？?\n]{4,32})",
    re.IGNORECASE,
)

# Candidate RFC 5322 ASCII email span (verified via `email_validator.validate_email`)
_EMAIL_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])"
    r"([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)"
    r"(?![A-Za-z0-9._%+-])"
)

# Unambiguous internal WeChat `wxid_*` handle
_WXID_RE = re.compile(r"(?<![A-Za-z0-9_-])(wxid_[A-Za-z0-9_-]{5,32})(?![A-Za-z0-9_-])")

# Contextual WeChat handle (`helan` MIT pattern: requires explicit 微信 / vx / WeChat anchor)
_CONTEXT_WECHAT_RE = re.compile(
    r"((?:微信号?|vx号?|WeChat(?:\s*ID)?|加(?:我|他|她|对方)?(?:微信|vx))"
    r"\s*(?:是|为|号|[：:=])\s*)"
    r"([A-Za-z][A-Za-z0-9_-]{5,19})(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_CONTEXT_WECHAT_LOOSE_RE = re.compile(
    r"((?:微信号|vx号|WeChat\s*ID|加(?:我|他|她|对方)?(?:微信|vx))\s+)"
    r"([A-Za-z][A-Za-z0-9_-]{5,19})(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)

# Dual-anchored detailed Chinese street + doorplate address (`helan` MIT pattern):
# MUST have both a road/street/community anchor AND a concrete building/unit/room doorplate,
# excluding subway lines (`2号线`), table/question numbers (`3号桌`, `1号题`), and bare cities/landmarks.
_DETAILED_CN_ADDR_RE = re.compile(
    r"(?:[\u4e00-\u9fff]{2,10}(?:省|市|自治区|特别行政区|区|县|街道|镇)){0,4}"
    r"[\u4e00-\u9fff]{1,14}(?:路|街|道|弄|胡同|巷|大道|小区|花园|新村|公寓|大厦|广场|家园|大院)"
    r"\s*(?:\d+|[一二三四五六七八九十百零]+)\s*"
    r"(?:号(?![线桌题页步名车岗])|弄|栋|幢|座|号楼|号院|单元|层|室|房)"
    r"(?:\s*[\u4e00-\u9fff]{0,12}[A-Za-z0-9一二三四五六七八九十\-]*"
    r"(?:号(?![线桌题页步名车岗])|弄|栋|幢|座|号楼|号院|单元|层|楼|室|房))*"
)

# Case, whitespace, hyphen, and full-width bracket tolerant PII token matcher
_REHYDRATE_TOKEN_RE = re.compile(
    r"[\[【［]\s*(PHONE|EMAIL|WECHAT|ADDR)[_\-\s]?(\d+)\s*[\]】］]",
    re.IGNORECASE,
)

_PRIVATE_PHONE_TYPES: frozenset[int] = frozenset(
    {
        PhoneNumberType.MOBILE,
        PhoneNumberType.FIXED_LINE,
        PhoneNumberType.FIXED_LINE_OR_MOBILE,
        PhoneNumberType.PERSONAL_NUMBER,
        PhoneNumberType.VOIP,
    }
)

_TEST_RESERVED_SUFFIXES: tuple[str, ...] = (".local", ".test")


@dataclass(frozen=True, slots=True)
class PiiMaskResult:
    masked_text: str
    masked_id_cards: int = 0
    masked_bank_cards: int = 0
    masked_secrets: int = 0
    masked_phones: int = 0
    masked_emails: int = 0
    masked_wechats: int = 0
    masked_addresses: int = 0

    @property
    def any_masked(self) -> bool:
        return (
            self.masked_id_cards
            + self.masked_bank_cards
            + self.masked_secrets
            + self.masked_phones
            + self.masked_emails
            + self.masked_wechats
            + self.masked_addresses
        ) > 0


def is_valid_cn_id18(candidate: str) -> bool:
    compact = candidate.replace(" ", "").replace("-", "")
    if len(compact) != 18:
        return False
    digits = compact[:17]
    if not digits.isdigit():
        return False
    total = sum(int(d) * w for d, w in zip(digits, _ID18_WEIGHTS, strict=True))
    expected = _ID18_CHECKSUM[total % 11]
    return compact[17].upper() == expected


def is_luhn_valid(digits: str) -> bool:
    if not digits.isdigit() or not (16 <= len(digits) <= 19):
        return False
    if len(set(digits)) == 1:
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def validate_rfc_or_local_email(candidate: str) -> str:
    """Validate email syntax via `email_validator` (zero DNS calls), allowing multi-label `.local`/`.test`."""
    cleaned = candidate.strip()
    if not cleaned or "@" not in cleaned:
        raise ValueError("Invalid email address")

    local_part, _, domain_part = cleaned.rpartition("@")
    lower_domain = domain_part.lower()
    for suffix in _TEST_RESERVED_SUFFIXES:
        if lower_domain.endswith(suffix):
            prefix_domain = domain_part[: -len(suffix)]
            if not prefix_domain or prefix_domain.startswith(".") or prefix_domain.endswith("."):
                raise ValueError("Invalid email domain")
            probe_addr = f"{local_part}@{prefix_domain}.example.com"
            try:
                validated = validate_email(probe_addr, check_deliverability=False)
            except EmailNotValidError as exc:
                raise ValueError(str(exc)) from exc
            normalized_prefix = validated.domain[: -len(".example.com")]
            return f"{validated.local_part}@{normalized_prefix}{suffix}"

    try:
        validated = validate_email(cleaned, check_deliverability=False)
    except EmailNotValidError as exc:
        raise ValueError(str(exc)) from exc
    return validated.normalized


def mask_hard_pii(text: str) -> PiiMaskResult:
    """Irreversibly redact government IDs, Luhn bank cards, and explicit password literals."""
    if not text:
        return PiiMaskResult(masked_text=text)

    id_count = 0
    bank_count = 0
    secret_count = 0

    def _replace_id(match: re.Match[str]) -> str:
        nonlocal id_count
        raw = match.group(1)
        if is_valid_cn_id18(raw):
            id_count += 1
            return "[REDACTED_ID_CARD]"
        return raw

    out = _ID18_RE.sub(_replace_id, text)

    def _replace_bank(match: re.Match[str]) -> str:
        nonlocal bank_count
        raw = match.group(1)
        compact = raw.replace(" ", "").replace("-", "")
        if is_luhn_valid(compact):
            bank_count += 1
            return "[REDACTED_BANK_CARD]"
        return raw

    out = _BANK_CARD_RE.sub(_replace_bank, out)

    def _replace_secret(match: re.Match[str]) -> str:
        nonlocal secret_count
        secret_count += 1
        return f"{match.group(1)}[REDACTED_SECRET]"

    out = _PASSWORD_RE.sub(_replace_secret, out)

    return PiiMaskResult(
        masked_text=out,
        masked_id_cards=id_count,
        masked_bank_cards=bank_count,
        masked_secrets=secret_count,
    )


def contains_hard_pii(text: str) -> bool:
    """Return True if `text` contains any hard financial/government/secret credential."""
    return mask_hard_pii(text).any_masked


def _allocate_vault_token(
    *,
    kind: str,
    dedup_key: str,
    raw_value: str,
    seen_by_key: dict[tuple[str, str], str],
    counters: dict[str, int],
    vault: PiiVaultMap,
) -> str:
    composite_key = (kind, dedup_key)
    existing_token = seen_by_key.get(composite_key)
    if existing_token is not None:
        return existing_token
    next_idx = counters.get(kind, 0) + 1
    counters[kind] = next_idx
    token = f"[{kind}_{next_idx}]"
    seen_by_key[composite_key] = token
    vault[token] = raw_value
    return token


def _mask_phones_with_phonenumbers(
    text: str,
    *,
    seen_by_key: dict[tuple[str, str], str],
    counters: dict[str, int],
    vault: PiiVaultMap,
) -> str:
    matches: list[tuple[int, int, str, str]] = []
    for match in PhoneNumberMatcher(text, "CN", leniency=Leniency.VALID):
        if phonenumbers.number_type(match.number) not in _PRIVATE_PHONE_TYPES:
            continue
        start, end = match.start, match.end
        # Guard against alphanumeric tracking numbers or partial token collisions
        if start > 0 and (
            text[start - 1].isdigit() or (text[start - 1].isascii() and text[start - 1].isalpha())
        ):
            continue
        if end < len(text) and (
            text[end].isdigit() or (text[end].isascii() and text[end].isalpha())
        ):
            continue
        e164 = phonenumbers.format_number(match.number, PhoneNumberFormat.E164)
        matches.append((start, end, match.raw_string, e164))

    if not matches:
        return text

    parts: list[str] = []
    cursor = 0
    for start, end, raw_phone, e164 in matches:
        if start < cursor:
            continue
        parts.append(text[cursor:start])
        token = _allocate_vault_token(
            kind="PHONE",
            dedup_key=e164,
            raw_value=raw_phone,
            seen_by_key=seen_by_key,
            counters=counters,
            vault=vault,
        )
        parts.append(token)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def mask_pii_with_vault(text: str) -> tuple[str, PiiVaultMap]:
    """Mask irreversible hard PII and reversible contact/address PII into a per-call `PiiVaultMap`."""
    if not text:
        return text, {}

    vault: PiiVaultMap = {}
    seen_by_key: dict[tuple[str, str], str] = {}
    counters: dict[str, int] = {}

    # 1. Irreversible hard credentials first (ID18, Luhn bank cards, passwords)
    out = mask_hard_pii(text).masked_text

    # 2. RFC-validated email addresses -> `[EMAIL_k]`
    def _replace_email(match: re.Match[str]) -> str:
        raw_email = match.group(1)
        try:
            normalized = validate_rfc_or_local_email(raw_email)
        except ValueError:
            return raw_email
        return _allocate_vault_token(
            kind="EMAIL",
            dedup_key=normalized.lower(),
            raw_value=raw_email,
            seen_by_key=seen_by_key,
            counters=counters,
            vault=vault,
        )

    out = _EMAIL_CANDIDATE_RE.sub(_replace_email, out)

    # 3. Validated CN mobile/landline phone numbers -> `[PHONE_k]`
    out = _mask_phones_with_phonenumbers(
        out,
        seen_by_key=seen_by_key,
        counters=counters,
        vault=vault,
    )

    # 4. WeChat handles (`wxid_*` + explicit 微信/vx/WeChat contextual handles) -> `[WECHAT_k]`
    def _replace_wxid(match: re.Match[str]) -> str:
        raw_wx = match.group(1)
        return _allocate_vault_token(
            kind="WECHAT",
            dedup_key=raw_wx.lower(),
            raw_value=raw_wx,
            seen_by_key=seen_by_key,
            counters=counters,
            vault=vault,
        )

    def _replace_ctx_wechat(match: re.Match[str]) -> str:
        prefix, raw_wx = match.group(1), match.group(2)
        if raw_wx.upper().startswith(("PHONE_", "EMAIL_", "WECHAT_", "ADDR_", "REDACTED_")):
            return match.group(0)
        token = _allocate_vault_token(
            kind="WECHAT",
            dedup_key=raw_wx.lower(),
            raw_value=raw_wx,
            seen_by_key=seen_by_key,
            counters=counters,
            vault=vault,
        )
        return f"{prefix}{token}"

    out = _WXID_RE.sub(_replace_wxid, out)
    out = _CONTEXT_WECHAT_RE.sub(_replace_ctx_wechat, out)
    out = _CONTEXT_WECHAT_LOOSE_RE.sub(_replace_ctx_wechat, out)

    # 5. Detailed street + building/room doorplate addresses -> `[ADDR_k]`
    def _replace_addr(match: re.Match[str]) -> str:
        raw_addr = match.group(0)
        return _allocate_vault_token(
            kind="ADDR",
            dedup_key=re.sub(r"\s+", "", raw_addr),
            raw_value=raw_addr,
            seen_by_key=seen_by_key,
            counters=counters,
            vault=vault,
        )

    out = _DETAILED_CN_ADDR_RE.sub(_replace_addr, out)
    return out, vault


def redact_pii(text: str) -> str:
    """Redact all hard and contact/address PII without retaining a vault."""
    masked, _ = mask_pii_with_vault(text)
    return masked


def rehydrate_pii_tokens(text: str, vault: Mapping[str, str]) -> str:
    """Restore `[PHONE_1]` / `【phone_1】` / `[ADDR-1]` placeholders from `vault`."""
    if not text or not vault:
        return text

    normalized_lookup: dict[tuple[str, str], str] = {}
    for raw_key, raw_val in vault.items():
        m = _REHYDRATE_TOKEN_RE.fullmatch(raw_key.strip())
        if m is not None:
            normalized_lookup[(m.group(1).upper(), m.group(2))] = raw_val

    if not normalized_lookup:
        return text

    def _restore(match: re.Match[str]) -> str:
        kind = match.group(1).upper()
        idx = match.group(2)
        replacement = normalized_lookup.get((kind, idx))
        return replacement if replacement is not None else match.group(0)

    return _REHYDRATE_TOKEN_RE.sub(_restore, text)
