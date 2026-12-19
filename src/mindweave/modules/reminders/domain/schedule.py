"""Pure solar + Chinese lunar calendar reminder scheduling engine (zero IO / SDK imports)."""

from __future__ import annotations

import calendar
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from lunar_python import Lunar, LunarMonth, LunarYear, Solar

from mindweave.shared.enums import ReminderRule

DEFAULT_LEAD_DAYS: tuple[int, ...] = (7, 1, 0)
MAX_LEAD_DAYS = 365
MIN_SUPPORTED_YEAR = 1901
MAX_SUPPORTED_YEAR = 2099


class ReminderScheduleError(ValueError):
    """Raised when reminder rule parameters, calendar bounds, or timezone are invalid."""


@dataclass(frozen=True, slots=True)
class NextFireSlot:
    """Resolved next UTC fire timestamp, lead-day offset, and target Gregorian date."""

    scheduled_for_utc: datetime
    lead_day: int
    occurrence_date: date

    @property
    def fire_at(self) -> datetime:
        return self.scheduled_for_utc


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def validate_timezone_name(timezone: str) -> ZoneInfo:
    cleaned = timezone.strip()
    if not cleaned:
        raise ReminderScheduleError("timezone must not be empty")
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ReminderScheduleError(f"Unknown IANA timezone {timezone!r}") from exc


def normalize_lead_days(lead_days: Sequence[int] | None) -> tuple[int, ...]:
    """Validate, deduplicate, and sort `lead_days` descending (e.g. `(7, 1, 0)`)."""
    if lead_days is None or len(lead_days) == 0:
        return (0,)
    deduped: set[int] = set()
    for raw in lead_days:
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ReminderScheduleError("lead_days entries must be integers")
        if raw < 0 or raw > MAX_LEAD_DAYS:
            raise ReminderScheduleError(
                f"lead_days entry {raw} must be between 0 and {MAX_LEAD_DAYS}"
            )
        deduped.add(raw)
    return tuple(sorted(deduped, reverse=True))


def resolve_solar_yearly_date(solar_year: int, target_month: int, target_day: int) -> date:
    """Resolve Gregorian yearly month/day in `solar_year`, falling back Feb 29 -> Feb 28 in non-leap years."""
    if not (MIN_SUPPORTED_YEAR <= solar_year <= MAX_SUPPORTED_YEAR):
        raise ReminderScheduleError(f"solar_year {solar_year} outside supported calendar range")
    if not (1 <= target_month <= 12):
        raise ReminderScheduleError(f"target_month {target_month} must be in 1..12")
    if not (1 <= target_day <= 31):
        raise ReminderScheduleError(f"target_day {target_day} must be in 1..31")

    # Validate that (target_month, target_day) is valid in a reference leap year (2024).
    try:
        date(2024, target_month, target_day)
    except ValueError as exc:
        raise ReminderScheduleError(
            f"Invalid Gregorian month/day combination ({target_month}-{target_day})"
        ) from exc

    if target_month == 2 and target_day == 29 and not calendar.isleap(solar_year):
        return date(solar_year, 2, 28)
    return date(solar_year, target_month, target_day)


