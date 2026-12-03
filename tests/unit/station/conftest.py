#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""This module defined a pytest harness for unit testing the SPS Station module."""

from __future__ import annotations

import ipaddress
import json
import logging
import threading
import time
import unittest.mock
from typing import Any, Callable

import numpy as np
import pytest
import tango
from ska_control_model import (
    AdminMode,
    CommunicationStatus,
    HealthState,
    PowerState,
    ResultCode,
)
from ska_low_mccs_common.testing.mock import MockDeviceBuilder
from tango.server import command

from ska_low_mccs_spshw import SpsStation
from ska_low_mccs_spshw.station import SpsStationSelfCheckManager
from ska_low_mccs_spshw.station.tests import TpmSelfCheckTest
from tests.harness import get_subrack_name, get_tile_name


@pytest.fixture(name="sdn_first_interface", scope="session")
def sdn_first_interface_fixture() -> str:
    """
    Return the first interface of the block allocated to this station for science data.

    :return: the SDN first interface in CIDR notation.
    """
    return "10.0.0.152/25"


@pytest.fixture(name="csp_ingest_ip", scope="session")
def csp_ingest_ip_fixture() -> str:
    """
    Return the IP address CSP ingests this station's beams on.

    :return: the CSP ingest IP address.
    """
    return "10.0.1.10"


@pytest.fixture(name="csp_ingest_port", scope="session")
def csp_ingest_port_fixture() -> int:
    """
    Return the port CSP ingests this station's beams on.

    :return: the CSP ingest port.
    """
    return 4660


@pytest.fixture(name="mock_subrack_device_proxy")
def mock_subrack_device_proxy_fixture() -> unittest.mock.Mock:
    """
    Fixture that provides a mock MccsSubrack device proxy.

    :return: a mock MccsSubrack device.
    """
    builder = MockDeviceBuilder()
    builder.set_state(tango.DevState.ON)
    builder.add_attribute("adminMode", AdminMode.ONLINE)
    builder.add_attribute("healthState", HealthState.OK)
    builder.add_result_command("Off", ResultCode.STARTED)
    builder.add_result_command("On", ResultCode.STARTED)
    return builder()


@pytest.fixture(name="tile_initial_beamformer_table")
def tile_initial_beamformer_table_fixture() -> list[int]:
    """
    Return an example initial beamformer table for a tile.

    :returns: an example initial beamformer table for a tile.
    """
    return [128, 1, 1, 1, 1, 1, 101, 64, 2, 2, 2, 2, 2, 102]


@pytest.fixture(name="tile_initial_pointing_delays")
def tile_initial_pointing_delays_fixture() -> np.ndarray:
    """
    Return an example initial pointing delays for a tile.

    :returns: an example initial pointing delays for a tile.
    """
    delays = []
    for beam in range(48):
        delays.append([float(beam * antenna) for antenna in range(32)])
    return np.array(delays, dtype=float)


@pytest.fixture(name="tile_initial_beamformer_regions")
def tile_initial_beamformer_regions_fixture(
    tile_initial_beamformer_table: list[int],
) -> list[int]:
    """
    Return an example initial beamformer regions for a tile.

    :param tile_initial_beamformer_table: an initial beamformer table for a tile.

    :returns: an example initial beamformer regions for a tile.
    """
    regions = []
    for i in range(0, len(tile_initial_beamformer_table), 7):
        chunk = tile_initial_beamformer_table[i : i + 7]
        regions.extend((list([chunk[0], 8]) + list(chunk[1:7])))
    return regions


