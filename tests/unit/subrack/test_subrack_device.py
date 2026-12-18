# -*- coding: utf-8 -*
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
# pylint: disable = too-many-lines
"""This module contains the tests of the subrack Tango device."""

from __future__ import annotations

import gc
import json
import math
import time
from typing import Any, Callable, Iterator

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
from ska_tango_testing.mock.placeholders import Anything
from ska_tango_testing.mock.tango import MockTangoEventCallbackGroup
from tango import DeviceProxy, DevState, EventType, server

from ska_low_mccs_spshw.subrack import (
    FanMode,
    MccsSubrack,
    SubrackData,
    SubrackSimulator,
)
from tests.harness import SpsTangoTestHarness, SpsTangoTestHarnessContext
from tests.test_tools import (
    LRCManager,
    subrack_simulator_config_for,
    wait_for_condition,
)

# TODO: Weird hang-at-garbage-collection bug
gc.disable()


@pytest.fixture(name="change_event_callbacks")
def change_event_callbacks_fixture() -> MockTangoEventCallbackGroup:
    """
    Return a dictionary of callables to be used as Tango change event callbacks.

    :return: a dictionary of callables to be used as tango change event
        callbacks.
    """
    return MockTangoEventCallbackGroup(
        "state",
        "lrc_executing",
        "lrc_finished",
        "lrc_queue",
        "healthState",
        "attribute",
        "tpmPresent",
        "tpmCount",
        "tpm1PowerState",
        "tpm2PowerState",
        "tpm3PowerState",
        "tpm4PowerState",
        "tpm5PowerState",
        "tpm6PowerState",
        "tpm7PowerState",
        "tpm8PowerState",
        "backplaneTemperatures",
        "boardTemperatures",
        "boardCurrent",
        "cpldPllLocked",
        "powerSupplyCurrents",
        "powerSupplyFanSpeeds",
        "powerSupplyPowers",
        "powerSupplyVoltages",
        "subrackFanSpeeds",
        "subrackFanSpeedsPercent",
        "subrackMaxFanSpeeds",
        "subrackFanModes",
        "subrackPllLocked",
        "subrackTimestamp",
        "tpmCurrents",
        "tpmPowers",
        # "tpmTemperatures",  # Not implemented on SMB
        "tpmVoltages",
        "adminMode",
        "internalVoltagesPOWERIN",
        "internalVoltagesSOC",
        "internalVoltagesARM",
        "internalVoltagesDDR",
        "internalVoltages2V5",
        "internalVoltages1V1",
        "internalVoltagesCORE",
        "internalVoltages1V5",
        "internalVoltages3V3",
        "internalVoltages5V",
        "internalVoltages3V",
        "internalVoltages2V8",
        "psu1Present",
        "psu2Present",
        "psu1PowerIn",
        "psu2PowerIn",
        "psu1PowerOut",
        "psu2PowerOut",
        "psu1VoltageIn",
        "psu2VoltageIn",
        "psu1VoltageOut",
        "psu2VoltageOut",
        "psuDeadCount",
        "powerSupplyPowerTotal",
        "powerSupplyCurrentTotal",
        timeout=30.0,
        assert_no_error=False,
    )


@pytest.fixture(name="use_attribute_for_health")
def use_attribute_for_health_fixture() -> bool:
    """
    Return a bool representing is attributes are used in health.

    :returns: True if we want to make use of attributes in
        health
    """
    return True


@pytest.fixture(name="filter_type", params=None)
def filter_type_fixture(request: pytest.FixtureRequest) -> str | None:
    """
    Return the current filter type.

    :param request: The parameter object.

    :returns: The filter_type name (default None)
    """
    if hasattr(request, "param"):
        return request.param
    return None


@pytest.fixture(name="subrack_simulator")
def subrack_simulator_fixture(
    subrack_simulator_config: dict[str, Any],
) -> SubrackSimulator:
    """
    Return a subrack simulator emulating version 1.8.0 of the web API.

    :param subrack_simulator_config: a keyword dictionary that specifies
        the desired configuration of the simulator backend.

    :return: a subrack simulator.
    """
    return SubrackSimulator(
        bios_version="1.8.0",
        **subrack_simulator_config_for(subrack_simulator_config, "1.8.0"),
    )


@pytest.fixture(name="test_context")
def test_context_fixture(
    subrack_id: int,
    subrack_simulator: SubrackSimulator,
    use_attribute_for_health: bool,
    filter_type: str,
) -> Iterator[SpsTangoTestHarnessContext]:
    """
    Return a test context in which both subrack simulator and Tango device are running.

    :param subrack_id: the ID of the subrack under test
    :param subrack_simulator: the backend simulator that the Tango
        device will monitor and control
    :param use_attribute_for_health: A bool representing if we are using the
        attribute quality feature for health evaluation.
    :param filter_type: the filter type to test (none, mean, median)

    :yields: a test context.
    """

    class _PatchedMccsSubrack(MccsSubrack):  # pylint: disable=too-many-ancestors
        """A subrack class with a method to call the component state callback."""

        @server.command
        def ChangeHardwareAttributeValue(self, argin: str) -> None:
            """
            Patched method to change cached attribute values.

            :param argin: json-ified dictionary containing the attribute name as a key
                and the new value as it's corresponding value.
            """
            _temp_attr_dict = json.loads(argin)
            for name, value in _temp_attr_dict.items():
                if name in self._HEALTH_SIGNAL_MAP:
                    setattr(self, self._HEALTH_SIGNAL_MAP[name], value)
                self._hardware_attributes[name] = value
                self.push_change_event(name, value)
                self.push_archive_event(name, value)

        @server.command(dtype_in="DevString")
        def SimulateUpstreamCommunicationState(self, argin: str) -> None:
            """
            Patched method to simulate upstream communication state changes.

            :param argin: communication state name (e.g. "NOT_ESTABLISHED").
            """
            self.component_manager._device_communication_state_changed(
                self.component_manager.power_marshaller_trl,
                CommunicationStatus[argin],
            )

        @server.command(dtype_in="DevString")
        def SimulateComponentState(self, argin: str) -> None:
            """
            Patched method to push a component state update into the device.

            :param argin: JSON dictionary with an optional "power" (a PowerState
                name, e.g. "OFF") and/or an optional "fault" (bool).
            """
            kwargs = json.loads(argin)
            if "power" in kwargs:
                kwargs["power"] = PowerState[kwargs["power"]]
            self._component_state_changed(**kwargs)

        @server.command
        def ChangeAttributeFilterType(self, filter_type: str) -> None:
            """
            Change the attribute filter type.

            :param filter_type: Set the attribute filter type

            """
            self.AttributeFilterType = filter_type

    harness = SpsTangoTestHarness()
    harness.add_subrack_simulator(subrack_id, subrack_simulator)
    harness.add_subrack_device(
        subrack_id,
        use_attribute_for_health=use_attribute_for_health,
        device_class=_PatchedMccsSubrack,
        command_update_rate=5.0,
        define_parent_trl=False,
        filter_type=filter_type,
    )

    with harness as context:
        yield context


@pytest.fixture(name="subrack_device")
def subrack_device_fixture(
    test_context: SpsTangoTestHarnessContext,
    subrack_id: int,
) -> Iterator[DeviceProxy]:
    """
    Fixture that returns the subrack Tango device under test.

    :param test_context: a test context in which both
        subrack simulator and subrack Tango device are running.
    :param subrack_id: ID of the subrack.

    :yield: the subrack Tango device under test.
    """
    yield test_context.get_subrack_device(subrack_id)


