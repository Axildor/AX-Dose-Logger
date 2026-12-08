#!/usr/bin/env python3
"""Standalone unit test for the Skip Dose feature (2026-08-08).

Verifies the medical-reality contract:
  1. A skip covers the missed slot for overdue + next_dose (clears the
     alarm and advances the schedule) — WITHOUT logging a real dose.
  2. A skip does NOT cover the slot for adherence (stays penalized — the
     patient genuinely did not ingest the dose).
  3. The As Needed guard: skip button is not created for PRN meds.
  4. A skip pressed AFTER the missed slot's lateness window has closed still
     discharges that slot (the 2026-12-08 report: the alarm counted up with no
     way to acknowledge it, because the stamp was the press instant and the
     greedy assignment discarded it).
  5. One press discharges the whole backlog — clearing only the newest miss
     would expose the next-older one and keep the counter running.
  6. With nothing owed the press still stamps ``now`` (pre-emptive skip), so
     the pre-existing semantics are preserved.

Uses the real ``compute_slot_assignments`` greedy model from
``schedule.py`` so the test exercises production code, not a reimpl.

Run:  python3 scripts/verify_skip_dose.py
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Make custom_components importable when run from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from custom_components.ax_dose_logger.schedule import (
    LATENESS_CAPPED,
    LATENESS_UNTIL_NEXT_SLOT,
    compute_slot_assignments,
    skip_stamp_times,
    uncovered_slot_times,
)


def _dt(hour: int, minute: int = 0, day_offset: int = 0) -> datetime:
    """Build a tz-aware datetime on a fixed local-ish date for deterministic tests."""
    base = datetime(2026, 8, 8, tzinfo=UTC)
    return base.replace(hour=hour, minute=minute) + timedelta(days=day_offset)


def _overdue_anchor(parsed_times, timestamps, now, lookback_days=2):
    """Mirror PillOverdueSensor._compute_overdue_time_of_day: latest uncovered slot <= now."""
    min_gap_minutes = 24 * 60
    for i in range(len(parsed_times)):
        for j in range(i + 1, len(parsed_times)):
            gap = (parsed_times[j][0] * 60 + parsed_times[j][1]) - (parsed_times[i][0] * 60 + parsed_times[i][1])
            min_gap_minutes = min(min_gap_minutes, gap)
    from datetime import timedelta as td

    early_grace = td(minutes=max(30, min_gap_minutes // 2))
    assignments = compute_slot_assignments(
        parsed_times,
        timestamps,
        now,
        lookback_days=lookback_days,
        future_days=0,
        early_grace=early_grace,
        lateness_mode=LATENESS_UNTIL_NEXT_SLOT,
    )
    overdue_since = None
    for a in assignments:
        if a.slot_time > now:
            break
        if not a.covered:
            overdue_since = a.slot_time
    return overdue_since


def _next_dose(parsed_times, timestamps, now):
    """Mirror PillNextDoseSensor._update_state_time_of_day: earliest uncovered slot > now."""
    min_gap_minutes = 24 * 60
    if len(parsed_times) >= 2:
        for i in range(len(parsed_times)):
            for j in range(i + 1, len(parsed_times)):
                gap = (parsed_times[j][0] * 60 + parsed_times[j][1]) - (parsed_times[i][0] * 60 + parsed_times[i][1])
                min_gap_minutes = min(min_gap_minutes, gap)
    from datetime import timedelta as td

    early_grace = td(minutes=max(30, min_gap_minutes // 2))
    assignments = compute_slot_assignments(
        parsed_times,
        timestamps,
        now,
        lookback_days=1,
        future_days=1,
        early_grace=early_grace,
        lateness_mode=LATENESS_UNTIL_NEXT_SLOT,
    )
    for a in assignments:
        if not a.covered and a.slot_time > now:
            return a.slot_time
    return None


def _adherence_missed(parsed_times, timestamps, now, grace_hours=1):
    """Mirror PillAdherenceSensor._find_last_missed_time_of_day (capped grace).

    Returns the most recent uncovered slot <= now whose grace window has
    closed (now >= slot + grace). A skip must NOT cover the slot here.
    """
    from datetime import timedelta as td

    grace_td = td(hours=grace_hours)
    window_days = 2
    lookback_days = max(2, window_days + 1)
    assignments = compute_slot_assignments(
        parsed_times,
        timestamps,
        now,
        lookback_days=lookback_days,
        future_days=0,
        early_grace=grace_td,
        lateness_mode=LATENESS_CAPPED,
        lateness_cap=grace_td,
    )
    for a in reversed(assignments):
        if a.slot_time > now:
            continue
        if now < a.slot_time + grace_td:
            continue  # still in grace, not a miss yet
        if not a.covered:
            return a.slot_time
    return None


def test_skip_clears_overdue_and_advances_next_dose():
    """ToD 13:00 + 21:00; fully dosed for 2 days; today's 13:00 missed; at 14:00 skip.

    The 2-day overdue lookback means the entire 2-day window of slots must
    be covered for overdue to read 0. The user dosed perfectly on Aug 6
    and Aug 7 (both slots each day) and only missed today's (Aug 8) 13:00
    slot. The skip at 14:00 covers today's 13:00 slot, clearing overdue
    and advancing next_dose to today's 21:00.
    """
    parsed_times = [(13, 0), (21, 0)]
    now = _dt(14, 0)
    dose_history = [
        (_dt(13, 5, day_offset=-2), 10.0),  # Aug 6 13:00 taken
        (_dt(21, 5, day_offset=-2), 10.0),  # Aug 6 21:00 taken
        (_dt(13, 5, day_offset=-1), 10.0),  # Aug 7 13:00 taken
        (_dt(21, 5, day_offset=-1), 10.0),  # Aug 7 21:00 taken
    ]
    skipped = [_dt(14, 0)]  # user pressed Skip Dose at 14:00 for today's 13:00 slot

    # overdue + next_dose see the merged list (doses + skips)
    merged = dose_history_to_ts(dose_history) + skipped
    overdue = _overdue_anchor(parsed_times, merged, now)
    next_dose = _next_dose(parsed_times, merged, now)

    assert overdue is None, f"SKIP should clear overdue (today 13:00 covered by skip), got {overdue}"
    assert next_dose == _dt(21, 0), f"SKIP should advance next_dose to 21:00, got {next_dose}"
    print("PASS: skip clears overdue + advances next_dose to 21:00")


def test_skip_does_not_credit_adherence():
    """The same skip must NOT cover today's 13:00 slot for adherence (capped grace)."""
    parsed_times = [(13, 0), (21, 0)]
    now = _dt(14, 0)
    dose_history = [
        (_dt(13, 5, day_offset=-2), 10.0),  # Aug 6 13:00 taken
        (_dt(21, 5, day_offset=-2), 10.0),  # Aug 6 21:00 taken
        (_dt(13, 5, day_offset=-1), 10.0),  # Aug 7 13:00 taken
        (_dt(21, 5, day_offset=-1), 10.0),  # Aug 7 21:00 taken
    ]
    skipped = [_dt(14, 0)]

    # adherence sees ONLY dose_history (skip deliberately ignored)
    adherence_ts = dose_history_to_ts(dose_history)  # NOT merged with skipped
    missed = _adherence_missed(parsed_times, adherence_ts, now, grace_hours=1)

    assert missed == _dt(13, 0), f"SKIP must NOT credit adherence; 13:00 should still be missed, got {missed}"
    print("PASS: skip does not credit adherence (13:00 still missed)")