def resolve_lunar_yearly_date(
    lunar_year: int,
    target_month: int,
    target_day: int,
    *,
    is_leap_month: bool = False,
) -> date:
    """Resolve a Chinese lunar month/day in `lunar_year` to its Gregorian `date`.

    Edge-case guarantees:
    1. If `is_leap_month=True` and `lunar_year` does NOT have that leap month,
       cleanly falls back to the regular lunar month `target_month`.
    2. If `target_day=30` (大月生日/除夕) falls in a 29-day lunar month (小月) in `lunar_year`,
       cleanly clamps to day 29 instead of raising `ValueError`.
    """
    if not (MIN_SUPPORTED_YEAR <= lunar_year <= MAX_SUPPORTED_YEAR):
        raise ReminderScheduleError(f"lunar_year {lunar_year} outside supported calendar range")
    if not (1 <= target_month <= 12):
        raise ReminderScheduleError(f"Lunar target_month {target_month} must be in 1..12")
    if not (1 <= target_day <= 30):
        raise ReminderScheduleError(f"Lunar target_day {target_day} must be in 1..30")

    ly = LunarYear.fromYear(lunar_year)
    leap_month_in_year = int(ly.getLeapMonth())  # 0 when no leap month, else 1..12
    effective_month = (
        -target_month if (is_leap_month and leap_month_in_year == target_month) else target_month
    )

    lunar_month_obj = LunarMonth.fromYm(lunar_year, effective_month)
    if lunar_month_obj is None:
        raise ReminderScheduleError(
            f"Unable to resolve lunar month {effective_month} in lunar year {lunar_year}"
        )

    max_day_in_month = int(lunar_month_obj.getDayCount())
    effective_day = min(target_day, max_day_in_month)

    solar = Lunar.fromYmd(lunar_year, effective_month, effective_day).getSolar()
    return date(int(solar.getYear()), int(solar.getMonth()), int(solar.getDay()))


def _local_slot_to_utc(
    occurrence_date: date,
    *,
    lead_day: int,
    fire_hour: int,
    fire_minute: int,
    tz: ZoneInfo,
) -> datetime:
    """Convert a local reminder wall-clock slot to UTC with deterministic DST handling.

    - Fall-back (ambiguous/repeated local time): selects the first occurrence (`fold=0`).
    - Spring-forward (nonexistent local gap): detects mismatch via UTC round-trip and advances
      to the next valid local wall-clock instant (`fold=0`).
    """
    fire_date = occurrence_date - timedelta(days=lead_day)
    naive_dt = datetime(
        fire_date.year,
        fire_date.month,
        fire_date.day,
        fire_hour,
        fire_minute,
        0,
    )
    local_dt = naive_dt.replace(tzinfo=tz, fold=0)
    utc_dt = local_dt.astimezone(UTC)
    if utc_dt.astimezone(tz).replace(tzinfo=None) == naive_dt:
        return utc_dt

    probe_naive = naive_dt
    for _ in range(24 * 60):
        probe_naive += timedelta(minutes=1)
        probe_utc = probe_naive.replace(tzinfo=tz, fold=0).astimezone(UTC)
        if probe_utc.astimezone(tz).replace(tzinfo=None) == probe_naive:
            return probe_utc
    return utc_dt


def resolve_next_lunar_occurrence_date(
    *,
    target_month: int,
    target_day: int,
    is_leap_month: bool = False,
    timezone: str = "Asia/Shanghai",
    reference_utc: datetime,
    fire_hour: int = 9,
    fire_minute: int = 0,
    lead_days: Sequence[int] = DEFAULT_LEAD_DAYS,
) -> date:
    """Resolve the next upcoming Gregorian solar `date` for a Chinese lunar month/day."""
    if isinstance(fire_hour, bool) or not (0 <= fire_hour <= 23):
        raise ReminderScheduleError(f"fire_hour {fire_hour} must be in 0..23")
    if isinstance(fire_minute, bool) or not (0 <= fire_minute <= 59):
        raise ReminderScheduleError(f"fire_minute {fire_minute} must be in 0..59")

    tz = validate_timezone_name(timezone)
    normalized_leads = normalize_lead_days(lead_days)
    ref_norm = _ensure_utc(reference_utc)

    # Validate lunar month/day upfront
    resolve_lunar_yearly_date(2024, target_month, target_day, is_leap_month=is_leap_month)

    anchor_local = ref_norm.astimezone(tz)
    anchor_lunar_year = int(
        Solar.fromYmd(anchor_local.year, anchor_local.month, anchor_local.day).getLunar().getYear()
    )

    for year_offset in (-1, 0, 1, 2):
        cand_lunar_year = anchor_lunar_year + year_offset
        if not (MIN_SUPPORTED_YEAR <= cand_lunar_year <= MAX_SUPPORTED_YEAR):
            continue
        occ_date = resolve_lunar_yearly_date(
            cand_lunar_year,
            target_month,
            target_day,
            is_leap_month=is_leap_month,
        )
        for lead_day in normalized_leads:
            slot_utc = _local_slot_to_utc(
                occ_date,
                lead_day=lead_day,
                fire_hour=fire_hour,
                fire_minute=fire_minute,
                tz=tz,
            )
            if slot_utc >= ref_norm:
                return occ_date

    raise ReminderScheduleError(
        f"Unable to resolve next lunar occurrence for month={target_month}, day={target_day}"
    )


