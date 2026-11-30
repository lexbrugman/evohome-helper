import logging

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import NamedTuple

from evohomeasync2 import ControlSystem, DayOfWeek, FaultType, Location, SystemMode, Zone, ZoneMode
from evohomeasync2.exceptions import InvalidScheduleError

from evohome_helper.evohome_client import EvohomeService, get_control_systems
from evohome_helper.policy import HeatingMode
from settings import AwayMode, Settings

logger = logging.getLogger(__name__)

# DayOfWeek is the single source of truth for weekday order; it is Monday-first, matching datetime.weekday()
_WEEKDAY_INDEX = {day.value: index for index, day in enumerate(DayOfWeek)}

# faults that make a zone's readings and schedule unusable; benign faults (e.g. a low
# battery) leave the zone heating normally, so it must keep counting toward the
# setpoint and pre-heat window calculations
_DATA_UNUSABLE_FAULTS = {
    FaultType.GWY_X_CL,  # GatewayCommunicationLost
    FaultType.ZON_A_CL,  # TempZoneActuatorCommunicationLost
    FaultType.ZON_S_CL,  # TempZoneSensorCommunicationLost
}


def _zone_data_is_unusable(zone: Zone) -> bool:
    # unknown fault types are assumed benign: the zone's data may well still be fine
    return any(fault["fault_type"] in _DATA_UNUSABLE_FAULTS for fault in zone.active_faults)


def _usable_zones(control_system: ControlSystem) -> Iterator[Zone]:
    return (zone for zone in control_system.zones if not _zone_data_is_unusable(zone))


class SwitchPoint(NamedTuple):
    at: datetime  # its most recent occurrence
    setpoint: float


@dataclass(frozen=True)
class ScheduleSummary:
    """What the schedules of the usable zones say, at one moment."""

    # the *scheduled* setpoint, not the current target: in away mode the target is the
    # away setpoint, which says nothing about how much heat the zones will want
    highest_setpoint: float | None  # None: no zone has a usable schedule
    seconds_since_increase: float | None  # None: no schedule ever raises a setpoint


def get_current_time(location: Location) -> datetime:
    # the location's own local time: switch points are local wall-clock times there
    return location.now().replace(microsecond=0)


def _switchpoint_to_datetime(day_of_week: str, time_of_day: str, now: datetime) -> datetime:
    target_weekday = _WEEKDAY_INDEX[str(day_of_week).lower()]
    days_ago = (now.weekday() - target_weekday) % 7
    switchpoint_date = now.date() - timedelta(days=days_ago)
    switchpoint_datetime = datetime.combine(switchpoint_date, time.fromisoformat(time_of_day), tzinfo=now.tzinfo)
    if switchpoint_datetime > now:
        switchpoint_datetime -= timedelta(weeks=1)
    return switchpoint_datetime


def _get_zone_switch_points(zone: Zone, now: datetime) -> list[SwitchPoint]:
    """The zone's switch points of the past week, oldest first, so the last one is the
    active one; none for a zone without a (valid) schedule."""
    try:
        schedule = zone.schedule
    except InvalidScheduleError:
        return []

    switch_points = [
        SwitchPoint(_switchpoint_to_datetime(day_schedule["day_of_week"], switchpoint["time_of_day"], now), switchpoint["heat_setpoint"])
        for day_schedule in schedule
        for switchpoint in day_schedule["switchpoints"]
    ]
    return sorted(switch_points, key=lambda switch_point: switch_point.at)


def _get_last_setpoint_increase(switch_points: list[SwitchPoint]) -> SwitchPoint | None:
    # a scheduled setpoint increase is where the schedule expects people (waking up,
    # coming home); decreases (setbacks) are not, whatever the temperatures involved
    last_increase = None
    for index, switch_point in enumerate(switch_points):
        # the week is cyclic, so the earliest switch point follows the latest one
        if switch_point.setpoint > switch_points[index - 1].setpoint:
            last_increase = switch_point
    return last_increase


# the vendor's mode for each away_mode option
_AWAY_SYSTEM_MODES = {
    AwayMode.AWAY: SystemMode.AWAY,
    AwayMode.ECO: SystemMode.AUTO_WITH_ECO,
    AwayMode.CUSTOM: SystemMode.CUSTOM,
    AwayMode.OFF: SystemMode.HEATING_OFF,
}


class EvohomeController:
    """Evohome-side facts for the policy (zones, schedule) and applying its decision."""

    def __init__(self, evohome_service: EvohomeService, settings: Settings):
        self._evohome = evohome_service
        # the vendor's mode for each decision; any other mode is one the user set by hand
        self._system_modes = {
            HeatingMode.NORMAL: SystemMode.AUTO,
            HeatingMode.ECO: SystemMode.AUTO_WITH_ECO,
            HeatingMode.AWAY: _AWAY_SYSTEM_MODES[settings.evohome_away_mode],
        }
        # a mode the user set by hand (anything we never set ourselves) must be left alone
        self._override_modes = set(SystemMode) - set(self._system_modes.values())

    def get_zones(self, location: Location) -> Iterator[Zone]:
        for control_system in get_control_systems(location):
            yield from _usable_zones(control_system)

    def get_schedule_summary(self, location: Location) -> ScheduleSummary:
        # one reading of the clock, and each zone's switch points worked out once
        now = get_current_time(location)
        active_setpoints = []
        increase_times = []

        for zone in self.get_zones(location):
            switch_points = _get_zone_switch_points(zone, now)
            if switch_points:
                active_setpoints.append(switch_points[-1].setpoint)

            increase = _get_last_setpoint_increase(switch_points)
            if increase is None:
                logger.debug("no scheduled setpoint increase found for %s", zone.name)
                continue

            logger.debug("last scheduled setpoint increase for %s was at: %s (%s degrees celsius)", zone.name, increase.at, increase.setpoint)
            increase_times.append(increase.at)

        return ScheduleSummary(
            highest_setpoint=max(active_setpoints, default=None),
            # elapsed time in UTC: between two local times of the same timezone, Python
            # subtracts wall-clock times, which is an hour off across a DST change
            seconds_since_increase=(now.astimezone(UTC) - max(increase_times).astimezone(UTC)).total_seconds() if increase_times else None,
        )

    async def apply(self, mode: HeatingMode, location: Location) -> None:
        new_mode = self._system_modes[mode]
        for control_system in get_control_systems(location):
            if new_mode == control_system.mode:
                continue

            if self._is_override_enabled(control_system):
                logger.warning("not changing thermostat (%s) mode, override is set", control_system.id)
                continue

            logger.info("changing thermostat (%s) mode to '%s'", control_system.id, new_mode)
            await self._evohome.set_system_mode(control_system, new_mode)

    def _is_override_enabled(self, control_system: ControlSystem) -> bool:
        if control_system.mode in self._override_modes:
            return True

        # a zone whose data is unusable cannot report a meaningful mode either
        return any(zone.mode != ZoneMode.FOLLOW_SCHEDULE for zone in _usable_zones(control_system))
