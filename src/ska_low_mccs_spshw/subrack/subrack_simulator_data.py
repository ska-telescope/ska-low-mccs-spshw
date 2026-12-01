#  -*- coding: utf-8 -*
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""A file containing subrack api values for each version."""
from __future__ import annotations

import itertools
from typing import Any, Callable, Final, Optional, TypedDict

from .subrack_data import FanMode, SubrackData

# https://github.com/python/typing/issues/182
JsonSerializable = Any


class AttributeMetadataType(TypedDict):
    """Type for attribute metadata dictionary."""

    length: Optional[int]
    default: JsonSerializable
    writable: bool


DEFAULT_ATTRIBUTE_METADATA: Final[dict[str, AttributeMetadataType]] = {
    "tpm_present": {
        "length": SubrackData.TPM_BAY_COUNT,
        "default": [True] + ([False] * (SubrackData.TPM_BAY_COUNT - 1)),
        "writable": False,
    },
    "tpm_on_off": {
        "length": SubrackData.TPM_BAY_COUNT,
        "default": [True] + ([False] * (SubrackData.TPM_BAY_COUNT - 1)),
        "writable": False,
    },
    "backplane_temperatures": {
        "length": 2,
        "default": itertools.cycle([[38.0, 39.0], [38.5, 39.5]]),
        "writable": False,
    },
    "board_temperatures": {
        "length": 2,
        "default": [39.0, 40.0],
        "writable": False,
    },
    "board_current": {
        "length": None,
        "default": 1.1,
        "writable": False,
    },
    "cpld_pll_locked": {
        "length": None,
        "default": False,
        "writable": False,
    },
    "power_supply_fan_speeds": {
        "length": 2,
        "default": [93.0, 94.0],
        "writable": False,
    },
    "power_supply_currents": {
        "length": 2,
        "default": [2.2, 2.4],
        "writable": False,
    },
    "power_supply_voltages": {
        "length": 2,
        "default": [12.0, 12.1],
        "writable": False,
    },
    "subrack_fan_speeds_percent": {
        "length": 4,
        "default": [70.0, 71.0, 72.0, 73.0],
        "writable": False,
    },
    "subrack_fan_speeds": {
        "length": 4,
        "default": [
            0.70 * SubrackData.MAX_SUBRACK_FAN_SPEED,
            0.71 * SubrackData.MAX_SUBRACK_FAN_SPEED,
            0.72 * SubrackData.MAX_SUBRACK_FAN_SPEED,
            0.73 * SubrackData.MAX_SUBRACK_FAN_SPEED,
        ],
        "writable": False,
    },
    "subrack_fan_mode": {
        "length": 4,
        "default": [FanMode.AUTO, FanMode.AUTO, FanMode.AUTO, FanMode.AUTO],
        "writable": False,
    },
    "subrack_pll_locked": {
        "length": None,
        "default": False,
        "writable": False,
    },
    "subrack_timestamp": {
        "length": None,
        "default": 1234567890,
        "writable": False,
    },
    "tpm_currents": {
        "length": 8,
        "default": [0.4] * 8,
        "writable": True,
    },
    # "tpm_temperatures": {  # Not implemented on SMB
    #     "length": 8,
    #     "default": [40.0] * 8,
    #     "writable": False,
    # },
    "tpm_voltages": {
        "length": 8,
        "default": [12.0] * 8,
        "writable": True,
    },
    # The version of the SMB web API software, as the API reports it.
    "api_version": {
        "length": None,
        "default": "2.8.0",
        "writable": False,
    },
    "board_info": {
        "length": None,
        "default": {
            "SMM": {
                "EXT_LABEL_SN": "",
                "EXT_LABEL_PN": "",
                "SN": "",
                "PN": "SMB",
                "SMB_UPS_SN": "",
                "HARDWARE_REV": "v1.2.4 ",
                "BOARD_MODE": "SUBRACK",
                "bios": "v1.6.0",
                "bios_cpld": "",
                "bios_mcu": "",
                "bios_uboot": "",
                "bios_krn": "",
                "OS": "Debian GNU/Linux 10",
                "OS_rev": "",
                "OS_root": "",
                "BOOT_SEL_KRN": 0,
                "BOOT_SEL_FS": 0,
                "CPLD_ip_address": "",
                "CPLD_netmask": "",
                "CPLD_gateway": "",
                "CPLD_ip_address_eep": "",
                "CPLD_netmask_eep": "",
                "CPLD_gateway_eep": "",
                "CPLD_MAC": "",
                "CPU_ip_address": "",
                "CPU_netmask": "",
                "CPU_MAC": "",
            },
            "SUBRACK": {
                "EXT_LABEL": "",
                "SN": "",
                "PN": "BACKPLANE",
                "HARDWARE_REV": "v1.2.2",
                "CPLD_ip_address_eep": "",
                "CPLD_netmask_eep": "",
                "CPLD_gateway_eep": "",
            },
            "PSM": {"EXT_LABEL": "", "SN": "", "PN": "", "HARDWARE_REV": ""},
        },
        "writable": False,
    },
}

DEFAULT_COMMANDS: Final = (
    "abort_command",
    "command_completed",
    "get_health_status",
    "list_commands",
    "set_fan_mode",
    "set_power_supply_fan_speed",
    "set_subrack_fan_speed",
    "turn_off_tpm",
    "turn_off_tpms",
    "turn_on_tpm",
    "turn_on_tpms",
)


# pylint: disable=too-many-arguments
def default_health_status(
    psu_currents: list[float],
    psu_voltages: list[float],
    board_pll_locked: bool | None,
    tpm_present: list[bool],
    tpm_on_off: list[bool],
    tpm_powers: list[float | None],
    pps_phase_window: int,
) -> dict[str, Any]:
    """
    Return the health status reported by the subrack.

    :param psu_currents: the current power supply currents.
    :param psu_voltages: the current power supply voltages.
    :param board_pll_locked: whether the board PLL is locked, or None if
        it could not be read.
    :param tpm_present: whether a TPM is present in each slot.
    :param tpm_on_off: whether each slot is powered on.
    :param tpm_powers: the power drawn by each slot.
    :param pps_phase_window: how many samples the PPS phase is averaged
        over; not reported before API 1.8.0.

    :return: the health status dictionary.
    """
    del pps_phase_window  # reported from API 1.8.0 only
    psu_powers = [
        current * voltage for current, voltage in zip(psu_currents, psu_voltages)
    ]

    def _per_slot(values: list[Any]) -> dict[str, Any]:
        return {f"SLOT{slot}": value for slot, value in enumerate(values, start=1)}

    return {
        "SMM": {
            "power": 20.0,
            "power_max": 20.0,
        },
        "temperatures": {
            "SMM1": 40,
            "SMM2": 41,
            "BKPLN1": 39,
            "BKPLN2": 41,
            "SMM_PLL": 45,
        },
        "plls": {
            "BoardPllLock": board_pll_locked,
            "CPLDPllLock": True,
            "PllSource": None,
        },
        "psus": {
            "present": {
                "PSU1": True,
                "PSU2": True,
            },
            "busy": {
                "PSU1": None,
                "PSU2": None,
            },
            "off": {
                "PSU1": False,
                "PSU2": False,
            },
            "vout_ov_fault": {
                "PSU1": False,
                "PSU2": False,
            },
            "iout_oc_fault": {
                "PSU1": False,
                "PSU2": False,
            },
            "vin_uv_fault": {
                "PSU1": False,
                "PSU2": False,
            },
            "temp_fault": {
                "PSU1": False,
                "PSU2": False,
            },
            "cml_fault": {
                "PSU1": False,
                "PSU2": False,
            },
            "vout_fault": {
                "PSU1": False,
                "PSU2": False,
            },
            "iout_fault": {
                "PSU1": False,
                "PSU2": False,
            },
            "input_fault": {
                "PSU1": False,
                "PSU2": False,
            },
            "pwr_gd": {
                "PSU1": True,
                "PSU2": True,
            },
            "fan_fault": {
                "PSU1": False,
                "PSU2": False,
            },
            "other": {
                "PSU1": False,
                "PSU2": False,
            },
            "unknown": {
                "PSU1": False,
                "PSU2": False,
            },
            "voltage_out": {
                "PSU1": psu_voltages[0],
                "PSU2": psu_voltages[1],
            },
            "power_out": {
                "PSU1": psu_powers[0],
                "PSU2": psu_powers[1],
            },
            "voltage_in": {
                "PSU1": 230,
                "PSU2": 230,
            },
            "power_in": {
                "PSU1": 300,
                "PSU2": 300,
            },
            # In rpm, inside the range that the SPS thresholds give.
            "fan_speed": {
                "PSU1": 15000.0,
                "PSU2": 15500.0,
            },
            "temp_inlet": {
                "PSU1": 20,
                "PSU2": 21,
            },
            "temp_fet": {
                "PSU1": 30,
                "PSU2": 31,
            },
        },
        "pings": {
            "pings_CPLD": True,
        },
        "slots": {
            "presence": _per_slot(tpm_present),
            "on": _per_slot(tpm_on_off),
            "voltages": {
                "SLOT1": 12.0,
                "SLOT2": 12.0,
                "SLOT3": 12.0,
                "SLOT4": 12.0,
                "SLOT5": 12.0,
                "SLOT6": 12.0,
                "SLOT7": 12.0,
                "SLOT8": 12.0,
            },
            "powers": _per_slot(tpm_powers),
            "pings": {
                "SLOT1": True,
                "SLOT2": True,
                "SLOT3": True,
                "SLOT4": True,
                "SLOT5": True,
                "SLOT6": True,
                "SLOT7": True,
                "SLOT8": True,
            },
            "singlewire": _per_slot([True] * len(tpm_present)),
        },
        "internal_voltages": {
            "V_POWERIN": 12.0,
            "V_SOC": 1.35,
            "V_ARM": 1.35,
            "V_DDR": 1.35,
            "V_2V5": 2.5,
            "V_1V1": 1.1,
            "V_CORE": 1.2,
            "V_1V5": 1.5,
            "V_3V3": 3.3,
            "V_5V": 5.0,
            "V_3V": 3.0,
            "V_2V8": 2.8,
        },
        "fans": {
            "speed": {
                "FAN1": 1,
                "FAN2": 1,
                "FAN3": 1,
                "FAN4": 1,
            },
            "pwm_duty": {
                "FAN1": 70,
                "FAN2": 71,
                "FAN3": 72,
                "FAN4": 73,
            },
            "mode": {
                "FAN1": FanMode.AUTO,
                "FAN2": FanMode.AUTO,
                "FAN3": FanMode.AUTO,
                "FAN4": FanMode.AUTO,
            },
        },
    }


SUPPORTED_BIOS_VERSIONS: Final = ("1.6.0", "1.8.0")

ATTRIBUTE_METADATA: Final[dict[str, dict[str, AttributeMetadataType]]] = {
    "1.6.0": DEFAULT_ATTRIBUTE_METADATA,
    "1.8.0": {
        **{
            name: metadata
            for name, metadata in DEFAULT_ATTRIBUTE_METADATA.items()
            if name not in ["tpm_currents"]
        },
        "api_version": {
            "length": None,
            "default": "2.9.0",
            "writable": False,
        },
        # Without tpm_currents, tpm_powers can no longer be derived, so it is
        # stored instead. Elements may be None when a slot reading fails.
        "tpm_powers": {
            "length": 8,
            "default": [0.4 * 12.0] * 8,
            "writable": False,
        },
    },
}

COMMANDS: Final[dict[str, tuple[str, ...]]] = {
    "1.6.0": DEFAULT_COMMANDS,
    "1.8.0": tuple(
        command
        for command in DEFAULT_COMMANDS
        if command not in ["set_power_supply_fan_speed"]
    )
    + (
        "get_pll_phase_offset",
        "get_pps_phase_window",
        "set_pll_phase_offset",
        "set_pps_phase_window",
    ),
}

PLL_PHASE_OFFSET_BITS: Final = 40
"""The PLL phase offset is a signed integer of this many bits, in ps."""

PPS_PHASE_WINDOW_DEFAULT: Final = 30
"""How many samples the PPS phase is averaged over, unless set otherwise."""

PPS_PHASE_WINDOW_MAX: Final = 120
"""The most samples the PPS phase can be averaged over."""


def health_status_1_8_0(pps_phase_window: int, **kwargs: Any) -> dict[str, Any]:
    """
    Return the health status reported by the subrack from API 1.8.0.

    This adds the monitoring points that API 1.8.0 introduced. The peak
    hold values (min and max) cover the time since the last poll, so here
    they equal the current values, which do not change between polls.

    :param pps_phase_window: how many samples the PPS phase is averaged
        over. With one sample there is no spread to report.
    :param kwargs: the arguments of ``default_health_status``.

    :return: the health status dictionary.
    """
    health_status = default_health_status(pps_phase_window=pps_phase_window, **kwargs)

    slots = health_status["slots"]
    slots["faults"] = dict.fromkeys(slots["on"], False)
    # slots["faults"] = {slot: False for slot in slots["on"]}
    slots["voltages_min"] = dict(slots["voltages"])
    slots["voltages_max"] = dict(slots["voltages"])
    slots["powers_max"] = dict(slots["powers"])

    internal_voltages = health_status["internal_voltages"]
    internal_voltages["V_POWERIN_MIN"] = internal_voltages["V_POWERIN"]
    internal_voltages["V_POWERIN_MAX"] = internal_voltages["V_POWERIN"]
    internal_voltages["BkplnPowerGood"] = True

    health_status["plls"].update(
        {
            "BoardApllUnlockCount": 0,
            "BoardDpllUnlockCount": 0,
            "BoardSysclkEventCount": 0,
            "PPS": True,
            "PPSFaultCount": 0,
            "PPSPhase": 0.0,  # ps
            "PPSPhaseStdev": None if pps_phase_window == 1 else 0.0,  # ps
            "PPSPhaseOutliers": 0,
            "REF": True,
            "REFFaultCount": 0,
        }
    )
    return health_status


HEALTH_STATUS: Final[dict[str, Callable[..., dict[str, Any]]]] = {
    "1.6.0": default_health_status,
    "1.8.0": health_status_1_8_0,
}