def compute_next_fire_slot(
    *,
    rule: ReminderRule | str,
    timezone: str = "Asia/Shanghai",
    fire_hour: int = 9,
    fire_minute: int = 0,
    lead_days: Sequence[int] = DEFAULT_LEAD_DAYS,
    once_date: date | None = None,
    is_lunar: bool = False,
    target_month: int | None = None,
    target_day: int | None = None,
    is_leap_month: bool = False,
    reference_utc: datetime | None = None,
    after_utc: datetime | None = None,
) -> NextFireSlot | None:
    """Compute the earliest upcoming `(scheduled_for_utc, lead_day)` fire slot.

    - When `after_utc` is supplied (advancing after a fired slot), selects slots strictly `> after_utc`
      (and `>= reference_utc` if both are supplied).
    - When only `reference_utc` is supplied (initial creation / activation), selects slots `>= reference_utc`.
    - Returns `None` for `ReminderRule.ONCE` once all lead slots for `once_date` have passed.
    """
    try:
        rule_enum = ReminderRule(rule)
    except ValueError as exc:
        raise ReminderScheduleError(f"Unsupported reminder rule {rule!r}") from exc

    if isinstance(fire_hour, bool) or not (0 <= fire_hour <= 23):
        raise ReminderScheduleError(f"fire_hour {fire_hour} must be in 0..23")
    if isinstance(fire_minute, bool) or not (0 <= fire_minute <= 59):
        raise ReminderScheduleError(f"fire_minute {fire_minute} must be in 0..59")

    tz = validate_timezone_name(timezone)
    normalized_leads = normalize_lead_days(lead_days)

    if reference_utc is None and after_utc is None:
        raise ReminderScheduleError("At least one of reference_utc or after_utc must be provided")

    ref_norm = _ensure_utc(reference_utc) if reference_utc is not None else None
    after_norm = _ensure_utc(after_utc) if after_utc is not None else None

    def _is_eligible(slot_utc: datetime) -> bool:
        if after_norm is not None and slot_utc <= after_norm:
            return False
        if ref_norm is not None and slot_utc < ref_norm:
            return False
        return True

    anchor_utc = after_norm if after_norm is not None else ref_norm
    assert anchor_utc is not None
    if ref_norm is not None and ref_norm > anchor_utc:
        anchor_utc = ref_norm

    candidates: list[tuple[datetime, int, date]] = []

    if rule_enum is ReminderRule.ONCE:
        resolved_once = once_date
        if (
            resolved_once is None
            and after_norm is None
            and is_lunar
            and target_month is not None
            and target_day is not None
        ):
            resolved_once = resolve_next_lunar_occurrence_date(
                target_month=target_month,
                target_day=target_day,
                is_leap_month=is_leap_month,
                timezone=timezone,
                reference_utc=anchor_utc,
                fire_hour=fire_hour,
                fire_minute=fire_minute,
                lead_days=normalized_leads,
            )
        if resolved_once is None:
            raise ReminderScheduleError("once_date is required when rule is 'once'")
        for lead_day in normalized_leads:
            slot_utc = _local_slot_to_utc(
                resolved_once,
                lead_day=lead_day,
                fire_hour=fire_hour,
                fire_minute=fire_minute,
                tz=tz,
            )
            if _is_eligible(slot_utc):
                candidates.append((slot_utc, lead_day, resolved_once))
    else:
        if target_month is None or target_day is None:
            raise ReminderScheduleError(
                "target_month and target_day are required when rule is 'yearly'"
            )
        anchor_local = anchor_utc.astimezone(tz)
        if not is_lunar:
            # Validate month/day upfront even if a year lies near supported bounds
            resolve_solar_yearly_date(2024, target_month, target_day)
            for year_offset in (-1, 0, 1, 2):
                cand_year = anchor_local.year + year_offset
                if not (MIN_SUPPORTED_YEAR <= cand_year <= MAX_SUPPORTED_YEAR):
                    continue
                occ_date = resolve_solar_yearly_date(cand_year, target_month, target_day)
                for lead_day in normalized_leads:
                    slot_utc = _local_slot_to_utc(
                        occ_date,
                        lead_day=lead_day,
                        fire_hour=fire_hour,
                        fire_minute=fire_minute,
                        tz=tz,
                    )
                    if _is_eligible(slot_utc):
                        candidates.append((slot_utc, lead_day, occ_date))
        else:
            # Validate lunar month/day upfront
            resolve_lunar_yearly_date(2024, target_month, target_day, is_leap_month=is_leap_month)
            anchor_lunar_year = int(
                Solar.fromYmd(anchor_local.year, anchor_local.month, anchor_local.day)
                .getLunar()
                .getYear()
            )
            for year_offset in (-1, 0, 1, 2):
                cand_lunar_year = anchor_lunar_year + year_offset
                if not (MIN_SUPPORTED_YEAR <= cand_lunar_year <= MAX_SUPPORTED_YEAR):
                    continue
                occ_date = resolve_lunar_yearly_date(
                    cand_lunar_year,
                    target_month,
                    target_day,
                    is_leap_month=is_leap_month,
                )
                for lead_day in normalized_leads:
                    slot_utc = _local_slot_to_utc(
                        occ_date,
                        lead_day=lead_day,
                        fire_hour=fire_hour,
                        fire_minute=fire_minute,
                        tz=tz,
                    )
                    if _is_eligible(slot_utc):
                        candidates.append((slot_utc, lead_day, occ_date))

    if not candidates:
        return None

    # Sort by earliest UTC fire time, breaking ties in favor of larger lead_day first.
    candidates.sort(key=lambda item: (item[0], -item[1]))
    best_utc, best_lead, best_occ = candidates[0]
    return NextFireSlot(
        scheduled_for_utc=best_utc,
        lead_day=best_lead,
        occurrence_date=best_occ,
    )