def _make_mock_push_change_events(mock_device: unittest.mock.Mock) -> None:
    """
    Patch a mock device so that setting an attribute pushes a change event.

    ``MockDeviceBuilder``'s mocked ``subscribe_event`` only ever calls the
    registered callback once, with whatever value is current at
    subscription time: see its docstring, "It doesn't actually support
    publishing change events." Real hardware (and the real Tango event
    mechanism) pushes a fresh change event every time an attribute's value
    changes, and SpsStation's component manager caches tile attribute
    values from those pushes rather than re-reading them live. So for a
    mock tile to behave like the real thing from the perspective of that
    cache, every subsequent write to a subscribed attribute must also
    trigger the callback, not just the first one.

    :param mock_device: the mock device to patch.
    """
    event_name_to_type = {
        tango.EventType.ALARM_EVENT: "alarm",
        tango.EventType.CHANGE_EVENT: "change",
        tango.EventType.ATTR_CONF_EVENT: "attr_conf",
    }
    subscriptions: dict[str, tuple[tango.EventType, Callable]] = {}
    # Subscriptions are made on the station's connection threads while
    # tests write attributes from the main thread. Without this, a write
    # landing between the subscription bootstrap's read and its push would
    # be overtaken by the stale bootstrap value. Real Tango delivers the
    # initial subscription event and later pushes in order. Reentrant, as
    # a synchronously-called callback may itself write to this mock.
    lock = threading.RLock()

    def _subscribe_event(
        attribute_name: str,
        event_type: tango.EventType,
        callback: Callable,
        stateless: bool,
    ) -> None:
        with lock:
            subscriptions[attribute_name.lower()] = (event_type, callback)
            current_value = (
                mock_device.state()
                if attribute_name == "state"
                else getattr(mock_device, attribute_name)
            )
            if current_value is not None:
                _push_change_event(attribute_name, current_value)

    mock_device.subscribe_event.side_effect = _subscribe_event

    def _push_change_event(
        attribute_name: str,
        value: Any,
        quality: tango.AttrQuality = tango.AttrQuality.ATTR_VALID,
    ) -> None:
        subscription = subscriptions.get(attribute_name.lower())
        if subscription is None:
            return
        event_type, callback = subscription
        # A (value, timestamp, quality) triple sets the attribute timestamp,
        # as the tile does for its pointing delays. Otherwise it is now.
        timestamp = time.time()
        if (
            isinstance(value, tuple)
            and len(value) == 3
            and isinstance(value[2], tango.AttrQuality)
        ):
            value, timestamp, quality = value
        mock_event_data = unittest.mock.Mock()
        mock_event_data.event = event_name_to_type[event_type]
        mock_event_data.err = False
        mock_event_data.attr_value.name = attribute_name
        mock_event_data.attr_value.value = value
        mock_event_data.attr_value.quality = quality
        mock_event_data.attr_value.time.totime.return_value = timestamp
        # Called synchronously, both for the subscription bootstrap and for
        # every subsequent write, so that by the time subscribe_event or
        # the attribute assignment returns, the station's cache has
        # already been updated -- callers then don't need to sleep and
        # poll waiting for a background thread to run.
        callback(mock_event_data)

    # Lets tests push an ATTR_INVALID change event through the same
    # subscription path as ordinary writes, so it is delivered in order
    # with them rather than racing them.
    def _push_invalid_change_event(attribute_name: str) -> None:
        with lock:
            _push_change_event(attribute_name, None, tango.AttrQuality.ATTR_INVALID)

    mock_device.push_invalid_change_event = _push_invalid_change_event

    # Each Mock() instance gets its own dynamically-created class, so
    # patching __setattr__ here is instance-scoped, not global.
    mock_class = type(mock_device)
    original_setattr = mock_class.__setattr__

    def _setattr(self: unittest.mock.Mock, name: str, value: Any) -> None:
        with lock:
            original_setattr(self, name, value)
            _push_change_event(name, value)

    mock_class.__setattr__ = _setattr  # type: ignore[assignment]


