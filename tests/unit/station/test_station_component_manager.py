#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""This module contains the tests of the tile component manage."""

from __future__ import annotations

import copy
import ipaddress
import json
import logging
import random
import threading
import time
import unittest.mock
from types import SimpleNamespace
from typing import Any, Final, Generator, Iterator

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
from ska_low_mccs_common import EventSerialiser
from ska_low_mccs_common.device_proxy import MccsDeviceProxy
from ska_tango_testing.mock import MockCallableGroup
from ska_tango_testing.mock.placeholders import Anything

from ska_low_mccs_spshw.station import (
    SpsStationComponentManager,
    SpsStationSelfCheckManager,
)
from ska_low_mccs_spshw.station import station_component_manager as station_cm
from ska_low_mccs_spshw.station.station_health_details import HealthDetailText
from ska_low_mccs_spshw.tile.tpm_status import TpmStatus
from tests.harness import SpsTangoTestHarness, get_subrack_name, get_tile_name
from tests.test_tools import FakeGroup as _FakeGroup
from tests.test_tools import FakeGroupReply as _FakeGroupReply

# pylint: disable=too-many-lines

ADC_CHANNELS: Final[int] = 32  # Number of ADC channels per tile, used in tests.


def _mock_group(name: str, tile_fqdns: list[str]) -> unittest.mock.Mock:
    """
    Build a tile group test double, for injection via ``tile_group=``.

    ``SpsStationComponentManager`` would otherwise build a real
    ``tango.Group``, which makes genuine Tango connections that don't
    exist in this mock-based harness. The mock returned here is spec'd
    against the real ``tango.Group`` (so a typo'd or removed method is
    caught) and wraps a ``_FakeGroup``, which fans calls out to the same
    registered mock tile devices the rest of the test suite uses.
    Individual tests can still override one method for one case, e.g.
    ``tile_group.write_attribute.side_effect = ...``.

    An injected group is trusted by ``SpsStationComponentManager`` to
    already contain every tile, so -- unlike when it builds a group
    itself -- it will not add these devices for us; we do it here
    instead.

    :param name: name of the group.
    :param tile_fqdns: FQDNs of the tiles to add to the group.

    :return: a mock tile group.
    """
    fake_group = _FakeGroup(name)
    for tile_fqdn in tile_fqdns:
        fake_group.add(tile_fqdn)
    return unittest.mock.Mock(spec=tango.Group, wraps=fake_group)


# pylint: disable = too-many-arguments
@pytest.fixture(name="test_context")
def fixture_test_context(
    subrack_id: int,
    mock_subrack_device_proxy: unittest.mock.Mock,
    tile_id: int,
    mock_tile_device_proxies: list[unittest.mock.Mock],
    daq_id: int,
    num_tiles: int,
) -> Iterator[None]:
    """
    Yield into a context in which Tango is running, with mock devices.

    The station component manager acts as a Tango client to the subrack
    and tile Tango device. In these unit tests, the subrack and tile
    Tango devices are mocked out, but since the station component
    manager uses tango to talk to them, we still need some semblance of
    a tango subsystem in place. Here, we assume that the station has
    only one subrack and four tiles.

    :param subrack_id: ID of the subrack Tango device to be mocked
    :param mock_subrack_device_proxy: a mock subrack device proxy
        that has been configured with the required subrack behaviours.
    :param tile_id: ID of the tile Tango device to be mocked
    :param mock_tile_device_proxies: a mock tile device proxy
        that has been configured with the required subrack behaviours.
    :param daq_id: the ID number of the DAQ receiver.
    :param num_tiles: Number of tiles to add.

    :yields: into a context in which Tango is running, with a mock
        subrack device.
    """
    harness = SpsTangoTestHarness()
    harness.add_mock_subrack_device(subrack_id, mock_subrack_device_proxy)
    harness.add_mock_subrack_device(subrack_id + 1, mock_subrack_device_proxy)
    # Add 4 tiles.
    for i in range(num_tiles):
        harness.add_mock_tile_device(
            tile_id + i,
            mock_tile_device_proxies[i],
        )
    with harness:
        yield


@pytest.fixture(name="callbacks")
def callbacks_fixture() -> MockCallableGroup:
    """
    Return a dictionary of callables to be used as callbacks.

    :return: a dictionary of callables to be used as callbacks.
    """
    return MockCallableGroup(
        "communication_status",
        "component_state",
        "task",
        "tile_health",
        "subrack_health",
        "wren_health",
        timeout=15.0,
    )


@pytest.fixture(name="station_label")
def station_label_fixture() -> str:
    """
    Station label for use in testing.

    :returns: a station label for use in testing.
    """
    return "ci-1"


@pytest.fixture(name="mock_tiles")
def mock_tiles_fixture(
    tile_id: int,
    num_tiles: int,
    station_label: str,
    logger: logging.Logger,
) -> list[MccsDeviceProxy]:
    """
    Return a proxy for each mock tile in the harness.

    :param tile_id: base tile ID used by the harness.
    :param num_tiles: number of mock tiles in the harness.
    :param station_label: station label used to build tile FQDNs.
    :param logger: logger for the proxy.

    :returns: list of proxies, one per mock tile.
    """
    return [
        MccsDeviceProxy(get_tile_name(tile_id + i, station_label), logger)
        for i in range(num_tiles)
    ]


# pylint: disable=too-many-arguments
@pytest.fixture(name="station_component_manager")
def station_component_manager_fixture(
    test_context: None,
    subrack_id: int,
    station_label: str,
    tile_id: int,
    logger: logging.Logger,
    callbacks: MockCallableGroup,
    antenna_uri: list[str],
    station_self_check_manager: SpsStationSelfCheckManager,
    num_tiles: int,
) -> SpsStationComponentManager:
    """
    Return a station component manager.

    :param test_context: a Tango test context running the required
        mock subservient devices
    :param subrack_id: ID of the subservient subrack Tango device
    :param station_label: name of the station.
    :param tile_id: ID of the subservient subrack Tango device
    :param logger: a logger to be used by the commonent manager
    :param callbacks: callback group
    :param antenna_uri: Location of antenna configuration file.
    :param station_self_check_manager: SpsStationSelfCheckManager with basic tests.
    :param num_tiles: Number of mock tiles to add.

    :return: a station component manager.
    """
    tile_fqdns = [get_tile_name(tile_id + i) for i in range(0, num_tiles)]
    sps_station_component_manager = SpsStationComponentManager(
        1,  # station_id
        [get_subrack_name(subrack_id), get_subrack_name(subrack_id + 1)],
        tile_fqdns,
        "",  # lmc_daq_trl
        "",  # bandpass_daq_trl
        "",  # calibration_daq_trl
        "",  # wren_trl
        ipaddress.IPv4Interface("10.0.0.152/16"),  # sdn_first_interface
        None,  # sdn_gateway
        None,  # csp_ingest_ip
        None,  # channeliser_rounding
        4,  # csp_rounding
        antenna_uri,
        True,  # whether or not to start bandpasses in initialise
        5,  # Bandpass integration time
        True,  # wren_health_check_fail_on_timeout
        120,  # wren_health_check_timeout
        logger,
        callbacks["communication_status"],
        callbacks["component_state"],
        callbacks["tile_health"],
        callbacks["subrack_health"],
        callbacks["wren_health"],
        tile_group=_mock_group("station-1-tiles", tile_fqdns),
    )
    # Patching through our self check manager basic tests.
    sps_station_component_manager.self_check_manager = station_self_check_manager
    return sps_station_component_manager


@pytest.fixture(name="generic_nested_dict")
def generic_nested_dict_fixture() -> dict:
    """
    Return fixture for generic nested dict.

    :returns: generic nested dict.
    """
    return {
        "key1": {"key2": {"key3": [1, 2, 3, 4, 5]}},
        "key4": {"key5": "some string", "key6": ["string1", "string2"]},
        "key3": [6, 7, 8, 9, 10],
    }


@pytest.mark.forked
def test_communication(
    station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
) -> None:
    """
    Test communication between the tile component manager and its tile.

    :param station_component_manager: the SPS station component manager
        under test
    :param callbacks: dictionary of driver callbacks.
    """
    assert station_component_manager.communication_state == CommunicationStatus.DISABLED

    # takes the component out of DISABLED. Connects with subrack (NOT with TPM)
    station_component_manager.start_communicating()
    callbacks["communication_status"].assert_call(CommunicationStatus.NOT_ESTABLISHED)
    callbacks["communication_status"].assert_call(CommunicationStatus.ESTABLISHED)

    callbacks["communication_status"].assert_not_called()

    station_component_manager.stop_communicating()

    callbacks["communication_status"].assert_call(CommunicationStatus.NOT_ESTABLISHED)
    callbacks["communication_status"].assert_call(CommunicationStatus.DISABLED)

    callbacks["communication_status"].assert_not_called()


@pytest.mark.parametrize(
    ("result", "target_adc", "bias"),
    [
        (7.5, 17, 0),
        # testing target adc
        (9.25, 14, 0),
        (6.0, 20, 0),
        # testing bias
        (8.5, 17, 1),
        (6.5, 17, -1),
        # testing limits
        (31.75, 0, -32),
        (0, 1600, 32),
        (0, 40, 0),
    ],
)
def test_trigger_adc_equalisation(
    communicating_station_component_manager: SpsStationComponentManager,
    result: float,
    target_adc: float,
    bias: float,
    mock_tile_device_proxies: list[unittest.mock.Mock],
) -> None:
    """
    Test the adc triggering equalisation.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param result: expected result after equalisation
    :param target_adc: the expected average power received by antennas in ADU units.
    :param bias: user specified bias.
    :param mock_tile_device_proxies: a mock tile device proxy
        that has been configured with the required subrack behaviours.
    """
    expected_adc = 16.0
    expected_preadu = 8.0

    for mock_tile in mock_tile_device_proxies:
        mock_tile.adcPower = [expected_adc] * 32  # type: ignore
        mock_tile.preaduLevels = [expected_preadu] * 32  # type: ignore
        mock_tile.tileProgrammingState = "Synchronised"  # type: ignore

    # Assertion fails, the preadu levels may be empty or containing something
    # in a non deterministic way
    # assert communicating_station_component_manager.preadu_levels == []

    communicating_station_component_manager.trigger_adc_equalisation(target_adc, bias)

    assert communicating_station_component_manager._desired_preadu_levels is not None
    for value in communicating_station_component_manager._desired_preadu_levels:
        assert value == result


def test_load_pointing_delays(
    communicating_station_component_manager: SpsStationComponentManager,
    mock_tiles: list[MccsDeviceProxy],
) -> None:
    """
    Test mapping in load pointing delays.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param mock_tiles: mock tile proxies, one per tile in the harness.
    """
    # First we need an example mapping for our antennas, we only have 1 tile in tests,
    # but lets pretend we have a whole station
    channels = list(range(16))

    # Let's make sure we've got a random assignment of antennas to channels
    random.shuffle(channels)
    antenna_no = 1
    for tpm in range(16):
        for channel in channels:
            communicating_station_component_manager._antenna_mapping[antenna_no] = {
                "tpm": tpm,  # tpm is 0 based (logical ID)
                "tpm_y_channel": channel * 2,
                "tpm_x_channel": channel * 2 + 1,
                "delay": 1,
            }
            antenna_no += 1

    # We have a mapping, lets give an argument, this arg
    # is un-realistic but useful for testing
    antenna_order_delays = [float(x) for x in range(513)]

    communicating_station_component_manager.load_pointing_delays(
        copy.deepcopy(antenna_order_delays)
    )

    # The zero-th element should be the zero-th element of the original input
    expected_tile_arg = [antenna_order_delays[0]] + [0.0] * 32

    # The rest of the args should be pairs of (delay, delay_rate) for each channel
    for channel in range(16):
        for (
            antenna_no,
            antenna_config,
        ) in communicating_station_component_manager._antenna_mapping.items():
            tile_no = antenna_config["tpm"]
            y_channel = antenna_config["tpm_y_channel"]
            if tile_no == 0 and int(y_channel / 2) == channel:  # First tile
                delay, delay_rate = (
                    antenna_order_delays[antenna_no * 2 - 1],
                    antenna_order_delays[antenna_no * 2],
                )
        # pylint: disable=possibly-used-before-assignment
        expected_tile_arg[2 * channel + 1] = delay
        expected_tile_arg[2 * channel + 2] = delay_rate

    mock_tiles[0].LoadPointingDelays.assert_next_call(pytest.approx(expected_tile_arg))


def test_preadu_levels_fanout_to_correct_tile(
    station_component_manager: SpsStationComponentManager,
    mock_tiles: list[MccsDeviceProxy],
    num_tiles: int,
) -> None:
    """
    Test that preadu_levels sends each tile's slice to the correct tile.

    preadu_levels slices its input by iteration order of
    ``self._tile_proxies``, which matches the registration order of
    ``mock_tiles``.

    :param station_component_manager: the SPS station component manager
        under test
    :param mock_tiles: mock tile proxies, one per tile in the harness.
    :param num_tiles: number of tiles in the test.
    """
    expected_levels_by_index = {i: [100.0 + i] * ADC_CHANNELS for i in range(num_tiles)}
    station_component_manager.preadu_levels = [
        level for i in range(num_tiles) for level in expected_levels_by_index[i]
    ]

    for i in range(num_tiles):
        assert list(mock_tiles[i].preaduLevels) == expected_levels_by_index[i]


@pytest.fixture(name="communicating_station_component_manager")
def communicating_station_component_manager_fixture(
    station_component_manager: SpsStationComponentManager, callbacks: MockCallableGroup
) -> Generator[SpsStationComponentManager, None, None]:
    """
    Yield a component manager with connections to mocks established.

    :param station_component_manager: the SPS station component manager
        under test
    :param callbacks: dictionary of driver callbacks.

    :yields: the component manager
    """
    station_component_manager.start_communicating()
    callbacks["communication_status"].assert_call(CommunicationStatus.NOT_ESTABLISHED)
    callbacks["communication_status"].assert_call(CommunicationStatus.ESTABLISHED)

    yield station_component_manager


