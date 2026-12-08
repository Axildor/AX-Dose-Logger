"""Overdue sensor — seconds past the most recent missed scheduled dose time.

For scheduled medications (Regular Interval, Time of Day, Cyclic), this sensor
reports how many seconds the user is overdue for their next dose.  Returns 0
when not overdue (or for As Needed medications where overdue is undefined).

The sensor also exposes an ``overdue_since`` attribute with the ISO timestamp
of the missed slot, enabling automations and custom cards to display absolute
times without doing math.
"""

from datetime import timedelta

import homeassistant.util.dt as dt_util
from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfTime
from homeassistant.core import callback

from ..const import TRACKING_CYCLIC, TRACKING_REGULAR_INTERVAL, TRACKING_TIME_OF_DAY
from ..entity import AxDoseLoggerSensorEntity
from ..schedule import current_slot_overdue_since


class PillOverdueSensor(AxDoseLoggerSensorEntity, RestoreSensor):
    """Seconds past the most recent missed scheduled dose time.

    State is 0 when not overdue (or As Needed).
    State is seconds overdue when a scheduled dose has been missed.
    """

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_suggested_display_precision = 0
    _attr_icon = "mdi:clock-alert"

    def __init__(self, entry, coordinator):
        super().__init__(entry, coordinator)
        self._attr_translation_key = "overdue"
        self._attr_unique_id = f"{entry.entry_id}_overdue"
        self._tracking_type = entry.data.get("tracking_type")
        self._attr_native_value = 0
        self._attr_extra_state_attributes = {
            "overdue_since": None,
            "tracking_type": self._tracking_type,
        }

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        # Legacy restore for smooth UI transition; coordinator is
        # authoritative so _handle_coordinator_update overrides.
        last_state = await self.async_get_last_state()
        if last_state and last_state.state not in (None, "unknown", "unavailable"):
            try:
                self._attr_native_value = int(float(last_state.state))
            except ValueError, TypeError:
                pass

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator (dose event or 1-min tick)."""
        self._update_state()
        self.async_write_ha_state()

    def _get_timestamps(self) -> list:
        """Read dose timestamps + skipped slots from the coordinator.

        Deliberately-skipped slots are merged in so a skip covers the
        missed scheduled slot and clears the overdue alarm (and advances
        next_dose) WITHOUT logging a real dose. This is the inverse of the
        adherence sensor, which deliberately ignores skipped slots so a
        skip stays penalized (the patient genuinely did not ingest it).
        """
        if not self.coordinator.data:
            return []
        real = [ts for ts, _ in self.coordinator.data.dose_history]
        skipped = list(self.coordinator.data.skipped_slots)
        return real + skipped

    def _update_state(self):
        now = dt_util.now()
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        timestamps = self._get_timestamps()

        overdue_since = None  # datetime or None

        if self._tracking_type == TRACKING_TIME_OF_DAY:
            overdue_since = self._compute_overdue_time_of_day(entry, now, timestamps)
        elif self._tracking_type == TRACKING_REGULAR_INTERVAL:
            overdue_since = self._compute_overdue_regular_interval(entry, now, timestamps)
        elif self._tracking_type == TRACKING_CYCLIC:
            overdue_since = self._compute_overdue_cyclic(entry, now, timestamps)
        # As Needed: overdue_since stays None (no schedule → undefined)

        if overdue_since is not None:
            self._attr_native_value = max(0, int((now - overdue_since).total_seconds()))
        else:
            self._attr_native_value = 0

        # Expose grace_minutes so the frontend card can resolve the on-time
        # window (overdue-at-half-grace latency boundary) WITHOUT requiring
        # the adherence sensors to exist. The Overdue sensor is created for
        # every scheduled medication (guarded by tracking_type != AS_NEEDED
        # in sensor.py), so this is the reliable single source of truth for
        # the card's grace value -- fixing the bug where the card silently
        # fell back to a hardcoded 1.0h when adherence tracking was off,
        # ignoring the user's configured value.
        grace_minutes = entry.options.get(
            "adherence_grace_minutes",
            entry.data.get("adherence_grace_minutes", 60),
        )
        self._attr_extra_state_attributes = {
            "overdue_since": overdue_since.isoformat() if overdue_since else None,
            "tracking_type": self._tracking_type,
            "grace_minutes": grace_minutes,
        }

    # ── Time of Day ────────────────────────────────────────────────────

    def _compute_overdue_time_of_day(self, entry, now, timestamps):
        """Return the most recent missed slot time, or None if all covered.

        The obligation moves forward (:func:`schedule.current_slot_overdue_since`):
        only the most recent slot at or before ``now`` can be reported. A missed
        slot stops being "overdue" the moment the next scheduled slot arrives —
        counting it further would claim the user is a day late for a dose they can
        no longer take on time, which reads as "double up to clear it". A late
        dose for slot A before slot B still clears A (the timeline spans 2 days
        back and lateness extends until the next slot), and adherence keeps
        counting the miss independently.
        """
        return current_slot_overdue_since(entry, timestamps, now, tracking_type=TRACKING_TIME_OF_DAY)

    # ── Regular Interval ────────────────────────────────────────────────

    def _compute_overdue_regular_interval(self, entry, now, timestamps):
        """Return the most recently *reached* chained deadline, or None.

        Chained-deadline model (parity with the Time of Day slot model):
        with ``anchor = max(timestamps)`` and ``n = floor((now - anchor) /
        interval)``, the overdue anchor is ``anchor + n * interval`` — the
        latest deadline that has actually arrived.  This prevents overdue
        from *stacking*: when the next dose time is reached, the anchor
        advances to it and the counter resets to ~0 instead of continuing
        to accumulate past the previous missed deadline (the old fixed
        ``last_dose + interval`` anchor grew 8h → 16h → 24h… across
        multiple missed dose times).  The value is therefore naturally
        capped below one interval.

        Adherence is deliberately unaffected: it counts every missed
        interval as an expected dose independently, so re-anchoring this
        display sensor does not forgive the miss.
        """
        hours_between = entry.options.get("hours_between_doses", entry.data.get("hours_between_doses", 0))
        if not timestamps or hours_between <= 0:
            return None

        interval = timedelta(hours=hours_between)
        # max() not [-1]: adherence-override / undo flows can leave the
        # merged dose+skip list unsorted, so the last element is not
        # guaranteed to be the latest instant.
        anchor = max(timestamps)
        elapsed = now - anchor
        if elapsed <= timedelta(0):
            return None
        # Number of deadlines fully reached since the anchor dose.
        n = int(elapsed.total_seconds() // interval.total_seconds())
        if n <= 0:
            return None
        return anchor + n * interval

    # ── Cyclic / Calendar Pattern ───────────────────────────────────────

    def _compute_overdue_cyclic(self, entry, now, timestamps):
        """
        The ON slot currently owed, or None.

        Uses the shared Cyclic slot model (:func:`schedule.compute_cyclic_slot_assignments`):
        one slot per ON day with lateness extending until the next ON slot.

        Two properties matter here and both were previously broken by the
        today-only ``is_day_covered()`` check:

        1. **A miss survives midnight.**  The timeline spans a full cycle
           (``days_on + days_off``) back, so missing an ON-day dose and only
           realising it after midnight - on an OFF day - still reports the
           missed slot.  Previously the miss was erased at 00:00, which is
           exactly the "it was overdue, then it just disappeared" report.
        2. **A catch-up dose clears it.**  Lateness extends to the next ON
           slot, so taking the missed dose at 00:30 still consumes that slot
           even though the dose carries the next calendar date.  A day-level
           coverage check could not express that.

        Only the most recent ON slot at or before ``now`` can be reported
        (:func:`schedule.current_slot_overdue_since`): a missed ON slot stays
        overdue across midnight and through the following OFF days, and stops
        being overdue once the next ON slot arrives - the obligation moves to
        it.  OFF days themselves can never be overdue: they contribute no
        slots.
        """
        return current_slot_overdue_since(entry, timestamps, now, tracking_type=TRACKING_CYCLIC)