@dataclass(frozen=True, slots=True)
class YearlyDoneEvaluation:
    """Result of evaluating `:done` on a yearly recurring reminder at `now_utc`."""

    already_done_for_cycle: bool
    next_slot: NextFireSlot


def _collect_yearly_occurrences(
    *,
    ref_dates: Sequence[date],
    is_lunar: bool,
    target_month: int,
    target_day: int,
    is_leap_month: bool,
) -> list[date]:
    """Collect sorted unique annual Gregorian occurrence dates around `ref_dates`."""
    found: set[date] = set()
    if not is_lunar:
        resolve_solar_yearly_date(2024, target_month, target_day)
        for ref_d in ref_dates:
            for year_offset in (-2, -1, 0, 1, 2, 3):
                cand_year = ref_d.year + year_offset
                if not (MIN_SUPPORTED_YEAR <= cand_year <= MAX_SUPPORTED_YEAR):
                    continue
                found.add(resolve_solar_yearly_date(cand_year, target_month, target_day))
    else:
        resolve_lunar_yearly_date(2024, target_month, target_day, is_leap_month=is_leap_month)
        for ref_d in ref_dates:
            base_lunar_year = int(
                Solar.fromYmd(ref_d.year, ref_d.month, ref_d.day).getLunar().getYear()
            )
            for year_offset in (-2, -1, 0, 1, 2, 3):
                cand_lunar_year = base_lunar_year + year_offset
                if not (MIN_SUPPORTED_YEAR <= cand_lunar_year <= MAX_SUPPORTED_YEAR):
                    continue
                found.add(
                    resolve_lunar_yearly_date(
                        cand_lunar_year,
                        target_month,
                        target_day,
                        is_leap_month=is_leap_month,
                    )
                )
    return sorted(found)