@pytest.fixture(name="mock_tile_builder")
def mock_tile_builder_fixture(
    tile_id: int,
    tile_initial_beamformer_table: list[int],
    tile_initial_beamformer_regions: list[int],
    tile_initial_pointing_delays: np.ndarray,
) -> Callable[..., unittest.mock.Mock]:
    """
    Fixture that provides a builder for a mock MccsTile device.

    :param tile_id: ID of the tile under test.
    :param tile_initial_beamformer_table: an initial beamformer table for a tile.
    :param tile_initial_beamformer_regions: an initial beamformer regions for a tile.
    :param tile_initial_pointing_delays: an initial pointing delays for a tile.

    :return: a mock MccsSubrack device builder.
    """
    # Logical tile id is the zero based TPM number.
    logical_tile_id = tile_id - 1
    builder = MockDeviceBuilder()
    builder.set_state(tango.DevState.ON)
    builder.add_attribute("adminMode", AdminMode.ONLINE)
    builder.add_attribute("healthState", HealthState.OK)
    builder.add_attribute("preaduLevels", np.array([22.0] * 32))
    builder.add_attribute("adcPower", np.array([17.0] * 32))
    builder.add_attribute("staticTimeDelays", np.array([0] * 32))
    builder.add_attribute("timing_pps_delay", 0)
    builder.add_attribute("ppsDelayCorrection", 0)
    builder.add_attribute("cspRounding", np.array([2] * 384))
    builder.add_attribute("channeliserRounding", np.array([3] * 512))
    builder.add_attribute("temperatures_board", 25.0)
    builder.add_attribute("temperatures_fpga0", 25.0)
    builder.add_attribute("temperatures_fpga1", 25.0)
    builder.add_attribute("sysrefPresent", True)
    builder.add_attribute("pllLocked", True)
    builder.add_attribute("timing_pps_present", True)
    builder.add_attribute("clockPresent", True)
    builder.add_attribute("testGeneratorActive", False)
    builder.add_attribute("isBeamformerRunning", False)
    builder.add_attribute("pendingDataRequests", False)
    builder.add_attribute("beamformerTable", tile_initial_beamformer_table)
    builder.add_attribute("beamformerRegions", tile_initial_beamformer_regions)
    builder.add_attribute("tileProgrammingState", "Unknown")
    # Like a real tile, stamped with the time the delays load at. Every tile
    # loads at the same time, so the station does not move any of them.
    builder.add_attribute(
        "pointingDelays",
        (tile_initial_pointing_delays, 1_900_000_000.0, tango.AttrQuality.ATTR_VALID),
    )
    builder.add_attribute("healthReport", "")
    builder.add_attribute(
        "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0", 0
    )
    builder.add_attribute(
        "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1", 0
    )
    builder.add_attribute("fortyGPacketCount", "{}")
    builder.add_attribute("fortyGbCoreConfigurations", "[]")
    builder.add_result_command("LoadPointingDelays", ResultCode.QUEUED)
    builder.add_attribute("logicalTileId", logical_tile_id)
    builder.add_command("dev_name", get_tile_name(tile_id, "ci-1"))
    for command_name in [
        "SetLmcDownload",
        "SendDataSamples",
        "SetLmcIntegratedDownload",
        "StartBeamformer",
        "ConfigureIntegratedChannelData",
        "StartAcquisition",
        "SetCspDownload",
        "StopDataTransmission",
        "StopIntegratedData",
        "StopBeamformer",
        "StopBeamformerForChannels",
        "ConfigureTestGenerator",
        "ConfigureIntegratedBeamData",
        "ApplyPointingDelays",
        "ApplyCalibration",
        "SetBeamformerRegions",
        "LoadCalibrationCoefficients",
        "LoadCalibrationCoefficientsForChannels",
    ]:
        builder.add_command(
            command_name, ([ResultCode.OK], [f"{command_name} completed OK."])
        )
    builder.add_command("BeamformerRunningForChannels", True)
    # Configured as a plain mock return value (not add_command) so tests can still
    # introspect ConfigureStationBeamformer.mock_calls.
    builder.add_attribute(
        "ConfigureStationBeamformer.return_value",
        ([ResultCode.OK], ["ConfigureStationBeamformer completed OK."]),
    )
    # Dummy commands for testing the async commands method
    builder.add_command("FailedCommand", ([ResultCode.FAILED], ["Command failed."]))
    builder.add_command(
        "RejectedCommand", ([ResultCode.REJECTED], ["Command rejected."])
    )
    builder.add_command("GoodCommand", ([ResultCode.OK], ["Command completed OK."]))
    builder.add_result_command("initialise", ResultCode.OK)
    builder.add_result_command("ReInitialise", ResultCode.OK)
    builder.add_attribute(
        "lrcFinished",
        (
            json.dumps(
                {
                    "uid": "Mock information-only message",
                    "status": "COMPLETED",
                    "result": [ResultCode.OK, "Command executed to completion."],
                }
            ),
        ),
    )

    def _build(**kwargs: Any) -> unittest.mock.Mock:
        mock_device = builder(**kwargs)
        _make_mock_push_change_events(mock_device)

        return mock_device

    return _build