def test_fast_adminMode_switch(
    subrack_device: DeviceProxy,
    subrack_simulator: SubrackSimulator,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test our ability to deal with a quick succession of communication commands.

    :param subrack_device: the subrack Tango device under test.
    :param subrack_simulator: the simulator for the backend
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    subrack_device.loggingLevel = 4  # type: ignore[assignment]
    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    subrack_device.subscribe_event(
        "adminMode",
        EventType.CHANGE_EVENT,
        change_event_callbacks["adminMode"],
    )

    for i in range(3):
        # run test using a variable network jitter.
        max_jitter: int = (i * 100) % 600  # milliseconds
        subrack_simulator.network_jitter_limits = (0, max_jitter)

        # We can't deterministically wait for events as there's no guarantee
        # whether or not we'll see some of them so we only assert that we reach
        # the correct state in a timely manner.
        assert wait_for_condition(lambda: subrack_device.state() == DevState.DISABLE)
        subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
        assert wait_for_condition(lambda: subrack_device.state() == DevState.ON)

        subrack_device.adminmode = AdminMode.OFFLINE
        assert wait_for_condition(lambda: subrack_device.state() == DevState.DISABLE)

        subrack_device.adminmode = AdminMode.ONLINE
        assert wait_for_condition(lambda: subrack_device.state() == DevState.ON)

        number_of_communication_cycles: int = 4

        change_event_callbacks["adminMode"].assert_change_event(AdminMode.OFFLINE)
        change_event_callbacks["adminMode"].assert_change_event(AdminMode.ONLINE)
        change_event_callbacks["adminMode"].assert_change_event(AdminMode.OFFLINE)
        change_event_callbacks["adminMode"].assert_change_event(AdminMode.ONLINE)

        for _ in range(number_of_communication_cycles):
            subrack_device.adminmode = AdminMode.OFFLINE
            subrack_device.adminmode = AdminMode.ONLINE

        # When cycling adminmode ONLINE n times we expect up to n
        # transitions to DevState.ON. The important point is that we end
        # up in a steady ON state.
        for _ in range(number_of_communication_cycles):
            change_event_callbacks["adminMode"].assert_change_event(AdminMode.OFFLINE)
            change_event_callbacks["adminMode"].assert_change_event(AdminMode.ONLINE)
        assert wait_for_condition(lambda: subrack_device.state() == DevState.ON)

        assert subrack_device.adminMode == AdminMode.ONLINE
        assert subrack_device.state() == DevState.ON

        subrack_device.adminmode = AdminMode.OFFLINE
        assert wait_for_condition(lambda: subrack_device.state() == DevState.DISABLE)
        print(f"Iteration {i}")


def test_failed_poll(
    subrack_device: MccsSubrack,
    subrack_simulator: SubrackSimulator,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test our ability to handle a transient failure.

    A poll can fail for a number of reasons, namely:
      - A connection timeout
      - An unhandled exception raised in firmware (TODO MCCS-1329)
      - Other.. (TODO MCCS-1329)

    :param subrack_device: the subrack Tango device under test.
    :param subrack_simulator: the simulator for the backend
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    # simulate a large network latency
    min_jitter: int = 10_000  # milliseconds
    max_jitter: int = 15_000  # milliseconds
    subrack_simulator.network_jitter_limits = (min_jitter, max_jitter)
    # sleep to allow timeout.
    time.sleep(min_jitter / 1000)
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    subrack_simulator.network_jitter_limits = (0, 0)
    # Possible that before we updated jitter to 0 there was another poll
    # executed with jitter. We will sleep for max_jitter to avoid this race condition.
    time.sleep(max_jitter / 1000)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["state"].assert_not_called()


def test_off_on(
    subrack_device: MccsSubrack,
    subrack_device_attribute_values: dict[str, Any],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test our ability to turn the subrack device off and back on.

    Since all our current facilities with a real hardware subrack do not
    yet provide the ability to turn the subrack off and on, the subrack
    tango device currently simulates an upstream power supply for the
    subrack, and this is on by default.

    Therefore when the tango device first connects to the subrack in
    this test, it will find it to be on. The test will switch it off,
    then back on again.

    :param subrack_device: the subrack Tango device under test.
    :param subrack_device_attribute_values: key-value dictionary of
        the expected subrack simulator attribute values
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    # First let's check the initial state
    assert subrack_device.adminMode == AdminMode.OFFLINE

    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    # There are heaps of attribute we can subscribe to here.
    # We'll subscribe to all of them in the next test.
    # Here, let's just subscribe to one, just to satisfy ourself that
    # things are really working.
    subrack_device.subscribe_event(
        "boardCurrent",
        EventType.CHANGE_EVENT,
        change_event_callbacks["boardCurrent"],
    )
    change_event_callbacks["boardCurrent"].assert_change_event(None)

    # Now let's put the device online
    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)

    change_event_callbacks["boardCurrent"].assert_change_event(
        subrack_device_attribute_values["boardCurrent"],
    )
    assert wait_for_condition(
        lambda: subrack_device.state() == DevState.ON
    ), subrack_device.state()

    # It's on, so let's turn it off.
    subrack_lrc_manager = LRCManager(subrack_device, change_event_callbacks)
    subrack_lrc_manager.run_command_with_checks(
        "Off", expected_status=ResultCode.QUEUED
    )
    subrack_lrc_manager.assert_command_queued()
    subrack_lrc_manager.assert_command_in_progress()
    subrack_lrc_manager.assert_command_finished(
        status="COMPLETED", result_code=ResultCode.OK, timeout=10
    )
    change_event_callbacks["state"].assert_change_event(DevState.OFF)
    assert wait_for_condition(lambda: subrack_device.state() == DevState.OFF)
    change_event_callbacks["boardCurrent"].assert_change_event([])
    with pytest.raises(tango.DevFailed):
        _ = subrack_device.boardCurrent

    # Okay, let's turn it back on again,
    subrack_lrc_manager.run_command_with_checks("On", expected_status=ResultCode.QUEUED)
    subrack_lrc_manager.assert_command_queued(timeout=5)
    subrack_lrc_manager.assert_command_finished(
        status="COMPLETED", result_code=ResultCode.OK, timeout=10
    )

    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["state"].assert_not_called()

    assert wait_for_condition(lambda: subrack_device.state() == DevState.ON)

    change_event_callbacks["boardCurrent"].assert_change_event(
        subrack_device_attribute_values["boardCurrent"],
    )


# pylint: disable=too-many-locals, too-many-statements, too-many-branches
def test_monitoring_and_control(
    subrack_device: MccsSubrack,
    subrack_simulator: SubrackSimulator,
    subrack_device_attribute_values: dict[str, Any],
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test the subrack device.

    This is a very long test that takes the device through its paces.
    It works by subscribing to change events of virtually all available
    attributes, then acting on the device and checking that the right
    change events are fired.

    The actions taken are:
    * subscribe to events
    * put it online
    * turn it on
    * make the simulator report new values

    :param subrack_device: the subrack Tango device under test.
    :param subrack_simulator: the subrack simulator backend that the
        subrack driver drives through its server interface
    :param subrack_device_attribute_values: key-value dictionary of
        the expected subrack device attribute values
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    # First let's check the initial state
    assert subrack_device.adminMode == AdminMode.OFFLINE

    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    for attribute_name, expected_initial_value in [
        ("tpmPresent", []),
        ("tpmCount", 0),
        ("tpm1PowerState", PowerState.UNKNOWN),
        ("tpm2PowerState", PowerState.UNKNOWN),
        ("tpm3PowerState", PowerState.UNKNOWN),
        ("tpm4PowerState", PowerState.UNKNOWN),
        ("tpm5PowerState", PowerState.UNKNOWN),
        ("tpm6PowerState", PowerState.UNKNOWN),
        ("tpm7PowerState", PowerState.UNKNOWN),
        ("tpm8PowerState", PowerState.UNKNOWN),
        ("backplaneTemperatures", None),
        ("boardTemperatures", None),
        ("boardCurrent", None),
        ("cpldPllLocked", None),
        ("powerSupplyCurrents", None),
        ("powerSupplyFanSpeeds", None),
        ("powerSupplyPowers", None),
        ("powerSupplyVoltages", None),
        ("subrackFanSpeeds", None),
        ("subrackFanSpeedsPercent", None),
        ("subrackMaxFanSpeeds", None),
        ("subrackFanModes", None),
        ("subrackPllLocked", None),
        ("subrackTimestamp", None),
        ("tpmCurrents", None),
        ("tpmPowers", None),
        # ("tpmTemperatures", None),  # Not implemented on SMB
        ("tpmVoltages", None),
    ]:
        print(f"Asserting on {attribute_name}")
        subrack_device.subscribe_event(
            attribute_name,
            EventType.CHANGE_EVENT,
            change_event_callbacks[attribute_name],
        )
        change_event_callbacks[attribute_name].assert_change_event(
            expected_initial_value
        )

    # Now let's put the device online
    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(
        DevState.ON, lookahead=5, consume_nonmatches=True
    )
    change_event_callbacks["state"].assert_not_called()

    change_event_callbacks["tpmCount"].assert_change_event(
        subrack_device_attribute_values["tpmPresent"].count(True)
    )
    for tpm_number in range(1, SubrackData.TPM_BAY_COUNT + 1):
        expected_is_on = subrack_device_attribute_values["tpmOnOff"][tpm_number - 1]
        expected_power_state = PowerState.ON if expected_is_on else PowerState.OFF
        change_event_callbacks[f"tpm{tpm_number}PowerState"].assert_change_event(
            expected_power_state
        )

    for attribute_name in [
        "boardCurrent",
        "cpldPllLocked",
        "subrackPllLocked",
        "subrackTimestamp",
    ]:
        change_event_callbacks[attribute_name].assert_change_event(
            subrack_device_attribute_values[attribute_name]
        )

    # TODO: Tango events provide array values as numpy arrays, and numpy
    # refuses to compare arrays using equality:
    #     "ValueError: The truth value of an array with more than one element
    #     is ambiguous. Use a.any() or a.all()"
    # ska-tango-testing v0.5.2 already provides support for this,
    # but we're not using ska-tango-testing yet.
    # For now, let's just assert that we'll receive _something_ valid for each
    # array attribute:
    for attribute_name in [
        "tpmPresent",
        "backplaneTemperatures",
        "boardTemperatures",
        "powerSupplyCurrents",
        "powerSupplyFanSpeeds",
        "powerSupplyPowers",
        "powerSupplyVoltages",
        "subrackFanSpeeds",
        "subrackFanSpeedsPercent",
        "subrackMaxFanSpeeds",
        "subrackFanModes",
        "tpmCurrents",
        "tpmPowers",
        # "tpmTemperatures",  # Not implemented on SMB
        "tpmVoltages",
    ]:
        change_event_callbacks[attribute_name].assert_change_event(
            subrack_device_attribute_values[attribute_name]
        )

    # Let's change a value in the simulator and check that a change event is pushed.
    subrack_simulator.simulate_attribute("board_current", 0.7)
    change_event_callbacks["boardCurrent"].assert_change_event(
        [pytest.approx(0.7)], lookahead=5, consume_nonmatches=True
    )

    # Now let's try a command
    subrack_lrc_manager = LRCManager(subrack_device, change_event_callbacks)

    tpm_present = list(subrack_device.tpmPresent)
    tpm_to_power = tpm_present.index(True) + 1
    power_state = getattr(subrack_device, f"tpm{tpm_to_power}PowerState")
    if power_state == PowerState.OFF:
        expected_power_state = PowerState.ON

        subrack_lrc_manager.run_command_with_checks(
            "PowerOnTpm", tpm_to_power, ResultCode.QUEUED
        )
        subrack_lrc_manager.assert_command_queued()
        subrack_lrc_manager.assert_command_in_progress()

        change_event_callbacks[f"tpm{tpm_to_power}PowerState"].assert_change_event(
            PowerState.ON, lookahead=5, consume_nonmatches=True
        )
        subrack_lrc_manager.assert_command_finished(
            status="COMPLETED",
            result_code=ResultCode.OK,
            result_message="Command completed.",
        )

    _ = subrack_device.PowerDownTpms()
    # There may be many TPMs that power down,
    # but for now this test just checks that the one that it knows is on
    # gets turned off.
    change_event_callbacks[f"tpm{tpm_to_power}PowerState"].assert_change_event(
        PowerState.OFF
    )

    _ = subrack_device.PowerUpTpms()
    # Again, we just check that one TPM gets powered up.
    change_event_callbacks[f"tpm{tpm_to_power}PowerState"].assert_change_event(
        PowerState.ON
    )

    _ = subrack_device.PowerOffTpm(tpm_to_power)
    change_event_callbacks[f"tpm{tpm_to_power}PowerState"].assert_change_event(
        PowerState.OFF
    )

    # API 1.8.0 has no set_power_supply_fan_speed command, so the command
    # is rejected before it is queued.
    with pytest.raises(tango.DevFailed, match="not supported by subrack API v1.8.0"):
        subrack_device.SetPowerSupplyFanSpeed(
            json.dumps({"power_supply_fan_id": 1, "speed_percent": 99.0})
        )

    fan_to_change = 2
    percent_to_set = 49.0
    subrack_fan_speeds_percent = subrack_device.subrackFanSpeedsPercent
    expected_speeds_percent = [pytest.approx(i) for i in subrack_fan_speeds_percent]

    expected_speeds_percent[fan_to_change - 1] = pytest.approx(percent_to_set)
    # Subrack fans are set in pairs when one of the pair is set. 1+2, 3+4.
    if fan_to_change in [1, 2]:
        expected_speeds_percent[0] = pytest.approx(percent_to_set)
        expected_speeds_percent[1] = pytest.approx(percent_to_set)
    else:
        expected_speeds_percent[2] = pytest.approx(percent_to_set)
        expected_speeds_percent[3] = pytest.approx(percent_to_set)

    subrack_fan_speeds = subrack_device.subrackFanSpeeds
    expected_speeds = [pytest.approx(i) for i in subrack_fan_speeds]

    if fan_to_change in [1, 2]:
        expected_speeds[0] = pytest.approx(
            percent_to_set * SubrackData.MAX_SUBRACK_FAN_SPEED / 100.0
        )
        expected_speeds[1] = pytest.approx(
            percent_to_set * SubrackData.MAX_SUBRACK_FAN_SPEED / 100.0
        )
    else:
        expected_speeds[2] = pytest.approx(
            percent_to_set * SubrackData.MAX_SUBRACK_FAN_SPEED / 100.0
        )
        expected_speeds[3] = pytest.approx(
            percent_to_set * SubrackData.MAX_SUBRACK_FAN_SPEED / 100.0
        )

    json_kwargs = json.dumps(
        {"subrack_fan_id": fan_to_change, "speed_percent": percent_to_set}
    )
    _ = subrack_device.SetSubrackFanSpeed(json_kwargs)

    change_event_callbacks["subrackFanSpeedsPercent"].assert_change_event(
        expected_speeds_percent, lookahead=5, consume_nonmatches=True
    )
    change_event_callbacks["subrackFanSpeeds"].assert_change_event(
        expected_speeds, lookahead=5, consume_nonmatches=True
    )
    # scaled speed should not change
    for speed in subrack_device.subrackMaxFanSpeeds:
        assert speed == pytest.approx(SubrackData.MAX_SUBRACK_FAN_SPEED)

    fan_to_change = 3
    subrack_fan_mode = subrack_device.subrackFanModes
    if subrack_fan_mode[fan_to_change - 1] == FanMode.AUTO:
        mode_to_set = FanMode.MANUAL
    else:
        mode_to_set = FanMode.AUTO
    expected_modes = list(subrack_fan_mode)

    if fan_to_change in [1, 2]:
        expected_modes[0] = mode_to_set
        expected_modes[1] = mode_to_set
    else:
        expected_modes[2] = mode_to_set
        expected_modes[3] = mode_to_set

    json_kwargs = json.dumps({"fan_id": fan_to_change, "mode": int(mode_to_set)})
    _ = subrack_device.SetSubrackFanMode(json_kwargs)

    change_event_callbacks["subrackFanModes"].assert_change_event(
        expected_modes, lookahead=5, consume_nonmatches=True
    )


@pytest.mark.parametrize(
    ("state_of_device_under_control_after_dropout"),
    [(PowerState.ON), (PowerState.OFF)],
)
def test_subrack_connection_lost(
    subrack_device: MccsSubrack,
    subrack_simulator: SubrackSimulator,
    change_event_callbacks: MockTangoEventCallbackGroup,
    state_of_device_under_control_after_dropout: PowerState,
) -> None:
    """
    Test our ability to rediscover attribute state after outage.

    :param subrack_device: the subrack Tango device under test.
    :param subrack_simulator: the simulator for the backend
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    :param state_of_device_under_control_after_dropout: The PowerState
        the simulator has upon reconnection.
    """
    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    subrack_device.subscribe_event(
        "tpm1PowerState",
        EventType.CHANGE_EVENT,
        change_event_callbacks["tpm1PowerState"],
    )
    change_event_callbacks["tpm1PowerState"].assert_change_event(PowerState.UNKNOWN)
    subrack_device.subscribe_event(
        "adminMode",
        EventType.CHANGE_EVENT,
        change_event_callbacks["adminMode"],
    )

    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(
        DevState.UNKNOWN, lookahead=5, consume_nonmatches=True
    )
    change_event_callbacks["state"].assert_change_event(
        DevState.ON, lookahead=5, consume_nonmatches=True
    )

    change_event_callbacks["tpm1PowerState"].assert_change_event(PowerState.OFF)

    min_jitter: int = 10_000  # milliseconds
    max_jitter: int = 11_000  # milliseconds
    # simulate a drop out in connection
    subrack_simulator.network_jitter_limits = (min_jitter, max_jitter)
    time.sleep(min_jitter / 1000)
    change_event_callbacks["state"].assert_change_event(
        DevState.UNKNOWN, lookahead=5, consume_nonmatches=True
    )
    change_event_callbacks["tpm1PowerState"].assert_change_event(PowerState.UNKNOWN)

    # This should pass is True or False.
    is_on = state_of_device_under_control_after_dropout == PowerState.ON
    subrack_simulator._attribute_values["tpm_on_off"] = [is_on] * 8

    # simulate a connection resumed
    subrack_simulator.network_jitter_limits = (0, 1_000)
    time.sleep(min_jitter / 1000)
    change_event_callbacks["state"].assert_change_event(DevState.ON)

    # Check that attribute state rediscovered
    change_event_callbacks["tpm1PowerState"].assert_change_event(
        state_of_device_under_control_after_dropout,
        lookahead=2,
        consume_nonmatches=True,
    )
    change_event_callbacks["tpm1PowerState"].assert_not_called()
    assert subrack_device.tpm1PowerState == state_of_device_under_control_after_dropout


def _bring_online_then_lose_upstream(
    subrack_device: MccsSubrack,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Bring the device ON, then simulate loss of upstream communication.

    Upstream loss is simulated through the callback the real PDU and
    PowerMarshaller proxies use. No marshaller device is deployed in these
    tests, so we first report it connected, then lost. On return the device is
    in UNKNOWN while hardware polling carries on regardless.

    :param subrack_device: the subrack Tango device under test.
    :param change_event_callbacks: dictionary of Tango change event callbacks.
    """
    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(
        DevState.UNKNOWN, lookahead=5, consume_nonmatches=True
    )
    change_event_callbacks["state"].assert_change_event(
        DevState.ON, lookahead=5, consume_nonmatches=True
    )

    subrack_device.SimulateUpstreamCommunicationState("ESTABLISHED")
    subrack_device.SimulateUpstreamCommunicationState("NOT_ESTABLISHED")
    change_event_callbacks["state"].assert_change_event(
        DevState.UNKNOWN, lookahead=3, consume_nonmatches=True
    )
    assert subrack_device.state() == DevState.UNKNOWN


def test_subrack_recovery_from_upstream_comms_loss(
    subrack_device: MccsSubrack,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test recovery from upstream comms loss without needing Init().

    Upstream (PDU/PowerMarshaller) comms loss drives the device to UNKNOWN
    while subrack polling carries on and power stays ON. Only a power update
    moves the device out of UNKNOWN, and unchanged values are not re-published,
    so the component manager must re-assert power when upstream comms recover.

    :param subrack_device: the subrack Tango device under test.
    :param change_event_callbacks: dictionary of Tango change event callbacks.
    """
    _bring_online_then_lose_upstream(subrack_device, change_event_callbacks)

    # Simulate upstream comms recovery while subrack polling continues.
    subrack_device.SimulateUpstreamCommunicationState("ESTABLISHED")

    # Device should recover to ON without requiring Init().
    change_event_callbacks["state"].assert_change_event(
        DevState.ON, lookahead=3, consume_nonmatches=True
    )
    assert subrack_device.state() == DevState.ON


def test_fault_propagates_while_on(
    subrack_device: MccsSubrack,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test that fault updates still take effect immediately when the device is ON.

    :param subrack_device: the subrack Tango device under test.
    :param change_event_callbacks: dictionary of Tango change event callbacks.
    """
    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(
        DevState.ON, lookahead=5, consume_nonmatches=True
    )

    subrack_device.SimulateComponentState(json.dumps({"fault": True}))
    change_event_callbacks["state"].assert_change_event(DevState.FAULT)

    subrack_device.SimulateComponentState(json.dumps({"fault": False}))
    change_event_callbacks["state"].assert_change_event(DevState.ON)


def test_fault_during_upstream_outage_is_held_then_applied(
    subrack_device: MccsSubrack,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test that a fault reported while UNKNOWN is neither an error nor lost.

    A fault action is illegal while the op state is UNKNOWN. The fault must be
    held, and applied once upstream recovery brings the device back to ON.

    :param subrack_device: the subrack Tango device under test.
    :param change_event_callbacks: dictionary of Tango change event callbacks.
    """
    _bring_online_then_lose_upstream(subrack_device, change_event_callbacks)

    # Must not raise an illegal op-state action, and must not change state.
    subrack_device.SimulateComponentState(json.dumps({"fault": True}))
    assert subrack_device.state() == DevState.UNKNOWN

    subrack_device.SimulateUpstreamCommunicationState("ESTABLISHED")

    change_event_callbacks["state"].assert_change_event(
        DevState.FAULT, lookahead=3, consume_nonmatches=True
    )
    assert subrack_device.state() == DevState.FAULT


def test_held_fault_is_discarded_when_device_goes_off(
    subrack_device: MccsSubrack,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test that a held fault is not replayed into an OFF device.

    A lost connection to the subrack reports power UNKNOWN with fault False.
    If the power supply then reports OFF, replaying that held fault would
    raise an illegal op-state action, since fault actions are illegal in OFF.

    :param subrack_device: the subrack Tango device under test.
    :param change_event_callbacks: dictionary of Tango change event callbacks.
    """
    _bring_online_then_lose_upstream(subrack_device, change_event_callbacks)

    # What SubrackDriver.poll_failed reports when the subrack cannot be reached.
    subrack_device.SimulateComponentState(
        json.dumps({"power": "UNKNOWN", "fault": False})
    )
    assert subrack_device.state() == DevState.UNKNOWN

    # Must not raise.
    subrack_device.SimulateComponentState(json.dumps({"power": "OFF"}))
    change_event_callbacks["state"].assert_change_event(
        DevState.OFF, lookahead=3, consume_nonmatches=True
    )

    # The discarded fault must not resurface when power returns.
    subrack_device.SimulateComponentState(json.dumps({"power": "ON"}))
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    assert subrack_device.state() == DevState.ON


def test_health_status_attributes(
    subrack_device: MccsSubrack,
    subrack_simulator: SubrackSimulator,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test health state values.

    :param subrack_device: the subrack Tango device under test.
    :param subrack_simulator: the simulator for the backend
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    assert subrack_device.adminMode == AdminMode.OFFLINE

    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    hs_map = {
        "internalVoltagesPOWERIN": ["internal_voltages", "V_POWERIN"],
        "internalVoltagesSOC": ["internal_voltages", "V_SOC"],
        "internalVoltagesARM": ["internal_voltages", "V_ARM"],
        "internalVoltagesDDR": ["internal_voltages", "V_DDR"],
        "internalVoltages2V5": ["internal_voltages", "V_2V5"],
        "internalVoltages1V1": ["internal_voltages", "V_1V1"],
        "internalVoltagesCORE": ["internal_voltages", "V_CORE"],
        "internalVoltages1V5": ["internal_voltages", "V_1V5"],
        "internalVoltages3V3": ["internal_voltages", "V_3V3"],
        "internalVoltages5V": ["internal_voltages", "V_5V"],
        "internalVoltages3V": ["internal_voltages", "V_3V"],
        "internalVoltages2V8": ["internal_voltages", "V_2V8"],
        "psu1Present": ["psus", "present", "PSU1"],
        "psu2Present": ["psus", "present", "PSU2"],
        "psu1PowerIn": ["psus", "power_in", "PSU1"],
        "psu2PowerIn": ["psus", "power_in", "PSU2"],
        "psu1PowerOut": ["psus", "power_out", "PSU1"],
        "psu2PowerOut": ["psus", "power_out", "PSU2"],
        "psu1VoltageIn": ["psus", "voltage_in", "PSU1"],
        "psu2VoltageIn": ["psus", "voltage_in", "PSU2"],
        "psu1VoltageOut": ["psus", "voltage_out", "PSU1"],
        "psu2VoltageOut": ["psus", "voltage_out", "PSU2"],
    }
    health_status = subrack_simulator._get_health_status("")
    assert subrack_device.healthStatus == "{}"

    for attribute_name, path_list in hs_map.items():
        subrack_device.subscribe_event(
            attribute_name,
            EventType.CHANGE_EVENT,
            change_event_callbacks[attribute_name],
        )
        change_event_callbacks[attribute_name].assert_change_event(None)
    subrack_device.subscribe_event(
        "psuDeadCount",
        EventType.CHANGE_EVENT,
        change_event_callbacks["psuDeadCount"],
    )
    change_event_callbacks["psuDeadCount"].assert_change_event(None)

    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(
        DevState.ON, lookahead=5, consume_nonmatches=True
    )
    change_event_callbacks["state"].assert_not_called()

    for attribute_name, path_list in hs_map.items():
        value = health_status
        for path in path_list:
            # health status here is a nested dictionary, so to reach the expected
            # value we take a key, find the dictionary that key leads to and save
            # that dictionary as the default. Repeat until the list of keys is done
            # and we arrive at the desired value.
            value = value[path]
        change_event_callbacks[attribute_name].assert_change_event(
            value, lookahead=2, consume_nonmatches=True
        )

    change_event_callbacks["psuDeadCount"].assert_change_event(
        0, lookahead=2, consume_nonmatches=True
    )
    assert subrack_device.psu1Load == pytest.approx(
        health_status["psus"]["power_out"]["PSU1"] / 1200.0
    )
    assert subrack_device.psu2Load == pytest.approx(
        health_status["psus"]["power_out"]["PSU2"] / 1200.0
    )


@pytest.mark.parametrize(
    (
        "attribute",
        "max_alarm",
        "max_warning",
        "min_warning",
        "min_alarm",
    ),
    [
        (
            "internalVoltagesPOWERIN",
            12.60,
            12.48,
            11.52,
            11.40,
        ),
        (
            "internalVoltagesSOC",
            1.39,
            1.38,
            1.32,
            1.31,
        ),
        (
            "internalVoltagesARM",
            1.42,
            1.41,
            1.29,
            1.28,
        ),
        (
            "internalVoltagesDDR",
            1.39,
            1.38,
            1.32,
            1.31,
        ),
        (
            "internalVoltages2V5",
            2.62,
            2.60,
            2.40,
            2.38,
        ),
        (
            "internalVoltages1V1",
            1.13,
            1.12,
            1.08,
            1.07,
        ),
        (
            "internalVoltagesCORE",
            1.24,
            1.23,
            1.17,
            1.16,
        ),
        (
            "internalVoltages1V5",
            1.54,
            1.53,
            1.47,
            1.46,
        ),
        (
            "internalVoltages3V3",
            3.46,
            3.43,
            3.16,
            3.13,
        ),
        (
            "internalVoltages5V",
            5.25,
            5.20,
            4.80,
            4.75,
        ),
        (
            "internalVoltages3V",
            3.15,
            3.12,
            2.88,
            2.85,
        ),
        (
            "internalVoltages2V8",
            2.94,
            2.91,
            2.69,
            2.66,
        ),
        (
            "psu1PowerIn",
            600.0,
            575.0,
            0.0,
            0.0,
        ),
        (
            "psu2PowerIn",
            600.0,
            575.0,
            0.0,
            0.0,
        ),
        (
            "psu1PowerOut",
            1140.0,
            600.0,
            0.0,
            0.0,
        ),
        (
            "psu2PowerOut",
            1140.0,
            600.0,
            0.0,
            0.0,
        ),
        (
            "psu1VoltageIn",
            260.0,
            245.0,
            215.0,
            200.0,
        ),
        (
            "psu2VoltageIn",
            260.0,
            245.0,
            215.0,
            200.0,
        ),
        (
            "subrackMaxFanSpeeds",
            9750.0,
            8125.0,
            4875.0,
            1625.0,
        ),
    ],
)
# pylint: disable=too-many-arguments
def test_attribute_alarm_health_model(
    subrack_device: MccsSubrack,
    change_event_callbacks: MockTangoEventCallbackGroup,
    attribute: str,
    max_alarm: float,
    max_warning: float,
    min_warning: float,
    min_alarm: float,
) -> None:
    """
    Test the new health state model.

    This test sets the attribute's alarm and warning limits and then
    pushes a value change past the max alarm value and checks if the
    health state is failed. Then it fixes the value and checks that
    the health state returns to OK.

    :param subrack_device: the subrack Tango device under test.
    :param change_event_callbacks: dictionary of Tango change event
    :param attribute: the attribute to test health for.
    :param max_alarm: maximum alarm threshold for the attribute.
    :param max_warning: maximum warning threshold for the attribute.
    :param min_warning: minimum warning threshold for the attribute.
    :param min_alarm: minimum alarm threshold for the attribute.
    """
    assert subrack_device.adminMode == AdminMode.OFFLINE

    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    subrack_device.subscribe_event(
        "healthState",
        EventType.CHANGE_EVENT,
        change_event_callbacks["healthState"],
    )
    # The MCCS base device publishes UNKNOWN when its shared bus is created,
    # so the initial subscription event is UNKNOWN.
    change_event_callbacks["healthState"].assert_change_event(
        HealthState.UNKNOWN, lookahead=5, consume_nonmatches=True
    )

    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    # Use lookahead to consume any intermediate UNKNOWN events from the HealthRecorder.
    change_event_callbacks["healthState"].assert_change_event(
        HealthState.OK, lookahead=5, consume_nonmatches=True
    )
    change_event_callbacks["healthState"].assert_not_called()

    # Change attribute limits
    # Store original config for cleanup
    original_attribute_config = subrack_device.get_attribute_config(attribute.lower())

    try:
        attribute_config = original_attribute_config
        alarm_config = attribute_config.alarms
        alarm_config.max_warning = str(max_warning)
        alarm_config.max_alarm = str(max_alarm)
        alarm_config.min_warning = str(min_warning)
        alarm_config.min_alarm = str(min_alarm)
        attribute_config.alarms = alarm_config
        subrack_device.set_attribute_config(attribute_config)
    except tango.DevFailed:
        pytest.xfail("Ran into PyTango monitor lock issue, to be fixed in 10.1.0")

    def _attribute_value(value: float) -> float | list[float]:
        """
        Shape a scalar value for the attribute under test.

        Spectrum attributes (e.g. subrackMaxFanSpeeds) need one value per
        element; the rest of the tested attributes are scalar.

        :param value: the scalar value to shape.

        :return: the value shaped for the attribute under test.
        """
        if attribute == "subrackMaxFanSpeeds":
            return [value] * SubrackData.FAN_COUNT
        return value

    try:
        # Change the values past the max alarm
        subrack_device.ChangeHardwareAttributeValue(
            json.dumps(
                {
                    attribute: _attribute_value(float(max_alarm * 1.5)),
                }
            )
        )
        change_event_callbacks["healthState"].assert_change_event(HealthState.FAILED)
        # Race condition between receiving the healthstate event
        # and the devstate actually changing.
        assert wait_for_condition(
            lambda: subrack_device.state() == DevState.ALARM, timeout=30
        ), (subrack_device.state(), subrack_device.healthreport)

        # Change the value within the warning range
        subrack_device.ChangeHardwareAttributeValue(
            json.dumps(
                {
                    attribute: _attribute_value(float((max_warning + min_warning) / 2)),
                }
            )
        )
        change_event_callbacks["healthState"].assert_change_event(HealthState.OK)
        assert subrack_device.state() == DevState.ON
    finally:
        # Cleanup: Restore original attribute config
        subrack_device.set_attribute_config(original_attribute_config)


def test_psu_dead_count_health_transitions(
    subrack_device: MccsSubrack,
    subrack_simulator: SubrackSimulator,
    change_event_callbacks: MockTangoEventCallbackGroup,
    change_alarms: Callable[..., None],
) -> None:
    """
    Test that the derived dead PSU count drives attribute-based health.

    :param subrack_device: the subrack Tango device under test.
    :param subrack_simulator: Simulator for the backend subrack.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    :param change_alarms: changes alarm thresholds, and changes them back
        after the test.
    """
    assert subrack_device.adminMode == AdminMode.OFFLINE

    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    subrack_device.subscribe_event(
        "healthState",
        EventType.CHANGE_EVENT,
        change_event_callbacks["healthState"],
    )
    change_event_callbacks["healthState"].assert_change_event(
        HealthState.UNKNOWN, lookahead=5, consume_nonmatches=True
    )

    subrack_device.subscribe_event(
        "psuDeadCount",
        EventType.CHANGE_EVENT,
        change_event_callbacks["psuDeadCount"],
    )
    change_event_callbacks["psuDeadCount"].assert_change_event(None)

    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["psuDeadCount"].assert_change_event(
        0, lookahead=5, consume_nonmatches=True
    )
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["healthState"].assert_change_event(
        HealthState.OK, lookahead=2, consume_nonmatches=True
    )

    # The chart gives these limits in a deployment.
    change_alarms(subrack_device, "psuDeadCount", max_warning="1", max_alarm="2")

    subrack_simulator._set_attribute("power_supply_voltages", [0.1, 12.0], _force=True)

    change_event_callbacks["psuDeadCount"].assert_change_event(
        1, lookahead=2, consume_nonmatches=True
    )
    change_event_callbacks["healthState"].assert_change_event(HealthState.DEGRADED)
    assert subrack_device.state() == DevState.ALARM

    subrack_simulator._set_attribute("power_supply_voltages", [0.1, 0.1], _force=True)
    change_event_callbacks["psuDeadCount"].assert_change_event(2)
    change_event_callbacks["healthState"].assert_change_event(HealthState.FAILED)
    time.sleep(1)
    assert subrack_device.state() == DevState.ALARM

    subrack_simulator._set_attribute("power_supply_voltages", [12.1, 12.2], _force=True)
    change_event_callbacks["psuDeadCount"].assert_change_event(0)
    change_event_callbacks["healthState"].assert_change_event(HealthState.OK)
    assert subrack_device.state() == DevState.ON


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (None, None),
        ([], None),
        ([None, None], None),
        ([np.nan, np.nan], None),
        ([600.0, np.nan], 600.0),
        ([600.0, None], 600.0),
        ([600.0, 700.5], 1300.5),
    ],
)
def test_sum_psu_values(
    values: list[float | None] | None, expected: float | None
) -> None:
    """
    Test that the PSU totals ignore PSUs that did not report.

    :param values: the per-PSU values.
    :param expected: the expected total.
    """
    assert MccsSubrack._sum_psu_values(values) == expected


def test_psu_totals_health_transitions(
    subrack_device: MccsSubrack,
    subrack_simulator: SubrackSimulator,
    change_event_callbacks: MockTangoEventCallbackGroup,
    change_alarms: Callable[..., None],
) -> None:
    """
    Test that the PSU power and current totals drive attribute-based health.

    The load split between PSUs varies, so the limits are on the totals.

    :param subrack_device: the subrack Tango device under test.
    :param subrack_simulator: Simulator for the backend subrack.
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    :param change_alarms: changes alarm thresholds, and changes them back
        after the test.
    """
    assert subrack_device.adminMode == AdminMode.OFFLINE

    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    subrack_device.subscribe_event(
        "healthState",
        EventType.CHANGE_EVENT,
        change_event_callbacks["healthState"],
    )
    change_event_callbacks["healthState"].assert_change_event(
        HealthState.UNKNOWN, lookahead=5, consume_nonmatches=True
    )

    for attribute_name in ["powerSupplyPowerTotal", "powerSupplyCurrentTotal"]:
        subrack_device.subscribe_event(
            attribute_name,
            EventType.CHANGE_EVENT,
            change_event_callbacks[attribute_name],
        )
        change_event_callbacks[attribute_name].assert_change_event(None)

    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    # Simulator defaults: currents [4.2, 5.8] A at [12.0, 12.1] V.
    change_event_callbacks["powerSupplyPowerTotal"].assert_change_event(
        pytest.approx(4.2 * 12.0 + 5.8 * 12.1), lookahead=5, consume_nonmatches=True
    )
    change_event_callbacks["powerSupplyCurrentTotal"].assert_change_event(
        pytest.approx(10.0), lookahead=5, consume_nonmatches=True
    )
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(DevState.ON)
    change_event_callbacks["healthState"].assert_change_event(
        HealthState.OK, lookahead=2, consume_nonmatches=True
    )

    # The chart gives these limits in a deployment.
    change_alarms(
        subrack_device, "powerSupplyPowerTotal", max_warning="1200", max_alarm="2400"
    )
    change_alarms(
        subrack_device, "powerSupplyCurrentTotal", max_warning="100", max_alarm="200"
    )

    def _qualities() -> tuple[tango.AttrQuality, tango.AttrQuality]:
        return (
            subrack_device.read_attribute("powerSupplyPowerTotal").quality,
            subrack_device.read_attribute("powerSupplyCurrentTotal").quality,
        )

    # Neither PSU is over its own rating, but the totals (1446 W, 120 A)
    # are over the warning limits.
    subrack_simulator._set_attribute("power_supply_currents", [60.0, 60.0], _force=True)
    change_event_callbacks["healthState"].assert_change_event(HealthState.DEGRADED)
    assert wait_for_condition(
        lambda: _qualities()
        == (tango.AttrQuality.ATTR_WARNING, tango.AttrQuality.ATTR_WARNING),
        timeout=10,
    ), _qualities()

    # Totals of 2651 W and 220 A are over the alarm limits.
    subrack_simulator._set_attribute(
        "power_supply_currents", [110.0, 110.0], _force=True
    )
    change_event_callbacks["healthState"].assert_change_event(HealthState.FAILED)
    assert wait_for_condition(
        lambda: _qualities()
        == (tango.AttrQuality.ATTR_ALARM, tango.AttrQuality.ATTR_ALARM),
        timeout=10,
    ), _qualities()

    subrack_simulator._set_attribute("power_supply_currents", [4.2, 5.8], _force=True)
    change_event_callbacks["healthState"].assert_change_event(HealthState.OK)
    assert wait_for_condition(
        lambda: _qualities()
        == (tango.AttrQuality.ATTR_VALID, tango.AttrQuality.ATTR_VALID),
        timeout=10,
    ), _qualities()


def test_tpm_voltages_none_replaced_with_zero_when_tpm_powered_off(
    subrack_device: MccsSubrack,
    subrack_simulator: SubrackSimulator,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test that None voltages from a powered-off TPM are replaced with np.nan.

    The real SMB firmware returns null (None in Python) for tpm_voltages,
    tpm_currents, and tpm_powers when a TPM slot is powered off but present.
    Tango cannot push a list containing None as a DevFloat array, so the
    device must sanitise these values to np.nan before pushing events and before
    storing in _hardware_attributes.

    Regression test for: TypeError pushing tpmVoltages after PowerOffTpm.

    :param subrack_device: the subrack Tango device under test.
    :param subrack_simulator: the simulator for the backend
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.
    """
    assert subrack_device.adminMode == AdminMode.OFFLINE

    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)
    for attribute_name in ("tpmVoltages", "tpmCurrents", "tpmPowers"):
        subrack_device.subscribe_event(
            attribute_name,
            EventType.CHANGE_EVENT,
            change_event_callbacks[attribute_name],
        )
        change_event_callbacks[attribute_name].assert_change_event(None)

    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(
        DevState.ON, lookahead=5, consume_nonmatches=True
    )

    # Consume the initial values pushed when polling starts.
    for attribute_name in ("tpmVoltages", "tpmCurrents", "tpmPowers"):
        change_event_callbacks[attribute_name].assert_change_event(
            Anything, lookahead=30
        )

    # Simulate the SMB returning None for slot 1 (TPM present but powered off).
    # The remaining slots keep their nominal values.
    voltages_with_none = [None, 12.0, 12.0, 12.0, 12.0, 12.0, 12.0, 12.0]
    currents_with_none = [None, 0.4, 0.4, 0.4, 0.4, 0.4, 0.4, 0.4]
    subrack_simulator.simulate_attribute("tpm_voltages", voltages_with_none)
    powers_with_none = [
        None if c is None or v is None else c * v
        for c, v in zip(currents_with_none, voltages_with_none)
    ]
    subrack_simulator.simulate_attribute("tpm_powers", powers_with_none)

    # The device must not crash; None elements must be replaced with np.nan.
    expected_voltages = np.array(
        [pytest.approx(v) if v is not None else Anything for v in voltages_with_none]
    )
    expected_currents = np.array(
        [pytest.approx(c) if c is not None else Anything for c in currents_with_none]
    )

    change_event_callbacks["tpmVoltages"].assert_change_event(
        expected_voltages.tolist(),
    )
    change_event_callbacks["tpmCurrents"].assert_change_event(
        expected_currents.tolist()
    )

    # Verify that a direct attribute read also returns np.nan for the None slot,
    # not None (which would fail any downstream numeric consumer).
    voltages = list(subrack_device.tpmVoltages)
    assert math.isnan(voltages[0])
    currents = list(subrack_device.tpmCurrents)
    assert math.isnan(currents[0])


@pytest.mark.parametrize("filter_type", ["none", "mean", "median"], indirect=True)
def test_subrack_device_tpm_attribute_filtering(
    filter_type: str,
    subrack_device: MccsSubrack,
    subrack_simulator: SubrackSimulator,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test that the subrack tpm attributes are filtered correctly.

    :param filter_type: the filter type to test (none, mean, median)
    :param subrack_device: the subrack Tango device under test.
    :param subrack_simulator: the simulator for the backend
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.

    """
    # Check the filter type matches the subrack device
    assert str(filter_type) == subrack_device.attributeFilterType

    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    for attribute_name in ("tpmVoltages", "tpmCurrents", "tpmPowers"):
        subrack_device.subscribe_event(
            attribute_name,
            EventType.CHANGE_EVENT,
            change_event_callbacks[attribute_name],
        )
        change_event_callbacks[attribute_name].assert_change_event(None)

    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(
        DevState.ON, lookahead=5, consume_nonmatches=True
    )

    # Consume the initial values pushed when polling starts.
    for attribute_name in ("tpmVoltages", "tpmCurrents", "tpmPowers"):
        change_event_callbacks[attribute_name].assert_change_event(
            Anything, lookahead=30
        )

    # Tango drops change events below abs_change (0.1), so lower it.
    for attribute_name in ("tpmVoltages", "tpmPowers"):
        config = subrack_device.get_attribute_config(attribute_name)
        config.events.ch_event.abs_change = "1e-05"
        subrack_device.set_attribute_config(config)

    # Make small monotonic steps up from the simulator defaults, so that every
    # filtered value changes and sends an event.
    rng = np.random.default_rng()
    voltages = 12.0 + np.cumsum(rng.uniform(0.01, 0.02, size=(10, 8)), axis=0)
    powers = 4.8 + np.cumsum(rng.uniform(0.01, 0.02, size=(10, 8)), axis=0)

    # Loop through the sets of values
    for i in range(voltages.shape[0]):
        # Write one attribute at a time and wait for its event, so that each
        # write adds exactly one sample to its filter.
        subrack_simulator.simulate_attribute("tpm_voltages", voltages[i].tolist())
        change_event_callbacks["tpmVoltages"].assert_change_event(Anything)
        subrack_simulator.simulate_attribute("tpm_powers", powers[i].tolist())
        change_event_callbacks["tpmPowers"].assert_change_event(Anything)

        # The max_samples parameter is set to 5. After 5 sets of values updated
        # we can be sure of the filter buffer contents. Otherwise, it may have
        # previous values in
        if i < 5:
            continue

        # The last 5 sets of values
        last_5_voltages = voltages[max(0, i - 4) : i + 1]
        last_5_powers = powers[max(0, i - 4) : i + 1]

        # Get the expected values
        match filter_type:
            case "" | "none":
                expected_voltages = voltages[i].tolist()
                expected_powers = powers[i].tolist()
            case "mean":
                expected_voltages = np.mean(last_5_voltages, axis=0).tolist()
                expected_powers = np.mean(last_5_powers, axis=0).tolist()
            case "median":
                expected_voltages = np.median(last_5_voltages, axis=0).tolist()
                expected_powers = np.median(last_5_powers, axis=0).tolist()
            case _:
                assert False, f"Didn't match filter_type '{filter_type}"

        # Now check the values are as we expect given the filtering scheme
        observed_voltages = list(subrack_device.tpmVoltages)
        observed_powers = list(subrack_device.tpmPowers)

        # Check the values
        assert pytest.approx(observed_voltages) == expected_voltages
        assert pytest.approx(observed_powers) == expected_powers


def test_subrack_device_attribute_filter_type_changed(
    filter_type: str,
    subrack_device: MccsSubrack,
    subrack_simulator: SubrackSimulator,
    change_event_callbacks: MockTangoEventCallbackGroup,
) -> None:
    """
    Test that the subrack tpm attributes are filtered correctly.

    :param filter_type: the filter type to test (none, mean, median)
    :param subrack_device: the subrack Tango device under test.
    :param subrack_simulator: the simulator for the backend
    :param change_event_callbacks: dictionary of Tango change event
        callbacks with asynchrony support.

    """
    # Check the filter type matches the subrack device
    assert str(filter_type) == subrack_device.attributeFilterType

    subrack_device.subscribe_event(
        "state",
        EventType.CHANGE_EVENT,
        change_event_callbacks["state"],
    )
    change_event_callbacks["state"].assert_change_event(DevState.DISABLE)

    for attribute_name in ("tpmVoltages", "tpmCurrents", "tpmPowers"):
        subrack_device.subscribe_event(
            attribute_name,
            EventType.CHANGE_EVENT,
            change_event_callbacks[attribute_name],
        )
        change_event_callbacks[attribute_name].assert_change_event(None)

    subrack_device.adminMode = AdminMode.ONLINE  # type: ignore[assignment]
    change_event_callbacks["state"].assert_change_event(DevState.UNKNOWN)
    change_event_callbacks["state"].assert_change_event(
        DevState.ON, lookahead=5, consume_nonmatches=True
    )

    # Consume the initial values pushed when polling starts.
    for attribute_name in ("tpmVoltages", "tpmCurrents", "tpmPowers"):
        change_event_callbacks[attribute_name].assert_change_event(
            Anything, lookahead=30
        )

    # Tango drops change events below abs_change (0.1), so lower it.
    for attribute_name in ("tpmVoltages", "tpmPowers"):
        config = subrack_device.get_attribute_config(attribute_name)
        config.events.ch_event.abs_change = "1e-05"
        subrack_device.set_attribute_config(config)

    # Make small monotonic steps up from the simulator defaults, so that every
    # filtered value changes and sends an event.
    rng = np.random.default_rng()
    voltages = 12.0 + np.cumsum(rng.uniform(0.01, 0.02, size=(10, 8)), axis=0)
    powers = 4.8 + np.cumsum(rng.uniform(0.01, 0.02, size=(10, 8)), axis=0)

    filter_type_list = ["none", "mean", "median"]

    # Loop through the sets of values
    for i in range(voltages.shape[0]):
        # Cycle through the filters
        filter_type = filter_type_list[i % 3]

        # Set the filter type
        subrack_device.ChangeAttributeFilterType(filter_type)

        # Check this has been set
        assert str(filter_type) == subrack_device.attributeFilterType

        # Write one attribute at a time and wait for its event, so that each
        # write adds exactly one sample to its filter.
        subrack_simulator.simulate_attribute("tpm_voltages", voltages[i].tolist())
        change_event_callbacks["tpmVoltages"].assert_change_event(Anything)
        subrack_simulator.simulate_attribute("tpm_powers", powers[i].tolist())
        change_event_callbacks["tpmPowers"].assert_change_event(Anything)

        # The max_samples parameter is set to 5. After 5 sets of values updated
        # we can be sure of the filter buffer contents. Otherwise, it may have
        # previous values in
        if i < 5:
            continue

        # The last 5 sets of values
        last_5_voltages = voltages[max(0, i - 4) : i + 1]
        last_5_powers = powers[max(0, i - 4) : i + 1]

        # Get the expected values
        match filter_type:
            case "" | "none":
                expected_voltages = voltages[i].tolist()
                expected_powers = powers[i].tolist()
            case "mean":
                expected_voltages = np.mean(last_5_voltages, axis=0).tolist()
                expected_powers = np.mean(last_5_powers, axis=0).tolist()
            case "median":
                expected_voltages = np.median(last_5_voltages, axis=0).tolist()
                expected_powers = np.median(last_5_powers, axis=0).tolist()
            case _:
                assert False, f"Didn't match filter_type '{filter_type}"

        # Now check the values are as we expect given the filtering scheme
        observed_voltages = list(subrack_device.tpmVoltages)
        observed_powers = list(subrack_device.tpmPowers)

        # Check the values
        assert pytest.approx(observed_voltages) == expected_voltages
        assert pytest.approx(observed_powers) == expected_powers
