# -*- coding: utf-8 -*-
# pylint: disable=too-many-lines
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""
This file contains a test for the station syncronisation.

Depending on your exact deployment the individual tests may or may not be run.
This test just checks that anything which can run passes.
"""

from __future__ import annotations

import json
import random
import sys
import threading
import time
from collections.abc import Iterator
from datetime import datetime
from typing import Any, Callable, Final

import numpy as np
import pytest
import tango
from pytest_bdd import given, parsers, scenario, then, when
from ska_control_model import AdminMode, ResultCode
from ska_tango_testing.mock.placeholders import Anything
from ska_tango_testing.mock.tango import MockTangoEventCallbackGroup

from tests.functional.conftest import verify_bandpass_state
from tests.harness import DEFAULT_STATION_LABEL, get_bandpass_daq_name
from tests.test_tools import AttributeWaiter, wait_for_lrc_result

RFC_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
STRESS_TEST_PHASE_DURATION = 90.0  # seconds
# ``stressed_tiles`` scales the tile properties below to this fraction of
# their current values: a faster poll loop and a shorter hardware-lock
# timeout make the SKB-1440 lock contention more likely to surface.
STRESS_TEST_TILE_PROPERTY_FRACTION: Final[float] = 0.75
# The stressed tile properties, with MccsTile's ``default_value`` for each,
# used when the property is not set in the Tango database. (They cannot be
# imported: the k8s test-runner pod does not install ska_low_mccs_spshw.)
STRESSED_TILE_PROPERTY_DEFAULTS: Final[dict[str, float]] = {
    "PollRate": 0.4,  # seconds
    "DefaultLockTimeout": 0.4,  # seconds
}
# Client timeout for a tile Init. A tile Init can take about 3.5 s, which is
# longer than Tango's default client timeout of 3 s.
TILE_INIT_TIMEOUT_MS: Final[int] = 10_000
NOF_CHANNEL_GROUPS = 48
ADC_CHANNELS: Final[int] = 32  # Number of ADC channels per tile, used in tests.
ADC_RESOLUTION: Final[float] = 2.5


@pytest.fixture(name="tile_inheriting")
def tile_inheriting_fixture(station_tiles: list[tango.DeviceProxy]) -> Iterator[None]:
    """
    Temporarily enable ``inheritmodes`` for all station tiles.

    :param station_tiles: A list containing the ``tango.DeviceProxy``
        of the exported tiles. Or Empty list if no devices exported.

    :yields: facilitate teardown
    """
    initial_inherit = [tile.inheritmodes for tile in station_tiles]

    for tile in station_tiles:
        tile.inheritmodes = True

    time.sleep(1)

    yield

    for tile, initial_mode in zip(station_tiles, initial_inherit):
        tile.inheritmodes = initial_mode


@pytest.fixture(name="change_event_callbacks")
def change_event_callbacks_fixture() -> MockTangoEventCallbackGroup:
    """
    Return a dictionary of callables to be used as Tango change event callbacks.

    :return: a dictionary of callables to be used as tango change event
        callbacks.
    """
    return MockTangoEventCallbackGroup(
        "pdu_state",
        "subrack_state",
        "subrack_fan_mode",
        "subrack_fan_speeds",
        "subrack_fan_speeds_percent",
        "subrack_tpm_power_state",
        "subrack_tpm_present",
        "daq_state",
        "daq_xPolBandpass",
        "daq_yPolBandpass",
        "data_received_callback",
        "tile_adminMode",
        "device_state",
        "device_adminmode",
        "tile_programming_state",
        "tile_0_state",
        "tile_1_state",
        "tile_2_state",
        "tile_3_state",
        "tile_4_state",
        "tile_5_state",
        "tile_6_state",
        "tile_7_state",
        "tile_0_programming_state",
        "tile_1_programming_state",
        "tile_2_programming_state",
        "tile_3_programming_state",
        "tile_4_programming_state",
        "tile_5_programming_state",
        "tile_6_programming_state",
        "tile_7_programming_state",
        "station_tile_programming_state",
        "station_adc_power",
        "station_static_time_delays",
        "station_preadu_levels",
        "station_channeliser_rounding",
        "station_pll_locked_summary",
        "station_pps_present_summary",
        "station_is_beamformer_running",
        timeout=300.0,
    )


@scenario("features/station.feature", "Synchronising time stamping")
def test_station_syncs_and_bandpasses_start(
    stations_devices_exported: list[tango.DeviceProxy],
) -> None:
    """
    Run a test scenario that tests the station device.

    :param stations_devices_exported: Fixture containing the ``tango.DeviceProxy``
        for all exported sps devices.
    """
    for device in stations_devices_exported:
        device.adminmode = AdminMode.ONLINE


@scenario(
    "features/station.feature",
    "TPMs transition directly from OFF to ON to Synchronised",
)
def test_station_on_strict(stations_devices_exported: list[tango.DeviceProxy]) -> None:
    """
    Run a test scenario that tests the station device.

    :param stations_devices_exported: Fixture containing the ``tango.DeviceProxy``
        for all exported sps devices.
    """
    for device in stations_devices_exported:
        device.adminmode = AdminMode.ONLINE


@scenario(
    "features/station.feature",
    "Stress testing the interface does not cause lock contention (SKB-1440 regression)",
)
def test_lock_contention_not_observed(
    stations_devices_exported: list[tango.DeviceProxy],
    stressed_tiles: None,
) -> None:
    """
    Run a test scenario that stress tests the SpsStation/Tile interface.

    :param stations_devices_exported: Fixture containing the ``tango.DeviceProxy``
        for all exported sps devices.
    :param stressed_tiles: fixture that reconfigures the tiles with a fast
        poll rate and short lock timeout for the duration of the test, to
        make lock contention more likely to surface. It is set up before
        the scenario steps, so the "SpsStation is ON" step checks the
        station after the tiles are reinitialised.
    """
    for device in stations_devices_exported:
        device.adminmode = AdminMode.ONLINE


@scenario(
    "features/station.feature",
    "Standby commanded during Init takes all TPMs to Off (SKB-1402 regression)",
)
def test_standby_during_init(
    stations_devices_exported: list[tango.DeviceProxy],
) -> None:
    """
    Run a test scenario that tests the station device.

    :param stations_devices_exported: Fixture containing the ``tango.DeviceProxy``
        for all exported sps devices.
    """
    for device in stations_devices_exported:
        device.adminmode = AdminMode.ONLINE


@scenario(
    "features/station.feature",
    "Reinitialise does not reprogram the TPMs",
)
def test_reinitialise_does_not_reprogram_tpms() -> None:
    """
    Run a test scenario that checks ReInitialise leaves the TPMs programmed.

    Runs against simulated and real TPMs alike.
    """


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Known issue: initialising TPMs without reprogramming the FPGAs leaves "
        "the beamformer ring stuck. If this XPASSes, the issue is fixed: remove "
        "this xfail mark."
    ),
)
@scenario(
    "features/station.feature",
    "Reinitialise keeps the beamformer signal chain running",
)
def test_reinitialise_keeps_beamformer_running() -> None:
    """
    Run a test scenario that checks ReInitialise leaves the signal chain working.

    Initialising the TPMs without reprogramming the FPGAs has been seen in
    firmware to leave the beamformer ring frame counter stuck.
    """


@scenario(
    "features/station.feature",
    "Fanout attribute writes reach the correct tile",
)
def test_fanout_attribute_writes_reach_correct_tile() -> None:
    """Run a test scenario that verifies fanout writes reach the correct tile."""


@scenario(
    "features/station.feature",
    "Reading SpsStation attributes when tile is Off",
)
def test_spsstation_attributes_report_off_tile() -> None:
    """Run a test scenario that tests the station device."""


@given("an SPS deployment against HW")
def check_against_hardware(hw_context: bool, station_label: str) -> None:
    """
    Skip the test if not against HW.

    :param hw_context: whether or not the current context is against real HW.
    :param station_label: Station to test against.
    """
    if not hw_context:
        pytest.skip("This test requires real HW.")


@given("an SPS deployment against a real context")
def check_against_real_context(true_context: bool, station_label: str) -> None:
    """
    Skip the test if not in real context.

    :param true_context: whether or not the current context is real.
    :param station_label: Station to test against.
    """
    if not true_context:
        pytest.skip("This test requires real context.")


@given("the SpsStation is ON")
def ensure_spsstation_state_on(
    station: tango.DeviceProxy,
    change_event_callbacks: MockTangoEventCallbackGroup,
    stations_devices_exported: list[tango.DeviceProxy],
    station_tiles: list[tango.DeviceProxy],
) -> None:
    """
    Check the SpsStation is ON, and all devices are in ONLINE AdminMode.

    :param station: a proxy to the station under test.
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.
    :param stations_devices_exported: Fixture containing the ``tango.DeviceProxy``
        for all exported sps devices.
    :param station_tiles: A list containing the ``tango.DeviceProxy``
        of the exported tiles. Or Empty list if no devices exported.
    """
    station.subscribe_event(
        "adminmode",
        tango.EventType.CHANGE_EVENT,
        change_event_callbacks["device_adminmode"],
    )
    change_event_callbacks.assert_change_event(
        "device_adminmode", Anything, consume_nonmatches=True
    )
    station.subscribe_event(
        "state",
        tango.EventType.CHANGE_EVENT,
        change_event_callbacks["device_state"],
    )
    change_event_callbacks.assert_change_event("device_state", Anything)
    initial_mode = station.adminmode
    if initial_mode != AdminMode.ONLINE:
        station.adminmode = AdminMode.ONLINE
        change_event_callbacks["device_adminmode"].assert_change_event(AdminMode.ONLINE)
        if initial_mode == AdminMode.OFFLINE:
            change_event_callbacks["device_state"].assert_change_event(
                tango.DevState.UNKNOWN
            )

    device_bar_station = [
        dev for dev in stations_devices_exported if dev.dev_name() != station.dev_name()
    ]

    for device in device_bar_station:
        if device.adminmode != AdminMode.ONLINE:
            device.adminmode = AdminMode.ONLINE

    if initial_mode == AdminMode.OFFLINE:
        change_event_callbacks["device_state"].assert_change_event(Anything)

    time.sleep(5)

    if any(
        device.state() not in [tango.DevState.ON, tango.DevState.ALARM]
        for device in stations_devices_exported
    ):
        state_callback = MockTangoEventCallbackGroup("state", timeout=300)
        station.subscribe_event(
            "state",
            tango.EventType.CHANGE_EVENT,
            state_callback["state"],
        )
        state_callback.assert_change_event("state", Anything, consume_nonmatches=True)
        station.on()
        state_callback.assert_change_event(
            "state", tango.DevState.ON, consume_nonmatches=True, lookahead=3
        )

    iters = 0
    while any(
        tile.state() not in [tango.DevState.ON, tango.DevState.ALARM]
        for tile in station_tiles
    ):
        if iters >= 60:
            pytest.fail("Not all tiles came ON: " f"""{[
                    (tile.dev_name(), tile.state(), tile.tileprogrammingstate)
                    for tile in station_tiles
                ]}""")

        time.sleep(1)
        iters += 1

    if station.state() != tango.DevState.ON:
        pytest.fail(f"SpsStation state {station.state()} != {tango.DevState.ON}")


@given("the SpsStation is STANDBY")
def check_spsstation_state_standby(
    station: tango.DeviceProxy,
    change_event_callbacks: MockTangoEventCallbackGroup,
    stations_devices_exported: list[tango.DeviceProxy],
    station_tiles: list[tango.DeviceProxy],
) -> None:
    """
    Check the SpsStation is STANDBY, and all devices are in ONLINE AdminMode.

    :param station: a proxy to the station under test.
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.
    :param stations_devices_exported: Fixture containing the ``tango.DeviceProxy``
        for all exported sps devices.
    :param station_tiles: A list containing the ``tango.DeviceProxy``
        of the exported tiles. Or Empty list if no devices exported.
    """
    station.subscribe_event(
        "adminmode",
        tango.EventType.CHANGE_EVENT,
        change_event_callbacks["device_adminmode"],
    )
    change_event_callbacks.assert_change_event(
        "device_adminmode", Anything, consume_nonmatches=True
    )
    station.subscribe_event(
        "state",
        tango.EventType.CHANGE_EVENT,
        change_event_callbacks["device_state"],
    )
    change_event_callbacks.assert_change_event("device_state", Anything)
    initial_mode = station.adminmode
    if initial_mode != AdminMode.ONLINE:
        station.adminmode = AdminMode.ONLINE
        change_event_callbacks["device_adminmode"].assert_change_event(AdminMode.ONLINE)
        if initial_mode == AdminMode.OFFLINE:
            change_event_callbacks["device_state"].assert_change_event(
                tango.DevState.UNKNOWN
            )

    device_bar_station = [
        dev for dev in stations_devices_exported if dev.dev_name() != station.dev_name()
    ]

    for device in device_bar_station:
        if device.adminmode != AdminMode.ONLINE:
            device.adminmode = AdminMode.ONLINE

    if initial_mode == AdminMode.OFFLINE:
        change_event_callbacks["device_state"].assert_change_event(Anything)

    time.sleep(5)

    if station.state() != tango.DevState.STANDBY:
        state_callback = MockTangoEventCallbackGroup("state", timeout=300)
        station.subscribe_event(
            "state",
            tango.EventType.CHANGE_EVENT,
            state_callback["state"],
        )
        state_callback.assert_change_event("state", Anything, consume_nonmatches=True)
        station.Standby()
        state_callback.assert_change_event(
            "state", tango.DevState.STANDBY, consume_nonmatches=True, lookahead=3
        )

    iters = 0
    while any(tile.state() not in [tango.DevState.OFF] for tile in station_tiles):
        if iters >= 60:
            pytest.fail("Not all tiles came OFF: " f"""{[
                    (tile.dev_name(), tile.state(), tile.tileprogrammingstate)
                    for tile in station_tiles
                ]}""")

        time.sleep(1)
        iters += 1

    if station.state() != tango.DevState.STANDBY:
        pytest.fail(f"SpsStation state {station.state()} != {tango.DevState.STANDBY}")


@given("the station and its tiles are synchronised")
def check_station_and_tiles_synchronised(
    station: tango.DeviceProxy,
    change_event_callbacks: MockTangoEventCallbackGroup,
    stations_devices_exported: list[tango.DeviceProxy],
    station_tiles: list[tango.DeviceProxy],
) -> None:
    """
    Check the SpsStation is ON and all its tiles are Synchronised.

    :param station: a proxy to the station under test.
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.
    :param stations_devices_exported: Fixture containing the ``tango.DeviceProxy``
        for all exported sps devices.
    :param station_tiles: A list containing the ``tango.DeviceProxy``
        of the exported tiles. Or Empty list if no devices exported.
    """
    ensure_spsstation_state_on(
        station, change_event_callbacks, stations_devices_exported, station_tiles
    )

    if any(status != "Synchronised" for status in station.tileProgrammingState):
        station.Initialise()

    station_is_synced(station)


@when("the SpsStation is turned ON")
def turn_station_on(station: tango.DeviceProxy) -> None:
    """
    Turn station on.

    :param station: station device under test.
    """
    [result_code], [_] = station.On()
    assert result_code == ResultCode.QUEUED


@when("the station is initialised")
def station_not_synched(
    station: tango.DeviceProxy,
    bandpass_daq_device: tango.DeviceProxy,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Verify that a device is in the desired state.

    Subscribe to bandpass attributes before Initialise so we can
    detect updates emitted during station bring-up.

    :param station: station device under test.
    :param bandpass_daq_device: a proxy to the bandpass DAQ device.
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.
    """
    bandpass_daq_device.subscribe_event(
        "xPolBandpass",
        tango.EventType.CHANGE_EVENT,
        change_event_callbacks["daq_xPolBandpass"],
    )
    bandpass_daq_device.subscribe_event(
        "yPolBandpass",
        tango.EventType.CHANGE_EVENT,
        change_event_callbacks["daq_yPolBandpass"],
    )
    # Consume initial subscription snapshots so subsequent assertions
    # are about updates that happen during/after initialise.
    change_event_callbacks["daq_xPolBandpass"].assert_change_event(
        Anything, consume_nonmatches=True
    )
    change_event_callbacks["daq_yPolBandpass"].assert_change_event(
        Anything, consume_nonmatches=True
    )

    station.Initialise()