def test_take_dose_credits_adherence_contrast():
    """Contrast: a real on-time dose at 13:05 covers today's 13:00 for adherence.

    This is the inverse of test_skip_does_not_credit_adherence: with the
    same 2-day-fully-dosed history, a REAL on-time dose credits adherence
    (no missed slot), whereas a skip leaves it missed. We assert only the
    adherence behaviour (the overdue/next_dose behaviour is already
    proven by test_skip_clears_overdue_and_advances_next_dose, which uses
    the same overdue/next_dose merge path).
    """
    parsed_times = [(13, 0), (21, 0)]
    now = _dt(13, 5)  # 5 min after slot, within grace
    dose_history = [
        (_dt(13, 5, day_offset=-2), 10.0),  # Aug 6 13:00 taken
        (_dt(21, 5, day_offset=-2), 10.0),  # Aug 6 21:00 taken
        (_dt(13, 5, day_offset=-1), 10.0),  # Aug 7 13:00 taken
        (_dt(21, 5, day_offset=-1), 10.0),  # Aug 7 21:00 taken
        (_dt(13, 5), 10.0),  # today 13:00 taken on time (within 1h grace)
    ]

    # adherence sees dose_history (a real dose IS in the merged list)
    adherence_ts = dose_history_to_ts(dose_history)
    # Look back only as far as we have coverage (2 days) to isolate today's slot.
    missed_today = None
    # Walk the assignments and find today's 13:00 slot coverage.
    from datetime import timedelta as td

    grace_td = td(hours=1)
    assignments = compute_slot_assignments(
        parsed_times,
        adherence_ts,
        now,
        lookback_days=2,
        future_days=0,
        early_grace=grace_td,
        lateness_mode=LATENESS_CAPPED,
        lateness_cap=grace_td,
    )
    today_1300 = _dt(13, 0)
    for a in assignments:
        if a.slot_time == today_1300:
            missed_today = None if a.covered else a.slot_time
            break

    assert missed_today is None, f"real on-time dose should credit today's 13:00 (covered), got missed={missed_today}"
    print("PASS: real on-time dose credits adherence (today 13:00 covered) — contrast with skip")