@pytest.fixture(name="mock_daq_device_proxy")
def mock_daq_device_proxy_fixture() -> MockDeviceBuilder:
    """
    Fixture that provides mock MccsDaqReceiver device proxy.

    :return: a mock MccsDaqReceiver device proxy.
    """
    builder = MockDeviceBuilder()
    builder.set_state(tango.DevState.ON)
    builder.add_attribute("receiverIP", "123.123.123")
    builder.add_attribute("receiverPorts", [4660])
    builder.add_attribute("xPolBandpass", np.zeros(shape=(256, 512), dtype=float))
    builder.add_attribute("yPolBandpass", np.zeros(shape=(256, 512), dtype=float))
    builder.add_command(
        "DaqStatus",
        json.dumps(
            {
                "Running Consumers": [],
                "Receiver Interface": "eth0",
                "Receiver Ports": [4660],
                "Receiver IP": ["10.244.170.166"],
                "Bandpass Monitor": False,
                "Daq Health": ["OK", 0],
            }
        ),
    )
    builder.add_attribute("dataReceivedResult", ("", ""))
    builder.add_result_command(
        "Stop", result_code=ResultCode.QUEUED, status="Task queued"
    )
    builder.add_result_command(
        "Start", result_code=ResultCode.QUEUED, status="Task queued"
    )
    builder.add_result_command(
        "Configure", result_code=ResultCode.OK, status="Configure completed OK."
    )
    return builder()


@pytest.fixture(name="mock_wren_device_proxy")
def mock_wren_device_proxy_fixture() -> MockDeviceBuilder:
    """
    Fixture that provides mock WREN device proxy.

    :return: a mock WREN device proxy.
    """
    builder = MockDeviceBuilder()
    builder.set_state(tango.DevState.ON)
    builder.add_attribute("adminMode", AdminMode.ONLINE)
    builder.add_attribute("healthState", HealthState.OK)
    return builder()


@pytest.fixture(name="mock_tile_device_proxy")
def mock_tile_device_proxy_fixture(
    mock_tile_builder: Callable[..., unittest.mock.Mock],
    tile_id: int,
    station_id: int,
) -> unittest.mock.Mock:
    """
    Fixture that provides a mock MccsTile device proxy.

    :param mock_tile_builder: builder for mock Tiles
    :param tile_id: the TileId fixture used to populate the
        device_property
    :param station_id: the stationID fixture used to populate the
        device_property

    :return: a mock MccsTile device proxy.
    """
    logical_tile_id = tile_id - 1
    return mock_tile_builder(TileId=[logical_tile_id], StationID=[station_id])


@pytest.fixture(name="num_tiles")
def num_tiles_fixture() -> int:
    """
    Get the number of tiles to use in multi-mock-tile tests.

    :return: the number of tiles
    """
    return 4


@pytest.fixture(name="beamformer_routes")
def beamformer_routes_fixture(
    num_tiles: int,
    sdn_first_interface: str,
    csp_ingest_ip: str,
    csp_ingest_port: int,
) -> list[list[dict[str, Any]]]:
    """
    Get the 40G core configurations of each tile with the expected beam routes.

    Each tile sends the station beam to the next tile, and the last tile to
    CSP ingest, on ARP table entry 0 of each core and, for the second
    beamformer chain, on ARP table entry 1.

    :param num_tiles: the number of tiles in the station.
    :param sdn_first_interface: CIDR interface string for the SDN block.
    :param csp_ingest_ip: the IP address CSP ingests station beams on.
    :param csp_ingest_port: the port CSP ingests station beams on.

    :return: the 40G core configurations of each tile, indexed by logical
        tile id.
    """
    sdn_base = ipaddress.ip_interface(sdn_first_interface).ip
    # The station's default destination port for the beamformer chain.
    destination_port = 4660
    tile_routes = []
    for tile_id in range(num_tiles):
        routes = []
        for core_id in range(2):
            if tile_id == num_tiles - 1:
                entry_routes = {
                    0: (csp_ingest_ip, csp_ingest_port),
                    1: (csp_ingest_ip, csp_ingest_port),
                }
            else:
                next_tile_ip = str(sdn_base + 2 * tile_id + 2 + core_id)
                entry_routes = {
                    0: (next_tile_ip, destination_port),
                    1: (next_tile_ip, destination_port + 2),
                }
            for arp_table_entry, (ip, port) in entry_routes.items():
                routes.append(
                    {
                        "core_id": core_id,
                        "arp_table_entry": arp_table_entry,
                        "destination_ip": ip,
                        "destination_port": port,
                    }
                )
        tile_routes.append(routes)
    return tile_routes


