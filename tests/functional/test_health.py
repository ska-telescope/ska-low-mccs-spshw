# -*- coding: utf-8 -*-
# pylint: skip-file
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""This module contains the bdd test steps of the health aggregation."""

from __future__ import annotations

import json
import os
import time
from typing import Any, Callable, Generator

import numpy as np
import pytest
import requests
import tango
from pytest_bdd import given, parsers, scenario, scenarios, then, when
from ska_control_model import AdminMode, HealthState
from ska_tango_testing.mock.placeholders import Anything
from ska_tango_testing.mock.tango import MockTangoEventCallbackGroup

from tests.harness import (
    REAL_DAQ_STATION_LABEL,
    SpsTangoTestHarnessContext,
    get_station_label,
)
from tests.test_tools import tango_event_subscription

scenarios("./features/health.feature")


@scenario(
    "features/health.feature",
    "Failed when tile monitoring point is out of bounds",
)
def test_failed_when_tile_monitoring_point_is_out_of_bounds() -> None:
    """
    Run the scenario for the tile monitoring point test.

    The step fixtures change the thresholds back.
    """


@scenario(
    "features/health.feature",
    "Failed when subrack monitoring point is out of bounds",
)
def test_failed_when_subrack_monitoring_point_is_out_of_bounds() -> None:
    """
    Run the scenario for the subrack monitoring point test.

    The step fixtures change the thresholds back.
    """


@scenario(
    "features/health.feature",
    "Failed when subrack power monitoring point is out of bounds",
)
def test_failed_when_subrack_power_monitoring_point_is_out_of_bounds() -> None:
    """
    Run the scenario for the subrack power test.

    Any code in this scenario method is run at the *end* of the
    scenario.

    """
    pass


@scenario(
    "features/health.feature",
    "Health changes when healthThresholds changes",
)
def test_health_changes_when_healththresholds_changes(
    functional_test_context: SpsTangoTestHarnessContext,
) -> None:
    """
    Reset the Station health thresholds to defaults.

    Any code in this scenario method is run at the *end* of the
    scenario. The step fixtures change the subrack thresholds back.

    :param functional_test_context: the test context of the
        devices under test.
    """
    station_devices = functional_test_context.get_station_devices()
    new_health_params = {
        "subracks": [1, 1, 1],
    }
    for station in station_devices["Station"]:
        station.healthThresholds = json.dumps(new_health_params)


def set_tpm_attribute_in_simulator(
    host: str, port: int, attribute: str, values: list[float] | None
) -> None:
    """
    Set the TPM attribute in the subrack simulator.

    :param host: The Subrack simulator host.
    :param port: The Subrack simulator port.
    :param attribute: The attribute name to set.
    :param values: The values to set for the attribute.

    """
    assert values is not None and len(values) == 8

    # Create the URL
    url = f"http://{host}:{port}/get/json.htm"

    # Convert the values list to a JSON string and URL encode it
    values_json = json.dumps(values)

    # Create parameters
    params = {"type": "setattribute", "param": attribute, "value": values_json}

    # Make the request
    response = requests.get(url, params=params)

    # Ensure the response is OK
    assert response.json().get("status") == "OK"


def get_tpm_attribute_from_simulator(
    host: str, port: int, attribute: str
) -> list[float]:
    """
    Get the TPM attribute from the subrack simulator.

    :param host: The Subrack simulator host.
    :param port: The Subrack simulator port.
    :param attribute: The attribute name to get.

    :returns: The attribute values or None if not found.
    """
    # Create the URL
    url = f"http://{host}:{port}/get/json.htm"

    # Create parameters
    params = {"type": "getattribute", "param": attribute}

    # Get the response
    response = requests.get(url, params=params)

    # Get the JSON data
    result = response.json()

    # Ensure the response is OK
    assert result.get("status") == "OK"

    # Get the value
    values = result.get("value")
    assert values is not None and len(values) == 8
    return values


@pytest.fixture(name="command_info")
def command_info_fixture() -> dict[str, Any]:
    """
    Fixture to store command ID.

    :returns: Empty dictionary.
    """
    return {}


@pytest.fixture(name="attribute_read_info")
def attribute_read_fixture() -> dict[tuple[str, str], Any]:
    """
    Fixture to store attribute values, keyed by (device name, attribute name).

    :returns: Empty dict.
    """
    return {}


@pytest.fixture(name="excluded_tile_attributes")
def excluded_tile_attributes_fixture() -> list[str]:
    """
    Fixture to store attributes to exclude from Tile check.

    :returns: Attribute list.
    """
    return [
        "buildState",  # Mismatch between cpp and tango args.
        "clockPresent",  # Not yet implemented in ska-low-sps-tpm-api.
        "sysrefPresent",  # Not yet implemented in ska-low-sps-tpm-api.
        "_lrcEvent",  # Requires more setup than the test performs.
        "timing_pll_40g_count",  # This is only available in specific bios versions
        # (the simulator is configured to be on a version > 0.6.0 hence
        # this attibute has value None and is never updated)
    ] + [f"temperatures_adc{i}" for i in range(16)]


@pytest.fixture(name="station_label", scope="module")
def station_label_fixture() -> str:
    """
    Return the name of the station under test.

    When ``STATION_LABEL`` is unset these tests target the CI station
    with a real DAQ.

    :return: the name of the station under test.
    """
    return get_station_label(default=REAL_DAQ_STATION_LABEL)


@pytest.fixture(name="subrack_simulator_address")
def subrack_simulator_address_fixture(
    true_context: bool,
    functional_test_context: SpsTangoTestHarnessContext,
    subrack_address: tuple[str, int] | None,
    station_label: str,
    subrack_id: int,
) -> tuple[str, int]:
    """
    Return the address of the web server of the subrack simulator.

    In a test context this is the simulator the harness started (or the
    one at ``SUBRACK_ADDRESS``). In a deployment it is the simulator's k8s
    Service, which a hardware station does not have.

    :param true_context: whether to test against an existing Tango deployment
    :param functional_test_context: the test context of the devices under test.
    :param subrack_address: the address of a subrack server given by
        ``SUBRACK_ADDRESS``, or None.
    :param station_label: the label of the station under test.
    :param subrack_id: the ID number of the subrack in the station.

    :returns: the simulator's host name and port.
    """
    if not true_context:
        return subrack_address or functional_test_context.get_subrack_address(
            subrack_id
        )
    label = station_label.upper().replace("-", "_")
    port = os.getenv(f"SUBRACK_SIMULATOR_{label}_SR{subrack_id}_SERVICE_PORT")
    if port is None:
        pytest.skip("No simulator port set so probably no simulator available.")
    return f"subrack-simulator-{station_label}-sr{subrack_id}", int(port)


@pytest.fixture(name="get_device_online")
def get_device_online(
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> Callable:
    """
    Put a given device online if it isn't already.

    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.

    :returns: a callable to call when we want a device ONLINE.
    """

    def _get_device_online(device_proxy: tango.DeviceProxy) -> None:
        """
        Move a device to ONLINE.

        :param device_proxy: the tango DeviceProxy we want
            to bring ONLINE.
        """
        print(f"Turning {device_proxy.dev_name()} online")
        _state_tracker = MockTangoEventCallbackGroup("track_state", timeout=3)

        with tango_event_subscription(
            device_proxy,
            "state",
            tango.EventType.CHANGE_EVENT,
            _state_tracker["track_state"],
        ):
            if device_proxy.adminMode == AdminMode.OFFLINE:
                _state_tracker.assert_change_event(
                    "track_state", tango.DevState.DISABLE
                )

                device_proxy.adminMode = AdminMode.ONLINE
                _state_tracker.assert_change_event(
                    "track_state", tango.DevState.UNKNOWN
                )

            _state_tracker.assert_change_event("track_state", Anything)

    return _get_device_online


@given("the Station ppsDelays are corrected")
@then("the Station ppsDelays are corrected")
def station_delays_corrected(
    functional_test_context: SpsTangoTestHarnessContext,
    hw_context: bool,
) -> None:
    """
    Correct the pps delays.

    :param functional_test_context: the test context of the
        devices under test.
    :param hw_context: whether the deployment is against real hardware.
    """
    station_devices = functional_test_context.get_station_devices()

    def _wait_for_valid_pps_reading(timeout: float = 10.0) -> None:
        """
        Check for a valid reading before deadline exceeded.

        :param timeout: time to wait for condition in seconds.

        :raises TimeoutError: When the deadline is exceeded.
        """
        tiles = station_devices["Tiles"]
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            if all(
                tile.read_attribute("timing_pps_delay").quality
                == tango.AttrQuality.ATTR_VALID
                for tile in tiles
            ):
                return

            time.sleep(0.2)

        raise TimeoutError(f"PPS reading did not become valid within {timeout}s")

    # --------------------------------------------------------------
    # This attribute is polled by the PollingLoop.
    # After initialisation this can take a few poll loops to update.
    _wait_for_valid_pps_reading()
    # --------------------------------------------------------------

    for station in station_devices["Station"]:
        delays = list(station.ppsDelays)
        synchronised_delays = [d for d in delays if d != 0]
        if synchronised_delays:
            reference = min(synchronised_delays)
            corrections = [int(d - reference) if d != 0 else 0 for d in delays]
            station.ppsDelayCorrections = corrections
        if hw_context:
            # Real TPMs can have a wider ppsDelaySpread, so relax thresholds.
            station.healthThresholds = json.dumps(
                {"pps_delta_degraded": 10, "pps_delta_failed": 14}
            )


@given("the Station is online")
def station_online(
    functional_test_context: SpsTangoTestHarnessContext,
    get_device_online: Callable,
) -> None:
    """
    Put a station ONLINE.

    :param functional_test_context: the test context of the
        devices under test.
    :param get_device_online: a fixture to call to bring a device ONLINE
    """
    station_devices = functional_test_context.get_station_devices()
    for subrack in station_devices["Subracks"]:
        get_device_online(subrack)
    for tile in station_devices["Tiles"]:
        get_device_online(tile)
    for daq in station_devices["DAQs"]:
        get_device_online(daq)
    for station in station_devices["Station"]:
        get_device_online(station)


@given("the Station has been commanded to turn On")
@when("the Station has been commanded to turn On")
def station_on(
    functional_test_context: SpsTangoTestHarnessContext,
    command_info: dict[str, Any],
) -> None:
    """
    Command the station to turn on.

    :param functional_test_context: the test context of the
        devices under test.
    :param command_info: dictionary to store command ID.
    """
    station_devices = functional_test_context.get_station_devices()
    _, [command_id] = station_devices["Station"][0].On()
    command_info[station_devices["Station"][0].dev_name() + "On"] = command_id


@when("the Tiles are commanded to turn On")
def tiles_on(
    functional_test_context: SpsTangoTestHarnessContext,
    command_info: dict[str, Any],
) -> None:
    """
    Command the station to turn on.

    :param functional_test_context: the test context of the
        devices under test.
    :param command_info: dictionary to store command ID.
    """
    station_devices = functional_test_context.get_station_devices()
    for tile in station_devices["Tiles"]:
        tile.On()


@given("the Station has been commanded to turn to Standby")
def station_standby(functional_test_context: SpsTangoTestHarnessContext) -> None:
    """
    Command the station to turn to standby.

    :param functional_test_context: the test context of the
        devices under test.
    """
    station_devices = functional_test_context.get_station_devices()
    station_devices["Station"][0].Standby()


@then(parsers.cfparse("the Station {command} command finishes"))
def device_command_finishes(
    functional_test_context: SpsTangoTestHarnessContext,
    command: str,
    command_info: dict[str, Any],
    wait_for_command_completion: Callable,
) -> None:
    """
    Wait for a command to complete.

    :param wait_for_command_completion: a fixture that waits on
        the completion of a command.
    :param functional_test_context: the test context of the
        devices under test.
    :param command: command to wait for
    :param command_info: dictionary to store command ID.
    """
    station_devices = functional_test_context.get_station_devices()
    device = "Station"
    station_device = station_devices[device][0]
    wait_for_command_completion(station_device, command, command_info)


@pytest.fixture(name="wait_for_command_completion", scope="module")
def wait_for_command_completion_fixture() -> Callable:
    """
    Wait for the completion of the command.

    :return: a callable to call with device and command.
    """

    def _wait_for_command_completion(
        device: tango.DeviceProxy, command: str, command_info: dict[str, Any]
    ) -> None:
        command_id = command_info[device.dev_name() + command]
        count = 0
        while device.CheckLongRunningCommandStatus(command_id) != "COMPLETED":
            time.sleep(1)
            count += 1
            if count > 90:
                pytest.fail(
                    f"{device.dev_name()}.{command} did not complete: "
                    f"{device.CheckLongRunningCommandStatus(command_id)}"
                )

    return _wait_for_command_completion


@given(parsers.cfparse("the {device_group} reports that its {attribute} is {value}"))
@then(parsers.cfparse("the {device_group} reports that its {attribute} is {value}"))
def device_verify_attribute(
    functional_test_context: SpsTangoTestHarnessContext,
    device_group: str,
    station_name: str,
    attribute: str,
    value: str,
) -> None:
    """
    Verify that a device is in the desired state.

    :param functional_test_context: the test context of the
        devices under test.
    :param device_group: the device group to test.
    :param station_name: the name of the station under test.
    :param attribute: the attribute to verify the value of.
    :param value: the value to verify.
    """
    station_devices = functional_test_context.get_station_devices()
    device_proxys = station_devices[device_group]
    for device_proxy in device_proxys:
        enum_value = None
        if attribute == "state":
            enum_value = {
                "ON": tango.DevState.ON,
                "OFF": tango.DevState.OFF,
                "STANDBY": tango.DevState.STANDBY,
            }[value.upper()]
        elif attribute == "HealthState":
            enum_value = {
                "OK": HealthState.OK,
                "DEGRADED": HealthState.DEGRADED,
                "FAILED": HealthState.FAILED,
                "UNKNOWN": HealthState.UNKNOWN,
            }[value]
        timeout = 100
        device_value = None
        for _ in range(timeout):
            if attribute == "state":
                device_value = device_proxy.state()
            elif attribute == "HealthState":
                device_value = device_proxy.healthState
            if device_value == enum_value:
                print(
                    f"Device {device_proxy.dev_name()}  "
                    f"arrived at expected {attribute} = {device_value}!"
                )
                break
            time.sleep(1)

        if device_value != enum_value:
            # Try to ascertain reason.
            reason: str = "UNKNOWN"
            if attribute == "HealthState":
                reason = device_proxy.healthReport
            elif attribute == "state":
                reason = device_proxy.status()

            pytest.fail(
                f"Expected {device_proxy.dev_name()} : "
                f"{attribute} to be {enum_value} but got {device_value}, "
                f"Reason: {reason}"
            )


@pytest.fixture(name="tile_health_params_adjusted")
def tile_health_params_adjusted_fixture(
    functional_test_context: SpsTangoTestHarnessContext,
    change_alarms: Callable[..., None],
) -> Generator:
    """
    Adjust tile board temperature thresholds and reset on teardown.

    :param functional_test_context: the test context of the
        devices under test.
    :param change_alarms: changes alarm thresholds, and changes them back
        after the test.

    :yields: control back to the test.
    """
    station_devices = functional_test_context.get_station_devices()
    new_board_params = {
        "temperatures": {"board": {"min": 100, "max": 170}},
    }
    tile_devices = station_devices["Tiles"]
    for tile_device in tile_devices:
        if not tile_device.useAttributesForHealth:
            tile_device.healthModelParams = json.dumps(new_board_params)
        else:
            change_alarms(
                tile_device, "temperatures_board", min_alarm="100", max_alarm="170"
            )

    yield

    # Cleanup: Reset to defaults
    for tile_device in tile_devices:
        if not tile_device.useAttributesForHealth:
            tile_device.healthModelParams = "{}"


@when("the Tiles board temperature thresholds are adjusted")
def set_tile_health_params(
    tile_health_params_adjusted: None,
) -> None:
    """
    Set the board temperature thresholds of the Tile.

    Uses fixture to ensure cleanup after test.

    :param tile_health_params_adjusted: fixture that adjusts and cleans up.
    """
    pass


@pytest.fixture(name="tile_subrack_power_thresholds_exceeded")
def tile_subrack_power_thresholds_exceeded_fixture(
    functional_test_context: SpsTangoTestHarnessContext,
    subrack_simulator_address: tuple[str, int],
) -> Generator:
    """
    Simulate tile subrack power thresholds being exceeded and reset on teardown.

    :param functional_test_context: the test context of the
        devices under test.
    :param subrack_simulator_address: the subrack simulator's host and port.

    :yields: control back to the test.
    """
    station_devices = functional_test_context.get_station_devices()

    def _wait_for_subrack_tpmvoltages_to_change(
        subrack: tango.DeviceProxy, value: list[float]
    ) -> None:
        end_time = time.monotonic() + 20
        while np.array_equal(subrack.tpmvoltages, value):
            time.sleep(0.1)
            if time.monotonic() > end_time:
                print("Subrack.tpmVoltages did not change from initial value.")
                break

    subrack_device = station_devices["Subracks"][0]
    # The simulator service parameters
    host, port = subrack_simulator_address

    # Get current Subrack simulator values
    original_voltages = get_tpm_attribute_from_simulator(host, port, "tpm_voltages")

    # Get the highest alarm
    max_alarm = max(
        [
            float(tile.get_attribute_config("voltageDraw").alarms.max_alarm)
            for tile in station_devices["Tiles"]
        ]
    )

    # Set a voltage outside the alarm range
    new_voltages = [max_alarm + 1.0 for v in original_voltages]

    # Set the new voltages
    set_tpm_attribute_in_simulator(host, port, "tpm_voltages", new_voltages)

    # Wait for the subrack device to register the change.
    _wait_for_subrack_tpmvoltages_to_change(subrack_device, original_voltages)

    # Ensure the voltages are as expected
    validate_voltages = get_tpm_attribute_from_simulator(host, port, "tpm_voltages")
    assert all([abs(a - b) < 1e-3 for a, b in zip(new_voltages, validate_voltages)])

    # Here we yield in order to test the outcome of exceeding the thresholds.
    # When we return control to this function we are then able to reset the
    # voltages to their original values.
    yield

    # Reset the original voltages
    set_tpm_attribute_in_simulator(host, port, "tpm_voltages", original_voltages)
    # Wait for the subrack device to register the change.
    _wait_for_subrack_tpmvoltages_to_change(subrack_device, new_voltages)

    # Ensure the voltages are as expected
    validate_voltages = get_tpm_attribute_from_simulator(host, port, "tpm_voltages")
    assert all(
        [abs(a - b) < 1e-3 for a, b in zip(original_voltages, validate_voltages)]
    )


@when("the Subracks board temperature thresholds are adjusted")
@given("the Subracks board temperature thresholds are adjusted")
def set_subrack_health_params(
    functional_test_context: SpsTangoTestHarnessContext,
    change_alarms: Callable[..., None],
) -> None:
    """
    Set the board temperature thresholds of the Subrack.

    :param functional_test_context: the test context of the
        devices under test.
    :param change_alarms: changes alarm thresholds, and changes them back
        after the test.
    """
    station_devices = functional_test_context.get_station_devices()
    for subrack in station_devices["Subracks"]:
        change_alarms(
            subrack,
            "boardTemperatures",
            min_alarm="110",
            min_warning="120",
            max_warning="160",
            max_alarm="170",
        )


@when("the Tiles subrack power thresholds are exceeded")
def set_tile_subrack_power_thresholds_exceeded(
    tile_subrack_power_thresholds_exceeded: None,
) -> None:
    """
    Set tile subrack power attributes to exceed thresholds.

    Uses fixture to ensure cleanup after test.

    :param tile_subrack_power_thresholds_exceeded: fixture that sets values/cleans up.

    """
    pass


@when("the Station healthThresholds are adjusted")
def set_station_health_params(
    functional_test_context: SpsTangoTestHarnessContext,
) -> None:
    """
    Set the health thresholds of the Station.

    Changes the Station's healthThresholds for subracks from the default
    of [1, 1, 1] to [2, 2, 2] so that one failed subrack will not cause
    health to be FAILED.

    :param functional_test_context: the test context of the
        devices under test.
    """
    station_devices = functional_test_context.get_station_devices()
    new_health_params = {
        "subracks": [2, 2, 2],
    }
    for station in station_devices["Station"]:
        station.healthThresholds = json.dumps(new_health_params)


@when("all attributes are read on a Tile")
def read_all_tile_attributes(
    functional_test_context: SpsTangoTestHarnessContext,
    attribute_read_info: dict[tuple[str, str], Any],
    excluded_tile_attributes: list[str],
) -> None:
    """
    Read all attributes on a Tile, assert we got a value.

    :param functional_test_context: the test context of the
        devices under test.
    :param attribute_read_info: A dict of values returned by an attribute read.
    :param excluded_tile_attributes: A list of attributes to not check.
    """
    station_devices = functional_test_context.get_station_devices()
    # Allow a time for all attributes to be polled.
    # Slight regression from fix implementation SKB-1440.
    # We split up a poll into 3 polls.
    # This meant that the we have 2 extra sleeps
    # before all attributes are polled.
    # This resulted in a failure where 'pointingDelays' did not update in 10 seconds.
    # Given the deployed PollRate is 0.4 this is an additional 0.8s sleep.
    # I am accepting this regression since PollRate is configurable anyway
    # and adding 1 second.
    time.sleep(11)

    tiles = station_devices["Tiles"]
    for i, tile in enumerate(tiles):
        tile_excluded_attributes = excluded_tile_attributes
        if i != len(tiles) - 1:
            # These are documented by the API as do not use unless final tile.
            # They are therefore INVALID for all tiles except final tile.
            tile_excluded_attributes = excluded_tile_attributes + [
                "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0",
                "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1",
            ]
        all_excluded_tile_attributes = tile_excluded_attributes
        if tile.useAttributesForHealth:
            all_excluded_tile_attributes += [
                "dspHealth",
                "ioHealth",
                "timingHealth",
                "adcHealth",
                "alarmHealth",
                "currentHealth",
                "voltageHealth",
                "temperatureHealth",
            ]
        for attr in tile.get_attribute_list():
            if attr in all_excluded_tile_attributes:
                continue
            value = getattr(tile, attr, None)
            try:
                value = getattr(tile, attr, None)
            except tango.DevFailed as df:
                print(f"Exeption raised when reading {attr}: {df}")
                value = None
            # Keyed by (device, attribute), not just attribute: a plain
            # attribute-name key would let one tile's read silently
            # overwrite another's for the same attribute, hiding which
            # device (if any) actually failed and masking a bad read on
            # an earlier tile behind a good one on a later tile.
            attribute_read_info[(tile.dev_name(), attr)] = value


@then("a value is returned for each")
def check_attribute_read_success(
    attribute_read_info: dict[tuple[str, str], Any],
) -> None:
    """
    Assert that all attribute reads were successful.

    :param attribute_read_info: A dict of values returned by an attribute read,
        keyed by (device name, attribute name).
    """
    failed_attrs = [
        key for key, attr_value in attribute_read_info.items() if attr_value is None
    ]
    assert not failed_attrs, f"Error reading attribute(s): {failed_attrs}"


@then(parsers.cfparse("the {device_group} reports that it is {programming_state}"))
def check_device_programming_state(
    functional_test_context: SpsTangoTestHarnessContext,
    device_group: str,
    programming_state: str,
) -> None:
    """
    Check the tileProgrammingState of a device.

    :param functional_test_context: the test context of the
        devices under test.
    :param device_group: The device group to check.
        Must be Station or Tile.
    :param programming_state: The programming state to check for.
    """
    station_devices = functional_test_context.get_station_devices()
    for device in station_devices[device_group]:
        # List from Station, str from Tile.
        device_programming_state = device.tileProgrammingState
        if isinstance(device_programming_state, list):
            # Assert all Tiles in the Station are in the specified state.
            assert all(
                tile_programming_state == programming_state
                for tile_programming_state in device_programming_state
            )
        elif isinstance(device_programming_state, str):
            assert device_programming_state == programming_state