def compute_yearly_slot_for_occurrence(
    *,
    occurrence_date: date,
    timezone: str,
    fire_hour: int,
    fire_minute: int,
    lead_days: Sequence[int],
    reference_utc: datetime,
) -> NextFireSlot | None:
    """Compute earliest fire slot `>= reference_utc` for a specific annual `occurrence_date`."""
    if isinstance(fire_hour, bool) or not (0 <= fire_hour <= 23):
        raise ReminderScheduleError(f"fire_hour {fire_hour} must be in 0..23")
    if isinstance(fire_minute, bool) or not (0 <= fire_minute <= 59):
        raise ReminderScheduleError(f"fire_minute {fire_minute} must be in 0..59")

    tz = validate_timezone_name(timezone)
    normalized_leads = normalize_lead_days(lead_days)
    ref_norm = _ensure_utc(reference_utc)

    for lead_day in normalized_leads:
        slot_utc = _local_slot_to_utc(
            occurrence_date,
            lead_day=lead_day,
            fire_hour=fire_hour,
            fire_minute=fire_minute,
            tz=tz,
        )
        if slot_utc >= ref_norm:
            return NextFireSlot(
                scheduled_for_utc=slot_utc,
                lead_day=lead_day,
                occurrence_date=occurrence_date,
            )
    return None


