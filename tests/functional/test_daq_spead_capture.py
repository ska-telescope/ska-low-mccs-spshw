# -*- coding: utf-8 -*-
# pylint: skip-file
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""This module contains the bdd test steps of the daq status reporting."""

from __future__ import annotations

import json
import os
import time
from typing import Callable, Iterator

import pytest
import tango
from pytest_bdd import given, parsers, scenarios, then, when
from ska_control_model import AdminMode
from ska_tango_testing.mock.placeholders import Anything
from ska_tango_testing.mock.tango import MockTangoEventCallbackGroup

from tests.functional.conftest import (
    poll_until_consumers_stopped,
    poll_until_state_change,
)
from tests.harness import (
    REAL_DAQ_STATION_LABEL,
    SpsTangoTestHarnessContext,
    get_lmc_daq_name,
    get_station_label,
)

from ..test_tools import retry_communication

scenarios("./features/daq_spead_capture.feature")


@pytest.fixture(name="station_label", scope="module")
def station_label_fixture() -> str:
    """
    Return the name of the station under test.

    These tests need a real DAQ, so when ``STATION_LABEL`` is unset
    they target the CI station that has one.

    :return: the name of the station under test.
    """
    return get_station_label(default=REAL_DAQ_STATION_LABEL)


def wait_for_hdf5_file_count_increment(
    get_hdf5_count: Callable,
    initial_hdf5_count: int,
    timeout_seconds: float = 15.0,
    poll_interval_seconds: float = 1.0,
) -> int:
    """
    Wait for the HDF5 file count to increase.

    :param get_hdf5_count: callable to get current HDF5 file count.
    :param initial_hdf5_count: baseline HDF5 file count.
    :param timeout_seconds: maximum time to wait before timing out.
    :param poll_interval_seconds: interval between count checks.

    :return: the final HDF5 file count observed.
    """
    deadline = time.monotonic() + timeout_seconds
    final_hdf5_count = get_hdf5_count()
    while final_hdf5_count - initial_hdf5_count < 1 and time.monotonic() < deadline:
        time.sleep(poll_interval_seconds)
        final_hdf5_count = get_hdf5_count()
    return final_hdf5_count


def clear_hdf5_directory(hdf5_directory: str) -> None:
    """
    Remove all HDF5 files from the target directory.

    :param hdf5_directory: directory to clear.
    """
    if not os.path.isdir(hdf5_directory):
        pytest.fail(
            f"HDF5 directory does not exist: {hdf5_directory}. "
            "Ensure persister output path is available before test execution."
        )

    for file_name in os.listdir(hdf5_directory):
        if file_name.endswith(".hdf5"):
            os.remove(os.path.join(hdf5_directory, file_name))


@given("the DAQ is available", target_fixture="daq_device")
def daq_device_fixture(
    functional_test_context: SpsTangoTestHarnessContext, station_name: str
) -> tango.DeviceProxy:
    """
    Return a ``tango.DeviceProxy`` to the DAQ device under test.

    :param functional_test_context: the test context of the devices
        under test.
    :param station_name: the name of the station under test.

    :return: a ``tango.DeviceProxy`` to the DAQ device under test.
    """
    return functional_test_context.get_device(get_lmc_daq_name(station_name))


@given("the Tile is available", target_fixture="tile_device")
def tile_device_fixture(
    functional_test_context: SpsTangoTestHarnessContext, tile_id: int
) -> tango.DeviceProxy:
    """
    Return a ``tango.DeviceProxy`` to the Tile device under test.

    :param functional_test_context: the test context of the devices
        under test.
    :param tile_id: the id of the tile used in this test.

    :return: a ``tango.DeviceProxy`` to the Tile device under test.
    """
    return functional_test_context.get_tile_device(tile_id)


@given("the Subrack is available", target_fixture="subrack_device")
def subrack_device_fixture(
    functional_test_context: SpsTangoTestHarnessContext, subrack_id: int
) -> tango.DeviceProxy:
    """
    Return a ``tango.DeviceProxy`` to the subrack device under test.

    :param functional_test_context: the test context of the devices
        under test.
    :param subrack_id: the id of the subrack used in this test.

    :return: a ``tango.DeviceProxy`` to the subrack device under test.
    """
    return functional_test_context.get_subrack_device(subrack_id)


@given(
    parsers.parse("DAQ is ready to receive {data_type} data type."),
    target_fixture="daq_receiving",
)
def daq_ready_to_receive_beam(
    daq_device: tango.DeviceProxy,
    data_type: str,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> Iterator[None]:
    """
    Configure the Daq device for select data type.

    :param daq_device: A 'tango.DeviceProxy' to the Daq device.
    :param data_type: The data type to configure DAQ with
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.

    :yields: nothing; on teardown the DAQ is stopped.
    """
    # Set initial state.
    if daq_device.state() != tango.DevState.ON:
        retry_communication(daq_device)
        poll_until_state_change(daq_device, tango.DevState.ON, 5)

    # Configure DAQ
    configuration = {
        "directory": "/product/test_eb_id/ska-low-mccs/test_scan_id/",
        "append_integrated": False,
    }
    daq_device.Configure(json.dumps(configuration))
    daq_device.Start(json.dumps({"modes_to_start": data_type}))

    daq_device.subscribe_event(
        "dataReceivedResult",
        tango.EventType.CHANGE_EVENT,
        change_event_callbacks["data_received_callback"],
    )
    change_event_callbacks["data_received_callback"].assert_change_event(Anything)

    daq_device.subscribe_event(
        "xPolBandpass",
        tango.EventType.CHANGE_EVENT,
        change_event_callbacks["daq_xPolBandpass"],
    )
    change_event_callbacks["daq_xPolBandpass"].assert_change_event(Anything)

    yield

    # Stop the consumers left running by this scenario. With more than one
    # tile, a part-filled integration can be completed by a later integration
    # from the same tile, so the DAQ reports double the expected packets and
    # relativeNofPacketsDiff stays in alarm until the DAQ is stopped.
    daq_device.Stop()
    poll_until_consumers_stopped(daq_device)


@given("MccsTile is routed to daq")
def tile_ready_to_send_to_daq(
    daq_device: tango.DeviceProxy,
    synchronised_tile_device: tango.DeviceProxy,
    subrack_device: tango.DeviceProxy,
) -> None:
    """
    Configure the Daq device for select data type.

    :param daq_device: A 'tango.DeviceProxy' to the Daq device.
    :param synchronised_tile_device: A 'tango.DeviceProxy' to the Tile device
        in the Synchronised state.
    :param subrack_device: A 'tango.DeviceProxy' to the Subrack device.
    """
    if subrack_device.state() != tango.DevState.ON:
        subrack_device.adminMode = AdminMode.ONLINE
        poll_until_state_change(subrack_device, tango.DevState.ON, 5)

    daq_status = json.loads(daq_device.DaqStatus())

    tpm_lmc_config = {
        "mode": "10G",
        "destination_ip": daq_status["Receiver IP"][0],
        "destination_port": int(daq_status["Receiver Ports"][0]),
    }
    synchronised_tile_device.SetLmcDownload(json.dumps(tpm_lmc_config))


@given("the DAQ has no consumers running")
def daq_device_has_no_running_consumers(
    daq_device: tango.DeviceProxy,
) -> None:
    """
    Assert that daq receiver has no running consumers.

    :param daq_device: The daq_device fixture to use.
    """
    if daq_device.state() != tango.DevState.ON:
        retry_communication(daq_device)
        poll_until_state_change(daq_device, tango.DevState.ON, 5)

    status = json.loads(daq_device.DaqStatus())
    if status["Running Consumers"] != []:
        daq_device.Stop()  # Stops *all* consumers.
        poll_until_consumers_stopped(daq_device)


@when("MccsTile sends channel data type", target_fixture="initial_hdf5_count")
def send_simulated_data(
    tile_device: tango.DeviceProxy,
    get_hdf5_count: Callable,
    hdf5_directory: str,
) -> Iterator[int]:
    """
    Start sending simulated data.

    :param tile_device: A 'tango.DeviceProxy' to the Tile device.
    :param get_hdf5_count: A callable to return the number of hdf5 files
        in a directory.

    :param hdf5_directory: path of the hdf5 output directory.

    :yields: the initial number of hdf5 files in directory.
    """
    clear_hdf5_directory(hdf5_directory)
    initial_count = get_hdf5_count()
    assert initial_count == 0
    tile_device.SendDataSamples(json.dumps({"data_type": "channel"}))
    yield initial_count
    # Stop the data transmission, else it will continue forever.
    tile_device.StopIntegratedData()


@then(parsers.cfparse("Daq receives data INTEGRATED_CHANNEL_DATA"))
def check_capture_integrated(
    change_event_callbacks: MockTangoEventCallbackGroup,
    get_hdf5_count: Callable,
    initial_hdf5_count: int,
    daq_device: tango.DeviceProxy,
) -> None:
    """
    Confirm Daq has received the correct data.

    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.
    :param initial_hdf5_count: the initial number of hdf5 files in directory.
    :param get_hdf5_count: A callable to return the number of hdf5 files
        in a directory.
    :param daq_device: A 'tango.DeviceProxy' to the Daq device.
    """
    daq_status = json.loads(daq_device.DaqStatus())
    # Bandpass mode uses a different callback so we expect a different event.
    if daq_status["Bandpass Monitor"]:
        change_event_callbacks["daq_xPolBandpass"].assert_change_event(Anything)
    else:
        try:
            change_event_callbacks["data_received_callback"].assert_change_event(
                ("integrated_channel", Anything)
            )
        except AssertionError:
            pytest.fail("No integrated data received.")
        final_hdf5_count = wait_for_hdf5_file_count_increment(
            get_hdf5_count,
            initial_hdf5_count,
        )
        assert final_hdf5_count - initial_hdf5_count >= 1


@then(parsers.cfparse("Daq receives data CHANNEL_DATA"))
def check_capture_channel(
    change_event_callbacks: MockTangoEventCallbackGroup,
    get_hdf5_count: Callable,
    initial_hdf5_count: int,
    station_name: str,
) -> None:
    """
    Confirm Daq has received the correct data.

    :param station_name: the name of the station under test.
    :param change_event_callbacks: a dictionary of callables to be used as
        tango change event callbacks.
    :param initial_hdf5_count: the initial number of hdf5 files in directory.
    :param get_hdf5_count: A callable to return the number of hdf5 files
        in a directory.
    """
    try:
        change_event_callbacks["data_received_callback"].assert_change_event(
            ("burst_channel", Anything)
        )
    except AssertionError:
        pytest.fail("No burst data received.")
    final_hdf5_count = wait_for_hdf5_file_count_increment(
        get_hdf5_count,
        initial_hdf5_count,
    )
    assert final_hdf5_count - initial_hdf5_count >= 1


@pytest.fixture(name="get_hdf5_count", scope="session")
def get_hdf5_count_fixture(get_hdf5_files: Callable) -> Callable:
    """
    Return a function to count number of .hdf5 files in a given directory.

    :param get_hdf5_files: the a callable to retreive hdf5 files.

    :return: A function to count .hdf5 files in directory.
    """

    def _hdf5_count() -> int:
        return len(get_hdf5_files())

    return _hdf5_count


@pytest.fixture(name="get_hdf5_files", scope="session")
def get_hdf5_fixture(hdf5_directory: str) -> Callable:
    """
    Return a function to get .hdf5 files in a given directory.

    :param hdf5_directory: the hdf5 destination file.

    :return: A function return .hdf5 files in directory.
    """

    def _hdf5_files() -> list[str]:
        return [f for f in os.listdir(hdf5_directory) if f.endswith(".hdf5")]

    return _hdf5_files


@pytest.fixture(name="hdf5_directory", scope="session")
def hdf5_directory_fixture() -> str:
    """
    Return the path to the test-data directory.

    :return: the name of target hdf5 directory.
    """
    return "/test-data/test_eb_id/ska-low-mccs/test_scan_id"
