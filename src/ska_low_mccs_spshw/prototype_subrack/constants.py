#  -*- coding: utf-8 -*
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""Constants and exceptions shared by the prototype subrack modules."""

from __future__ import annotations

from enum import Enum, auto
from typing import Final

__all__ = [
    "BATCH_ATTRIBUTES",
    "COMMAND_POLL_INTERVAL",
    "COMMAND_TIMEOUT",
    "ClientCommand",
    "CommandOutcome",
    "DerivedKey",
    "FILTERED_ATTRIBUTES",
    "HEALTH_NO_VALUE_REASON",
    "HEALTH_STATUS_KEY",
    "HttpError",
    "MIN_PWM_DUTY_FRACTION",
    "PDU_ABORT_CHECK_INTERVAL",
    "PDU_COMMAND_TIMEOUT",
    "PSU_DEAD_VOLTAGE_THRESHOLD",
    "PSU_MAX_POWER",
    "PSU_NAMES",
    "ReadKey",
    "RequestError",
    "SMM_LEAVE_NETWORK_TIMEOUT",
    "SMM_PROBE_INTERVAL",
    "SMM_SHUTDOWN_TIME",
]


class HttpError(Exception):
    """The board answered, but with an HTTP error status."""


class RequestError(Exception):
    """The request never reached the board."""


class ReadKey(str, Enum):
    """
    The hardware read keys the SMB understands, in the order they are polled.

    A member is a ``str``, so it indexes a poll response and reaches the board
    unchanged. ``tpm_temperatures`` is absent because the SMB does not
    implement it.
    """

    BOARD_INFO = "board_info"
    TPM_PRESENT = "tpm_present"
    TPM_ON_OFF = "tpm_on_off"
    BACKPLANE_TEMPERATURES = "backplane_temperatures"
    BOARD_TEMPERATURES = "board_temperatures"
    BOARD_CURRENT = "board_current"
    CPLD_PLL_LOCKED = "cpld_pll_locked"
    POWER_SUPPLY_CURRENTS = "power_supply_currents"
    POWER_SUPPLY_FAN_SPEEDS = "power_supply_fan_speeds"
    POWER_SUPPLY_POWERS = "power_supply_powers"
    POWER_SUPPLY_VOLTAGES = "power_supply_voltages"
    SUBRACK_FAN_SPEEDS = "subrack_fan_speeds"
    SUBRACK_FAN_SPEEDS_PERCENT = "subrack_fan_speeds_percent"
    SUBRACK_FAN_MODE = "subrack_fan_mode"
    SUBRACK_PLL_LOCKED = "subrack_pll_locked"
    SUBRACK_TIMESTAMP = "subrack_timestamp"
    TPM_CURRENTS = "tpm_currents"
    TPM_POWERS = "tpm_powers"
    TPM_VOLTAGES = "tpm_voltages"


class CommandOutcome(Enum):
    """
    The outcome of a command the device runs on the board or on the PDU.

    Each outcome maps to one terminal task status.
    """

    COMPLETED = auto()
    FAILED = auto()
    ABORTED = auto()


class DerivedKey(str, Enum):
    """The keys computed from a poll rather than read from the board."""

    SUBRACK_MAX_FAN_SPEEDS = "subrack_max_fan_speeds"
    PSU_DEAD_COUNT = "psu_dead_count"
    TPM_COUNT = "tpm_count"
    PSU1_LOAD = "psu1_load"
    PSU2_LOAD = "psu2_load"
    POWER_SUPPLY_POWER_TOTAL = "power_supply_power_total"
    POWER_SUPPLY_CURRENT_TOTAL = "power_supply_current_total"


class ClientCommand(str, Enum):
    """
    The board commands this client issues.

    A member is a ``str``, so it reaches the board unchanged. The board accepts
    more commands than these, so this is not the full set.
    """

    GET_HEALTH_STATUS = "get_health_status"
    TURN_ON_TPM = "turn_on_tpm"
    TURN_OFF_TPM = "turn_off_tpm"
    TURN_ON_TPMS = "turn_on_tpms"
    TURN_OFF_TPMS = "turn_off_tpms"
    SET_SUBRACK_FAN_SPEED = "set_subrack_fan_speed"
    SET_FAN_MODE = "set_fan_mode"
    SET_POWER_SUPPLY_FAN_SPEED = "set_power_supply_fan_speed"
    POWEROFF_SUBRACK = "poweroff_subrack"

    # The asynchronous handshake. A caller runs a command and waits for it
    # through :py:meth:`~.subrack_client.Subrack.run_board_command`, which is
    # the only thing that issues these two.
    COMMAND_COMPLETED = "command_completed"
    ABORT_COMMAND = "abort_command"


BATCH_ATTRIBUTES: Final[tuple[str, ...]] = tuple(key.value for key in ReadKey)
"""The hardware read keys fetched on every poll."""

HEALTH_STATUS_KEY: Final = ClientCommand.GET_HEALTH_STATUS.value
"""The poll value key that carries the health status.

It is named after the command that reads it, so a poll keys every value by
what it asked the board for.
"""

FILTERED_ATTRIBUTES: Final[tuple[str, ...]] = (
    ReadKey.TPM_CURRENTS.value,
    ReadKey.TPM_POWERS.value,
    ReadKey.TPM_VOLTAGES.value,
)
"""The read keys that pass through the noise filter."""

HEALTH_NO_VALUE_REASON: Final = "At least one health attribute has no value."
"""The health info while a health attribute has no value.

It does not name the attributes. The health recorder hears of each attribute
through its own event, so a list of names would change, and push an event,
once for each attribute that a poll reads or loses.
"""

COMMAND_TIMEOUT: Final = 30.0
"""How long, in seconds, to wait for an asynchronous board command."""

COMMAND_POLL_INTERVAL: Final = 0.1
"""How long, in seconds, between ``command_completed`` probes."""

PDU_COMMAND_TIMEOUT: Final = 30.0
"""How long, in seconds, ``On`` and ``Off`` wait for the PDU ports to switch."""

SMM_SHUTDOWN_TIME: Final = 30.0
"""How long, in seconds, ``Off`` waits after the SMM leaves the network.

The SMM takes its network down before it unmounts its filesystems and cuts its
own supply. This wait covers those last steps.
"""

SMM_LEAVE_NETWORK_TIMEOUT: Final = 60.0
"""How long, in seconds, ``Off`` waits for the SMM to leave the network."""

SMM_PROBE_INTERVAL: Final = 1.0
"""How long, in seconds, a connection probe of the SMM waits for an answer.

It is also the pause between probes.
"""

PDU_ABORT_CHECK_INTERVAL: Final = 0.1
"""The longest time, in seconds, between abort checks while a PDU wait runs.

A port change ends the wait at once. Nothing signals an abort to the wait, so
it looks at the abort event at this interval.
"""

PSU_NAMES: Final[tuple[str, ...]] = ("PSU1", "PSU2")
"""The power supplies the health status reports on."""

PSU_DEAD_VOLTAGE_THRESHOLD: Final = 1.0
"""A PSU below this output voltage, in Volts, is supplying nothing."""

PSU_MAX_POWER: Final = 1200.0
"""The most power, in Watts, that one PSU can supply."""

MIN_PWM_DUTY_FRACTION: Final = 0.1
"""The floor applied to pwm duty when the fan rpm estimate scales up.

A 0% pwm duty still turns the fans at about 1200 rpm.
"""
