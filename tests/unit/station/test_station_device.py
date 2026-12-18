# -*- coding: utf-8 -*
# pylint: disable=too-many-arguments, too-many-lines
# pylint: disable=too-many-locals
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""This module contains the tests for the SpsStation tango device."""

from __future__ import annotations

import datetime
import gc
import ipaddress
import json
import threading
import time
import unittest.mock
from datetime import timezone
from logging import Logger
from typing import Any, Callable, Generator
from unittest.mock import ANY, MagicMock, call, patch

import numpy as np
import pytest
import tango
from ska_control_model import AdminMode, HealthState, ResultCode, TaskStatus
from ska_control_model.health_rollup import health_report
from ska_low_mccs_common.testing.mock import MockCallable
from ska_tango_testing.mock.placeholders import Anything
from ska_tango_testing.mock.tango import MockTangoEventCallbackGroup
from tango import AttrQuality, DeviceProxy, DevState, EventType

from ska_low_mccs_spshw.station import SpsStation
from ska_low_mccs_spshw.station.station_device import (
    _admin_mode_health_details,
    _detailed_health_report,
    _wren_health_details,
)
from ska_low_mccs_spshw.station.station_health_details import HealthDetailText
from tests.harness import (
    SpsTangoTestHarness,
    SpsTangoTestHarnessContext,
    get_bandpass_daq_name,
    get_lmc_daq_name,
    get_subrack_name,
    get_tile_name,
    get_wren_name,
)
from tests.test_tools import (
    FakeGroup,
    LRCManager,
    assert_against_lrc_finished,
    execute_lrc_to_completion,
    get_lrc_finished,
    wait_for_attribute_value,
    wait_for_condition,
    wait_for_lrc_result,
)

# TODO: Weird hang-at-garbage-collection bug
gc.disable()


TARGET = "ska_low_mccs_common.component.command_proxy.invoke_lrc"

HEALTH_PPS_DELAY_DEGRADED_INITIAL_VALUE = 4
HEALTH_PPS_DELAY_FAILED_INITIAL_VALUE = 9
HEALTH_ROLLUP_SUBRACKS_INITIAL_VALUE = [1, 1, 1]
HEALTH_ROLLUP_TILES_INITIAL_VALUE = [1, 1, 2]
HEALTH_ROLLUP_WREN_INITIAL_VALUE = [1, 1, 1]

HEALTH_PPS_FORMAT = """
      {
        "pps_delta_degraded": %s,
        "pps_delta_failed": %s
      }
    """

HEALTH_PPS_ONE_FORMAT = """
      {
        "pps_delta_degraded": %s
      }
    """

HEALTH_ROLLUP_FORMAT = """
      {
        "subracks": %s,
        "tiles": %s,
        "wren": %s
      }
    """

HEALTH_ROLLUP_ONE_FORMAT = """
      {
        "wren": %s
      }
    """


HEALTH_PPS_DELAY_THRESHOLDS_PROPERTY_VALUE = HEALTH_PPS_FORMAT % (
    HEALTH_PPS_DELAY_DEGRADED_INITIAL_VALUE,
    HEALTH_PPS_DELAY_FAILED_INITIAL_VALUE,
)

HEALTH_ROLLUP_THRESHOLDS_PROPERTY_VALUE = HEALTH_ROLLUP_FORMAT % (
    HEALTH_ROLLUP_SUBRACKS_INITIAL_VALUE,
    HEALTH_ROLLUP_TILES_INITIAL_VALUE,
    HEALTH_ROLLUP_WREN_INITIAL_VALUE,
)


@pytest.fixture(autouse=True)
def invoke_lrc_patch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Patch out invoke_lrc to always return a happy path.

    :param monkeypatch: pytest monkeypatch fixture
    """

    def _happy_invoke_lrc(
        lrc_callback: Callable,
        proxy: tango.DeviceProxy,
        command: str,
        command_args: Any | None = None,
        logger: Logger | None = None,
    ) -> None:
        getattr(proxy, command)(*command_args)  # type: ignore[misc]

        def _task_thread() -> None:
            try:
                lrc_callback(status=TaskStatus.QUEUED)
                lrc_callback(status=TaskStatus.IN_PROGRESS)
                lrc_callback(
                    status=TaskStatus.COMPLETED,
                    result=(ResultCode.OK, "Command completed"),
                )
            except Exception as exc:  # pylint: disable=broad-except
                if logger is not None:
                    logger.error(f"Exception in _task_thread: {exc}", exc_info=True)

        threading.Thread(target=_task_thread).start()

    monkeypatch.setattr(TARGET, _happy_invoke_lrc, raising=True)


@pytest.fixture(name="change_event_callbacks")
def change_event_callbacks_fixture() -> MockTangoEventCallbackGroup:
    """
    Return a dictionary of callables to be used as Tango change event callbacks.

    :return: a dictionary of callables to be used as tango change event
        callbacks.
    """
    return MockTangoEventCallbackGroup(
        "admin_mode",
        "attribute_change",
        "beamformerDaisyChainValid",
        "finalTileBeamformerFlaggedCountOk",
        "lrc_finished",
        "lrc_executing",
        "lrc_queue",
        "health_state",
        "health_report",
        "state",
        "outsideTemperature",
        "track_lrc_command",
        timeout=20.0,
    )


@pytest.fixture(name="sdn_gateway", scope="session")
def sdn_gateway_fixture() -> str:
    """
    Return the IP address of the SDN gateway.

    :return: the SDN gateway IP
    """
    return "10.0.0.254"


@pytest.fixture(name="test_context")
def test_context_fixture(
    sdn_first_interface: str,
    sdn_gateway: str,
    csp_ingest_ip: str,
    mock_subrack_device_proxy: unittest.mock.Mock,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    mock_daq_device_proxy: unittest.mock.Mock,
    mock_wren_device_proxy: unittest.mock.Mock,
    patched_sps_station_device_class: type[SpsStation],
) -> Generator[SpsTangoTestHarnessContext]:
    """
    Return a test context in which an SPS station Tango device is running.

    :param sdn_first_interface: the first interface of the block
        allocated to this station for science data.
    :param sdn_gateway: the IP address of the SDN gateway
    :param csp_ingest_ip: the IP address CSP ingests station beams on.
    :param mock_subrack_device_proxy: a mock return as a device proxy to
        the subrack device
    :param mock_tile_device_proxies: mocks to return as device proxies to the tiles
        devices
    :param mock_daq_device_proxy: a fixture returning a mocked MccsDaqReceiver
        for unittests.
    :param mock_wren_device_proxy: a fixture returning a mocked WREN device
        for unittests.
    :param patched_sps_station_device_class: a subclass of SpsStation
        that has been patched with extra commands that mock system under
        control behaviours.

    :yields: a test context.
    """
    harness = SpsTangoTestHarness()
    harness.add_mock_subrack_device(1, mock_subrack_device_proxy)

    for i, mock_tile_device_proxy in enumerate(mock_tile_device_proxies):
        harness.add_mock_tile_device(i + 1, mock_tile_device_proxy)

    harness.set_sps_station_device(
        sdn_first_interface,
        sdn_gateway,
        subrack_ids=[1],
        tile_ids=range(1, len(mock_tile_device_proxies) + 1),
        csp_ingest_ip=csp_ingest_ip,
        lmc_daq_trl=get_lmc_daq_name(),
        bandpass_daq_trl=get_bandpass_daq_name(),
        wren_trl="",  # This is a causing intermittent test failure.
        device_class=patched_sps_station_device_class,
        HealthPPSDelayThresholds=HEALTH_PPS_DELAY_THRESHOLDS_PROPERTY_VALUE,
        HealthRollupThresholds=HEALTH_ROLLUP_THRESHOLDS_PROPERTY_VALUE,
    )

    harness.add_mock_lmc_daq_device(mock_daq_device_proxy)
    harness.add_mock_bandpass_daq_device(mock_daq_device_proxy)
    # harness.add_mock_wren_device(mock_wren_device_proxy)

    # SpsStationComponentManager builds a real tango.Group over the tiles.
    # A real Group makes genuine Tango connections, which don't exist for
    # the mocked tile devices in this harness, so we substitute a fake
    # that fans out to the same registered mocks instead.
    with unittest.mock.patch.object(tango, "Group", FakeGroup), harness as context:
        yield context


@pytest.fixture(name="station_device")
def station_device_fixture(
    test_context: SpsTangoTestHarnessContext,
) -> DeviceProxy:
    """
    Fixture that returns the SPS station Tango device under test.

    :param test_context: a Tango test context
        containing an SPS station and mock subservient devices.

    :yield: the station Tango device under test.
    """
    yield test_context.get_sps_station_device()