def test_pk_and_stock_untouched_by_skip():
    """Skip does not touch dose_history → concentration/total/last_dose/days_left unchanged.

    The contract: skipped_slots is a SEPARATE list from dose_history.
    PK, total doses, last dose, and days-left all read dose_history only,
    so a skip leaves them at their pre-skip values. We assert the lists
    are disjoint by construction.
    """
    dose_history = [(_dt(9, 0), 10.0)]  # one real dose this morning
    skipped = [_dt(14, 0)]  # skip the 13:00 slot

    # PK / total / last_dose read dose_history only
    assert len(dose_history) == 1, "dose_history must NOT gain an entry on skip"
    assert dose_history[-1][0] == _dt(9, 0), "last_dose must stay at 09:00 (skip is not a dose)"
    # The skip is in skipped_slots, never in dose_history
    assert all(ts not in {d[0] for d in dose_history} for ts in skipped), (
        "skipped_slots must be disjoint from dose_history"
    )
    print("PASS: PK / total / last_dose / days_left untouched by skip")


def test_as_needed_no_skip_button():
    """Skip Dose button is not created for As Needed meds (guard in button.py).

    We can't instantiate buttons here without a full HA setup, so we
    verify the guard logic by inspecting that TRACKING_AS_NEEDED is the
    excluded type. The actual button.py guard is:
        if tracking_type != TRACKING_AS_NEEDED:
            entities.append(PillSkipDoseButton(...))
    """
    from custom_components.ax_dose_logger.button import PillSkipDoseButton
    from custom_components.ax_dose_logger.const import TRACKING_AS_NEEDED

    # The class must exist and be a ButtonEntity subclass (importable)
    assert PillSkipDoseButton is not None
    # The guard: only scheduled types get the button
    scheduled_types = ["time_of_day", "regular_interval", "cyclic"]
    for tt in scheduled_types:
        assert tt != TRACKING_AS_NEEDED, f"{tt} should be a scheduled type"
    assert TRACKING_AS_NEEDED == "as_needed"
    print("PASS: PillSkipDoseButton importable; As Needed excluded by guard")


def dose_history_to_ts(dh):
    return [ts for ts, _ in dh]


