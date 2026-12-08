# -*- coding: utf-8 -*
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""This module contains the tests for MccsTile."""

from __future__ import annotations

import copy
import gc
import itertools
import json
import random
import threading
import time
import unittest.mock
from functools import reduce
from operator import getitem
from typing import Any, Callable, Iterator, Optional
from unittest.mock import patch

import numpy as np
import pytest
import tango
from ska_control_model import (
    AdminMode,
    CommunicationStatus,
    HealthState,
    PowerState,
    ResultCode,
    TaskStatus,
)
from ska_low_mccs_common import MccsDeviceProxy
from ska_tango_base.software_bus import attribute_from_signal
from ska_tango_testing.mock.placeholders import Anything, OneOf
from ska_tango_testing.mock.tango import MockTangoEventCallbackGroup
from tango import AttrQuality, DevFailed, DeviceProxy, DevState, EventType

from ska_low_mccs_spshw.tile import (
    MccsTile,
    MockTpm,
    TileComponentManager,
    TileData,
    TileSimulator,
)
from ska_low_mccs_spshw.tile.attribute_converters import (
    adc_pll_to_list,
    adc_to_list,
    clock_managers_count,
    clock_managers_status,
    clocks_to_list,
    lane_error_to_array,
    serialise_object,
    udp_error_count_to_list,
)
from ska_low_mccs_spshw.tile.tile_poll_management import RequestIterator
from tests.harness import SpsTangoTestHarness, SpsTangoTestHarnessContext
from tests.test_tools import (
    LRCManager,
    execute_lrc_to_completion,
    get_lrc_finished,
    wait_for_completed_command_to_clear_from_queue,
)

from .conftest import PREADU_ATTENUATION, STATIC_TIME_DELAYS

# TODO: Weird hang-at-garbage-collection bug
gc.disable()


def is_signal_backed_check(attr_name: str) -> bool:
    """
    Find if an attribute is backed by a signal.

    :param attr_name: The attribute.

    :return: If the attribute is signal backed.
    """
    for cls in MccsTile.__mro__:
        obj = vars(cls).get(attr_name)
        if obj is not None:
            return isinstance(obj, attribute_from_signal)
    return False


def set_nested_value(d: dict[str, Any], keys: list[str], value: Any) -> None:
    """
    Set a value in a dictionary.

    :param d: the dictionary of to add the new value.
    :param keys: the path to plave a value.
    :param value: the value to place at end of path.
    """
    for key in keys[:-1]:
        d = d.setdefault(key, {})  # ensure the path exists
    d[keys[-1]] = value


# pylint: disable = too-many-return-statements
def _bump_health_value(value: Any) -> Any:
    """
    Return a value of the same shape as ``value`` guaranteed to differ from it.

    Recurses into dicts/lists/tuples so that a whole monitoring-point subtree
    (e.g. the ``voltages`` dict, or a per-ADC ``pll_status`` dict) can be
    "changed" in a single call, to drive the simulated poll update.

    :param value: the health-structure value to bump.

    :return: a value guaranteed to be different from ``value``.

    :raises TypeError: if the value is of a type this helper cannot bump.
    """
    if value is None:
        # Some monitoring points have sub-fields that are never populated
        # (e.g. permanently-unmapped placeholders, or counters that are
        # only valid for certain bios/hardware versions). Leave them as
        # ``None`` rather than raising: the surrounding structure still
        # changes overall via its other (non-``None``) leaves.
        return None
    if isinstance(value, bool):
        return not value
    if isinstance(value, dict):
        return {k: _bump_health_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(_bump_health_value(v) for v in value)
    if isinstance(value, list):
        return [_bump_health_value(v) for v in value]
    if isinstance(value, int):
        return value + 1
    if isinstance(value, float):
        return round(value + 1.0, 3)
    raise TypeError(f"Don't know how to bump a value of type {type(value)}: {value!r}")


def _normalise_attribute_value(value: Any) -> Any:
    """
    Normalise a value for equality comparison across Tango/simulator boundaries.

    JSON-serialised string attributes are decoded back to Python objects, and
    numpy arrays/tuples are converted to nested lists, so that values which
    are semantically equal but differ in container type (tuple vs list vs
    ``np.ndarray``) compare as equal.

    :param value: the value to normalise.

    :return: the normalised value.
    """
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value
        if isinstance(decoded, (dict, list)):
            return _JsonValue(decoded)
        return value
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, (list, tuple)):
        return [_normalise_attribute_value(v) for v in value]
    if isinstance(value, float):
        # DevFloat attributes are single precision, so round to avoid
        # spurious float32/float64 precision mismatches.
        return pytest.approx(value, abs=1e-3)
    return value


class _JsonValue:
    """
    A decoded JSON value that compares equal to any JSON string encoding it.

    Health groups are assembled on the device from several polls (e.g. the
    three ADC subgroups), so the key order of the serialised attribute can
    differ from the simulator's, even though the content is the same.
    """

    def __init__(self: _JsonValue, value: Any) -> None:
        """
        Initialise a new instance.

        :param value: the decoded JSON value.
        """
        self.value = value

    def __eq__(self: _JsonValue, other: object) -> bool:
        """
        Compare by decoded content rather than by serialised string.

        :param other: a _JsonValue, a JSON string, or a decoded value.

        :return: whether the decoded values are equal.
        """
        if isinstance(other, _JsonValue):
            other = other.value
        elif isinstance(other, str):
            try:
                other = json.loads(other)
            except json.JSONDecodeError:
                return False
        return bool(self.value == other)

    def __repr__(self: _JsonValue) -> str:
        """
        Return a printable representation.

        :return: a printable representation.
        """
        return f"_JsonValue({self.value!r})"


def _mask_unpolled_dsp_fields(raw_value: Any) -> Any:
    """
    Mask DSP subfields that the poller never propagates for non-last tiles.

    ``discarded_or_flagged_packet_count`` (exposed via
    ``dsp_station_beamf_discarded_or_flagged_packet_count_fpga0``/``fpga1_...``) is only
    populated by the poll logic when the tile is configured as the last
    tile in the beamforming chain. The tile under test here is not
    configured as last, so the ``dsp`` composite attribute always reads
    this sub-field back as ``None``, even though the simulator's own
    health structure default has real values for it.

    :param raw_value: the raw health-structure value (only meaningful for
        the ``dsp`` composite attribute; other values are returned
        unchanged).

    :return: ``raw_value`` with the unpolled sub-field masked to ``None``,
        if applicable.
    """
    if not isinstance(raw_value, dict) or "station_beamf" not in raw_value:
        return raw_value
    masked = copy.deepcopy(raw_value)
    masked["station_beamf"]["discarded_or_flagged_packet_count"] = {
        "FPGA0": None,
        "FPGA1": None,
    }
    return masked


# Converters applied to the raw health-structure value to compute the value
# actually exposed on the Tango attribute. Attributes not listed here are
# exposed unconverted (identity transform).
HEALTH_ATTRIBUTE_CONVERTERS: dict[str, Callable[[Any], Any]] = {
    "adcs_pll_status": adc_pll_to_list,
    "io_udp_interface_bip_error_count_fpga0": udp_error_count_to_list,
    "io_udp_interface_bip_error_count_fpga1": udp_error_count_to_list,
    "io_udp_interface_decode_error_count_fpga0": udp_error_count_to_list,
    "io_udp_interface_decode_error_count_fpga1": udp_error_count_to_list,
    "io_jesd_interface_lane_error_count_fpga0": lane_error_to_array,
    "io_jesd_interface_lane_error_count_fpga1": lane_error_to_array,
    "timing_clock_managers_fpga0_count": clock_managers_count,
    "timing_clock_managers_fpga1_count": clock_managers_count,
    "timing_clock_managers_fpga0_status": clock_managers_status,
    "timing_clock_managers_fpga1_status": clock_managers_status,
    "timing_clocks_fpga0": clocks_to_list,
    "timing_clocks_fpga1": clocks_to_list,
    "adcs_sysref_counter": adc_to_list,
    "adcs_sysref_timing_requirements": adc_to_list,
    "io_jesd_interface_qpll_status_fpga0_status": lambda v: int(v[0]),
    "io_jesd_interface_qpll_status_fpga1_status": lambda v: int(v[0]),
    "timing_pll_status": lambda v: int(v[0]),
    "timing_pll_40g_status": lambda v: int(v[0]),
    "io_f2f_interface_pll_status_fpga0_status": lambda v: int(v[0]),
    "io_f2f_interface_pll_status_fpga1_status": lambda v: int(v[0]),
    "io_jesd_interface_qpll_status_fpga0_count": lambda v: int(v[1]),
    "io_jesd_interface_qpll_status_fpga1_count": lambda v: int(v[1]),
    "timing_pll_count": lambda v: int(v[1]),
    "io_f2f_interface_pll_status_fpga0_count": lambda v: int(v[1]),
    "io_f2f_interface_pll_status_fpga1_count": lambda v: int(v[1]),
    "io_data_router_status_fpga0": int,
    "io_data_router_status_fpga1": int,
    "io_data_router_discarded_packets_fpgas": serialise_object,
    "io": serialise_object,
    "dsp": serialise_object,
    "voltages": serialise_object,
    "temperatures": serialise_object,
    "currents": serialise_object,
    "timing": serialise_object,
    "adcs": serialise_object,
    "timing_pps_present": int,  # Bool alarms cause problems so this is an int signal.
}

# Mirrors MccsTile.attribute_monitoring_point_map (an instance attribute set
# in init_device, so not importable directly). Keep in sync with that map.
HEALTH_ATTRIBUTE_PATHS: dict[str, list[str]] = {
    "timing_pps_present": ["timing", "pps", "present"],
    "timing_pps_period": ["timing", "pps", "period"],
    "temperatures_fpga0": ["temperatures", "FPGA0"],
    "temperatures_fpga1": ["temperatures", "FPGA1"],
    "temperatures_board": ["temperatures", "board"],
    "io": ["io"],
    "dsp": ["dsp"],
    "voltages": ["voltages"],
    "temperatures": ["temperatures"],
    "adcs": ["adcs"],
    "timing": ["timing"],
    "currents": ["currents"],
    "currents_fe0_mva": ["currents", "FE0_mVA"],
    "currents_fe1_mva": ["currents", "FE1_mVA"],
    "voltages_avdd3": ["voltages", "AVDD3"],
    "voltages_ddr0_vref": ["voltages", "DDR0_VREF"],
    "voltages_ddr1_vref": ["voltages", "DDR1_VREF"],
    "voltages_man_1v2": ["voltages", "MAN_1V2"],
    "voltages_mgt_avcc": ["voltages", "MGT_AVCC"],
    "voltages_mgt_avtt": ["voltages", "MGT_AVTT"],
    "voltages_mon_5v0": ["voltages", "MON_5V0"],
    "voltages_mon_3v3": ["voltages", "MON_3V3"],
    "voltages_mon_1v8": ["voltages", "MON_1V8"],
    "voltages_sw_avdd1": ["voltages", "SW_AVDD1"],
    "voltages_sw_avdd2": ["voltages", "SW_AVDD2"],
    "voltages_vin": ["voltages", "VIN"],
    "voltages_vm_agp0": ["voltages", "VM_AGP0"],
    "voltages_vm_agp1": ["voltages", "VM_AGP1"],
    "voltages_vm_agp2": ["voltages", "VM_AGP2"],
    "voltages_vm_agp3": ["voltages", "VM_AGP3"],
    "voltages_vm_agp4": ["voltages", "VM_AGP4"],
    "voltages_vm_agp5": ["voltages", "VM_AGP5"],
    "voltages_vm_agp6": ["voltages", "VM_AGP6"],
    "voltages_vm_agp7": ["voltages", "VM_AGP7"],
    "voltages_vm_clk0b": ["voltages", "VM_CLK0B"],
    "voltages_vm_clk1b": ["voltages", "VM_CLK1B"],
    "voltages_vm_ddr0_vtt": ["voltages", "VM_DDR0_VTT"],
    "voltages_vm_ddr1_vdd": ["voltages", "VM_DDR1_VDD"],
    "voltages_vm_ddr1_vtt": ["voltages", "VM_DDR1_VTT"],
    "voltages_vm_drvdd": ["voltages", "VM_DRVDD"],
    "voltages_vm_dvdd": ["voltages", "VM_DVDD"],
    "voltages_vm_fe0": ["voltages", "VM_FE0"],
    "voltages_vm_fe1": ["voltages", "VM_FE1"],
    "voltages_vm_mgt0_aux": ["voltages", "VM_MGT0_AUX"],
    "voltages_vm_mgt1_aux": ["voltages", "VM_MGT1_AUX"],
    "voltages_vm_pll": ["voltages", "VM_PLL"],
    "voltages_vm_sw_amp": ["voltages", "VM_SW_AMP"],
    "adcs_pll_status": ["adcs", "pll_status"],
    "io_jesd_interface_qpll_status_fpga0_status": [
        "io",
        "jesd_interface",
        "qpll_status",
        "FPGA0",
    ],
    "io_jesd_interface_qpll_status_fpga0_count": [
        "io",
        "jesd_interface",
        "qpll_status",
        "FPGA0",
    ],
    "io_jesd_interface_qpll_status_fpga1_status": [
        "io",
        "jesd_interface",
        "qpll_status",
        "FPGA1",
    ],
    "io_jesd_interface_qpll_status_fpga1_count": [
        "io",
        "jesd_interface",
        "qpll_status",
        "FPGA1",
    ],
    "io_f2f_interface_pll_status_fpga0_status": [
        "io",
        "f2f_interface",
        "pll_status",
        "FPGA0",
    ],
    "io_f2f_interface_pll_status_fpga0_count": [
        "io",
        "f2f_interface",
        "pll_status",
        "FPGA0",
    ],
    "io_f2f_interface_pll_status_fpga1_status": [
        "io",
        "f2f_interface",
        "pll_status",
        "FPGA1",
    ],
    "io_f2f_interface_pll_status_fpga1_count": [
        "io",
        "f2f_interface",
        "pll_status",
        "FPGA1",
    ],
    "io_f2f_interface_soft_error_fpga0": [
        "io",
        "f2f_interface",
        "soft_error",
        "FPGA0",
    ],
    "io_f2f_interface_soft_error_fpga1": [
        "io",
        "f2f_interface",
        "soft_error",
        "FPGA1",
    ],
    "io_f2f_interface_hard_error_fpga0": [
        "io",
        "f2f_interface",
        "hard_error",
        "FPGA0",
    ],
    "io_f2f_interface_hard_error_fpga1": [
        "io",
        "f2f_interface",
        "hard_error",
        "FPGA1",
    ],
    "timing_pll_status": ["timing", "pll"],
    "timing_pll_count": ["timing", "pll"],
    "timing_pll_40g_status": ["timing", "pll_40g"],
    "adcs_sysref_timing_requirements": ["adcs", "sysref_timing_requirements"],
    "adcs_sysref_counter": ["adcs", "sysref_counter"],
    "timing_clocks_fpga0": ["timing", "clocks", "FPGA0"],
    "timing_clocks_fpga1": ["timing", "clocks", "FPGA1"],
    "timing_clock_managers_fpga0_count": ["timing", "clock_managers", "FPGA0"],
    "timing_clock_managers_fpga0_status": ["timing", "clock_managers", "FPGA0"],
    "timing_clock_managers_fpga1_count": ["timing", "clock_managers", "FPGA1"],
    "timing_clock_managers_fpga1_status": ["timing", "clock_managers", "FPGA1"],
    "io_jesd_interface_lane_error_count_fpga0": [
        "io",
        "jesd_interface",
        "lane_error_count",
        "FPGA0",
    ],
    "io_jesd_interface_lane_error_count_fpga1": [
        "io",
        "jesd_interface",
        "lane_error_count",
        "FPGA1",
    ],
    "io_jesd_interface_link_status": [
        "io",
        "jesd_interface",
        "link_status",
    ],
    "io_jesd_interface_resync_count_fpga0": [
        "io",
        "jesd_interface",
        "resync_count",
        "FPGA0",
    ],
    "io_jesd_interface_resync_count_fpga1": [
        "io",
        "jesd_interface",
        "resync_count",
        "FPGA1",
    ],
    "io_ddr_interface_initialisation": ["io", "ddr_interface", "initialisation"],
    "io_ddr_interface_reset_counter_fpga0": [
        "io",
        "ddr_interface",
        "reset_counter",
        "FPGA0",
    ],
    "io_ddr_interface_reset_counter_fpga1": [
        "io",
        "ddr_interface",
        "reset_counter",
        "FPGA1",
    ],
    "io_udp_interface_arp": ["io", "udp_interface", "arp"],
    "io_udp_interface_status": ["io", "udp_interface", "status"],
    "io_udp_interface_crc_error_count_fpga0": [
        "io",
        "udp_interface",
        "crc_error_count",
        "FPGA0",
    ],
    "io_udp_interface_crc_error_count_fpga1": [
        "io",
        "udp_interface",
        "crc_error_count",
        "FPGA1",
    ],
    "io_udp_interface_bip_error_count_fpga0": [
        "io",
        "udp_interface",
        "bip_error_count",
        "FPGA0",
    ],
    "io_udp_interface_decode_error_count_fpga0": [
        "io",
        "udp_interface",
        "decode_error_count",
        "FPGA0",
    ],
    "io_udp_interface_bip_error_count_fpga1": [
        "io",
        "udp_interface",
        "bip_error_count",
        "FPGA1",
    ],
    "io_udp_interface_decode_error_count_fpga1": [
        "io",
        "udp_interface",
        "decode_error_count",
        "FPGA1",
    ],
    "io_udp_interface_linkup_loss_count_fpga0": [
        "io",
        "udp_interface",
        "linkup_loss_count",
        "FPGA0",
    ],
    "io_udp_interface_linkup_loss_count_fpga1": [
        "io",
        "udp_interface",
        "linkup_loss_count",
        "FPGA1",
    ],
    "io_data_router_status_fpga0": ["io", "data_router", "status", "FPGA0"],
    "io_data_router_status_fpga1": ["io", "data_router", "status", "FPGA1"],
    "io_data_router_discarded_packets_fpgas": [
        "io",
        "data_router",
        "discarded_packets",
    ],
    "dsp_tile_beamf": ["dsp", "tile_beamf"],
    "dsp_station_beamf_status": ["dsp", "station_beamf", "status"],
    "dsp_station_beamf_ddr_parity_error_count_fpga0": [
        "dsp",
        "station_beamf",
        "ddr_parity_error_count",
        "FPGA0",
    ],
    "dsp_station_beamf_ddr_parity_error_count_fpga1": [
        "dsp",
        "station_beamf",
        "ddr_parity_error_count",
        "FPGA1",
    ],
}

# HEALTH_ATTRIBUTE_PATHS intentionally omits:
# - temperatures_adc0..15: not populated for the simulated (v1) hardware
#   version used by this test harness (see `null_value_attributes` fixture).
# - timing_pll_40g_count: not populated for the simulated bios version used
#   by this test harness (see `null_value_attributes` fixture).

HEALTH_ATTRIBUTE_CASES: list[tuple[str, list[str], Optional[Callable[[Any], Any]]]] = [
    (name, path, HEALTH_ATTRIBUTE_CONVERTERS.get(name))
    for name, path in HEALTH_ATTRIBUTE_PATHS.items()
]

MAX_UINT16 = 2**16 - 1  # 65535
MAX_UINT32 = 2**32 - 1  # 4294967295
MAX_UINT32_PER_LANE = {f"lane{lane}": MAX_UINT32 for lane in range(4)}

# (attribute_name, health_path, expected_dtype, raw_value, converter)
UnsignedCounterCase = tuple[
    str, list[str], tango.CmdArgType, Any, Optional[Callable[[Any], Any]]
]


def _per_fpga_cases(
    health_path: list[str],
    expected_dtype: tango.CmdArgType,
    raw_value: Any,
    converter: Optional[Callable[[Any], Any]] = None,
) -> list[UnsignedCounterCase]:
    """
    Build one test case per FPGA for a monitoring point.

    The attribute name is derived from the health path, e.g.
    ``["io", "udp_interface", "crc_error_count"]`` produces
    ``io_udp_interface_crc_error_count_fpga0`` and ``..._fpga1``.

    :param health_path: the health-structure path, excluding the FPGA key.
    :param expected_dtype: the Tango data type the attribute must have.
    :param raw_value: the raw health-structure value to inject.
    :param converter: the raw-to-attribute value converter, if any.

    :return: a test case for each FPGA.
    """

    def attribute_name(fpga: int) -> str:
        return f"{'_'.join(health_path)}_fpga{fpga}"

    return [
        (
            attribute_name(fpga),
            [*health_path, f"FPGA{fpga}"],
            expected_dtype,
            raw_value,
            converter,
        )
        for fpga in (0, 1)
    ]


# Regression cases for counters backed by unsigned firmware registers that
# previously overflowed as DevShort (maximum 32767).
# Each case injects the register's maximum value.
UNSIGNED_COUNTER_MAX_CASES: list[UnsignedCounterCase] = [
    # 16-bit unsigned counters, exposed as DevUShort.
    *_per_fpga_cases(
        ["dsp", "station_beamf", "ddr_parity_error_count"],
        tango.CmdArgType.DevUShort,
        MAX_UINT16,
    ),
    *_per_fpga_cases(
        ["dsp", "station_beamf", "discarded_or_flagged_packet_count"],
        tango.CmdArgType.DevUShort,
        MAX_UINT16,
    ),
    # 32-bit unsigned counters, exposed as DevULong.
    *_per_fpga_cases(
        ["io", "udp_interface", "crc_error_count"],
        tango.CmdArgType.DevULong,
        MAX_UINT32,
    ),
    # Per-lane 32-bit unsigned counters, exposed as a DevULong spectrum.
    *_per_fpga_cases(
        ["io", "udp_interface", "bip_error_count"],
        tango.CmdArgType.DevULong,
        MAX_UINT32_PER_LANE,
        udp_error_count_to_list,
    ),
    *_per_fpga_cases(
        ["io", "udp_interface", "decode_error_count"],
        tango.CmdArgType.DevULong,
        MAX_UINT32_PER_LANE,
        udp_error_count_to_list,
    ),
]


@pytest.fixture(name="change_event_callbacks")
def change_event_callbacks_fixture() -> MockTangoEventCallbackGroup:
    """
    Return a dictionary of callables to be used as Tango change event callbacks.

    :return: a dictionary of callables to be used as tango change event
        callbacks.
    """
    return MockTangoEventCallbackGroup(
        "admin_mode",
        "health_state",
        "state",
        "communication_state",
        "tile_programming_state",
        "lrc_finished",
        "lrc_queue",
        "lrc_executing",
        "alarms",
        "adc_power",
        "pps_present",
        "alarm_attribute",
        "attribute_state",
        "fpga0_clock",
        timeout=9.0,
    )


@pytest.fixture(name="use_attribute_for_health")
def use_attribute_for_health_fixture() -> bool:
    """
    Return a bool representing is attributes are used in health.

    :returns: True if we want to make use of attributes in
        health
    """
    return True


# pylint: disable=too-many-arguments
@pytest.fixture(name="test_context")
def test_context_fixture(
    tile_id: int,
    patched_tile_device_class: type[MccsTile],
    mock_subrack_device_proxy: unittest.mock.Mock,
    mock_station_device_proxy: unittest.mock.Mock,
    use_attribute_for_health: bool,
    db_temperature_thresholds: dict[str, Any],
    db_voltage_thresholds: dict[str, Any],
    db_current_thresholds: dict[str, Any],
) -> Iterator[SpsTangoTestHarnessContext]:
    """
    Return a test context in which a tile Tango device is running.

    :param tile_id: the ID of the tile under test
    :param patched_tile_device_class: a subclass of MccsTile that has
        been patched with extra commands that mock system under control
        behaviours.
    :param mock_subrack_device_proxy: a mock proxy to the subrack Tango
        device.
    :param mock_station_device_proxy: A mock procy to the spsstation device.
    :param use_attribute_for_health: A bool representing if we are using the
        attribute quality feature for health evaluation.
    :param db_temperature_thresholds: fixture containing the mocked temperature
        thresholds in db at point of startup.
    :param db_voltage_thresholds: fixture containing the mocked voltage
        thresholds in db at point of startup.
    :param db_current_thresholds: fixture containing the mocked current
        thresholds in db at point of startup.

    :yields: a test context.
    """
    with patch(
        "ska_low_mccs_spshw.tile.tile_device._get_firmware_threshold_db_connection"
    ) as mock_get_db_connection:
        mock_db = mock_get_db_connection.return_value
        mock_db.get_device_attribute_property.return_value = {
            "temperatures": db_temperature_thresholds,
            "voltages": db_voltage_thresholds,
            "currents": db_current_thresholds,
        }

        harness = SpsTangoTestHarness()
        harness.add_mock_subrack_device(1, mock_subrack_device_proxy)
        harness.add_tile_device(
            tile_id,
            device_class=patched_tile_device_class,
            logging_level=2,
            use_attributes_for_health=use_attribute_for_health,
            define_parent_trl=False,
        )
        harness.add_mock_station_device(mock_station_device_proxy)

        with harness as context:
            yield context


@pytest.fixture(name="tile_device")
def tile_device_fixture(
    test_context: SpsTangoTestHarnessContext,
    tile_id: int,
) -> DeviceProxy:
    """
    Fixture that returns the tile Tango device under test.

    :param test_context: a test context in which the tile
        Tango device under test is running.
    :param tile_id: ID of the tile.

    :yield: the tile Tango device under test.
    """
    yield test_context.get_tile_device(tile_id)


@pytest.fixture(name="off_tile_device")
def off_tile_device_fixture(
    tile_device: DeviceProxy,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> DeviceProxy:
    """
    Fixture that returns a DeviceProxy to a off tile.

    :param tile_device: fixture that provides a
        :py:class:`tango.DeviceProxy` to the device under test, in a
        :py:class:`tango.test_context.DeviceTestContext`.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.

    :yield: a 'DeviceProxy' to the tile.
    """
    assert tile_device.adminMode == AdminMode.OFFLINE
    subscription_id = tile_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    assert tile_device.state() == DevState.DISABLE

    tile_device.adminMode = AdminMode.ONLINE
    assert tile_device.adminMode == AdminMode.ONLINE

    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.OFF)
    tile_device.unsubscribe_event(subscription_id)
    yield tile_device


@pytest.fixture(name="on_tile_device")
def on_tile_device_fixture(
    tile_device: DeviceProxy,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> DeviceProxy:
    """
    Fixture that returns a DeviceProxy to a on tile.

    :param tile_device: fixture that provides a
        :py:class:`tango.DeviceProxy` to the device under test, in a
        :py:class:`tango.test_context.DeviceTestContext`.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.

    :yield: a 'DeviceProxy' to the tile.
    """
    assert tile_device.adminMode == AdminMode.OFFLINE
    subscription_ids: list[int] = []
    subscription_ids.append(
        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    subscription_ids.append(
        tile_device.subscribe_event(
            "tileProgrammingState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["tile_programming_state"],
        )
    )
    change_event_callbacks["tile_programming_state"].assert_change_event("Unknown")
    tile_device.adminMode = AdminMode.ONLINE

    change_event_callbacks["state"].assert_change_event(
        attribute_value=OneOf(DevState.OFF, DevState.ON),
        lookahead=2,
        consume_nonmatches=True,
    )
    change_event_callbacks["tile_programming_state"].assert_change_event("Off")

    tile_device.on()
    tile_device.MockTpmOn()

    # lookahead of 3 due to the potential for a transition to UNKNOWN and repeated OFF
    change_event_callbacks["tile_programming_state"].assert_change_event(
        "NotProgrammed", lookahead=3, consume_nonmatches=True
    )
    change_event_callbacks["tile_programming_state"].assert_change_event("Programmed")
    change_event_callbacks["tile_programming_state"].assert_change_event("Initialised")
    # The tile starts acquisition at the end of initialisation.
    change_event_callbacks["tile_programming_state"].assert_change_event("Synchronised")

    change_event_callbacks["state"].assert_change_event(DevState.ON)

    assert tile_device.tileProgrammingState == "Synchronised"
    for subscription_id in subscription_ids:
        tile_device.unsubscribe_event(subscription_id)
    wait_for_completed_command_to_clear_from_queue(tile_device)

    # Wait for health to settle at OK after signal-backed attributes push real values.
    deadline = time.time() + 10
    while tile_device.healthState != HealthState.OK:
        if time.time() > deadline:
            break
        time.sleep(0.05)

    yield tile_device


def turn_tile_on(
    tile_device: MccsDeviceProxy,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> DeviceProxy:
    """
    Test TPM on sequence.

    :param tile_device: fixture that provides a
        :py:class:`tango.DeviceProxy` to the device under test, in a
        :py:class:`tango.test_context.DeviceTestContext`.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.

    :returns: a 'DeviceProxy' to the tile.
    """
    subscription_ids: list[int] = []
    subscription_ids.append(
        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
    )
    change_event_callbacks["state"].assert_change_event(DevState.OFF)

    subscription_ids.append(
        tile_device.subscribe_event(
            "tileProgrammingState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["tile_programming_state"],
        )
    )
    change_event_callbacks["tile_programming_state"].assert_change_event(
        "Off", lookahead=2, consume_nonmatches=True
    )

    tile_device.on()
    tile_device.MockTpmOn()

    change_event_callbacks["tile_programming_state"].assert_change_event(
        "NotProgrammed", lookahead=3, consume_nonmatches=True
    )
    change_event_callbacks["tile_programming_state"].assert_change_event("Programmed")
    change_event_callbacks["tile_programming_state"].assert_change_event(
        "Initialised", lookahead=2, consume_nonmatches=True
    )
    # The tile starts acquisition at the end of initialisation.
    change_event_callbacks["tile_programming_state"].assert_change_event("Synchronised")

    change_event_callbacks["state"].assert_change_event(DevState.ON)

    assert tile_device.tileProgrammingState == "Synchronised"
    for subscription_id in subscription_ids:
        tile_device.unsubscribe_event(subscription_id)
    return tile_device


def _wait_for_attribute_value(
    device: MccsDeviceProxy, attribute: str, expected: Any, timeout: float = 6.0
) -> None:
    """
    Poll a signal-backed attribute until it reaches an expected value.

    Signal-backed attributes are only refreshed by the periodic poll, so a
    state-changing command does not update them synchronously.

    :param device: the tile device proxy.
    :param attribute: name of the attribute to poll.
    :param expected: the value the attribute is expected to settle on.
    :param timeout: maximum time to wait, in seconds.
    """
    deadline = time.time() + timeout
    while time.time() < deadline and getattr(device, attribute) != expected:
        time.sleep(0.1)
    assert getattr(device, attribute) == expected


def _wait_for_hardware_value(
    device: MccsDeviceProxy, attribute: str, expected: Any
) -> None:
    """
    Wait for a signal-backed attribute to push a change event with a hardware value.

    Subscribing delivers the current value as the first event, so this also
    succeeds if the hardware value was pushed before the subscription was made.
    Spectrum values are compared as lists.

    :param device: the tile device proxy.
    :param attribute: name of the attribute to subscribe to.
    :param expected: the value the hardware is expected to report.
    """
    callbacks = MockTangoEventCallbackGroup(attribute, timeout=6.0)
    subscription_id = device.subscribe_event(
        attribute,
        EventType.CHANGE_EVENT,
        callbacks[attribute],
    )
    try:
        callbacks[attribute].assert_change_event(expected)
    finally:
        device.unsubscribe_event(subscription_id)


class _TileAccessRecorder:
    """
    A transparent proxy that records accesses made to a wrapped tile.

    This is used to detect an attribute read reaching into the tile (or
    simulator) directly, rather than being served from the cache that the
    component manager's poll loop keeps up to date. Accesses made from the
    poll loop itself are expected, and so are not recorded.
    """

    def __init__(self: "_TileAccessRecorder", wrapped: Any) -> None:
        """
        Initialise a new instance.

        :param wrapped: the tile (or simulator) to wrap and observe.
        """
        self._wrapped = wrapped
        self.accesses_outside_poll: list[str] = []

    def _record(self: "_TileAccessRecorder", name: str) -> None:
        """
        Record an access, unless it comes from the polling thread.

        :param name: a label identifying the access that was made.
        """
        if threading.current_thread().name != "Polling thread":
            self.accesses_outside_poll.append(name)

    def __getattr__(self: "_TileAccessRecorder", name: str) -> Any:
        """
        Record an attribute access, then forward it to the wrapped tile.

        :param name: the name of the attribute being accessed.

        :return: the corresponding attribute of the wrapped tile.
        """
        self._record(name)
        return getattr(self._wrapped, name)

    def __getitem__(self: "_TileAccessRecorder", key: Any) -> Any:
        """
        Record a register read, then forward it to the wrapped tile.

        :param key: the register (or address) being read.

        :return: the corresponding value from the wrapped tile.
        """
        self._record(f"__getitem__[{key}]")
        return self._wrapped[key]

    def __setitem__(self: "_TileAccessRecorder", key: Any, value: Any) -> None:
        """
        Record a register write, then forward it to the wrapped tile.

        :param key: the register (or address) being written.
        :param value: the value to write.
        """
        self._record(f"__setitem__[{key}]")
        self._wrapped[key] = value


class _LockHoldTracker:
    """
    A transparent proxy around a lock that tracks whether it is held.

    Wraps ``TileComponentManager._hardware_lock`` so tests can check whether
    the lock is currently held without relying on interpreter-private lock
    internals (e.g. ``RLock._is_owned``).
    """

    def __init__(self: "_LockHoldTracker", wrapped: Any) -> None:
        """
        Initialise a new instance.

        :param wrapped: the lock to wrap and observe.
        """
        self._wrapped = wrapped
        self._depth = 0

    @property
    def held(self: "_LockHoldTracker") -> bool:
        """
        Return whether the wrapped lock is currently held.

        :return: True if the wrapped lock is currently held by someone.
        """
        return self._depth > 0

    def acquire(self: "_LockHoldTracker", *args: Any, **kwargs: Any) -> bool:
        """
        Acquire the wrapped lock, tracking whether it is now held.

        :param args: positional arguments to forward to the wrapped lock.
        :param kwargs: keyword arguments to forward to the wrapped lock.

        :return: True if the lock was acquired.
        """
        acquired = self._wrapped.acquire(*args, **kwargs)
        if acquired:
            self._depth += 1
        return acquired

    def release(self: "_LockHoldTracker") -> None:
        """Release the wrapped lock."""
        self._wrapped.release()
        self._depth -= 1


class _LockCheckingTileProxy:
    """
    A transparent proxy that checks a hardware lock is held on every access.

    Used to verify that whenever the component manager's poll loop reaches
    into the tile (or simulator) it does so only while holding
    ``_hardware_lock``. Accesses from threads other than the polling thread
    are ignored, since they take the lock through other code paths (e.g.
    long running commands), and asserting on them here would just duplicate
    that coverage.
    """

    def __init__(
        self: "_LockCheckingTileProxy", wrapped: Any, lock_tracker: _LockHoldTracker
    ) -> None:
        """
        Initialise a new instance.

        :param wrapped: the tile (or simulator) to wrap and observe.
        :param lock_tracker: tracker for the lock expected to be held.
        """
        self._wrapped = wrapped
        self._lock_tracker = lock_tracker
        self.accesses_without_lock: list[str] = []

    def _check(self: "_LockCheckingTileProxy", name: str) -> None:
        """
        Record an access made by the polling thread without the lock held.

        :param name: a label identifying the access that was made.
        """
        if threading.current_thread().name != "Polling thread":
            return
        if not self._lock_tracker.held:
            self.accesses_without_lock.append(name)

    def __getattr__(self: "_LockCheckingTileProxy", name: str) -> Any:
        """
        Forward an attribute access to the wrapped tile.

        get_request() builds each TileRequest with a bound method taken
        from the tile (e.g. ``self.tile.get_health_status``) *before*
        poll() acquires the hardware lock — only the later call actually
        touches hardware. So a plain (non-callable) attribute is checked
        immediately, but a callable is wrapped so the lock is checked at
        call time instead, when the access actually happens.

        :param name: the name of the attribute being accessed.

        :return: the corresponding attribute of the wrapped tile, wrapped
            to check the lock at call time if it is callable.
        """
        attr = getattr(self._wrapped, name)
        if not callable(attr):
            self._check(name)
            return attr

        def _checked_call(*args: Any, **kwargs: Any) -> Any:
            self._check(f"{name}()")
            return attr(*args, **kwargs)

        return _checked_call

    def __getitem__(self: "_LockCheckingTileProxy", key: Any) -> Any:
        """
        Check the lock is held, then forward a register read.

        :param key: the register (or address) being read.

        :return: the corresponding value from the wrapped tile.
        """
        self._check(f"__getitem__[{key}]")
        return self._wrapped[key]

    def __setitem__(self: "_LockCheckingTileProxy", key: Any, value: Any) -> None:
        """
        Check the lock is held, then forward a register write.

        :param key: the register (or address) being written.
        :param value: the value to write.
        """
        self._check(f"__setitem__[{key}]")
        self._wrapped[key] = value


# pylint: disable=too-many-lines, too-many-public-methods
class TestMccsTile:
    """
    Test class for MccsTile tests.

    The Tile device represents the TANGO interface to a Tile (TPM) unit.
    """

    @pytest.fixture(name="health_attributes")
    def health_attributes_fixture(self) -> list[str]:
        """
        Return a list of tile attributes related to health.

        :returns: a list of attributes that are related to health.
        """
        return [
            "healthModelParams",
            "useAttributesForHealth",
            "temperatureHealth",
            "voltageHealth",
            "currentHealth",
            "alarmHealth",
            "adcHealth",
            "timingHealth",
            "ioHealth",
            "dspHealth",
            "healthReport",
            "faultReport",
            "inheritModes",
            "eventHistory",
        ]

    @pytest.fixture(name="tango_attributes")
    def tango_attributes_fixture(self) -> list[str]:
        """
        Return a list of attributes that are defined in a tango.Device.

        :returns: a list of attributes that are defined in a tango.Device.
        """
        return [
            "buildState",
            "versionId",
            "loggingTargets",
            "simulationMode",
            "testMode",
            "loggingLevel",
            "controlMode",
            "commandedState",
            "State",
            "Status",
        ]

    @pytest.fixture(name="ska_tango_base_attributes")
    def ska_tango_base_attributes_fixture(self) -> list[str]:
        """
        Return a list of attributes defined by the ska_tango_base.

        :returns: a list of attributes defined by the ska_tango_base.
        """
        return [
            "healthState",
            "healthInfo",
            "loggingFilter",
            "adminMode",
            "longRunningCommandResult",
            "longRunningCommandStatus",
            "longRunningCommandsInQueue",
            "longRunningCommandIDsInQueue",
            "longRunningCommandInProgress",
            "longRunningCommandProgress",
            "lrcProtocolVersions",
            "lrcFinished",
            "_lrcEvent",
            "lrcQueue",
            "lrcExecuting",
        ]

    @pytest.fixture(name="not_implemented_attributes")
    def not_implemented_attributes_fixture(self) -> list[str]:
        """
        Return a list of tile attributes that are not implemented.

        :returns: a list of attributes that are not implemented.
        """
        return [
            "clockPresent",
            "sysrefPresent",
        ]

    @pytest.fixture(name="null_value_attributes")
    def null_value_attributes_fixture(self) -> list[str]:
        """
        Return a list of tile attributes that None value.

        None values typically represent the hardware or fimware not
        supporting them.

        :returns: a list of attributes that have None value.
        """
        return [
            "timing_pll_40g_count",  # Not updated in simulated bios version
            "temperatures_adc0",  # Not updated in simulated hardware version
            "temperatures_adc1",  # Not updated in simulated hardware version
            "temperatures_adc2",  # Not updated in simulated hardware version
            "temperatures_adc3",  # Not updated in simulated hardware version
            "temperatures_adc4",  # Not updated in simulated hardware version
            "temperatures_adc5",  # Not updated in simulated hardware version
            "temperatures_adc6",  # Not updated in simulated hardware version
            "temperatures_adc7",  # Not updated in simulated hardware version
            "temperatures_adc8",  # Not updated in simulated hardware version
            "temperatures_adc9",  # Not updated in simulated hardware version
            "temperatures_adc10",  # Not updated in simulated hardware version
            "temperatures_adc11",  # Not updated in simulated hardware version
            "temperatures_adc12",  # Not updated in simulated hardware version
            "temperatures_adc13",  # Not updated in simulated hardware version
            "temperatures_adc14",  # Not updated in simulated hardware version
            "temperatures_adc15",  # Not updated in simulated hardware version
            "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0",
            # Only valid for final Tile
            "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1",
            # Only valid for final Tile
        ]

    @pytest.fixture(name="tpm_configuration_attributes")
    def tpm_configuration_attributes_fixture(self) -> list[str]:
        """
        Return a list of tile attributes that are TPM configuration.

        :returns: a list of attributes that are TPM configuration.
        """
        # TODO: Do we want to add readback for the software_configuration_attributes
        # and move them to this fixture. A bounce of the MccsTile pod will loose
        # the software_configuration_attributes. But these can be re-read from the
        # TPM.
        return [
            "logicalTileId",
            "firmwareVersion",
            "staticTimeDelays",
            "stationId",
            "pfbVersion",
            "beamformerTable",
            "beamformerRegions",
        ]

    @pytest.fixture(name="software_configuration_attributes")
    def configuration_attributes_fixture(self) -> list[str]:
        """
        Return a list of tile attributes that are software configuration.

        :returns: a list of attributes that are software configuration.
        """
        return [
            "testGeneratorActive",
            "firmwareVersion",
            "stationBeamFlagEnabled",
            "firmwareName",
            "cspDestinationIp",
            "cspDestinationMac",
            "cspDestinationPort",
            "antennaIds",
            "srcip40gfpga1",
            "srcip40gfpga2",
            "dstip40gfpga1",
            "dstip40gfpga2",
            "lastPointingDelays",
            "cspSpeadFormat",
            "parentTRL",
            "parentConnectionFailed",
            "antennaBufferMode",
            "dataTransmissionMode",
            "integratedDataTransmissionMode",
            "firmwareTemperatureThresholds",
            "firmwareVoltageThresholds",
            "firmwareCurrentThresholds",
            "loggingFilter",
        ]

    @pytest.fixture(name="active_read_attributes")
    def active_read_attributes_fixture(self) -> list[str]:
        """
        Return a list of tile attributes that actively claim the hardware lock.

        :returns: a list of attributes that claim the hardware lock
            for an active read.
        """
        # SKB-1430: Was created to ensure that we no longer have any of these.
        # A regression test ``test_attribute_reads_do_not_access_tile_hardware``
        # was added to test for future regressions.
        # We are therefore intentionally leaving this return an empty list.
        return []

    def __check_attributes_invalid(
        self: TestMccsTile, tile: DeviceProxy, attr_list: list[str]
    ) -> None:
        for attr in attr_list:
            if tile.read_attribute(attr).quality != tango.AttrQuality.ATTR_INVALID:
                pytest.fail(f"attribute {attr} not INVALID")

    def __check_attributes_valid(
        self: TestMccsTile, tile: DeviceProxy, attr_list: list[str]
    ) -> None:
        for attr in attr_list:
            if tile.read_attribute(attr).quality != tango.AttrQuality.ATTR_VALID:
                pytest.fail(f"attribute {attr} not VALID {tile.read_attribute(attr)}")

    # pylint: disable=too-many-arguments
    def test_tpm_configuration_invalid_when_unable_to_read(
        self: TestMccsTile,
        on_tile_device: DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        static_time_delays: list[float],
        tile_id: int,
        tpm_configuration_attributes: list[str],
        tile_component_manager: TileComponentManager,
        station_id: int,
    ) -> None:
        """
        Test that configuration is read from the TPM.

        :param tile_id: the ID of the tile under test
        :param station_id: the ID of the station under test
        :param static_time_delays: the static time delays this
            tile is configured with.
        :param tpm_configuration_attributes: a fixture containing a list of tile
            configuration attributes (defined in the TPM.)
        :param tile_component_manager: the injected TileComponentManager.
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        on_tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(DevState.ON)

        self.__check_attributes_valid(on_tile_device, tpm_configuration_attributes)

        # Check a few attributes against configured values as a sanity check.
        assert on_tile_device.staticTimeDelays.tolist() == static_time_delays
        assert on_tile_device.logicalTileId == tile_id
        assert on_tile_device.stationId == station_id

        # Mocking OFF means we cannot know if configuration has
        # changed.
        on_tile_device.MockTpmOff()
        change_event_callbacks["state"].assert_change_event(
            DevState.OFF, lookahead=2, consume_nonmatches=True
        )
        time.sleep(1)  # Ensure all attrs have been updated
        self.__check_attributes_invalid(on_tile_device, tpm_configuration_attributes)
        # Mock a state inconsistency where the TPM is not reachable
        # But subrack reports ON. We are unable to connect therefore
        # we attributes are INVALID.
        tile_component_manager.tile.mock_off(lock=True)
        tile_component_manager._subrack_says_tpm_power_changed(
            "tpm1PowerState",
            PowerState.ON,
            EventType.CHANGE_EVENT,
        )
        change_event_callbacks["state"].assert_change_event(
            DevState.ON, lookahead=2, consume_nonmatches=True
        )

        self.__check_attributes_invalid(on_tile_device, tpm_configuration_attributes)

    def test_tpm_configuration_is_read_when_available(
        self: TestMccsTile,
        on_tile_device: DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tpm_configuration_attributes: list[str],
        mock_subrack_device_proxy: unittest.mock.Mock,
    ) -> None:
        """
        Test that configuration is read from the TPM.

        :param tpm_configuration_attributes: a fixture containing a list of tile
            configuration attributes (defined in the TPM.)
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param mock_subrack_device_proxy: a mock proxy to the subrack Tango
            device.
        """
        mock_subrack_device_proxy.configure_mock(tpm1PowerState=PowerState.ON)
        on_tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(DevState.ON)

        on_tile_device.subscribe_event(
            "tileProgrammingState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["tile_programming_state"],
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Synchronised"
        )
        # Turning the device OFFLINE means that we can no longer say we know the
        # configuration of the device_under_test. Check they move to INVALID.
        on_tile_device.adminMode = AdminMode.OFFLINE
        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        self.__check_attributes_invalid(on_tile_device, tpm_configuration_attributes)
        change_event_callbacks["tile_programming_state"].assert_change_event("Unknown")
        # Turning the device ONLINE should prompt a read of configuration.
        # The TPM is still acquiring, so the tile discovers Synchronised.
        on_tile_device.adminMode = AdminMode.ONLINE
        change_event_callbacks["state"].assert_change_event(
            DevState.ON, lookahead=2, consume_nonmatches=True
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Synchronised", lookahead=2, consume_nonmatches=True
        )
        time.sleep(3)
        self.__check_attributes_valid(on_tile_device, tpm_configuration_attributes)

        # Turning the TPM off means that the configuration is not known.
        # Check it moved to INVALID.
        on_tile_device.MockTpmOff()
        change_event_callbacks["state"].assert_change_event(
            DevState.OFF, lookahead=2, consume_nonmatches=True
        )
        self.__check_attributes_invalid(on_tile_device, tpm_configuration_attributes)

        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Off", lookahead=2, consume_nonmatches=True
        )

        # When turning the TPM ON we expect the configuration to be read.
        on_tile_device.MockTpmOn()
        change_event_callbacks["state"].assert_change_event(
            DevState.ON, lookahead=2, consume_nonmatches=True
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Initialised", lookahead=4
        )
        self.__check_attributes_valid(on_tile_device, tpm_configuration_attributes)

    def test_state_with_adminmode(
        self: TestMccsTile,
        tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test TANGO state gets updated as expected.

        The ``MccsTile`` device should undergo state changes when its adminMode changes:
        - when adminMode is ``OFFLINE`` the device should become ``DISABLED``
        - when adminMode is ``ONLINE`` the device should attempt to work out the
        state of the component under control and transition.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        assert tile_device.adminMode == AdminMode.OFFLINE

        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

        tile_device.adminMode = AdminMode.ONLINE
        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.OFF)
        change_event_callbacks["state"].assert_not_called()

        # Check when adminMode OFFLINE state transitions to DISABLE
        tile_device.adminMode = AdminMode.OFFLINE
        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        # Check when adminMode ONLINE state transitions to state of underlying device
        tile_device.adminMode = AdminMode.ONLINE
        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.OFF)

        # Check when adminMode OFFLINE state transitions to DISABLE (again)
        tile_device.adminMode = AdminMode.OFFLINE
        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        # Check when adminMode ONLINE state transitions to state of underlying device
        tile_device.adminMode = AdminMode.ONLINE
        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.OFF)

    @pytest.mark.parametrize(
        "config_in, expected_config",
        [
            pytest.param(
                {
                    "fixed_delays": [(i + 1) * 1.25 for i in range(32)],
                    "antenna_ids": [i + 1 for i in range(16)],
                },
                {
                    "fixed_delays": [(i + 1) * 1.25 for i in range(32)],
                    "antenna_ids": [i + 1 for i in range(16)],
                },
                id="valid config is entered correctly",
            ),
            pytest.param(
                {
                    "fixed_delays": [(i + 1) * 1.25 for i in range(32)],
                },
                {
                    "fixed_delays": [(i + 1) * 1.25 for i in range(32)],
                    "antenna_ids": [],  # Empty list default is applied.
                },
                id="missing config data is valid",
            ),
            pytest.param(
                {
                    "fixed_delays_wrong_name": [i + 1 for i in range(32)],
                },
                {
                    "fixed_delays": [],
                    "antenna_ids": [],
                },
                id="invalid named configs are skipped",
            ),
            pytest.param(
                {},
                {
                    "fixed_delays": [],
                    "antenna_ids": [],  # Empty list default is applied.
                },
                id="invalid types dont apply",
            ),
        ],
    )
    def test_Configure(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        config_in: dict,
        expected_config: dict,
    ) -> None:
        """
        Test for Configure.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param config_in: configuration of the device
        :param expected_config: the expected output configuration
        """
        init_value = on_tile_device.staticTimeDelays
        # there is a static delay applied to each ADC channel.
        assert len(init_value) == 32

        if "fixed_delays_wrong_name" in config_in:
            with pytest.raises(DevFailed):
                on_tile_device.Configure(json.dumps(config_in))
        else:
            on_tile_device.Configure(json.dumps(config_in))

        wait_for_completed_command_to_clear_from_queue(on_tile_device)

        # if expected_config["antenna_ids"] is None:
        #     assert on_tile_device.antennaIds is None
        # else:
        assert list(on_tile_device.antennaIds) == expected_config["antenna_ids"]

        value = expected_config["fixed_delays"]
        write_value = np.array(value)
        init_value = np.array(init_value)

        if value:
            assert (on_tile_device.staticTimeDelays == write_value).all()
        else:
            assert (on_tile_device.staticTimeDelays == init_value).all()

    # pylint: disable=too-many-arguments
    @pytest.mark.parametrize(
        "subrack_reports_tpm_power",
        [
            PowerState.UNKNOWN,
            PowerState.OFF,
            PowerState.NO_SUPPLY,
            PowerState.ON,
        ],
    )
    @pytest.mark.parametrize(
        "is_tpm_connectable",
        [False, True],
    )
    def test_state(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        tile_component_manager: unittest.mock.Mock,
        subrack_reports_tpm_power: PowerState,
        is_tpm_connectable: bool,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_state_map: dict[tuple[PowerState, bool], DevState],
    ) -> None:
        """
        Test state in response to upstream report and polling information.

        Using the TPM power as reported by the subrack and
        the connection information from polling the TPM.
        Check that the tango device transitions to the correct
        state determined by the fixture `tile_state_map`.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_component_manager: A component manager.
            (Using a TileSimulator)
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param subrack_reports_tpm_power: the TPM power as reported by the subrack
        :param is_tpm_connectable: a bool representing if the TPM is connectable.
        :param tile_state_map: fixture containing a map to expected state.
        """
        initial_state = DevState.ON
        on_tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(initial_state)

        if is_tpm_connectable:
            tile_simulator.mock_on(lock=True)
        else:
            tile_simulator.mock_off(lock=True)

        tile_component_manager._subrack_says_tpm_power_changed(
            "tpm1PowerState",
            subrack_reports_tpm_power,
            EventType.CHANGE_EVENT,
        )

        expected_result = tile_state_map[
            (subrack_reports_tpm_power, is_tpm_connectable)
        ]
        if expected_result != initial_state:
            change_event_callbacks["state"].assert_change_event(
                expected_result, lookahead=3
            )
        else:
            change_event_callbacks["state"].assert_not_called()

    # pylint: disable=too-many-statements, too-many-locals, too-many-arguments
    # pylint: disable=too-many-branches
    def test_basic_attribute_quality(
        self: TestMccsTile,
        tile_device: DeviceProxy,
        tile_simulator: TileSimulator,
        tile_component_manager: unittest.mock.Mock,
        poll_rate: float,
        health_attributes: list[str],
        tango_attributes: list[str],
        ska_tango_base_attributes: list[str],
        not_implemented_attributes: list[str],
        null_value_attributes: list[str],
        tpm_configuration_attributes: list[str],
        software_configuration_attributes: list[str],
        active_read_attributes: list[str],
        change_event_callbacks: MockTangoEventCallbackGroup,
        mock_subrack_device_proxy: unittest.mock.Mock,
    ) -> None:
        """
        Test attribute quality when marked as invalid.

        .. note::
            This test is very basic. As part of MCCS-2295,
            this test will check:

            1. All cached attributes move from VALID to INVALID when
            state changes FROM ON to OFF (exceptions clearly identified).

            2. All cached attributes move from VALID to INVALID when
            polling stopped (exceptions clearly identified).

            3. An attribute that fails a poll will have its quality updated
            to INVALID.

        :param poll_rate: a fixture yielding the poll rate the device is
            configured with.
        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param health_attributes: a fixture containing a list of tile
            health attributes.
        :param tango_attributes: a fixture containing a list of tango
            attributes.
        :param ska_tango_base_attributes: a fixture containing a list of
            ska_tango_base attributes.
        :param not_implemented_attributes: a fixture containing a list of
            attributes not yet implemented in tile.
        :param null_value_attributes: A fixture containing a list of attributes
            that have a None value. Usually means hardware or firmware does not
            support
        :param software_configuration_attributes: a fixture containing a list of tile
            configuration attributes (defined in software only)
        :param tpm_configuration_attributes: a fixture containing a list of tile
            configuration attributes (defined in the TPM.)
        :param active_read_attributes: a fixture containing a list of tile
            attributes that actively attempt to read hardware.
        :param tile_component_manager: A component manager.
            (Using a TileSimulator)
        :param tile_simulator: The backend TileSimulator.
        :param mock_subrack_device_proxy: The mock subrack device proxy
        """
        # This latency represents the average time to process the results of a poll.
        # ADR-115 increased this latency from 0.06 -> 0.13
        latency: float = 0.13
        time_to_poll_attributes = (poll_rate + latency) * len(
            RequestIterator.INITIALISED_POLLED_ATTRIBUTES
        )

        assert tile_device.adminMode == AdminMode.OFFLINE

        tile_device.subscribe_event(
            "healthState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["health_state"],
        )

        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        tile_device.subscribe_event(
            "tileProgrammingState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["tile_programming_state"],
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(Anything)
        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        change_event_callbacks["health_state"].assert_change_event(HealthState.UNKNOWN)
        # Tango does not apply change detection to the first push after a
        # subscription, so the next health evaluation can repeat this value.
        assert tile_device.healthState == HealthState.UNKNOWN

        tile_device.adminMode = AdminMode.ONLINE
        assert tile_device.adminMode == AdminMode.ONLINE
        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.OFF)
        change_event_callbacks["tile_programming_state"].assert_change_event("Off")

        tile_component_manager._update_communication_state(
            CommunicationStatus.ESTABLISHED
        )
        tile_device.On()

        # Set some mock values for tpm currents, powers and voltages
        mock_subrack_device_proxy.tpmCurrents = [0.4] * 8
        mock_subrack_device_proxy.tpmPowers = [12 * 0.4] * 8
        mock_subrack_device_proxy.tpmVoltages = [12] * 8
        tile_component_manager._subrack_says_tpm_power_changed(
            "tpm1PowerState",
            PowerState.ON,
            tango.AttrQuality.ATTR_VALID,
        )
        change_event_callbacks["state"].assert_change_event(DevState.ON, lookahead=5)
        change_event_callbacks["health_state"].assert_change_event(
            HealthState.OK, lookahead=2, consume_nonmatches=True
        )
        change_event_callbacks["health_state"].assert_not_called()
        assert tile_device.healthState == HealthState.OK
        time.sleep(time_to_poll_attributes)

        excluded_state_attributes = [
            "tileProgrammingState",
            "isProgrammed",
            "coreCommunicationStatus",
            "ddr_write_size",
            "ddr_rd_cnt",
            "ddr_wr_cnt",
            "ddr_rd_dat_cnt",
            "pointingDelays",
        ]

        all_excluded_attribute = (
            excluded_state_attributes
            + health_attributes
            + tango_attributes
            + ska_tango_base_attributes
            + not_implemented_attributes
            + null_value_attributes
            + software_configuration_attributes
            + tpm_configuration_attributes
            + active_read_attributes
        )
        for attr in tile_device.get_attribute_list():
            if attr not in all_excluded_attribute:
                try:
                    assert tile_device[attr].quality == tango.AttrQuality.ATTR_VALID
                except AssertionError:
                    print(
                        f"{attr=} was not in quality ATTR_VALID: "
                        f"{tile_device.healthreport=}"
                    )
                    pytest.fail(
                        f"{attr=} was not in quality ATTR_VALID: "
                        f"{tile_device.healthreport=}"
                    )

        tile_device.Off()
        tile_component_manager._subrack_says_tpm_power_changed(
            "tpm1PowerState",
            PowerState.OFF,
            EventType.CHANGE_EVENT,
        )
        change_event_callbacks["state"].assert_change_event(DevState.OFF, lookahead=10)
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Off", lookahead=10
        )
        time.sleep(1)
        for attr in tile_device.get_attribute_list():
            if attr not in all_excluded_attribute:
                try:
                    assert tile_device[attr].quality == tango.AttrQuality.ATTR_INVALID
                except AssertionError:
                    pytest.fail(f"{attr=} was not in quality ATTR_INVALID")
        for attr in active_read_attributes:
            try:
                assert tile_device[attr].quality == tango.AttrQuality.ATTR_INVALID
            except tango.DevFailed:
                pass
            except Exception as e:  # pylint: disable=broad-except
                pytest.fail(f"Unexpected exception {attr=} raised. {repr(e)}")
        assert tile_device.healthState == HealthState.UNKNOWN
        tile_device.On()
        tile_component_manager._subrack_says_tpm_power_changed(
            "tpm1PowerState",
            PowerState.ON,
            EventType.CHANGE_EVENT,
        )
        change_event_callbacks["state"].assert_change_event(DevState.ON, lookahead=5)
        change_event_callbacks["health_state"].assert_change_event(HealthState.UNKNOWN)
        change_event_callbacks["health_state"].assert_change_event(HealthState.OK)
        assert tile_device.healthState == HealthState.OK

        tile_device.subscribe_event(
            "timing_clocks_fpga0",
            EventType.CHANGE_EVENT,
            change_event_callbacks["fpga0_clock"],
        )
        change_event_callbacks["fpga0_clock"].assert_change_event(Anything)
        change_event_callbacks["fpga0_clock"].assert_not_called()
        tile_simulator.simulate_health_value(
            ["timing", "clocks", "FPGA0", "JESD"], None
        )
        tile_simulator.simulate_health_value(["voltages", "DDR1_VREF"], value=None)

        time.sleep(time_to_poll_attributes + 60)
        change_event_callbacks["fpga0_clock"].assert_change_event(Anything)

        for attr in tile_device.get_attribute_list():
            if attr not in all_excluded_attribute:
                if attr in ["timing_clocks_fpga0", "voltages_ddr1_vref"]:
                    try:
                        assert (
                            tile_device[attr].quality == tango.AttrQuality.ATTR_INVALID
                        )
                    except AssertionError:
                        val = tile_device[attr].value
                        print(f"{attr=} was not in quality ATTR_INVALID {val=}")
                        pytest.fail(f"{attr=} was not in quality ATTR_INVALID {val=}")
                else:
                    try:
                        assert tile_device[attr].quality == tango.AttrQuality.ATTR_VALID
                    except AssertionError:
                        print(f"{attr=} was not in quality ATTR_VALID")
                        pytest.fail(f"{attr=} was not in quality ATTR_VALID")
        tile_simulator.simulate_health_value(
            ["timing", "clocks", "FPGA0", "JESD"], value=True
        )
        tile_simulator.simulate_health_value(["voltages", "DDR1_VREF"], value=0.60)

        time.sleep(time_to_poll_attributes)
        assert tile_device.healthState == HealthState.OK, tile_device.healthReport

    def test_attribute_reads_do_not_access_tile_hardware(
        self: TestMccsTile,
        on_tile_device: DeviceProxy,
        tile_simulator: TileSimulator,
        tile_component_manager: TileComponentManager,
        not_implemented_attributes: list[str],
    ) -> None:
        """
        Test that reading an attribute never triggers a live call to hardware.

        Attribute reads must be served entirely from the cache that the
        component manager's poll loop keeps up to date. This is because
        deployment tooling (e.g. taranta will spam these causing interference
        with observations attempting to claim the lock. Accessing hardware is
        a large overhead, when a cached value is sufficient.). This guards against
        a future attribute being added (or an existing one being changed)
        such that reading it from the Tango interface reaches into the
        tile/simulator directly, instead of from the cache.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to a device under test that has
            already been driven to the ON state, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_simulator: the backend TileSimulator that the component
            manager polls.
        :param tile_component_manager: the injected TileComponentManager.
        :param not_implemented_attributes: a fixture containing a list of
            attributes not yet implemented in tile, reading of which raises
            an exception unrelated to this test.
        """
        recorder = _TileAccessRecorder(tile_simulator)
        tile_component_manager.tile = recorder  # type: ignore[assignment]
        try:
            for attr in on_tile_device.get_attribute_list():
                if attr in not_implemented_attributes:
                    continue
                try:
                    on_tile_device.read_attribute(attr)
                except DevFailed:
                    continue
        finally:
            tile_component_manager.tile = tile_simulator

        assert not recorder.accesses_outside_poll, (
            "Reading the following attributes reached into the tile/simulator "
            "directly, instead of using the cache populated by polling: "
            f"{recorder.accesses_outside_poll}."
        )

    def test_poll_requests_hold_hardware_lock_when_accessing_tile(
        self: TestMccsTile,
        on_tile_device: DeviceProxy,
        tile_simulator: TileSimulator,
        tile_component_manager: TileComponentManager,
        poll_rate: float,
    ) -> None:
        """
        Test that every poll request accesses the tile with the lock held.

        The ADC health read used to fetch PLL status, SYSREF counters and
        SYSREF timing requirements for all 16 ADCs in a single 'ADCS' poll,
        holding the hardware lock for the whole read. It is now split into
        three separate poll requests, so the lock is claimed and released
        once per sub-group instead of once for all three. This guards that
        split (and any future poll request) by asserting that the polling
        thread never reaches into the tile/simulator without first having
        acquired ``_hardware_lock``.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to a device under test that has
            already been driven to the ON state, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_simulator: the backend TileSimulator that the component
            manager polls.
        :param tile_component_manager: the injected TileComponentManager.
        :param poll_rate: fixture yielding the poll rate the device is
            configured with.
        """
        lock_tracker = _LockHoldTracker(tile_component_manager._hardware_lock)
        tile_proxy = _LockCheckingTileProxy(tile_simulator, lock_tracker)
        original_lock = tile_component_manager._hardware_lock
        tile_component_manager._hardware_lock = lock_tracker  # type: ignore[assignment]
        tile_component_manager.tile = tile_proxy  # type: ignore[assignment]
        try:
            # This latency represents the average time to process a poll.
            latency = 0.13
            time_to_poll_all_attributes = (poll_rate + latency) * len(
                RequestIterator.INITIALISED_POLLED_ATTRIBUTES
            )
            time.sleep(time_to_poll_all_attributes)
        finally:
            tile_component_manager.tile = tile_simulator
            tile_component_manager._hardware_lock = original_lock

        assert not tile_proxy.accesses_without_lock, (
            "The polling thread accessed the tile/simulator without holding "
            f"the hardware lock for: {tile_proxy.accesses_without_lock}."
        )

    def test_healthState(
        self: TestMccsTile,
        tile_device: MccsDeviceProxy,
        tile_component_manager: unittest.mock.Mock,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test for healthState.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_component_manager: A component manager.
            (Using a TileSimulator)
        """
        assert tile_device.adminMode == AdminMode.OFFLINE

        tile_device.subscribe_event(
            "healthState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["health_state"],
        )

        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )

        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        change_event_callbacks["health_state"].assert_change_event(HealthState.UNKNOWN)
        assert tile_device.healthState == HealthState.UNKNOWN

        tile_device.adminMode = AdminMode.ONLINE
        assert tile_device.adminMode == AdminMode.ONLINE
        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.OFF)

        tile_component_manager._update_communication_state(
            CommunicationStatus.ESTABLISHED
        )
        tile_device.On()
        tile_component_manager._subrack_says_tpm_power_changed(
            "tpm1PowerState",
            PowerState.ON,
            EventType.CHANGE_EVENT,
        )
        change_event_callbacks["state"].assert_change_event(DevState.ON, lookahead=5)
        change_event_callbacks["health_state"].assert_change_event(
            HealthState.OK, lookahead=10
        )
        assert tile_device.healthState == HealthState.OK

    def test_adcPower(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        tile_component_manager: unittest.mock.Mock,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test for adcPower.

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_component_manager: A component manager.
            (Using a TileSimulator)
        """
        on_tile_device.subscribe_event(
            "adcPower",
            EventType.CHANGE_EVENT,
            change_event_callbacks["adc_power"],
        )
        change_event_callbacks["adc_power"].assert_change_event(
            list(range(1, 33)), lookahead=2
        )
        tile_component_manager._update_communication_state(
            CommunicationStatus.ESTABLISHED
        )
        tile_component_manager._adc_rms = list(range(32))
        tile_component_manager._update_component_state(
            fault=False,
            power=PowerState.ON,
        )
        tile_component_manager._update_attribute_callback(adc_rms=list(range(2, 34)))
        change_event_callbacks["adc_power"].assert_change_event(
            list(range(2, 34)), lookahead=2
        )

    def test_programming_state_kept_on_power_off(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        tile_component_manager: unittest.mock.Mock,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test that power OFF does not invalidate tileProgrammingState.

        When the TPM is unreachable, the component manager publishes "Off" just
        before it reports power OFF. The power OFF must not overwrite that value.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_component_manager: A component manager.
            (Using a TileSimulator)
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        on_tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(DevState.ON, lookahead=5)
        on_tile_device.subscribe_event(
            "tileProgrammingState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["tile_programming_state"],
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(Anything)

        tile_component_manager._update_attribute_callback(programming_state="Off")
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Off", lookahead=5
        )
        tile_component_manager._update_component_state(power=PowerState.OFF)
        change_event_callbacks["state"].assert_change_event(DevState.OFF, lookahead=5)

        change_event_callbacks["tile_programming_state"].assert_not_called()
        attr = on_tile_device.read_attribute("tileProgrammingState")
        assert attr.value == "Off"
        assert attr.quality == tango.AttrQuality.ATTR_VALID

    @pytest.mark.parametrize(
        "attribute_name",
        [
            "temperatures_board",
            "adcPower",
            "preaduLevels",
            "tileProgrammingState",
            "io_udp_interface_linkup_loss_count_fpga0",
            "timing_pll_count",
            "voltages_vm_sw_amp",
            "voltages_ddr0_vref",
            "currentTileBeamformerFrame",
            "io_f2f_interface_pll_status_fpga0_status",
            "timing_clock_managers_fpga0_status",
            "timing_clock_managers_fpga1_count",
            "io_jesd_interface_lane_error_count_fpga0",
            "io_jesd_interface_resync_count_fpga0",
            "dsp_station_beamf_status",
            "adcs_pll_status",
            "timing_pll_40g_status",
        ],
    )
    def test_archive(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        attribute_name: str,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test the archiving of tile attributes.

        As part of SKB-408, the archive rate can occur at any given cadence.
        This test checks that the timestamp changes with each read of the attribute.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param attribute_name: a string with the attribute name under test.
        """
        on_tile_device.subscribe_event(
            attribute_name,
            EventType.ARCHIVE_EVENT,
            change_event_callbacks["attribute_state"],
        )
        change_event_callbacks["attribute_state"].assert_change_event(Anything)

        random_sleep = random.randrange(1, 4) / 10
        t1 = on_tile_device.read_attribute(attribute_name).time.totime()
        time.sleep(random_sleep)
        t2 = on_tile_device.read_attribute(attribute_name).time.totime()
        assert t2 - t1 == pytest.approx(random_sleep, abs=0.04)

    def test_tile_info(
        self: TestMccsTile,
        tile_simulator: TileSimulator,
        on_tile_device: MccsDeviceProxy,
    ) -> None:
        """
        Test that we can access the `info` attribute.

        :param on_tile_device: A fixture returning a tile
            in the on state.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        """
        keys = ["hardware", "fpga_firmware", "network"]
        assert all(key in json.loads(on_tile_device.tile_info).keys() for key in keys)
        assert tile_simulator.tpm

        assert (
            json.loads(on_tile_device.tile_info)["fpga_firmware"]
            == tile_simulator.tpm.info["fpga_firmware"]
        )

    @pytest.mark.parametrize(
        ("attribute_name", "health_path", "write_value"),
        [
            (
                "timing_pps_present",
                ["timing", "pps", "present"],
                False,
            ),
            (
                "io_f2f_interface_pll_status_fpga0_status",
                ["io", "f2f_interface", "pll_status", "FPGA0"],
                (False, 0),
            ),
            (
                "io_f2f_interface_pll_status_fpga0_count",
                ["io", "f2f_interface", "pll_status", "FPGA0"],
                (True, 1),
            ),
            (
                "io_jesd_interface_qpll_status_fpga0_count",
                ["io", "jesd_interface", "qpll_status", "FPGA0"],
                (True, 1),
            ),
        ],
    )
    def test_alarmedAttribute(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        tile_component_manager: unittest.mock.Mock,
        attribute_name: str,
        health_path: list[str],
        write_value: Any,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test alarm is raised when pps is disconnected.

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param attribute_name: the name of the attribute under test
        :param health_path: the path to the monitoring point
            in the backend simulator.
        :param write_value: A value to write that we
            expect to cause an alarm.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_component_manager: A component manager.
            (Using a TileSimulator)
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        """
        on_tile_device.subscribe_event(
            attribute_name,
            EventType.CHANGE_EVENT,
            change_event_callbacks["alarm_attribute"],
        )
        change_event_callbacks["alarm_attribute"].assert_change_event(Anything)
        assert (
            on_tile_device.read_attribute(attribute_name).quality
            == AttrQuality.ATTR_VALID
        )
        tile_component_manager._update_communication_state(
            CommunicationStatus.ESTABLISHED
        )

        # Simulate an alarm event
        set_nested_value(
            tile_simulator._tile_health_structure, health_path, write_value
        )

        change_event_callbacks["alarm_attribute"].assert_change_event(Anything)
        time.sleep(1)  # Wait for attr to update.
        assert (
            on_tile_device.read_attribute(attribute_name).quality
            == AttrQuality.ATTR_ALARM
        )
        assert on_tile_device.state() == DevState.ALARM

    @pytest.mark.parametrize(
        ("attribute_name", "health_path", "converter"),
        HEALTH_ATTRIBUTE_CASES,
        ids=[case[0] for case in HEALTH_ATTRIBUTE_CASES],
    )
    def test_health_attribute_default_and_update(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        tile_simulator: TileSimulator,
        attribute_name: str,
        health_path: list[str],
        converter: Optional[Callable[[Any], Any]],
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test the default value and the update-after-poll value of a health attribute.

        For each attribute derived from the tile health structure (as per
        ``MccsTile.attribute_monitoring_point_map``), this checks that:

        1. Its value immediately after device initialisation matches the
           value computed from the simulator's default monitoring point
           (via the same converter function used in production, where
           applicable).
        2. After the underlying simulated monitoring point changes and is
           picked up by the poll loop, the attribute's value reflects the
           new, converted value.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param attribute_name: the name of the Tango attribute under test.
        :param health_path: the path to the monitoring point in the
            backend simulator's health structure.
        :param converter: the function used to convert the raw health
            structure value into the value exposed on the attribute, or
            ``None`` if the value is exposed unconverted.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        apply = converter or (lambda value: value)

        def expected_value(raw_value: Any) -> Any:
            if raw_value is None:
                return None
            if attribute_name == "dsp":
                # See _mask_unpolled_dsp_fields: this sub-field is never
                # propagated to the device for a non-last tile, regardless
                # of what the simulator's own health structure contains.
                raw_value = _mask_unpolled_dsp_fields(raw_value)
            return apply(raw_value)

        # Read the *live* simulator instance's current health structure rather
        # than the class-level TileSimulator.TILE_MONITORING_POINTS constant:
        # some monitoring points are patched away from that static default
        # during initialise() (e.g. last-tile-only DSP counters), so the live
        # instance is the reliable ground truth for "the default value".
        default_raw = copy.deepcopy(
            reduce(getitem, health_path, tile_simulator._tile_health_structure)
        )

        actual_default = on_tile_device.read_attribute(attribute_name).value
        assert _normalise_attribute_value(actual_default) == _normalise_attribute_value(
            expected_value(copy.deepcopy(default_raw))
        ), f"{attribute_name} default value did not match the simulator default"

        if default_raw is None:
            pytest.skip(
                f"{attribute_name} has no default value in this harness "
                "configuration; update-after-poll is not exercised for it."
            )

        updated_raw = _bump_health_value(copy.deepcopy(default_raw))
        if _normalise_attribute_value(
            expected_value(copy.deepcopy(updated_raw))
        ) == _normalise_attribute_value(expected_value(copy.deepcopy(default_raw))):
            # Some monitoring points (e.g. counters only introduced in later
            # bios/firmware versions) consist entirely of sub-fields that are
            # never populated in this harness configuration, so there is no
            # value we can write that would produce an observable change.
            pytest.skip(
                f"{attribute_name}'s value cannot be meaningfully changed in "
                "this harness configuration; update-after-poll is not "
                "exercised for it."
            )

        on_tile_device.subscribe_event(
            attribute_name,
            EventType.CHANGE_EVENT,
            change_event_callbacks["attribute_state"],
        )
        change_event_callbacks["attribute_state"].assert_change_event(Anything)

        tile_simulator.simulate_health_value(health_path, updated_raw)
        change_event_callbacks["attribute_state"].assert_change_event(
            _normalise_attribute_value(expected_value(copy.deepcopy(updated_raw))),
            lookahead=20,
            consume_nonmatches=True,
        )

        actual_updated = on_tile_device.read_attribute(attribute_name).value
        assert _normalise_attribute_value(actual_updated) == _normalise_attribute_value(
            expected_value(copy.deepcopy(updated_raw))
        ), f"{attribute_name} value did not reflect the simulated update"

    @pytest.mark.parametrize(
        ("attribute_name", "health_path", "expected_dtype", "raw_value", "converter"),
        UNSIGNED_COUNTER_MAX_CASES,
        ids=[case[0] for case in UNSIGNED_COUNTER_MAX_CASES],
    )
    def test_unsigned_counter_attribute_at_max_value(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        tile_simulator: TileSimulator,
        attribute_name: str,
        health_path: list[str],
        expected_dtype: tango.CmdArgType,
        raw_value: Any,
        converter: Optional[Callable[[Any], Any]],
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test that unsigned counter attributes handle their firmware maximum.

        These counters are backed by 16-bit or 32-bit unsigned firmware
        registers. They were previously declared as ``DevShort``, which
        overflowed at 32768. This checks the declared Tango type, and that
        both change events and reads carry the register maximum unchanged.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param attribute_name: the name of the Tango attribute under test.
        :param health_path: the path to the monitoring point in the
            backend simulator's health structure.
        :param expected_dtype: the Tango data type the attribute must
            be declared with.
        :param raw_value: the raw health-structure value to inject.
        :param converter: the function used to convert the raw value
            into the attribute value, or ``None`` if it is unconverted.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        assert (
            on_tile_device.get_attribute_config(attribute_name).data_type
            == expected_dtype
        )

        # The simulator only reports discarded_or_flagged_packet_count
        # for the last tile in the beamforming chain, so mark this tile as last.
        tile_simulator.set_first_last_tile(False, True)

        raw_copy = copy.deepcopy(raw_value)
        expected = converter(raw_copy) if converter is not None else raw_copy

        on_tile_device.subscribe_event(
            attribute_name,
            EventType.CHANGE_EVENT,
            change_event_callbacks["attribute_state"],
        )
        change_event_callbacks["attribute_state"].assert_change_event(Anything)

        tile_simulator.simulate_health_value(health_path, copy.deepcopy(raw_value))
        change_event_callbacks["attribute_state"].assert_change_event(
            _normalise_attribute_value(expected),
            lookahead=20,
            consume_nonmatches=True,
        )

        assert _normalise_attribute_value(
            on_tile_device.read_attribute(attribute_name).value
        ) == _normalise_attribute_value(expected)

    def test_bool_alarm_clears_when_tile_powers_off(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        tile_component_manager: unittest.mock.Mock,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test that a bool alarm does not leave device stuck in ALARM after power off.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_component_manager: A component manager.
            (Using a TileSimulator)
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        on_tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(DevState.ON)

        on_tile_device.subscribe_event(
            "timing_pps_present",
            EventType.CHANGE_EVENT,
            change_event_callbacks["pps_present"],
        )
        change_event_callbacks["pps_present"].assert_change_event(Anything)
        assert (
            on_tile_device.read_attribute("timing_pps_present").quality
            == AttrQuality.ATTR_VALID
        )

        tile_component_manager._update_communication_state(
            CommunicationStatus.ESTABLISHED
        )
        set_nested_value(
            tile_simulator._tile_health_structure,
            ["timing", "pps", "present"],
            False,
        )

        change_event_callbacks["pps_present"].assert_change_event(Anything)
        time.sleep(1)  # Wait for attr to update.
        assert (
            on_tile_device.read_attribute("timing_pps_present").quality
            == AttrQuality.ATTR_ALARM
        )
        assert on_tile_device.state() == DevState.ALARM

        tile_simulator.mock_off(lock=True)
        tile_component_manager._subrack_says_tpm_power_changed(
            "tpm1PowerState",
            PowerState.OFF,
            EventType.CHANGE_EVENT,
        )

        change_event_callbacks["state"].assert_change_event(
            DevState.OFF, lookahead=5, consume_nonmatches=True
        )
        assert (
            on_tile_device.read_attribute("timing_pps_present").quality
            == AttrQuality.ATTR_INVALID
        )
        assert on_tile_device.state() == DevState.OFF

    @pytest.mark.parametrize(
        ("attribute", "initial_value", "write_value"),
        [
            (
                "temperatures_board",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["board"],
                None,
            ),
            (
                "temperatures_fpga0",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["FPGA0"],
                None,
            ),
            (
                "temperatures_fpga1",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["FPGA1"],
                None,
            ),
            ("fpgasUnixTime", pytest.approx(TileSimulator.FPGAS_TIME), None),
            (
                "currentTileBeamformerFrame",
                TileSimulator.CURRENT_TILE_BEAMFORMER_FRAME,
                None,
            ),
            ("currentFrame", 0, None),
            ("timing_pps_delay", 12, None),
            # TODO Tests fail as np.ndarray is returned.
            (
                "channeliserRounding",
                TileSimulator.CHANNELISER_TRUNCATION,
                [2] * 512,
            ),
        ],
    )
    def test_component_attribute(  # pylint: disable=too-many-arguments
        self: TestMccsTile,
        tile_device: MccsDeviceProxy,
        tile_component_manager: TileComponentManager,
        change_event_callbacks: MockTangoEventCallbackGroup,
        attribute: str,
        initial_value: Any,
        mock_subrack_device_proxy: unittest.mock.Mock,
        write_value: Any,
    ) -> None:
        """
        Test device attributes that map through to the component.

        Thus require the component to be connected and turned on before
        a read / write can be effected.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_component_manager: the tile_component_manager fixture.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param attribute: name of the attribute under test
        :param initial_value: expected initial value of the attribute
        :param mock_subrack_device_proxy: a mock proxy to the subrack Tango
            device.
        :param write_value: value to be written as part of the test.
        """
        assert tile_device.adminMode == AdminMode.OFFLINE
        mock_subrack_device_proxy.configure_mock(tpm1PowerState=PowerState.ON)
        try:
            _ = getattr(tile_device, attribute)
            # signal-based attributes return a default value with ATTR_INVALID
            # quality before the device has received any data
            attr_data = tile_device.read_attribute(attribute)
            assert attr_data.quality == AttrQuality.ATTR_INVALID
        except DevFailed as excinfo:
            assert (
                "Communication with component is not established" in str(excinfo)
                or f"Read value for attribute {attribute} has not been updated"
                in str(excinfo)
                or (
                    "To execute this command we must be in state "
                    "'Initialised' or 'Synchronised'!"
                )
                in str(excinfo)
            )

        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        tile_device.subscribe_event(
            "tileprogrammingstate",
            EventType.CHANGE_EVENT,
            change_event_callbacks["tile_programming_state"],
        )
        change_event_callbacks["tile_programming_state"].assert_change_event("Unknown")
        assert tile_device.state() == DevState.DISABLE

        tile_device.adminMode = AdminMode.ONLINE
        assert tile_device.adminMode == AdminMode.ONLINE
        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.ON)
        # Initialise publishes Initialised and then starts acquisition while
        # writes are still rejected, so a write waits for Synchronised. A read
        # waits only for Initialised, because currentFrame counts from the sync.
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Initialised" if write_value is None else "Synchronised",
            lookahead=6,
            consume_nonmatches=True,
        )
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                if isinstance(initial_value, dict):
                    initial_value = json.dumps(initial_value)
                elif isinstance(initial_value, list):
                    initial_value = np.array(initial_value)
                    assert (getattr(tile_device, attribute) == initial_value).all()
                    break
                current_value = getattr(tile_device, attribute)
                if current_value is None:
                    # signal-based attributes return None for ATTR_INVALID quality
                    # before the first value has been pushed; retry
                    time.sleep(0.5)
                    continue
                assert current_value == initial_value
                break
            except tango.DevFailed as excinfo2:
                time.sleep(1)
                assert (
                    f"Read value for attribute {attribute} has not been updated"
                    in str(excinfo2)
                )
                continue

        if write_value is not None:
            tile_device.write_attribute(attribute, write_value)
            time.sleep(3)
            if isinstance(write_value, list):
                write_value = np.array(write_value)
                assert (getattr(tile_device, attribute) == write_value).all()
            else:
                assert getattr(tile_device, attribute) == write_value

    # pylint: disable=too-many-arguments
    @pytest.mark.parametrize(
        (
            "attribute",
            "initial_value",
            "write_value",
            "is_signal_backed",
            "component_manager_method",
        ),
        [
            (
                "voltages_mon_5v0",
                TileSimulator.TILE_MONITORING_POINTS["voltages"]["MON_5V0"],
                None,
                True,
                None,
            ),
            (
                "adcPower",
                TileSimulator.ADC_RMS,
                None,
                True,
                None,
            ),
            ("preaduLevels", PREADU_ATTENUATION, [5] * 32, True, None),
            ("staticTimeDelays", STATIC_TIME_DELAYS, [12.5] * 32, True, None),
            ("pllLocked", True, None, True, None),
            ("cspRounding", TileSimulator.CSP_ROUNDING, [3] * 384, True, None),
            ("logicalTileId", TileSimulator.TILE_ID, 5, True, "set_tile_id"),
            ("cspDestinationIp", "", "111.222.333.444", True, None),
            ("cspDestinationMac", "", "00:1A:2B:3C:4D:5E", True, None),
            ("cspDestinationPort", 0, 123, True, None),
        ],
    )
    def test_component_cached_attribute(
        self: TestMccsTile,
        tile_device: MccsDeviceProxy,
        tile_component_manager: TileComponentManager,
        change_event_callbacks: MockTangoEventCallbackGroup,
        attribute: str,
        initial_value: Any,
        mock_subrack_device_proxy: unittest.mock.Mock,
        write_value: Any,
        is_signal_backed: bool,
        component_manager_method: str | None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        Test device attributes that map through to the component.

        Thus require the component to be connected and turned on before
        a read / write can be effected.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_component_manager: The component manager for this Tile device.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param attribute: name of the attribute under test
        :param initial_value: expected initial value of the attribute
        :param mock_subrack_device_proxy: a mock proxy to the subrack Tango
            device.
        :param write_value: value to be written as part of the test.
        :param is_signal_backed: True if the attribute uses attribute_from_signal
            (returns degraded quality when unset) rather than raising DevFailed.
        :param component_manager_method: The method expected to be called as a
            result of writing to the attribute.
        :param monkeypatch: PyTest monkeypatch fixture.
        """
        max_wait: int = 24  # seconds
        tick: float = 0.1  # seconds
        assert tile_device.adminMode == AdminMode.OFFLINE
        mock_subrack_device_proxy.configure_mock(tpm1PowerState=PowerState.ON)
        # These are attributes that have an initial value set during MccsTile.__init__
        # and so they are not expected to be initially INVALID/ALARM but VALID.
        already_valid_attributes: list[str] = [
            "cspDestinationIp",
            "cspDestinationMac",
            "cspDestinationPort",
        ]
        if is_signal_backed:
            assert is_signal_backed_check(attribute)
            attr_result = tile_device.read_attribute(attribute)
            if attribute in already_valid_attributes:
                assert attr_result.quality == AttrQuality.ATTR_VALID
            else:
                assert attr_result.quality in (
                    AttrQuality.ATTR_INVALID,
                    AttrQuality.ATTR_ALARM,
                )
        else:
            assert not is_signal_backed_check(attribute)
            with pytest.raises(
                DevFailed,
                match=f"Read value for attribute {attribute} has not been updated",
            ):
                _ = getattr(tile_device, attribute)

        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        tile_device.subscribe_event(
            "tileprogrammingstate",
            EventType.CHANGE_EVENT,
            change_event_callbacks["tile_programming_state"],
        )
        change_event_callbacks["tile_programming_state"].assert_change_event("Unknown")
        assert tile_device.state() == DevState.DISABLE

        tile_device.adminMode = AdminMode.ONLINE
        assert tile_device.adminMode == AdminMode.ONLINE
        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.ON)
        tile_device.initialise()
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Initialised", lookahead=4
        )
        deadline = time.time() + max_wait
        while time.time() < deadline:
            try:
                if (
                    tile_device.read_attribute(attribute).quality
                    == tango.AttrQuality.ATTR_INVALID
                ):
                    time.sleep(tick)
                    continue
                if isinstance(initial_value, dict):
                    assert getattr(tile_device, attribute) == json.dumps(initial_value)
                elif isinstance(initial_value, list):
                    assert (
                        getattr(tile_device, attribute) == np.array(initial_value)
                    ).all()
                else:
                    assert getattr(tile_device, attribute) == pytest.approx(
                        initial_value
                    )
            except tango.DevFailed as df:
                assert (
                    f"Read value for attribute {attribute} has not been updated"
                    in str(df)
                )
                time.sleep(tick)
                continue
            break
        else:
            pytest.fail("Initial value could not be read in time.")

        # If we expect a method to be called, set a method spy so we can assert on it
        # after the write.
        method_spy = None
        if component_manager_method is not None:
            original_method = getattr(tile_component_manager, component_manager_method)
            method_spy = unittest.mock.MagicMock(wraps=original_method)
            monkeypatch.setattr(
                tile_component_manager, component_manager_method, method_spy
            )

        if write_value is not None:
            tile_device.write_attribute(attribute, write_value)
            deadline = time.time() + max_wait
            while time.time() < deadline:
                try:
                    if isinstance(write_value, list):
                        assert (
                            getattr(tile_device, attribute) == np.array(write_value)
                        ).all()
                    else:
                        assert getattr(tile_device, attribute) == write_value
                except AssertionError:
                    time.sleep(tick)
                    continue
                break
            else:
                pytest.fail("Value failed to change in time.")

        if method_spy is not None:
            if write_value is not None:
                method_spy.assert_called_once_with(write_value)
            else:
                # Maybe we don't care what was written and we just expect some method
                # to be called with no params.
                method_spy.assert_called_once()

    @pytest.mark.parametrize(
        ("attribute", "write_value", "hardware_value", "simulator_setter", "coerce"),
        [
            # The simulated hardware quantises (or only uses part of) these
            # writes, so the readback naturally differs from the written value.
            ("staticTimeDelays", [1.0] * 32, [1.25] * 32, None, None),
            ("preaduLevels", [5.1] * 32, [5.0] * 32, None, None),
            ("cspRounding", [3] + [5] * 383, [3] * 384, None, None),
            # The simulator stores these exactly as written, so make the
            # hardware latch a different value from the one written.
            (
                "phaseTerminalCount",
                5,
                4,
                "set_phase_terminal_count",
                lambda value: value - 1,
            ),
            (
                "channeliserRounding",
                [5] * 512,
                [4] * 512,
                "set_channeliser_truncation",
                lambda trunc: [value - 1 for value in trunc],
            ),
        ],
    )
    # pylint: disable=too-many-arguments
    def test_write_reports_hardware_readback(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        tile_simulator: TileSimulator,
        monkeypatch: pytest.MonkeyPatch,
        attribute: str,
        write_value: Any,
        hardware_value: Any,
        simulator_setter: str | None,
        coerce: Callable[[Any], Any] | None,
    ) -> None:
        """
        Test that a write reports the value read back from hardware.

        The written value must not be pushed straight from the software
        cache: the attribute should only ever report what the hardware
        holds, even when that differs from what was written.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to a device under test that has
            already been driven to the ON state, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_simulator: the backend TileSimulator that the component
            manager reads back from.
        :param monkeypatch: PyTest monkeypatch fixture.
        :param attribute: name of the attribute under test.
        :param write_value: value written to the attribute.
        :param hardware_value: value the hardware holds after the write.
        :param simulator_setter: name of the TileSimulator setter to patch,
            or None if the simulator already coerces the written value.
        :param coerce: function mapping the written value to the value the
            hardware latches, used with `simulator_setter`.
        """
        assert not np.array_equal(write_value, hardware_value)
        assert not np.allclose(getattr(on_tile_device, attribute), hardware_value)

        if simulator_setter is not None:
            assert coerce is not None
            original_setter = getattr(tile_simulator, simulator_setter)
            monkeypatch.setattr(
                tile_simulator,
                simulator_setter,
                lambda value: original_setter(coerce(value)),
            )

        on_tile_device.write_attribute(attribute, write_value)
        _wait_for_hardware_value(on_tile_device, attribute, hardware_value)

    def test_antennaIds(
        self: TestMccsTile,
        tile_device: MccsDeviceProxy,
    ) -> None:
        """
        Test for the antennaIds attribute.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        """
        assert np.array_equal(tile_device.antennaIds, [])
        new_ids = tuple(range(8))
        tile_device.antennaIds = new_ids
        assert tuple(tile_device.antennaIds) == new_ids

    @pytest.mark.parametrize(
        (
            "attribute_name",
            "backend_health_path",
            "backend_health_value",
            "max_alarm",
            "max_warning",
            "min_warning",
            "min_alarm",
            "resulting_health",
        ),
        [
            (
                "timing_pps_present",
                ["timing", "pps", "present"],
                False,
                None,
                None,
                None,
                None,
                HealthState.FAILED,
            ),
            (
                "io_ddr_interface_reset_counter_fpga0",
                [
                    "io",
                    "ddr_interface",
                    "reset_counter",
                    "FPGA0",
                ],
                2,
                2,
                None,
                None,
                None,
                HealthState.FAILED,
            ),
            (
                "currents_fe0_mva",
                ["currents", "FE0_mVA"],
                2.62,
                2.62,
                None,
                None,
                2.47,
                HealthState.FAILED,
            ),
            (
                "io_jesd_interface_lane_error_count_fpga0",
                [
                    "io",
                    "jesd_interface",
                    "lane_error_count",
                    "FPGA0",
                ],
                {
                    "Core0": {
                        "lane0": 0,
                        "lane1": 0,
                        "lane2": 0,
                        "lane3": 0,
                        "lane4": 0,
                        "lane5": 0,
                        "lane6": 0,
                        "lane7": 0,
                    },
                    "Core1": {
                        "lane0": 0,
                        "lane1": 0,
                        "lane2": 0,
                        "lane3": 0,
                        "lane4": 0,
                        "lane5": 0,
                        "lane6": 0,
                        "lane7": 0,
                    },
                },
                1,
                None,
                None,
                None,
                HealthState.OK,
            ),
            (
                "io_jesd_interface_lane_error_count_fpga0",
                [
                    "io",
                    "jesd_interface",
                    "lane_error_count",
                    "FPGA0",
                ],
                {
                    "Core0": {
                        "lane0": 0,
                        "lane1": 0,
                        "lane2": 0,
                        "lane3": 0,
                        "lane4": 0,
                        "lane5": 0,
                        "lane6": 0,
                        "lane7": 0,
                    },
                    "Core1": {
                        "lane0": 0,
                        "lane1": 0,
                        "lane2": 0,
                        "lane3": 0,
                        "lane4": 0,
                        "lane5": 0,
                        "lane6": 0,
                        "lane7": 1,  # count larger than 1.
                    },
                },
                1,
                None,
                None,
                None,
                HealthState.FAILED,
            ),
            (
                "currents_fe0_mva",
                ["currents", "FE0_mVA"],
                2.61,
                2.62,
                2.61,
                None,
                2.37,
                HealthState.DEGRADED,
            ),
            (
                "dsp_station_beamf_ddr_parity_error_count_fpga0",
                [
                    "dsp",
                    "station_beamf",
                    "ddr_parity_error_count",
                    "FPGA0",
                ],
                4,
                1,
                None,
                None,
                None,
                HealthState.FAILED,
            ),
            (
                "adcs_pll_status",
                ["adcs", "pll_status"],
                {
                    "ADC0": (True, True),
                    "ADC1": (True, True),
                    "ADC2": (True, True),
                    "ADC3": (True, True),
                    "ADC4": (True, True),
                    "ADC5": (True, True),
                    "ADC6": (True, True),
                    "ADC7": (True, True),
                    "ADC8": (True, True),
                    "ADC9": (True, True),
                    "ADC10": (True, True),
                    "ADC11": (True, True),
                    "ADC12": (True, True),
                    "ADC13": (True, True),
                    "ADC14": (True, True),
                    "ADC15": (True, False),
                },
                None,
                None,
                None,
                0,
                HealthState.FAILED,
            ),
            (
                "io_jesd_interface_qpll_status_fpga0_status",
                ["io", "jesd_interface", "qpll_status", "FPGA0"],
                (False, 0),
                None,
                None,
                None,
                0,
                HealthState.FAILED,
            ),
            (
                "io_jesd_interface_qpll_status_fpga0_count",
                ["io", "jesd_interface", "qpll_status", "FPGA0"],
                (True, 2),
                1,
                None,
                None,
                None,
                HealthState.FAILED,
            ),
            (
                "timing_clocks_fpga0",
                ["timing", "clocks", "FPGA0"],
                {"JESD": 1, "DDR": 1, "UDP": 1},
                None,
                None,
                None,
                0,
                HealthState.OK,
            ),
            (
                "timing_clocks_fpga0",
                ["timing", "clocks", "FPGA0"],
                {"JESD": 1, "DDR": 0, "UDP": 1},
                None,
                None,
                None,
                0,
                HealthState.FAILED,
            ),
        ],
    )
    def test_healthParams(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        attribute_name: str,
        backend_health_path: list[str],
        backend_health_value: Any,
        max_alarm: float | None,
        max_warning: float | None,
        min_warning: float | None,
        min_alarm: float | None,
        resulting_health: HealthState,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test healthState with threshold monitoring point combinations.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param attribute_name: the name of the attribute under test
        :param backend_health_path: the path to the monitoring point
            in the backend simulator.
        :param max_alarm: Attribute config max_alarm or None
        :param max_warning: Attribute config max_warning or None
        :param min_warning: Attribute config min_warning or None
        :param min_alarm: Attribute config min_alarm or None
        :param resulting_health: the expected health result.
        :param backend_health_value: A value to write that we
            expect to cause an alarm.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        """
        on_tile_device.subscribe_event(
            "HealthState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["health_state"],
        )
        change_event_callbacks["health_state"].assert_change_event(HealthState.OK)
        # Tango does not apply change detection to the first push after a
        # subscription, so the next health evaluation can repeat this value.

        # Store original config for cleanup
        original_attribute_config = on_tile_device.get_attribute_config(
            attribute_name.lower()
        )

        attribute_config = original_attribute_config
        alarm_config = attribute_config.alarms
        if max_warning is not None:
            alarm_config.max_warning = str(max_warning)
        if max_alarm is not None:
            alarm_config.max_alarm = str(max_alarm)
        if min_warning is not None:
            alarm_config.min_warning = str(min_warning)
        if min_alarm is not None:
            alarm_config.min_alarm = str(min_alarm)
        attribute_config.alarms = alarm_config
        on_tile_device.set_attribute_config(attribute_config)

        try:
            # Simulate value from ska-low-sps-tpm-api
            set_nested_value(
                tile_simulator._tile_health_structure,
                backend_health_path,
                backend_health_value,
            )

            # If we are expecting a value different from initial HealthState.OK,
            # Expect a change event.
            if resulting_health != HealthState.OK:
                change_event_callbacks["health_state"].assert_change_event(
                    resulting_health, lookahead=2, consume_nonmatches=True
                )

            assert on_tile_device.healthState == resulting_health
        finally:
            # Cleanup: Restore original attribute config
            try:
                on_tile_device.set_attribute_config(original_attribute_config)
            except tango.DevFailed:
                print(f"Failed to restore attribute config for {attribute_name}")

    def test_health_recovers_after_offline_and_missing_value(
        self: TestMccsTile,
        on_tile_device: MccsDeviceProxy,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test that a threshold-derived health survives loss of information.

        Taking the device OFFLINE, or the backend reporting no value for a
        monitoring point, should report UNKNOWN health. Once the information
        is available again, the health derived from the attribute's alarm
        thresholds should be restored, rather than defaulting to OK.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        attribute_name = "io_ddr_interface_reset_counter_fpga0"
        backend_health_path = ["io", "ddr_interface", "reset_counter", "FPGA0"]
        backend_health_value = 2

        on_tile_device.subscribe_event(
            "HealthState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["health_state"],
        )
        change_event_callbacks["health_state"].assert_change_event(HealthState.OK)
        # Tango does not apply change detection to the first push after a
        # subscription, so the next health evaluation can repeat this value.

        original_max_alarm = on_tile_device.get_attribute_config(
            attribute_name
        ).alarms.max_alarm
        attribute_config = on_tile_device.get_attribute_config(attribute_name)
        attribute_config.alarms.max_alarm = str(backend_health_value)
        on_tile_device.set_attribute_config(attribute_config)

        try:
            set_nested_value(
                tile_simulator._tile_health_structure,
                backend_health_path,
                backend_health_value,
            )
            change_event_callbacks["health_state"].assert_change_event(
                HealthState.FAILED, lookahead=2, consume_nonmatches=True
            )

            on_tile_device.adminMode = AdminMode.OFFLINE
            change_event_callbacks["health_state"].assert_change_event(
                HealthState.UNKNOWN, lookahead=4, consume_nonmatches=True
            )
            change_event_callbacks["health_state"].assert_not_called()

            on_tile_device.adminMode = AdminMode.ONLINE
            change_event_callbacks["health_state"].assert_change_event(
                HealthState.FAILED, lookahead=4, consume_nonmatches=True
            )
            change_event_callbacks["health_state"].assert_not_called()

            set_nested_value(
                tile_simulator._tile_health_structure,
                backend_health_path,
                None,
            )
            change_event_callbacks["health_state"].assert_change_event(
                HealthState.UNKNOWN, lookahead=4, consume_nonmatches=True
            )

            set_nested_value(
                tile_simulator._tile_health_structure,
                backend_health_path,
                backend_health_value,
            )
            change_event_callbacks["health_state"].assert_change_event(
                HealthState.FAILED, lookahead=4, consume_nonmatches=True
            )
            change_event_callbacks["health_state"].assert_not_called()
            assert on_tile_device.healthState == HealthState.FAILED
        finally:
            attribute_config = on_tile_device.get_attribute_config(attribute_name)
            attribute_config.alarms.max_alarm = original_max_alarm
            try:
                on_tile_device.set_attribute_config(attribute_config)
            except tango.DevFailed:
                print(f"Failed to restore attribute config for {attribute_name}")


# pylint: disable=too-many-public-methods
class TestMccsTileCommands:
    """Tests of MccsTile device commands."""

    @pytest.mark.parametrize(
        ("device_command", "arg"),
        [
            (
                "LoadPointingDelays",
                [3] + [1e-6, 2e-8] * 16,
            ),  # 2 * antennas_per_tile + 1
            (
                "ConfigureIntegratedChannelData",
                json.dumps(
                    {
                        "integration_time": 6.284,
                        "first_channel": 0,
                        "last_channel": 511,
                    }
                ),
            ),
            (
                "ConfigureIntegratedBeamData",
                json.dumps(
                    {
                        "integration_time": 3.142,
                        "first_channel": 0,
                        "last_channel": 191,
                    }
                ),
            ),
            (
                "SetLmcIntegratedDownload",
                json.dumps(
                    {
                        "mode": "1G",
                        "channel_payload_length": 4,
                        "beam_payload_length": 6,
                        "destination_ip": "10.0.1.23",
                    }
                ),
            ),
            ("ApplyCalibration", ""),
            ("ApplyPointingDelays", ""),
            ("StopIntegratedData", None),
        ],
    )
    def test_command_can_execute(
        self: TestMccsTileCommands,
        tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        device_command: str,
        arg: Any,
    ) -> None:
        """
        A very weak test for commands that are not implemented yet.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param device_command: the name of the device command under test
        :param arg: argument to the command (optional)
        """
        assert tile_device.adminMode == AdminMode.OFFLINE
        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )

        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        args = [] if arg is None else [arg]
        with pytest.raises(
            DevFailed,
            match=(
                r"Communication with component is not established\."
                r"|To execute this command we must be in state 'Synchronised'! "
                r"Tile is currently in state Unknown"
                r"|To execute this command we must be in state "
                r"'Initialised' or 'Synchronised'! "
                r"Tile is currently in state Unknown"
            ),
        ):
            _ = getattr(tile_device, device_command)(*args)

        tile_device.adminMode = AdminMode.ONLINE
        assert tile_device.adminMode == AdminMode.ONLINE

        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.OFF)
        tile_device.MockTpmOn()
        change_event_callbacks["state"].assert_change_event(DevState.ON)
        change_event_callbacks["state"].assert_not_called()

    @pytest.mark.parametrize(
        ("command_name", "command_args"),
        [
            ("Initialise", None),
            ("ReInitialise", '{"force_reprogramming": false}'),
            ("DownloadFirmware", "tests/data/Vivado_test_firmware_bitfile.bit"),
        ],
    )
    def test_long_running_commands(
        self: TestMccsTileCommands,
        tile_device: DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        command_name: str,
        command_args: Optional[str],
    ) -> None:
        """
        Test that Long Running Commands can execute.

        Here we are testing the 'Initialise', 'ReInitialise' and 'DownloadFirmware'
        commands; start acquisition is tested in 'test_StartAcquisition'

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param command_name: the name of the command to test
        :param command_args: the arguments to pass to the command under
            test.
        """
        assert tile_device.adminMode == AdminMode.OFFLINE

        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        tile_lrc_manager = LRCManager(
            tile_device,
            change_event_callbacks,
        )

        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        assert tile_device.state() == DevState.DISABLE

        tile_device.adminMode = AdminMode.ONLINE
        assert tile_device.adminMode == AdminMode.ONLINE

        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)

        change_event_callbacks["state"].assert_change_event(DevState.OFF)

        tile_lrc_manager.run_command(command_name=command_name, arguments=command_args)
        tile_lrc_manager.assert_command_queued()
        # tile_lrc_manager.assert_command_in_progress()
        tile_lrc_manager.assert_command_finished(
            status="FAILED",
            result_message_contains="Communication with component is not established",
        )
        wait_for_completed_command_to_clear_from_queue(tile_device)

        tile_device.MockTpmOn()
        change_event_callbacks["state"].assert_change_event(DevState.ON)

        tile_lrc_manager.run_command_with_checks(
            command_name, command_args, TaskStatus.IN_PROGRESS
        )
        tile_lrc_manager.assert_command_queued()
        if command_name != "DownloadFirmware":
            tile_lrc_manager.assert_command_in_progress()
        tile_lrc_manager.assert_command_finished(
            status="COMPLETED", result_code=ResultCode.OK, timeout=10
        )

    def test_StartAcquisition(
        self: TestMccsTileCommands,
        tile_device: DeviceProxy,
        tile_component_manager: TileComponentManager,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test that start acquisition can execute.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_component_manager: the tile_component_manager fixture.
        """
        assert tile_device.adminMode == AdminMode.OFFLINE

        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        tile_lrc_manager = LRCManager(
            tile_device,
            change_event_callbacks,
        )

        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        assert tile_device.state() == DevState.DISABLE

        tile_device.adminMode = AdminMode.ONLINE
        assert tile_device.adminMode == AdminMode.ONLINE

        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.OFF)

        tile_lrc_manager.run_command(
            command_name="StartAcquisition", arguments=json.dumps({"delay": 5})
        )
        tile_lrc_manager.assert_command_finished(
            status="FAILED",
            result_message_contains="Communication with component is not established",
        )

        tile_device.MockTpmOn()

        change_event_callbacks["state"].assert_change_event(DevState.ON)

        execute_lrc_to_completion(
            tile_device,
            "StartAcquisition",
            json.dumps({"delay": 5}),
        )

    def test_GetFirmwareAvailable(
        self: TestMccsTileCommands,
        off_tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test if firmware available.

        Test for:
        * GetFirmwareAvailable command
        * firmwareName attribute
        * firmwareVersion attribute

        :param off_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        # At this point, the component should be unconnected, as not turned on
        with pytest.raises(
            DevFailed,
            match=(
                "To execute this command we must be in state "
                "'Programmed', 'Initialised' or 'Synchronised'! "
            ),
        ):
            _ = off_tile_device.GetFirmwareAvailable()
        # self.turn_tile_on(off_tile_device, change_event_callbacks)
        # off_tile_device.MockTpmOn()
        # change_event_callbacks["state"].assert_change_event(DevState.ON)

        on_tile_device = turn_tile_on(off_tile_device, change_event_callbacks)

        firmware_available_str = on_tile_device.GetFirmwareAvailable()
        firmware_available = json.loads(firmware_available_str)
        assert firmware_available == TileSimulator.FIRMWARE_LIST
        assert firmware_available == TileSimulator.FIRMWARE_LIST

        firmware_name = on_tile_device.firmwareName
        assert firmware_name == TileSimulator.FIRMWARE_NAME

        major = firmware_available[0]["major"]
        minor = firmware_available[0]["minor"]
        build = firmware_available[0]["build"]

        assert on_tile_device.firmwareVersion == f"Ver.{major}.{minor} build {build}:"

    def test_DownloadFirmware(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test for DownloadFirmware.

        Also functions as the test for the isProgrammed and
        the firmwareName properties.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        bitfile = "tests/data/Vivado_test_firmware_bitfile.bit"
        execute_lrc_to_completion(
            on_tile_device,
            "DownloadFirmware",
            bitfile,
        )
        on_tile_device.UpdateAttributes()

        assert on_tile_device.isProgrammed
        assert on_tile_device.firmwareName == bitfile

    def test_MissingDownloadFirmwareFile(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test for a missing firmware download.

        Also functions as the test for the
        isProgrammed and the firmwareName properties.

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        invalid_bitfile_path = "this/folder/and/file/doesnt/exist.bit"
        existing_firmware_name = on_tile_device.firmwareName
        [[result_code], [message]] = on_tile_device.DownloadFirmware(
            invalid_bitfile_path
        )
        assert result_code == ResultCode.QUEUED
        assert "DownloadFirmware" in message.split("_")[-1]
        wait_for_completed_command_to_clear_from_queue(on_tile_device)
        completed_task = get_lrc_finished(on_tile_device, message)
        assert completed_task["status"] == "FAILED"
        assert on_tile_device.firmwareName == existing_firmware_name

    def test_GetRegisterList(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test for GetRegisterList.

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        assert on_tile_device.GetRegisterList() == list(MockTpm.REGISTER_MAP_DEFAULTS)

    def test_ReadRegister(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
    ) -> None:
        """
        Test for ReadRegister.

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        """
        register_name: str = "fpga1.pps_manager.pps_detected"
        values = on_tile_device.ReadRegister(register_name)
        assert list(values) == [MockTpm.REGISTER_MAP_DEFAULTS[register_name]]

    def test_WriteRegister_missing_register(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test for WriteRegister.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        arg = {
            "register_name": "test-reg1",
            "values": [0, 1, 2, 3],
        }
        json_arg = json.dumps(arg)
        [[result_code], [message]] = on_tile_device.WriteRegister(json_arg)
        assert result_code == ResultCode.FAILED
        assert message == "Register 'test-reg1' not present"

    def test_WriteRegister_correct(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test for WriteRegister.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        arg = {
            "register_name": "fpga1.test_generator.delay_1",
            "values": [0],
        }
        json_arg = json.dumps(arg)
        [[result_code], [message]] = on_tile_device.WriteRegister(json_arg)
        assert result_code == ResultCode.OK
        assert "WriteRegister" in message.split("_")[-1]

        for exclude_key in ["register_name", "values"]:
            bad_arg = {key: value for key, value in arg.items() if key != exclude_key}
            bad_json_arg = json.dumps(bad_arg)
            with pytest.raises(
                DevFailed,
                match=f"'{exclude_key}' is a required property",
            ):
                _ = on_tile_device.WriteRegister(bad_json_arg)

    def test_ReadAddress(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
    ) -> None:
        """
        Test for ReadAddress.

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        """
        address = 0xF
        nvalues = 10
        expected = (0,) * nvalues
        assert tuple(on_tile_device.ReadAddress([address, nvalues])) == expected

        expected = (0,)
        assert on_tile_device.ReadAddress([address]) == expected

    def test_WriteAddress(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
    ) -> None:
        """
        Test for WriteAddress.

        This is a very weak test but the
        :py:class:`~ska_low_mccs.tile.tile_hardware.TileHardwareManager`'s
        :py:meth:`~ska_low_mccs.tile.tile_hardware.TileHardwareManager.write_address`
        method is well tested.

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        """
        [[result_code], [message]] = on_tile_device.WriteAddress([20, 1, 2, 3])
        assert result_code == ResultCode.OK
        assert "WriteAddress" in message.split("_")[-1]

    def test_Configure40GCore(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
    ) -> None:
        """
        Test for.

        * Configure40GCore command
        * fortyGBDestinationIps attribute
        * fortyGBDestinationPorts attribute
        * fortyGbCoreConfigurations attribute

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        """
        config_1 = {
            "core_id": 0,
            "arp_table_entry": 0,
            "source_mac": 18687084464728,  # 10:fe:ed:08:0a:58
            "source_ip": "10.0.99.3",
            "source_port": 4000,
            "destination_ip": "10.0.98.3",
            "destination_port": 5000,
        }
        on_tile_device.Configure40GCore(json.dumps(config_1))

        config_2 = {
            "core_id": 1,
            "arp_table_entry": 1,
            "source_mac": 18687084464726,  # 10:fe:ed:08:0a:56
            "source_ip": "10.0.99.4",
            "source_port": 4001,
            "destination_ip": "10.0.98.4",
            "destination_port": 5001,
        }
        on_tile_device.Configure40GCore(json.dumps(config_2))
        assert on_tile_device.fortyGbDestinationIps[0] == "10.0.98.3"
        assert on_tile_device.fortyGbDestinationIps[5] == "10.0.98.4"
        assert on_tile_device.fortyGbDestinationPorts[0] == 5000
        assert on_tile_device.fortyGbDestinationPorts[5] == 5001

        core_configs = json.loads(on_tile_device.fortyGbCoreConfigurations)
        assert len(core_configs) == 8
        core_configs_by_id = {
            (c["core_id"], c["arp_table_entry"]): c for c in core_configs
        }
        for expected in (config_1, config_2):
            actual = core_configs_by_id[
                expected["core_id"], expected["arp_table_entry"]
            ]
            for key in (
                "core_id",
                "arp_table_entry",
                "source_mac",
                "source_ip",
                "source_port",
                "destination_ip",
                "destination_port",
            ):
                assert actual[key] == expected[key]

        arg = {
            "core_id": 0,
            "arp_table_entry": 0,
        }
        json_arg = json.dumps(arg)
        result_str = on_tile_device.Get40GCoreConfiguration(json_arg)
        result = json.loads(result_str)
        assert result["core_id"] == config_1.pop("core_id")

        arg = {
            "core_id": 3,
            "arp_table_entry": 0,
        }
        json_arg = json.dumps(arg)

        with pytest.raises(
            DevFailed, match="Invalid core id or arp table id specified"
        ):
            _ = on_tile_device.Get40GCoreConfiguration(json_arg)

        arg2 = {"mode": "10G", "payload_length": 102, "destination_ip": "10.0.1.23"}
        json_arg = json.dumps(arg2)
        on_tile_device.SetLmcDownload(json_arg)
        on_tile_device.SetLmcDownload(json_arg)

    def test_LoadCalibrationCoefficients(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test LoadCalibrationCoefficients and LoadCalibrationCoefficientsForCahnnels.

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        antenna = float(2)
        complex_coefficients = [
            [
                complex(3.4, 1.2),
                complex(2.3, 4.1),
                complex(4.6, 8.2),
                complex(6.8, 2.4),
            ]
        ]
        inp = list(itertools.chain.from_iterable(complex_coefficients))
        out = [[v.real, v.imag] for v in inp] * 5
        coefficients = [antenna] + list(itertools.chain.from_iterable(out))

        # check that it can execute without exception
        _ = on_tile_device.LoadCalibrationCoefficients(coefficients)

        with pytest.raises(DevFailed, match="ValueError"):
            _ = on_tile_device.LoadCalibrationCoefficients(coefficients[0:8])

        with pytest.raises(DevFailed, match="ValueError"):
            _ = on_tile_device.LoadCalibrationCoefficients(coefficients[0:16])

        # test the channel based version of the command
        first_channel = float(31)
        out = [[v.real, v.imag] for v in inp] * 16
        coefficients = [first_channel] + list(itertools.chain.from_iterable(out))

        # check that it can execute without exception in the channel version
        _ = on_tile_device.LoadCalibrationCoefficientsForChannels(coefficients)

        # test exception with wrong number of elements
        with pytest.raises(DevFailed, match="ValueError"):
            _ = on_tile_device.LoadCalibrationCoefficientsForChannels(
                coefficients[0:128]
            )

        # test exception with negative first channel
        coefficients[0] = float(-1)
        with pytest.raises(DevFailed, match="ValueError"):
            _ = on_tile_device.LoadCalibrationCoefficientsForChannels(coefficients)

    def test_AntennaBuffer(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        tile_component_manager: unittest.mock.Mock,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test for the AntennaBuffer commands.

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_component_manager: A component manager.
            (Using a TileSimulator)
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        # create callbacks to monitor changes in states

        # Set up the antenna buffer
        arg = {
            "mode": "NSDN",
            "ddr_start_byte_address": 256 * 1024**2,
            "max_ddr_byte_size": 512 * 1024**2,
        }
        json_arg = json.dumps(arg)

        [[result_code], [message]] = on_tile_device.SetUpAntennaBuffer(json_arg)

        tile_component_manager.set_up_antenna_buffer.assert_call(
            arg["mode"],
            arg["ddr_start_byte_address"],
            arg["max_ddr_byte_size"],
        )
        assert result_code == ResultCode.OK

        # Start the antenna buffer
        arg = {
            "antennas": [1, 9],
            "start_time": 1,
            "timestamp_capture_duration": 50,
            "continuous_mode": True,
        }
        json_arg = json.dumps(arg)

        [[_], [lrc_id]] = on_tile_device.StartAntennaBuffer(json_arg)
        wait_for_completed_command_to_clear_from_queue(on_tile_device)
        completed_task = get_lrc_finished(on_tile_device, lrc_id)
        assert completed_task["status"] == "COMPLETED"

        # Read antenna buffer
        [[_], [lrc_id]] = on_tile_device.ReadAntennaBuffer()
        wait_for_completed_command_to_clear_from_queue(on_tile_device)
        completed_task = get_lrc_finished(on_tile_device, lrc_id)
        assert completed_task["status"] == "COMPLETED"

        # Stop antenna buffer
        [[result_code], [_]] = on_tile_device.StopAntennaBuffer()

        assert result_code == ResultCode.OK

    def test_EnableDisableBeamFalgging(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        tile_component_manager: unittest.mock.Mock,
    ) -> None:
        """
        Test for Enable/Disable Beam Flagging Commands.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_component_manager: A component manager.
            (Using a TileSimulator)
        """
        values = tile_component_manager.is_station_beam_flagging_enabled
        # assert that all values are false
        assert all(not value for value in values)

        # Enable Beam Flagging
        [[result_code], [message]] = on_tile_device.EnableStationBeamFlagging()

        assert result_code == ResultCode.OK

        values = tile_component_manager.is_station_beam_flagging_enabled
        # assert that all values are true
        assert all(value for value in values)

        # Disable Beam Flagging
        [[result_code], [message]] = on_tile_device.DisableStationBeamFlagging()

        assert result_code == ResultCode.OK

        values = tile_component_manager.is_station_beam_flagging_enabled
        # assert that all values are false again
        assert all(not value for value in values)

    # @pytest.mark.parametrize("start_time", (None,))
    @pytest.mark.parametrize("duration", (None, -1))
    @pytest.mark.parametrize("channel_groups", (None, [0, 1, 4]))
    def test_start_and_stop_beamformer(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        # start_time: Optional[int],
        duration: Optional[int],
        channel_groups: Optional[list[int]],
    ) -> None:
        """
        Test for.

        * StartBeamformer command
        * StopBeamformer command
        * BeamformerRunningForChannels command
        * isBeamformerRunning attribute

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param duration: duration of time that the beamformer should run
        :param channel_groups: Channel groups started and stopped
        """
        on_tile_device.startAcquisition("{}")
        _wait_for_attribute_value(
            on_tile_device, "tileProgrammingState", "Synchronised"
        )
        start_time = None  # it used to be a parameter but only None was tested
        _wait_for_attribute_value(on_tile_device, "isBeamformerRunning", False)
        assert not on_tile_device.BeamformerRunningForChannels("{}")
        args = {
            "start_time": start_time,
            "duration": duration,
            "channel_groups": channel_groups,
        }
        [[_], [lrc_id]] = on_tile_device.StartBeamformer(json.dumps(args))
        wait_for_completed_command_to_clear_from_queue(on_tile_device)
        completed_task = get_lrc_finished(on_tile_device, lrc_id)
        assert completed_task["status"] == "COMPLETED"
        _wait_for_attribute_value(on_tile_device, "isBeamformerRunning", True)
        args = {"channel_groups": channel_groups}
        assert on_tile_device.BeamformerRunningForChannels(json.dumps(args))

        [[_], [lrc_id]] = on_tile_device.StopBeamformer(json.dumps(args))
        wait_for_completed_command_to_clear_from_queue(on_tile_device)
        completed_task = get_lrc_finished(on_tile_device, lrc_id)
        assert completed_task["status"] == "COMPLETED"
        _wait_for_attribute_value(on_tile_device, "isBeamformerRunning", False)
        assert not on_tile_device.BeamformerRunningForChannels(json.dumps(args))

    def test_start_beamformer_not_allowed_when_not_synchronised(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        tile_component_manager: TileComponentManager,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test that StartBeamformer is rejected when the tile is not Synchronised.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_component_manager: the component manager of the tile.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        on_tile_device.subscribe_event(
            "tileProgrammingState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["tile_programming_state"],
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Synchronised"
        )
        # The tile starts acquisition at the end of initialisation, so publish
        # Initialised directly to get a tile that is not Synchronised.
        tile_component_manager._update_attribute_callback(
            programming_state="Initialised"
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Initialised"
        )
        with pytest.raises(
            DevFailed,
            match=(
                r"To execute this command we must be in state 'Synchronised'! "
                r"Tile is currently in state Initialised"
            ),
        ):
            on_tile_device.StartBeamformer("{}")
        assert not on_tile_device.isBeamformerRunning

    def test_configure_beamformer(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
    ) -> None:
        """
        Test for.

        ConfigureStationBeamformer
        SetBeamFormerRegions
        beamformerTable attribute

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        """
        on_tile_device.ConfigureStationBeamformer(
            json.dumps(
                {
                    "start_channel": 2,
                    "n_channels": 8,
                    "is_first": True,
                    "is_last": False,
                }
            )
        )
        time.sleep(3)
        table = list(on_tile_device.beamformerTable)
        expected = [2, 0, 0, 0, 0, 0, 0] + [0, 0, 0, 0, 0, 0, 0] * 47
        assert table == expected

        on_tile_device.SetBeamFormerRegions([2, 8, 5, 3, 8, 1, 1, 101])
        time.sleep(3)
        table = list(on_tile_device.beamformerTable)
        expected = [2, 5, 3, 8, 1, 1, 101] + [0, 0, 0, 0, 0, 0, 0] * 47
        assert table == expected

    def test_send_data_samples(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test for various flavors of SendDataSamples.

        Also tests:
        CheckPendingDataRequests
        StopDataTransmission

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        wait_for_completed_command_to_clear_from_queue(on_tile_device)
        on_tile_device.subscribe_event(
            "tileProgrammingState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["tile_programming_state"],
        )
        # The tile starts acquisition at the end of initialisation.
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Synchronised"
        )
        args = [
            {"data_type": "raw", "sync": True, "seconds": 6.7},
            {
                "data_type": "channel",
                "n_samples": 4,
                "first_channel": 7,
                "last_channel": 234,
            },
            {"data_type": "beam", "seconds": 0.5},
            {
                "data_type": "narrowband",
                "frequency": 150e6,
                "round_bits": 6,
                "n_samples": 128,
                "seconds": 0.5,
            },
        ]
        for arg in args:
            time.sleep(0.1)
            json_arg = json.dumps(arg)
            [[result_code], [message]] = on_tile_device.SendDataSamples(json_arg)
            assert result_code == ResultCode.OK

        _wait_for_attribute_value(on_tile_device, "pendingDataRequests", False)
        json_arg = json.dumps(
            {"data_type": "channel_continuous", "channel_id": 2, "n_samples": 4}
        )
        [[result_code], [message]] = on_tile_device.SendDataSamples(json_arg)
        assert result_code == ResultCode.OK
        _wait_for_attribute_value(on_tile_device, "pendingDataRequests", True)
        on_tile_device.StopDataTransmission()
        _wait_for_attribute_value(on_tile_device, "pendingDataRequests", False)

        invalid_channel_range_args = [
            {"data_type": "channel", "first_channel": 0, "last_channel": 512},
            {"data_type": "channel", "first_channel": -1, "last_channel": 511},
            {"data_type": "channel", "first_channel": 511, "last_channel": 0},
        ]
        error_matches = [
            "512 is greater than the maximum of 511",
            "-1 is less than the minimum of 0",
            r"last channel \(0\) cannot be less than first channel \(511\)",
        ]
        for arg, error_match in zip(invalid_channel_range_args, error_matches):
            time.sleep(0.1)
            json_arg = json.dumps(arg)
            with pytest.raises(DevFailed, match=error_match):
                on_tile_device.SendDataSamples(json_arg)

    def test_configure_test_generator(
        self: TestMccsTileCommands,
        tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test for various flavors of TestGenerator signals.

        Also tests:
        TestGeneratorActive

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        assert tile_device.adminMode == AdminMode.OFFLINE
        tile_device.subscribe_event(
            "tileProgrammingState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["tile_programming_state"],
        )

        tile_device.adminMode = AdminMode.ENGINEERING
        assert tile_device.adminMode == AdminMode.ENGINEERING
        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.OFF)
        tile_device.MockTpmOn()
        change_event_callbacks["state"].assert_change_event(DevState.ON)
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Initialised", lookahead=6, consume_nonmatches=True
        )
        # The tile starts acquisition at the end of initialisation.
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Synchronised"
        )
        change_event_callbacks["tile_programming_state"].assert_not_called()
        args = [
            {
                "tone_frequency": 100e6,
                "tone_amplitude": 0.5,
                "tone_2_frequency": 100e6,
                "tone_2_amplitude": 0.5,
                "noise_amplitude": 0.3,
                "pulse_frequency": 5,
                "pulse_amplitude": 0.2,
                "adc_channels": [1, 2, 3, 14],
            },
            {
                "tone_frequency": 100e6,
                "tone_amplitude": 0.5,
            },
            {"noise_amplitude": 1.0},
        ]
        for arg in args:
            tile_device.loggingLevel = 5
            tile_device.ConfigureTestGenerator(json.dumps(arg))
            assert tile_device.testGeneratorActive is True
            tile_device.ConfigureTestGenerator("{}")
            assert tile_device.testGeneratorActive is False
            tile_device.loggingLevel = 3
        with pytest.raises(DevFailed, match="8 is greater than the maximum of 7"):
            tile_device.ConfigureTestGenerator(json.dumps({"pulse_frequency": 8}))

    @pytest.mark.parametrize(
        ("param", "expect_failure"),
        [
            (
                {
                    "stage": "jesd",
                    "pattern": list(range(1024)),
                    "adders": list(range(32)),
                    "ramp1": {"polarisation": -1},
                    "ramp2": {"polarisation": 0},
                },
                False,
            ),
            ({"stage": "invalid_stage"}, True),
            ({"ramp1": "invalid_key"}, True),
            ({"ramp1": {"polarisation": -1}}, False),
            ({"ramp1": {"polarisation": 10}}, True),
            ({"ramp1": {"invalid_key": -1}}, True),
            ({"ramp2": {"invalid_key": -1}}, True),
            ({"pattern": []}, True),
            ({"pattern": list(range(1025))}, True),
            ({"adders": list(range(31))}, True),
            ({"adders": list(range(33))}, True),
            ({"shift": -1}, True),
            ({"zero": 70000}, True),
        ],
    )
    def test_configure_pattern_generator(
        self: TestMccsTileCommands,
        tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        param: dict,
        expect_failure: bool,
    ) -> None:
        """
        Test for various args to the pattern generator.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param param: A dictionary with the parameter.
        :param expect_failure: True if we expect a failure
        """
        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
        assert tile_device.adminMode == AdminMode.OFFLINE
        tile_device.subscribe_event(
            "tileProgrammingState",
            EventType.CHANGE_EVENT,
            change_event_callbacks["tile_programming_state"],
        )

        tile_device.adminMode = AdminMode.ENGINEERING
        assert tile_device.adminMode == AdminMode.ENGINEERING
        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.OFF)
        tile_device.MockTpmOn()
        change_event_callbacks["state"].assert_change_event(DevState.ON)
        # Increased lookahead as we may get additional None/Off depending on timing.
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Initialised", lookahead=8, consume_nonmatches=True
        )
        default_parameters = {
            "stage": "jesd",
            "pattern": list(range(1024)),
            "adders": list(range(32)),
            "start": True,
            "shift": 0,
            "zero": 0,
        }
        default_parameters.update(param)

        if expect_failure:
            with pytest.raises(
                DevFailed, match="ska_tango_base.faults.ValidateJSONArgsError"
            ):
                tile_device.ConfigurePatternGenerator(json.dumps(default_parameters))
        else:
            tile_device.ConfigurePatternGenerator(json.dumps(default_parameters))

    def test_get_arp_table(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
    ) -> None:
        """
        Test that GetArpTable returns a result.

        :param on_tile_device: fixture that provides a
        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        """
        on_tile_device.GetArpTable()

    def test_set_firmware_temperature_thresholds(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test we can set the temperature threshold to trigger a simulated overheating.

        This test checks the following:
        - The ``SetFirmwareTemperatureThresholds`` an EngineeringMode command.
        - This command cannot be called with a threshold above 50.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        # This method must be used in ENGINEERING MODE
        assert on_tile_device.adminMode == AdminMode.ONLINE
        print(f"{on_tile_device.firmwareTemperatureThresholds=}")
        board_alarm_threshold = json.loads(
            on_tile_device.firmwareTemperatureThresholds
        )["board_alarm_threshold"]
        assert board_alarm_threshold == 90.0

        with pytest.raises(DevFailed):
            on_tile_device.firmwareTemperatureThresholds = json.dumps(
                {"board_alarm_threshold": 92.0}
            )

        on_tile_device.adminMode = AdminMode.ENGINEERING
        time.sleep(1)
        on_tile_device.subscribe_event(
            "alarms_temperature_alm",
            EventType.CHANGE_EVENT,
            change_event_callbacks["alarms"],
        )
        change_event_callbacks["alarms"].assert_change_event(Anything)
        with pytest.raises(DevFailed):
            # Setting a threshold to high
            on_tile_device.firmwareTemperatureThresholds = json.dumps(
                {
                    "board_alarm_threshold": 60,
                    "fpga1_alarm_threshold": 60,
                    "fpga2_alarm_threshold": 60,
                }
            )

        on_tile_device.firmwareTemperatureThresholds = json.dumps(
            {
                "board_alarm_threshold": 30,
                "fpga1_alarm_threshold": 30,
                "fpga2_alarm_threshold": 30,
            }
        )

        final_board_alarm_threshold = json.loads(
            on_tile_device.firmwareTemperatureThresholds
        )["board_alarm_threshold"]

        assert final_board_alarm_threshold != board_alarm_threshold
        assert final_board_alarm_threshold == 30
        # The simulated overheating event should raise an ALARM on
        # the device.
        change_event_callbacks["alarms"].assert_change_event(2, lookahead=2)
        assert on_tile_device.state() == tango.DevState.ALARM

    def test_get_voltage_warning_thresholds(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        voltage_warning_thresholds: dict[str, dict[str, float]],
    ) -> None:
        """
        Test we can get the voltage thresholds.

        This test checks the following:
            * Check we can get all thresholds at once and are as expected.
            * Check we can get each threshold individually and are as expected.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param voltage_warning_thresholds: A dictionary with the expected
            voltage warning thresholds.
        """
        # Happy paths.
        thresholds = json.loads(on_tile_device.firmwareVoltageThresholds)
        assert thresholds == voltage_warning_thresholds

    def test_set_voltage_warning_thresholds(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        updated_voltage_warning_thresholds: dict[str, float],
    ) -> None:
        """
        Test we can get the voltage thresholds.

        This test checks the following:
            * Check we can get all thresholds at once and are as expected.
            * Check we can get each threshold individually and are as expected.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param updated_voltage_warning_thresholds: A dictionary with the
            updated voltage warning thresholds.
        """
        # Happy paths.
        on_tile_device.adminMode = 2
        # Happy paths.
        on_tile_device.firmwareVoltageThresholds = json.dumps(
            updated_voltage_warning_thresholds
        )
        assert on_tile_device.firmwareVoltageThresholds == json.dumps(
            updated_voltage_warning_thresholds
        )

        # Unhappy paths.
        # Incorrect key
        with pytest.raises(expected_exception=DevFailed):
            on_tile_device.firmwareVoltageThresholds = json.dumps(
                {
                    "FOO_min_alarm_threshold": 0.0,
                    "FOO_max_alarm_threshold": 65.535,
                    "BAR_min_alarm_threshold": 0.0,
                    "BAR_max_alarm_threshold": 65.535,
                }
            )

        # Unhappy paths.
        # No min thr supplied
        with pytest.raises(DevFailed):
            on_tile_device.firmwareVoltageThresholds = json.dumps(
                {
                    "MGT_AVCC_max_alarm_threshold": 65.535,
                }
            )
        # No max thr supplied
        with pytest.raises(DevFailed):
            on_tile_device.firmwareVoltageThresholds = json.dumps(
                {
                    "MGT_AVCC_min_alarm_threshold": 0.0,
                }
            )

    # current v
    def test_get_current_warning_thresholds(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        current_warning_thresholds: dict[str, dict[str, float]],
    ) -> None:
        """
        Test we can get the current thresholds.

        This test checks the following:
            * Check we can get all thresholds at once and are as expected.
            * Check we can get each threshold individually and are as expected.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param current_warning_thresholds: A dictionary with the expected
            current warning thresholds.
        """
        # Happy paths.
        thresholds = json.loads(on_tile_device.firmwareCurrentThresholds)
        assert thresholds == current_warning_thresholds

    def test_set_current_warning_thresholds(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        updated_current_warning_thresholds: dict[str, dict[str, float]],
    ) -> None:
        """
        Test we can get the current thresholds.

        This test checks the following:
            * Check we can get all thresholds at once and are as expected.
            * Check we can get each threshold individually and are as expected.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param updated_current_warning_thresholds: A dictionary with the
            updated current warning thresholds.
        """
        on_tile_device.adminMode = 2
        # Happy paths.
        on_tile_device.firmwareCurrentThresholds = json.dumps(
            updated_current_warning_thresholds
        )
        assert on_tile_device.firmwareCurrentThresholds == json.dumps(
            updated_current_warning_thresholds
        )

        # Unhappy paths.
        # Incorrect key
        with pytest.raises(expected_exception=DevFailed):
            on_tile_device.firmwareCurrentThresholds = json.dumps(
                {
                    "FOO1_min_alarm_threshold": 0.0,
                    "FOO1_max_alarm_threshold": 65.535,
                    "FOO2_min_alarm_threshold": 0.0,
                    "FOO3_max_alarm_threshold": 65.535,
                }
            )

        # No min thr supplied
        with pytest.raises(DevFailed):
            on_tile_device.firmwareCurrentThresholds = json.dumps(
                {
                    "FE0_mVA_max_alarm_threshold": 65.535,
                }
            )
        # No max thr supplied
        with pytest.raises(DevFailed):
            on_tile_device.firmwareCurrentThresholds = json.dumps(
                {
                    "FE0_mVA_min_alarm_threshold": 0.0,
                }
            )

    def test_get_set_rfi_factor(
        self: TestMccsTileCommands, on_tile_device: MccsDeviceProxy
    ) -> None:
        """
        Test we can set and get the RFI factor.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        """
        initial_rfi_factor = on_tile_device.broadbandRfiFactor
        assert isinstance(initial_rfi_factor, float)  # No assumption on initial value
        on_tile_device.SetBroadbandRfiFactor(2.5)
        while on_tile_device.broadbandRfiFactor == initial_rfi_factor:
            time.sleep(0.1)
        assert on_tile_device.broadbandRfiFactor == 2.5
        on_tile_device.SetBroadbandRfiFactor(initial_rfi_factor)
        while on_tile_device.broadbandRfiFactor == 2.5:
            time.sleep(0.1)
        assert on_tile_device.broadbandRfiFactor == initial_rfi_factor

    def test_enable_disable_rfi_blanking(
        self: TestMccsTileCommands, on_tile_device: MccsDeviceProxy
    ) -> None:
        """
        Test we can enable and disable RFI blanking.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        """
        initial_blanked_antennas = on_tile_device.rfiBlankingEnabledAntennas
        assert initial_blanked_antennas.tolist() == []

        [rc], [_] = on_tile_device.EnableBroadbandRfiBlanking([1, 3, 5])
        assert rc == ResultCode.OK

        while on_tile_device.rfiBlankingEnabledAntennas.tolist() == []:
            time.sleep(0.1)
        assert on_tile_device.rfiBlankingEnabledAntennas.tolist() == [1, 3, 5]

        [rc], [_] = on_tile_device.DisableBroadbandRfiBlanking([3])
        assert rc == ResultCode.OK
        while on_tile_device.rfiBlankingEnabledAntennas.tolist() == [1, 3, 5]:
            time.sleep(0.1)
        assert on_tile_device.rfiBlankingEnabledAntennas.tolist() == [1, 5]

        [rc], [_] = on_tile_device.DisableBroadbandRfiBlanking([1, 5])
        assert rc == ResultCode.OK
        while on_tile_device.rfiBlankingEnabledAntennas.tolist() == [1, 5]:
            time.sleep(0.1)
        assert on_tile_device.rfiBlankingEnabledAntennas.tolist() == []

    @staticmethod
    def _emit_empty_rfi_blanking_while_polled(
        tile_device: MccsDeviceProxy,
        tile_component_manager: unittest.mock.Mock,
    ) -> None:
        """
        Reproduce rfiBlankingEnabledAntennas being emitted empty while polled.

        Mirrors a deployment with stale polling config in the Tango DB: the
        attribute is INVALID before polling starts, then the config read emits
        an empty list, which Tango refuses in the polling buffer.

        :param tile_device: a proxy to the tile device under test.
        :param tile_component_manager: the tile component manager.
        """
        tile_component_manager._update_attribute_callback(
            rfi_blanking_enabled_antennas=None
        )
        deadline = time.time() + 5
        while (
            tile_device.read_attribute("rfiBlankingEnabledAntennas").quality
            != AttrQuality.ATTR_INVALID
        ):
            assert time.time() < deadline, "Attribute never went INVALID"
            time.sleep(0.1)

        tile_device.poll_attribute("rfiBlankingEnabledAntennas", 1000)
        tile_component_manager._update_attribute_callback(
            rfi_blanking_enabled_antennas=[]
        )

    def test_polled_empty_rfi_blanking_does_not_affect_health(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        tile_component_manager: unittest.mock.Mock,
    ) -> None:
        """
        Test that an empty, polled rfiBlankingEnabledAntennas keeps health OK.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_component_manager: A component manager.
            (Using a TileSimulator)
        """
        assert on_tile_device.healthState == HealthState.OK
        self._emit_empty_rfi_blanking_while_polled(
            on_tile_device, tile_component_manager
        )
        time.sleep(2)  # Allow health to re-evaluate.
        assert on_tile_device.healthState == HealthState.OK, on_tile_device.healthReport

    @pytest.mark.xfail(
        strict=True,
        reason=(
            "ska-tango-base on_emission raises filling the polling buffer with an "
            "empty spectrum before caching the value, leaving it stale/INVALID."
        ),
    )
    def test_polled_empty_rfi_blanking_is_valid(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
        tile_component_manager: unittest.mock.Mock,
    ) -> None:
        """
        Test that an empty, polled rfiBlankingEnabledAntennas reads as valid.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_component_manager: A component manager.
            (Using a TileSimulator)
        """
        self._emit_empty_rfi_blanking_while_polled(
            on_tile_device, tile_component_manager
        )
        deadline = time.time() + 5
        while (
            on_tile_device.read_attribute("rfiBlankingEnabledAntennas").quality
            != AttrQuality.ATTR_VALID
        ):
            assert time.time() < deadline, "Attribute stuck ATTR_INVALID"
            time.sleep(0.1)

    def test_read_rfi(
        self: TestMccsTileCommands, on_tile_device: MccsDeviceProxy
    ) -> None:
        """
        Test we can read RFI.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        """
        initial_rfi = on_tile_device.ReadBroadbandRfi(list(range(16)))
        assert len(initial_rfi) == 16 * 2
        on_tile_device.ClearBroadbandRfi()
        cleared_rfi = on_tile_device.ReadBroadbandRfi(list(range(16))).tolist()
        assert cleared_rfi == [0] * 16 * 2

    @pytest.mark.parametrize(
        ("cmd_name"),
        [
            ("EnableBroadbandRfiBlanking"),
            ("DisableBroadbandRfiBlanking"),
        ],
    )
    def test_enable_disable_rfi_command_input_validation(
        self: TestMccsTileCommands, on_tile_device: MccsDeviceProxy, cmd_name: str
    ) -> None:
        """
        Test RFI command input validation.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param cmd_name: Name of the command to test.
        """
        [rc], [msg] = on_tile_device.command_inout(cmd_name, list(range(17)))
        assert rc == ResultCode.REJECTED
        assert msg == "Cannot specify more than 16 antennas"

        [rc], [msg] = on_tile_device.command_inout(cmd_name, [1, 4, 6, -1])
        assert rc == ResultCode.REJECTED
        assert msg == "Antenna IDs must be between 0 and 15"

        [rc], [msg] = on_tile_device.command_inout(cmd_name, [2, 3, 15, 16])
        assert rc == ResultCode.REJECTED
        assert msg == "Antenna IDs must be between 0 and 15"

    @pytest.mark.parametrize(
        ("cmd_name"),
        [
            ("ReadBroadbandRfi"),
        ],
    )
    def test_read_max_rfi_command_input_validation(
        self: TestMccsTileCommands, on_tile_device: MccsDeviceProxy, cmd_name: str
    ) -> None:
        """
        Test RFI command input validation.

        :param on_tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param cmd_name: Name of the command to test.
        """
        with pytest.raises(DevFailed, match="Cannot specify more than 16 antennas"):
            on_tile_device.command_inout(cmd_name, list(range(17)))

        with pytest.raises(DevFailed, match="Antenna IDs must be between 0 and 15"):
            on_tile_device.command_inout(cmd_name, [1, 4, 6, -1])

        with pytest.raises(DevFailed, match="Antenna IDs must be between 0 and 15"):
            on_tile_device.command_inout(cmd_name, [2, 3, 15, 16])

    def test_set_csp_download_updates_dst_ip_attributes(
        self: TestMccsTileCommands,
        on_tile_device: MccsDeviceProxy,
    ) -> None:
        """
        Test that SetCspDownload updates dstip40gfpga1/2 and fires change events.

        :param on_tile_device: device proxy to the MccsTile under test.
        """
        dst_ip_cb = MockTangoEventCallbackGroup(
            "dstip40gfpga1",
            "dstip40gfpga2",
            timeout=9.0,
        )
        on_tile_device.subscribe_event(
            "dstip40gfpga1", EventType.CHANGE_EVENT, dst_ip_cb["dstip40gfpga1"]
        )
        on_tile_device.subscribe_event(
            "dstip40gfpga2", EventType.CHANGE_EVENT, dst_ip_cb["dstip40gfpga2"]
        )
        dst_ip_cb["dstip40gfpga1"].assert_change_event(Anything)
        dst_ip_cb["dstip40gfpga2"].assert_change_event(Anything)

        dst_ip_1 = "10.130.0.10"
        dst_ip_2 = "10.130.0.11"
        on_tile_device.SetCspDownload(
            json.dumps(
                {
                    "destination_ip_1": dst_ip_1,
                    "destination_ip_2": dst_ip_2,
                    "is_last": False,
                }
            )
        )

        assert on_tile_device.dstip40gfpga1 == dst_ip_1
        assert on_tile_device.dstip40gfpga2 == dst_ip_2
        dst_ip_cb["dstip40gfpga1"].assert_change_event(dst_ip_1)
        dst_ip_cb["dstip40gfpga2"].assert_change_event(dst_ip_2)


class TestDataBaseInteraction:
    """
    Class containing tests for interactions with the database.

    By overriding fixtures:

    - db_temperature_thresholds
    - db_voltage_thresholds
    - db_current_thresholds

    to have some initial value different from the simulator,
    we ensure that we are entering a fault due to threshold
    configuration missmatch.
    """

    @pytest.fixture(name="db_temperature_thresholds")
    def db_temperature_thresholds_fixture(
        self: TestDataBaseInteraction,
    ) -> dict[str, list[str]]:
        """
        Return a dictionary containing the db values.

        :returns: a dictionary containing the db values.
        """
        return {"fpga1_alarm_threshold": ["49.5"]}

    @pytest.fixture(name="db_voltage_thresholds")
    def db_voltage_thresholds_fixture(
        self: TestDataBaseInteraction,
    ) -> dict[str, list[str]]:
        """
        Return a dictionary containing the db values.

        :returns: a dictionary containing the db values.
        """
        return {
            "MGT_AVCC_min_alarm_threshold": ["0.1"],
            "MGT_AVCC_max_alarm_threshold": ["60.8"],
        }

    @pytest.fixture(name="db_current_thresholds")
    def db_current_thresholds_fixture(
        self: TestDataBaseInteraction,
    ) -> dict[str, list[str]]:
        """
        Return a dictionary containing the db values.

        :returns: a dictionary containing the db values.
        """
        return {
            "FE0_mVA_min_alarm_threshold": ["1.1"],
            "FE0_mVA_max_alarm_threshold": ["4.8"],
        }

    def test_tile_enters_fault_on_startup(
        self: TestDataBaseInteraction,
        tile_device: MccsDeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test for healthParams attributes.

        :param tile_device: the Tile Tango device under test.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(
            attribute_value=DevState.DISABLE
        )

        tile_device.adminMode = 0
        change_event_callbacks["state"].assert_change_event(
            attribute_value=DevState.OFF,
            lookahead=2,
            consume_nonmatches=True,
        )
        tile_device.on()
        tile_device.MockTpmOn()
        change_event_callbacks["state"].assert_change_event(
            DevState.FAULT, lookahead=2, consume_nonmatches=True
        )
        change_event_callbacks["state"].assert_not_called()

    def test_we_can_recover_from_fault(
        self: TestDataBaseInteraction,
        tile_device: MccsDeviceProxy,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test by setting the hardware back to db values we recover state.

        :param tile_device: the Tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(
            attribute_value=DevState.DISABLE
        )
        tile_device.adminMode = 0
        change_event_callbacks["state"].assert_change_event(
            attribute_value=DevState.OFF,
            lookahead=2,
            consume_nonmatches=True,
        )
        tile_device.on()
        tile_device.MockTpmOn()
        change_event_callbacks["state"].assert_change_event(
            DevState.FAULT, lookahead=2, consume_nonmatches=True
        )
        change_event_callbacks["state"].assert_not_called()
        tile_device.adminMode = 2
        tile_device.firmwareTemperatureThresholds = json.dumps(
            {"fpga1_alarm_threshold": 49.5}
        )
        change_event_callbacks["state"].assert_not_called()
        tile_device.firmwareVoltageThresholds = json.dumps(
            {"MGT_AVCC_min_alarm_threshold": 0.1, "MGT_AVCC_max_alarm_threshold": 60.8}
        )
        change_event_callbacks["state"].assert_not_called()
        tile_device.firmwareCurrentThresholds = json.dumps(
            {"FE0_mVA_min_alarm_threshold": 1.1, "FE0_mVA_max_alarm_threshold": 4.8}
        )
        change_event_callbacks["state"].assert_change_event(DevState.ON)

        tile_mon = tile_simulator.tpm_monitor
        # Simulate drift. Hypothetical to test UpdateThresholdCache
        tile_mon.get_current_warning_thresholds = (  # type: ignore[assignment]
            unittest.mock.Mock(
                return_value={
                    "FE0_mVA": {"min": 1, "max": 5},
                    "FE1_mVA": {"min": 1, "max": 5},
                }
            )
        )
        tile_device.UpdateThresholdCache()
        change_event_callbacks["state"].assert_change_event(DevState.FAULT)
        change_event_callbacks["state"].assert_not_called()

    def test_inablity_to_recover_from_fault_due_to_rounding_error(
        self: TestDataBaseInteraction,
        tile_device: MccsDeviceProxy,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test fault when firmware missmatch db due to firmware rounding.

        :param tile_device: the Tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(
            attribute_value=DevState.DISABLE
        )
        tile_device.adminMode = 0
        change_event_callbacks["state"].assert_change_event(
            attribute_value=DevState.OFF,
            lookahead=2,
            consume_nonmatches=True,
        )
        tile_device.on()
        tile_device.MockTpmOn()
        change_event_callbacks["state"].assert_change_event(
            DevState.FAULT, lookahead=2, consume_nonmatches=True
        )
        change_event_callbacks["state"].assert_not_called()
        tile_device.adminMode = 2
        tile_device.firmwareTemperatureThresholds = json.dumps(
            {"fpga1_alarm_threshold": 49.5}
        )
        change_event_callbacks["state"].assert_not_called()
        tile_device.firmwareVoltageThresholds = json.dumps(
            {"MGT_AVCC_min_alarm_threshold": 0.1, "MGT_AVCC_max_alarm_threshold": 60.8}
        )
        change_event_callbacks["state"].assert_not_called()

        tile_mon = tile_simulator.tpm_monitor
        # lets say we have unexpected fw rounding
        tile_mon.get_current_warning_thresholds = (  # type: ignore[assignment]
            unittest.mock.Mock(return_value={"min": 1, "max": 5})
        )

        tile_device.firmwareCurrentThresholds = json.dumps(
            {"FE0_mVA_min_alarm_threshold": 1.1, "FE0_mVA_max_alarm_threshold": 4.8}
        )
        change_event_callbacks["state"].assert_not_called()

    def test_recover_by_unsetting_database(
        self: TestDataBaseInteraction,
        tile_device: MccsDeviceProxy,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test db/firmware missmatched are ignored by unsetting db.

        :param tile_device: the Tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        tile_device.subscribe_event(
            "state",
            EventType.CHANGE_EVENT,
            change_event_callbacks["state"],
        )
        change_event_callbacks["state"].assert_change_event(
            attribute_value=DevState.DISABLE
        )
        tile_device.adminMode = 0
        change_event_callbacks["state"].assert_change_event(
            attribute_value=DevState.OFF,
            lookahead=2,
            consume_nonmatches=True,
        )
        tile_device.on()
        tile_device.MockTpmOn()
        change_event_callbacks["state"].assert_change_event(
            DevState.FAULT, lookahead=2, consume_nonmatches=True
        )
        change_event_callbacks["state"].assert_not_called()
        tile_device.adminMode = 2

        tpm_mon = tile_simulator.tpm_monitor
        # mocking method to assert not called when unsetting.
        tpm_mon.set_current_warning_thresholds = (  # type: ignore[assignment]
            unittest.mock.Mock()
        )
        tpm_mon.set_voltage_warning_thresholds = (  # type: ignore[assignment]
            unittest.mock.Mock()
        )
        tpm_mon.set_tpm_temperature_thresholds = (  # type: ignore[assignment]
            unittest.mock.Mock()
        )

        tile_device.firmwareTemperatureThresholds = json.dumps(
            {"fpga1_alarm_threshold": "Undefined"}
        )
        tile_simulator.tpm_monitor.set_tpm_temperature_thresholds.assert_not_called()
        change_event_callbacks["state"].assert_not_called()
        tile_device.firmwareVoltageThresholds = json.dumps(
            {
                "MGT_AVCC_min_alarm_threshold": "Undefined",
                "MGT_AVCC_max_alarm_threshold": "Undefined",
            }
        )
        tile_simulator.tpm_monitor.set_voltage_warning_thresholds.assert_not_called()
        change_event_callbacks["state"].assert_not_called()

        tile_device.firmwareCurrentThresholds = json.dumps(
            {
                "FE0_mVA_min_alarm_threshold": "Undefined",
                "FE0_mVA_max_alarm_threshold": "Undefined",
            }
        )
        tile_simulator.tpm_monitor.set_current_warning_thresholds.assert_not_called()
        change_event_callbacks["state"].assert_change_event(DevState.ON)


class TestOldHealth:
    """Class containing tests for the old deprecated health model."""

    @pytest.fixture(name="use_attribute_for_health")
    def use_attribute_for_health_fixture(self: TestOldHealth) -> bool:
        """
        Return a bool representing is attributes are used in health.

        :returns: True if we want to make use of attributes in
            health
        """
        return False

    @pytest.mark.parametrize(
        ("expected_init_params", "new_params"),
        [
            pytest.param(
                TileData.DEFAULT_MONITORING_POINTS,
                {
                    "temperatures": {"board": {"max": 70}},
                    "timing": {"clocks": {"FPGA0": {"JESD": False}}},
                },
                id="Check temperature and timing values and check new values",
            ),
            pytest.param(
                TileData.DEFAULT_MONITORING_POINTS,
                {
                    "currents": {"FE0_mVA": {"max": 25}},
                    "io": {
                        "jesd_interface": {
                            "lane_error_count": {"FPGA0": {"Core0": {"lane3": 2}}}
                        }
                    },
                },
                id="Change current and io values and check new values",
            ),
            pytest.param(
                TileData.DEFAULT_MONITORING_POINTS,
                {
                    "alarms": {"I2C_access_alm": 1},
                    "adcs": {"pll_status": {"ADC0": (False, True)}},
                    "dsp": {"station_beamf": {"ddr_parity_error_count": {"FPGA1": 1}}},
                },
                id="Change alarm, adc and dsp values and check new values",
            ),
        ],
    )
    def test_healthParams(
        self: TestOldHealth,
        tile_device: MccsDeviceProxy,
        expected_init_params: dict[str, Any],
        new_params: dict[str, Any],
    ) -> None:
        """
        Test for healthParams attributes.

        :param tile_device: the Tile Tango device under test.
        :param expected_init_params: the initial values which the health model is
            expected to have initially
        :param new_params: the new health rule params to pass to the health model
        """

        def _merge_dicts(
            dict_a: dict[str, Any], dict_b: dict[str, Any]
        ) -> dict[str, Any]:
            output = copy.deepcopy(dict_a)
            for key in dict_b:
                if isinstance(dict_b[key], dict):
                    output[key] = _merge_dicts(dict_a[key], dict_b[key])
                else:
                    output[key] = dict_b[key]
            return output

        assert tile_device.healthModelParams == json.dumps(expected_init_params)
        new_params_json = json.dumps(new_params)
        tile_device.healthModelParams = new_params_json  # type: ignore[assignment]
        expected_result = copy.deepcopy(expected_init_params)
        expected_result = _merge_dicts(expected_result, new_params)
        assert tile_device.healthModelParams == json.dumps(expected_result)


class _FakeTile:
    """
    Minimal stand-in for MccsTile, for exercising its health update logic.

    Records the value assigned to each signal instead of emitting it, so no
    Tango device is needed.
    """

    UseAttributesForHealth = True
    _HEALTH_SIGNAL_MAP = MccsTile._HEALTH_SIGNAL_MAP
    _GENERIC_SIGNAL_MAP = MccsTile._GENERIC_SIGNAL_MAP

    def __init__(self: _FakeTile) -> None:
        """Initialise a new instance."""
        self.logger = unittest.mock.Mock()
        self.attribute_monitoring_point_map = HEALTH_ATTRIBUTE_PATHS
        self.tile_health_structure: dict[str, Any] = {}
        self.emitted: dict[str, Any] = {}

    def __setattr__(self: _FakeTile, name: str, value: Any) -> None:
        """
        Record signal assignments, set everything else as normal.

        :param name: the name of the attribute being set.
        :param value: the value being set.
        """
        if name.endswith("_signal"):
            # Snapshot, as the structure emitted from is merged into later.
            self.emitted[name] = copy.deepcopy(value)
        else:
            super().__setattr__(name, value)

    def update_tile_health_attributes(
        self: _FakeTile, *args: Any, **kwargs: Any
    ) -> None:
        """
        Delegate to the MccsTile implementation.

        :param args: positional arguments to pass through.
        :param kwargs: keyword arguments to pass through.
        """
        MccsTile.update_tile_health_attributes(
            self, *args, **kwargs  # type: ignore[arg-type]
        )

    def _emit_health_attribute(self: _FakeTile, *args: Any, **kwargs: Any) -> None:
        """
        Delegate to the MccsTile implementation.

        :param args: positional arguments to pass through.
        :param kwargs: keyword arguments to pass through.
        """
        MccsTile._emit_health_attribute(self, *args, **kwargs)  # type: ignore[arg-type]

    def _mark_attribute_invalid(self: _FakeTile, *args: Any, **kwargs: Any) -> None:
        """
        Delegate to the MccsTile implementation.

        :param args: positional arguments to pass through.
        :param kwargs: keyword arguments to pass through.
        """
        MccsTile._mark_attribute_invalid(
            self, *args, **kwargs  # type: ignore[arg-type]
        )


def _signals_for(*updated_path: str) -> set[str]:
    """
    Return the signals expected to be emitted for an update at a path.

    An attribute is emitted if its path lies within the updated portion of
    the health structure, or contains it (e.g. a whole-group attribute).

    :param updated_path: path within the tile health structure updated.

    :return: the names of the signals expected to be emitted.
    """
    signal_map = {**MccsTile._GENERIC_SIGNAL_MAP, **MccsTile._HEALTH_SIGNAL_MAP}
    return {
        signal_map[name]
        for name, path in HEALTH_ATTRIBUTE_PATHS.items()
        if name in signal_map
        and tuple(path[: len(updated_path)]) == updated_path[: len(path)]
    }


def test_update_attribute_callback_only_emits_polled_health_subgroup() -> None:
    """
    Test that a subgroup health poll does not interfere with other subgroups.

    The adcs group is polled one subgroup at a time, so each poll returns
    only ``{"adcs": {<subgroup>: ...}}``. Attributes of the other subgroups
    have not changed, so must not be re-emitted, and their values in the
    tile health structure must be preserved.
    """
    tile = _FakeTile()
    adc_names = TileSimulator.TILE_MONITORING_POINTS["adcs"]["pll_status"]
    subgroups = {
        "pll_status": {adc: (True, True) for adc in adc_names},
        "sysref_counter": {adc: i for i, adc in enumerate(adc_names)},
        "sysref_timing_requirements": {adc: True for adc in adc_names},
    }
    subgroup_signals = {
        "pll_status": "adcs_pll_status_signal",
        "sysref_counter": "adcs_sysref_counter_signal",
        "sysref_timing_requirements": "adcs_sysref_timing_requirements_signal",
    }

    for subgroup, values in subgroups.items():
        tile.emitted.clear()
        MccsTile._update_attribute_callback(
            tile,  # type: ignore[arg-type]
            tile_health_structure={"adcs": {subgroup: copy.deepcopy(values)}},
        )

        assert set(tile.emitted) == _signals_for("adcs", subgroup)
        assert subgroup_signals[subgroup] in tile.emitted
        for other, other_signal in subgroup_signals.items():
            if other != subgroup:
                assert other_signal not in tile.emitted

    # Every subgroup is retained in the merged structure, so the whole-group
    # attribute reflects all of them rather than just the latest poll.
    assert tile.tile_health_structure["adcs"] == subgroups
    assert tile.emitted["adcs_signal"] == subgroups


@pytest.mark.parametrize("group", ["temperatures", "voltages", "timing"])
def test_simulator_group_poll_only_emits_polled_group(group: str) -> None:
    """
    Test that a TileSimulator group poll only emits that group's attributes.

    Like ska-low-sps-tpm-api, the simulator must return only the requested
    group, otherwise every health attribute is re-emitted on every poll.

    :param group: the health group polled.
    """
    tile_simulator = TileSimulator(unittest.mock.Mock())
    tile_simulator.connect()
    assert tile_simulator.tpm is not None
    tile_simulator.tpm._is_programmed = True

    health = tile_simulator.get_health_status(group=group)
    assert list(health) == [group]

    tile = _FakeTile()
    MccsTile._update_attribute_callback(
        tile,  # type: ignore[arg-type]
        tile_health_structure=health,
    )
    assert set(tile.emitted) == _signals_for(group)


# pylint: disable=too-many-arguments
def test_pps_delay_correction_property_reaches_tpm(
    tile_id: int,
    mock_subrack_device_proxy: unittest.mock.Mock,
    db_temperature_thresholds: dict[str, Any],
    db_voltage_thresholds: dict[str, Any],
    db_current_thresholds: dict[str, Any],
) -> None:
    """
    Test that the PpsDelayCorrection property is applied when the TPM initialises.

    This uses the real MccsTile, so its own create_component_manager
    forwards the property. ppsDelayCorrection reads the correction back
    from the TPM.

    :param tile_id: the ID of the tile under test
    :param mock_subrack_device_proxy: a mock proxy to the subrack Tango
        device.
    :param db_temperature_thresholds: fixture containing the mocked temperature
        thresholds in db at point of startup.
    :param db_voltage_thresholds: fixture containing the mocked voltage
        thresholds in db at point of startup.
    :param db_current_thresholds: fixture containing the mocked current
        thresholds in db at point of startup.
    """
    correction = 5
    callbacks = MockTangoEventCallbackGroup(
        "tile_programming_state", "pps_delay_correction", timeout=30.0
    )
    mock_subrack_device_proxy.configure_mock(tpm1PowerState=PowerState.ON)
    with patch(
        "ska_low_mccs_spshw.tile.tile_device._get_firmware_threshold_db_connection"
    ) as mock_get_db_connection:
        mock_db = mock_get_db_connection.return_value
        mock_db.get_device_attribute_property.return_value = {
            "temperatures": db_temperature_thresholds,
            "voltages": db_voltage_thresholds,
            "currents": db_current_thresholds,
        }
        harness = SpsTangoTestHarness()
        harness.add_mock_subrack_device(1, mock_subrack_device_proxy)
        harness.add_tile_device(
            tile_id,
            define_parent_trl=False,
            properties={"PpsDelayCorrection": correction},
        )
        with harness as context:
            tile_device = context.get_tile_device(tile_id)
            tile_device.subscribe_event(
                "tileProgrammingState",
                EventType.CHANGE_EVENT,
                callbacks["tile_programming_state"],
            )
            tile_device.subscribe_event(
                "ppsDelayCorrection",
                EventType.CHANGE_EVENT,
                callbacks["pps_delay_correction"],
            )
            tile_device.adminMode = AdminMode.ONLINE
            callbacks["tile_programming_state"].assert_change_event(
                "Synchronised", lookahead=8, consume_nonmatches=True
            )
            callbacks["pps_delay_correction"].assert_change_event(
                correction, lookahead=8, consume_nonmatches=True
            )