@pytest.fixture(name="on_station_device")
def on_station_device_fixture(
    test_context: SpsTangoTestHarnessContext,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> DeviceProxy:
    """
    Fixture that returns the SPS station Tango device under test.

    Makes sure the device is ONLINE and ON, and that every tile is ON.

    :param test_context: a Tango test context
        containing an SPS station and mock subservient devices.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.

    :returns: the station Tango device under test.
    """
    sps_station = test_context.get_sps_station_device()
    sps_station.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    if sps_station.adminMode != AdminMode.ONLINE:
        sps_station.adminMode = AdminMode.ONLINE
        change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
        change_event_callbacks["state"].assert_change_event(DevState.ON)
    # The station goes ON as soon as any tile reports ON, so the other
    # tiles' state events may not have been delivered yet.
    sps_station.MockTilesOn()

    return sps_station


@pytest.fixture(name="daq_device")
def daq_device_fixture(
    test_context: SpsTangoTestHarnessContext,
) -> DeviceProxy:
    """
    Fixture that returns the SPS station Tango device under test.

    :param test_context: a Tango test context
        containing an SPS station and mock subservient devices.

    :yield: the station Tango device under test.
    """
    yield test_context.get_daq_device()


@pytest.mark.parametrize(
    ("pps_delay_thresholds", "rollup_thresholds", "error_raised"),
    [
        pytest.param("{,,}", HEALTH_ROLLUP_THRESHOLDS_PROPERTY_VALUE, RuntimeError),
        pytest.param("", HEALTH_ROLLUP_THRESHOLDS_PROPERTY_VALUE, tango.DevFailed),
        pytest.param(None, HEALTH_ROLLUP_THRESHOLDS_PROPERTY_VALUE, tango.DevFailed),
        pytest.param(HEALTH_PPS_DELAY_THRESHOLDS_PROPERTY_VALUE, "{,,}", RuntimeError),
        pytest.param(HEALTH_PPS_DELAY_THRESHOLDS_PROPERTY_VALUE, "", tango.DevFailed),
        pytest.param(HEALTH_PPS_DELAY_THRESHOLDS_PROPERTY_VALUE, None, tango.DevFailed),
    ],
)
def test_broken_threshold_properties(
    sdn_first_interface: str,
    sdn_gateway: str,
    csp_ingest_ip: str,
    mock_subrack_device_proxy: unittest.mock.Mock,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    mock_daq_device_proxy: unittest.mock.Mock,
    mock_wren_device_proxy: unittest.mock.Mock,
    patched_sps_station_device_class: type[SpsStation],
    pps_delay_thresholds: str,
    rollup_thresholds: str,
    error_raised: type[BaseException],
) -> None:
    """
    Test a broken threshold values.

    Ensure that an exception is being raised when trying to create a
    station device with faulty values.

    :param sdn_first_interface: the first interface of the block
        allocated to this station for science data.
    :param sdn_gateway: the IP address of the SDN gateway
    :param csp_ingest_ip: the IP address CSP ingests station beams on.
    :param mock_subrack_device_proxy: a mock return as a device proxy to
        the subrack device
    :param mock_tile_device_proxies: mocks to return as device proxies to the tiles
        devices
    :param mock_daq_device_proxy: a fixture returning a mocked MccsDaqReceiver
        for unittests.
    :param mock_wren_device_proxy: a fixture returning a mocked WREN device
        for unittests.
    :param patched_sps_station_device_class: a subclass of SpsStation
        that has been patched with extra commands that mock system under
        control behaviours.
    :param pps_delay_thresholds: value for the property.
    :param rollup_thresholds: value for the property.
    :param error_raised: which exception class will be raised by the test.
    """
    harness = SpsTangoTestHarness()
    harness.add_mock_subrack_device(1, mock_subrack_device_proxy)
    harness.add_mock_lmc_daq_device(mock_daq_device_proxy)
    harness.add_mock_bandpass_daq_device(mock_daq_device_proxy)

    for i, mock_tile_device_proxy in enumerate(mock_tile_device_proxies):
        harness.add_mock_tile_device(i + 1, mock_tile_device_proxy)

    harness.set_sps_station_device(
        sdn_first_interface,
        sdn_gateway,
        subrack_ids=[1],
        tile_ids=range(1, len(mock_tile_device_proxies) + 1),
        csp_ingest_ip=csp_ingest_ip,
        lmc_daq_trl=get_lmc_daq_name(),
        bandpass_daq_trl=get_bandpass_daq_name(),
        wren_trl="",  # This is a causing intermittent test failure.
        device_class=patched_sps_station_device_class,
        HealthPPSDelayThresholds=pps_delay_thresholds,
        HealthRollupThresholds=rollup_thresholds,
    )

    # SpsStationComponentManager builds a real tango.Group over the tiles.
    # A real Group makes genuine Tango connections, which don't exist for
    # the mocked tile devices in this harness, so we substitute a fake
    # that fans out to the same registered mocks instead.
    with (
        pytest.raises(error_raised),
        unittest.mock.patch.object(tango, "Group", FakeGroup),
        harness as context,
    ):
        context.get_sps_station_device()


@pytest.mark.parametrize(
    ("subrack_result", "expected_status"),
    [
        pytest.param(ResultCode.OK, "COMPLETED", id="subracks_off"),
        pytest.param(ResultCode.FAILED, "FAILED", id="subrack_off_fails"),
        pytest.param(ResultCode.ABORTED, "ABORTED", id="subrack_off_aborted"),
    ],
)
@patch("ska_low_mccs_spshw.station.station_component_manager.MccsCompositeCommandProxy")
@patch("ska_low_mccs_spshw.station.station_component_manager.MccsCommandProxy")
def test_Off(
    mock_command_cls: unittest.mock.Mock,
    mock_composite_cls: unittest.mock.Mock,
    station_device: DeviceProxy,
    change_event_callbacks: MockTangoEventCallbackGroup,
    subrack_result: ResultCode,
    expected_status: str,
) -> None:
    """
    Test our ability to turn the SPS station device off.

    :param mock_command_cls: a patched MccsCommandProxy class.
    :param mock_composite_cls: a patched MccsCompositeCommandProxy class.
    :param station_device: the SPS station Tango device under test.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    :param subrack_result: the combined result of the subrack Off commands.
    :param expected_status: the task status the station Off ends with.
    """
    mock_composite = MagicMock()
    mock_composite_cls.return_value = mock_composite
    mock_composite.__iadd__.return_value = mock_composite
    mock_composite.return_value = (subrack_result, "subrack Off result")

    # First let's check the initial state
    assert station_device.adminMode == AdminMode.OFFLINE

    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    change_event_callbacks["state"].assert_not_called()

    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["state"].assert_not_called()

    # TODO: Check that we get an updated value for our subscribed attribute
    station_lrc_manager = LRCManager(station_device, change_event_callbacks)
    station_lrc_manager.run_command_with_checks(
        "Off", expected_status=ResultCode.QUEUED
    )
    station_lrc_manager.assert_command_finished(
        expected_status, result_code=subrack_result
    )
    mock_command_cls.assert_called_once_with(get_subrack_name(1), "Off", ANY)

    change_event_callbacks["state"].assert_not_called()

    # Make the station think it has received events from its subracks,
    # advising it that they are off.
    station_device.MockSubracksOff()

    change_event_callbacks["state"].assert_change_event(DevState.OFF)
    change_event_callbacks["state"].assert_not_called()
    assert station_device.state() == DevState.OFF


def test_On(
    station_device: DeviceProxy,
    mock_tile_device_proxies: list[DeviceProxy],
    num_tiles: int,
    change_event_callbacks: MockTangoEventCallbackGroup,
    sdn_first_interface: str,
    sdn_gateway: str,
) -> None:
    """
    Test our ability to turn the SPS station device on.

    :param station_device: the SPS station Tango device under test.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param num_tiles: the number of mock tiles
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    :param sdn_first_interface: CIDR-like specification of the first interface
        in the block allocated to this station for science data.
    :param sdn_gateway: IP address of the subnet gateway.
        An empty string signifiese that no gateway is defined.
    """
    counter = 0
    sync_time = None

    def get_fpga_unix_time(*args: Any) -> list:
        nonlocal counter, sync_time
        if counter < 2:
            counter += 1
            sync_time = datetime.datetime.now()
        return [sync_time]

    for tile in mock_tile_device_proxies:
        tile.GetFpgaUnixTime = unittest.mock.Mock(side_effect=get_fpga_unix_time)

    # First let's check the initial state
    assert station_device.adminMode == AdminMode.OFFLINE

    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    change_event_callbacks["state"].assert_not_called()

    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["state"].assert_not_called()

    csp_ingest_address = "123.234.123.234"
    csp_ingest_port = 4660

    station_device.SetCspIngest(
        json.dumps(
            {
                "destination_ip": csp_ingest_address,
                "destination_port": csp_ingest_port,
                "source_port": 0,
            }
        )
    )

    # It's already on, so let's turn it off before we turn it on again.
    station_lrc_manager = LRCManager(station_device, change_event_callbacks)
    with patch(
        "ska_low_mccs_spshw.station.station_component_manager."
        "MccsCompositeCommandProxy"
    ) as mock_composite_cls:
        mock_composite = MagicMock()
        mock_composite_cls.return_value = mock_composite
        mock_composite.__iadd__.return_value = mock_composite
        mock_composite.return_value = (ResultCode.OK, "subracks off")
        station_lrc_manager.run_command_with_checks(
            "Off", expected_status=ResultCode.QUEUED
        )
        station_lrc_manager.assert_command_finished(
            "COMPLETED", result_code=ResultCode.OK
        )

    change_event_callbacks["state"].assert_not_called()

    # Make the station think it has received events from its subracks,
    # advising it that they are off.
    station_device.MockSubracksOff()

    change_event_callbacks["state"].assert_change_event(DevState.OFF)
    change_event_callbacks["state"].assert_not_called()
    assert station_device.state() == DevState.OFF

    # Now turn the station back on using the On command
    station_lrc_manager.run_command_with_checks("On", expected_status=ResultCode.QUEUED)
    station_lrc_manager.assert_command_in_progress()

    change_event_callbacks["state"].assert_not_called()

    # Make the station think it has received events from its subracks and then tiles,
    # advising it that they are on.
    station_device.MockSubracksOn()
    station_device.MockTilesOn()

    # Some commands require tile programming state to be Initialised or Synchronised
    for mock_tile_proxy in mock_tile_device_proxies:
        mock_tile_proxy.tileProgrammingState = "Initialised"

    # The mock takes a non-negligible amount of time to write attributes
    # Brief sleep needed to allow it to write the tileProgrammingState
    time.sleep(0.1)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["state"].assert_not_called()
    assert station_device.state() == DevState.ON

    station_lrc_manager.assert_command_finished("COMPLETED")

    for i, tile in enumerate(mock_tile_device_proxies):
        last_tile = i == num_tiles - 1
        tile.Configure40GCore.assert_not_called()
        assert len(tile.ConfigureStationBeamformer.mock_calls) == 1
        assert json.loads(tile.ConfigureStationBeamformer.mock_calls[0].args[0]) == {
            "is_first": (i == 0),
            "is_last": (last_tile),
        }
        tile.SetLmcDownload.assert_last_call(
            json.dumps(
                {
                    "mode": "10G",
                    "data_type": None,
                    "payload_length": 8192,
                    "destination_ip": "10.244.170.166",
                    "destination_port": 4660,
                    "source_port": 61648,
                    "netmask_40g": str(
                        ipaddress.ip_interface(sdn_first_interface).netmask
                    ),
                    "gateway_40g": sdn_gateway,
                }
            )
        )
        tile.SetLmcIntegratedDownload.assert_last_call(
            json.dumps(
                {
                    "mode": "1G",
                    "channel_payload_length": 1024,
                    "beam_payload_length": 1024,
                    "destination_ip": "10.244.170.166",
                    "source_port": 61648,
                    "destination_port": 4660,
                    "netmask_40g": str(
                        ipaddress.ip_interface(sdn_first_interface).netmask
                    ),
                    "gateway_40g": sdn_gateway,
                }
            )
        )


def test_Abort_On(
    station_device: DeviceProxy,
    mock_tile_device_proxies: list[DeviceProxy],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test the process of Aborting a turn on command.

    :param station_device: the SPS station Tango device under test.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    change_event_callbacks["state"].assert_not_called()

    # Turn station on, make sure it works
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["state"].assert_not_called()

    station_lrc_manager = LRCManager(station_device, change_event_callbacks)
    # Turn station to Standby state
    station_lrc_manager.run_command_with_checks(
        "Standby", expected_status=ResultCode.QUEUED
    )
    station_lrc_manager.assert_command_in_progress()

    change_event_callbacks["state"].assert_not_called()

    station_device.MockTilesOff()

    change_event_callbacks["state"].assert_change_event(DevState.STANDBY)
    change_event_callbacks["state"].assert_not_called()

    assert station_device.state() == DevState.STANDBY

    station_lrc_manager.assert_command_finished("COMPLETED")

    # Turn a tile off, the on command won't be able to finish until it times out
    mock_tile_device_proxies[0].adminMode = AdminMode.OFFLINE

    station_lrc_manager.run_command_with_checks("On", expected_status=ResultCode.QUEUED)

    # Abort the command
    [abort_result_code], [_] = station_device.AbortCommands()
    assert abort_result_code == ResultCode.STARTED

    station_lrc_manager.assert_command_finished("ABORTED", timeout=10)


def test_Initialise(
    station_device: DeviceProxy,
    mock_tile_device_proxies: list[DeviceProxy],
    num_tiles: int,
    change_event_callbacks: MockTangoEventCallbackGroup,
    sdn_first_interface: str,
    sdn_gateway: str,
) -> None:
    """
    Test of the Initialise command.

    :param station_device: The station device to use
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param num_tiles: the number of mock tiles
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    :param sdn_first_interface: CIDR-like specification of the first interface
        in the block allocated to this station for science data.
    :param sdn_gateway: IP address of the subnet gateway.
        An empty string signifiese that no gateway is defined.
    """
    counter = 0
    sync_time = None

    def get_fpga_unix_time(*args: Any) -> list:
        nonlocal counter, sync_time
        if counter < 2:
            counter += 1
            sync_time = datetime.datetime.now()
        return [sync_time]

    for tile in mock_tile_device_proxies:
        tile.GetFpgaUnixTime = unittest.mock.Mock(side_effect=get_fpga_unix_time)

    # First let's check the initial state
    assert station_device.adminMode == AdminMode.OFFLINE

    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    change_event_callbacks["state"].assert_not_called()

    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["state"].assert_not_called()

    csp_ingest_address = "123.234.123.234"
    # Not the default port, so that Initialise is seen to keep it.
    csp_ingest_port = 4670

    station_device.SetCspIngest(
        json.dumps(
            {
                "destination_ip": csp_ingest_address,
                "destination_port": csp_ingest_port,
                "source_port": 0,
            }
        )
    )

    station_lrc_manager = LRCManager(station_device, change_event_callbacks)
    # Turn station to Standby state
    station_lrc_manager.run_command_with_checks(
        "Initialise", expected_status=ResultCode.QUEUED
    )
    station_lrc_manager.assert_command_in_progress()

    time.sleep(12)
    for tile in mock_tile_device_proxies:
        tile.tileProgrammingState = "Synchronised"
    time.sleep(4)
    station_lrc_manager.assert_command_finished("COMPLETED")

    for i, tile in enumerate(mock_tile_device_proxies):
        last_tile = i == num_tiles - 1
        tile.Configure40GCore.assert_not_called()
        assert len(tile.ConfigureStationBeamformer.mock_calls) == 1
        assert json.loads(tile.ConfigureStationBeamformer.mock_calls[0].args[0]) == {
            "is_first": (i == 0),
            "is_last": (last_tile),
        }

        tile.SetLmcDownload.assert_last_call(
            json.dumps(
                {
                    "mode": "10G",
                    "data_type": None,
                    "payload_length": 8192,
                    "destination_ip": "10.244.170.166",
                    "destination_port": 4660,
                    "source_port": 61648,
                    "netmask_40g": str(
                        ipaddress.ip_interface(sdn_first_interface).netmask
                    ),
                    "gateway_40g": sdn_gateway,
                }
            )
        )
        tile.SetLmcIntegratedDownload.assert_last_call(
            json.dumps(
                {
                    "mode": "1G",
                    "channel_payload_length": 1024,
                    "beam_payload_length": 1024,
                    "destination_ip": "10.244.170.166",
                    "source_port": 61648,
                    "destination_port": 4660,
                    "netmask_40g": str(
                        ipaddress.ip_interface(sdn_first_interface).netmask
                    ),
                    "gateway_40g": sdn_gateway,
                }
            )
        )
        if last_tile:
            # Initialise keeps the CSP ingest set by SetCspIngest.
            tile.SetCspDownload.assert_last_call(
                json.dumps(
                    {
                        "source_port": 0,
                        "destination_ip_1": csp_ingest_address,
                        "destination_ip_2": csp_ingest_address,
                        "destination_port": csp_ingest_port,
                        "is_last": True,
                        "netmask": str(
                            ipaddress.ip_interface(sdn_first_interface).netmask
                        ),
                        "gateway": sdn_gateway,
                    }
                )
            )


def test_Standby(
    station_device: DeviceProxy,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test of the Standby command.

    :param station_device: The station device to use
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    change_event_callbacks["state"].assert_not_called()

    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["state"].assert_not_called()
    station_lrc_manager = LRCManager(station_device, change_event_callbacks)
    # Turn station to Standby state
    station_lrc_manager.run_command_with_checks(
        "Standby", expected_status=ResultCode.QUEUED
    )
    station_lrc_manager.assert_command_in_progress()

    change_event_callbacks["state"].assert_not_called()

    # Make the station think it has received events from its tiles,
    # advising it that they are off.
    station_device.MockTilesOff()

    change_event_callbacks["state"].assert_change_event(DevState.STANDBY)
    change_event_callbacks["state"].assert_not_called()
    assert station_device.state() == DevState.STANDBY

    station_lrc_manager.assert_command_finished("COMPLETED")


@pytest.mark.parametrize(
    (
        "command",
        "command_args",
        "tile_command",
        "tile_command_args",
    ),
    [
        pytest.param(
            "StartAcquisition",
            json.dumps({"start_time": "20230101T12:34:55.000Z", "delay": 0}),
            "StartAcquisition",
            json.dumps({"start_time": "20230101T12:34:55.000Z", "delay": 0}),
        ),
        pytest.param(
            "ConfigureTestGenerator",
            json.dumps({"tone_frequency": 1000, "tone_amplitude": 1}),
            "ConfigureTestGenerator",
            json.dumps({"tone_frequency": 1000, "tone_amplitude": 1}),
        ),
        pytest.param(
            "StopDataTransmission",
            None,
            "StopDataTransmission",
            None,
        ),
        pytest.param(
            "SendDataSamples",
            json.dumps(
                {
                    "data_type": "raw",
                }
            ),
            "SendDataSamples",
            json.dumps(
                {
                    "data_type": "raw",
                }
            ),
        ),
        pytest.param(
            "StopIntegratedData",
            None,
            "StopIntegratedData",
            None,
        ),
        pytest.param(
            "ConfigureIntegratedBeamData",
            "{}",
            "ConfigureIntegratedBeamData",
            json.dumps(
                {"integration_time": 0.5, "first_channel": 0, "last_channel": 191}
            ),
        ),
        pytest.param(
            "ConfigureIntegratedChannelData",
            "{}",
            "ConfigureIntegratedChannelData",
            json.dumps(
                {"integration_time": 0.5, "first_channel": 0, "last_channel": 511}
            ),
        ),
        pytest.param(
            "BeamformerRunningForChannels",
            "{}",
            "BeamformerRunningForChannels",
            json.dumps({"channel_groups": None}),
        ),
        pytest.param(
            "BeamformerRunningForChannels",
            json.dumps({"channel_groups": [1, 2, 4, 5]}),
            "BeamformerRunningForChannels",
            json.dumps({"channel_groups": [1, 2, 4, 5]}),
        ),
        pytest.param(
            "ApplyPointingDelays",
            "20230101T12:34:55.000Z",
            "ApplyPointingDelays",
            "20230101T12:34:55.000Z",
        ),
        pytest.param(
            "ApplyCalibration",
            "20230101T12:34:55.000Z",
            "ApplyCalibration",
            "20230101T12:34:55.000Z",
        ),
        pytest.param(
            "SetBeamformerRegions",
            [4, 24, 0, 0, 0, 3, 1, 101, 26, 40, 1, 0, 24, 4, 2, 102],
            "SetBeamformerRegions",
            [
                4,
                8,
                0,
                0,
                0,
                3,
                1,
                101,
                12,
                8,
                0,
                0,
                8,
                3,
                1,
                101,
                20,
                8,
                0,
                0,
                16,
                3,
                1,
                101,
                26,
                8,
                1,
                0,
                24,
                4,
                2,
                102,
                34,
                8,
                1,
                0,
                32,
                4,
                2,
                102,
                42,
                8,
                1,
                0,
                40,
                4,
                2,
                102,
                50,
                8,
                1,
                0,
                48,
                4,
                2,
                102,
                58,
                8,
                1,
                0,
                56,
                4,
                2,
                102,
            ],
        ),
        pytest.param(
            "SetBeamFormerTable",
            [4, 0, 0, 0, 3, 1, 101, 26, 1, 0, 24, 4, 2, 102],
            "SetBeamformerRegions",
            [4, 8, 0, 0, 0, 3, 1, 101, 26, 8, 1, 0, 24, 4, 2, 102],
        ),
        pytest.param(
            "SetLmcIntegratedDownload",
            json.dumps({"destination_ip": "127.0.0.1"}),
            "SetLmcIntegratedDownload",
            json.dumps(
                {
                    "mode": "10G",
                    "channel_payload_length": 1024,
                    "beam_payload_length": 1024,
                    "destination_ip": "127.0.0.1",
                    "source_port": 0xF0D0,
                    "destination_port": 4660,
                    "netmask_40g": "255.255.255.128",  # /25
                    "gateway_40g": "10.0.0.254",
                }
            ),
        ),
        pytest.param(
            "SetLmcDownload",
            json.dumps({"destination_ip": "127.0.0.1"}),
            "SetLmcDownload",
            json.dumps(
                {
                    "mode": "10G",
                    "data_type": None,
                    "payload_length": 8192,
                    "destination_ip": "127.0.0.1",
                    "destination_port": 4660,
                    "source_port": 0xF0D0,
                    "netmask_40g": "255.255.255.128",  # /25
                    "gateway_40g": "10.0.0.254",
                }
            ),
        ),
        pytest.param(
            "LoadCalibrationCoefficients",
            [2.0, 3.4, 1.2, 2.3, 4.1, 4.6, 8.2, 6.8, 2.4],
            "LoadCalibrationCoefficients",
            [2.0, 3.4, 1.2, 2.3, 4.1, 4.6, 8.2, 6.8, 2.4],
        ),
        pytest.param(
            "LoadCalibrationCoefficientsForChannels",
            [2.0] + [3.4, 1.2, 2.3, 4.1, 4.6, 8.2, 6.8, 2.4] * 256,
            "LoadCalibrationCoefficientsForChannels",
            # This command's argument is passed to the tile through a
            # tango.DeviceData round trip (see _group_command_inout_per_tile),
            # which always hands back a numpy array on extraction, even
            # though a plain list went in. pytest.approx compares element-wise
            # and yields a real bool, unlike comparing two arrays with `==`.
            pytest.approx([2.0] + [3.4, 1.2, 2.3, 4.1, 4.6, 8.2, 6.8, 2.4] * 16),
        ),
    ],
)
def test_station_tile_commands(
    station_device: SpsStation,
    command: str,
    command_args: Any,
    mock_tile_device_proxies: DeviceProxy,
    tile_command: str,
    tile_command_args: Any,
) -> None:
    """
    Tests of station commands calling the corresponding command on Tile.

    :param station_device: The station device to use
    :param command: The command to call on the station
    :param command_args: The arguments to call the command with
    :param mock_tile_device_proxies: The mock for the tiles to verify
        commands being called
    :param tile_command: The expected command to be called on the tile
    :param tile_command_args: The expected arguments for the command on the tile.
    """
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]

    # Some commands require tile programming state to be Initialised or Synchronised
    for mock_tile_proxy in mock_tile_device_proxies:
        mock_tile_proxy.tileProgrammingState = "Synchronised"

    # The mock takes a non-negligible amount of time to write attributes
    # Brief sleep needed to allow it to write the tileProgrammingState
    time.sleep(0.2)

    if command_args is None:
        getattr(station_device, command)()
    else:
        getattr(station_device, command)(command_args)
    tile_command_mock: MockCallable = getattr(mock_tile_device_proxies[0], tile_command)

    if tile_command_args is None:
        tile_command_mock.assert_next_call()
    else:
        tile_command_mock.assert_next_call(tile_command_args)


@patch("ska_low_mccs_spshw.station.station_component_manager.MccsCompositeCommandProxy")
@patch("ska_low_mccs_spshw.station.station_component_manager.MccsCommandProxy")
@pytest.mark.parametrize(
    (
        "command",
        "command_args",
        "tile_command",
        "tile_command_args",
    ),
    [
        pytest.param(
            "StopBeamformer",
            None,
            "StopBeamformer",
            json.dumps(
                {
                    "channel_groups": None,
                }
            ),
        ),
        pytest.param(
            "StopBeamformerForChannels",
            "{}",
            "StopBeamformer",
            json.dumps(
                {
                    "channel_groups": None,
                }
            ),
        ),
        pytest.param(
            "StopBeamformerForChannels",
            json.dumps({"channel_groups": [1, 2, 4, 5]}),
            "StopBeamformer",
            json.dumps({"channel_groups": [1, 2, 4, 5]}),
        ),
        pytest.param(
            "StartBeamformer",
            "{}",
            "StartBeamformer",
            json.dumps(
                {
                    "start_time": None,
                    "duration": -1,
                    "scan_id": 0,
                }
            ),
        ),
        pytest.param(
            "StartBeamformer",
            json.dumps({"channel_groups": [1, 2, 4, 5]}),
            "StartBeamformer",
            json.dumps(
                {
                    "start_time": None,
                    "duration": -1,
                    "scan_id": 0,
                    "channel_groups": [1, 2, 4, 5],
                }
            ),
        ),
    ],
)
def test_station_tile_commands_lrc(
    mock_command_cls: unittest.mock.Mock,
    mock_composite_cls: unittest.mock.Mock,
    station_device: SpsStation,
    command: str,
    command_args: Any,
    mock_tile_device_proxies: DeviceProxy,
    tile_command: str,
    tile_command_args: Any,
) -> None:
    """
    Tests of station commands calling the corresponding command on Tile.

    :param mock_command_cls: a patched MccsCommandProxy
        class for to assert against.
    :param mock_composite_cls: a patched MccsCompositeCommandProxy
        class for to assert against.
    :param station_device: The station device to use
    :param command: The command to call on the station
    :param command_args: The arguments to call the command with
    :param mock_tile_device_proxies: The mock for the tiles to verify
        commands being called
    :param tile_command: The expected command to be called on the tile
    :param tile_command_args: The expected arguments for the command on the tile.
    """
    # Mock composite command
    mock_composite = MagicMock()
    mock_composite_cls.return_value = mock_composite
    mock_composite.__iadd__.return_value = mock_composite

    # Mock result of calling the composite command
    mock_composite.return_value = (ResultCode.OK, "Success")

    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]

    # Some commands require tile programming state to be Initialised or Synchronised
    for mock_tile_proxy in mock_tile_device_proxies:
        mock_tile_proxy.tileProgrammingState = "Synchronised"

    # The mock takes a non-negligible amount of time to write attributes
    # Brief sleep needed to allow it to write the tileProgrammingState
    time.sleep(0.2)

    if command_args is None:
        getattr(station_device, command)()
    else:
        getattr(station_device, command)(command_args)

    time.sleep(0.2)
    assert len(mock_tile_device_proxies) == 4
    mock_command_cls.assert_has_calls(
        [
            call(
                device_name=get_tile_name(1, "ci-1"),
                command_name=tile_command,
                logger=ANY,
                default_args=ANY,
            ),
            call(
                device_name=get_tile_name(2, "ci-1"),
                command_name=tile_command,
                logger=ANY,
                default_args=ANY,
            ),
            call(
                device_name=get_tile_name(3, "ci-1"),
                command_name=tile_command,
                logger=ANY,
                default_args=ANY,
            ),
            call(
                device_name=get_tile_name(4, "ci-1"),
                command_name=tile_command,
                logger=ANY,
                default_args=ANY,
            ),
        ]
    )


@patch("ska_low_mccs_spshw.station.station_component_manager.MccsCompositeCommandProxy")
@patch("ska_low_mccs_spshw.station.station_component_manager.MccsCommandProxy")
def test_start_beamformer_failure_reported_in_lrc_result(
    mock_command_cls: unittest.mock.Mock,
    mock_composite_cls: unittest.mock.Mock,
    station_device: SpsStation,
    mock_tile_device_proxies: list[DeviceProxy],
) -> None:
    """
    Test that when tile StartBeamformer fails, the station reports FAILED.

    This guards against SpsStation silently reporting ResultCode.OK when
    MccsTile.StartBeamformer fails on one or more tiles.

    :param mock_command_cls: a patched MccsCommandProxy class.
    :param mock_composite_cls: a patched MccsCompositeCommandProxy class.
    :param station_device: The station device to use.
    :param mock_tile_device_proxies: mock tile proxies.
    """
    mock_composite = MagicMock()
    mock_composite_cls.return_value = mock_composite
    mock_composite.__iadd__.return_value = mock_composite
    mock_composite.return_value = (ResultCode.FAILED, "StartBeamformer failed on tile")

    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    for mock_tile_proxy in mock_tile_device_proxies:
        mock_tile_proxy.tileProgrammingState = "Synchronised"
    time.sleep(0.2)

    [result_code], [command_id] = station_device.StartBeamformer("{}")
    assert result_code == ResultCode.QUEUED

    # Wait for the LRC to complete and verify the result reflects the tile failure
    wait_for_lrc_result(
        device=station_device,
        uid=command_id,
        expected_result=ResultCode.FAILED,
        timeout=10,
    )


def test_SetCspIngest(
    station_device: SpsStation,
    mock_tile_device_proxies: list[DeviceProxy],
    num_tiles: int,
    sdn_first_interface: str,
    sdn_gateway: str,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test of the SetCspIngest command.

    :param station_device: The station device to use
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param num_tiles: the number of mock tiles
    :param sdn_first_interface: CIDR-like specification of the first interface
        in the block allocated to this station for science data.
    :param sdn_gateway: IP address of the subnet gateway.
        An empty string signifiese that no gateway is defined.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    # We have the initial mocked state to be ON.
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    station_device.SetCspIngest(
        json.dumps(
            {
                "destination_ip": "123.123.234.234",
                "destination_port": 1234,
                "source_port": 2345,
            }
        )
    )
    assert station_device.cspIngestAddress == "123.123.234.234"
    assert station_device.cspIngestPort == 1234
    assert station_device.cspSourcePort == 2345
    for i, tile in enumerate(mock_tile_device_proxies):
        tile.Configure40GCore.assert_not_called()


def test_isCalibrated(station_device: SpsStation) -> None:
    """
    Test of the isCalibrated attribute.

    :param station_device: The station device to use
    """
    assert not station_device.isCalibrated


def test_isConfigured(station_device: SpsStation) -> None:
    """
    Test of the isConfigured attribute.

    :param station_device: The station device to use
    """
    assert not station_device.isConfigured


def test_fortyGbNetworkAddress(
    station_device: SpsStation, sdn_first_interface: str
) -> None:
    """
    Test of the fortyGbNetworkAddress attribute.

    :param station_device: The station device to use
    :param sdn_first_interface: the first interface in the block
        assigned to this station for science data
    """
    first_interface = ipaddress.ip_interface(sdn_first_interface)
    assert station_device.fortyGbNetworkAddress == str(first_interface.ip)


def test_write_read_channeliser_rounding(
    station_device: SpsStation,
    mock_tile_device_proxies: list[DeviceProxy],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test we can set and read channeliserRounding.

    :param station_device: The station device to use
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    for i, tile in enumerate(mock_tile_device_proxies):
        tile.tileProgrammingState = "Synchronised"

    assert wait_for_attribute_value(
        station_device,
        "tileProgrammingState",
        ["Synchronised"] * len(mock_tile_device_proxies),
    )
    channeliser_rounding_to_set = np.array([5] * 512)
    execute_lrc_to_completion(
        station_device,
        "SetChanneliserRounding",
        channeliser_rounding_to_set,
    )

    # Calculate expected channeliser rounding of all tiles after write
    zero_results = np.zeros((12, 512))
    channeliser_rounding_to_check: np.ndarray = np.concatenate(
        (np.array([channeliser_rounding_to_set] * 4), zero_results)
    )
    # Tiles still subscribing to channeliserRounding report it only once
    # subscribed, so the station's cache may lag the write.
    assert wait_for_attribute_value(
        station_device, "channeliserRounding", channeliser_rounding_to_check
    )


def test_setting_cspRounding(
    station_device: SpsStation,
    mock_tile_device_proxies: list[DeviceProxy],
    change_event_callbacks: MockTangoEventCallbackGroup,
    num_tiles: int,
) -> None:
    """
    Test for the cspRounding attribute.

    :param station_device: The station device to use
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param num_tiles: the number of mock tiles
    """
    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)

    # Set the last tile with a different cspRounding.
    mock_tile_device_proxies[-1].cspRounding = [6] * 384
    # just set another tile, this should be ignored
    mock_tile_device_proxies[-2].cspRounding = [1] * 384
    assert wait_for_attribute_value(station_device, "cspRounding", [6] * 384)

    rounding_mocks = [unittest.mock.PropertyMock() for _ in range(num_tiles)]
    for _, tile in enumerate(mock_tile_device_proxies):
        tile.tileProgrammingState = "Synchronised"
    for i in range(num_tiles):
        setattr(type(mock_tile_device_proxies[i]), "cspRounding", rounding_mocks[i])
    station_device.cspRounding = np.array([4] * 384)  # type: ignore[assignment]
    for i, mock in enumerate(rounding_mocks):
        if i == num_tiles - 1:
            assert all(mock.call_args[0][0] == [4] * 384)
        else:
            # The spsstation subscribes to all tiles since,
            # but only cares about the final
            # tile (known at runtime by logicalTileId).
            # The actual mock device subscription
            # calls with getattr:
            # attribute_value = (
            #     mock_device.state()
            #     if attribute_name == "state"
            #     else getattr(mock_device, attribute_name)
            # )
            # Therefore we expect a call but no args.
            assert all(c.args == () for c in mock.call_args_list)


def test_beamformerTable(
    station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    num_tiles: int,
) -> None:
    """
    Test the beamformerTable attribute.

    :param station_device: The station device to use
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param num_tiles: the number of mock tiles
    """
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    for _, tile in enumerate(mock_tile_device_proxies):
        tile.tileProgrammingState = "Synchronised"
    time.sleep(0.1)
    station_device.SetBeamFormerTable([4, 0, 0, 0, 3, 1, 101, 26, 1, 0, 24, 4, 2, 102])
    for _, tile in enumerate(mock_tile_device_proxies):
        tile.SetBeamformerRegions.assert_last_call(
            [4, 8, 0, 0, 0, 3, 1, 101, 26, 8, 1, 0, 24, 4, 2, 102]
        )
    assert not np.all(
        station_device.beamformerTable[0:14]
        == np.array([4, 0, 0, 0, 3, 1, 101, 26, 1, 0, 24, 4, 2, 102])
    )
    station_device.MockBeamformerTableChange(
        json.dumps(
            {
                "tile_id": len(mock_tile_device_proxies) - 1,
                "value": [4, 0, 0, 0, 3, 1, 101, 26, 1, 0, 24, 4, 2, 102]
                + [0] * 46 * 7,
            }
        )
    )
    assert np.all(
        station_device.beamformerTable[0:14]
        == np.array([4, 0, 0, 0, 3, 1, 101, 26, 1, 0, 24, 4, 2, 102])
    )


def test_beamformerRegions(
    station_device: SpsStation,
    mock_tile_device_proxies: list[DeviceProxy],
    num_tiles: int,
) -> None:
    """
    Test the beamformerRegions attribute.

    :param station_device: The station device to use
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param num_tiles: the number of mock tiles
    """
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    for _, tile in enumerate(mock_tile_device_proxies):
        tile.tileProgrammingState = "Synchronised"
    time.sleep(0.5)
    station_device.SetBeamFormerRegions(
        [64, 16, 1, 1, 8, 1, 1, 101, 128, 64, 1, 1, 72, 1, 1, 102]
    )
    assert np.all(
        station_device.beamformerRegions[0:16]
        == np.array([64, 16, 1, 1, 8, 1, 1, 101, 128, 64, 1, 1, 72, 1, 1, 102])
    ), station_device.beamformerRegions


@pytest.mark.parametrize(
    [
        "attribute_name",
        "tile_attribute_name",
        "init_tile_attribute_values",
        "init_expected_value",
        "final_tile_attribute_values",
        "final_expected_value",
    ],
    [
        pytest.param(
            "isProgrammed",
            "tileProgrammingState",
            lambda i: "Unconnected" if i % 2 == 0 else "Off",
            lambda _: False,
            lambda i: "Synchronised" if i % 2 == 0 else "Programmed",
            lambda _: True,
        ),
        pytest.param(
            "testGeneratorActive",
            "testGeneratorActive",
            lambda _: False,
            lambda _: False,
            lambda i: i == 0,
            lambda _: True,
        ),
        pytest.param(
            "isBeamformerRunning",
            "isBeamformerRunning",
            lambda i: i % 2 == 0,
            lambda _: False,
            lambda _: True,
            lambda _: True,
        ),
        pytest.param(
            "tileProgrammingState",
            "tileProgrammingState",
            lambda i: "Unconnected" if i % 2 == 0 else "Off",
            lambda n: ["Unconnected", "Off"] * int(n / 2)
            + ([] if n % 2 == 0 else ["Unconnected"]),
            lambda i: "Synchronised" if i % 2 == 0 else "Programmed",
            lambda n: ["Synchronised", "Programmed"] * int(n / 2)
            + ([] if n % 2 == 0 else ["Synchronised"]),
        ),
        pytest.param(
            "boardTemperaturesSummary",
            "temperatures_board",
            lambda i: i,
            lambda n: [0, (n - 1) / 2, n - 1],
            lambda i: 2 * i,
            lambda n: [0, (2 * (n - 1)) / 2, 2 * (n - 1)],
        ),
        pytest.param(
            "fpgaTemperaturesSummary",
            "temperatures_fpga",
            lambda i: 2 * i,
            lambda n: [0, (2 * (n - 1)) / 2, 2 * (n - 1)],
            lambda i: i,
            lambda n: [0, (n - 1) / 2, n - 1],
        ),
        pytest.param(
            "ppsDelaySummary",
            "timing_pps_delay",
            lambda i: i,
            lambda n: [0, (n - 1) / 2, n - 1],
            lambda i: 2 * i,
            lambda n: [0, (2 * (n - 1)) / 2, 2 * (n - 1)],
        ),
        pytest.param(
            "pllLockedSummary",
            "pllLocked",
            lambda i: i % 2 == 0,
            lambda _: False,
            lambda _: True,
            lambda _: True,
        ),
        pytest.param(
            "ppsPresentSummary",
            "timing_pps_present",
            lambda i: not i % 2 == 0,
            lambda _: False,
            lambda _: True,
            lambda _: True,
        ),
        pytest.param(
            "fortyGbNetworkErrors",
            "fortyGbNetworkErrors",
            lambda _: 0,
            lambda n: [0] * 2 * n,
            lambda _: 1,
            lambda n: [0] * 2 * n,
        ),
    ],
)
def test_station_tile_attributes(
    station_device: SpsStation,
    mock_tile_device_proxies: list[DeviceProxy],
    num_tiles: int,
    attribute_name: str,
    tile_attribute_name: str,
    init_tile_attribute_values: Callable[[int], Any],
    init_expected_value: Callable[[int], Any],
    final_tile_attribute_values: Callable[[int], Any],
    final_expected_value: Callable[[int], Any],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test of attributes which aggregate tile attributes.

    :param station_device: The station device to use
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param num_tiles: the number of mock tiles
    :param attribute_name: the attribute to access on the station
    :param tile_attribute_name: the attribute on the tile that is accessed
    :param init_tile_attribute_values: the initial value that the tile attributes
        should take. This is a callable that takes in the number of the tile in the
        list of tiles and returns the value, so that different tiles can take different
        values.
    :param init_expected_value: the initial expected value of the station attribute, as
        a function of the number of tiles in the station.
    :param final_tile_attribute_values: the final value that the tile attributes
        should take.
    :param final_expected_value: the final expected value of the station attribute, as
        a function of the number of tiles in the station.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    sub_id = station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    station_device.unsubscribe_event(sub_id)

    for i, tile in enumerate(mock_tile_device_proxies):
        if tile_attribute_name == "temperatures_fpga":
            setattr(tile, "temperatures_fpga0", init_tile_attribute_values(i))
            setattr(tile, "temperatures_fpga1", init_tile_attribute_values(i))
        else:
            setattr(tile, tile_attribute_name, init_tile_attribute_values(i))

    assert wait_for_attribute_value(
        station_device, attribute_name, init_expected_value(num_tiles)
    )
    for i, tile in enumerate(mock_tile_device_proxies):
        if tile_attribute_name == "temperatures_fpga":
            setattr(tile, "temperatures_fpga0", final_tile_attribute_values(i))
            setattr(tile, "temperatures_fpga1", final_tile_attribute_values(i))
        else:
            setattr(tile, tile_attribute_name, final_tile_attribute_values(i))
    assert wait_for_attribute_value(
        station_device, attribute_name, final_expected_value(num_tiles)
    )


def _wait_for_attribute_value_nan_ok(
    device: DeviceProxy,
    attribute_name: str,
    expected_value: Any,
    timeout: float = 1.0,
) -> bool:
    """
    Poll a device attribute until it matches an expected value that may hold NaN.

    :param device: the Tango device proxy to poll.
    :param attribute_name: the name of the attribute to poll.
    :param expected_value: the value the attribute is expected to reach.
    :param timeout: seconds to keep polling before giving up.

    :returns: True if the attribute reached expected_value within
        timeout, False otherwise.
    """
    return wait_for_condition(
        lambda: bool(
            getattr(device, attribute_name)
            == pytest.approx(expected_value, nan_ok=True)
        ),
        timeout=timeout,
        poll_interval=0.01,
    )


def _expected_channeliser_rounding(
    num_tiles: int, invalid_tile: int | None = None
) -> np.ndarray:
    """
    Return the expected station channeliserRounding for the default mock tiles.

    :param num_tiles: the number of mock tiles.
    :param invalid_tile: a tile whose channeliserRounding is INVALID, if any.

    :returns: a 16x512 array of expected roundings.
    """
    expected = np.zeros((16, 512), dtype=int)
    expected[:num_tiles, :] = 3
    if invalid_tile is not None:
        expected[invalid_tile, :] = -1
    return expected


def _per_tile(n: int, value: Callable[[int], float], invalid_tile: int) -> list:
    """
    Return 32 entries per tile, with NaN for an invalid tile.

    :param n: the number of tiles.
    :param value: the value for each tile's entries, as a function of the
        logical tile id.
    :param invalid_tile: the tile whose entries are NaN, or -1 for none.

    :returns: a flat list of 32 entries per tile.
    """
    return [
        np.nan if i == invalid_tile else value(i) for i in range(n) for _ in range(32)
    ]


def _summary(values: list[float]) -> list[float]:
    """
    Return the [min, mean, max] summary of some values.

    :param values: the values to summarise.

    :returns: the [min, mean, max] of the values.
    """
    return [min(values), sum(values) / len(values), max(values)]


@pytest.mark.parametrize(
    [
        "attribute_name",
        "tile_attribute_name",
        "tile_values",
        "invalid_tile",
        "valid_expected_value",
        "invalid_expected_value",
    ],
    [
        pytest.param(
            "staticTimeDelays",
            "staticTimeDelays",
            lambda i: [float(i)] * 32,
            1,
            lambda n: _per_tile(n, float, -1),
            lambda n: _per_tile(n, float, 1),
            id="staticTimeDelays",
        ),
        pytest.param(
            "preaduLevels",
            "preaduLevels",
            lambda i: [float(i + 10)] * 32,
            2,
            lambda n: _per_tile(n, lambda i: float(i + 10), -1),
            lambda n: _per_tile(n, lambda i: float(i + 10), 2),
            id="preaduLevels",
        ),
        pytest.param(
            "adcPower",
            "adcPower",
            lambda i: [float(i + 20)] * 32,
            0,
            lambda n: _per_tile(n, lambda i: float(i + 20), -1),
            lambda n: _per_tile(n, lambda i: float(i + 20), 0),
            id="adcPower",
        ),
        pytest.param(
            "channeliserRounding",
            "channeliserRounding",
            lambda _: [3] * 512,
            1,
            _expected_channeliser_rounding,
            lambda n: _expected_channeliser_rounding(n, invalid_tile=1),
            id="channeliserRounding",
        ),
        pytest.param(
            "boardTemperaturesSummary",
            "temperatures_board",
            float,
            3,
            lambda n: _summary([float(i) for i in range(n)]),
            lambda n: _summary([float(i) for i in range(n) if i != 3]),
            id="boardTemperaturesSummary",
        ),
        pytest.param(
            "fpgaTemperaturesSummary",
            "temperatures_fpga0",
            float,
            0,
            # temperatures_fpga1 is 25.0 on every tile, and stays valid.
            lambda n: _summary([float(i) for i in range(n)] + [25.0] * n),
            lambda n: _summary([float(i) for i in range(1, n)] + [25.0] * n),
            id="fpgaTemperaturesSummary",
        ),
        pytest.param(
            "ppsDelaySummary",
            "timing_pps_delay",
            lambda i: i,
            3,
            lambda n: _summary([float(i) for i in range(n)]),
            lambda n: _summary([float(i) for i in range(n) if i != 3]),
            id="ppsDelaySummary",
        ),
        pytest.param(
            "pllLockedSummary",
            "pllLocked",
            lambda _: True,
            2,
            lambda _: True,
            lambda _: False,
            id="pllLockedSummary",
        ),
        pytest.param(
            "ppsPresentSummary",
            "timing_pps_present",
            lambda _: True,
            2,
            lambda _: True,
            lambda _: False,
            id="ppsPresentSummary",
        ),
        pytest.param(
            "isBeamformerRunning",
            "isBeamformerRunning",
            lambda _: True,
            1,
            lambda _: True,
            lambda _: False,
            id="isBeamformerRunning",
        ),
        pytest.param(
            "testGeneratorActive",
            "testGeneratorActive",
            lambda i: i == 0,
            0,
            lambda _: True,
            lambda _: False,
            id="testGeneratorActive",
        ),
        pytest.param(
            "tileProgrammingState",
            "tileProgrammingState",
            lambda _: "Synchronised",
            1,
            lambda n: ["Synchronised"] * n,
            lambda n: ["Synchronised", "Unknown"] + ["Synchronised"] * (n - 2),
            id="tileProgrammingState",
        ),
    ],
)
def test_station_invalid_tile_attribute(
    on_station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    num_tiles: int,
    attribute_name: str,
    tile_attribute_name: str,
    tile_values: Callable[[int], Any],
    invalid_tile: int,
    valid_expected_value: Callable[[int], Any],
    invalid_expected_value: Callable[[int], Any],
) -> None:
    """
    Test that an INVALID tile attribute is reflected in the station attribute.

    Each tile first reports a valid value, then one tile pushes an
    ATTR_INVALID change event. The station must drop that tile's cached
    value rather than continuing to report its last valid reading, and
    pick it up again once the tile reports a valid value.

    :param on_station_device: the SPS station Tango device under test.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param num_tiles: the number of mock tiles
    :param attribute_name: the attribute to access on the station
    :param tile_attribute_name: the attribute on the tile that is invalidated
    :param tile_values: the valid value each tile reports, as a function of
        the logical tile id.
    :param invalid_tile: the logical id of the tile that reports INVALID.
    :param valid_expected_value: the expected station attribute value while
        every tile is valid, as a function of the number of tiles.
    :param invalid_expected_value: the expected station attribute value
        after invalidation, as a function of the number of tiles.
    """
    for i, tile in enumerate(mock_tile_device_proxies):
        setattr(tile, tile_attribute_name, tile_values(i))
    # Tile change events are processed asynchronously, so make sure the
    # valid values have landed before the INVALID event is pushed.
    assert _wait_for_attribute_value_nan_ok(
        on_station_device, attribute_name, valid_expected_value(num_tiles), timeout=3.0
    ), getattr(on_station_device, attribute_name)

    mock_tile_device_proxies[invalid_tile].push_invalid_change_event(
        tile_attribute_name
    )
    assert _wait_for_attribute_value_nan_ok(
        on_station_device, attribute_name, invalid_expected_value(num_tiles)
    ), getattr(on_station_device, attribute_name)

    setattr(
        mock_tile_device_proxies[invalid_tile],
        tile_attribute_name,
        tile_values(invalid_tile),
    )
    assert _wait_for_attribute_value_nan_ok(
        on_station_device, attribute_name, valid_expected_value(num_tiles)
    ), getattr(on_station_device, attribute_name)


@pytest.mark.parametrize(
    ["attribute_name", "tile_attribute_name"],
    [
        pytest.param("pllLockedSummary", "pllLocked", id="pllLockedSummary"),
        pytest.param("ppsPresentSummary", "timing_pps_present", id="ppsPresentSummary"),
        pytest.param(
            "isBeamformerRunning", "isBeamformerRunning", id="isBeamformerRunning"
        ),
    ],
)
def test_station_summary_change_events(
    on_station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    change_event_callbacks: MockTangoEventCallbackGroup,
    attribute_name: str,
    tile_attribute_name: str,
) -> None:
    """
    Test that boolean summary attributes push change events on tile updates.

    :param on_station_device: the SPS station Tango device under test.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    :param attribute_name: the summary attribute on the station.
    :param tile_attribute_name: the per-tile attribute being summarised.
    """
    for tile in mock_tile_device_proxies:
        setattr(tile, tile_attribute_name, True)
    assert wait_for_attribute_value(on_station_device, attribute_name, True)

    on_station_device.subscribe_event(
        attribute_name,
        EventType.CHANGE_EVENT,
        change_event_callbacks["attribute_change"],
    )
    change_event_callbacks["attribute_change"].assert_change_event(True)

    setattr(mock_tile_device_proxies[0], tile_attribute_name, False)
    # The setattr loop above can still be queued at subscribe time, and each
    # update pushes another True event ahead of this False.
    change_event_callbacks["attribute_change"].assert_change_event(
        False, lookahead=10, consume_nonmatches=True
    )

    setattr(mock_tile_device_proxies[0], tile_attribute_name, True)
    change_event_callbacks["attribute_change"].assert_change_event(True)

    mock_tile_device_proxies[1].push_invalid_change_event(tile_attribute_name)
    change_event_callbacks["attribute_change"].assert_change_event(False)


@pytest.mark.parametrize(
    ["attribute_name", "tile_values", "expected_value"],
    [
        pytest.param(
            "staticTimeDelays",
            lambda i: [float(i)] * 32,
            lambda n: [float(i) for i in range(n) for _ in range(32)],
            id="staticTimeDelays",
        ),
        pytest.param(
            "preaduLevels",
            lambda i: [float(i + 10)] * 32,
            lambda n: [float(i + 10) for i in range(n) for _ in range(32)],
            id="preaduLevels",
        ),
        pytest.param(
            "channeliserRounding",
            lambda i: [i] * 512,
            lambda n: [[i] * 512 if i < n else [0] * 512 for i in range(16)],
            id="channeliserRounding",
        ),
        pytest.param(
            "tileProgrammingState",
            lambda i: "Synchronised" if i % 2 == 0 else "Initialised",
            lambda n: tuple(
                "Synchronised" if i % 2 == 0 else "Initialised" for i in range(n)
            ),
            id="tileProgrammingState",
        ),
    ],
)
def test_station_array_change_events(
    on_station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    change_event_callbacks: MockTangoEventCallbackGroup,
    num_tiles: int,
    attribute_name: str,
    tile_values: Callable[[int], Any],
    expected_value: Callable[[int], Any],
) -> None:
    """
    Test that per-tile array attributes push change events on tile updates.

    :param on_station_device: the SPS station Tango device under test.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    :param num_tiles: the number of mock tiles
    :param attribute_name: the attribute on the station, which is also the
        name of the per-tile attribute it aggregates.
    :param tile_values: the value each tile reports, as a function of the
        logical tile id.
    :param expected_value: the expected station attribute value, as a
        function of the number of tiles.
    """
    on_station_device.subscribe_event(
        attribute_name,
        EventType.CHANGE_EVENT,
        change_event_callbacks["attribute_change"],
    )
    # Discard the initial value pushed on subscription.
    change_event_callbacks["attribute_change"].assert_against_call()

    for i, tile in enumerate(mock_tile_device_proxies):
        setattr(tile, attribute_name, tile_values(i))

    # Every tile update pushes an event for the whole station attribute, on
    # top of any still-arriving subscription bootstrap events, so look well
    # ahead for the one carrying every tile's new value.
    change_event_callbacks["attribute_change"].assert_change_event(
        expected_value(num_tiles), lookahead=20
    )


def test_tile_communication_lost_invalidates_caches(
    on_station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    num_tiles: int,
) -> None:
    """
    Test that losing communication with a tile invalidates its cached values.

    A tile we can no longer talk to pushes no ATTR_INVALID events, so the
    station must invalidate that tile's cached readings itself, rather than
    presenting its last reported values as current.

    :param on_station_device: the SPS station Tango device under test.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param num_tiles: the number of mock tiles
    """
    lost_tile = 1
    for i, tile in enumerate(mock_tile_device_proxies):
        tile.tileProgrammingState = "Synchronised"
        tile.staticTimeDelays = [float(i)] * 32
        tile.temperatures_board = float(i)
        tile.pllLocked = True
    mock_tile_device_proxies[-1].cspRounding = [5] * 384

    on_station_device.MockTileCommunicationLost(lost_tile)

    expected_delays = [
        np.nan if i == lost_tile else float(i)
        for i in range(num_tiles)
        for _ in range(32)
    ]
    # The assertion for change_event with nans is not supported
    # very well by the MockTangoEventCallbackGroup
    # We use a _wait_for_attribute_value_nan_ok instead.
    assert _wait_for_attribute_value_nan_ok(
        on_station_device, "staticTimeDelays", expected_delays
    )
    assert _wait_for_attribute_value_nan_ok(
        on_station_device,
        "channeliserRounding",
        _expected_channeliser_rounding(num_tiles, invalid_tile=lost_tile),
    )
    assert _wait_for_attribute_value_nan_ok(
        on_station_device,
        "tileProgrammingState",
        ["Unknown" if i == lost_tile else "Synchronised" for i in range(num_tiles)],
    )

    other_temperatures = [float(i) for i in range(num_tiles) if i != lost_tile]
    assert _wait_for_attribute_value_nan_ok(
        on_station_device,
        "boardTemperaturesSummary",
        [
            min(other_temperatures),
            sum(other_temperatures) / len(other_temperatures),
            max(other_temperatures),
        ],
    )
    assert not on_station_device.pllLockedSummary
    assert not on_station_device.isBeamformerRunning
    # cspRounding doubles as the configured value, so it is not invalidated.
    assert list(on_station_device.cspRounding) == [5] * 384


def test_stations_daq_trl(station_device: SpsStation) -> None:
    """
    Test that SPSStation properly stores its DAQ TRL.

    Tests that SPSStation initialises its DAQ TRL properly and is
        able to change its value.

    :param station_device: The station device to use.
    """
    assert station_device.LMCdaqTRL == get_lmc_daq_name()

    station_device.LMCdaqTRL = "NEW_DAQ_TRL"  # type: ignore[method-assign]

    assert station_device.LMCdaqTRL == "NEW_DAQ_TRL"


@pytest.mark.xfail(
    strict=True,  # fail when it start passing.
    reason=(
        "The addition of the wren_trl caused intermittent Python test failures. "
        "The tests also appear to pass if _evaluate_power_state is called from "
        "_update_communication_state when the communication state becomes "
        "ESTABLISHED. However, this has not been investigated thoroughly. "
        "For now, I am removing the change that caused the intermittent test "
        "failures and marking this issue as expected to fail until it can be "
        "properly addressed."
    ),
)
def test_stations_wren_trl(station_device: SpsStation) -> None:
    """
    Test that SPSStation properly stores its WREN TRL.

    Tests that SPSStation initialises its WREN TRL properly

    :param station_device: The station device to use.
    """
    assert station_device.WrenTRL == get_wren_name()


def test_stations_wren_health_check_fail_on_timeout(station_device: SpsStation) -> None:
    """
    Test that SPSStation properly exposes WREN health check fail on timeout flag.

    :param station_device: The station device to use.

    """
    # Check the initial value is the same as the device property
    assert (
        station_device.WrenHealthCheckFailOnTimeout
        == station_device.WRENHealthCheckFailOnTimeout
    )

    # Toggle the value
    new_value = not station_device.WRENHealthCheckFailOnTimeout

    # Set the value
    station_device.WrenHealthCheckFailOnTimeout = (  # type: ignore[method-assign]
        new_value
    )

    # Check the new value has been set
    assert station_device.WrenHealthCheckFailOnTimeout == new_value


def test_stations_wren_health_check_timeout(station_device: SpsStation) -> None:
    """
    Test that SPSStation properly exposes WREN health check timeout.

    :param station_device: The station device to use.

    """
    # Check the initial value is the same as the device property
    assert (
        station_device.WrenHealthCheckTimeout == station_device.WRENHealthCheckTimeout
    )

    # Increment the value
    new_value = station_device.WRENHealthCheckTimeout + 1

    # Set the value
    station_device.WrenHealthCheckTimeout = new_value  # type: ignore[method-assign]

    # Check the new value has been set
    assert station_device.WrenHealthCheckTimeout == new_value


def _prepare_station_for_calibration(
    station_device: SpsStation,
    daq_device: DeviceProxy,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    mock_daq_device_proxy: unittest.mock.Mock,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Bring the station online with synchronised tiles and a running DAQ.

    :param station_device: The station device to use.
    :param daq_device: the DAQ device proxy that would receive the data
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param mock_daq_device_proxy: A fixture returning a mocked MccsDaqReceiver device.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    daq_device.adminMode = 0

    for tile in mock_tile_device_proxies:
        tile.tileProgrammingState = "Synchronised"
    time.sleep(0.1)

    def _mocked_daq_status_callable_started() -> str:
        return json.dumps(
            {
                "Running Consumers": [["CORRELATOR_DATA", 8]],
                "Receiver Interface": "eth0",
                "Receiver Ports": [4660],
                "Receiver IP": ["10.244.170.166"],
                "Bandpass Monitor": False,
                "Daq Health": ["OK", 0],
            }
        )

    mock_daq_device_proxy.configure_mock(DaqStatus=_mocked_daq_status_callable_started)


def _mock_daq_stopped(mock_daq_device_proxy: unittest.mock.Mock) -> None:
    """
    Make the mocked DAQ report that it has no running consumers.

    :param mock_daq_device_proxy: A fixture returning a mocked MccsDaqReceiver device.
    """

    def _mocked_daq_status_callable_stopped() -> str:
        return json.dumps(
            {
                "Running Consumers": [],
                "Receiver Interface": "eth0",
                "Receiver Ports": [4660],
                "Receiver IP": ["10.244.170.166"],
                "Bandpass Monitor": False,
                "Daq Health": ["OK", 0],
            }
        )

    mock_daq_device_proxy.configure_mock(DaqStatus=_mocked_daq_status_callable_stopped)


def test_AcquireDataForCalibration(
    station_device: SpsStation,
    daq_device: DeviceProxy,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    mock_daq_device_proxy: unittest.mock.Mock,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test the AcquireDaqtaForCalibration command.

    :param station_device: The station device to use.
    :param daq_device: the DAQ device proxy that would receive the data
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param mock_daq_device_proxy: A fixture returning a mocked MccsDaqReceiver device.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    first_channel = 106
    last_channel = 106

    _prepare_station_for_calibration(
        station_device,
        daq_device,
        mock_tile_device_proxies,
        mock_daq_device_proxy,
        change_event_callbacks,
    )
    start_time = datetime.datetime.strftime(
        datetime.datetime.fromtimestamp(time.time() + 5), "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    [_], [command_id] = station_device.AcquireDataForCalibration(
        json.dumps(
            {
                "start_time": start_time,
                "first_channel": first_channel,
                "last_channel": last_channel,
            }
        )
    )
    tile_command_mock: MockCallable = getattr(
        mock_tile_device_proxies[0], "SendDataSamples"
    )

    tile_command_mock.assert_next_call(
        json.dumps(
            {
                "start_time": start_time,
                "data_type": "channel",
                "first_channel": first_channel,
                "last_channel": last_channel,
                "n_samples": 1835008,
            }
        )
    )
    assert (
        json.loads(daq_device.DaqStatus())["Running Consumers"][0][0]
        == "CORRELATOR_DATA"
    )
    station_device.MockCalibrationDataReceived(last_channel)

    _mock_daq_stopped(mock_daq_device_proxy)

    assert_against_lrc_finished(station_device, command_id, "COMPLETED", timeout=20.0)


def test_AcquireDataForCalibration_duplicate_events(
    station_device: SpsStation,
    daq_device: DeviceProxy,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    mock_daq_device_proxy: unittest.mock.Mock,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test that duplicate data received events do not break the acquisition.

    DAQ can report the same channel more than once. The command must still
    complete, and must not report a channel it received as dropped.

    :param station_device: The station device to use.
    :param daq_device: the DAQ device proxy that would receive the data
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param mock_daq_device_proxy: A fixture returning a mocked MccsDaqReceiver device.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    first_channel = 106
    last_channel = 107

    _prepare_station_for_calibration(
        station_device,
        daq_device,
        mock_tile_device_proxies,
        mock_daq_device_proxy,
        change_event_callbacks,
    )

    [_], [command_id] = station_device.AcquireDataForCalibration(
        json.dumps(
            {
                "first_channel": first_channel,
                "last_channel": last_channel,
            }
        )
    )
    tile_command_mock: MockCallable = getattr(
        mock_tile_device_proxies[0], "SendDataSamples"
    )
    # Wait for the data to be requested, so we know the station is listening.
    tile_command_mock.assert_next_call(unittest.mock.ANY)

    # DAQ reports the first channel twice, then the last channel.
    station_device.MockCalibrationDataReceived(first_channel)
    station_device.MockCalibrationDataReceived(first_channel)
    station_device.MockCalibrationDataReceived(last_channel)

    _mock_daq_stopped(mock_daq_device_proxy)

    assert_against_lrc_finished(station_device, command_id, "COMPLETED", timeout=20.0)
    completed_task = get_lrc_finished(station_device, command_id)
    assert completed_task["result"][1]["dropped_channels"] == []


def test_TriggerAdcEqualisation(
    station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test the TriggerAdcEqualisation command.

    :param station_device: The station device to use.
    :param mock_tile_device_proxies: mock tile proxies that have been
        configured with the required tile behaviours.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    station_device.MockSubracksOn()
    station_device.MockTilesOn()
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)

    for mock_tile in mock_tile_device_proxies:
        mock_tile.tileProgrammingState = "Synchronised"

    args = json.dumps({"target_adc": 18, "bias": 0.5})

    execute_lrc_to_completion(
        station_device,
        command_name="TriggerAdcEqualisation",
        command_arguments=args,
        timeout=24,  # 20 measurements of 1 second each + buffer
    )


def test_health(
    station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    mock_subrack_device_proxy: unittest.mock.Mock,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test station health rollup.

    :param station_device: The station device to use.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param mock_subrack_device_proxy: mock subrack proxy that has been configured with
        the required behaviours.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    # 1 Station, 1 Mock Subrack, 4 Mock Tiles.
    tile_trls = [get_tile_name(i + 1) for i in range(4)]
    subrack_trls = [get_subrack_name(1)]

    station_device.subscribe_event(
        "healthState",
        EventType.CHANGE_EVENT,
        change_event_callbacks["health_state"],
    )
    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    for mock in mock_tile_device_proxies:
        # Mock the tileprogrammingstate to Synchronised
        mock.configure_mock(tileProgrammingState="Synchronised")

    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)

    change_event_callbacks["health_state"].assert_change_event(HealthState.UNKNOWN)
    # The station holds a cache of Unknown for the Tilprogrammingstatus.
    # Once the subscrption to the tile is made we identify each being in the
    # Synchronised state, therefore we transition UNKNOWN->FAILED->OK.
    change_event_callbacks["health_state"].assert_change_event(HealthState.FAILED)
    change_event_callbacks["health_state"].assert_change_event(HealthState.OK)
    assert station_device.healthState == HealthState.OK

    # Set device health to trigger each degraded/failure.

    # --- 2 Degraded Tiles = Degraded ---
    for i in range(2):
        station_device.MockSubdeviceHealth(
            json.dumps({"device": tile_trls[i], "health": HealthState.DEGRADED})
        )
    change_event_callbacks["health_state"].assert_change_event(HealthState.DEGRADED)
    assert station_device.healthState == HealthState.DEGRADED
    # Reset Tile health.
    for i in range(2):
        station_device.MockSubdeviceHealth(
            json.dumps({"device": tile_trls[i], "health": HealthState.OK})
        )
    change_event_callbacks["health_state"].assert_change_event(HealthState.OK)
    assert station_device.healthState == HealthState.OK

    # --- 1 Failed Tile = Failed ---
    station_device.MockSubdeviceHealth(
        json.dumps({"device": tile_trls[3], "health": HealthState.FAILED})
    )
    change_event_callbacks["health_state"].assert_change_event(HealthState.FAILED)
    assert station_device.healthState == HealthState.FAILED
    # Reset Tile health.
    station_device.MockSubdeviceHealth(
        json.dumps({"device": tile_trls[3], "health": HealthState.OK})
    )
    change_event_callbacks["health_state"].assert_change_event(HealthState.OK)
    assert station_device.healthState == HealthState.OK

    # --- 1 Subrack Degraded = Degraded ---
    station_device.MockSubdeviceHealth(
        json.dumps({"device": subrack_trls[0], "health": HealthState.DEGRADED})
    )
    change_event_callbacks["health_state"].assert_change_event(HealthState.DEGRADED)
    assert station_device.healthState == HealthState.DEGRADED
    # Reset Subrack health.
    station_device.MockSubdeviceHealth(
        json.dumps({"device": subrack_trls[0], "health": HealthState.OK})
    )
    change_event_callbacks["health_state"].assert_change_event(HealthState.OK)
    assert station_device.healthState == HealthState.OK

    # --- 1 Subrack Failed = Failed ---
    station_device.MockSubdeviceHealth(
        json.dumps({"device": subrack_trls[0], "health": HealthState.FAILED})
    )
    change_event_callbacks["health_state"].assert_change_event(HealthState.FAILED)
    assert station_device.healthState == HealthState.FAILED
    # Reset Subrack health.
    station_device.MockSubdeviceHealth(
        json.dumps({"device": subrack_trls[0], "health": HealthState.OK})
    )
    change_event_callbacks["health_state"].assert_change_event(HealthState.OK)
    assert station_device.healthState == HealthState.OK


def test_health_events_share_timestamp(
    station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test that one health update gives the same timestamp to both health events.

    :param station_device: The station device to use.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    tile_trl = get_tile_name(1)
    for mock in mock_tile_device_proxies:
        mock.configure_mock(tileProgrammingState="Synchronised")

    station_device.subscribe_event(
        "healthState",
        EventType.CHANGE_EVENT,
        change_event_callbacks["health_state"],
    )
    station_device.subscribe_event(
        "healthReport",
        EventType.CHANGE_EVENT,
        change_event_callbacks["health_report"],
    )
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["health_state"].assert_change_event(
        HealthState.OK, lookahead=5, consume_nonmatches=True
    )
    change_event_callbacks["health_report"].assert_change_event(
        json.dumps({}), lookahead=30, consume_nonmatches=True
    )

    station_device.MockSubdeviceHealth(
        json.dumps({"device": tile_trl, "health": HealthState.FAILED})
    )
    state_event = change_event_callbacks["health_state"].assert_change_event(
        HealthState.FAILED
    )["call_args"][0]
    # The mocked health gives no reason, so the station gives a generic one.
    report_event = change_event_callbacks["health_report"].assert_change_event(
        json.dumps(
            {
                "tiles": {tile_trl: "FAILED"},
                "details": {
                    tile_trl: {"reason": f"{tile_trl} is FAILED", "remedy": ""}
                },
            }
        )
    )["call_args"][0]
    assert state_event.attr_value.time.totime() == (
        report_event.attr_value.time.totime()
    )


def _health_details(station_device: SpsStation) -> dict[str, dict[str, str]]:
    """
    Read the details of the station's healthReport.

    :param station_device: the SPS station Tango device under test.
    :return: the reason and remedy of each source that is not OK.
    """
    return json.loads(station_device.healthReport).get("details", {})


def test_health_report_details(
    station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test the reasons and remedies of the station's own checks in healthReport.

    Each check gives its reason and remedy while it is not OK, and its
    details are removed once it is OK again. When the station goes
    OFFLINE, every source gives the offline reason and remedy.

    :param station_device: the SPS station Tango device under test.
    :param mock_tile_device_proxies: mock tile proxies that have been
        configured with the required tile behaviours.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    tile_trls = [get_tile_name(i + 1) for i in range(len(mock_tile_device_proxies))]
    subrack_trls = [get_subrack_name(1)]
    last_tile = len(mock_tile_device_proxies) - 1
    for mock in mock_tile_device_proxies:
        mock.configure_mock(tileProgrammingState="Synchronised")
    station_device.subscribe_event(
        "healthState",
        EventType.CHANGE_EVENT,
        change_event_callbacks["health_state"],
    )
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["health_state"].assert_change_event(
        HealthState.OK, lookahead=5, consume_nonmatches=True
    )
    assert _health_details(station_device) == {}

    # PPS delay spread over the FAILED threshold. The defaults are
    # DEGRADED at >= 4, and FAILED at > 9.
    delays = [0, 1, 11, 2]
    station_device.MockComponentStateChange(
        json.dumps({"ppsDelaySpread": 11, "synchronisedPpsDelays": delays})
    )
    assert _health_details(station_device)["self"] == {
        "reason": HealthDetailText.PPS_REASON.format(
            spread=11, degraded=4, failed=9, delays=delays
        ),
        "remedy": HealthDetailText.PPS_REMEDY.value,
    }
    station_device.MockComponentStateChange(
        json.dumps({"ppsDelaySpread": 0, "synchronisedPpsDelays": [0, 0, 0, 0]})
    )
    assert "self" not in _health_details(station_device)

    # One tile not Synchronised.
    station_device.MockTileProgrammingStateChange(
        json.dumps({"tile_id": 1, "value": "Unknown"})
    )
    tiles_by_state = {
        "Synchronised": [i for i in range(len(tile_trls)) if i != 1],
        "Unknown": [1],
    }
    assert _health_details(station_device)["tile_programming_state"] == {
        "reason": HealthDetailText.TILE_PROGRAMMING_STATE_REASON.format(
            tiles_by_state=tiles_by_state
        ),
        "remedy": HealthDetailText.TILE_PROGRAMMING_STATE_REMEDY.value,
    }
    station_device.MockTileProgrammingStateChange(
        json.dumps({"tile_id": 1, "value": "Synchronised"})
    )
    assert "tile_programming_state" not in _health_details(station_device)

    # The final tile flags beamformer packets.
    station_device.MockTileFlaggedCountChange(
        json.dumps({"tile_id": last_tile, "fpga0_count": 5, "fpga1_count": 0})
    )
    assert _health_details(station_device)["beamformer_flagged_count"] == {
        "reason": HealthDetailText.FLAGGED_COUNT_NON_ZERO_REASON.format(
            tile_id=last_tile, fpgas="fpga0"
        ),
        "remedy": HealthDetailText.FLAGGED_COUNT_NON_ZERO_REMEDY.value,
    }
    station_device.MockTileFlaggedCountChange(
        json.dumps({"tile_id": last_tile, "fpga0_count": 0, "fpga1_count": 0})
    )
    assert "beamformer_flagged_count" not in _health_details(station_device)

    # Offline, every source is UNKNOWN, with the offline reason.
    station_device.adminMode = AdminMode.OFFLINE  # type: ignore[assignment]
    offline_details = {
        "reason": HealthDetailText.OFFLINE_REASON.format(admin_mode="OFFLINE"),
        "remedy": HealthDetailText.OFFLINE_REMEDY.value,
    }
    station_sources = [
        "self",
        "tile_programming_state",
        "beamformer_daisy_chain",
        "tile_data_routing",
        "beamformer_flagged_count",
    ]
    assert _health_details(station_device) == {
        source: offline_details for source in station_sources + subrack_trls + tile_trls
    }


@pytest.mark.parametrize(
    "admin_mode", [AdminMode.OFFLINE, AdminMode.NOT_FITTED, AdminMode.RESERVED]
)
def test_admin_mode_health_details_offline(admin_mode: AdminMode) -> None:
    """
    Test that every source gets the offline details while not online.

    :param admin_mode: the station's adminMode.
    """
    devices = ["low-mccs/tile/t1", "low-mccs/subrack/s1", "low-mccs/wren/w1"]
    details = _admin_mode_health_details(admin_mode, devices, "low-mccs/wren/w1", 0.0)
    offline_details = {
        "reason": HealthDetailText.OFFLINE_REASON.format(admin_mode=admin_mode.name),
        "remedy": HealthDetailText.OFFLINE_REMEDY.value,
    }
    assert details == {
        source: offline_details
        for source in [
            "self",
            "tile_programming_state",
            "beamformer_daisy_chain",
            "tile_data_routing",
            "beamformer_flagged_count",
            *devices,
        ]
    }


@pytest.mark.parametrize("admin_mode", [AdminMode.ONLINE, AdminMode.ENGINEERING])
def test_admin_mode_health_details_awaiting(admin_mode: AdminMode) -> None:
    """
    Test that every source gets the awaiting details when coming online.

    Each of the station's own checks, each device, and WREN, has its own
    remedy.

    :param admin_mode: the station's adminMode.
    """
    tile, subrack, wren = (
        "low-mccs/tile/t1",
        "low-mccs/subrack/s1",
        "low-mccs/wren/w1",
    )
    # 2026-01-02T03:04:05+00:00
    timestamp = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc).timestamp()
    details = _admin_mode_health_details(
        admin_mode, [tile, subrack, wren], wren, timestamp
    )
    reason = HealthDetailText.AWAITING_REASON.format(since="2026-01-02T03:04:05+00:00")
    assert details == {
        "self": {
            "reason": reason,
            "remedy": HealthDetailText.AWAITING_PPS_REMEDY.value,
        },
        "tile_programming_state": {
            "reason": reason,
            "remedy": HealthDetailText.AWAITING_TILE_PROGRAMMING_STATE_REMEDY.value,
        },
        "beamformer_daisy_chain": {
            "reason": reason,
            "remedy": HealthDetailText.AWAITING_DAISY_CHAIN_REMEDY.value,
        },
        "tile_data_routing": {
            "reason": reason,
            "remedy": HealthDetailText.AWAITING_TILE_DATA_ROUTING_REMEDY.value,
        },
        "beamformer_flagged_count": {
            "reason": reason,
            "remedy": HealthDetailText.AWAITING_FLAGGED_COUNT_REMEDY.value,
        },
        tile: {
            "reason": reason,
            "remedy": HealthDetailText.AWAITING_DEVICE_REMEDY.format(device=tile),
        },
        subrack: {
            "reason": reason,
            "remedy": HealthDetailText.AWAITING_DEVICE_REMEDY.format(device=subrack),
        },
        wren: {
            "reason": reason,
            "remedy": HealthDetailText.WREN_AWAITING_REMEDY.format(device=wren),
        },
    }


@pytest.mark.parametrize(
    ("health", "details", "expected_reason"),
    [
        pytest.param(
            HealthState.UNKNOWN,
            None,
            HealthDetailText.WREN_UNKNOWN_REASON.format(device="low-mccs/wren/w1"),
            id="unknown, no healthInfo",
        ),
        pytest.param(
            HealthState.DEGRADED,
            None,
            HealthDetailText.WREN_REASON.format(
                device="low-mccs/wren/w1", state="DEGRADED"
            ),
            id="degraded, no healthInfo",
        ),
        pytest.param(
            HealthState.FAILED,
            {"reason": "PTP is not locked"},
            "PTP is not locked",
            id="failed, with healthInfo",
        ),
    ],
)
def test_wren_health_details(
    health: HealthState,
    details: dict[str, str] | None,
    expected_reason: str,
) -> None:
    """
    Test the reason and remedy that the station gives for WREN.

    WREN's own reason, from its healthInfo, replaces the generic one. The
    remedy is always the station's.

    :param health: WREN's health.
    :param details: the details from WREN's healthInfo, or None.
    :param expected_reason: the reason that the station should give.
    """
    wren = "low-mccs/wren/w1"
    assert _wren_health_details(wren, health, details) == {
        "reason": expected_reason,
        "remedy": HealthDetailText.WREN_REMEDY.format(device=wren),
    }


def test_detailed_health_report() -> None:
    """
    Test that healthReport adds flat details to the rollup's health report.

    A source that gives no details gets the generic reason, and an empty
    remedy. A report of only OK sources has no details.
    """
    tile_details = {"reason": "temperatures_board is in ATTR_WARNING", "remedy": "r"}
    summary: Any = {
        "self": HealthState.DEGRADED,
        "tile_programming_state": HealthState.OK,
        "tiles": {
            "low-mccs/tile/t1": HealthState.DEGRADED,
            "low-mccs/tile/t2": HealthState.OK,
        },
    }
    assert _detailed_health_report(summary, {"low-mccs/tile/t1": tile_details}) == {
        **health_report(summary),
        "details": {
            "self": {
                "reason": HealthDetailText.GENERIC_REASON.format(
                    source="self", state="DEGRADED"
                ),
                "remedy": "",
            },
            "low-mccs/tile/t1": tile_details,
        },
    }

    all_ok: Any = {
        "self": HealthState.OK,
        "tiles": {"low-mccs/tile/t1": HealthState.OK},
    }
    assert "details" not in _detailed_health_report(all_ok, {})


def test_programing_state_health_rollup(
    station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test station health rollup.

    :param station_device: The station device to use.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    station_device.subscribe_event(
        "healthState",
        EventType.CHANGE_EVENT,
        change_event_callbacks["health_state"],
    )
    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)

    change_event_callbacks["health_state"].assert_change_event(HealthState.UNKNOWN)
    change_event_callbacks["health_state"].assert_change_event(HealthState.FAILED)
    change_event_callbacks["health_state"].assert_not_called()

    tile_trls = [get_tile_name(i + 1) for i in range(4)]
    subrack_trls = [get_subrack_name(1)]
    devices = subrack_trls + tile_trls

    # Set all device healths to OK. Station should be OK.
    for device in devices:
        station_device.MockSubdeviceHealth(
            json.dumps({"device": device, "health": HealthState.OK})
        )

    # needs looksahead >= 5 because each tile change updates the state
    for tile_id in range(len(tile_trls)):
        station_device.MockTileProgrammingStateChange(
            json.dumps(
                {
                    "tile_id": tile_id,
                    "value": "Synchronised",
                }
            )
        )

    change_event_callbacks["health_state"].assert_change_event(HealthState.OK)
    assert station_device.healthState == HealthState.OK
    change_event_callbacks["health_state"].assert_not_called()
    station_device.MockTileProgrammingStateChange(
        json.dumps(
            {
                "tile_id": 1,
                "value": "Unknown",
            }
        )
    )

    change_event_callbacks["health_state"].assert_change_event(HealthState.FAILED)
    change_event_callbacks["health_state"].assert_not_called()
    station_device.MockTileProgrammingStateChange(
        json.dumps(
            {
                "tile_id": 1,
                "value": "Synchronised",
            }
        )
    )
    change_event_callbacks["health_state"].assert_change_event(HealthState.OK)
    assert station_device.healthState == HealthState.OK


@pytest.mark.parametrize(
    ("expected_init_params", "new_params"),
    [
        pytest.param(
            {
                "subrack_degraded": 0.05,
                "subrack_failed": 0.2,
                "tile_degraded": 0.05,
                "tile_failed": 0.2,
                "wren_degraded": 1.0,
                "wren_failed": 1.0,
                "pps_delta_degraded": HEALTH_PPS_DELAY_DEGRADED_INITIAL_VALUE,
                "pps_delta_failed": HEALTH_PPS_DELAY_FAILED_INITIAL_VALUE,
                # Expect these to be overwritten
                "subracks": HEALTH_ROLLUP_SUBRACKS_INITIAL_VALUE,
                # Expect these to be overwritten
                "tiles": HEALTH_ROLLUP_TILES_INITIAL_VALUE,
                "wren": HEALTH_ROLLUP_WREN_INITIAL_VALUE,
            },
            {
                "subrack_degraded": 0.1,
                "subrack_failed": 0.3,
                "tile_degraded": 0.07,
                "tile_failed": 0.2,
                "wren_degraded": 0.5,
                "wren_failed": 0.5,
                "pps_delta_degraded": 6,
                "pps_delta_failed": 10,
            },
            id="Check correct initial values, write new and "
            "verify new values have been written",
        )
    ],
)
def test_healthParams(
    station_device: SpsStation,
    expected_init_params: dict[str, float],
    new_params: dict[str, float],
) -> None:
    """
    Test for healthParams attributes.

    :param station_device: the SPS station Tango device under test.
    :param expected_init_params: the initial values which the health
        model is expected to have initially
    :param new_params: the new health rule params to pass to the health model
    """
    assert station_device.healthModelParams == json.dumps(expected_init_params)
    new_params_json = json.dumps(new_params)
    station_device.healthModelParams = new_params_json  # type: ignore[assignment]
    assert station_device.healthModelParams == new_params_json


@pytest.mark.parametrize(
    ("expected_init_params", "new_params"),
    [
        pytest.param(
            {
                "subrack_degraded": 0.05,
                "subrack_failed": 0.2,
                "tile_degraded": 0.05,
                "tile_failed": 0.2,
                "wren_degraded": 1.0,
                "wren_failed": 1.0,
                "pps_delta_degraded": HEALTH_PPS_DELAY_DEGRADED_INITIAL_VALUE,
                "pps_delta_failed": HEALTH_PPS_DELAY_FAILED_INITIAL_VALUE,
                # Expect these to be overwritten
                "subracks": HEALTH_ROLLUP_SUBRACKS_INITIAL_VALUE,
                # Expect these to be overwritten
                "tiles": HEALTH_ROLLUP_TILES_INITIAL_VALUE,
                "wren": HEALTH_ROLLUP_WREN_INITIAL_VALUE,
            },
            {
                "subrack_degraded": 0.1,
                "subrack_failed": 0.3,
                "tile_degraded": 0.07,
                "tile_failed": 0.2,
                "wren_degraded": 0.5,
                "wren_failed": 0.5,
                "pps_delta_degraded": 6,
                "pps_delta_failed": 10,
            },
            id="Check correct initial values, write new and "
            "verify new values have been written",
        )
    ],
)
def test_health_params_with_property_override(
    station_device: SpsStation,
    expected_init_params: dict[str, float],
    new_params: dict[str, float],
) -> None:
    """
    Test for healthParams attributes.

    :param station_device: the SPS station Tango device under test.
    :param expected_init_params: the initial values which the health
        model is expected to have initially
    :param new_params: the new health rule params to pass to the health model
    """
    assert station_device.healthModelParams == json.dumps(expected_init_params)
    new_params_json = json.dumps(new_params)
    station_device.healthModelParams = new_params_json  # type: ignore[assignment]
    assert station_device.healthModelParams == new_params_json


@pytest.mark.parametrize(
    ("input_json", "expected_json"),
    [
        pytest.param(None, HEALTH_PPS_DELAY_THRESHOLDS_PROPERTY_VALUE),
        pytest.param("", None),
        pytest.param(HEALTH_PPS_FORMAT % ("A", "1"), None),
        pytest.param(HEALTH_PPS_FORMAT % ("1", ""), None),
        pytest.param(HEALTH_PPS_ONE_FORMAT % ("16"), HEALTH_PPS_FORMAT % ("16", "9")),
        pytest.param(HEALTH_PPS_FORMAT % ("1", "2"), HEALTH_PPS_FORMAT % ("1", "2")),
    ],
)
def test_health_pps_threshold_property_set(
    station_device: SpsStation,
    input_json: str,
    expected_json: str,
) -> None:
    """
    Test HealthPPSDelayThresholds property set.

    :param station_device: the SPS station Tango device under test.
    :param input_json: value to set PPS delays threshold to.
    :param expected_json: value expected after setting threshold.
    """
    if expected_json is None:
        with pytest.raises(tango.DevFailed):
            station_device.healthPPSDelayThresholds = input_json
    else:
        if input_json is not None:
            station_device.healthPPSDelayThresholds = input_json  # type: ignore

        result = station_device.healthPPSDelayThresholds
        assert result is not None
        assert json.loads(result) == json.loads(expected_json)


@pytest.mark.parametrize(
    ("input_json", "expected_json"),
    [
        pytest.param(None, HEALTH_ROLLUP_THRESHOLDS_PROPERTY_VALUE),
        pytest.param("", None),
        pytest.param(HEALTH_ROLLUP_FORMAT % ("A", [3, 2, 1], [4, 5, 6]), None),
        pytest.param(HEALTH_ROLLUP_FORMAT % ([1, 2, 3], "", [1, 1, 1]), None),
        pytest.param(
            HEALTH_ROLLUP_ONE_FORMAT % ([1, 2, 3]),
            HEALTH_ROLLUP_FORMAT % ([1, 1, 1], [1, 1, 2], [1, 2, 3]),
        ),
        pytest.param(
            HEALTH_ROLLUP_FORMAT % ([1, 2, 3], [4, 5, 6], [7, 8, 9]),
            HEALTH_ROLLUP_FORMAT % ([1, 2, 3], [4, 5, 6], [7, 8, 9]),
        ),
    ],
)
def test_health_rollup_threshold_property_set(
    station_device: SpsStation, input_json: str, expected_json: str
) -> None:
    """
    Test HealthRollupThresholds property set.

    :param station_device: the SPS station Tango device under test.
    :param input_json: value to set rollup threshold to.
    :param expected_json: value expected after setting threshold.
    """
    if expected_json is None:
        with pytest.raises(tango.DevFailed):
            station_device.healthRollupThresholds = input_json
    else:
        if input_json is not None:
            station_device.healthRollupThresholds = input_json  # type: ignore

        result = station_device.healthRollupThresholds
        assert result is not None
        assert json.loads(result) == json.loads(expected_json)


def test_csp_set_reset(
    on_station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test the SetCspIngest and ResetCspIngest commands.

    :param on_station_device: The station device to use.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    assert on_station_device.state() == DevState.ON
    initial_csp_config = on_station_device.cspIngestConfig

    csp_ingest_config = json.dumps(
        {
            "destination_ip": "123.234.345.456",
            "source_port": 1234,
            "destination_port": 2345,
        }
    )
    rc, msg = on_station_device.SetCspIngest(csp_ingest_config)
    assert rc == ResultCode.OK, msg
    assert csp_ingest_config == on_station_device.cspIngestConfig

    rc, _ = on_station_device.ResetCspIngest()
    assert rc == ResultCode.OK
    assert initial_csp_config == on_station_device.cspIngestConfig


def test_beamformer_daisy_chain_health_rollup(
    station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test that beamformer daisy-chain validation feeds into the health rollup.

    Verifies that an invalid daisy chain drives healthState to FAILED and that
    restoring correct IPs brings it back to OK. Subscribes to beamformerDaisyChainValid
    AFTER health is OK so the event queue starts with exactly one item (the current
    value) and assert_change_event serves as a proper async synchronization point.

    :param station_device: the SPS station Tango device under test.
    :param mock_tile_device_proxies: mock tile proxies.
    :param change_event_callbacks: dictionary of Tango change event callbacks.
    """
    station_device.subscribe_event(
        "healthState",
        EventType.CHANGE_EVENT,
        change_event_callbacks["health_state"],
    )
    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    for mock in mock_tile_device_proxies:
        mock.configure_mock(tileProgrammingState="Synchronised")

    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["health_state"].assert_change_event(HealthState.UNKNOWN)
    change_event_callbacks["health_state"].assert_change_event(HealthState.FAILED)
    change_event_callbacks["health_state"].assert_change_event(HealthState.OK)

    station_device.subscribe_event(
        "beamformerDaisyChainValid",
        EventType.CHANGE_EVENT,
        change_event_callbacks["beamformerDaisyChainValid"],
    )
    # Mock tiles are configured with correct dst IPs, so daisy chain is already valid.
    change_event_callbacks["beamformerDaisyChainValid"].assert_change_event(True)
    change_event_callbacks["beamformerDaisyChainValid"].assert_not_called()
    change_event_callbacks["health_state"].assert_not_called()

    # Oh no someone broke it.
    station_device.MockTileFortyGbCoreConfigurationsChange(
        json.dumps(
            {
                "tile_id": 1,
                "value": [
                    {
                        "core_id": 0,
                        "arp_table_entry": 0,
                        "destination_ip": "1.2.3.4",
                        "destination_port": 4660,
                    },
                    {
                        "core_id": 0,
                        "arp_table_entry": 1,
                        "destination_ip": "10.0.0.156",
                        "destination_port": 4662,
                    },
                    {
                        "core_id": 1,
                        "arp_table_entry": 0,
                        "destination_ip": "10.0.0.157",
                        "destination_port": 4660,
                    },
                    {
                        "core_id": 1,
                        "arp_table_entry": 1,
                        "destination_ip": "10.0.0.157",
                        "destination_port": 4662,
                    },
                ],
            }
        )
    )
    change_event_callbacks["beamformerDaisyChainValid"].assert_change_event(False)
    change_event_callbacks["health_state"].assert_change_event(HealthState.FAILED)

    # Yay they fixed it.
    station_device.MockTileFortyGbCoreConfigurationsChange(
        json.dumps(
            {
                "tile_id": 1,
                "value": [
                    {
                        "core_id": 0,
                        "arp_table_entry": 0,
                        "destination_ip": "10.0.0.156",
                        "destination_port": 4660,
                    },
                    {
                        "core_id": 0,
                        "arp_table_entry": 1,
                        "destination_ip": "10.0.0.156",
                        "destination_port": 4662,
                    },
                    {
                        "core_id": 1,
                        "arp_table_entry": 0,
                        "destination_ip": "10.0.0.157",
                        "destination_port": 4660,
                    },
                    {
                        "core_id": 1,
                        "arp_table_entry": 1,
                        "destination_ip": "10.0.0.157",
                        "destination_port": 4662,
                    },
                ],
            }
        )
    )
    change_event_callbacks["beamformerDaisyChainValid"].assert_change_event(True)
    change_event_callbacks["health_state"].assert_change_event(HealthState.OK)


def test_beamformer_flagged_count_health_rollup(
    station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test that final-tile beamformer flagged counts feed into the health rollup.

    Verifies that a non-zero flagged count on the final tile drives healthState to
    DEGRADED, that counts on non-final tiles are ignored, and that clearing the counts
    restores health to OK. Subscribes to finalTileBeamformerFlaggedCountOk AFTER a
    zero-count baseline has been pushed so the initial event value is True.

    :param station_device: the SPS station Tango device under test.
    :param mock_tile_device_proxies: mock tile proxies.
    :param change_event_callbacks: dictionary of Tango change event callbacks.
    """
    station_device.subscribe_event(
        "healthState",
        EventType.CHANGE_EVENT,
        change_event_callbacks["health_state"],
    )
    station_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    for mock in mock_tile_device_proxies:
        mock.configure_mock(tileProgrammingState="Synchronised")

    station_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["health_state"].assert_change_event(HealthState.UNKNOWN)
    change_event_callbacks["health_state"].assert_change_event(HealthState.FAILED)
    change_event_callbacks["health_state"].assert_change_event(HealthState.OK)

    last_tile = len(mock_tile_device_proxies) - 1

    # Establish baseline: push 0,0 from final tile so the attribute reads True
    # before we subscribe, mirroring how mock tiles pre-configure correct dst IPs
    # in test_beamformer_daisy_chain_health_rollup.
    station_device.MockTileFlaggedCountChange(
        json.dumps({"tile_id": last_tile, "fpga0_count": 0, "fpga1_count": 0})
    )

    station_device.subscribe_event(
        "finalTileBeamformerFlaggedCountOk",
        EventType.CHANGE_EVENT,
        change_event_callbacks["finalTileBeamformerFlaggedCountOk"],
    )
    change_event_callbacks["finalTileBeamformerFlaggedCountOk"].assert_change_event(
        True
    )
    change_event_callbacks["finalTileBeamformerFlaggedCountOk"].assert_not_called()
    change_event_callbacks["health_state"].assert_not_called()

    # Non-final tile reporting non-zero counts must be ignored.
    station_device.MockTileFlaggedCountChange(
        json.dumps({"tile_id": 0, "fpga0_count": 5, "fpga1_count": 0})
    )
    change_event_callbacks["finalTileBeamformerFlaggedCountOk"].assert_not_called()
    change_event_callbacks["health_state"].assert_not_called()

    # Final tile reports non-zero fpga0 → DEGRADED.
    station_device.MockTileFlaggedCountChange(
        json.dumps({"tile_id": last_tile, "fpga0_count": 5, "fpga1_count": 0})
    )
    change_event_callbacks["finalTileBeamformerFlaggedCountOk"].assert_change_event(
        False
    )
    change_event_callbacks["health_state"].assert_change_event(HealthState.DEGRADED)

    # Final tile counts cleared → OK restored.
    station_device.MockTileFlaggedCountChange(
        json.dumps({"tile_id": last_tile, "fpga0_count": 0, "fpga1_count": 0})
    )
    change_event_callbacks["finalTileBeamformerFlaggedCountOk"].assert_change_event(
        True
    )
    change_event_callbacks["health_state"].assert_change_event(HealthState.OK)


def test_pointing_delays_timestamp(
    on_station_device: SpsStation,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test that pointingDelays carries the tiles' load time as its timestamp.

    Each tile stamps its pointing delays with the time they load at. The
    station publishes them once every tile is on the same set, with that
    time and ATTR_VALID quality.

    :param on_station_device: the SPS station Tango device under test.
    :param mock_tile_device_proxies: mock tile proxies that have been configured with
        the required tile behaviours.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    on_station_device.subscribe_event(
        "pointingDelays",
        EventType.CHANGE_EVENT,
        change_event_callbacks["attribute_change"],
    )
    # Discard the initial value pushed on subscription.
    change_event_callbacks["attribute_change"].assert_against_call()

    def next_event_at(timestamp: float) -> tango.EventData:
        # Tile bootstrap events arrive too, so look ahead for the wanted one.
        for _ in range(20):
            event = change_event_callbacks["attribute_change"].assert_change_event(
                Anything
            )["call_args"][0]
            if event.attr_value.time.totime() == pytest.approx(timestamp):
                return event
        raise AssertionError(f"No pointingDelays event at {timestamp}")

    load_time = 1_900_000_000.0
    for tile in mock_tile_device_proxies:
        tile.pointingDelays = (np.zeros((48, 32)), load_time, AttrQuality.ATTR_VALID)
    event = next_event_at(load_time)
    assert event.attr_value.quality == AttrQuality.ATTR_VALID

    # The tiles move on to the next delay set one by one. The station
    # publishes it once every tile has it.
    for tile in mock_tile_device_proxies:
        tile.pointingDelays = (
            np.ones((48, 32)),
            load_time + 5.0,
            AttrQuality.ATTR_VALID,
        )
    event = next_event_at(load_time + 5.0)
    assert event.attr_value.quality == AttrQuality.ATTR_VALID
    reading = on_station_device.read_attribute("pointingDelays")
    assert reading.time.totime() == pytest.approx(load_time + 5.0)
    assert reading.quality == AttrQuality.ATTR_VALID