@pytest.fixture(name="mock_tile_device_proxies")
def mock_tile_device_proxies_fixture(
    mock_tile_builder: Callable[..., unittest.mock.Mock],
    num_tiles: int,
    station_id: int,
    beamformer_routes: list[list[dict[str, Any]]],
) -> list[unittest.mock.Mock]:
    """
    Fixture that provides a list of mock MccsTile devices.

    Every tile is pre-configured with the expected beamformer routes so that
    _validate_beamformer_daisy_chain and _validate_tile_data_routing validate
    immediately on subscription.

    :param mock_tile_builder: builder for mock Tiles
    :param num_tiles: the number of tiles to make mocks of
    :param station_id: the stationID fixture used to populate the
        device_property
    :param beamformer_routes: the expected 40G core configurations of
        each tile.

    :return: a list of mock MccsTile devices.
    """
    mocks = []
    for i in range(num_tiles):
        mock = mock_tile_builder(TileId=[i + 1], StationID=[station_id])
        mock.configure_mock(fortyGbCoreConfigurations=json.dumps(beamformer_routes[i]))
        mocks.append(mock)
    return mocks


@pytest.fixture(name="patched_sps_station_device_class")
def patched_sps_station_device_class_fixture() -> type[SpsStation]:
    """
    Return a station device class patched with extra methods for testing.

    :return: a station device class patched with extra methods for
        testing.
    """

    class PatchedSpsStationDevice(SpsStation):  # pylint: disable=too-many-ancestors
        """
        SpsStation patched with extra commands for testing purposes.

        The extra commands allow us to mock the receipt of a state
        change event from subservient subrack devices.
        """

        @command()
        def MockSubracksOff(self: PatchedSpsStationDevice) -> None:
            """
            Mock all subracks being turned off.

            Make the station device think it has received state change
            event from its subracks, indicating that the subracks are
            now OFF.
            """
            for name in self.component_manager._subrack_proxies:
                self.component_manager._subrack_state_changed(
                    name, power=PowerState.OFF
                )

            for name in self.component_manager._tile_proxies:
                self.component_manager._tile_state_changed(
                    name, power=PowerState.NO_SUPPLY
                )

        @command()
        def MockSubracksOn(self: PatchedSpsStationDevice) -> None:
            """
            Mock all subracks being turned on.

            Make the station device think it has received state change
            event from its subracks, indicating that the subracks are
            now ON.
            """
            for name in self.component_manager._subrack_proxies:
                self.component_manager._subrack_state_changed(name, power=PowerState.ON)

        @command()
        def MockTilesOff(self: PatchedSpsStationDevice) -> None:
            """
            Mock all tiles being turned off.

            Make the station device think it has received state change
            event from its tiles, indicating that the tiles are now OFF.
            """
            for idx, name in enumerate(self.component_manager._tile_proxies):
                self.component_manager._tile_state_changed(name, power=PowerState.OFF)
                self.component_manager._on_tile_attribute_change(
                    idx,
                    "tileprogrammingstate",
                    "Off",
                    tango.AttrQuality.ATTR_VALID,
                )

        @command()
        def MockTilesOn(self: PatchedSpsStationDevice) -> None:
            """
            Mock all tiles being turned on.

            Make the station device think it has received state change
            event from its tiles, indicating that the tiles are now ON.
            """
            for name in self.component_manager._tile_proxies:
                self.component_manager._tile_state_changed(name, power=PowerState.ON)

        @command()
        def MockSubdeviceHealth(self: PatchedSpsStationDevice, argin: str) -> None:
            """
            Mock a subdevice health change.

            :param argin: A json string with the device trl and new health.

            Make the station device think it has received a health change
            event from a subdevice.
            """
            argin_dict = json.loads(argin)
            device = argin_dict["device"]
            health = HealthState(argin_dict["health"])
            self._rollup_health_changed(source=device, health=health)

        @command()
        def MockCalibrationDataReceived(
            self: PatchedSpsStationDevice, argin: int
        ) -> None:
            """
            Mock calibration data received for a channel.

            Make the station device think it has received calibration data
            after a send data samples. Each call uses a new file name, so
            calling it twice for the same channel mocks DAQ reporting the
            same channel twice.

            :param argin: the channel the mocked data is for.
            """
            base_dir = "/product/eb-mvp01-20250314-00005/ska-low-mccs/5/correlator_data"
            file_name = (
                f"/correlation_burst_{argin}_20250314_58668_{time.time_ns()}.hdf5"
            )
            self.component_manager._lmc_daq_state_changed(
                self.component_manager._active_calibration_daq_trl,
                dataReceivedResult=(
                    "correlator",
                    json.dumps({"file_name": base_dir + file_name}),
                ),
            )

        @command()
        def MockBeamformerTableChange(
            self: PatchedSpsStationDevice, argin: str
        ) -> None:
            """
            Mock a change in tile beamformerTable.

            :param argin: contains the tile id we are mocking a change for
                and the value

            Mock a puched change event from a tile.
            """
            args = json.loads(argin)
            self.component_manager._on_tile_attribute_change(
                args["tile_id"],
                "beamformertable",
                np.array(args["value"]),
                tango.AttrQuality.ATTR_VALID,
            )

        @command()
        def MockTileProgrammingStateChange(
            self: PatchedSpsStationDevice, argin: str
        ) -> None:
            """
            Mock a change in tile programming state.

            :param argin: contains the tile id we are mocking a change for
                and the value

            Mock a puched change event from a tile.
            """
            args = json.loads(argin)
            self.component_manager._on_tile_attribute_change(
                args["tile_id"],
                "tileprogrammingstate",
                args["value"],
                tango.AttrQuality.ATTR_VALID,
            )

        @command(dtype_in="DevString")
        def MockTileFortyGbCoreConfigurationsChange(
            self: PatchedSpsStationDevice, argin: str
        ) -> None:
            """
            Mock a tile reporting its 40G core configurations.

            :param argin: JSON with tile_id and value, the core
                configurations.
            """
            args = json.loads(argin)
            self.component_manager._on_tile_attribute_change(
                args["tile_id"],
                "fortygbcoreconfigurations",
                json.dumps(args["value"]),
                tango.AttrQuality.ATTR_VALID,
            )

        @command(dtype_in="DevString")
        def MockTileFlaggedCountChange(
            self: PatchedSpsStationDevice, argin: str
        ) -> None:
            """
            Mock a tile reporting its beamformer flagged packet counts.

            :param argin: JSON with tile_id, fpga0_count, fpga1_count.
            """
            args = json.loads(argin)
            for attr, key in (
                (
                    "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0",
                    "fpga0_count",
                ),
                (
                    "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1",
                    "fpga1_count",
                ),
            ):
                self.component_manager._on_tile_attribute_change(
                    args["tile_id"],
                    attr,
                    args[key],
                    tango.AttrQuality.ATTR_VALID,
                )

        @command(dtype_in="DevString")
        def MockComponentStateChange(self: PatchedSpsStationDevice, argin: str) -> None:
            """
            Mock the component manager reporting a change of state.

            :param argin: JSON of the keyword arguments to the component
                state callback, e.g. {"ppsDelaySpread": 10}.
            """
            self._component_state_changed(**json.loads(argin))

        @command(dtype_in="DevLong")
        def MockTileCommunicationLost(
            self: PatchedSpsStationDevice, argin: int
        ) -> None:
            """
            Mock the station losing communication with a single tile.

            :param argin: the logical id of the tile.
            """
            fqdn = list(self.component_manager._tile_proxies)[argin]
            self.component_manager._device_communication_state_changed(
                fqdn, CommunicationStatus.NOT_ESTABLISHED
            )

    return PatchedSpsStationDevice


