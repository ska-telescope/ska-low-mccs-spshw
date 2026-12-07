# pylint: disable=too-many-lines
#
# -*- coding: utf-8 -*
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""This module contains integration tests of tile-subrack interactions in MCCS."""

from __future__ import annotations

import gc
import json
import time
import unittest
from typing import Any

import numpy as np
import pytest
import tango
from ska_control_model import AdminMode, PowerState, ResultCode
from ska_tango_testing.mock.tango import MockTangoEventCallbackGroup

from ska_low_mccs_spshw.tile import TileComponentManager, TileSimulator
from ska_low_mccs_spshw.time_utils import str_from_float_epoch_utc_time
from tests.test_tools import (
    LRCManager,
    execute_lrc_to_completion,
    wait_for_completed_command_to_clear_from_queue,
)

# TODO: Weird hang-at-garbage-collection bug
gc.disable()

RFC_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


@pytest.fixture(name="change_event_callbacks")
def change_event_callbacks_fixture() -> MockTangoEventCallbackGroup:
    """
    Return a dictionary of callables to be used as Tango change event callbacks.

    :return: a dictionary of callables to be used as tango change event
        callbacks.
    """
    return MockTangoEventCallbackGroup(
        "subrack_state",
        "subrack_result",
        "subrack_tpm_power_state",
        "tile_state",
        "tile_lrc_queue",
        "tile_lrc_executing",
        "tile_lrc_finished",
        "tile_programming_state",
        "pps_present",
        "preadu_levels",
        "track_lrc_command",
        "generic_health_attribute",
        timeout=7.0,
    )


@pytest.fixture(name="tile_subs")
def tile_subs_fixture() -> list[int]:
    """
    Return a list to hold subscriptions for tile.

    :return: an empty list.
    """
    return []


@pytest.fixture(name="subrack_subs")
def subrack_subs_fixture() -> list[int]:
    """
    Return a list to hold subscriptions for subrack.

    :return: an empty list.
    """
    return []


# pylint: disable=too-few-public-methods
class TestSubrackTileIntegration:
    """Integration test cases for a SPS station with subservient subrack and tile."""

    def test_communication(
        self: TestSubrackTileIntegration,
        subrack_device: tango.DeviceProxy,
        tile_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
    ) -> None:
        """
        Test the integration of tile within subrack.

        Test that:

        * when MccsTile is turned on, the subrack supplies power to the
          TPM
        * when MccsTile is turned off, the subrack denies power to the
          TPM

        :param subrack_device: the subrack Tango device under test.
        :param tile_device: the tile Tango device under test.
        :param tile_simulator: The mocked tile_simulator
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        """
        assert subrack_device.adminMode == AdminMode.OFFLINE
        assert tile_device.adminMode == AdminMode.OFFLINE

        # Since the subrack device is in adminMode OFFLINE,
        # it is not even trying to monitor and control its subrack,
        # so it reports its state as DISABLE,
        # and its TPM power states as UNKNOWN.
        subrack_device.subscribe_event(
            "state",
            tango.EventType.CHANGE_EVENT,
            change_event_callbacks["subrack_state"],
        )
        change_event_callbacks["subrack_state"].assert_change_event(
            tango.DevState.DISABLE
        )

        subrack_device.subscribe_event(
            "tpm1PowerState",
            tango.EventType.CHANGE_EVENT,
            change_event_callbacks["subrack_tpm_power_state"],
        )
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.UNKNOWN
        )

        # Since the tile device is in adminMode OFFLINE,
        # it is not even trying to monitor and control its subrack,
        # so it reports its state as DISABLE.
        tile_device.subscribe_event(
            "state",
            tango.EventType.CHANGE_EVENT,
            change_event_callbacks["tile_state"],
        )

        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.DISABLE)
        change_event_callbacks["tile_state"].assert_not_called()

        tile_simulator.mock_off()
        tile_device.adminMode = AdminMode.ONLINE

        # Before the tile device tries to connect with its TPM,
        # it needs to find out from its subrack whether the TPM is even turned on.
        # So it subscribes to change events from its subrack's corresponding
        # TPM power state attribute.
        # The subrack reports that the TPM power state is UNKNOWN,
        # so the tile remains in UNKNOWN state.
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.UNKNOWN)
        change_event_callbacks["tile_state"].assert_not_called()

        subrack_device.adminMode = AdminMode.ONLINE

        # The subrack device tries to establish a connection to its upstream power
        # supply device.
        # Until this connection is established, it is in UNKNOWN state.
        change_event_callbacks["subrack_state"].assert_change_event(
            tango.DevState.UNKNOWN
        )

        # Once the subrack device is connected to its subrack,
        # it transitions to ON state.
        # It is also now in a position to report on whether its TPMs are on or off.
        change_event_callbacks["subrack_state"].assert_change_event(tango.DevState.ON)
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.OFF
        )

        # The tile device receives the same event,
        # so it transitions to OFF state.
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.OFF)

        lrc_callaback_keys = [
            "tile_lrc_queue",
            "tile_lrc_executing",
            "tile_lrc_finished",
        ]
        tile_lrc_manager = LRCManager(
            tile_device, change_event_callbacks, lrc_callaback_keys
        )
        tile_lrc_manager.run_command("On")
        tile_lrc_manager.assert_command_queued()
        tile_lrc_manager.assert_command_in_progress()

        # The tile device tells the subrack device
        # to tell its subrack to power on its TPM.
        # This is done, and the subrack device detects that the TPM is now on.
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.ON
        )

        # The tile device receives this event too.
        # TODO: it transitions straight to ON without going through UNKNOWN. Why?
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.ON)

        tile_lrc_manager.assert_command_finished(
            "COMPLETED", ResultCode.OK, "Command executed to completion."
        )
        # Now let's turn it off.
        _ = tile_device.Off()

        # The tile device tells the subrack device
        # to tell its subrack to power off its TPM.
        # This is done. The subrack device detects that the TPM is now off.
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.OFF
        )

        # The tile device receives this event too. It transitions to OFF.
        # Lookahead for a FAULT and ON left from On, and a FAULT before OFF.
        change_event_callbacks["tile_state"].assert_change_event(
            tango.DevState.OFF, lookahead=4, consume_nonmatches=True
        )

        # Now we power on the TPM using the subrack,
        # to check that the tile response is responsible to "spontaneous" changes.
        _ = subrack_device.PowerOnTpm(1)

        # The subrack device tells the subrack to turn the TPM on. It does so.
        # The subrack device detects that the TPM is on.
        tile_simulator.mock_on()
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.ON
        )

        # The TPM may become connectable before the MccsSubrack device has fired a
        # change event. When the TPM is connectable and MccsSubrack reports
        # its power as anything but ON we are in a fault state (this is inconsistent).
        # As a result when connecting we transition to ON showing we can CONNECT,
        # followed by FAULT because of the transient inconsistency in state.
        # Finally when the state becomes consistent and we will transition back to ON.
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.ON)
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.FAULT)
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.ON)

        # Now we power off all the TPMs using the subrack,
        # to check that the tile response is responsible to "spontaneous" changes.
        _ = subrack_device.PowerDownTpms()

        # The subrack device tells the subrack to turn all the TPMs off.
        # It does so. The subrack device detects that the TPM is off.
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.OFF
        )

        # The tile device receives this event too. It transitions to OFF.
        # Same race as above: transient FAULT may fire before OFF.
        change_event_callbacks["tile_state"].assert_change_event(
            tango.DevState.OFF, lookahead=2, consume_nonmatches=True
        )


class TestMccsTileTpmDriver:
    """This class is for testing the MccsTile using the TileSimulator."""

    # pylint: disable=too-many-arguments
    def setup_devices(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        subrack_device: tango.DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
    ) -> None:
        """
        Set devices in a commonly desired state.

        Consider generalising this to expand for different setups.

        # FINAL_CONFIGURATION
        tile_device.adminMode == AdminMode.ONLINE
        tile_device.state == tango.DevState.ON
        subrack_device.adminMode == AdminMode.ONLINE
        subrack_device.state == tango.DevState.ON

        :param subrack_device: the subrack Tango device under test.
        :param tile_device: the tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        assert subrack_device.adminMode == AdminMode.OFFLINE
        assert tile_device.adminMode == AdminMode.OFFLINE

        # There used to be an assertion on DAQ which took about 1 second here.
        # Without it, the subsequent event for MccsTile going to UNKNOWN is never fired
        # even though it does move to that state.
        # This only happens in the pipeline, and even then only intermittently.
        # I reckon its something to do with resourcing, when I reduce the nof concurrent
        # executing tests from 16 to 8 it happens less regularly, but still happens.
        # With this sleep it never happens, c'est la vie.
        time.sleep(1)

        # Since the subrack device is in adminMode OFFLINE,
        # it is not even trying to monitor and control its subrack,
        # so it reports its state as DISABLE,
        # and its TPM power states as UNKNOWN.
        subrack_subs.append(
            subrack_device.subscribe_event(
                "state",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["subrack_state"],
            )
        )
        change_event_callbacks["subrack_state"].assert_change_event(
            tango.DevState.DISABLE
        )

        subrack_subs.append(
            subrack_device.subscribe_event(
                "tpm1PowerState",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["subrack_tpm_power_state"],
            )
        )
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.UNKNOWN
        )

        # Since the tile device is in adminMode OFFLINE,
        # it is not even trying to monitor and control its TPM,
        # so it reports its state as DISABLE.
        tile_subs.append(
            tile_device.subscribe_event(
                "state",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["tile_state"],
            )
        )
        tile_subs.append(
            tile_device.subscribe_event(
                "tileProgrammingState",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["tile_programming_state"],
            )
        )
        change_event_callbacks["tile_programming_state"].assert_change_event("Unknown")
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.DISABLE)
        tile_simulator.mock_off()
        tile_device.adminMode = AdminMode.ONLINE

        # Before the tile device tries to connect with its TPM,
        # it needs to find out from its subrack whether the TPM is even turned on.
        # So it subscribes to change events from its subrack's corresponding
        # TPM power state attribute.
        # The subrack reports that the TPM power state is UNKNOWN,
        # so the tile remains in UNKNOWN state.
        change_event_callbacks["tile_state"].assert_change_event(
            tango.DevState.UNKNOWN, 2
        )
        change_event_callbacks["tile_state"].assert_not_called()
        subrack_device.adminMode = AdminMode.ONLINE

        # The subrack device tries to establish a connection to its upstream power
        # supply device.
        # Until this connection is established, it is in UNKNOWN state.
        change_event_callbacks["subrack_state"].assert_change_event(
            tango.DevState.UNKNOWN
        )

        # Once the subrack device is connected to its subrack,
        # it transitions to ON state.
        # It is also now in a position to report on whether its TPMs are on or off.
        change_event_callbacks["subrack_state"].assert_change_event(tango.DevState.ON)
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.OFF
        )

        # The tile device receives the same event,
        # so it transitions to OFF state.
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.OFF)

        # Now the tile device can turn its TPM on,
        # but first let's subscribe to change events on command status,
        # so that we can track the status of the command

        lrc_callaback_keys = [
            "tile_lrc_queue",
            "tile_lrc_executing",
            "tile_lrc_finished",
        ]
        tile_lrc_manager = LRCManager(
            tile_device, change_event_callbacks, lrc_callaback_keys
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Off", lookahead=2, consume_nonmatches=True
        )
        tile_lrc_manager.run_command("On")
        tile_lrc_manager.assert_command_queued()
        tile_lrc_manager.assert_command_in_progress()

        change_event_callbacks["tile_programming_state"].assert_change_event(
            "NotProgrammed", lookahead=10, consume_nonmatches=True
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Programmed"
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Initialised"
        )
        # The tile starts acquisition at the end of initialisation.
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Synchronised"
        )
        # check that the fpga time is moving.
        initial_time = tile_device.GetFpgaUnixTime()[0]
        sleep_time = 2.5
        time.sleep(sleep_time)
        final_time = tile_device.GetFpgaUnixTime()[0]

        assert (final_time - initial_time) >= int(sleep_time)

        # The tile device tells the subrack device
        # to tell its subrack to power on its TPM.
        # This is done, and the subrack device detects that the TPM is now on.
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.ON
        )

        # The tile device receives this event too.
        # TODO: it transitions straight to ON without going through UNKNOWN. Why?
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.ON)

        tile_lrc_manager.assert_command_finished(
            "COMPLETED", ResultCode.OK, "Command executed to completion."
        )

        wait_for_completed_command_to_clear_from_queue(tile_device)
        wait_for_completed_command_to_clear_from_queue(subrack_device)

    def test_start_acquisition(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        subrack_device: tango.DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
    ) -> None:
        """
        Test StartAcquisition.

        :param subrack_device: the subrack Tango device under test.
        :param tile_device: the tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )
        assert tile_device.tileprogrammingstate == "Synchronised"
        delay_time = 2  # seconds
        # TODO: Using an int() has to be done so that, when it's used,
        # TODO: this timestamp doesn't get rounded up (there is a call
        # TODO: to ceil)
        start_time = str_from_float_epoch_utc_time(int(time.time()) + delay_time)
        [[result_code], [message]] = tile_device.StartAcquisition(
            json.dumps({"start_time": start_time})
        )
        assert result_code == ResultCode.QUEUED
        assert "StartAcquisition" in message.split("_")[-1]

        initial_frame = tile_device.currentFrame
        sleep_time = delay_time + 0.5  # seconds
        time.sleep(sleep_time)
        final_frame = tile_device.currentFrame
        assert final_frame > initial_frame

        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    def test_send_data_samples(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        subrack_device: tango.DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
    ) -> None:
        """
        Test SendDataSamples once the tile has synchronised.

        :param subrack_device: the subrack Tango device under test.
        :param tile_device: the tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )
        [[_], [command_id]] = tile_device.SendDataSamples(
            json.dumps({"data_type": "raw"})
        )
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    def test_configure_40g_core(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        subrack_device: tango.DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
    ) -> None:
        """
        Test for configuring the 40G cores.

        :param subrack_device: the subrack Tango device under test.
        :param tile_device: the tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )

        config = {
            "core_id": 1,
            "arp_table_entry": 0,
            "source_ip": "10.0.0.98",
            "destination_ip": "10.0.0.99",
        }

        tile_device.Configure40GCore(json.dumps(config))

        arg = {
            "core_id": 1,
            "arp_table_entry": 0,
        }
        time.sleep(1)
        result_str = tile_device.Get40GCoreConfiguration(json.dumps(arg))
        result = json.loads(result_str)
        # check is a subset
        assert config.items() <= result.items()
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    def test_configure_40g_core_with_bad_configuration(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        subrack_device: tango.DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
    ) -> None:
        """
        Test for Configure40gCore unhappy case.

        :param subrack_device: the subrack Tango device under test.
        :param tile_device: the tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )

        # Load a bad configuration.
        bad_config = {
            "core_id": 4,
            "arp_table_entry": 0,
            "source_ip": "10.0.0.98",
            "destination_ip": "10.0.0.99",
        }

        tile_device.Configure40GCore(json.dumps(bad_config))

        arg = {
            "core_id": 4,
            "arp_table_entry": 0,
        }
        with pytest.raises(
            tango.DevFailed,
            match="ValueError: Invalid core id or arp table id specified",
        ):
            tile_device.Get40GCoreConfiguration(json.dumps(arg))
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    def test_configure_beamformer(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        subrack_device: tango.DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
    ) -> None:
        """
        Test for configuring the beamformer.

        Note: This is a very basic test testing the happy case.
        consider unhappy cases and more complex scenarios.

        :param subrack_device: the subrack Tango device under test.
        :param tile_device: the tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )

        tile_device.ConfigureStationBeamformer(
            json.dumps(
                {
                    "start_channel": 2,
                    "n_channels": 8,
                    "is_first": True,
                    "is_last": False,
                }
            )
        )

        table = list(tile_device.beamformerTable)
        expected = [2, 0, 0, 0, 0, 0, 0] + [0, 0, 0, 0, 0, 0, 0] * 47
        assert table == expected
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    def test_preadu_levels(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        subrack_device: tango.DeviceProxy,
        tile_component_manager: TileComponentManager,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
    ) -> None:
        """
        Test the preadu_levels.

        :param subrack_device: the subrack Tango device under test.
        :param tile_device: the tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param tile_component_manager: A component manager.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )
        initial_level = tile_device.preadulevels
        tile_subs.append(
            tile_device.subscribe_event(
                "preaduLevels",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["preadu_levels"],
            )
        )
        change_event_callbacks["preadu_levels"].assert_change_event(
            initial_level.tolist()
        )

        final_level = [i + 1.00 for i in initial_level]
        tile_device.preadulevels = final_level
        change_event_callbacks["preadu_levels"].assert_change_event(final_level)

        # TANGO returns a ndarray.
        assert tile_device.preadulevels.tolist() == final_level  # type: ignore

        # Test rounding. Hardware founds down to 0.25 precision.
        requested_preadu = [1.24] * 32
        expected_preadu = [1.00] * 32
        tile_device.preadulevels = requested_preadu
        change_event_callbacks["preadu_levels"].assert_change_event(expected_preadu)
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    def test_pps_present(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        subrack_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
    ) -> None:
        """
        Test alarm is raised when pps is disconnected.

        This tests from the TileSimulator to the Tango interface.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param subrack_device: the subrack Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )
        tile_subs.append(
            tile_device.subscribe_event(
                "timing_pps_present",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["pps_present"],
            )
        )
        # lookahead of due to potential to subscribe before first poll or after.
        change_event_callbacks["pps_present"].assert_change_event(
            True, lookahead=2, consume_nonmatches=True
        )
        assert (
            tile_device.read_attribute("timing_pps_present").quality
            == tango.AttrQuality.ATTR_VALID
        )
        tile_simulator._tile_health_structure["timing"]["pps"]["present"] = False

        change_event_callbacks["pps_present"].assert_change_event(False)
        assert (
            tile_device.read_attribute("timing_pps_present").quality
            == tango.AttrQuality.ATTR_ALARM
        )
        assert tile_device.state() == tango.DevState.ALARM
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    # pylint: disable=too-many-arguments
    def test_pps_delay(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        subrack_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        tile_component_manager: TileComponentManager,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
    ) -> None:
        """
        Test alarm is raised when pps is disconnected.

        This tests from the TileSimulator to the Tango interface.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param subrack_device: the subrack Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param tile_component_manager: A component manager.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )

        # set a pps Correction to apply
        tile_under_test_pps_delay = 12

        tile_device.ppsDelayCorrection = tile_under_test_pps_delay

        # This pps delay correction is only applied during initialisation.
        execute_lrc_to_completion(tile_device, "Initialise", None)

        request_provider = tile_component_manager._request_provider
        assert request_provider is not None
        request_provider.get_request = (  # type: ignore[method-assign]
            unittest.mock.Mock(return_value="PPS_DELAY_CORRECTION")
        )
        time.sleep(0.3)
        final_corrections = tile_device.ppsDelayCorrection

        assert np.array_equal(final_corrections, tile_under_test_pps_delay)
        # assert tile_device.timing_pps_delay == tile_under_test_pps_delay
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    # pylint: disable=too-many-arguments
    @pytest.mark.parametrize(
        ("attribute", "initial_value", "alarm_value"),
        [
            (
                "temperatures_fpga0",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["FPGA0"],
                99.0,
            ),
            (
                "temperatures_fpga1",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["FPGA1"],
                99.0,
            ),
            (
                "temperatures_board",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["board"],
                96.0,
            ),
            (
                "timing_pps_present",
                TileSimulator.TILE_MONITORING_POINTS["timing"]["pps"]["present"],
                False,
            ),
        ],
    )
    def test_health_attributes_alarms(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        tile_component_manager: TileComponentManager,
        tile_simulator: TileSimulator,
        subrack_device: tango.DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
        attribute: str,
        initial_value: Any,
        alarm_value: Any,
    ) -> None:
        """
        Test alarm is raised when attribute goes out of alarm threshold.

        This tests will check that when we set alarming values in the backend
        TileSimulator and force a poll the attribute corresponding to this will
        go into ALARM and the MccsTile device will go into ALARM.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_component_manager: A component manager.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param subrack_device: the subrack Tango device under test.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param attribute: the name of the health attribute
        :param initial_value: the value that the TileSimulator initially has for this
            attribute
        :param alarm_value: A value that should raise an ALARM
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )

        # sleep to allow a poll
        time.sleep(1)

        tile_subs.append(
            tile_device.subscribe_event(
                attribute,
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["generic_health_attribute"],
            )
        )
        change_event_callbacks["generic_health_attribute"].assert_change_event(
            initial_value
        )

        assert (
            tile_device.read_attribute(attribute).quality
            == tango.AttrQuality.ATTR_VALID
        )

        tile_subs.append(
            tile_device.subscribe_event(
                "state",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["tile_state"],
            )
        )
        # setup_devices can leave a transient FAULT and a second ON queued
        # from the On command, ahead of the event for this subscription.
        change_event_callbacks["tile_state"].assert_change_event(
            tango.DevState.ON, lookahead=3, consume_nonmatches=True
        )

        # Set the alarming value in backend TileSimulator
        tile_device.SetHealthStructureInBackend(json.dumps({attribute: alarm_value}))

        # Lookahead of 2 due to change to attribute_from_signal. We now push the
        # value to client on first subscription and first call to push_change_event.
        # before we prevented a push when the value was unchanged. Now we are making use
        # of TANGO detection rather than our own now deprecated AttributeManager
        # (hence we are now exposing the Tango way change events are sent.)
        change_event_callbacks["generic_health_attribute"].assert_change_event(
            alarm_value, lookahead=2, consume_nonmatches=True
        )

        assert (
            tile_device.read_attribute(attribute).quality
            == tango.AttrQuality.ATTR_ALARM
        )
        assert tile_device.state() == tango.DevState.ALARM
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    # pylint: disable=too-many-arguments
    @pytest.mark.parametrize(
        ("attribute", "initial_value", "alarm_value"),
        [
            (
                "temperatures_fpga0",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["FPGA0"],
                97.0,
            ),
            (
                "temperatures_fpga1",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["FPGA1"],
                97.0,
            ),
            (
                "temperatures_board",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["board"],
                96.0,
            ),
        ],
    )
    def test_self_shutdown(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        subrack_device: tango.DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
        attribute: str,
        initial_value: Any,
        alarm_value: Any,
    ) -> None:
        """
        Test alarm is raised when attribute goes out of alarm threshold.

        This tests will check that when we set alarming values in the backend
        TileSimulator and force a poll the attribute corresponding to this will
        go into ALARM and the MccsTile device will go into ALARM.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param subrack_device: the subrack Tango device under test.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param attribute: the name of the health attribute
        :param initial_value: the value that the TileSimulator initially has for this
            attribute
        :param alarm_value: A value that should raise an ALARM
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )

        tile_subs.append(
            tile_device.subscribe_event(
                attribute,
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["generic_health_attribute"],
            )
        )
        change_event_callbacks["generic_health_attribute"].assert_change_event(
            initial_value
        )

        assert (
            tile_device.read_attribute(attribute).quality
            == tango.AttrQuality.ATTR_VALID
        )

        tile_subs.append(
            tile_device.subscribe_event(
                "state",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["tile_state"],
            )
        )
        # setup_devices can leave a transient FAULT and a second ON queued
        # from the On command, ahead of the event for this subscription.
        change_event_callbacks["tile_state"].assert_change_event(
            tango.DevState.ON, lookahead=3, consume_nonmatches=True
        )

        tile_subs.append(
            tile_device.subscribe_event(
                "tileprogrammingstate",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["tile_programming_state"],
            )
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Synchronised", lookahead=2
        )

        # Set the alarming value in backend TileSimulator
        tile_device.SetHealthStructureInBackend(json.dumps({attribute: alarm_value}))

        # sleep to allow a poll

        change_event_callbacks["generic_health_attribute"].assert_change_event(
            alarm_value
        )

        assert (
            tile_device.read_attribute(attribute).quality
            == tango.AttrQuality.ATTR_ALARM
        )

        # Confirm that the subrack reports the TPM is OFF.
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.OFF
        )
        # Temperature attributes have a soft shutdown.
        # After overheating the Tile will turn off the port
        # and report the Power as OFF.
        # Lookahead of 2 because an intermediate state event can arrive
        # before OFF, as in test_setting_shutdown_temperatures.
        change_event_callbacks["tile_state"].assert_change_event(
            tango.DevState.OFF, lookahead=3
        )
        assert tile_device.state() == tango.DevState.OFF
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    # pylint: disable=too-many-arguments
    @pytest.mark.parametrize(
        ("attribute", "initial_value", "threshold_method"),
        [
            (
                "temperatures_fpga0",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["FPGA0"],
                "temperatures_fpga0Thresholds",
            ),
            (
                "temperatures_fpga1",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["FPGA1"],
                "fpga2TemperatureThresholds",
            ),
            (
                "temperatures_board",
                TileSimulator.TILE_MONITORING_POINTS["temperatures"]["board"],
                "boardTemperatureThresholds",
            ),
        ],
    )
    def test_setting_shutdown_temperatures(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        subrack_device: tango.DeviceProxy,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
        attribute: str,
        initial_value: Any,
        threshold_method: str,
    ) -> None:
        """
        Test alarm is raised when attribute goes out of alarm threshold.

        This tests will check that when we set alarming values in the backend
        TileSimulator and force a poll the attribute corresponding to this will
        go into ALARM and the MccsTile device will go into ALARM.

        :param tile_device: fixture that provides a
            :py:class:`tango.DeviceProxy` to the device under test, in a
            :py:class:`tango.test_context.DeviceTestContext`.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param subrack_device: the subrack Tango device under test.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param attribute: the name of the health attribute
        :param initial_value: the value that the TileSimulator initially has for this
            attribute
        :param threshold_method: the method to read and write temperature thresholds.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )
        tile_subs.append(
            tile_device.subscribe_event(
                attribute,
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["generic_health_attribute"],
            )
        )
        change_event_callbacks["generic_health_attribute"].assert_change_event(
            initial_value
        )

        assert (
            tile_device.read_attribute(attribute).quality
            == tango.AttrQuality.ATTR_VALID
        )

        tile_subs.append(
            tile_device.subscribe_event(
                "state",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["tile_state"],
            )
        )
        # setup_devices can leave a transient FAULT and a second ON queued
        # from the On command, ahead of the event for this subscription.
        change_event_callbacks["tile_state"].assert_change_event(
            tango.DevState.ON, lookahead=3, consume_nonmatches=True
        )

        tile_subs.append(
            tile_device.subscribe_event(
                "tileprogrammingstate",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["tile_programming_state"],
            )
        )
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Synchronised", lookahead=2
        )

        # Set a max threshold below current temperature
        less_than_initial_value = initial_value - 1

        tile_device.SetAttributeThresholds(
            json.dumps({attribute: {"max_alarm": str(less_than_initial_value)}})
        )

        assert (
            tile_device.read_attribute(attribute).quality
            == tango.AttrQuality.ATTR_ALARM
        )

        tile_device.SetHealthStructureInBackend(
            json.dumps({attribute: less_than_initial_value + 2})
        )

        # Confirm that the subrack reports the TPM is OFF.
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.OFF
        )
        # Temperature attributes have a soft shutdown.
        # After overheating the Tile will turn off the port
        # and report the Power as OFF.
        change_event_callbacks["tile_state"].assert_change_event(
            tango.DevState.OFF, lookahead=3
        )

        assert float(tile_device.get_attribute_config(attribute).max_alarm) == float(
            less_than_initial_value
        )
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    def test_tile_state_rediscovery(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        subrack_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
    ) -> None:
        """
        Test tile can be turned OFFLINE and ONLINE and rediscover state.

        :param subrack_device: the subrack Tango device under test.
        :param tile_device: the tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        self.setup_devices(
            tile_device,
            tile_simulator,
            subrack_device,
            change_event_callbacks,
            tile_subs,
            subrack_subs,
        )

        tile_device.adminMode = AdminMode.OFFLINE
        # setup_devices can leave a transient FAULT and a second ON queued
        # from the On command, ahead of DISABLE.
        change_event_callbacks["tile_state"].assert_change_event(
            tango.DevState.DISABLE, lookahead=3, consume_nonmatches=True
        )

        tile_device.adminMode = AdminMode.ONLINE
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.UNKNOWN)
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.ON)
        assert tile_device.state() == tango.DevState.ON
        change_event_callbacks["tile_state"].assert_not_called()
        tile_device.adminMode = AdminMode.OFFLINE
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.DISABLE)

        tile_device.adminMode = AdminMode.ONLINE
        change_event_callbacks["tile_state"].assert_change_event(
            tango.DevState.ON, lookahead=2, consume_nonmatches=True
        )
        tile_device.off()
        tile_simulator.mock_on(lock=True)
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.FAULT)
        tile_simulator.mock_off(lock=True)
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.OFF)

        # Turn lock off
        tile_simulator.mock_off(lock=False)

        assert tile_device.state() == tango.DevState.OFF
        change_event_callbacks["tile_state"].assert_not_called()
        tile_device.adminMode = AdminMode.OFFLINE
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.DISABLE)
        change_event_callbacks["tile_state"].assert_not_called()

        tile_device.adminMode = AdminMode.ONLINE
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.UNKNOWN)
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.OFF)
        change_event_callbacks["tile_state"].assert_not_called()
        tile_simulator.mock_off(lock=True)
        tile_device.on()
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.ON)
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.FAULT)
        change_event_callbacks["tile_state"].assert_not_called()
        tile_simulator.mock_on(lock=True)
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.ON)

        # Turn lock off
        tile_simulator.mock_on(lock=False)

        assert tile_device.state() == tango.DevState.ON
        change_event_callbacks["tile_state"].assert_not_called()
        tile_device.adminMode = AdminMode.OFFLINE
        change_event_callbacks["tile_state"].assert_change_event(tango.DevState.DISABLE)
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)

    def test_tpm_discovery(
        self: TestMccsTileTpmDriver,
        tile_device: tango.DeviceProxy,
        subrack_device: tango.DeviceProxy,
        tile_simulator: TileSimulator,
        change_event_callbacks: MockTangoEventCallbackGroup,
        tile_subs: list[int],
        subrack_subs: list[int],
    ) -> None:
        """
        Test discovery of TPM state.

        This test was created to capture SKB-687. It will check:
        - Whether MccsTile can discover the correct TileProgrammingState
        - The subrack callback does not drive state when Synchronised.

        :param subrack_device: the subrack Tango device under test.
        :param tile_device: the tile Tango device under test.
        :param tile_simulator: the backend tile simulator. This is
            what tile_device is observing.
        :param change_event_callbacks: dictionary of Tango change event
            callbacks with asynchrony support.
        :param tile_subs: a list to hold subscriptions for tile.
        :param subrack_subs: a list to hold subscriptions for subrack.
        """
        # We are mocking the TPM in a prexisting SYNCHRONISED state.
        # To check we do not re-initialise.
        tile_simulator.mock_on(lock=True)
        tile_simulator.program_fpgas("tpm_firmware_13.1.0.bit")
        tile_simulator.initialise()
        tile_simulator.start_acquisition(delay=0)
        tile_simulator._mocked_tpm = tile_simulator.tpm
        tile_simulator.tpm = None
        tile_simulator._is_cpld_connectable = False

        subrack_subs.append(
            subrack_device.subscribe_event(
                "tpm1PowerState",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["subrack_tpm_power_state"],
            )
        )
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.UNKNOWN
        )

        subrack_device.adminMode = AdminMode.ONLINE
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.OFF
        )
        subrack_device.PowerUpTpms()
        change_event_callbacks["subrack_tpm_power_state"].assert_change_event(
            PowerState.ON
        )

        tile_subs.append(
            tile_device.subscribe_event(
                "tileProgrammingState",
                tango.EventType.CHANGE_EVENT,
                change_event_callbacks["tile_programming_state"],
            )
        )
        change_event_callbacks["tile_programming_state"].assert_change_event("Unknown")

        tile_device.adminMode = AdminMode.ONLINE
        change_event_callbacks["tile_programming_state"].assert_change_event(
            "Synchronised", lookahead=2, consume_nonmatches=True
        )
        change_event_callbacks["tile_programming_state"].assert_not_called()
        for sub_id in tile_subs:
            tile_device.unsubscribe_event(sub_id)
        for sub_id in subrack_subs:
            subrack_device.unsubscribe_event(sub_id)