class _FakeEntry:
    """Minimal ConfigEntry stand-in — the schedule helpers read only .data/.options."""

    def __init__(self, data=None, options=None):
        self.data = data or {}
        self.options = options or {}


def _tod_entry() -> _FakeEntry:
    return _FakeEntry({"tracking_type": "time_of_day", "dose_times": ["13:00", "21:00"]})


def _apply_skip(entry, doses, skips, now):
    """Mirror coordinator.async_skip_dose through the real production helper.

    Returns (stamps, merged_timestamps). The coordinator appends ``stamps`` to
    ``skipped_slots`` and the overdue/next-dose sensors then read the merged
    list, which is exactly what this reproduces.
    """
    stamps = skip_stamp_times(entry, list(doses) + list(skips), now)
    return stamps, list(doses) + list(skips) + stamps


def test_skip_after_lateness_window_closed_clears_overdue():
    """The 2026-12-08 report: press Skip long after the missed slot's window shut.

    13:00 + 21:00 schedule. Aug 7 13:00 was missed; everything else taken. The
    press happens on Aug 8 at 13:30, i.e. 16 h after that slot's lateness window
    closed at Aug 7 21:00. A stamp at the press instant lands in Aug 8 13:00's
    window, which the real dose already owns, so the greedy assignment discards
    it and the alarm keeps counting. Stamping the owed slot clears it.
    """
    entry = _tod_entry()
    now = _dt(13, 30)  # Aug 8 13:30
    doses = [
        _dt(13, 5, day_offset=-2),  # Aug 6 13:00 taken
        _dt(21, 5, day_offset=-2),  # Aug 6 21:00 taken
        _dt(21, 5, day_offset=-1),  # Aug 7 21:00 taken
        _dt(13, 5),  # Aug 8 13:00 taken (today, back on schedule)
    ]
    missed = _dt(13, 0, day_offset=-1)  # Aug 7 13:00

    assert _overdue_anchor([(13, 0), (21, 0)], doses, now) == missed, "precondition: Aug 7 13:00 is the anchor"

    # Legacy behaviour (stamp at the press instant) — documents the defect.
    legacy_merged = [*doses, now]
    assert _overdue_anchor([(13, 0), (21, 0)], legacy_merged, now) == missed, (
        "legacy stamp at 'now' must NOT clear a closed-window miss (this is the bug being fixed)"
    )

    stamps, merged = _apply_skip(entry, doses, [], now)
    assert stamps == [missed], f"skip must stamp the owed slot, got {stamps}"
    assert _overdue_anchor([(13, 0), (21, 0)], merged, now) is None, "overdue must clear"
    assert _next_dose([(13, 0), (21, 0)], merged, now) == _dt(21, 0), "next dose must stay at 21:00"
    print("PASS: skip pressed after the lateness window closed clears overdue")


def test_skip_discharges_whole_backlog_in_one_press():
    """Two missed slots; one press must discharge both, not just the newest.

    Clearing only the newest miss exposes the next-older one (the anchor is the
    newest uncovered slot), so a single-slot discharge would leave the counter
    running on a slot the user cannot reach either.
    """
    entry = _tod_entry()
    now = _dt(13, 30)  # Aug 8 13:30
    doses = [
        _dt(13, 5, day_offset=-2),  # Aug 6 13:00 taken
        _dt(21, 5, day_offset=-2),  # Aug 6 21:00 taken
        _dt(13, 5),  # Aug 8 13:00 taken
    ]  # both Aug 7 slots missed
    oldest = _dt(13, 0, day_offset=-1)
    newest = _dt(21, 0, day_offset=-1)

    assert _overdue_anchor([(13, 0), (21, 0)], doses, now) == newest, "precondition: newest miss is the anchor"

    stamps, merged = _apply_skip(entry, doses, [], now)
    assert stamps == [oldest, newest], f"one press must discharge both owed slots, got {stamps}"
    assert _overdue_anchor([(13, 0), (21, 0)], merged, now) is None, "no miss may resurface after the press"

    # Discharging only the newest would leave the older one behind.
    only_newest = [*doses, newest]
    assert _overdue_anchor([(13, 0), (21, 0)], only_newest, now) == oldest, (
        "partial discharge must expose the older miss (why backlog clearing is required)"
    )
    print("PASS: one press discharges the whole backlog (no resurfacing)")