@pytest.fixture(name="antenna_uri")
def antenna_uri_fixture() -> list[str]:
    """
    Return a uri for antenna data.

    :returns: A URI for antenna data.
    """
    return [
        "gitlab://gitlab.com/ska-telescope/ska-low-aavs3?a7d76d9f#tmdata",
        "instrument/mccs-configuration/aavs3.yaml",
    ]


class ErrorTest(TpmSelfCheckTest):
    """Test class for test that errors."""

    def test(self: ErrorTest) -> None:
        """This test will raise a KeyError."""
        my_dictionary = {"key1": 1, "key2": 2}
        assert "key1" in my_dictionary

        # Oh no!
        _ = my_dictionary["key3"]

    def check_requirements(self: TpmSelfCheckTest) -> tuple[bool, str]:
        """
        Strip engineering mode requirements for testing.

        :returns: True
        """
        return (True, "Not test requirements")


class PassTest(TpmSelfCheckTest):
    """Test class for test that passes."""

    def test(self: PassTest) -> None:
        """This test will pass."""
        my_dictionary = {"key1": 1, "key2": 2}
        assert "key1" in my_dictionary
        assert "key2" in my_dictionary

    def check_requirements(self: TpmSelfCheckTest) -> tuple[bool, str]:
        """
        Strip engineering mode requirements for testing.

        :returns: True
        """
        return (True, "Not test requirements")