def test_tile_caches_only_invalidated_on_losing_communication(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test that a tile's caches are only invalidated when it drops out of ESTABLISHED.

    Before first connection the caches are already invalid, so reporting
    NOT_ESTABLISHED/DISABLED for a tile we have never talked to must not
    re-fire the aggregate attributes. Once established, losing
    communication must invalidate exactly once.

    :param station_component_manager: the SPS station component manager
        under test
    """
    tile_fqdn, tile_proxy = next(iter(station_component_manager._tile_proxies.items()))
    state_changed = station_component_manager._device_communication_state_changed

    with unittest.mock.patch.object(
        station_component_manager,
        "_invalidate_tile_caches",
        wraps=station_component_manager._invalidate_tile_caches,
    ) as invalidate:
        state_changed(tile_fqdn, CommunicationStatus.NOT_ESTABLISHED)
        state_changed(tile_fqdn, CommunicationStatus.DISABLED)
        invalidate.assert_not_called()

        state_changed(tile_fqdn, CommunicationStatus.ESTABLISHED)
        state_changed(tile_fqdn, CommunicationStatus.NOT_ESTABLISHED)
        invalidate.assert_called_once_with(tile_proxy._logical_tile_id)

        state_changed(tile_fqdn, CommunicationStatus.DISABLED)
        invalidate.assert_called_once()


def _mark_tiles_established(
    station_component_manager: SpsStationComponentManager, num_tiles: int
) -> None:
    """
    Mark every tile as communication established, without connecting.

    Events from a tile the station is not communicating with are dropped,
    so tests that push events directly must first mark the tiles as
    established.

    :param station_component_manager: the SPS station component manager
    :param num_tiles: the number of tiles to mark.
    """
    for tile_id in range(num_tiles):
        station_component_manager._tile_communication_state_changed(
            tile_id, CommunicationStatus.ESTABLISHED
        )


def test_tile_invalidation_ordered_after_queued_events(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test that losing a tile invalidates its caches after its queued events.

    Tile attribute events are delivered through the event serialiser, so
    when communication is lost, events from before the unsubscribe may
    still be queued. They must not repopulate the caches after the
    invalidation.

    :param station_component_manager: the SPS station component manager
        under test
    """
    tile_fqdn, tile_proxy = next(iter(station_component_manager._tile_proxies.items()))
    tile_id = tile_proxy._logical_tile_id
    serialiser = EventSerialiser()
    station_component_manager._event_serialiser = serialiser

    station_component_manager._device_communication_state_changed(
        tile_fqdn, CommunicationStatus.ESTABLISHED
    )
    serialiser._event_queue.join()

    # Hold the serialiser so the stale event is still queued when we
    # lose communication.
    release = threading.Event()
    serialiser.queue_event(
        tile_fqdn,
        "block",
        None,
        tango.AttrQuality.ATTR_VALID,
        callback=lambda *_: release.wait(timeout=5),
    )
    serialiser.queue_event(
        tile_fqdn,
        "temperatures_board",
        42.0,
        tango.AttrQuality.ATTR_VALID,
        callback=tile_proxy._on_attribute_change,
    )
    station_component_manager._device_communication_state_changed(
        tile_fqdn, CommunicationStatus.NOT_ESTABLISHED
    )
    release.set()
    serialiser._event_queue.join()

    assert np.isnan(station_component_manager._board_temperatures[tile_id])


def test_tile_events_dropped_when_not_established(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test that events from a tile we are not communicating with are dropped.

    :param station_component_manager: the SPS station component manager
        under test
    """
    station_component_manager._on_tile_attribute_change(
        0, "temperatures_board", 42.0, tango.AttrQuality.ATTR_VALID
    )
    assert np.isnan(station_component_manager._board_temperatures[0])

    _mark_tiles_established(station_component_manager, 1)
    station_component_manager._on_tile_attribute_change(
        0, "temperatures_board", 42.0, tango.AttrQuality.ATTR_VALID
    )
    assert station_component_manager._board_temperatures[0] == 42.0


def test_static_delays_fanout_to_correct_tile(
    communicating_station_component_manager: SpsStationComponentManager,
    mock_tiles: list[MccsDeviceProxy],
    num_tiles: int,
) -> None:
    """
    Test that static_delays sends each tile's slice to the correct tile.

    Unlike preadu_levels, static_delays slices its input by each tile's own
    ``logicalTileId``, not by registration order. We reassign
    ``logicalTileId`` to a non-identity permutation of the default mapping
    so that the two orderings disagree -- this is what proves the setter is
    actually keying off ``logicalTileId``, rather than coincidentally
    passing because both orderings happen to match by default.

    :param communicating_station_component_manager: the SPS station component manager
        under test
    :param mock_tiles: mock tile proxies, one per tile in the harness.
    :param num_tiles: number of tiles in the test.
    """
    assert num_tiles == 4  # test assumes 4 tiles, to define the permutation below.
    logical_id_by_index = [3, 1, 2, 0]
    for i, logical_id in enumerate(logical_id_by_index):
        mock_tiles[i].logicalTileId = logical_id

    expected_delays_by_logical_id = {
        logical_id: [10.0 + logical_id] * ADC_CHANNELS
        for logical_id in range(num_tiles)
    }
    communicating_station_component_manager.static_delays = [
        delay
        for logical_id in range(num_tiles)
        for delay in expected_delays_by_logical_id[logical_id]
    ]

    for i, logical_id in enumerate(logical_id_by_index):
        assert (
            list(mock_tiles[i].staticTimeDelays)
            == expected_delays_by_logical_id[logical_id]
        )


def test_static_delays_reports_tile_write_failure(
    communicating_station_component_manager: SpsStationComponentManager,
    mock_tiles: list[MccsDeviceProxy],
    num_tiles: int,
) -> None:
    """
    Test that a tile write failure is reported via tango.DevFailed.

    When one tile in the group fails to write staticTimeDelays,
    ``_group_write_attribute`` must raise ``tango.DevFailed`` carrying
    that tile's own failure reason through to the caller -- not a
    generic or empty error -- while the other tiles' writes still go
    through.

    The failure is injected at the tile group itself (rather than by
    patching the mock tile device proxy), since the group is what
    ``_group_write_attribute`` actually talks to.

    :param communicating_station_component_manager: the SPS station component manager
        under test
    :param mock_tiles: mock tile proxies, one per tile in the harness.
    :param num_tiles: number of tiles in the test.
    """
    failing_index = 0
    failure_reason = "SimulatedStaticTimeDelaysFailure"
    expected_delays = [10.0] * ADC_CHANNELS

    tile_group = communicating_station_component_manager._tile_group
    real_write_attribute = tile_group.write_attribute

    def _write_attribute_with_one_failure(
        attr_name: str, value: Any, **kwargs: Any
    ) -> list[Any]:
        replies = real_write_attribute(attr_name, value, **kwargs)
        if attr_name == "staticTimeDelays":
            replies[failing_index] = _FakeGroupReply(
                replies[failing_index].dev_name(),
                attr_name,
                exception=tango.DevFailed(failure_reason),
            )
        return replies

    with (
        unittest.mock.patch.object(
            tile_group,
            "write_attribute",
            side_effect=_write_attribute_with_one_failure,
        ),
        pytest.raises(tango.DevFailed) as exc_info,
    ):
        communicating_station_component_manager.static_delays = (
            expected_delays * num_tiles
        )

    error_stack = exc_info.value.args
    assert len(error_stack) == 1
    assert failure_reason in error_stack[0].reason
    assert error_stack[0].origin == "staticTimeDelays"

    for i in range(num_tiles):
        if i == failing_index:
            continue
        assert list(mock_tiles[i].staticTimeDelays) == expected_delays


def test_preadu_levels_not_stored_on_tile_write_failure(
    communicating_station_component_manager: SpsStationComponentManager,
    num_tiles: int,
) -> None:
    """
    Test that preADU levels are only remembered once the write succeeds.

    Levels the hardware rejected must not be stored in
    ``_desired_preadu_levels``, otherwise every subsequent Initialise
    would re-apply (and re-fail on) them.

    :param communicating_station_component_manager: the SPS station component manager
        under test
    :param num_tiles: number of tiles in the test.
    """
    good_levels = [8.0] * ADC_CHANNELS * num_tiles
    bad_levels = [33.5] * ADC_CHANNELS * num_tiles

    communicating_station_component_manager.preadu_levels = good_levels
    assert communicating_station_component_manager._desired_preadu_levels == (
        good_levels
    )

    tile_group = communicating_station_component_manager._tile_group
    real_write_attribute = tile_group.write_attribute

    def _write_attribute_with_one_failure(
        attr_name: str, value: Any, **kwargs: Any
    ) -> list[Any]:
        replies = real_write_attribute(attr_name, value, **kwargs)
        if attr_name == "preaduLevels":
            replies[0] = _FakeGroupReply(
                replies[0].dev_name(),
                attr_name,
                exception=tango.DevFailed("HardwareVerificationError"),
            )
        return replies

    with (
        unittest.mock.patch.object(
            tile_group,
            "write_attribute",
            side_effect=_write_attribute_with_one_failure,
        ),
        pytest.raises(tango.DevFailed),
    ):
        communicating_station_component_manager.preadu_levels = bad_levels

    assert communicating_station_component_manager._desired_preadu_levels == (
        good_levels
    )


def test_port_to_antenna_order(
    communicating_station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test that `port_to_antenna_order` properly re-orders data.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    """
    antenna_mapping = communicating_station_component_manager._antenna_mapping
    assert antenna_mapping != {}

    tpm_x_mapping = np.zeros((16, 16))
    for antenna, antenna_info in antenna_mapping.items():
        tpm = int(antenna_info["tpm"])
        x_port = antenna_info["tpm_x_channel"]
        # Create a simple dataset where map[tpm][port] = antenna_number
        # so that it's obvious if we've re-ordered it correctly or not.
        tpm_x_mapping[tpm][x_port // 2] = antenna

    reshaped_x_tpm_map = tpm_x_mapping.reshape((256, 1))

    antenna_ordered_map = (
        communicating_station_component_manager._port_to_antenna_order(
            antenna_mapping, reshaped_x_tpm_map
        )
    )
    for i, antenna in enumerate(antenna_ordered_map, 1):  # Antenna number is 1-based.
        # Assert we're in antenna order
        assert i == int(antenna)


def test_find_by_key(
    station_component_manager: SpsStationComponentManager, generic_nested_dict: dict
) -> None:
    """
    Check that the _find_by_key method is able to traverse a generic nested dictionary.

    :param station_component_manager: the SPS station component manager
        under test
    :param generic_nested_dict: generic nested dict for use in the test.
    """
    result = station_component_manager._find_by_key(generic_nested_dict, "key3")
    assert result == [6, 7, 8, 9, 10]

    result = station_component_manager._find_by_key(generic_nested_dict, "key5")
    assert result == "some string"

    result = station_component_manager._find_by_key(generic_nested_dict, "key2")
    assert result == {"key3": [1, 2, 3, 4, 5]}

    result = station_component_manager._find_by_key(generic_nested_dict, "key4")
    assert result == {"key5": "some string", "key6": ["string1", "string2"]}


def test_read_lmc_integrated_mode_returns_40g_when_load_balancer_disabled(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test reading 40G integrated mode from bandpass DAQ attribute.

    :param station_component_manager: the SPS station component manager under test.
    """
    station_component_manager._bandpass_daq_proxy = SimpleNamespace(
        _proxy=SimpleNamespace(bandpassLoadBalancerEnabled=False)
    )  # type: ignore[assignment]

    assert (
        station_component_manager._read_lmc_integrated_mode_from_bandpass_daq(
            log_context="test"
        )
        == "40G"
    )


def test_read_lmc_integrated_mode_returns_none_when_attribute_missing(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test fallback when bandpass DAQ does not expose the feature attribute.

    :param station_component_manager: the SPS station component manager under test.
    """
    station_component_manager._bandpass_daq_proxy = SimpleNamespace(
        _proxy=object()  # type: ignore[assignment]
    )

    assert (
        station_component_manager._read_lmc_integrated_mode_from_bandpass_daq(
            log_context="test"
        )
        is None
    )


def test_read_lmc_integrated_mode_retries_proxy_not_ready_then_returns_none(
    station_component_manager: SpsStationComponentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test retry/fallback path when bandpass DAQ proxy is unavailable.

    :param station_component_manager: the SPS station component manager under test.
    :param monkeypatch: pytest monkeypatch fixture.
    """
    logger = unittest.mock.Mock()
    station_component_manager.logger = logger
    station_component_manager._bandpass_daq_proxy = None

    monkeypatch.setattr(station_cm, "_LMC_INTEGRATED_MODE_RETRY_ATTEMPTS", 3)
    monkeypatch.setattr(station_cm, "_LMC_INTEGRATED_MODE_RETRY_DELAY", 0.0)

    assert (
        station_component_manager._read_lmc_integrated_mode_from_bandpass_daq(
            log_context="test"
        )
        is None
    )

    assert logger.info.call_count == 3
    logger.warning.assert_called_once()


def test_get_calibration_daq_prefers_calibration_when_available(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test that the Calibration DAQ is preferred when we hold a proxy for it.

    :param station_component_manager: the SPS station component manager under test.
    """
    station_component_manager._lmc_daq_proxy = SimpleNamespace(
        _proxy=unittest.mock.Mock()  # type: ignore[assignment]
    )
    station_component_manager._lmc_daq_trl = "low-mccs/daqreceiver/lmc"
    station_component_manager._calibration_daq_proxy = SimpleNamespace(
        _proxy=unittest.mock.Mock()  # type: ignore[assignment]
    )
    station_component_manager._calibration_daq_trl = "low-mccs/daqreceiver/calibration"

    proxy, trl = station_component_manager._get_calibration_daq()

    assert proxy is station_component_manager._calibration_daq_proxy
    assert trl == "low-mccs/daqreceiver/calibration"


def test_get_calibration_daq_falls_back_when_calibration_daq_not_configured(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test fallback to the LMC DAQ when no Calibration DAQ TRL is configured.

    :param station_component_manager: the SPS station component manager under test.
    """
    station_component_manager._lmc_daq_proxy = SimpleNamespace(
        _proxy=unittest.mock.Mock()  # type: ignore[assignment]
    )
    station_component_manager._lmc_daq_trl = "low-mccs/daqreceiver/lmc"
    station_component_manager._calibration_daq_proxy = None
    station_component_manager._calibration_daq_trl = ""

    proxy, trl = station_component_manager._get_calibration_daq()

    assert proxy is station_component_manager._lmc_daq_proxy
    assert trl == "low-mccs/daqreceiver/lmc"


def test_get_calibration_daq_falls_back_when_calibration_daq_proxy_not_held(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test fallback to LMC DAQ when we don't hold a Calibration DAQ proxy.

    A Calibration DAQ TRL may be configured (device property set) without a
    proxy having been created for it yet.

    :param station_component_manager: the SPS station component manager under test.
    """
    station_component_manager._lmc_daq_proxy = SimpleNamespace(
        _proxy=unittest.mock.Mock()  # type: ignore[assignment]
    )
    station_component_manager._lmc_daq_trl = "low-mccs/daqreceiver/lmc"
    # type: ignore[assignment]
    station_component_manager._calibration_daq_proxy = SimpleNamespace(
        _proxy=None
    )  # type: ignore[assignment]
    station_component_manager._calibration_daq_trl = ""

    proxy, trl = station_component_manager._get_calibration_daq()

    assert proxy is station_component_manager._lmc_daq_proxy
    assert trl == "low-mccs/daqreceiver/lmc"


def test_get_calibration_daq_returns_none_when_neither_configured(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test that neither DAQ configured returns a None proxy and empty TRL.

    :param station_component_manager: the SPS station component manager under test.
    """
    station_component_manager._lmc_daq_proxy = None
    station_component_manager._lmc_daq_trl = ""
    station_component_manager._calibration_daq_proxy = None
    station_component_manager._calibration_daq_trl = ""

    proxy, trl = station_component_manager._get_calibration_daq()

    assert proxy is None
    assert trl == ""


def _daq_with_directory(directory: str) -> SimpleNamespace:
    """
    Return a stand-in DAQ proxy whose configuration has the given directory.

    :param directory: the directory that the DAQ reports.

    :return: the stand-in DAQ proxy.
    """
    tango_proxy = unittest.mock.Mock()
    tango_proxy.getconfiguration.return_value = json.dumps({"directory": directory})
    return SimpleNamespace(_proxy=tango_proxy)


def test_calibration_daq_path_reads_calibration_daq_not_lmc_daq(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test that the path comes from the Calibration DAQ when there is one.

    Calibration never starts the LMC DAQ in this case, so the LMC DAQ keeps
    its default directory "." and must not be the source of the path.

    :param station_component_manager: the SPS station component manager under test.
    """
    adr55_path = "/product/eb-t0001-20261203-00001/ska-low-mccs/1234/correlator_data"
    station_component_manager._lmc_daq_proxy = _daq_with_directory(
        "."
    )  # type: ignore[assignment]
    station_component_manager._lmc_daq_trl = "low-mccs/daqreceiver/lmc"
    station_component_manager._calibration_daq_proxy = _daq_with_directory(
        adr55_path
    )  # type: ignore[assignment]
    station_component_manager._calibration_daq_trl = "low-mccs/daqreceiver/calibration"

    assert station_component_manager.calibration_daq_path() == adr55_path


def test_calibration_daq_path_falls_back_to_lmc_daq(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test that the path comes from the LMC DAQ when there is no Calibration DAQ.

    :param station_component_manager: the SPS station component manager under test.
    """
    adr55_path = "/product/eb-t0001-20261203-00001/ska-low-mccs/1234/correlator_data"
    station_component_manager._lmc_daq_proxy = _daq_with_directory(
        adr55_path
    )  # type: ignore[assignment]
    station_component_manager._lmc_daq_trl = "low-mccs/daqreceiver/lmc"
    station_component_manager._calibration_daq_proxy = None
    station_component_manager._calibration_daq_trl = ""

    assert station_component_manager.calibration_daq_path() == adr55_path


def test_calibration_daq_path_is_empty_when_no_daq(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test that the path is empty when neither DAQ is available.

    :param station_component_manager: the SPS station component manager under test.
    """
    station_component_manager._lmc_daq_proxy = None
    station_component_manager._lmc_daq_trl = ""
    station_component_manager._calibration_daq_proxy = None
    station_component_manager._calibration_daq_trl = ""

    assert station_component_manager.calibration_daq_path() == ""


def test_daq_data_received_ignored_from_non_active_daq(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test that a correlator result from the non-active DAQ is ignored.

    LMC and Calibration DAQ proxies can both be configured and both live
    at once, but only the DAQ actually selected for the current
    calibration run should feed the calibration queue -- a stray result
    from the other DAQ must not be mistaken for the one being waited on.

    :param station_component_manager: the SPS station component manager under test.
    """
    lmc_trl = "low-mccs/daqreceiver/lmc"
    calibration_trl = "low-mccs/daqreceiver/calibration"
    station_component_manager._active_calibration_daq_trl = calibration_trl
    station_component_manager.acquiring_data_for_calibration.set()

    payload = json.dumps({"file_name": "correlation_burst_0_20240101_1.hdf5"})

    station_component_manager._lmc_daq_state_changed(
        lmc_trl, dataReceivedResult=("correlator", payload)
    )
    assert station_component_manager.calibration_data_received_queue.empty()

    station_component_manager._calibration_daq_state_changed(
        calibration_trl, dataReceivedResult=("correlator", payload)
    )
    assert (
        station_component_manager.calibration_data_received_queue.get_nowait()
        == "correlation_burst_0_20240101_1.hdf5"
    )


def test_route_data_sends_channelised_data_to_calibration_daq_when_available(
    station_component_manager: SpsStationComponentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test that ``_route_data`` sends only channelised data to the Calibration DAQ.

    Every other data type still goes to the LMC DAQ -- the Calibration DAQ
    (when available) only overrides the destination for the channelised
    data type, via a second ``set_lmc_download`` call.

    :param station_component_manager: the SPS station component manager under test.
    :param monkeypatch: pytest monkeypatch fixture.
    """
    station_component_manager._lmc_daq_proxy = SimpleNamespace(
        _proxy=unittest.mock.Mock(  # type: ignore[assignment]
            DaqStatus=unittest.mock.Mock(
                return_value=json.dumps(
                    {"Receiver IP": ["10.0.0.1"], "Receiver Ports": [1234]}
                )
            )
        )
    )
    station_component_manager._calibration_daq_proxy = SimpleNamespace(
        _proxy=unittest.mock.Mock(  # type: ignore[assignment]
            DaqStatus=unittest.mock.Mock(
                return_value=json.dumps(
                    {"Receiver IP": ["10.0.0.2"], "Receiver Ports": [5678]}
                )
            )
        )
    )
    station_component_manager._bandpass_daq_proxy = None
    station_component_manager._lmc_integrated_mode_locked = True
    station_component_manager._start_bandpasses_in_initialise = False

    set_lmc_download = unittest.mock.Mock(return_value=([ResultCode.OK], [""]))
    monkeypatch.setattr(station_component_manager, "set_lmc_download", set_lmc_download)
    monkeypatch.setattr(
        station_component_manager,
        "set_lmc_integrated_download",
        unittest.mock.Mock(return_value=([ResultCode.OK], [""])),
    )

    result_code, _ = station_component_manager._route_data()

    assert result_code == ResultCode.OK
    assert station_component_manager._lmc_ip == "10.0.0.1"
    assert station_component_manager._lmc_port == 1234
    assert station_component_manager._calibration_ip == "10.0.0.2"
    assert station_component_manager._calibration_port == 5678

    assert set_lmc_download.call_count == 2
    default_call, channelised_call = set_lmc_download.call_args_list

    assert default_call.kwargs.get("data_type") is None
    assert default_call.kwargs["dst_ip"] == "10.0.0.1"
    assert default_call.kwargs["dst_port"] == 1234

    assert channelised_call.kwargs["data_type"] == "channelised"
    assert channelised_call.kwargs["dst_ip"] == "10.0.0.2"
    assert channelised_call.kwargs["dst_port"] == 5678


def test_route_data_sends_only_default_data_to_lmc_daq_when_calibration_daq_unavailable(
    station_component_manager: SpsStationComponentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test that ``_route_data`` sends everything to the LMC DAQ with no Calibration DAQ.

    With no Calibration DAQ configured, there is no separate override for
    channelised data, so only the single default-destination
    ``set_lmc_download`` call (covering all data types) is made.

    :param station_component_manager: the SPS station component manager under test.
    :param monkeypatch: pytest monkeypatch fixture.
    """
    station_component_manager._lmc_daq_proxy = SimpleNamespace(
        _proxy=unittest.mock.Mock(  # type: ignore[assignment]
            DaqStatus=unittest.mock.Mock(
                return_value=json.dumps(
                    {"Receiver IP": ["10.0.0.1"], "Receiver Ports": [1234]}
                )
            )
        )
    )
    station_component_manager._calibration_daq_proxy = None
    station_component_manager._bandpass_daq_proxy = None
    station_component_manager._lmc_integrated_mode_locked = True
    station_component_manager._start_bandpasses_in_initialise = False

    set_lmc_download = unittest.mock.Mock(return_value=([ResultCode.OK], [""]))
    monkeypatch.setattr(station_component_manager, "set_lmc_download", set_lmc_download)
    monkeypatch.setattr(
        station_component_manager,
        "set_lmc_integrated_download",
        unittest.mock.Mock(return_value=([ResultCode.OK], [""])),
    )

    result_code, _ = station_component_manager._route_data()

    assert result_code == ResultCode.OK
    assert station_component_manager._lmc_ip == "10.0.0.1"
    assert station_component_manager._lmc_port == 1234

    set_lmc_download.assert_called_once()
    assert set_lmc_download.call_args.kwargs.get("data_type") is None
    assert set_lmc_download.call_args.kwargs["dst_ip"] == "10.0.0.1"
    assert set_lmc_download.call_args.kwargs["dst_port"] == 1234


def test_start_stop_daq_target_active_calibration_daq(
    station_component_manager: SpsStationComponentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test that ``_start_daq``/``_stop_daq`` target the DAQ pinned for calibration.

    :param station_component_manager: the SPS station component manager under test.
    :param monkeypatch: pytest monkeypatch fixture.
    """
    station_component_manager._active_calibration_daq_trl = (
        "low-mccs/daqreceiver/calibration"
    )

    mock_command_proxy = unittest.mock.Mock(return_value=(ResultCode.OK, "ok"))
    mock_command_proxy_cls = unittest.mock.Mock(return_value=mock_command_proxy)
    monkeypatch.setattr(station_cm, "MccsCommandProxy", mock_command_proxy_cls)

    station_component_manager._start_daq("CORRELATOR_DATA")

    trls_used = [call.args[0] for call in mock_command_proxy_cls.call_args_list]
    assert trls_used == [
        "low-mccs/daqreceiver/calibration",  # _stop_daq() called from _start_daq
        "low-mccs/daqreceiver/calibration",  # then Start
    ]

    mock_command_proxy_cls.reset_mock()
    station_component_manager._stop_daq()
    mock_command_proxy_cls.assert_called_once_with(
        "low-mccs/daqreceiver/calibration", "Stop", station_component_manager.logger
    )


def test_start_stop_daq_ignore_daq_availability_changes_after_configure(
    station_component_manager: SpsStationComponentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test that ``_start_daq``/``_stop_daq`` stay on the DAQ chosen at configure time.

    If the Calibration DAQ becomes unavailable mid-acquisition, the DAQ that
    was configured and routed to must still be the one started and stopped.

    :param station_component_manager: the SPS station component manager under test.
    :param monkeypatch: pytest monkeypatch fixture.
    """
    station_component_manager._lmc_daq_trl = "low-mccs/daqreceiver/lmc"
    station_component_manager._lmc_daq_proxy = SimpleNamespace(
        _proxy=unittest.mock.Mock()  # type: ignore[assignment]
    )
    station_component_manager._calibration_daq_trl = ""
    station_component_manager._calibration_daq_proxy = None
    station_component_manager._active_calibration_daq_trl = (
        "low-mccs/daqreceiver/calibration"
    )

    mock_command_proxy = unittest.mock.Mock(return_value=(ResultCode.OK, "ok"))
    mock_command_proxy_cls = unittest.mock.Mock(return_value=mock_command_proxy)
    monkeypatch.setattr(station_cm, "MccsCommandProxy", mock_command_proxy_cls)

    station_component_manager._stop_daq()

    mock_command_proxy_cls.assert_called_once_with(
        "low-mccs/daqreceiver/calibration", "Stop", station_component_manager.logger
    )


def test_acquire_data_for_calibration_does_not_stop_daq_it_never_configured(
    communicating_station_component_manager: SpsStationComponentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test that a rejected acquisition doesn't send Stop to any DAQ.

    Teardown must only stop a DAQ that this acquisition selected. Rejecting
    before ``configure_station_for_calibration`` has run leaves nothing to stop,
    and must not stop e.g. the LMC DAQ while it is in use for something else.

    :param communicating_station_component_manager: the SPS station component
        manager under test.
    :param monkeypatch: pytest monkeypatch fixture.
    """
    station_component_manager = communicating_station_component_manager
    station_component_manager._lmc_daq_trl = "low-mccs/daqreceiver/lmc"
    station_component_manager._lmc_daq_proxy = SimpleNamespace(
        _proxy=unittest.mock.Mock()  # type: ignore[assignment]
    )
    station_component_manager._calibration_daq_trl = ""
    station_component_manager._calibration_daq_proxy = None
    monkeypatch.setattr(
        station_component_manager,
        "tile_programming_state",
        unittest.mock.Mock(return_value=[TpmStatus.UNPROGRAMMED.pretty_name()]),
    )

    mock_command_proxy_cls = unittest.mock.Mock()
    monkeypatch.setattr(station_cm, "MccsCommandProxy", mock_command_proxy_cls)
    task_callback = unittest.mock.Mock()

    station_component_manager.acquire_data_for_calibration(
        first_channel=1, last_channel=2, task_callback=task_callback
    )

    task_callback.assert_called_once()
    assert task_callback.call_args.kwargs["status"] == TaskStatus.REJECTED
    mock_command_proxy_cls.assert_not_called()


def test_configure_station_for_calibration_uses_calibration_daq_when_available(
    communicating_station_component_manager: SpsStationComponentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test that ``configure_station_for_calibration`` prefers the Calibration DAQ.

    :param communicating_station_component_manager: the SPS station component
        manager under test.
    :param monkeypatch: pytest monkeypatch fixture.
    """
    station_component_manager = communicating_station_component_manager
    station_component_manager._lmc_daq_trl = "low-mccs/daqreceiver/lmc"
    station_component_manager._lmc_daq_proxy = SimpleNamespace(
        _proxy=unittest.mock.Mock(),  # type: ignore[assignment]
        receiverIP="10.0.0.1",
        receiverPorts=[1234],
    )
    station_component_manager._calibration_daq_trl = "low-mccs/daqreceiver/calibration"
    station_component_manager._calibration_daq_proxy = SimpleNamespace(
        _proxy=unittest.mock.Mock(),  # type: ignore[assignment]
        receiverIP="10.0.0.2",
        receiverPorts=[5678],
    )

    mock_command_proxy = unittest.mock.Mock(return_value=(ResultCode.OK, "ok"))
    mock_command_proxy_cls = unittest.mock.Mock(return_value=mock_command_proxy)
    monkeypatch.setattr(station_cm, "MccsCommandProxy", mock_command_proxy_cls)
    monkeypatch.setattr(station_component_manager, "_stop_daq", unittest.mock.Mock())
    set_lmc_download = unittest.mock.Mock(return_value=([ResultCode.OK], [""]))
    monkeypatch.setattr(station_component_manager, "set_lmc_download", set_lmc_download)

    result_code, _ = station_component_manager.configure_station_for_calibration()

    assert result_code == ResultCode.OK
    mock_command_proxy_cls.assert_called_once_with(
        "low-mccs/daqreceiver/calibration",
        "Configure",
        station_component_manager.logger,
    )
    assert set_lmc_download.call_args.kwargs["dst_ip"] == "10.0.0.2"
    assert set_lmc_download.call_args.kwargs["dst_port"] == 5678


def test_get_static_delays(
    communicating_station_component_manager: SpsStationComponentManager,
    tile_id: int,
) -> None:
    """
    Test getting static delays from dummy TelModel.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param tile_id: id of the tile which the component manager has been given.
    """
    # First we need an example mapping for our antennas, we have 4 tiles in tests,
    # but lets pretend we have a whole station
    channels = list(range(16))

    # Let's make sure we've got a random assignment of antennas to channels
    random.shuffle(channels)

    antenna_no = 1
    for tpm in range(16):
        for channel in channels:
            communicating_station_component_manager._antenna_mapping[antenna_no] = {
                "tpm": tpm,
                "tpm_y_channel": channel * 2,
                "tpm_x_channel": channel * 2 + 1,
                "delay": antenna_no // 2,
            }
            antenna_no += 1

    static_delays = communicating_station_component_manager._update_static_delays()
    number_of_tiles = communicating_station_component_manager._number_of_tiles
    expected_static_delays = [0 for _ in range(number_of_tiles * 2 * len(channels))]
    antenna_mapping = communicating_station_component_manager._antenna_mapping
    for antenna, antenna_config in antenna_mapping.items():
        if int(antenna_config["tpm"]) in range(
            number_of_tiles
        ):  # Check against 0-based logical IDs [0, 1, 2, 3]
            expected_static_delays[
                (antenna_config["tpm"] * 2 * len(channels))
                + antenna_config["tpm_y_channel"]
            ] = antenna_config["delay"]
            expected_static_delays[
                (antenna_config["tpm"] * 2 * len(channels))
                + antenna_config["tpm_x_channel"]
            ] = antenna_config["delay"]
    assert static_delays == expected_static_delays


def test_self_check(
    communicating_station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
) -> None:
    """
    Test running a self_check with example tests.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param callbacks: dictionary of driver callbacks.
    """
    communicating_station_component_manager.self_check(task_callback=callbacks["task"])

    callbacks["task"].assert_call(status=TaskStatus.IN_PROGRESS)

    # This should fail as we have set up one FAIL test and one ERROR test.
    callbacks["task"].assert_call(
        status=TaskStatus.FAILED,
        result=(ResultCode.FAILED, "Not all tests passed or skipped, check report."),
    )


@pytest.mark.parametrize(
    ("test_names", "expected_status", "expected_result"),
    [
        pytest.param(
            ["PassTest", "BadRequirementsTest"],
            TaskStatus.COMPLETED,
            (ResultCode.OK, "Tests completed OK."),
            id="some_skipped",
        ),
        pytest.param(
            ["BadRequirementsTest"],
            TaskStatus.FAILED,
            (
                ResultCode.FAILED,
                "No tests ran, test requirements not met, check logs.",
            ),
            id="all_skipped",
        ),
    ],
)
def test_self_check_with_skipped_tests(
    communicating_station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    test_names: list[str],
    expected_status: TaskStatus,
    expected_result: tuple[ResultCode, str],
) -> None:
    """
    Test that a self_check fails only when every test is skipped.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param callbacks: dictionary of driver callbacks.
    :param test_names: names of the example tests to run.
    :param expected_status: the task status expected at the end.
    :param expected_result: the task result expected at the end.
    """
    self_check_manager = communicating_station_component_manager.self_check_manager
    self_check_manager._tpm_test_names = test_names
    self_check_manager._tpm_tests = {
        test_name: self_check_manager._tpm_tests[test_name] for test_name in test_names
    }

    communicating_station_component_manager.self_check(task_callback=callbacks["task"])

    callbacks["task"].assert_call(status=TaskStatus.IN_PROGRESS)
    callbacks["task"].assert_call(status=expected_status, result=expected_result)


@pytest.mark.parametrize(
    ("test_name"),
    [
        pytest.param("PassTest"),
        pytest.param("FailTest"),
        pytest.param("ErrorTest"),
        pytest.param("BadRequirementsTest"),
    ],
)
def test_run_test(
    communicating_station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    test_name: str,
) -> None:
    """
    Test running a run_test with example tests.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param callbacks: dictionary of driver callbacks.
    :param test_name: name of test to run.
    """
    communicating_station_component_manager.run_test(
        task_callback=callbacks["task"], test_name=test_name, count=1
    )

    callbacks["task"].assert_call(status=TaskStatus.IN_PROGRESS)

    if test_name == "PassTest":
        callbacks["task"].assert_call(
            status=TaskStatus.COMPLETED,
            result=(ResultCode.OK, "Tests completed OK."),
        )
        return

    if test_name == "BadRequirementsTest":
        callbacks["task"].assert_call(
            status=TaskStatus.REJECTED,
            result=(ResultCode.REJECTED, "Tests requirements not met, check logs."),
        )
        return
    callbacks["task"].assert_call(
        status=TaskStatus.FAILED,
        result=(
            ResultCode.FAILED,
            "Not all tests passed, check report.",
        ),
    )


@pytest.mark.parametrize(
    [
        "command",
        "expected_station_result",
        "expected_tile_result",
    ],
    [
        pytest.param(
            "FailedCommand",
            ResultCode.FAILED,
            ResultCode.FAILED,
        ),
        pytest.param(
            "RejectedCommand",
            ResultCode.FAILED,
            ResultCode.REJECTED,
        ),
        pytest.param(
            "GoodCommand",
            ResultCode.OK,
            ResultCode.OK,
        ),
    ],
)
def test_async_commands(
    station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    command: str,
    expected_station_result: ResultCode,
    expected_tile_result: ResultCode,
) -> None:
    """
    Test the method to run commands async.

    :param station_component_manager: the SPS station component manager
        under test
    :param callbacks: dictionary of driver callbacks.
    :param command: command to call on the tiles.
    :param expected_station_result: expected result from station.
    :param expected_tile_result: expected result from tiles.
    """
    # Before we establish connection, we shouldn't attempt these on any tiles.
    result, message = station_component_manager._execute_async_on_tiles(command)

    assert result[0] == ResultCode.REJECTED
    assert message[0] is not None
    assert f"{command} wouldn't be called on any MccsTiles" in message[0]

    assert station_component_manager.communication_state == CommunicationStatus.DISABLED

    # takes the component out of DISABLED. Connects with subrack (NOT with TPM)
    station_component_manager.start_communicating()
    callbacks["communication_status"].assert_call(CommunicationStatus.NOT_ESTABLISHED)
    callbacks["communication_status"].assert_call(CommunicationStatus.ESTABLISHED)

    # Now we've established connection, we should be attempting.
    result, message = station_component_manager._execute_async_on_tiles(command)

    assert result[0] == expected_station_result
    assert message[0] is not None
    assert expected_tile_result.name in message[0]


def test_send_data_samples(
    communicating_station_component_manager: SpsStationComponentManager,
    mock_tiles: list[MccsDeviceProxy],
) -> None:
    """
    Test the method to run commands async.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param mock_tiles: mock tile proxies, one per tile in the harness.
    """
    mock_tiles[0].tileProgrammingState = "Synchronised"
    mock_tiles[0].pendingDataRequests = True
    [result], [msg] = communicating_station_component_manager.send_data_samples(
        json.dumps({"data_type": "raw"})
    )
    assert result == ResultCode.REJECTED

    [result], [msg] = communicating_station_component_manager.send_data_samples(
        json.dumps({"data_type": "raw"}), force=True
    )
    assert result == ResultCode.OK

    mock_tiles[0].pendingDataRequests = False
    [result], [msg] = communicating_station_component_manager.send_data_samples(
        json.dumps({"data_type": "raw"})
    )
    assert result == ResultCode.OK


def test_power_state_transitions(
    communicating_station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
) -> None:
    """
    Test SpsStation's state transitions.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param callbacks: dictionary of driver callbacks.
    """
    # Local alias to avoid reformatting every line below to fit the
    # longer fixture name within the line-length limit.
    station_component_manager = communicating_station_component_manager

    for subrack in station_component_manager._subrack_proxies.values():
        assert subrack._proxy is not None
        assert subrack._proxy.state() == tango.DevState.ON
        callbacks["component_state"].assert_call(
            device_name=subrack._name,
            health=HealthState.OK,
            health_details=Anything,
            lookahead=100,
        )
        # The STANDBY and OFF rules below need every subrack's power.
        callbacks["component_state"].assert_call(
            device_name=subrack._name,
            power=PowerState.ON,
            lookahead=100,
        )

    for tile in station_component_manager._tile_proxies.values():
        assert tile._proxy is not None
        assert tile._proxy.state() == tango.DevState.ON
        callbacks["component_state"].assert_call(
            device_name=tile._name,
            health=HealthState.OK,
            health_details=Anything,
            lookahead=100,
        )
        # Need to wait for this event to come through before we turn a tile OFF.
        callbacks["component_state"].assert_call(
            device_name=tile._name,
            power=PowerState.ON,
            lookahead=100,
        )
    callbacks["component_state"].assert_call(power=PowerState.ON, lookahead=120)
    assert station_component_manager._component_state["power"] == PowerState.ON

    tile_names = list(station_component_manager._tile_proxies.keys())
    subrack_names = list(station_component_manager._subrack_proxies.keys())
    # Start with all ON.
    # Any Tiles ON, Station should be ON
    station_component_manager._tile_state_changed(tile_names[0], power=PowerState.OFF)
    assert station_component_manager._component_state["power"] == PowerState.ON
    station_component_manager._tile_state_changed(tile_names[1], power=PowerState.OFF)
    assert station_component_manager._component_state["power"] == PowerState.ON
    station_component_manager._tile_state_changed(tile_names[2], power=PowerState.OFF)
    assert station_component_manager._component_state["power"] == PowerState.ON

    # Any Subrack ON, all Tiles OFF/NO_SUPP, Station should be STANDBY
    station_component_manager._tile_state_changed(
        tile_names[3], power=PowerState.NO_SUPPLY
    )
    assert station_component_manager._component_state["power"] == PowerState.STANDBY
    station_component_manager._subrack_state_changed(
        subrack_names[0], power=PowerState.OFF
    )
    assert station_component_manager._component_state["power"] == PowerState.STANDBY
    # All Subracks OFF, all Tiles OFF, Station should be OFF
    station_component_manager._subrack_state_changed(
        subrack_names[1], power=PowerState.NO_SUPPLY
    )
    assert station_component_manager._component_state["power"] == PowerState.OFF
    for subrack_name in subrack_names:
        station_component_manager._subrack_state_changed(
            subrack_name, power=PowerState.ON
        )
    # Subracks now ON, Station should be STANDBY again.
    assert station_component_manager._component_state["power"] == PowerState.STANDBY
    # All Tiles NO_SUPPLY, Subrack ON, Station should be STANDBY
    for tile_name in tile_names:
        station_component_manager._tile_state_changed(
            tile_name, power=PowerState.NO_SUPPLY
        )
    assert station_component_manager._component_state["power"] == PowerState.STANDBY
    # Turn a random Tile back ON, Station should be ON
    tile_num = random.randint(0, 3)
    station_component_manager._tile_state_changed(
        tile_names[tile_num], power=PowerState.ON
    )
    assert station_component_manager._component_state["power"] == PowerState.ON
    # Set all subracks and tiles to NO_SUPP, Station should be NO_SUPP
    for subrack_name in subrack_names:
        station_component_manager._subrack_state_changed(
            subrack_name, power=PowerState.NO_SUPPLY
        )
    for tile_name in tile_names:
        station_component_manager._tile_state_changed(
            tile_name, power=PowerState.NO_SUPPLY
        )
    assert station_component_manager._component_state["power"] == PowerState.NO_SUPPLY

    # Any subrack UNKNOWN AND no subrack ON, Station = UNKNOWN
    station_component_manager._subrack_state_changed(
        subrack_names[0], power=PowerState.UNKNOWN
    )
    assert station_component_manager._component_state["power"] == PowerState.UNKNOWN
    # Any tile UNKNOWN AND no tile ON, Station = UNKNOWN
    station_component_manager._subrack_state_changed(
        subrack_names[0], power=PowerState.NO_SUPPLY
    )
    station_component_manager._tile_state_changed(
        tile_names[0], power=PowerState.UNKNOWN
    )
    assert station_component_manager._component_state["power"] == PowerState.UNKNOWN


def _patch_subrack_on_commands(
    monkeypatch: pytest.MonkeyPatch,
    result: tuple[ResultCode, str],
) -> tuple[unittest.mock.Mock, unittest.mock.Mock]:
    """
    Patch MccsCommandProxy/MccsCompositeCommandProxy used by _turn_on_subracks.

    :param monkeypatch: pytest monkeypatch fixture.
    :param result: the (ResultCode, message) the composite command call
        should return by default. Callers may overwrite
        ``mock_composite.side_effect``/``return_value`` afterwards for
        more specific behaviour.

    :return: the mocked MccsCommandProxy class and the mocked
        MccsCompositeCommandProxy instance (so callers can make
        assertions or attach a side_effect).
    """
    mock_command_cls = unittest.mock.MagicMock(name="MccsCommandProxy")
    mock_composite = unittest.mock.MagicMock(name="MccsCompositeCommandProxy instance")
    mock_composite.__iadd__.return_value = mock_composite
    mock_composite.return_value = result
    mock_composite_cls = unittest.mock.MagicMock(
        name="MccsCompositeCommandProxy", return_value=mock_composite
    )
    monkeypatch.setattr(station_cm, "MccsCommandProxy", mock_command_cls)
    monkeypatch.setattr(station_cm, "MccsCompositeCommandProxy", mock_composite_cls)
    return mock_command_cls, mock_composite


def test_turn_on_subracks_only_commands_subracks_not_already_on(
    communicating_station_component_manager: SpsStationComponentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test _turn_on_subracks only commands subracks that are not already ON.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param monkeypatch: pytest monkeypatch fixture.
    """
    station_component_manager = communicating_station_component_manager
    subrack_names = list(station_component_manager._subrack_proxies.keys())

    station_component_manager._subrack_state_changed(
        subrack_names[0], power=PowerState.ON
    )
    station_component_manager._subrack_state_changed(
        subrack_names[1], power=PowerState.OFF
    )

    def _bring_subrack_1_on(*args: Any, **kwargs: Any) -> tuple[ResultCode, str]:
        station_component_manager._subrack_state_changed(
            subrack_names[1], power=PowerState.ON
        )
        return (ResultCode.OK, "")

    mock_command_cls, mock_composite = _patch_subrack_on_commands(
        monkeypatch, (ResultCode.OK, "")
    )
    mock_composite.side_effect = _bring_subrack_1_on

    result_code, message = station_component_manager._turn_on_subracks()

    mock_command_cls.assert_called_once_with(
        subrack_names[1], "On", station_component_manager.logger
    )
    assert result_code == ResultCode.OK
    assert message == ""


def test_turn_on_subracks_skips_command_when_all_already_on(
    communicating_station_component_manager: SpsStationComponentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test _turn_on_subracks doesn't command anything when all are already ON.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param monkeypatch: pytest monkeypatch fixture.
    """
    station_component_manager = communicating_station_component_manager
    for fqdn in station_component_manager._subrack_proxies:
        station_component_manager._subrack_state_changed(fqdn, power=PowerState.ON)

    mock_command_cls, mock_composite_cls = (
        unittest.mock.MagicMock(name="MccsCommandProxy"),
        unittest.mock.MagicMock(name="MccsCompositeCommandProxy"),
    )
    monkeypatch.setattr(station_cm, "MccsCommandProxy", mock_command_cls)
    monkeypatch.setattr(station_cm, "MccsCompositeCommandProxy", mock_composite_cls)

    result_code, message = station_component_manager._turn_on_subracks()

    mock_command_cls.assert_not_called()
    mock_composite_cls.assert_not_called()
    assert result_code == ResultCode.OK


def test_turn_on_subracks_fails_fast_on_rejected_command(
    communicating_station_component_manager: SpsStationComponentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test _turn_on_subracks fails fast when a subrack's On() is rejected.

    Reproduces THORN-690: previously a fire-and-forget On() call meant a
    rejected/failed command (e.g. because a subrack is administratively
    OFFLINE) was silently dropped, and _turn_on_subracks would blindly poll
    for 180s waiting for a subrack that would never turn on. Now that the
    command's real result is listened to via MccsCommandProxy, a rejection
    must be reported immediately.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param monkeypatch: pytest monkeypatch fixture.
    """
    station_component_manager = communicating_station_component_manager
    for fqdn in station_component_manager._subrack_proxies:
        station_component_manager._subrack_state_changed(fqdn, power=PowerState.OFF)

    rejected_result = (
        ResultCode.FAILED,
        "LRC failed: Command On not allowed when the device is in DISABLE state",
    )
    _patch_subrack_on_commands(monkeypatch, rejected_result)

    result_code, message = station_component_manager._turn_on_subracks()

    assert result_code == ResultCode.FAILED
    assert "LRC failed" in message


def test_standby_fails_fast_when_subrack_command_rejected(
    communicating_station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test that Standby fails fast when a subrack's On() command is rejected.

    Reproduces THORN-690 end-to-end: with one subrack ON and one whose
    On() is rejected (e.g. because it is administratively OFFLINE),
    Standby() must fail promptly, instead of hanging for 180s waiting for
    a subrack that will never turn on.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param callbacks: dictionary of driver callbacks.
    :param monkeypatch: pytest monkeypatch fixture.
    """
    station_component_manager = communicating_station_component_manager
    subrack_names = list(station_component_manager._subrack_proxies.keys())
    station_component_manager._subrack_state_changed(
        subrack_names[0], power=PowerState.ON
    )
    station_component_manager._subrack_state_changed(
        subrack_names[1], power=PowerState.OFF
    )

    rejected_result = (
        ResultCode.FAILED,
        "LRC failed: Command On not allowed when the device is in DISABLE state",
    )
    _patch_subrack_on_commands(monkeypatch, rejected_result)

    station_component_manager.standby(task_callback=callbacks["task"])
    callbacks["task"].assert_call(status=TaskStatus.QUEUED)
    callbacks["task"].assert_call(status=TaskStatus.IN_PROGRESS)
    callbacks["task"].assert_call(
        status=TaskStatus.FAILED,
        result=(ResultCode.FAILED, unittest.mock.ANY),
        lookahead=5,
    )


def test_pps_delay_spread(
    station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    mock_tiles: list[MccsDeviceProxy],
    num_tiles: int,
) -> None:
    """
    Test the method to run commands async.

    :param station_component_manager: the SPS station component manager
        under test
    :param callbacks: dictionary of driver callbacks.
    :param mock_tiles: list of mock tile proxies that are synchronised.
    :param num_tiles: Number of tiles in the test.
    """
    assert station_component_manager.communication_state == CommunicationStatus.DISABLED
    assert station_component_manager._number_of_tiles >= 4  # Test assumes 4 tiles.

    for idx, tile in enumerate(mock_tiles):
        tile.timing_pps_delay = 12 + idx  # 12, 13, 14, 15 — distinct from tile indices
        tile.tileProgrammingState = "Unprogrammed"
    station_component_manager.start_communicating()
    callbacks["communication_status"].assert_call(CommunicationStatus.NOT_ESTABLISHED)
    callbacks["communication_status"].assert_call(CommunicationStatus.ESTABLISHED)

    # Wait for timing_pps_delay subscription callbacks to populate _pps_delays[0-n].
    total_slots = 16
    expected_delays = [12 + i for i in range(num_tiles)] + [0] * (
        total_slots - num_tiles
    )
    deadline = time.time() + 5.0
    while station_component_manager._pps_delays != expected_delays:
        assert time.time() < deadline, (
            f"Timed out waiting for timing_pps_delay callbacks: "
            f"{station_component_manager._pps_delays}"
        )
        time.sleep(0.01)
    callbacks["component_state"].assert_call(
        tileProgrammingState=[
            "Unprogrammed",
            "Unprogrammed",
            "Unprogrammed",
            "Unprogrammed",
        ],
        lookahead=100,
    )

    assert station_component_manager._pps_delays == expected_delays
    assert station_component_manager._pps_delay_spread == 0
    # Spread is computed only from Synchronised tiles; move all tiles there first.
    for tile_id in range(0, num_tiles):
        station_component_manager._on_tile_attribute_change(
            logical_tile_id=tile_id,
            attribute_name="tileProgrammingState",
            attribute_value="Synchronised",
            attribute_quality=tango.AttrQuality.ATTR_VALID,
        )

    # Seed all tiles to 0 to create a deterministic baseline.
    for tile_id in range(0, num_tiles):
        station_component_manager._on_tile_attribute_change(
            logical_tile_id=tile_id,
            attribute_name="timing_pps_delay",
            attribute_value=0,
            attribute_quality=tango.AttrQuality.ATTR_VALID,
        )
    assert station_component_manager._pps_delay_spread == 0

    # Change one tile and verify the spread is computed correctly (4 - 0 == 4).
    station_component_manager._on_tile_attribute_change(
        logical_tile_id=1,
        attribute_name="timing_pps_delay",
        attribute_value=4,
        attribute_quality=tango.AttrQuality.ATTR_VALID,
    )
    assert station_component_manager._pps_delay_spread == 4

    # Set all tiles to a delay of 4 for a delta of 0.
    for tile_id in range(0, num_tiles):
        station_component_manager._on_tile_attribute_change(
            logical_tile_id=tile_id,
            attribute_name="timing_pps_delay",
            attribute_value=4,
            attribute_quality=tango.AttrQuality.ATTR_VALID,
        )
    assert station_component_manager._pps_delay_spread == 0

    # Set 1 Tile to timing_pps_delay of 16 for a delta of 12.
    station_component_manager._on_tile_attribute_change(
        logical_tile_id=3,
        attribute_name="timing_pps_delay",
        attribute_value=16,
        attribute_quality=tango.AttrQuality.ATTR_VALID,
    )
    assert (
        station_component_manager._pps_delay_spread == 12
    ), station_component_manager._tile_programming_state


def test_beamformer_table(
    communicating_station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    mock_tiles: list[MccsDeviceProxy],
    tile_initial_beamformer_table: list[int],
    tile_initial_beamformer_regions: list[int],
) -> None:
    """
    Test the method to run commands async.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param callbacks: dictionary of driver callbacks.
    :param mock_tiles: mock tile proxies.
    :param tile_initial_beamformer_table: an initial beamformer table for a tile.
    :param tile_initial_beamformer_regions: an initial beamformer regions for a tile.
    """
    # Component manager stores these in np.ndarrays of dims (48, 7 or 8)
    # Should we be converting the tango atttribute to do the same?
    expected_initial_beamformer_regions = np.reshape(
        np.pad(
            tile_initial_beamformer_regions,
            (0, (48 * 8 - len(tile_initial_beamformer_regions))),
        ),
        (48, 8),
    )
    expected_initial_beamformer_table = np.reshape(
        np.pad(
            tile_initial_beamformer_table,
            (0, (48 * 7 - len(tile_initial_beamformer_table))),
        ),
        (48, 7),
    )

    # Component state callback is getting called by many many sources.
    callbacks["component_state"].assert_call(
        beamformerTable=tile_initial_beamformer_table,
        lookahead=100,
        consume_nonmatches=True,
    )
    callbacks["component_state"].assert_call(
        beamformerRegions=tile_initial_beamformer_regions,
        lookahead=10,
    )
    np.testing.assert_array_equal(
        communicating_station_component_manager._beamformer_regions,
        expected_initial_beamformer_regions,
    )
    np.testing.assert_array_equal(
        communicating_station_component_manager._beamformer_table,
        expected_initial_beamformer_table,
    )


@pytest.mark.parametrize(
    ("force_reprogramming", "expected_message"),
    [
        pytest.param(True, "Initialisation Complete", id="Initialise"),
        pytest.param(False, "Reinitialisation Complete", id="ReInitialise"),
    ],
)
def test_initialise_progress_callbacks(
    communicating_station_component_manager: SpsStationComponentManager,
    force_reprogramming: bool,
    expected_message: str,
) -> None:
    """
    Test that initialise runs each step and fires progress callbacks in order.

    Runs with and without reprogramming the tiles; ReInitialise uses the
    latter. The per-tile incremental progress inside ``_reinitialise_tiles``
    is covered by the dedicated test below.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param force_reprogramming: whether initialise reprograms the tiles.
    :param expected_message: the message initialise should complete with.
    """
    # Local alias to avoid reformatting every line below to fit the
    # longer fixture name within the line-length limit.
    station_component_manager = communicating_station_component_manager

    # All subracks and tiles must report ON for initialise to proceed.
    for fqdn in station_component_manager._subrack_power_states:
        station_component_manager._subrack_power_states[fqdn] = PowerState.ON
    for fqdn in station_component_manager._tile_power_states:
        station_component_manager._tile_power_states[fqdn] = PowerState.ON

    task_callback = unittest.mock.Mock()

    ok = (ResultCode.OK, "")
    with (
        unittest.mock.patch.object(
            station_component_manager, "_wait_for_wren", return_value=ok
        ) as mock_wait_for_wren,
        unittest.mock.patch.object(
            station_component_manager, "_set_tile_source_ips", return_value=ok
        ),
        unittest.mock.patch.object(
            station_component_manager, "_reinitialise_tiles", return_value=ok
        ) as mock_reinitialise_tiles,
        unittest.mock.patch.object(
            station_component_manager, "_initialise_tile_parameters", return_value=ok
        ),
        unittest.mock.patch.object(
            station_component_manager, "_wren_proxy", new=unittest.mock.Mock()
        ),
        unittest.mock.patch.object(
            station_component_manager, "_initialise_station", return_value=ok
        ) as mock_initialise_station,
        unittest.mock.patch.object(
            station_component_manager, "_wait_for_arp_table", return_value=ok
        ) as mock_wait_for_arp_table,
        unittest.mock.patch.object(
            station_component_manager, "_route_data", return_value=ok
        ) as mock_route_data,
        unittest.mock.patch.object(
            station_component_manager,
            "_check_station_synchronisation",
            return_value=ok,
        ) as mock_check_station_synchronisation,
        unittest.mock.patch.object(
            station_component_manager, "start_beamformer"
        ) as mock_start_beamformer,
    ):
        station_component_manager.initialise(
            force_reprogramming=force_reprogramming, task_callback=task_callback
        )

    assert [
        call.kwargs["progress"]
        for call in task_callback.call_args_list
        if "progress" in call.kwargs
    ] == [5, 10, 70, 75, 85, 90, 95]

    for step in [
        mock_wait_for_wren,
        mock_reinitialise_tiles,
        mock_initialise_station,
        mock_wait_for_arp_table,
        mock_route_data,
        mock_check_station_synchronisation,
        mock_start_beamformer,
    ]:
        step.assert_called_once()
    assert (
        mock_reinitialise_tiles.call_args.kwargs["force_reprogramming"]
        is force_reprogramming
    )

    task_callback.assert_called_with(
        status=TaskStatus.COMPLETED,
        result=(ResultCode.OK, expected_message),
    )


def test_reinitialise_tiles_fails_if_a_tile_command_fails(
    communicating_station_component_manager: SpsStationComponentManager,
    num_tiles: int,
) -> None:
    """
    Test that _reinitialise_tiles fails if a tile's ReInitialise command fails.

    The tile still reports Synchronised, as it would if it was synchronised
    before the command, so only the command result shows the failure.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param num_tiles: number of TPMs in the test.
    """
    station_component_manager = communicating_station_component_manager
    tile_trl, proxy = next(iter(station_component_manager._tile_proxies.items()))
    assert proxy._proxy is not None
    proxy._proxy.lrcFinished = (
        json.dumps(
            {
                "uid": "Mock information-only message",
                "status": "FAILED",
                "result": [ResultCode.FAILED, "Programming failed"],
            }
        ),
    )

    with (
        unittest.mock.patch(
            "ska_low_mccs_spshw.station.station_component_manager.time.sleep"
        ),
        unittest.mock.patch.object(
            station_component_manager,
            "tile_programming_state",
            return_value=["Synchronised"] * num_tiles,
        ),
    ):
        result_code, message = station_component_manager._reinitialise_tiles()

    assert result_code == ResultCode.FAILED
    assert f"{tile_trl} failed to initialise" in message
    assert "Programming failed" in message


def test_reinitialise_tiles_progress_callbacks(
    communicating_station_component_manager: SpsStationComponentManager,
    num_tiles: int,
) -> None:
    """
    Test that _reinitialise_tiles fires progress callbacks.

    Progress should be interpolated between progress_start and progress_end
    based on how many tiles have reached the desired state, and a callback
    should only fire when that count changes.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param num_tiles: number of TPMs in the test.
    """
    task_callback = unittest.mock.Mock()

    # The mock tile programming state function simulates tiles coming up one at a time.
    # call_count tracks how many tiles have reached "Synchronised" so far.
    call_count = 0

    def mock_tile_programming_state() -> list[str]:
        nonlocal call_count
        n_ready = min(call_count, num_tiles)
        call_count += 1
        return ["Synchronised"] * n_ready + ["Unknown"] * (num_tiles - n_ready)

    progress_start = 10
    progress_end = 70

    with (
        unittest.mock.patch(
            "ska_low_mccs_spshw.station.station_component_manager.time.sleep"
        ),
        unittest.mock.patch.object(
            communicating_station_component_manager,
            "tile_programming_state",
            mock_tile_programming_state,
        ),
    ):
        result_code, _ = communicating_station_component_manager._reinitialise_tiles(
            task_callback=task_callback,
            progress_start=progress_start,
            progress_end=progress_end,
        )

    assert result_code == ResultCode.OK

    progress_calls = [call.kwargs["progress"] for call in task_callback.call_args_list]

    expected_progress = [
        int(progress_start + (progress_end - progress_start) * i / num_tiles)
        for i in range(1, num_tiles + 1)
    ]
    assert progress_calls == expected_progress


def _expected_eep_pointing_delays(
    antenna_mapping: dict[int, dict[str, int]],
    tile_delays: dict[int, np.ndarray],
) -> np.ndarray:
    """
    Return the pointing delay readback that SpsStation should publish.

    :param antenna_mapping: the station's antenna mapping, keyed by EEP.
    :param tile_delays: the readback of each tile, by logical ID.

    :return: the readback in EEP antenna order. Unmapped antennas are NaN.
    """
    expected = np.full((48, 512), np.nan)
    for eep, mapping in antenna_mapping.items():
        if mapping["tpm"] not in tile_delays:
            continue
        channel = mapping["tpm_y_channel"] // 2
        tile = tile_delays[mapping["tpm"]]
        expected[:, 2 * eep - 2] = tile[:, 2 * channel]
        expected[:, 2 * eep - 1] = tile[:, 2 * channel + 1]
    return expected


def test_pointing_delays(
    communicating_station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    num_tiles: int,
    tile_initial_pointing_delays: np.ndarray,
) -> None:
    """
    Test we publish pointing delays in EEP antenna order.

    :param communicating_station_component_manager: the SPS station component
        manager under test
    :param callbacks: dictionary of driver callbacks.
    :param num_tiles: number of TPMs in the test.
    :param tile_initial_pointing_delays: intial pointing delays the TPMs
        are mocked to have
    """
    antenna_mapping = communicating_station_component_manager._antenna_mapping
    assert antenna_mapping != {}
    expected = _expected_eep_pointing_delays(
        antenna_mapping,
        {tile_id: tile_initial_pointing_delays for tile_id in range(num_tiles)},
    )

    # The tiles report the same set, so each report is published while every
    # reported tile matches. Wait for the publish that holds every tile.
    # Pointing delays are subscribed after every other tile attribute, so
    # look far ahead.
    for _ in range(num_tiles):
        call = callbacks["component_state"].assert_call(
            pointingdelaystimestamp=Anything,
            pointingdelays=Anything,
            lookahead=500,
        )
        published = call["call_kwargs"]["pointingdelays"]
        if np.array_equal(np.isnan(published), np.isnan(expected)):
            break
    np.testing.assert_array_equal(published, expected)


def test_pointing_delays_with_unsupported_beams_still_publishes(
    station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    num_tiles: int,
) -> None:
    """
    Test that unsupported beams on one tile don't block publishing.

    A tile on older firmware only supports 8 (of 48) beams, and reports
    NaN for the remaining, permanently-unsupported beam rows. This must
    not prevent pointingdelays from being published for the rest of
    the station, in this round or later ones.

    Calls _on_tile_attribute_change directly without start_communicating() to
    avoid race conditions with background Tango subscription event threads.

    :param station_component_manager: the SPS station component manager
        under test
    :param callbacks: dictionary of driver callbacks.
    :param num_tiles: number of TPMs in the test.
    """
    _mark_tiles_established(station_component_manager, num_tiles)
    full_delays = np.arange(48 * 32, dtype=float).reshape(48, 32)
    old_firmware_delays = full_delays.copy()
    old_firmware_delays[8:] = np.nan
    old_firmware_tile = 0
    tile_delays = {
        tile_id: (old_firmware_delays if tile_id == old_firmware_tile else full_delays)
        for tile_id in range(num_tiles)
    }
    expected = _expected_eep_pointing_delays(
        station_component_manager._antenna_mapping, tile_delays
    )

    for load_time in (1000.0, 1005.0):
        for tile_id, delays in tile_delays.items():
            station_component_manager._on_tile_attribute_change(
                tile_id,
                "pointingDelays",
                delays,
                tango.AttrQuality.ATTR_VALID,
                event_timestamp=load_time,
            )
        # The last publish of each set holds every tile.
        call = callbacks["component_state"].assert_call(
            pointingdelaystimestamp=load_time,
            pointingdelays=Anything,
            lookahead=num_tiles,
            consume_nonmatches=True,
        )
        while not np.array_equal(
            np.isnan(call["call_kwargs"]["pointingdelays"]), np.isnan(expected)
        ):
            call = callbacks["component_state"].assert_call(
                pointingdelaystimestamp=load_time, pointingdelays=Anything
            )
        np.testing.assert_array_equal(call["call_kwargs"]["pointingdelays"], expected)


def test_pointing_delays_published_once_every_tile_matches(
    station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    num_tiles: int,
) -> None:
    """
    Test that pointing delays are published only when every tile is on one set.

    While the tiles move on to a new delay set, some are on the old set and
    some on the new. Nothing is published until the last tile has the new set.
    A tile that loses its delays does not hold up the others.

    :param station_component_manager: the SPS station component manager
        under test
    :param callbacks: dictionary of driver callbacks.
    :param num_tiles: number of TPMs in the test.
    """
    assert num_tiles >= 3
    _mark_tiles_established(station_component_manager, num_tiles)
    old = np.full((48, 32), 1e-9)
    new = np.full((48, 32), 3e-9)

    def report(tile_id: int, delays: np.ndarray, load_time: float) -> None:
        station_component_manager._on_tile_attribute_change(
            tile_id,
            "pointingDelays",
            delays,
            tango.AttrQuality.ATTR_VALID,
            event_timestamp=load_time,
        )

    for tile_id in range(num_tiles):
        report(tile_id, old, 1000.0)
    for _ in range(num_tiles):
        callbacks["component_state"].assert_call(
            pointingdelaystimestamp=1000.0, pointingdelays=Anything
        )

    for tile_id in range(num_tiles):
        report(tile_id, new, 1005.0)
    # The next publish is the new set, with every tile on it.
    call = callbacks["component_state"].assert_call(
        pointingdelaystimestamp=1005.0, pointingdelays=Anything
    )
    expected = _expected_eep_pointing_delays(
        station_component_manager._antenna_mapping,
        {tile_id: new for tile_id in range(num_tiles)},
    )
    np.testing.assert_array_equal(call["call_kwargs"]["pointingdelays"], expected)

    # The last tile loses its delays, so the others publish without it.
    station_component_manager._on_tile_attribute_change(
        num_tiles - 1, "pointingDelays", None, tango.AttrQuality.ATTR_INVALID
    )
    for tile_id in range(num_tiles - 1):
        report(tile_id, old, 1010.0)
    call = callbacks["component_state"].assert_call(
        pointingdelaystimestamp=1010.0, pointingdelays=Anything
    )
    expected = _expected_eep_pointing_delays(
        station_component_manager._antenna_mapping,
        {
            **{tile_id: old for tile_id in range(num_tiles - 1)},
            num_tiles - 1: np.full((48, 32), np.nan),
        },
    )
    np.testing.assert_array_equal(call["call_kwargs"]["pointingdelays"], expected)


def test_pointing_delays_published_for_immediate_apply(
    station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    num_tiles: int,
) -> None:
    """
    Test that an immediate apply publishes, though each tile loads at its own time.

    An immediate apply loads each tile at its own current frame, so the load
    times of one set differ a little. The set is published with the latest
    load time. A tile still on a set from seconds before holds it up.

    :param station_component_manager: the SPS station component manager
        under test
    :param callbacks: dictionary of driver callbacks.
    :param num_tiles: number of TPMs in the test.
    """
    assert num_tiles >= 2
    _mark_tiles_established(station_component_manager, num_tiles)
    old = np.full((48, 32), 1e-9)
    new = np.full((48, 32), 3e-9)

    def report(tile_id: int, delays: np.ndarray, load_time: float) -> None:
        station_component_manager._on_tile_attribute_change(
            tile_id,
            "pointingDelays",
            delays,
            tango.AttrQuality.ATTR_VALID,
            event_timestamp=load_time,
        )

    for tile_id in range(num_tiles):
        report(tile_id, old, 1000.0)
    for _ in range(num_tiles):
        callbacks["component_state"].assert_call(
            pointingdelaystimestamp=1000.0, pointingdelays=Anything
        )

    # Each tile loads the new set 10 ms after the one before.
    new_load_times = [1005.0 + 0.01 * tile_id for tile_id in range(num_tiles)]
    for tile_id, load_time in enumerate(new_load_times):
        report(tile_id, new, load_time)
    # Nothing is published while a tile is still on the old set.
    call = callbacks["component_state"].assert_call(
        pointingdelaystimestamp=new_load_times[-1], pointingdelays=Anything
    )
    expected = _expected_eep_pointing_delays(
        station_component_manager._antenna_mapping,
        {tile_id: new for tile_id in range(num_tiles)},
    )
    np.testing.assert_array_equal(call["call_kwargs"]["pointingdelays"], expected)


def test_pointing_delays_round_trip_to_eep_order(
    station_component_manager: SpsStationComponentManager,
) -> None:
    """
    Test that the readback reordering undoes the LoadPointingDelays reordering.

    Delays go to the tiles in TPM order. If each tile reads back what it was
    sent, the published readback must match the EEP ordered input.
    Antennas on a tile that is not deployed must be NaN.

    :param station_component_manager: the SPS station component manager
        under test
    """
    deployed_tiles = [0, 1, 2]
    beam_index = 3
    channels = list(range(16))
    random.shuffle(channels)
    # Four tiles are mapped but tile 3 is not deployed.
    station_component_manager._antenna_mapping = {
        16 * tile
        + position
        + 1: {
            "tpm": tile,
            "tpm_y_channel": channel * 2,
            "tpm_x_channel": channel * 2 + 1,
            "delay": 0,
        }
        for tile in range(4)
        for position, channel in enumerate(channels)
    }
    stub_proxies: dict[str, Any] = {
        f"tile-{tile}": SimpleNamespace(_proxy=SimpleNamespace(logicalTileId=tile))
        for tile in deployed_tiles
    }
    station_component_manager._tile_proxies = stub_proxies
    eep_order_delays = [float(beam_index)] + [float(x) for x in range(1, 513)]

    tile_arguments = station_component_manager._calculate_delays_per_tile(
        eep_order_delays
    )
    # Each tile reads back its argument, without the beam index, on that beam.
    readback = {}
    for tile, argument in tile_arguments.items():
        tile_readback = np.full((48, 32), np.nan)
        tile_readback[beam_index] = argument[1:]
        readback[tile] = tile_readback

    published = station_component_manager._pointing_delays_to_eep_order(readback)

    # Antennas 1 to 48 are on the deployed tiles. Each has 2 values.
    np.testing.assert_array_equal(published[beam_index, :96], eep_order_delays[1:97])
    assert np.isnan(published[beam_index, 96:]).all()
    other_beams = np.delete(published, beam_index, axis=0)
    assert np.isnan(other_beams).all()


def _push_tile_attribute(
    station_component_manager: SpsStationComponentManager,
    tile_id: int,
    attribute_name: str,
    attribute_value: Any,
    attribute_quality: tango.AttrQuality = tango.AttrQuality.ATTR_VALID,
) -> None:
    """
    Push a tile attribute change event to the station.

    :param station_component_manager: the SPS station component manager
    :param tile_id: the logical id of the tile.
    :param attribute_name: the name of the tile attribute.
    :param attribute_value: the new value of the attribute.
    :param attribute_quality: the quality of the attribute.
    """
    station_component_manager._on_tile_attribute_change(
        tile_id, attribute_name, attribute_value, attribute_quality
    )


def _set_beamformer_routes(
    station_component_manager: SpsStationComponentManager,
    tile_id: int,
    routes: list[dict[str, Any]] | None,
) -> None:
    """
    Push a tile's 40G core configurations to the station.

    :param station_component_manager: the SPS station component manager
    :param tile_id: the logical id of the tile.
    :param routes: the 40G core configurations, or None for an INVALID
        reading.
    """
    if routes is None:
        _push_tile_attribute(
            station_component_manager,
            tile_id,
            "fortyGbCoreConfigurations",
            None,
            tango.AttrQuality.ATTR_INVALID,
        )
    else:
        _push_tile_attribute(
            station_component_manager,
            tile_id,
            "fortyGbCoreConfigurations",
            json.dumps(routes),
        )


def _set_tile_power(
    station_component_manager: SpsStationComponentManager,
    tile_id: int,
    power: PowerState,
) -> None:
    """
    Push a tile's power state to the station.

    :param station_component_manager: the SPS station component manager
    :param tile_id: the logical id of the tile.
    :param power: the new power state of the tile.
    """
    fqdn = list(station_component_manager._tile_proxies)[tile_id]
    station_component_manager._tile_state_changed(fqdn, power=power)


def _make_daisy_chain_valid(
    station_component_manager: SpsStationComponentManager,
    beamformer_routes: list[list[dict[str, Any]]],
) -> None:
    """
    Bring every stage of the beamformer daisy chain to valid.

    Tiles are ON, ONLINE and Synchronised, with correct destination IPs.
    The beamformer is not running, so the receiving check is skipped.

    :param station_component_manager: the SPS station component manager
    :param beamformer_routes: the expected 40G core configurations of
        each tile.
    """
    num_tiles = len(beamformer_routes)
    _mark_tiles_established(station_component_manager, num_tiles)
    for tile_id in range(num_tiles):
        _set_tile_power(station_component_manager, tile_id, PowerState.ON)
        _push_tile_attribute(
            station_component_manager, tile_id, "adminMode", AdminMode.ONLINE
        )
        _push_tile_attribute(
            station_component_manager, tile_id, "tileProgrammingState", "Synchronised"
        )
    for tile_id, routes in enumerate(beamformer_routes):
        _set_beamformer_routes(station_component_manager, tile_id, routes)


@pytest.mark.parametrize(
    (
        "attribute_name",
        "attribute_value",
        "expected_validity",
        "expected_reason",
        "expected_remedy",
    ),
    [
        pytest.param(
            "power",
            PowerState.OFF,
            False,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_ON_REASON,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_ON_REMEDY,
            id="tile off",
        ),
        pytest.param(
            "power",
            PowerState.UNKNOWN,
            False,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_ON_REASON,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_ON_REMEDY,
            id="tile power unknown",
        ),
        pytest.param(
            "adminMode",
            AdminMode.OFFLINE,
            False,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_ONLINE_REASON,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_ONLINE_REMEDY,
            id="tile offline",
        ),
        pytest.param(
            "adminMode",
            None,
            False,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_ONLINE_REASON,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_ONLINE_REMEDY,
            id="tile admin mode unknown",
        ),
        pytest.param(
            "tileProgrammingState",
            "Programmed",
            False,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_INITIALISED_REASON,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_INITIALISED_REMEDY,
            id="tile not initialised",
        ),
        pytest.param(
            "tileProgrammingState",
            None,
            False,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_INITIALISED_REASON,
            HealthDetailText.DAISY_CHAIN_TILES_NOT_INITIALISED_REMEDY,
            id="tile programming state unknown",
        ),
        pytest.param(
            "fortyGbCoreConfigurations",
            json.dumps(
                [
                    {
                        "core_id": 0,
                        "arp_table_entry": 0,
                        "destination_ip": "1.2.3.4",
                        "destination_port": 4660,
                    },
                    {
                        "core_id": 0,
                        "arp_table_entry": 1,
                        "destination_ip": "10.0.0.158",
                        "destination_port": 4662,
                    },
                    {
                        "core_id": 1,
                        "arp_table_entry": 0,
                        "destination_ip": "10.0.0.159",
                        "destination_port": 4660,
                    },
                    {
                        "core_id": 1,
                        "arp_table_entry": 1,
                        "destination_ip": "10.0.0.159",
                        "destination_port": 4662,
                    },
                ]
            ),
            False,
            HealthDetailText.DAISY_CHAIN_IPS_WRONG_REASON,
            HealthDetailText.DAISY_CHAIN_IPS_REMEDY,
            id="tile wrong dst ip",
        ),
        pytest.param(
            "fortyGbCoreConfigurations",
            None,
            None,
            HealthDetailText.DAISY_CHAIN_IPS_UNKNOWN_REASON,
            HealthDetailText.DAISY_CHAIN_IPS_REMEDY,
            id="tile dst ips unknown",
        ),
    ],
)
def test_beamformer_daisy_chain(
    station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    num_tiles: int,
    beamformer_routes: list[list[dict[str, Any]]],
    attribute_name: str,
    attribute_value: Any,
    expected_validity: bool | None,
    expected_reason: HealthDetailText,
    expected_remedy: HealthDetailText,
) -> None:
    """
    Test that the station validates the beamformer daisy chain.

    Verifies that the component manager emits beamformerDaisyChainValid=True
    once all tiles are ON, ONLINE and initialised, and every tile but the
    last reports the expected destination IPs (the beamformer is not
    running, so the receiving stage is skipped). It then emits the
    expected result when a tile's reading changes, with the reason of the
    stage that did not pass, and True again, without details, once the
    chain is restored.

    A value of None stands for an INVALID reading.

    Calls _on_tile_attribute_change directly without start_communicating() to
    avoid race conditions with background Tango subscription event threads.

    :param station_component_manager: the SPS station component manager under test
    :param callbacks: dictionary of driver callbacks.
    :param num_tiles: number of TPMs in the test.
    :param beamformer_routes: the expected 40G core configurations of
        each tile.
    :param attribute_name: the tile attribute to change, or "power".
    :param attribute_value: the new value of the attribute.
    :param expected_validity: the expected result of the validation.
    :param expected_reason: the reason of the stage that does not pass.
    :param expected_remedy: the remedy of the stage that does not pass.
    """
    _make_daisy_chain_valid(station_component_manager, beamformer_routes)
    callbacks["component_state"].assert_call(
        beamformerDaisyChainValid=True,
        beamformerDaisyChainDetails=None,
        lookahead=10 * num_tiles,
        consume_nonmatches=True,
    )

    if attribute_name == "power":
        _set_tile_power(station_component_manager, 2, attribute_value)
    elif attribute_value is None:
        _push_tile_attribute(
            station_component_manager,
            2,
            attribute_name,
            None,
            tango.AttrQuality.ATTR_INVALID,
        )
    else:
        _push_tile_attribute(
            station_component_manager, 2, attribute_name, attribute_value
        )
    # A power change also publishes the tile and station power.
    callbacks["component_state"].assert_call(
        beamformerDaisyChainValid=expected_validity,
        beamformerDaisyChainDetails={
            "reason": expected_reason.value,
            "remedy": expected_remedy.value,
        },
        lookahead=5,
        consume_nonmatches=True,
    )

    _make_daisy_chain_valid(station_component_manager, beamformer_routes)
    callbacks["component_state"].assert_call(
        beamformerDaisyChainValid=True,
        beamformerDaisyChainDetails=None,
        lookahead=10 * num_tiles,
        consume_nonmatches=True,
    )


def test_beamformer_daisy_chain_receiving(
    station_component_manager: SpsStationComponentManager,
    num_tiles: int,
    beamformer_routes: list[list[dict[str, Any]]],
) -> None:
    """
    Test that, while beamforming, every tile but the first must be receiving.

    The details give the reason of the receiving stage.

    :param station_component_manager: the SPS station component manager under test
    :param num_tiles: number of TPMs in the test.
    :param beamformer_routes: the expected 40G core configurations of
        each tile.
    """

    def set_rx_received(tile_id: int, rx_received: int) -> None:
        _push_tile_attribute(
            station_component_manager,
            tile_id,
            "fortyGPacketCount",
            json.dumps(
                {
                    "FPGA0": {
                        "rx_received": rx_received,
                        "rx_forwarded": 0,
                        "tx_transmitted": 1000,
                    }
                }
            ),
        )

    _make_daisy_chain_valid(station_component_manager, beamformer_routes)
    for tile_id in range(num_tiles):
        _push_tile_attribute(
            station_component_manager, tile_id, "isBeamformerRunning", True
        )

    def reason() -> str:
        details = station_component_manager._beamformer_daisy_chain_details
        assert details is not None
        return details["reason"]

    # No packet counts reported yet.
    assert station_component_manager.beamformer_daisy_chain_valid is False
    assert station_component_manager._beamformer_daisy_chain_details == {
        "reason": HealthDetailText.DAISY_CHAIN_NOT_RECEIVING_REASON.value,
        "remedy": HealthDetailText.DAISY_CHAIN_NOT_RECEIVING_REMEDY.value,
    }

    # The first tile has no previous tile to receive from.
    set_rx_received(0, 0)
    for tile_id in range(1, num_tiles):
        set_rx_received(tile_id, 1234)
    assert station_component_manager.beamformer_daisy_chain_valid is True
    assert station_component_manager._beamformer_daisy_chain_details is None

    set_rx_received(2, 0)
    assert station_component_manager.beamformer_daisy_chain_valid is False
    assert reason() == HealthDetailText.DAISY_CHAIN_NOT_RECEIVING_REASON.value

    # Nothing is expected to flow once the beamformer stops.
    _push_tile_attribute(station_component_manager, 0, "isBeamformerRunning", False)
    assert station_component_manager.beamformer_daisy_chain_valid is True


def _make_tile_data_routing_valid(
    station_component_manager: SpsStationComponentManager,
    beamformer_routes: list[list[dict[str, Any]]],
    csp_ingest_ip: str,
) -> None:
    """
    Configure CSP ingest and give every tile the expected beam routes.

    :param station_component_manager: the SPS station component manager
    :param beamformer_routes: the expected 40G core configurations of
        each tile.
    :param csp_ingest_ip: the IP address CSP ingests station beams on.
    """
    _mark_tiles_established(station_component_manager, len(beamformer_routes))
    station_component_manager._csp_ingest_address = csp_ingest_ip
    for tile_id, routes in enumerate(beamformer_routes):
        _set_beamformer_routes(station_component_manager, tile_id, routes)


def _mock_last_tile(
    station_component_manager: SpsStationComponentManager,
    power: PowerState,
    result_code: ResultCode,
) -> None:
    """
    Mock the last tile, so that SetCspIngest can be sent to it.

    :param station_component_manager: the SPS station component manager
    :param power: the power state of the last tile.
    :param result_code: the result code of the last tile's SetCspDownload.
    """
    last_fqdn, last_proxy = list(station_component_manager._tile_proxies.items())[-1]
    last_proxy._proxy = unittest.mock.Mock()
    last_proxy._proxy.SetCspDownload.return_value = (
        [result_code],
        ["SetCspDownload result"],
    )
    station_component_manager._tile_power_states[last_fqdn] = power


@pytest.mark.parametrize(
    "new_routes",
    [
        pytest.param(
            [
                {
                    "core_id": 0,
                    "arp_table_entry": 0,
                    "destination_ip": "1.2.3.4",
                    "destination_port": 4660,
                },
                {
                    "core_id": 1,
                    "arp_table_entry": 0,
                    "destination_ip": "10.0.1.10",
                    "destination_port": 4660,
                },
                {
                    "core_id": 0,
                    "arp_table_entry": 1,
                    "destination_ip": "10.0.1.10",
                    "destination_port": 4660,
                },
                {
                    "core_id": 1,
                    "arp_table_entry": 1,
                    "destination_ip": "10.0.1.10",
                    "destination_port": 4660,
                },
            ],
            id="last tile wrong destination ip",
        ),
        pytest.param(
            [
                {
                    "core_id": 0,
                    "arp_table_entry": 0,
                    "destination_ip": "10.0.1.10",
                    "destination_port": 4660,
                },
                {
                    "core_id": 1,
                    "arp_table_entry": 0,
                    "destination_ip": "10.0.1.10",
                    "destination_port": 1234,
                },
                {
                    "core_id": 0,
                    "arp_table_entry": 1,
                    "destination_ip": "10.0.1.10",
                    "destination_port": 4660,
                },
                {
                    "core_id": 1,
                    "arp_table_entry": 1,
                    "destination_ip": "10.0.1.10",
                    "destination_port": 4660,
                },
            ],
            id="last tile wrong destination port",
        ),
        pytest.param(
            [
                {
                    "core_id": 0,
                    "arp_table_entry": 0,
                    "destination_ip": "10.0.1.10",
                    "destination_port": 4660,
                },
                {
                    "core_id": 1,
                    "arp_table_entry": 0,
                    "destination_ip": "10.0.1.10",
                    "destination_port": 4660,
                },
                {
                    "core_id": 0,
                    "arp_table_entry": 1,
                    "destination_ip": "1.2.3.4",
                    "destination_port": 4660,
                },
                {
                    "core_id": 1,
                    "arp_table_entry": 1,
                    "destination_ip": "10.0.1.10",
                    "destination_port": 4660,
                },
            ],
            id="last tile second chain wrong destination ip",
        ),
    ],
)
def test_tile_data_routing(
    station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    num_tiles: int,
    beamformer_routes: list[list[dict[str, Any]]],
    csp_ingest_ip: str,
    new_routes: list[dict[str, Any]] | None,
) -> None:
    """
    Test that the station validates the station beam routing to CSP ingest.

    Verifies that the component manager emits tileDataRoutingValid=True
    once CSP ingest is configured and the last tile reports routes to it,
    False, with the reason and remedy, when the last tile reports wrong
    routes, and True again, without details, once the expected routes are
    restored.

    :param station_component_manager: the SPS station component manager under test
    :param callbacks: dictionary of driver callbacks.
    :param num_tiles: number of TPMs in the test.
    :param beamformer_routes: the expected 40G core configurations of
        each tile.
    :param csp_ingest_ip: the IP address CSP ingests station beams on.
    :param new_routes: the 40G core configurations the last tile reports,
        or None for an INVALID reading.
    """
    _make_tile_data_routing_valid(
        station_component_manager, beamformer_routes, csp_ingest_ip
    )
    callbacks["component_state"].assert_call(
        tileDataRoutingValid=True,
        tileDataRoutingDetails=None,
        lookahead=10 * num_tiles,
        consume_nonmatches=True,
    )

    last = num_tiles - 1
    _set_beamformer_routes(station_component_manager, last, new_routes)
    callbacks["component_state"].assert_call(
        tileDataRoutingValid=False,
        tileDataRoutingDetails={
            "reason": HealthDetailText.TILE_DATA_ROUTING_WRONG_REASON.value,
            "remedy": HealthDetailText.TILE_DATA_ROUTING_WRONG_REMEDY.value,
        },
    )

    _set_beamformer_routes(station_component_manager, last, beamformer_routes[last])
    callbacks["component_state"].assert_call(
        tileDataRoutingValid=True, tileDataRoutingDetails=None
    )


def test_tile_data_routing_csp_ingest(
    station_component_manager: SpsStationComponentManager,
    num_tiles: int,
    beamformer_routes: list[list[dict[str, Any]]],
    csp_ingest_ip: str,
    csp_ingest_port: int,
) -> None:
    """
    Test that the routing follows the station's CSP ingest configuration.

    The routing is not checked, so valid, while CSP ingest is not
    configured. Once it is configured, the last tile's routes must match it.

    :param station_component_manager: the SPS station component manager under test
    :param num_tiles: number of TPMs in the test.
    :param beamformer_routes: the expected 40G core configurations of
        each tile.
    :param csp_ingest_ip: the IP address CSP ingests station beams on.
    :param csp_ingest_port: the port CSP ingests station beams on.
    """
    last = num_tiles - 1
    _mark_tiles_established(station_component_manager, num_tiles)
    for tile_id in range(last):
        _set_beamformer_routes(
            station_component_manager, tile_id, beamformer_routes[tile_id]
        )
    unconfigured_routes = [
        {
            "core_id": 0,
            "arp_table_entry": 0,
            "destination_ip": "0.0.0.0",
            "destination_port": 4660,
        },
        {
            "core_id": 1,
            "arp_table_entry": 0,
            "destination_ip": "0.0.0.0",
            "destination_port": 4660,
        },
        {
            "core_id": 0,
            "arp_table_entry": 1,
            "destination_ip": "0.0.0.0",
            "destination_port": 4660,
        },
        {
            "core_id": 1,
            "arp_table_entry": 1,
            "destination_ip": "0.0.0.0",
            "destination_port": 4660,
        },
    ]
    _set_beamformer_routes(station_component_manager, last, unconfigured_routes)
    # CSP ingest has not been configured, so the routes are not checked.
    assert station_component_manager.tile_data_routing_valid is True

    _mock_last_tile(station_component_manager, PowerState.ON, ResultCode.OK)
    station_component_manager.set_csp_ingest(csp_ingest_ip, 0xF0D0, csp_ingest_port)
    # The last tile still reports its old routes, which are now checked.
    _set_beamformer_routes(station_component_manager, last, unconfigured_routes)
    assert station_component_manager.tile_data_routing_valid is False

    _set_beamformer_routes(station_component_manager, last, beamformer_routes[last])
    assert station_component_manager.tile_data_routing_valid is True


def test_tile_data_routing_unknown(
    station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    num_tiles: int,
    beamformer_routes: list[list[dict[str, Any]]],
    csp_ingest_ip: str,
) -> None:
    """
    Test that the routing is unknown while the last tile's routes are unknown.

    The details give the reason the routing cannot be verified, and a remedy.

    :param station_component_manager: the SPS station component manager under test
    :param callbacks: dictionary of driver callbacks.
    :param num_tiles: number of TPMs in the test.
    :param beamformer_routes: the expected 40G core configurations of
        each tile.
    :param csp_ingest_ip: the IP address CSP ingests station beams on.
    """
    _make_tile_data_routing_valid(
        station_component_manager, beamformer_routes, csp_ingest_ip
    )
    callbacks["component_state"].assert_call(
        tileDataRoutingValid=True,
        tileDataRoutingDetails=None,
        lookahead=10 * num_tiles,
        consume_nonmatches=True,
    )

    last = num_tiles - 1
    _set_beamformer_routes(station_component_manager, last, None)
    callbacks["component_state"].assert_call(
        tileDataRoutingValid=None,
        tileDataRoutingDetails={
            "reason": HealthDetailText.TILE_DATA_ROUTING_UNKNOWN_REASON.value,
            "remedy": HealthDetailText.TILE_DATA_ROUTING_UNKNOWN_REMEDY.value,
        },
    )

    _set_beamformer_routes(station_component_manager, last, beamformer_routes[last])
    callbacks["component_state"].assert_call(
        tileDataRoutingValid=True, tileDataRoutingDetails=None
    )


def test_set_csp_ingest_waits_for_last_tile_routes(
    station_component_manager: SpsStationComponentManager,
    num_tiles: int,
    beamformer_routes: list[list[dict[str, Any]]],
    csp_ingest_ip: str,
    csp_ingest_port: int,
) -> None:
    """
    Test that moving CSP ingest does not briefly report the routing as wrong.

    :param station_component_manager: the SPS station component manager under test
    :param num_tiles: number of TPMs in the test.
    :param beamformer_routes: the expected 40G core configurations of
        each tile.
    :param csp_ingest_ip: the IP address CSP ingests station beams on.
    :param csp_ingest_port: the port CSP ingests station beams on.
    """
    _make_tile_data_routing_valid(
        station_component_manager, beamformer_routes, csp_ingest_ip
    )
    assert station_component_manager.tile_data_routing_valid is True

    _mock_last_tile(station_component_manager, PowerState.ON, ResultCode.OK)
    station_component_manager.set_csp_ingest("10.0.1.20", 0xF0D0, csp_ingest_port)
    # The last tile has not yet reported its new routes.
    assert station_component_manager.tile_data_routing_valid is True

    _set_beamformer_routes(
        station_component_manager,
        num_tiles - 1,
        [
            {
                "core_id": 0,
                "arp_table_entry": 0,
                "destination_ip": "10.0.1.20",
                "destination_port": 4660,
            },
            {
                "core_id": 1,
                "arp_table_entry": 0,
                "destination_ip": "10.0.1.20",
                "destination_port": 4660,
            },
            {
                "core_id": 0,
                "arp_table_entry": 1,
                "destination_ip": "10.0.1.20",
                "destination_port": 4660,
            },
            {
                "core_id": 1,
                "arp_table_entry": 1,
                "destination_ip": "10.0.1.20",
                "destination_port": 4660,
            },
        ],
    )
    assert station_component_manager.tile_data_routing_valid is True


def test_set_csp_ingest_routes_already_match(
    station_component_manager: SpsStationComponentManager,
    num_tiles: int,
    beamformer_routes: list[list[dict[str, Any]]],
    csp_ingest_ip: str,
    csp_ingest_port: int,
) -> None:
    """
    Test that SetCspIngest validates routes that the last tile already has.

    The last tile may not report routes that have not changed, so the
    station must not wait for it.

    :param station_component_manager: the SPS station component manager under test
    :param num_tiles: number of TPMs in the test.
    :param beamformer_routes: the expected 40G core configurations of
        each tile.
    :param csp_ingest_ip: the IP address CSP ingests station beams on.
    :param csp_ingest_port: the port CSP ingests station beams on.
    """
    _make_tile_data_routing_valid(
        station_component_manager, beamformer_routes, "10.0.1.20"
    )
    # The last tile's routes do not match the configured CSP ingest yet.
    assert station_component_manager.tile_data_routing_valid is False

    _mock_last_tile(station_component_manager, PowerState.ON, ResultCode.OK)
    station_component_manager.set_csp_ingest(csp_ingest_ip, 0xF0D0, csp_ingest_port)
    assert station_component_manager.tile_data_routing_valid is True


@pytest.mark.parametrize(
    ("power", "result_code"),
    [
        pytest.param(PowerState.OFF, ResultCode.OK, id="last tile not on"),
        pytest.param(PowerState.ON, ResultCode.FAILED, id="SetCspDownload failed"),
    ],
)
def test_set_csp_ingest_failed(
    station_component_manager: SpsStationComponentManager,
    beamformer_routes: list[list[dict[str, Any]]],
    csp_ingest_ip: str,
    csp_ingest_port: int,
    power: PowerState,
    result_code: ResultCode,
) -> None:
    """
    Test that the routing is invalid at once when the last tile isn't reconfigured.

    :param station_component_manager: the SPS station component manager under test
    :param beamformer_routes: the expected 40G core configurations of
        each tile.
    :param csp_ingest_ip: the IP address CSP ingests station beams on.
    :param csp_ingest_port: the port CSP ingests station beams on.
    :param power: the power state of the last tile.
    :param result_code: the result code of the last tile's SetCspDownload.
    """
    _make_tile_data_routing_valid(
        station_component_manager, beamformer_routes, csp_ingest_ip
    )
    assert station_component_manager.tile_data_routing_valid is True

    _mock_last_tile(station_component_manager, power, result_code)
    station_component_manager.set_csp_ingest("10.0.1.20", 0xF0D0, csp_ingest_port)
    assert station_component_manager.tile_data_routing_valid is False


def test_beamformer_flagged_count(
    station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    num_tiles: int,
) -> None:
    """
    Test that only the final tile's beamformer flagged counts affect health.

    Calls _on_tile_attribute_change directly without start_communicating() to
    avoid race conditions with background Tango subscription event threads.

    Checks:
    - Non-final tiles' counts do not fire any component_state callback.
    - Final tile non-zero fpga0 count → finalTileBeamformerFlaggedCountOk=False.
    - Details name the non-zero FPGA, and are None when ok.
    - Repeated identical value does not re-fire (deduplication).
    - fpga0 cleared while fpga1 still zero → True.
    - Non-zero fpga1 → False; clearing → True.
    - INVALID fpga1 → None, with details that name it.

    :param station_component_manager: the SPS station component manager under test.
    :param callbacks: dictionary of driver callbacks.
    :param num_tiles: number of TPMs in the test.
    """
    _mark_tiles_established(station_component_manager, num_tiles)
    last = num_tiles - 1

    def non_zero_details(fpga: str) -> dict[str, Any]:
        return {
            "reason": HealthDetailText.FLAGGED_COUNT_NON_ZERO_REASON.format(
                tile_id=last, fpgas=fpga
            ),
            "remedy": HealthDetailText.FLAGGED_COUNT_NON_ZERO_REMEDY.value,
        }

    # Non-final tiles must not trigger any callback.
    for tile_id in range(last):
        station_component_manager._on_tile_attribute_change(
            tile_id,
            "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0",
            5,
            tango.AttrQuality.ATTR_VALID,
        )
    callbacks["component_state"].assert_not_called()

    # Final tile fpga0 non-zero → not ok.
    station_component_manager._on_tile_attribute_change(
        last,
        "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0",
        5,
        tango.AttrQuality.ATTR_VALID,
    )
    callbacks["component_state"].assert_call(
        finalTileBeamformerFlaggedCountOk=False,
        finalTileBeamformerFlaggedCountDetails=non_zero_details("fpga0"),
    )

    # Same value again — no duplicate callback.
    station_component_manager._on_tile_attribute_change(
        last,
        "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0",
        5,
        tango.AttrQuality.ATTR_VALID,
    )
    callbacks["component_state"].assert_not_called()

    # fpga0 back to zero (fpga1 still zero) → ok.
    station_component_manager._on_tile_attribute_change(
        last,
        "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0",
        0,
        tango.AttrQuality.ATTR_VALID,
    )
    callbacks["component_state"].assert_call(
        finalTileBeamformerFlaggedCountOk=True,
        finalTileBeamformerFlaggedCountDetails=None,
    )

    # fpga1 non-zero → not ok.
    station_component_manager._on_tile_attribute_change(
        last,
        "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1",
        3,
        tango.AttrQuality.ATTR_VALID,
    )
    callbacks["component_state"].assert_call(
        finalTileBeamformerFlaggedCountOk=False,
        finalTileBeamformerFlaggedCountDetails=non_zero_details("fpga1"),
    )

    # Both zero → ok.
    station_component_manager._on_tile_attribute_change(
        last,
        "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1",
        0,
        tango.AttrQuality.ATTR_VALID,
    )
    callbacks["component_state"].assert_call(
        finalTileBeamformerFlaggedCountOk=True,
        finalTileBeamformerFlaggedCountDetails=None,
    )

    # fpga1 INVALID → unknown.
    station_component_manager._on_tile_attribute_change(
        last,
        "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1",
        None,
        tango.AttrQuality.ATTR_INVALID,
    )
    callbacks["component_state"].assert_call(
        finalTileBeamformerFlaggedCountOk=None,
        finalTileBeamformerFlaggedCountDetails={
            "reason": HealthDetailText.FLAGGED_COUNT_INVALID_REASON.format(
                tile_id=last, fpgas="fpga1"
            ),
            "remedy": HealthDetailText.FLAGGED_COUNT_INVALID_REMEDY.value,
        },
    )


@pytest.mark.parametrize("device_type", ["tile", "subrack"])
@pytest.mark.parametrize(
    ("health_report", "health", "expected_remedy"),
    [
        pytest.param(
            "temperatures_board is in ATTR_WARNING",
            HealthState.DEGRADED,
            HealthDetailText.SUB_DEVICE_OUT_OF_LIMITS_REMEDY,
            id="warning",
        ),
        pytest.param(
            "temperatures_board is in ATTR_ALARM",
            HealthState.FAILED,
            HealthDetailText.SUB_DEVICE_OUT_OF_LIMITS_REMEDY,
            id="alarm",
        ),
        pytest.param(
            # Out of limits is more useful to know than unreadable.
            "temperatures_board is in ATTR_INVALID\n"
            "temperatures_fpga0 is in ATTR_ALARM",
            HealthState.FAILED,
            HealthDetailText.SUB_DEVICE_OUT_OF_LIMITS_REMEDY,
            id="alarm and invalid",
        ),
        pytest.param(
            "temperatures_board is in ATTR_INVALID",
            HealthState.FAILED,
            HealthDetailText.SUB_DEVICE_UNREADABLE_REMEDY,
            id="invalid",
        ),
        pytest.param(
            "The device is not communicating",
            HealthState.UNKNOWN,
            HealthDetailText.SUB_DEVICE_UNREADABLE_REMEDY,
            id="unknown health",
        ),
        pytest.param(
            "Too many fans have failed",
            HealthState.FAILED,
            HealthDetailText.SUB_DEVICE_RULES_REMEDY,
            id="health rules",
        ),
    ],
)
def test_sub_device_health_details(
    station_component_manager: SpsStationComponentManager,
    device_type: str,
    health_report: str,
    health: HealthState,
    expected_remedy: HealthDetailText,
) -> None:
    """
    Test the reason and remedy that the station gives for a tile or subrack.

    The reason is the device's own healthReport. The remedy depends on the
    attribute qualities that the report names, or else on its health.

    :param station_component_manager: the SPS station component manager
        under test.
    :param device_type: "tile" or "subrack".
    :param health_report: the device's healthReport, without values.
    :param health: the device's health.
    :param expected_remedy: the remedy that the station should give.
    """
    proxies = (
        station_component_manager._tile_proxies
        if device_type == "tile"
        else station_component_manager._subrack_proxies
    )
    fqdn = next(iter(proxies))
    station_component_manager._sub_device_health_reports[fqdn] = health_report
    assert station_component_manager._sub_device_health_details(fqdn, health) == {
        "reason": health_report,
        "remedy": expected_remedy.format(device_type=device_type),
    }


@pytest.mark.parametrize("device_type", ["tile", "subrack"])
def test_sub_device_health_details_no_report(
    station_component_manager: SpsStationComponentManager,
    device_type: str,
) -> None:
    """
    Test the details that the station gives for a device with no healthReport.

    There is no reason, so the station's generic reason is used. There is
    a remedy.

    :param station_component_manager: the SPS station component manager
        under test.
    :param device_type: "tile" or "subrack".
    """
    proxies = (
        station_component_manager._tile_proxies
        if device_type == "tile"
        else station_component_manager._subrack_proxies
    )
    fqdn = next(iter(proxies))
    assert station_component_manager._sub_device_health_details(
        fqdn, HealthState.FAILED
    ) == {
        "remedy": HealthDetailText.SUB_DEVICE_NO_REPORT_REMEDY.format(
            device_type=device_type
        ),
    }


@pytest.mark.parametrize(
    ("fail_on_timeout", "timedout", "expected_result"),
    [
        (True, True, ResultCode.FAILED),
        (True, False, ResultCode.OK),
        (False, True, ResultCode.OK),
        (False, False, ResultCode.OK),
    ],
)
def test_wait_for_wren(
    station_component_manager: SpsStationComponentManager,
    callbacks: MockCallableGroup,
    fail_on_timeout: bool,
    timedout: bool,
    expected_result: ResultCode,
) -> None:
    """
    Test the wait for WREN functionality.

    Checks the following:
    - If fail_on_timeout is True and timeout return FAILED
    - If fail_on_timeout is True and not timeout return OK
    - If fail_on_timeout is False and timeout return OK
    - If fail_on_timeout is False and not timeout return OK

    :param station_component_manager: the SPS station component manager under test.
    :param callbacks: dictionary of driver callbacks.
    :param fail_on_timeout: Is the fail on timeout flag set
    :param timedout: Does the command timeout
    :param expected_result: The expected result

    """
    # Start communicating
    station_component_manager.start_communicating()
    callbacks["communication_status"].assert_call(CommunicationStatus.NOT_ESTABLISHED)
    callbacks["communication_status"].assert_call(CommunicationStatus.ESTABLISHED)

    # Setup the health state ok event
    health_state_ok = threading.Event()
    if not timedout:
        health_state_ok.set()

    # Create a mock wren proxy object
    mock_wren_proxy = unittest.mock.Mock(health_state_ok=health_state_ok)

    # Ensure healthState is as expected
    assert mock_wren_proxy.health_state_ok.is_set() != timedout

    # Mock the station component manager _wren_proxy
    station_component_manager._wren_proxy = mock_wren_proxy

    # Wait for the WREN to be in health state OK
    result_code, _ = station_component_manager._wait_for_wren(
        None, None, timeout=1, fail_on_timeout=fail_on_timeout
    )

    # Check we get the expected result
    assert result_code == expected_result