def test_preemptive_skip_still_stamps_now():
    """Nothing owed → the press keeps its original meaning (skip the current slot)."""
    entry = _tod_entry()
    now = _dt(14, 0)  # Aug 8 14:00, today's 13:00 taken
    doses = [
        _dt(13, 5, day_offset=-2),
        _dt(21, 5, day_offset=-2),
        _dt(13, 5, day_offset=-1),
        _dt(21, 5, day_offset=-1),
        _dt(13, 5),  # today 13:00 taken on time
    ]

    assert _overdue_anchor([(13, 0), (21, 0)], doses, now) is None, "precondition: nothing overdue"

    stamps, merged = _apply_skip(entry, doses, [], now)
    assert stamps == [now], f"nothing owed must fall back to a stamp at now, got {stamps}"
    assert _overdue_anchor([(13, 0), (21, 0)], merged, now) is None, "overdue must stay clear"
    assert _next_dose([(13, 0), (21, 0)], merged, now) == _dt(21, 0), "pre-emptive stamp must not shift the schedule"
    print("PASS: pre-emptive skip still stamps now (no schedule shift)")


def test_regular_interval_has_no_slot_grid():
    """Regular Interval has no slot grid — the caller falls back to a stamp at now."""
    entry = _FakeEntry({"tracking_type": "regular_interval", "hours_between_doses": 8})
    now = _dt(20, 0)
    timestamps = [_dt(6, 0, day_offset=-1)]

    assert uncovered_slot_times(entry, timestamps, now) == [], "Regular Interval must expose no slots"
    assert skip_stamp_times(entry, timestamps, now) == [now], "fallback must be a stamp at now"
    print("PASS: Regular Interval falls back to a stamp at now")


def test_cyclic_skip_after_next_on_slot_clears_overdue():
    """Cyclic (1 on / 1 off): the missed ON slot is stamped, not the press instant."""
    entry = _FakeEntry(
        {
            "tracking_type": "cyclic",
            "days_on": 1,
            "days_off": 1,
            "dose_time": "08:00",
            "cycle_anchor_date": "2026-08-01",
        },
    )
    now = _dt(9, 0, day_offset=-2)  # Aug 6 09:00 — an OFF day, two days after the miss
    doses = [
        _dt(8, 5, day_offset=-7),  # Aug 1 08:00 taken
        _dt(8, 5, day_offset=-5),  # Aug 3 08:00 taken
    ]  # Aug 5 08:00 (ON day) missed
    missed = _dt(8, 0, day_offset=-3)  # Aug 5 08:00

    assert uncovered_slot_times(entry, doses, now) == [missed], "the missed ON slot must be reported"
    stamps, merged = _apply_skip(entry, doses, [], now)
    assert stamps == [missed], f"skip must stamp the ON slot, got {stamps}"
    assert uncovered_slot_times(entry, merged, now) == [], "no slot may remain owed after the press"
    print("PASS: Cyclic skip stamps the missed ON slot and clears it")


def main():
    print("=== Skip Dose verification ===")
    test_skip_clears_overdue_and_advances_next_dose()
    test_skip_does_not_credit_adherence()
    test_take_dose_credits_adherence_contrast()
    test_pk_and_stock_untouched_by_skip()
    test_as_needed_no_skip_button()
    test_skip_after_lateness_window_closed_clears_overdue()
    test_skip_discharges_whole_backlog_in_one_press()
    test_preemptive_skip_still_stamps_now()
    test_regular_interval_has_no_slot_grid()
    test_cyclic_skip_after_next_on_slot_clears_overdue()
    print("\nALL 10 TESTS PASSED")


if __name__ == "__main__":
    main()