class FailTest(TpmSelfCheckTest):
    """Test class for test that fails."""

    def test(self: FailTest) -> None:
        """This test will fail."""
        my_dictionary = {"key1": 1, "key2": 2}
        assert "key1" in my_dictionary
        assert "key2" in my_dictionary
        assert "key3" in my_dictionary

    def check_requirements(self: TpmSelfCheckTest) -> tuple[bool, str]:
        """
        Strip engineering mode requirements for testing.

        :returns: True
        """
        return (True, "Not test requirements")


class BadRequirementsTest(TpmSelfCheckTest):
    """Test class for test which we fail to meet requirements of."""

    def test(self: BadRequirementsTest) -> None:
        """This test won't be run."""
        my_dictionary = {"key1": 1, "key2": 2}
        assert "key1" in my_dictionary
        assert "key2" in my_dictionary

    def check_requirements(self: BadRequirementsTest) -> tuple[bool, str]:
        """
        Unreasonable test requirements which we won't meet.

        :returns: False as we don't meet the requirements.
        """
        if len(self.tile_trls) < 20:
            return (False, "For some reason this test wants 20 tiles")
        return (True, "Damn you really have 20 tiles?")


@pytest.fixture(name="station_self_check_manager")
def station_self_check_manager_fixture(
    test_context: None,
    logger: logging.Logger,
) -> SpsStationSelfCheckManager:
    """
    Return a station self check manager with patched example tests.

    :param test_context: a Tango test context running the required
        mock subservient devices.
    :param logger: logger for use in the tests.

    :returns: a station self check manager with patched example tests.
    """
    tile_trls = [get_tile_name(1)]
    subrack_trls = [get_subrack_name(1)]
    mock_component_manager = unittest.mock.Mock()
    station_self_check_manager = SpsStationSelfCheckManager(
        component_manager=mock_component_manager,
        logger=logger,
        tile_trls=tile_trls,
        subrack_trls=subrack_trls,
        daq_trl="",
        wren_trl="",
    )
    # Jank to get around https://github.com/python/mypy/issues/3115 and
    # https://github.com/python/mypy/issues/16509
    tpm_tests_1 = [
        tpm_test(
            component_manager=mock_component_manager,
            logger=logger,
            tile_trls=list(tile_trls),
            subrack_trls=list(subrack_trls),
            daq_trl="",
            wren_trl="",
        )
        for tpm_test in [
            PassTest,
            FailTest,
        ]
    ]
    tpm_tests_2 = [
        tpm_test(
            component_manager=mock_component_manager,
            logger=logger,
            tile_trls=list(tile_trls),
            subrack_trls=list(subrack_trls),
            daq_trl="",
            wren_trl="",
        )
        for tpm_test in [
            ErrorTest,
            BadRequirementsTest,
        ]
    ]
    tpm_tests = tpm_tests_1 + tpm_tests_2
    station_self_check_manager._tpm_test_names = [
        tpm_test.__class__.__name__ for tpm_test in tpm_tests
    ]
    station_self_check_manager._tpm_tests = {
        tpm_test.__class__.__name__: tpm_test for tpm_test in tpm_tests
    }
    return station_self_check_manager
