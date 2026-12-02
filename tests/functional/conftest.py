# pylint: disable=too-many-lines
# -*- coding: utf-8 -*-
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""This module contains pytest-specific test harness for SPSHW functional tests."""

from __future__ import annotations

import json
import os
import queue
import re
import time
import warnings
from time import sleep
from typing import Any, Callable, Iterator
from unittest.mock import patch

import _pytest
import numpy as np
import pytest
import tango
from pytest_bdd import given, parsers
from ska_control_model import AdminMode
from ska_tango_testing.mock.tango import MockTangoEventCallbackGroup

from tests.harness import (
    DEFAULT_STATION_LABEL,
    SpsTangoTestHarness,
    SpsTangoTestHarnessContext,
    get_sps_station_name,
    get_station_label,
)

from ..test_tools import AttributeWaiter

TIMEOUT = 90  # Used in wait for obsState and lrcs to finish


# TODO: https://github.com/pytest-dev/pytest-forked/issues/67
# We're stuck on pytest 6.2 until this gets fixed, and this version of
# pytest is not fully typehinted
def pytest_addoption(
    parser: _pytest.config.argparsing.Parser,  # type: ignore[name-defined]
) -> None:
    """
    Add a command line option to pytest.

    This is a pytest hook, here implemented to add the `--true-context`
    option, used to indicate that a true Tango subsystem is available,
    so there is no need for the test harness to spin up a Tango test
    context.

    :param parser: the command line options parser
    """
    parser.addoption(
        "--true-context",
        action="store_true",
        default=False,
        help=(
            "Tell pytest that you have a true Tango context and don't "
            "need to spin up a Tango test context"
        ),
    )
    parser.addoption(
        "--hw-deployment",
        action="store_true",
        default=False,
        help=(
            "Tell pytest that you have a true Tango context against HW and can "
            "run HW only tests"
        ),
    )
    parser.addoption(
        "--subrack-api",
        action="store",
        default=None,
        help=(
            "Run the subrack web API tests against the web API at HOST:PORT, "
            "of a subrack or a subrack simulator"
        ),
    )


def pytest_configure(config: pytest.Config) -> None:
    """
    Register the markers used by the functional tests.

    :param config: the pytest config.
    """
    config.addinivalue_line(
        "markers",
        "subrack_api: subrack web API tests, only run with --subrack-api",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """
    Deselect the subrack web API tests unless they have a target.

    :param config: the pytest config.
    :param items: the collected tests.
    """
    if config.getoption("--subrack-api") is not None:
        return
    deselected = [item for item in items if item.get_closest_marker("subrack_api")]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = [item for item in items if item not in deselected]


@pytest.fixture(name="command_info")
def command_info_fixture() -> dict[str, Any]:
    """
    Fixture to store command ID.

    :returns: Empty dictionary.
    """
    return {}


@pytest.fixture(name="nof_antennas")
def nof_antennas_fixture() -> int:
    """
    Fixture for the number of antennas per tile.

    :returns: Number of antennas (16).
    """
    return 16


@pytest.fixture(name="nof_channels")
def nof_channels_fixture() -> int:
    """
    Fixture for the number of channels.

    :returns: Number of channels (384).
    """
    return 384


@pytest.fixture(name="nof_pols")
def nof_pols_fixture() -> int:
    """
    Fixture for the number of polarizations.

    Includes cross-pol terms.

    :returns: Number of polarizations (4).
    """
    return 4


@pytest.fixture(name="stations_devices_exported")
def station_devices_exported_fixture(
    station_tiles: list[tango.DeviceProxy],
    station_subracks: list[tango.DeviceProxy],
    station: tango.DeviceProxy,
    station_daqs: list[tango.DeviceProxy],
) -> list[tango.DeviceProxy]:
    """
    Fixture containing a DeviceProxy for all station devices.

    :param station_tiles: A list containing the ``tango.DeviceProxy``
        of the station tiles. Or Empty list if no devices found.
    :param station_subracks: A list containing the ``tango.DeviceProxy``
        of the stations subracks. Or Empty list if no devices found.
    :param station: A ``tango.DeviceProxy`` to the stations under test.
    :param station_daqs: A list containing the ``tango.DeviceProxy``
         of the stations daqs. Or Empty list if no devices found.

    :returns: A list of DeviceProxy for available station devices.
    """
    stations = [station] if station is not None else []
    return station_tiles + station_subracks + stations + station_daqs


@pytest.fixture(name="station")
def station_fixture(
    station_label: str, true_context: bool
) -> Iterator[tango.DeviceProxy | None]:
    """
    Fixture containing a proxy to the station under test.

    :param station_label: the names of the station we are testing against.
    :param true_context: Whether we are testing against a real deployment.

    :yields: a proxy to the station under test.
    """
    if not true_context:
        yield None
        return
    yield tango.DeviceProxy(get_sps_station_name(station_label))


@pytest.fixture(name="sps_devices_exported")
def sps_devices_exported_fixture(
    exported_tiles: list[tango.DeviceProxy],
    exported_subracks: list[tango.DeviceProxy],
    exported_stations: list[tango.DeviceProxy],
    exported_daqs: list[tango.DeviceProxy],
    exported_pdus: list[tango.DeviceProxy],
) -> list[tango.DeviceProxy]:
    """
    Fixture containing a DeviceProxy for all sps devices.

    :param exported_tiles: A list containing the ``tango.DeviceProxy``
        of the exported tiles. Or Empty list if no devices exported.
    :param exported_subracks: A list containing the ``tango.DeviceProxy``
        of the exported subracks. Or Empty list if no devices exported.
    :param exported_stations: A list containing the ``tango.DeviceProxy``
        of the exported stations. Or Empty list if no devices exported.
    :param exported_daqs: A list containing the ``tango.DeviceProxy``
         of the exported daqs. Or Empty list if no devices exported.
    :param exported_pdus: A list containing the ``tango.DeviceProxy``
         of the exported pdus. Or Empty list if no devices exported.

    :returns: A list of DeviceProxy for exported sps devices.
    """
    return (
        exported_tiles
        + exported_subracks
        + exported_stations
        + exported_daqs
        + exported_pdus
    )


@pytest.fixture(name="exported_tiles")
def exported_tiles_fixture(true_context: bool) -> list[tango.DeviceProxy]:
    """
    Return a list with a DeviceProxy to the tiles under test.

    :param true_context: whether to test against an existing Tango deployment

    :return: A list containing the ``tango.DeviceProxy`` of the exported tiles.
        Or Empty list if no devices exported.
    """
    if true_context:
        return [
            tango.DeviceProxy(trl)
            for trl in tango.Database().get_device_exported("low-mccs/tile/*")
        ]
    return []


@pytest.fixture(name="station_tiles")
def available_station_tiles(
    true_context: bool, station_label: str
) -> list[tango.DeviceProxy]:
    """
    Return a list with a DeviceProxy to the tiles in station.

    :param true_context: whether to test against an existing Tango deployment
    :param station_label: the label of the station we are testing against.

    :return: A list containing the ``tango.DeviceProxy`` of the tiles in station.
        Or Empty list if no devices available
    """
    tile_pattern = rf"low-mccs/tile/{re.escape(station_label)}-tpm(?P<number>\d{{2}})"

    if true_context:
        _available_station_tiles = []
        for exported_tile_trl in tango.Database().get_device_exported(
            f"low-mccs/tile/{station_label}*"
        ):
            match = re.match(tile_pattern, exported_tile_trl)
            if match:
                try:
                    exported_tile = tango.DeviceProxy(exported_tile_trl)
                    exported_tile.ping()
                    _available_station_tiles.append(exported_tile)
                except tango.DevFailed:
                    pass

        return _available_station_tiles

    warnings.warn("This fixture does not yet support a simulated context.")
    return []


@pytest.fixture(name="exported_pdus")
def exported_pdus_fixture(true_context: bool) -> list[tango.DeviceProxy]:
    """
    Return a list with a DeviceProxy to the pdus under test.

    :param true_context: whether to test against an existing Tango deployment

    :return: A list containing the ``tango.DeviceProxy`` of the exported PDU'.
        Or Empty list if no devices exported.
    """
    if true_context:
        return [
            tango.DeviceProxy(trl)
            for trl in tango.Database().get_device_exported("low-mccs/pdu/*")
        ]
    return []


@pytest.fixture(name="exported_subracks")
def exported_subracks_fixture(true_context: bool) -> list[tango.DeviceProxy]:
    """
    Return a list with a DeviceProxy to the subracks under test.

    :param true_context: whether to test against an existing Tango deployment

    :return: A list containing the ``tango.DeviceProxy`` of the exported subracks.
        Or Empty list if no devices exported.
    """
    if true_context:
        return [
            tango.DeviceProxy(trl)
            for trl in tango.Database().get_device_exported("low-mccs/subrack/*")
        ]
    return []


@pytest.fixture(name="station_subracks")
def available_station_subracks(
    true_context: bool, station_label: str
) -> list[tango.DeviceProxy]:
    """
    Return a list with a DeviceProxy to the subracks in station.

    :param true_context: whether to test against an existing Tango deployment
    :param station_label: the label of the station we are testing against.

    :return: A list containing the ``tango.DeviceProxy`` of the subracks in station.
        Or Empty list if no devices available
    """
    subrack_pattern = rf"low-mccs/subrack/{re.escape(station_label)}-sr(?P<number>\d+)"

    if true_context:
        _available_station_subracks = []
        for exported_subrack_trl in tango.Database().get_device_exported(
            "low-mccs/subrack/*"
        ):
            match = re.match(subrack_pattern, exported_subrack_trl)
            if match:
                try:
                    exported_subrack = tango.DeviceProxy(exported_subrack_trl)
                    exported_subrack.ping()
                    _available_station_subracks.append(exported_subrack)
                except tango.DevFailed:
                    pass

        return _available_station_subracks

    warnings.warn("This fixture does not yet support a simulated context.")
    return []


@pytest.fixture(name="exported_stations")
def exported_stations_fixture(true_context: bool) -> list[tango.DeviceProxy]:
    """
    Return the trls of the stations under test.

    :param true_context: whether to test against an existing Tango deployment

    :return: A list containing the ``tango.DeviceProxy`` of the exported stations.
        Or Empty list if no devices exported.
    """
    if true_context:
        return [
            tango.DeviceProxy(trl)
            for trl in tango.Database().get_device_exported("low-mccs/spsstation/*")
        ]
    return []


@pytest.fixture(name="exported_daqs")
def exported_daq_fixture(true_context: bool) -> list[tango.DeviceProxy]:
    """
    Return the trls of the daq under test.

    :param true_context: whether to test against an existing Tango deployment

    :return: A list containing the ``tango.DeviceProxy`` of the exported daqs.
        Or Empty list if no devices exported.
    """
    if true_context:
        return [
            tango.DeviceProxy(trl)
            for trl in tango.Database().get_device_exported("low-mccs/daqreceiver/*")
        ]
    return []


@pytest.fixture(name="station_daqs")
def available_station_daqs(
    true_context: bool, station_label: str
) -> list[tango.DeviceProxy]:
    """
    Return a list of ``tango.DeviceProxy`` to the daqs in station.

    :param true_context: whether to test against an existing Tango deployment
    :param station_label: the label of the station we are testing against.

    :return: A list containing the ``tango.DeviceProxy`` of the daqs in station.
        Or Empty list if no devices available
    """
    daq_pattern = rf"low-mccs/daqreceiver/{re.escape(station_label)}(?:-bandpass)?"

    if true_context:
        _available_station_daqs = []
        for exported_daq_trl in tango.Database().get_device_exported(
            "low-mccs/daqreceiver/*"
        ):
            match = re.match(daq_pattern, exported_daq_trl)
            if match:
                try:
                    exported_daq = tango.DeviceProxy(exported_daq_trl)
                    exported_daq.ping()
                    _available_station_daqs.append(exported_daq)
                except tango.DevFailed:
                    pass

        return _available_station_daqs

    warnings.warn("This fixture does not yet support a simulated context.")
    return []


@pytest.fixture(name="available_stations")
def available_stations_fixture(true_context: bool, station_label: str) -> list[str]:
    """
    Return the name of all stations available in environment.

    When a True context this will return all exported stations
    that can be pinged.
    When in a test context we will simply return the station under test.

    :param true_context: whether to test against an existing Tango deployment
    :param station_label: the label of the station under test.

    :return: the name of the station under test
    """
    if true_context:
        db = tango.Database()
        stations_exported = db.get_device_exported("low-mccs/spsstation/*")
        _available_stations = []
        for station in stations_exported:
            try:
                exp_station_instance = tango.DeviceProxy(station)
                # Ping to check that it is available.
                exp_station_instance.ping()
                _available_stations.append(station)
            except tango.DevFailed:
                pass
        return [
            str(station).rsplit("low-mccs/spsstation/", maxsplit=1)[-1]
            for station in _available_stations
        ]
    try:
        tango.DeviceProxy(get_sps_station_name(station_label)).ping()
        return [station_label]
    except tango.DevFailed:
        return []


@pytest.fixture(name="available_tiles")
def available_tiles_fixture(true_context: bool) -> list[str]:
    """
    Return the name of the tiles under test.

    :param true_context: whether to test against an existing Tango deployment

    :return: the name of the station under test
    """
    if true_context:
        db = tango.Database()
        tiles = db.get_device_exported("low-mccs/tile/*")
        return [str(tile).rsplit("low-mccs/tile/", maxsplit=1)[-1] for tile in tiles]
    return [DEFAULT_STATION_LABEL]


@pytest.fixture(name="true_context", scope="session")
def true_context_fixture(request: pytest.FixtureRequest) -> bool:
    """
    Return whether to test against an existing Tango deployment.

    If True, then Tango is already deployed, and the tests will be run
    against that deployment.

    If False, then Tango is not deployed, so the test harness will stand
    up a test context and run the tests against that.

    :param request: A pytest object giving access to the requesting test
        context.

    :return: whether to test against an existing Tango deployment
    """
    if request.config.getoption("--true-context"):
        return True
    if os.getenv("TRUE_TANGO_CONTEXT", None):
        return True
    return False


@pytest.fixture(name="hw_context", scope="session")
def hw_context_fixture(request: pytest.FixtureRequest) -> bool:
    """
    Return whether to test against an real HW only.

    :param request: A pytest object giving access to the requesting test
        context.

    :return: whether to to test against an real HW only.
    """
    return request.config.getoption("--hw-deployment")


@pytest.fixture(name="subrack_address", scope="module")
def subrack_address_fixture() -> tuple[str, int] | None:
    """
    Return the address of a subrack.

    If a real hardware subrack is present, or there is a pre-existing
    simulator, then this fixture returns the subrack address as a
    (hostname, port) tuple. If there is no pre-existing subrack server,
    then this fixture returns None, indicating that the test harness
    should stand up a subrack simulator server itself.

    :return: the address of a subrack, or None if a subrack server is
        not yet running.
    """
    address_var = "SUBRACK_ADDRESS"
    if address_var in os.environ:
        [host, port_str] = os.environ[address_var].split(":")
        return host, int(port_str)
    return None


@pytest.fixture(name="station_label", scope="module")
def station_label_fixture() -> str:
    """
    Return the name of the station under test.

    This is the single place the station under test is resolved. Set the
    ``STATION_LABEL`` environment variable to target any station. A test
    module may override this fixture to choose a different default (via
    :py:func:`tests.harness.get_station_label`), but ``STATION_LABEL``
    always wins.

    :return: the name of the station under test.
    """
    return get_station_label()


def _lowest_station_device_id(
    station_label: str, property_name: str, id_pattern: str
) -> int | None:
    r"""
    Return the lowest device ID the SpsStation is configured with.

    This reads the SpsStation device properties from the Tango database,
    so that tests discover which subracks/tiles a station has, rather than
    assuming a layout from the station name.

    :param station_label: the label of the station under test.
    :param property_name: the SpsStation property listing the device TRLs,
        e.g. ``SubrackFQDNs``.
    :param id_pattern: regex with one group capturing the numeric ID at the
        end of each TRL, e.g. ``-sr(\d+)$``.

    :return: the lowest ID found, or None if the station has no such devices.
    """
    trls = tango.Database().get_device_property(
        get_sps_station_name(station_label), property_name
    )[property_name]
    ids = sorted(
        int(match.group(1)) for trl in trls if (match := re.search(id_pattern, trl))
    )
    return ids[0] if ids else None


@pytest.fixture(name="subrack_id", scope="module")
def subrack_id_fixture(true_context: bool, station_label: str) -> int:
    """
    Return the id of the subrack under test.

    Precedence: the ``SUBRACK_ID`` environment variable, then (in a true
    context) the lowest-numbered subrack of the station under test,
    otherwise 1, which is what the test harness deploys.

    :param true_context: whether to test against an existing Tango deployment
    :param station_label: the label of the station under test.

    :return: the id of the subrack under test.
    """
    if subrack_id := os.environ.get("SUBRACK_ID"):
        return int(subrack_id)
    if true_context:
        return (
            _lowest_station_device_id(station_label, "SubrackFQDNs", r"-sr(\d+)$") or 1
        )
    return 1


@pytest.fixture(name="tile_id", scope="module")
def tile_id_fixture(true_context: bool, station_label: str) -> int:
    """
    Return the id of the tile under test.

    Precedence: the ``TILE_ID`` environment variable, then (in a true
    context) the lowest-numbered tile of the station under test,
    otherwise 1, which is what the test harness deploys.

    :param true_context: whether to test against an existing Tango deployment
    :param station_label: the label of the station under test.

    :return: the id of the tile under test.
    """
    if tile_id := os.environ.get("TILE_ID"):
        return int(tile_id)
    if true_context:
        return _lowest_station_device_id(station_label, "TileFQDNs", r"-tpm(\d+)$") or 1
    return 1


@given("an SPS deployment against HW")
def check_against_hardware(hw_context: bool) -> None:
    """
    Skip the test if not against HW.

    :param hw_context: whether or not the current context is against real HW.
    """
    if not hw_context:
        pytest.skip("This test requires real HW.")


@given("an SPS deployment against a real context")
def check_against_real_context(true_context: bool) -> None:
    """
    Skip the test if not in real context.

    :param true_context: whether or not the current context is real.
    """
    if not true_context:
        pytest.skip("This test requires real context.")


@given(
    parsers.cfparse("this test is running against a {deployment} station."),
    target_fixture="station_name",
)
def station_under_test_step(
    deployment: str,
    station_label: str,
    available_stations: list[str],
    true_context: bool,
    hw_context: bool,
) -> str:
    """
    Return the station under test, if it is the kind this scenario needs.

    Scenarios declare whether they need a ``hardware`` or ``simulated``
    station, rather than naming a particular station, so they run against
    whichever station ``STATION_LABEL`` selects.

    :param deployment: the kind of station the scenario needs:
        ``hardware`` or ``simulated``.
    :param station_label: the label of the station under test.
    :param available_stations: the stations that can be reached.
    :param true_context: whether to test against an existing Tango deployment
    :param hw_context: whether the deployment is against real hardware.

    :return: the name of the station under test.
    """
    if deployment not in ("hardware", "simulated"):
        pytest.fail(f"Unknown deployment {deployment!r}: use hardware or simulated.")
    if not true_context:
        pytest.skip("This needs to be run in a true-context")
    if (deployment == "hardware") != hw_context:
        pytest.skip(f"This scenario needs a {deployment} station.")
    if station_label not in available_stations:
        pytest.fail(
            f"Station under test {station_label!r} is not reachable. "
            f"Set STATION_LABEL to one of {available_stations}."
        )
    return station_label


# pylint: disable=too-many-arguments
@pytest.fixture(name="functional_test_context", scope="module")
def functional_test_context_fixture(
    true_context: bool,
    station_label: str,
    subrack_id: int,
    subrack_address: tuple[str, int] | None,
    daq_id: int,
    db_temperature_thresholds: dict[str, Any],
    db_voltage_thresholds: dict[str, Any],
    db_current_thresholds: dict[str, Any],
) -> Iterator[SpsTangoTestHarnessContext]:
    """
    Yield a Tango context containing the device/s under test.

    :param true_context: whether to test against an existing Tango
        deployment
    :param station_label: name of the station under test.
    :param subrack_id: ID of the subrack Tango device.
    :param subrack_address: the address of a subrack server if one is
        already running; otherwise None.
    :param daq_id: the ID of the daq receiver
    :param db_temperature_thresholds: fixture containing the mocked temperature
        thresholds in db at point of startup.
    :param db_voltage_thresholds: fixture containing the mocked voltage
        thresholds in db at point of startup.
    :param db_current_thresholds: fixture containing the mocked current
        thresholds in db at point of startup.

    :yields: a Tango context containing the devices under test
    """
    if not true_context:
        with patch(
            "ska_low_mccs_spshw.tile.tile_device._get_firmware_threshold_db_connection"
        ) as mock_get_db_connection:
            mock_db = mock_get_db_connection.return_value
            mock_db.get_device_attribute_property.return_value = {
                "temperatures": db_temperature_thresholds,
                "voltages": db_voltage_thresholds,
                "currents": db_current_thresholds,
            }

            harness = SpsTangoTestHarness(station_label)
            if subrack_address is None:
                harness.add_subrack_simulator(subrack_id)
            harness.add_subrack_device(subrack_id, subrack_address)
            harness.add_tile_device(1)
            harness.set_sps_station_device(
                subrack_ids=range(1, 2), tile_ids=range(1, 2)
            )
            with harness as context:
                yield context
    else:
        harness = SpsTangoTestHarness(station_label)
        with harness as context:
            yield context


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
        "subrack_max_fan_speeds",
        "subrack_tpm_power_state",
        "subrack_tpm_present",
        "daq_state",
        "daq_lrc_executing",
        "daq_lrc_finished",
        "daq_xPolBandpass",
        "daq_yPolBandpass",
        "data_received_callback",
        "tile_adminMode",
        "device_state",
        "device_adminmode",
        "tile_programming_state",
        timeout=60.0,
    )


@pytest.fixture(name="acquisition_duration", scope="session")
def acquisition_duration_fixture() -> int:
    """
    Return the duration of data capture in seconds.

    :return: Duration of data capture.
    """
    return 2


# pylint: disable=inconsistent-return-statements
def poll_until_consumer_running(
    daq: tango.DeviceProxy, wanted_consumer: str, no_of_iters: int = 10
) -> None:
    """
    Poll until a specific consumer is running.

    This function recursively calls itself up to `no_of_iters` times.

    :param daq: the DAQ receiver Tango device
    :param wanted_consumer: the consumer we're waiting for
    :param no_of_iters: number of times to iterate
    """
    status = json.loads(daq.DaqStatus())
    for consumer in status["Running Consumers"]:
        if wanted_consumer in consumer:
            return

    if no_of_iters == 1:
        pytest.fail(f"Wanted consumer: {wanted_consumer} not started.")

    sleep(3)  # Waiting for SKUID to timeout...
    return poll_until_consumer_running(daq, wanted_consumer, no_of_iters - 1)


def poll_until_consumers_running(
    daq: tango.DeviceProxy, wanted_consumer_list: list[str], no_of_iters: int = 10
) -> None:
    """
    Poll until a list of consumers are running.

    :param daq: the DAQ receiver Tango device
    :param wanted_consumer_list: the consumers we're waiting for
    :param no_of_iters: number of times to iterate
    """
    for consumer in wanted_consumer_list:
        poll_until_consumer_running(daq, consumer, no_of_iters)


# pylint: disable=inconsistent-return-statements
def poll_until_consumers_stopped(daq: tango.DeviceProxy, no_of_iters: int = 5) -> None:
    """
    Poll until device is in wanted state.

    This function recursively calls itself up to `no_of_iters` times.

    :param daq: the DAQ receiver Tango device
    :param no_of_iters: number of times to iterate
    """
    status = json.loads(daq.DaqStatus())
    if status["Running Consumers"] == []:
        return

    if no_of_iters == 1:
        msg = f'Consumers not stopped: {status["Running Consumers"]}.\n'
        msg += f"CommandResult: {daq.lrcFinished}\n"
        msg += f"CommandQueue: {daq.lrcQueue}\n"
        pytest.fail(msg)

    sleep(2)
    return poll_until_consumers_stopped(daq, no_of_iters - 1)


def poll_until_command_result(
    device: tango.DeviceProxy, cmd_id: str, expected_result: str, no_of_iters: int = 5
) -> None:
    """
    Poll until command has reached state.

    This function recursively calls itself up to `no_of_iters` times.

    :param device: the TANGO device
    :param expected_result: the command state we're waiting for
    :param cmd_id: The command ID we're interested in.
    :param no_of_iters: number of times to iterate
    """
    lrc_result = None
    lrc_finished = device.lrcFinished
    try:
        # Extract the result of the cmd_id.
        for lrc_values in lrc_finished:
            lrc_values = json.loads(lrc_values)
            if lrc_values["uid"] == cmd_id:
                lrc_result = lrc_values["status"]
                break
    except ValueError as e:
        lrc_result = e
        # pass
    if lrc_result == expected_result:
        return
    if no_of_iters == 1:
        pytest.fail(
            f"Command {cmd_id} did not reach desired state: "
            f"{device.lrcExecuting}\n"
            f"Result: {lrc_result}"
        )
    if lrc_result != expected_result:
        time.sleep(1)
        poll_until_command_result(device, cmd_id, expected_result, no_of_iters - 1)


# pylint: disable=inconsistent-return-statements
def poll_until_state_change(
    device: tango.DeviceProxy, wanted_state: tango.DevState, no_of_iters: int = 5
) -> None:
    """
    Poll until device is in wanted state.

    This function recursively calls itself up to `no_of_iters` times.

    :param device: the TANGO device
    :param wanted_state: the state we're waiting for
    :param no_of_iters: number of times to iterate
    """
    if device.state() == wanted_state:
        return

    if no_of_iters == 1:
        print(f"{device.healthreport=}")
        pytest.fail(
            f"device {device.dev_name()} not in desired state, "
            f"wanted: {wanted_state}, actual: {device.state()}, "
            f"status: {device.status()}"
        )

    sleep(2)
    return poll_until_state_change(device, wanted_state, no_of_iters - 1)


def expect_attribute(
    tango_device: tango.DeviceProxy,
    attr: str,
    value: Any,
    *,
    timeout: float = 60.0,
) -> bool:
    """
    Wait for Tango attribute to have a certain value using a subscription.

    Sets up a subscription to a Tango device attribute,
    waits for the attribute to have the provided value within a given time,
    then removes the subscription.

    :param tango_device: a DeviceProxy to a Tango device
    :param attr: the name of the attribute to be monitored
    :param value: the attribute value we're waiting for
    :param timeout: the maximum time to wait, in seconds
    :return: True if the attribute has the expected value within the given timeout
    """
    print(f"Expecting {tango_device.dev_name()}/{attr} == {value!r} within {timeout}s")
    _queue: queue.SimpleQueue[tango.EventData] = queue.SimpleQueue()
    subscription_id = tango_device.subscribe_event(
        attr,
        tango.EventType.CHANGE_EVENT,
        _queue.put,
    )
    deadline = time.time() + timeout
    try:
        while True:
            event = _queue.get(timeout=deadline - time.time())
            print(f"Got {tango_device.dev_name()}/{attr} == {event.attr_value.value!r}")
            if event.attr_value.value == value:
                return True
    finally:
        tango_device.unsubscribe_event(subscription_id)


def verify_bandpass_state(daq_device: tango.DeviceProxy, state: bool) -> None:
    """
    Verify that the bandpass monitor is in the desired state.

    :param daq_device: A 'tango.DeviceProxy' to the Daq device.
    :param state: the desired state of the bandpass monitor.
    """
    time_elapsed = 0
    timeout = 10
    while time_elapsed < timeout:
        daq_status = json.loads(daq_device.DaqStatus())
        if daq_status["Bandpass Monitor"] == state:
            break
        time.sleep(1)
        time_elapsed += 1
    assert daq_status["Bandpass Monitor"] == state
    if state:
        assert daq_status["Running Consumers"] == [["INTEGRATED_CHANNEL_DATA", 5]]
    else:
        assert daq_status["Running Consumers"] == []


@pytest.fixture(name="synchronised_tile_device")
def synchronised_tile_device_fixture(
    tile_device: tango.DeviceProxy,
) -> Iterator[tango.DeviceProxy]:
    """
    Fixture that returns a DeviceProxy to a Synchronised TPM.

    :param tile_device: fixture that provides a
        :py:class:`tango.DeviceProxy` to the device under test, in a
        :py:class:`tango.test_context.DeviceTestContext`.

    :yield: a 'DeviceProxy' to the Synchronised tile.
    """
    if tile_device.adminMode != AdminMode.ONLINE:
        initial_adminmode = tile_device.adminMode
        tile_device.adminMode = AdminMode.ONLINE

        # Only expect an update to the tileprogrammingstate
        # when transitioning from OFFLINE to ONLINE.
        # A transition from a subset of ONLINE (i.e. ENGINEERING )
        # does not trigger an evaluation of tileprogrammingstate.
        if initial_adminmode == AdminMode.OFFLINE:
            AttributeWaiter(timeout=60).wait_for_value(
                tile_device,
                "tileProgrammingState",
                None,
                lookahead=5,
            )

    if tile_device.tileProgrammingState != "Synchronised":
        if tile_device.state() in [tango.DevState.UNKNOWN]:
            # We are adminMode.ONLINE, we should discover state.
            AttributeWaiter(timeout=8).wait_for_value(
                tile_device,
                "tileProgrammingState",
                None,
            )
        if tile_device.state() == tango.DevState.OFF:
            tile_device.on()
        else:
            tile_device.initialise()

        AttributeWaiter(timeout=60).wait_for_value(
            tile_device,
            "tileProgrammingState",
            "Synchronised",
            lookahead=5,
        )

    yield tile_device


@pytest.fixture(name="wait_for_lrcs_to_finish")
def wait_for_lrcs_to_finish_fixture() -> Callable:
    """
    Wait for Long Running Commands on devices under test to finish.

    We are sending quite a few LRCs in some of these tests, we must ensure
    they are complete before moving onto the next step, or before trying to
    read attributes.

    :returns: a callable checking status of LRCs on all devices.
    """

    def _wait_for_lrcs_to_finish(
        devices: list[tango.DeviceProxy], timeout: int = TIMEOUT
    ) -> None:
        count = 0

        for device in devices:
            count = 0
            while device.lrcQueue != () or device.lrcExecuting != ():
                time.sleep(1)
                count += 1
                if count == timeout:
                    pytest.fail(
                        f"LRCs still running after {timeout} seconds: "
                        f"{device.dev_name()} : {device.lrcQueue=} "
                        f"{device.lrcExecuting=}"
                    )

    return _wait_for_lrcs_to_finish


def wait_for_condition(
    condition_func: Callable[[], bool], timeout: float = 120, poll_interval: float = 0.1
) -> bool:
    """
    Wait for condition with a timeout.

    :param condition_func: The condition function
    :param timeout: The timeout in seconds
    :param poll_interval: The polling interval
    :returns: True/False if all condition is satisfied.

    """
    start_time = time.time()
    while True:
        try:
            if condition_func():
                return True
        except (
            tango.ConnectionFailed,
            tango.DevFailed,
            tango.CommunicationFailed,
        ):
            pass
        if time.time() - start_time > timeout:
            break
        time.sleep(poll_interval)
    return False


@pytest.fixture(name="excluded_tile_attributes")
def excluded_tile_attributes_fixture() -> list[str]:
    """
    Return attribute names to exclude when bulk-reading Tile attributes.

    These attributes are known to fail or be invalid to read for reasons
    unrelated to hardware lock contention, so excluding them avoids false
    positives when stress-testing the interface.

    :returns: a list of attribute names to exclude.
    """
    return [
        "buildState",  # Mismatch between cpp and tango args.
        "clockPresent",  # Not yet implemented in ska-low-sps-tpm-api.
        "sysrefPresent",  # Not yet implemented in ska-low-sps-tpm-api.
        "longRunningCommandInProgress",  # deprecated and noisy
        "longRunningCommandProgress",  # deprecated and noisy
        "longRunningCommandStatus",  # deprecated and noisy
        "longRunningCommandsInQueue",  # deprecated and noisy
        "longRunningCommandIDsInQueue",  # deprecated and noisy
        "longRunningCommandResult",  # deprecated and noisy
        "stationBeamFlagEnabled",  # not allowed when initialising.
        # OverflowError: Value is too large error (related SKB-1397 ?)
        "dsp_station_beamf_ddr_parity_error_count_fpga0",
        # OverflowError: Value is too large error (related SKB-1397 ?)
        "dsp_station_beamf_ddr_parity_error_count_fpga1",
        "_lrcEvent",  # Requires more setup than the test performs.
        "timing_pll_40g_count",  # Only available in specific bios versions.
    ] + [
        f"temperatures_adc{i}" for i in range(16)
    ]  # Only available in > 2 Hardware versions


@pytest.fixture(name="calibration_coefficients")
def calibration_coefficients_fixture(
    nof_channels: int, nof_antennas: int, nof_pols: int
) -> list[list[list[list[float]]]]:
    """
    Return a list of calibration coefficients.

    Calibration coefficients should be normalized complex values around 1.0+0j,
    representing the antenna response. This fixture generates the same
    calibration for all channels, with each antenna having a unique value:
    antenna 1 (index 0) = 0.1+0j, antenna 2 (index 1) = 0.2+0j, ...,
    antenna 16 (index 15) = 1.6+0j. All polarizations for an antenna use
    the same value.

    :param nof_channels: Number of channels.
    :param nof_antennas: Number of antennas per tile.
    :param nof_pols: Number of polarizations.

    :returns: A list of calibration coefficients.
    """
    # Create array with shape (nof_channels, nof_antennas, nof_pols, 2)
    calibration_coefficients = np.zeros(
        (nof_channels, nof_antennas, nof_pols, 2), dtype=float
    )

    # Set same calibration for all channels
    # Each antenna gets value (antenna_index + 1) * 0.1 as the real component
    for antenna in range(nof_antennas):
        antenna_value = (antenna + 1) * 0.1  # 0.1, 0.2, 0.3, ..., 1.6
        calibration_coefficients[:, antenna, :, 0] = antenna_value  # Real part
        calibration_coefficients[:, antenna, :, 1] = 0.0  # Imaginary part

    return calibration_coefficients.tolist()
