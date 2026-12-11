"""Services for the Qustodio integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Any

import probatio
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ALLOW_WRITES,
    DEFAULT_ALLOW_WRITES,
    DOMAIN,
    RESTRICTION_TYPE_EXTRA_TIME,
    RESTRICTION_TYPE_PAUSE_INTERNET,
    RULES_WEEKDAY_CODES,
)
from .exceptions import QustodioAPIError

_LOGGER = logging.getLogger(__name__)

# Qustodio weekday codes indexed by datetime.weekday() (Mon=0 .. Sun=6)
# Distinct from RULES_WEEKDAY_CODES (const.py), which is for the rules API.
_WEEKDAY_CODES = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


@dataclass
class ResolvedTarget:
    """A targeted profile resolved to its runtime context."""

    coordinator: Any
    api: Any
    profile_id: str
    profile_uid: str


def _resolve_target(hass: HomeAssistant, device_id: str) -> ResolvedTarget:
    """Resolve a targeted device to a Qustodio profile context.

    Args:
        hass: Home Assistant instance.
        device_id: The device registry id from the service target.

    Returns:
        The resolved profile context (coordinator, api, ids).

    Raises:
        ServiceValidationError: Device is unknown, not a Qustodio profile,
            or its config entry is in read-only mode.

    """
    registry = dr.async_get(hass)
    device = registry.async_get(device_id)
    if device is None:
        raise ServiceValidationError(f"Device {device_id} not found.")

    entries = hass.data.get(DOMAIN, {})
    entry_id = next((eid for eid in device.config_entries if eid in entries), None)
    if entry_id is None:
        raise ServiceValidationError("Target is not a Qustodio profile.")

    coordinator = entries[entry_id]
    entry = coordinator.entry

    profiles = getattr(coordinator.data, "profiles", {}) or {}
    profile_id = next(
        (value for (domain, value) in device.identifiers if domain == DOMAIN and value in profiles),
        None,
    )
    if profile_id is None:
        raise ServiceValidationError("Target a Qustodio profile device, not a child device.")

    if not entry.options.get(CONF_ALLOW_WRITES, DEFAULT_ALLOW_WRITES):
        raise ServiceValidationError(
            "Qustodio is in read-only mode. Enable write actions in the integration options to use this service."
        )

    return ResolvedTarget(
        coordinator=coordinator,
        api=coordinator.api,
        profile_id=profile_id,
        profile_uid=profiles[profile_id].uid,
    )


def _format_dt(value: datetime) -> str:
    """Format a datetime as Qustodio local wall-clock (YYYYMMDDTHHMMSS)."""
    return value.strftime("%Y%m%dT%H%M%S")


def build_extra_time_rrule(now: datetime) -> str:
    """Build the rrule for an extra-time grant (amount lives in `duration`).

    Args:
        now: The current local datetime used as DTSTART.

    Returns:
        An rrule string with DTSTART and a single-occurrence FREQ=DAILY rule.

    """
    return f"DTSTART:{_format_dt(now)}\nRRULE:FREQ=DAILY;COUNT=1"


def build_pause_rrule(now: datetime, minutes: int) -> str:
    """Build the rrule for an internet pause ending `minutes` from now.

    Args:
        now: The current local datetime used as DTSTART.
        minutes: How many minutes the pause should last; sets UNTIL.

    Returns:
        An rrule string with DTSTART and RRULE including UNTIL timestamp.

    """
    until = now + timedelta(minutes=minutes)
    return f"DTSTART:{_format_dt(now)}\nRRULE:FREQ=DAILY;COUNT=1;UNTIL={_format_dt(until)}"


def build_routine_override_payload(now: datetime, duration_minutes: int) -> dict[str, Any]:
    """Build the schedule-override payload that activates a routine now.

    Args:
        now: The current local datetime; determines weekday and start time.
        duration_minutes: How long the override should be active.

    Returns:
        A dict ready to POST as the routine override body.

    """
    today = now.date().isoformat()
    return {
        "overrides": True,
        "weekdays": [_WEEKDAY_CODES[now.weekday()]],
        "start_time": now.strftime("%H:%M"),
        "duration_minutes": duration_minutes,
        "from_date": today,
        "to_date": today,
    }


def set_hours_blocked(mask: int, start_hour: int, end_hour: int, blocked: bool) -> int:
    """Flip the bits for hours ``[start_hour, end_hour)`` in a weekday bitmask.

    Args:
        mask: Current 24-bit hour bitmask (bit N represents hour N).
        start_hour: First hour to change (0-23), inclusive.
        end_hour: Last hour to change (1-24), exclusive.
        blocked: True sets the bits (blocked); False clears them (allowed).

    Returns:
        The updated bitmask; bits outside the given range are left untouched.

    """
    hours_mask = 0
    for hour in range(start_hour, end_hour):
        hours_mask |= 1 << hour
    if blocked:
        return mask | hours_mask
    return mask & ~hours_mask


def resolve_routine_uid(routines: list[dict[str, Any]], name: str) -> str:
    """Resolve a routine name to its uid, raising if not found.

    Args:
        routines: List of routine dicts, each with at least 'uid' and 'name'.
        name: The human-readable routine name to look up.

    Returns:
        The uid string for the matched routine.

    Raises:
        ServiceValidationError: When no routine with the given name exists.

    """
    for routine in routines:
        if routine.get("name") == name:
            return routine["uid"]
    available = ", ".join(sorted(r.get("name", "?") for r in routines)) or "(none)"
    raise ServiceValidationError(f"Routine '{name}' not found. Available routines: {available}")


# ---------------------------------------------------------------------------
# Service name constants
# ---------------------------------------------------------------------------

SERVICE_ADD_EXTRA_TIME = "add_extra_time"
SERVICE_PAUSE_INTERNET = "pause_internet"
SERVICE_RESUME_INTERNET = "resume_internet"
SERVICE_CANCEL_EXTRA_TIME = "cancel_extra_time"
SERVICE_ACTIVATE_ROUTINE = "activate_routine"
SERVICE_BLOCK_HOURS = "block_hours"
SERVICE_ALLOW_HOURS = "allow_hours"

ATTR_MINUTES = "minutes"
ATTR_DURATION_MINUTES = "duration_minutes"
ATTR_ROUTINE = "routine"
ATTR_WEEKDAYS = "weekdays"
ATTR_START_HOUR = "start_hour"
ATTR_END_HOUR = "end_hour"

# ---------------------------------------------------------------------------
# Voluptuous schemas
# ---------------------------------------------------------------------------

_MINUTES = probatio.All(probatio.Coerce(int), probatio.Range(min=1, max=1440))
_TARGET = {probatio.Required(ATTR_DEVICE_ID): probatio.All(cv.ensure_list, [cv.string])}
_START_HOUR = probatio.All(probatio.Coerce(int), probatio.Range(min=0, max=23))
_END_HOUR = probatio.All(probatio.Coerce(int), probatio.Range(min=1, max=24))

SCHEMA_ADD_EXTRA_TIME = probatio.Schema({**_TARGET, probatio.Required(ATTR_MINUTES): _MINUTES})
SCHEMA_PAUSE_INTERNET = probatio.Schema({**_TARGET, probatio.Required(ATTR_MINUTES): _MINUTES})
SCHEMA_RESUME_INTERNET = probatio.Schema(_TARGET)
SCHEMA_CANCEL_EXTRA_TIME = probatio.Schema(_TARGET)
SCHEMA_ACTIVATE_ROUTINE = probatio.Schema(
    {**_TARGET, probatio.Required(ATTR_ROUTINE): cv.string, probatio.Required(ATTR_DURATION_MINUTES): _MINUTES}
)
SCHEMA_HOURS = probatio.Schema(
    {
        **_TARGET,
        probatio.Required(ATTR_WEEKDAYS): probatio.All(cv.ensure_list, [probatio.In(RULES_WEEKDAY_CODES)]),
        probatio.Required(ATTR_START_HOUR): _START_HOUR,
        probatio.Required(ATTR_END_HOUR): _END_HOUR,
    }
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _targets(hass: HomeAssistant, call: ServiceCall) -> list[ResolvedTarget]:
    """Resolve every targeted device to a profile context.

    Args:
        hass: Home Assistant instance.
        call: The service call containing device_id list.

    Returns:
        List of resolved profile contexts.

    """
    return [_resolve_target(hass, device_id) for device_id in call.data[ATTR_DEVICE_ID]]


# ---------------------------------------------------------------------------
# Service handlers
# ---------------------------------------------------------------------------


async def _async_add_extra_time(hass: HomeAssistant, call: ServiceCall) -> None:
    """Grant a profile extra screen time today.

    Args:
        hass: Home Assistant instance.
        call: Service call with device_id and minutes fields.

    """
    minutes = call.data[ATTR_MINUTES]
    targets = _targets(hass, call)
    _LOGGER.debug("add_extra_time: %s minutes for %d target(s)", minutes, len(targets))
    rrule = build_extra_time_rrule(dt_util.now())
    for target in targets:
        active = await target.api.get_active_restriction(target.profile_uid, "extra_time")
        active_seconds = active.get("duration", 0) if active else 0

        # Screen time already used beyond quota is real and must still be
        # covered even if it came from a grant that was since cancelled
        # or expired - a fresh grant must not let it eat into the new minutes.
        profile = target.coordinator.data.profiles[target.profile_id]
        raw = profile.raw_data
        quota = raw.get("quota")
        # With no daily limit, time already used isn't overage
        overage_seconds = 0 if quota is None else max(0, ((raw.get("time") or 0) - quota) * 60)

        base_seconds = max(active_seconds, overage_seconds)
        duration = minutes * 60 + base_seconds
        await target.api.create_calendar_restriction(target.profile_uid, RESTRICTION_TYPE_EXTRA_TIME, duration, rrule)
        await target.coordinator.async_request_refresh()


async def _async_pause_internet(hass: HomeAssistant, call: ServiceCall) -> None:
    """Pause a profile's internet for the given number of minutes.

    Args:
        hass: Home Assistant instance.
        call: Service call with device_id and minutes fields.

    """
    minutes = call.data[ATTR_MINUTES]
    targets = _targets(hass, call)
    _LOGGER.debug("pause_internet: %s minutes for %d target(s)", minutes, len(targets))
    rrule = build_pause_rrule(dt_util.now(), minutes)
    for target in targets:
        await target.api.create_calendar_restriction(target.profile_uid, RESTRICTION_TYPE_PAUSE_INTERNET, 0, rrule)
        await target.coordinator.async_request_refresh()


async def _async_cancel_restriction(hass: HomeAssistant, call: ServiceCall, kind: str, label: str) -> None:
    """Cancel active restrictions of the given kind across all targeted profiles.

    Best-effort: cancels every target that has an active restriction. Raises only
    if no targeted profile had one to cancel.

    Args:
        hass: Home Assistant instance.
        call: Service call with device_id field.
        kind: Restriction kind string (e.g. 'pause_internet', 'extra_time').
        label: Human-readable label used in error messages.

    Raises:
        ServiceValidationError: When no targeted profile had an active restriction to cancel.

    """
    _LOGGER.debug("cancel_restriction kind=%s", kind)
    targets = _targets(hass, call)
    cancelled = 0
    for target in targets:
        active = await target.api.get_active_restriction(target.profile_uid, kind)
        if not active:
            continue
        await target.api.delete_calendar_restriction(target.profile_uid, active["uid"])
        await target.coordinator.async_request_refresh()
        cancelled += 1
    if cancelled == 0:
        raise ServiceValidationError(f"No active {label} to cancel for the targeted profile(s).")


async def _async_resume_internet(hass: HomeAssistant, call: ServiceCall) -> None:
    """Cancel an active internet pause for a profile.

    Args:
        hass: Home Assistant instance.
        call: Service call with device_id field.

    """
    await _async_cancel_restriction(hass, call, "pause_internet", "internet pause")


async def _async_cancel_extra_time(hass: HomeAssistant, call: ServiceCall) -> None:
    """Cancel all of today's extra time for a profile (sets extra time to zero).

    Args:
        hass: Home Assistant instance.
        call: Service call with device_id field.

    """
    rrule = build_extra_time_rrule(dt_util.now())
    targets = _targets(hass, call)
    _LOGGER.debug("cancel_extra_time for %d target(s)", len(targets))
    for target in targets:
        await target.api.update_calendar_restriction(target.profile_uid, RESTRICTION_TYPE_EXTRA_TIME, 0, rrule)
        await target.coordinator.async_request_refresh()


async def _clear_active_override(target: ResolvedTarget) -> None:
    """Delete the profile's active routine override, if any.

    Qustodio permits only one active override per profile, so an existing one
    must be removed before a new routine can be activated.

    Args:
        target: The resolved profile context to clear the override for.

    """
    active_uid = await target.api.get_active_routine_uid(target.profile_id)
    if not active_uid:
        return
    schedules = await target.api.get_routine_schedules(target.profile_uid, active_uid)
    for schedule in schedules:
        if schedule.get("overrides"):
            await target.api.delete_routine_schedule(target.profile_uid, active_uid, schedule["uid"])


async def _async_activate_routine(hass: HomeAssistant, call: ServiceCall) -> None:
    """Activate a routine for a fixed duration via a schedule override.

    Args:
        hass: Home Assistant instance.
        call: Service call with device_id, routine, and duration_minutes fields.

    """
    name = call.data[ATTR_ROUTINE]
    duration = call.data[ATTR_DURATION_MINUTES]
    targets = _targets(hass, call)
    _LOGGER.debug("activate_routine: %s for %s minutes for %d target(s)", name, duration, len(targets))
    payload = build_routine_override_payload(dt_util.now(), duration)
    # Resolve the routine name on every target before writing anything, so a name
    # that is missing on one profile cannot leave a partial write on another.
    resolved = [
        (target, resolve_routine_uid(await target.api.get_routines(target.profile_uid), name)) for target in targets
    ]
    for target, routine_uid in resolved:
        await _clear_active_override(target)
        try:
            await target.api.create_routine_schedule(target.profile_uid, routine_uid, payload)
        except QustodioAPIError as err:
            if getattr(err, "status_code", None) == 409:
                raise ServiceValidationError(
                    "A routine override is already active for this profile. "
                    "Cancel it in the Qustodio app and try again."
                ) from err
            raise
        await target.coordinator.async_request_refresh()


async def _async_set_hours(hass: HomeAssistant, call: ServiceCall, blocked: bool) -> None:
    """Mark an hour range as blocked or allowed on the given weekdays.

    Args:
        hass: Home Assistant instance.
        call: Service call with device_id, weekdays, start_hour, and end_hour fields.
        blocked: True to block the range, False to allow it.

    Raises:
        ServiceValidationError: When end_hour is not after start_hour.

    """
    weekdays = call.data[ATTR_WEEKDAYS]
    start_hour = call.data[ATTR_START_HOUR]
    end_hour = call.data[ATTR_END_HOUR]
    if end_hour <= start_hour:
        raise ServiceValidationError("end_hour must be greater than start_hour.")

    targets = _targets(hass, call)
    _LOGGER.debug(
        "%s hours %d-%d on %s for %d target(s)",
        "block" if blocked else "allow",
        start_hour,
        end_hour,
        weekdays,
        len(targets),
    )
    for target in targets:
        rules = await target.api.get_rules(target.profile_id)
        time_restrictions = rules.setdefault("time_restrictions", {})
        time_ranges = time_restrictions.setdefault("time_ranges", {})
        for day in weekdays:
            time_ranges[day] = set_hours_blocked(time_ranges.get(day, 0), start_hour, end_hour, blocked)
        await target.api.put_rules(target.profile_id, rules)
        await target.coordinator.async_request_refresh()


async def _async_block_hours(hass: HomeAssistant, call: ServiceCall) -> None:
    """Mark an hour range as blocked on the given weekdays.

    Args:
        hass: Home Assistant instance.
        call: Service call with device_id, weekdays, start_hour, and end_hour fields.

    """
    await _async_set_hours(hass, call, blocked=True)


async def _async_allow_hours(hass: HomeAssistant, call: ServiceCall) -> None:
    """Mark an hour range as allowed on the given weekdays.

    Args:
        hass: Home Assistant instance.
        call: Service call with device_id, weekdays, start_hour, and end_hour fields.

    """
    await _async_set_hours(hass, call, blocked=False)


# ---------------------------------------------------------------------------
# Registration / teardown
# ---------------------------------------------------------------------------


def async_setup_services(hass: HomeAssistant) -> None:
    """Register Qustodio services (idempotent across config entries).

    Args:
        hass: Home Assistant instance.

    """
    if hass.services.has_service(DOMAIN, SERVICE_ADD_EXTRA_TIME):
        return
    registrations = [
        (SERVICE_ADD_EXTRA_TIME, _async_add_extra_time, SCHEMA_ADD_EXTRA_TIME),
        (SERVICE_PAUSE_INTERNET, _async_pause_internet, SCHEMA_PAUSE_INTERNET),
        (SERVICE_RESUME_INTERNET, _async_resume_internet, SCHEMA_RESUME_INTERNET),
        (SERVICE_CANCEL_EXTRA_TIME, _async_cancel_extra_time, SCHEMA_CANCEL_EXTRA_TIME),
        (SERVICE_ACTIVATE_ROUTINE, _async_activate_routine, SCHEMA_ACTIVATE_ROUTINE),
        (SERVICE_BLOCK_HOURS, _async_block_hours, SCHEMA_HOURS),
        (SERVICE_ALLOW_HOURS, _async_allow_hours, SCHEMA_HOURS),
    ]
    for name, handler, schema in registrations:
        hass.services.async_register(DOMAIN, name, partial(handler, hass), schema=schema)


def async_unload_services(hass: HomeAssistant) -> None:
    """Remove Qustodio services.

    Args:
        hass: Home Assistant instance.

    """
    for name in (
        SERVICE_ADD_EXTRA_TIME,
        SERVICE_PAUSE_INTERNET,
        SERVICE_RESUME_INTERNET,
        SERVICE_CANCEL_EXTRA_TIME,
        SERVICE_ACTIVATE_ROUTINE,
        SERVICE_BLOCK_HOURS,
        SERVICE_ALLOW_HOURS,
    ):
        if hass.services.has_service(DOMAIN, name):
            hass.services.async_remove(DOMAIN, name)