@when("the station is ordered to synchronise")
def sync_station(station: tango.DeviceProxy) -> None:
    """
    Sync the station.

    :param station: station device under test.
    """
    start_time = datetime.strftime(
        datetime.fromtimestamp(int(time.time()) + 2), RFC_FORMAT
    )
    station.StartAcquisition(json.dumps({"start_time": start_time}))


@then("all TPMs directly transition to Synchronised state")
def all_tpms_directly_transition_to_synchronised_state(
    station_tiles: list[tango.DeviceProxy],
    station: tango.DeviceProxy,
    wait_for_lrcs_to_finish: Callable,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Assert all TPMs transition to Synchronised.

    We expect the state transitions to happen exactly once.

    :param station_tiles: List of TPM DeviceProxies.
    :param station: Station under test.
    :param wait_for_lrcs_to_finish: A callable to wait for long running commands to
        finish.
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.
    """
    for i, tile in enumerate(station_tiles):
        tile.subscribe_event(
            "state",
            tango.EventType.CHANGE_EVENT,
            change_event_callbacks[f"tile_{i}_state"],
        )
        tile.subscribe_event(
            "tileprogrammingstate",
            tango.EventType.CHANGE_EVENT,
            change_event_callbacks[f"tile_{i}_programming_state"],
        )
    wait_for_lrcs_to_finish(
        [station], timeout=300
    )  # Explicitly wait for Station.On to complete. ~ 2min
    for i, tile in enumerate(station_tiles):
        # Expect OFF -> ON but we might miss some events.
        # So long as the Tile is ON and doesn't go OFF again that's ok.
        try:
            change_event_callbacks[f"tile_{i}_state"].assert_change_event(
                tango.DevState.ON
            )
        except AssertionError:
            assert tile.state() == tango.DevState.ON

        # Expect NotProgrammed -> Programmed -> Initialised -> Synchronised
        # If these appear strictly in order then we know the TPM didn't powercycle.
        for tile_programming_state in [
            "Off",
            "NotProgrammed",
            "Programmed",
            "Initialised",
            "Synchronised",
        ]:
            change_event_callbacks[f"tile_{i}_programming_state"].assert_change_event(
                tile_programming_state
            )
    for tile in station_tiles:
        assert tile.state() == tango.DevState.ON
        assert tile.tileProgrammingState == "Synchronised"


@pytest.fixture(name="bandpass_daq_device")
def bandpass_daq_device_fixture(
    station_label: str | None,
) -> tango.DeviceProxy:
    """
    Return a proxy to the bandpass DAQ receiver device.

    :param station_label: the label of the station under test.

    :returns: a ``tango.DeviceProxy`` to the bandpass DAQ device.
    """
    return tango.DeviceProxy(
        get_bandpass_daq_name(station_label or DEFAULT_STATION_LABEL)
    )


@then("the station becomes synchronised")
def station_is_synced(station: tango.DeviceProxy) -> None:
    """
    Check the station are synced.

    :param station: station device under test.
    """
    deadline = time.time() + 300  # seconds
    print("Waiting for all remaining unprogrammed tiles Synchronise")
    while time.time() < deadline:
        time.sleep(2)

        if all(status == "Synchronised" for status in station.tileProgrammingState):
            break
    else:
        pytest.fail("Timeout in waiting for tiles to Synchronise")


@then("the bandpass daq is receiving bandpasses")
def bandpass_daq_receiving(
    bandpass_daq_device: tango.DeviceProxy,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Check that the bandpass DAQ has an active bandpass monitor and is receiving data.

    :param bandpass_daq_device: a proxy to the bandpass DAQ device.
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.
    """
    verify_bandpass_state(bandpass_daq_device, True)

    change_event_callbacks["daq_xPolBandpass"].assert_change_event(
        Anything, consume_nonmatches=True
    )
    change_event_callbacks["daq_yPolBandpass"].assert_change_event(
        Anything, consume_nonmatches=True
    )

    assert np.count_nonzero(bandpass_daq_device.xPolBandpass) > 0
    assert np.count_nonzero(bandpass_daq_device.yPolBandpass) > 0


@pytest.fixture(name="stress_test_failures")
def stress_test_failures_fixture() -> list[str]:
    """
    Fixture to store failures observed while stress testing the interface.

    :returns: an empty list to append failure descriptions to.
    """
    return []


def _poll_all_tile_attributes(
    station_tiles: list[tango.DeviceProxy],
    excluded_tile_attributes: list[str],
    failures: list[str],
    stop_event: threading.Event,
) -> None:
    """
    Continuously poll every attribute on every tile until told to stop.

    This is used as a background stressor for the TPM hardware lock while
    other operations are driven against the station, per SKB-1440.

    :param station_tiles: List of TPM DeviceProxies.
    :param excluded_tile_attributes: Attribute names to skip, as they are
        known to fail for reasons unrelated to hardware lock contention.
    :param failures: a list to append failure descriptions to.
    :param stop_event: an event used to signal the loop to stop.
    """
    tile_exclusions = {}
    for i, tile in enumerate(station_tiles):
        exclusions = set(excluded_tile_attributes)
        if i != len(station_tiles) - 1:
            # These are documented by the API as do not use unless final tile.
            exclusions.update(
                {
                    "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0",
                    "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1",
                }
            )
        tile_exclusions[tile.dev_name()] = exclusions

    while not stop_event.is_set():
        for tile in station_tiles:
            exclusions = tile_exclusions[tile.dev_name()]
            try:
                attribute_names = tile.get_attribute_list()
            except tango.DevFailed as error:
                failures.append(
                    f"get_attribute_list failed on {tile.dev_name()}: {error}"
                )
                continue
            for attr in attribute_names:
                if stop_event.is_set():
                    return
                if attr in exclusions:
                    continue
                try:
                    getattr(tile, attr)
                except tango.DevFailed as error:
                    failures.append(f"Failed to read {tile.dev_name()}.{attr}: {error}")


def _wait_for_preadu_levels(station: tango.DeviceProxy, timeout: float = 60.0) -> Any:
    """
    Wait for the SpsStation preaduLevels attribute to populate.

    :param station: station device under test.
    :param timeout: the maximum time to wait, in seconds.

    :raises TimeoutError: if preaduLevels does not populate in time.

    :return: the populated preaduLevels values.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        levels = station.preaduLevels
        if levels is not None and len(levels) > 0:
            return levels
        time.sleep(1)
    raise TimeoutError("Timed out waiting for preaduLevels to populate on SpsStation")


def _stress_initialise_and_preadu_levels(
    station: tango.DeviceProxy,
    failures: list[str],
    duration: float = STRESS_TEST_PHASE_DURATION,
) -> None:
    """
    Repeatedly Initialise the station and read/write preaduLevels.

    :param station: station device under test.
    :param failures: a list to append failure descriptions to.
    :param duration: how long to run this phase for, in seconds.

    :raises tango.DevFailed: when the origional preadu level
        could not be reset.
    """
    deadline = time.time() + duration
    while time.time() < deadline:
        try:
            [result_code], [command_id] = station.Initialise()
            if result_code != ResultCode.QUEUED:
                failures.append(f"Initialise not queued, got {result_code}")
                continue
            wait_for_lrc_result(
                device=station,
                uid=command_id,
                expected_result=ResultCode.OK,
                timeout=60,
            )
        except (tango.DevFailed, TimeoutError, ValueError) as error:
            failures.append(f"Initialise failed: {error}")
            continue

        try:
            original_levels = list(_wait_for_preadu_levels(station))
        except TimeoutError as error:
            failures.append(str(error))
            continue

        raised_levels = [level + 1 for level in original_levels]
        try:
            station.preaduLevels = raised_levels
        except tango.DevFailed as error:
            failures.append(f"preaduLevels raise failed: {error}")
        finally:
            # Restore is not optional cleanup: leaving the station at
            # raised_levels would corrupt the baseline for every later
            # iteration (and any observation that follows this test), so
            # a failure here must abort the stress loop rather than be
            # logged and skipped like the other failures in this loop.
            try:
                station.preaduLevels = original_levels
            except tango.DevFailed as error:
                failures.append(
                    f"preaduLevels restore failed, hardware left modified: {error}"
                )
                raise


def _stress_beamformer_running_for_channels(
    station: tango.DeviceProxy,
    failures: list[str],
    duration: float = STRESS_TEST_PHASE_DURATION,
) -> None:
    """
    Repeatedly call BeamformerRunningForChannels for every channel group.

    :param station: station device under test.
    :param failures: a list to append failure descriptions to.
    :param duration: how long to run this phase for, in seconds.
    """
    deadline = time.time() + duration
    while time.time() < deadline:
        for channel_group in range(NOF_CHANNEL_GROUPS):
            try:
                station.command_inout(
                    "BeamformerRunningForChannels",
                    json.dumps({"channel_groups": [channel_group]}),
                )
            except tango.DevFailed as error:
                failures.append(
                    "BeamformerRunningForChannels failed for channel group "
                    f"{channel_group}: {error}"
                )
            if time.time() >= deadline:
                break


def _init_tile(tile: tango.DeviceProxy) -> None:
    """
    Reinitialise a tile, with a client timeout long enough for its Init.

    :param tile: the tile to reinitialise.
    """
    timeout = tile.get_timeout_millis()
    tile.set_timeout_millis(TILE_INIT_TIMEOUT_MS)
    try:
        tile.init()
    finally:
        tile.set_timeout_millis(timeout)


@pytest.fixture(name="stressed_tiles")
def stressed_tiles_fixture(
    hw_context: bool,
    station: tango.DeviceProxy,
    stations_devices_exported: list[tango.DeviceProxy],
    station_tiles: list[tango.DeviceProxy],
) -> Iterator[None]:
    """
    Configure station tiles for stress testing.

    Temporarily reduces the poll rate and lock timeout, reinitialises
    each tile, waits for the expected state transitions, and restores
    the original configuration after the test.

    The scenario requests this fixture, so it runs before the scenario
    steps. A tile reaches ON before SpsStation processes that change, so
    the "SpsStation is ON" step must check the station after the tiles
    are reinitialised.

    :param hw_context: whether the test runs against real hardware.
    :param station: a proxy to the station under test.
    :param stations_devices_exported: Fixture containing the
        ``tango.DeviceProxy`` for all exported sps devices.
    :param station_tiles: A list containing the ``tango.DeviceProxy``
        of the exported tiles. Or Empty list if no devices exported.

    :yields: before teardown.

    :raises RuntimeError: when we fail to restore initial state.
        State left modified by test.
    """
    if not hw_context:
        # The scenario skips without hardware.
        yield
        return

    # The tiles must be ON before they are reinitialised.
    ensure_spsstation_state_on(
        station,
        MockTangoEventCallbackGroup("device_adminmode", "device_state", timeout=300),
        stations_devices_exported,
        station_tiles,
    )

    expected_states_after_init = [
        tango.DevState.DISABLE,
        tango.DevState.INIT,
        tango.DevState.DISABLE,
        tango.DevState.UNKNOWN,
        tango.DevState.ON,
    ]

    # One entry per tile touched, so teardown restores exactly those tiles
    # and waits on each tile's own state callback (not the last one made).
    stressed: list[tuple[tango.DeviceProxy, Any, MockTangoEventCallbackGroup, int]] = []

    try:
        for tile in station_tiles:
            # Raw database values, e.g. {"PollRate": ["0.4"]}; an unset
            # property reads back as [].
            props = tile.get_property(list(STRESSED_TILE_PROPERTY_DEFAULTS))

            state_callback = MockTangoEventCallbackGroup(
                "state",
                timeout=15,
            )
            sub_id = tile.subscribe_event(
                "state",
                tango.EventType.CHANGE_EVENT,
                state_callback["state"],
            )
            stressed.append((tile, props, state_callback, sub_id))

            state_callback.assert_change_event("state", tango.DevState.ON)

            tile.put_property(
                {
                    name: STRESS_TEST_TILE_PROPERTY_FRACTION
                    * (float(props[name][0]) if props[name] else default)
                    for name, default in STRESSED_TILE_PROPERTY_DEFAULTS.items()
                }
            )

            # Properties are only read at init, so reinitialise to apply them.
            _init_tile(tile)

            for state in expected_states_after_init:
                state_callback.assert_change_event("state", state)

        yield

    finally:
        cleanup_errors = []

        for tile, props, state_callback, sub_id in stressed:
            try:
                # Put back what was set, and delete what was unset, so the
                # tile falls back to its default rather than an empty value.
                tile.put_property(
                    {name: value for name, value in props.items() if value}
                )
                unset = [name for name, value in props.items() if not value]
                if unset:
                    tile.delete_property(unset)
                _init_tile(tile)

                for state in expected_states_after_init:
                    state_callback.assert_change_event("state", state)
            except Exception as e:  # pylint: disable=broad-except
                cleanup_errors.append(f"{tile.dev_name()}: {e}")
            finally:
                tile.unsubscribe_event(sub_id)

        if cleanup_errors:
            raise RuntimeError(
                "Failed to restore test state:\n" + "\n".join(cleanup_errors)
            )


@when("we stress test the interface")
def stress_test_interface(
    station: tango.DeviceProxy,
    station_tiles: list[tango.DeviceProxy],
    excluded_tile_attributes: list[str],
    stress_test_failures: list[str],
) -> None:
    """
    Stress test the SpsStation/Tile interface to check for lock contention.

    A background thread continuously polls every attribute on every tile
    while, concurrently, the station is repeatedly Initialised and its
    preaduLevels are read and written, followed by repeated
    BeamformerRunningForChannels queries. This reproduces the conditions of
    SKB-1440, where prolonged holding of the TPM hardware lock by one
    operation starved out others.

    :param station: station device under test.
    :param station_tiles: A list containing the ``tango.DeviceProxy``
        of the exported tiles. Or Empty list if no devices exported.
    :param excluded_tile_attributes: A list of attributes to not poll.
    :param stress_test_failures: a list to record failure descriptions in.

    :raises RuntimeError: When unable to join thread in timeout period.
    """
    assert station_tiles, "No station tiles were discovered"

    stop_polling = threading.Event()
    poll_thread = threading.Thread(
        target=_poll_all_tile_attributes,
        args=(
            station_tiles,
            excluded_tile_attributes,
            stress_test_failures,
            stop_polling,
        ),
        daemon=True,
    )
    poll_thread.start()

    try:
        _stress_initialise_and_preadu_levels(station, stress_test_failures)
        _stress_beamformer_running_for_channels(station, stress_test_failures)
    finally:
        stop_polling.set()
        poll_thread.join(timeout=30)
        if poll_thread.is_alive():
            # Print out previous exception, to help debugging.
            exc_type, exc_value, exc_traceback = sys.exc_info()
            print(f"Exception type: {exc_type}")
            print(f"Exception value: {exc_value}")
            print(f"Traceback object: {exc_traceback}")
            raise RuntimeError("Poll thread did not terminate in time")


@then("we do not get any failures")
def check_no_failures(stress_test_failures: list[str]) -> None:
    """
    Assert that no failures were observed during the stress test.

    :param stress_test_failures: a list of failure descriptions collected
        during the stress test.
    """
    assert not stress_test_failures, (
        f"{len(stress_test_failures)} failure(s) observed during stress test:\n"
        + "\n".join(stress_test_failures)
    )


@when("we trigger skb-1402")
def trigger_skb_1402(
    station: tango.DeviceProxy,
    tile_inheriting: Any,
    change_event_callbacks: MockTangoEventCallbackGroup,
    command_info: dict[str, Any],
) -> None:
    """
    Call Tango Init, then Standby as soon as the station re-enters UNKNOWN.

    This reproduces the SKB-1402 race: Init tears down and rebuilds the
    station's communication with its TPMs, cycling the device state through
    UNKNOWN -> DISABLE -> INIT -> DISABLE -> UNKNOWN. Commanding Standby
    the moment we re-enter UNKNOWN used to hang if a TPM read was in flight
    when the TPM lost power.

    :param station: station device under test.
    :param tile_inheriting: fixture to ensure tiles are inheriting.
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.
    :param command_info: a dict in which to store command IDs.
    """
    state_callback = MockTangoEventCallbackGroup(
        "state",
        timeout=15,
    )
    station.subscribe_event(
        "state",
        tango.EventType.CHANGE_EVENT,
        state_callback["state"],
    )
    state_callback.assert_change_event("state", tango.DevState.ON)

    station.Init()

    # Command can be invoked as soon as we restart and enter UNKNOWN.
    for expected_state in [
        tango.DevState.UNKNOWN,
        tango.DevState.DISABLE,
        tango.DevState.INIT,
        tango.DevState.DISABLE,
        tango.DevState.UNKNOWN,
    ]:
        state_callback.assert_change_event("state", expected_state)

    for i in range(10):
        try:
            time.sleep(random.randrange(1, 10) / 50)
            [result_code], [command_id] = station.Standby()
            break
        except tango.DevFailed:
            time.sleep(0.1)

    assert result_code == ResultCode.QUEUED
    command_info["Standby"] = command_id


@then("the Standby command completed successfully")
def standby_command_completed_successfully(
    station: tango.DeviceProxy, command_info: dict[str, Any]
) -> None:
    """
    Check the Standby command completed with ResultCode.OK.

    :param station: station device under test.
    :param command_info: a dict containing command IDs.
    """
    wait_for_lrc_result(
        device=station,
        uid=command_info["Standby"],
        expected_result=ResultCode.OK,
        timeout=300,
    )


@then("all TPMs transition to Off state")
def all_tpms_transition_to_off(station_tiles: list[tango.DeviceProxy]) -> None:
    """
    Check all TPMs reach OFF state.

    :param station_tiles: List of TPM DeviceProxies.
    """
    assert station_tiles, "No station tiles were discovered"
    deadline = time.time() + 300
    while time.time() < deadline:
        if all(tile.state() == tango.DevState.OFF for tile in station_tiles):
            break
        time.sleep(2)
    else:
        pytest.fail(
            "Not all tiles transitioned to OFF: "
            f"""{[(tile.dev_name(), tile.state()) for tile in station_tiles]}"""
        )


# SpsStation attributes checked when a tile is powered off, with the
# change event callback each is subscribed to.
_OFF_TILE_STATION_ATTRIBUTES: Final = [
    ("tileProgrammingState", "station_tile_programming_state"),
    ("adcPower", "station_adc_power"),
    ("staticTimeDelays", "station_static_time_delays"),
    ("preaduLevels", "station_preadu_levels"),
    ("channeliserRounding", "station_channeliser_rounding"),
    ("pllLockedSummary", "station_pll_locked_summary"),
    ("ppsPresentSummary", "station_pps_present_summary"),
    ("isBeamformerRunning", "station_is_beamformer_running"),
]


@when("we turn off a single tile", target_fixture="powered_off_tile")
def turn_off_single_tile(
    station: tango.DeviceProxy,
    station_tiles: list[tango.DeviceProxy],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> Iterator[dict[str, Any]]:
    """
    Power off a single tile in the station, and restore it at teardown.

    The station attributes are subscribed to before the tile is powered
    off, and the event sent when each subscription starts is consumed, so
    that the Then steps can only pass on an event SpsStation pushes for
    the transition, not on the current value sent at subscription.

    pytest-bdd runs steps as fixtures, so the code after ``yield`` runs
    at test teardown, whether the scenario passes or fails.

    :param station: station device under test.
    :param station_tiles: A list containing the ``tango.DeviceProxy``
        of the exported tiles. Or Empty list if no devices exported.
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.

    :yields: a dict recording which tile was powered off, for the
        Then steps to check.
    """
    assert station_tiles, "No station tiles were discovered"
    tile = station_tiles[0]
    initial_programming_state = tile.tileProgrammingState
    sub_ids = []

    for attribute_name, callback_name in _OFF_TILE_STATION_ATTRIBUTES:
        sub_ids.append(
            station.subscribe_event(
                attribute_name,
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks[callback_name],
            )
        )
        change_event_callbacks[callback_name].assert_change_event(Anything)

    try:
        logical_tile_id = tile.logicalTileId
        tile.Off()
        AttributeWaiter(timeout=60).wait_for_value(
            tile, "tileProgrammingState", "Off", lookahead=5
        )

        yield {"tile": tile, "logical_tile_id": logical_tile_id}
    finally:
        tile.On()
        # Wait for the tile to return to its pre-test programming state,
        # not just the first intermediate update (e.g. NotProgrammed),
        # so that later tests on a shared deployment are unaffected.
        AttributeWaiter(timeout=120).wait_for_value(
            tile,
            "tileProgrammingState",
            initial_programming_state,
            lookahead=10,
        )
        for s_id in sub_ids:
            station.unsubscribe_event(s_id)


# pylint: disable=too-few-public-methods
class _Predicate:
    """Equality placeholder that matches when ``predicate(other)`` is true."""

    def __init__(self, predicate: Callable[[Any], bool]) -> None:
        """
        Initialise a new instance.

        :param predicate: a callable that returns True when ``other``
            (the value it is compared against) should be considered a match.
        """
        self._predicate = predicate

    def __eq__(self, other: Any) -> bool:
        """
        Check whether ``other`` satisfies this placeholder's predicate.

        :param other: the object against which to test the predicate.

        :return: whether the predicate holds for ``other``.
        """
        try:
            return bool(self._predicate(other))
        except (TypeError, ValueError, IndexError):
            return False


@then("the spsstation attributes present this")
def spsstation_attributes_present_off_tile(
    station: tango.DeviceProxy,
    station_tiles: list[tango.DeviceProxy],
    powered_off_tile: dict[str, Any],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Check SpsStation's cached attributes reflect a tile going Off.

    A powered-off tile's attributes go ATTR_INVALID, which
    station_component_manager.py handles by caching NaN (for array
    attributes) or excluding the tile from station-wide boolean summaries,
    rather than reporting a stale last-known-good value. It must also push
    change events for those values.

    :param station: station device under test.
    :param station_tiles: A list containing the ``tango.DeviceProxy``
        of the exported tiles. Or Empty list if no devices exported.
    :param powered_off_tile: a dict recording which tile was powered off.
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.
    """
    off_tile_id = powered_off_tile["logical_tile_id"]
    channels_per_tile = len(station.adcPower) // len(station_tiles)
    start = off_tile_id * channels_per_tile
    end = start + channels_per_tile

    # The When step subscribed before powering the tile off, so these
    # match only events SpsStation pushed after subscribing.
    def _all_nan_in(lo: int, hi: int) -> Callable[[Any], bool]:
        return lambda v: bool(np.all(np.isnan(np.asarray(v)[lo:hi])))

    # Each tile event makes SpsStation re-publish the whole aggregate, so
    # events from the other tiles can arrive before the off tile's one.
    lookahead = 20

    change_event_callbacks["station_tile_programming_state"].assert_change_event(
        _Predicate(lambda v: v[off_tile_id] == "Off"),
        lookahead=lookahead,
        consume_nonmatches=True,
    )
    change_event_callbacks["station_adc_power"].assert_change_event(
        _Predicate(_all_nan_in(start, end)),
        lookahead=lookahead,
        consume_nonmatches=True,
    )
    change_event_callbacks["station_static_time_delays"].assert_change_event(
        _Predicate(_all_nan_in(start, end)),
        lookahead=lookahead,
        consume_nonmatches=True,
    )
    change_event_callbacks["station_preadu_levels"].assert_change_event(
        _Predicate(_all_nan_in(start, end)),
        lookahead=lookahead,
        consume_nonmatches=True,
    )
    # channeliserRounding is DevLong so cannot carry NaN; SpsStation reports
    # -1 for every channel of a tile whose value is INVALID.
    change_event_callbacks["station_channeliser_rounding"].assert_change_event(
        _Predicate(lambda v: bool(np.all(np.asarray(v)[off_tile_id] == -1))),
        lookahead=lookahead,
        consume_nonmatches=True,
    )
    change_event_callbacks["station_pll_locked_summary"].assert_change_event(
        False, lookahead=lookahead, consume_nonmatches=True
    )
    change_event_callbacks["station_pps_present_summary"].assert_change_event(
        False, lookahead=lookahead, consume_nonmatches=True
    )
    change_event_callbacks["station_is_beamformer_running"].assert_change_event(
        False, lookahead=lookahead, consume_nonmatches=True
    )


@when(
    parsers.parse("I write distinct {attribute} values to the station"),
    target_fixture="fanout_expectations",
)
def write_distinct_fanout_values(
    station: tango.DeviceProxy,
    station_tiles: list[tango.DeviceProxy],
    attribute: str,
) -> Iterator[dict[str, Any]]:
    """
    Write distinct per-tile values for a fanout attribute, then restore them.

    Each of the three attributes under test picks its per-tile value using a
    different ordering key, mirroring what
    ``SpsStationComponentManager`` actually does:

    - ``preaduLevels`` is sliced by the station's ``TileFQDNs`` device
      property order (the order the tile fanout group was built from).
    - ``staticTimeDelays`` is sliced by each tile's own ``logicalTileId``.

    :param station: station device under test.
    :param station_tiles: List of TPM DeviceProxies.
    :param attribute: name of the fanout attribute under test.

    :raises NotImplementedError: if the scenario is run for an attribute
        this step doesn't know how to compute per-tile values for.

    :yields: a mapping from tile ``dev_name()`` to the value expected to be
        read back from that tile.
    """
    assert station_tiles, "No station tiles were discovered"
    originals = {tile.dev_name(): getattr(tile, attribute) for tile in station_tiles}

    if attribute == "preaduLevels":
        # AttributeWaiter._values_equal requires both sides to be np.ndarray
        # once the tile's readback is one, so per-tile expected blocks are
        # built as arrays rather than plain lists.
        # Small ordinal values: preADU levels are a physical attenuator
        # setting (realistically 0-31.5 dB), so this must stay in range
        # regardless of station size, while still differing per tile.
        fqdns = list(station.get_property("TileFQDNs")["TileFQDNs"])
        per_fqdn = {
            fqdn: np.array([float(i)] * ADC_CHANNELS) for i, fqdn in enumerate(fqdns)
        }
        setattr(
            station,
            attribute,
            np.concatenate([per_fqdn[fqdn] for fqdn in fqdns]),
        )
        expected = {
            tile.dev_name(): per_fqdn[fqdn]
            for tile in station_tiles
            for fqdn in fqdns
            if tile.dev_name().lower() == fqdn.lower()
        }
        assert len(expected) == len(station_tiles), (
            "Could not match every station tile to an entry in TileFQDNs: "
            f"{[tile.dev_name() for tile in station_tiles]} vs {fqdns}"
        )

    elif attribute == "staticTimeDelays":
        # Small ordinal values, well within the +/-124 ns valid range.
        per_logical_id = {
            tile.logicalTileId: np.array(
                [float(tile.logicalTileId * ADC_RESOLUTION)] * ADC_CHANNELS
            )
            for tile in station_tiles
        }
        n_tiles = len(station_tiles)
        setattr(
            station,
            attribute,
            np.concatenate([per_logical_id[i] for i in range(n_tiles)]),
        )
        expected = {
            tile.dev_name(): per_logical_id[tile.logicalTileId]
            for tile in station_tiles
        }

    else:
        raise NotImplementedError(f"No fanout test defined for attribute {attribute}")

    try:
        yield expected
    finally:
        for tile in station_tiles:
            setattr(tile, attribute, originals[tile.dev_name()])


@then(parsers.parse("each tile reads back the correct {attribute} value"))
def check_fanout_value_on_each_tile(
    station_tiles: list[tango.DeviceProxy],
    fanout_expectations: dict[str, Any],
    attribute: str,
) -> None:
    """
    Check each tile reads back the correct value for a fanout attribute.

    :param station_tiles: List of TPM DeviceProxies.
    :param fanout_expectations: mapping from tile ``dev_name()`` to the
        value expected to be read back from that tile.
    :param attribute: name of the fanout attribute under test.
    """
    for tile in station_tiles:
        expected_value = fanout_expectations[tile.dev_name()]
        if attribute == "preaduLevels":
            # Mirrors the mask TileComponentManager.set_preadu_levels applies:
            # a channel only reflects the written level if its preADU is
            # fitted, otherwise hardware reads back 0 for that channel. With
            # only one of the two preADUs fitted, half the channels are
            # zeroed rather than all of them.
            # get_property() only returns explicitly-stored DB values; when
            # unset it returns [], whereas the device itself falls back to
            # its device_property default of [True, True].
            raw_pre_adu_fitted = tile.get_property("PreAduFitted")["PreAduFitted"]
            pre_adu_fitted = (
                [value.lower() == "true" for value in raw_pre_adu_fitted]
                if raw_pre_adu_fitted
                else [True, True]
            )
            mask = np.repeat(
                np.array(pre_adu_fitted[::-1] * 2, dtype=float),
                ADC_CHANNELS // 4,
            )
            expected_value = mask * expected_value
        AttributeWaiter(timeout=30).wait_for_value(tile, attribute, expected_value)


@when("the station is reinitialised")
def reinitialise_station(
    station: tango.DeviceProxy,
    station_tiles: list[tango.DeviceProxy],
    command_info: dict[str, Any],
) -> None:
    """
    Run Reinitialise and monitor the TileProgrammingState for all tiles.

    This test will subscribe to the programming states of all the station's
    tiles and saves all the values recorded in the command_info dictionary,
    then it starts the Reinitialise command.

    If the tile's are reprogrammed, then the "Not Programmed" state would be
    saved in command_info["programming_states"] which is checked later.

    :param station: station device under test.
    :param station_tiles: list of TPM DeviceProxies.
    :param command_info: a dict in which to store command IDs and tile data.
    """
    assert station_tiles, "Station tiles are missing"

    # Create a set of lists for each tile to be filled with the programming
    # states as they change, and to log any errors raised.
    programming_states: list[list[str]] = [[] for _ in station_tiles]
    event_errors: list[str] = []
    command_info["programming_states"] = programming_states
    command_info["event_errors"] = event_errors
    command_info["subscriptions"] = []
    for tile, states in zip(station_tiles, programming_states):

        def _record_state(
            event: tango.EventData,
            states: list[str] = states,
            name: str = tile.dev_name(),
        ) -> None:
            if event.err or event.attr_value is None:
                event_errors.append(f"{name}: {event.errors}")
            else:
                states.append(event.attr_value.value)

        event_id = tile.subscribe_event(
            "tileProgrammingState", tango.EventType.CHANGE_EVENT, _record_state
        )
        command_info["subscriptions"].append((tile, event_id))

    # Wait for a first event from every tile before sending ReInitialise.
    deadline = time.time() + 10
    while not all(programming_states) and not event_errors:
        if time.time() > deadline:
            pytest.fail(
                f"No initial programming state from every tile: {programming_states}"
            )
        time.sleep(0.1)
    assert not event_errors, f"Programming state subscription failed: {event_errors}"

    [result_code], [command_id] = station.ReInitialise(json.dumps({}))
    assert result_code == ResultCode.QUEUED
    command_info["ReInitialise"] = command_id


@then("the ReInitialise command completed successfully")
def reinitialise_completed_successfully(
    station: tango.DeviceProxy, command_info: dict[str, Any]
) -> None:
    """
    Check the ReInitialise command completed with ResultCode.OK.

    :param station: station device under test.
    :param command_info: a dict containing command IDs.
    """
    wait_for_lrc_result(
        device=station,
        uid=command_info["ReInitialise"],
        expected_result=ResultCode.OK,
        timeout=300,
    )


@then("no TPM was reprogrammed")
def no_tpm_was_reprogrammed(
    station_tiles: list[tango.DeviceProxy], command_info: dict[str, Any]
) -> None:
    """
    Check that no tile was reprogrammed during ReInitialise.

    :param station_tiles: List of TPM DeviceProxies.
    :param command_info: a dict containing the data recorded during ReInitialise.
    """
    for tile, event_id in command_info["subscriptions"]:
        tile.unsubscribe_event(event_id)

    assert not command_info[
        "event_errors"
    ], f"Programming state subscription failed: {command_info['event_errors']}"

    for tile, states in zip(
        station_tiles,
        command_info["programming_states"],
    ):
        name = tile.dev_name()
        # Erasing the FPGAs always reports NotProgrammed.
        assert "NotProgrammed" not in states, f"{name} was reprogrammed: {states}"
        # And the tile is still synchronised
        assert tile.tileProgrammingState == "Synchronised", name


@given("the station has been initialised")
def station_initialised(
    station: tango.DeviceProxy,
    change_event_callbacks: MockTangoEventCallbackGroup,
    stations_devices_exported: list[tango.DeviceProxy],
    station_tiles: list[tango.DeviceProxy],
) -> None:
    """
    Run a full Initialise (with FPGA programming) and wait for synchronisation.

    Unlike "the station and its tiles are synchronised", this always
    initialises, so the starting state does not depend on earlier tests.

    :param station: a proxy to the station under test.
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.
    :param stations_devices_exported: Fixture containing the ``tango.DeviceProxy``
        for all exported sps devices.
    :param station_tiles: A list containing the ``tango.DeviceProxy``
        of the exported tiles. Or Empty list if no devices exported.
    """
    ensure_spsstation_state_on(
        station, change_event_callbacks, stations_devices_exported, station_tiles
    )
    [result_code], [command_id] = station.Initialise()
    assert result_code == ResultCode.QUEUED
    wait_for_lrc_result(
        device=station,
        uid=command_id,
        expected_result=ResultCode.OK,
        timeout=300,
    )
    station_is_synced(station)


@given("the beamformer ring frame counter is advancing on every TPM")
@then("the beamformer ring frame counter is advancing on every TPM")
def beamformer_ring_advancing(station_tiles: list[tango.DeviceProxy]) -> None:
    """
    Check the beamformer ring current frame advances on both FPGAs of every TPM.

    A counter that never changes indicates a broken signal chain.This code takes
    two frames at 10ms distance then checks to make sure they are advancing.

    :param station_tiles: List of TPM DeviceProxies.
    """
    assert station_tiles, "Station tiles are missing"

    stuck: list[str] = []
    for tile in station_tiles:
        for fpga in ("fpga1", "fpga2"):
            register = f"{fpga}.beamf_ring.current_frame"
            time.sleep(0.01)
            first = list(tile.ReadRegister(register))
            time.sleep(0.01)
            second = list(tile.ReadRegister(register))
            assert first and second, f"{tile.dev_name()}: {register} not present"
            if first != second:
                print(f"{tile.dev_name()} {fpga}: {first} -> {second} advancing")
            else:
                stuck.append(f"{tile.dev_name()} {fpga}: frame {first} STUCK")

    assert not stuck, f"Beamformer ring frame counter stuck: {stuck}"