def evaluate_yearly_done_transition(
    *,
    timezone: str,
    fire_hour: int,
    fire_minute: int,
    lead_days: Sequence[int],
    is_lunar: bool,
    target_month: int | None,
    target_day: int | None,
    is_leap_month: bool = False,
    current_next_fire_at: datetime | None,
    current_next_lead_day: int | None,
    last_fired_at: datetime | None,
    action_done_at: datetime | None,
    now_utc: datetime,
) -> YearlyDoneEvaluation:
    """Evaluate cycle completion & idempotency for a yearly solar/lunar reminder.

    Guarantees:
    1. Completing an upcoming/in-window cycle skips all remaining lead slots for that year
       and advances `next_slot` strictly to the next future annual occurrence (respecting
       solar Feb 29 fallbacks, lunar leap months, 29/30-day lunar months, lead days, and TZ).
    2. Repeating `:done` within the same completed cycle returns `already_done_for_cycle=True`
       with the existing `next_slot`, preventing double-advancing two years or duplicate telemetry.
    3. If the worker already fired the final (`min(lead_days)`) slot of the just-passed occurrence
       and rolled `next_fire_at` to next year before the user tapped `:done`, records completion
       without skipping an extra year.
    """
    if target_month is None or target_day is None:
        raise ReminderScheduleError(
            "target_month and target_day are required when rule is 'yearly'"
        )
    if isinstance(fire_hour, bool) or not (0 <= fire_hour <= 23):
        raise ReminderScheduleError(f"fire_hour {fire_hour} must be in 0..23")
    if isinstance(fire_minute, bool) or not (0 <= fire_minute <= 59):
        raise ReminderScheduleError(f"fire_minute {fire_minute} must be in 0..59")

    tz = validate_timezone_name(timezone)
    normalized_leads = normalize_lead_days(lead_days)
    max_lead = normalized_leads[0]
    min_lead = normalized_leads[-1]
    now_norm = _ensure_utc(now_utc)

    baseline_slot = compute_next_fire_slot(
        rule=ReminderRule.YEARLY,
        timezone=timezone,
        fire_hour=fire_hour,
        fire_minute=fire_minute,
        lead_days=normalized_leads,
        is_lunar=is_lunar,
        target_month=target_month,
        target_day=target_day,
        is_leap_month=is_leap_month,
        reference_utc=now_norm,
    )
    if baseline_slot is None:
        raise ReminderScheduleError(
            f"Unable to compute next yearly occurrence for month={target_month}, day={target_day}"
        )
    baseline_occ = baseline_slot.occurrence_date

    scheduled_occ: date | None = None
    scheduled_slot: NextFireSlot | None = None
    if current_next_fire_at is not None:
        fire_utc = _ensure_utc(current_next_fire_at)
        eff_lead = current_next_lead_day if current_next_lead_day is not None else 0
        scheduled_occ = fire_utc.astimezone(tz).date() + timedelta(days=eff_lead)
        scheduled_slot = NextFireSlot(
            scheduled_for_utc=fire_utc,
            lead_day=eff_lead,
            occurrence_date=scheduled_occ,
        )

    ref_dates: list[date] = [baseline_occ]
    if scheduled_occ is not None:
        ref_dates.append(scheduled_occ)
    occurrences = _collect_yearly_occurrences(
        ref_dates=ref_dates,
        is_lunar=is_lunar,
        target_month=target_month,
        target_day=target_day,
        is_leap_month=is_leap_month,
    )

    prev_candidates = [occ for occ in occurrences if occ < baseline_occ]
    prev_occ: date | None = prev_candidates[-1] if prev_candidates else None
    prev_first_slot_utc = (
        _local_slot_to_utc(
            prev_occ,
            lead_day=max_lead,
            fire_hour=fire_hour,
            fire_minute=fire_minute,
            tz=tz,
        )
        if prev_occ is not None
        else None
    )
    prev_final_slot_utc = (
        _local_slot_to_utc(
            prev_occ,
            lead_day=min_lead,
            fire_hour=fire_hour,
            fire_minute=fire_minute,
            tz=tz,
        )
        if prev_occ is not None
        else None
    )

    if action_done_at is not None and scheduled_slot is not None and scheduled_occ is not None:
        done_utc = _ensure_utc(action_done_at)
        scheduled_first_slot_utc = _local_slot_to_utc(
            scheduled_occ,
            lead_day=max_lead,
            fire_hour=fire_hour,
            fire_minute=fire_minute,
            tz=tz,
        )
        if scheduled_occ > baseline_occ:
            return YearlyDoneEvaluation(already_done_for_cycle=True, next_slot=scheduled_slot)
        if (
            scheduled_occ == baseline_occ
            and prev_first_slot_utc is not None
            and done_utc >= prev_first_slot_utc
            and now_norm < scheduled_first_slot_utc
        ):
            return YearlyDoneEvaluation(already_done_for_cycle=True, next_slot=scheduled_slot)

    if (
        scheduled_slot is not None
        and scheduled_occ == baseline_occ
        and last_fired_at is not None
        and prev_final_slot_utc is not None
    ):
        fired_utc = _ensure_utc(last_fired_at)
        scheduled_first_slot_utc = _local_slot_to_utc(
            scheduled_occ,
            lead_day=max_lead,
            fire_hour=fire_hour,
            fire_minute=fire_minute,
            tz=tz,
        )
        if (
            fired_utc >= prev_final_slot_utc
            and (action_done_at is None or _ensure_utc(action_done_at) < fired_utc)
            and now_norm < scheduled_first_slot_utc
        ):
            return YearlyDoneEvaluation(already_done_for_cycle=False, next_slot=scheduled_slot)

    completed_occ = scheduled_occ if scheduled_occ is not None else baseline_occ
    for cand_occ in occurrences:
        if cand_occ <= completed_occ:
            continue
        for lead_day in normalized_leads:
            slot_utc = _local_slot_to_utc(
                cand_occ,
                lead_day=lead_day,
                fire_hour=fire_hour,
                fire_minute=fire_minute,
                tz=tz,
            )
            if slot_utc > now_norm:
                return YearlyDoneEvaluation(
                    already_done_for_cycle=False,
                    next_slot=NextFireSlot(
                        scheduled_for_utc=slot_utc,
                        lead_day=lead_day,
                        occurrence_date=cand_occ,
                    ),
                )

    raise ReminderScheduleError(
        f"Unable to advance yearly reminder beyond {completed_occ.isoformat()}"
    )
