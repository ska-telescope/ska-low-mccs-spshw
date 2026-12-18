# pylint: disable=too-many-lines
# -*- coding: utf-8 -*
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""This module provides a Tango device for an SPS subrack."""

from __future__ import annotations

import importlib
import json
import sys
import threading
import time
from typing import Any, Final, Optional

import numpy as np
import ska_tango_base as stb
from numpy.typing import NDArray
from ska_control_model import CommunicationStatus, HealthState, PowerState
from ska_control_model.faults import StateModelError
from ska_low_mccs_common import HealthRecorder, MccsBaseDevice
from ska_tango_base.long_running_commands import LRCReqType
from ska_tango_base.software_bus import AttrSignal, attribute_from_signal
from tango import AttrQuality, DevFailed, Except
from tango.server import attribute, device_property

from ska_low_mccs_spshw.subrack.subrack_health_model import SubrackHealthModel

from .subrack_attribute_filter import SubrackAttributeFilter
from .subrack_component_manager import SubrackComponentManager
from .subrack_data import FanMode, SubrackData

PSU_MAX_POWER: Final[float] = 1200.0  # Max possible power from PSU in Watts


# pylint: disable=too-many-public-methods, too-many-instance-attributes
# pylint: disable=too-many-ancestors
class MccsSubrack(MccsBaseDevice[SubrackComponentManager]):
    """A Tango device for monitor and control of an SPS subrack."""

    InitCommand = None  # type: ignore[assignment]
    # ----------
    # Properties
    # ----------
    SubrackIp = device_property(dtype=str)
    SubrackPort = device_property(dtype=int, default_value=8081)
    UpdateRate = device_property(dtype=float, default_value=15.0)
    CommandUpdateRate = device_property(dtype=float, default_value=15.0)
    PowerMarshallerTrl = device_property(dtype=str, default_value="")
    PduTrl = device_property(dtype=str, default_value="")
    PduPorts = device_property(dtype=(int,), default_value=[])
    SimulatedPDU = device_property(dtype=bool, default_value=True)
    MaxFanErrors = device_property(dtype=int, default_value=5)
    MaxFanRpmDelta = device_property(dtype=int, default_value=25)
    UseAttributesForHealth = device_property(
        doc="Use the attribute quality factor in health. ADR-115.",
        dtype=bool,
        default_value=True,
    )

    # Properties to control the attribute filters
    AttributeFilterType = device_property(dtype=str, default_value="none")
    AttributeFilterMaxSamples = device_property(dtype=int, default_value=5)

    # Signals backing the internalVoltages* attributes.
    internal_voltages_1v1_signal: AttrSignal[float] = AttrSignal[float]()
    internal_voltages_1v5_signal: AttrSignal[float] = AttrSignal[float]()
    internal_voltages_2v5_signal: AttrSignal[float] = AttrSignal[float]()
    internal_voltages_2v8_signal: AttrSignal[float] = AttrSignal[float]()
    internal_voltages_3v_signal: AttrSignal[float] = AttrSignal[float]()
    internal_voltages_3v3_signal: AttrSignal[float] = AttrSignal[float]()
    internal_voltages_5v_signal: AttrSignal[float] = AttrSignal[float]()
    internal_voltages_arm_signal: AttrSignal[float] = AttrSignal[float]()
    internal_voltages_core_signal: AttrSignal[float] = AttrSignal[float]()
    internal_voltages_ddr_signal: AttrSignal[float] = AttrSignal[float]()
    internal_voltages_powerin_signal: AttrSignal[float] = AttrSignal[float]()
    internal_voltages_soc_signal: AttrSignal[float] = AttrSignal[float]()
    psu1_present_signal: AttrSignal[bool] = AttrSignal[bool]()
    psu2_present_signal: AttrSignal[bool] = AttrSignal[bool]()
    psu1_power_in_signal: AttrSignal[float] = AttrSignal[float]()
    psu2_power_in_signal: AttrSignal[float] = AttrSignal[float]()
    psu1_power_out_signal: AttrSignal[float] = AttrSignal[float]()
    psu2_power_out_signal: AttrSignal[float] = AttrSignal[float]()
    psu1_voltage_in_signal: AttrSignal[float] = AttrSignal[float]()
    psu2_voltage_in_signal: AttrSignal[float] = AttrSignal[float]()
    psu1_voltage_out_signal: AttrSignal[float] = AttrSignal[float]()
    psu2_voltage_out_signal: AttrSignal[float] = AttrSignal[float]()
    psu_dead_count_signal: AttrSignal[int] = AttrSignal[int]()
    # Totals across all PSUs. The sums show whether one PSU could carry the
    # whole load, which per-PSU limits cannot, because the load split between
    # the PSUs varies.
    power_supply_power_total_signal: AttrSignal[float] = AttrSignal[float]()
    power_supply_current_total_signal: AttrSignal[float] = AttrSignal[float]()

    # Maps each signal-backed internalVoltages attribute name to its signal name.
    _HEALTH_SIGNAL_MAP: dict[str, str] = {
        "internalVoltages1V1": "internal_voltages_1v1_signal",
        "internalVoltages1V5": "internal_voltages_1v5_signal",
        "internalVoltages2V5": "internal_voltages_2v5_signal",
        "internalVoltages2V8": "internal_voltages_2v8_signal",
        "internalVoltages3V": "internal_voltages_3v_signal",
        "internalVoltages3V3": "internal_voltages_3v3_signal",
        "internalVoltages5V": "internal_voltages_5v_signal",
        "internalVoltagesARM": "internal_voltages_arm_signal",
        "internalVoltagesCORE": "internal_voltages_core_signal",
        "internalVoltagesDDR": "internal_voltages_ddr_signal",
        "internalVoltagesPOWERIN": "internal_voltages_powerin_signal",
        "internalVoltagesSOC": "internal_voltages_soc_signal",
        "psu1Present": "psu1_present_signal",
        "psu2Present": "psu2_present_signal",
        "psu1PowerIn": "psu1_power_in_signal",
        "psu2PowerIn": "psu2_power_in_signal",
        "psu1PowerOut": "psu1_power_out_signal",
        "psu2PowerOut": "psu2_power_out_signal",
        "psu1VoltageIn": "psu1_voltage_in_signal",
        "psu2VoltageIn": "psu2_voltage_in_signal",
        "psu1VoltageOut": "psu1_voltage_out_signal",
        "psu2VoltageOut": "psu2_voltage_out_signal",
        "psuDeadCount": "psu_dead_count_signal",
        "powerSupplyPowerTotal": "power_supply_power_total_signal",
        "powerSupplyCurrentTotal": "power_supply_current_total_signal",
    }

    # A map from the component manager argument to the name of the Tango attribute.
    # This only includes one-to-one mappings. It lets us boilerplate these cases.
    # Attributes that don't map one-to-one are handled individually.
    # For example, tpm_on_off is not included here because it unpacks into eight
    # Tango attributes of the form tpm{N}PowerState.
    _ATTRIBUTE_MAP = {
        "backplane_temperatures": "backplaneTemperatures",
        "board_temperatures": "boardTemperatures",
        "board_current": "boardCurrent",
        "cpld_pll_locked": "cpldPllLocked",
        "power_supply_currents": "powerSupplyCurrents",  # Currents out
        "power_supply_powers": "powerSupplyPowers",  # Powers out
        "power_supply_voltages": "powerSupplyVoltages",  # Voltages out
        "power_supply_fan_speeds": "powerSupplyFanSpeeds",
        "subrack_fan_speeds": "subrackFanSpeeds",
        "subrack_fan_speeds_percent": "subrackFanSpeedsPercent",
        "subrack_max_fan_speeds": "subrackMaxFanSpeeds",
        "subrack_fan_mode": "subrackFanModes",
        "subrack_pll_locked": "subrackPllLocked",
        "subrack_timestamp": "subrackTimestamp",
        "tpm_currents": "tpmCurrents",
        "pdu_health": "pduHealth",
        "pdu_model": "pduModel",
        "pdu_port_states": "pduPortStates",
        "pdu_port_currents": "pduPortCurrents",
        "pdu_port_voltages": "pduPortVoltages",
        "tpm_powers": "tpmPowers",
        # "tpm_temperatures": "tpmTemperatures",  # Not implemented on SMB
        "tpm_voltages": "tpmVoltages",
        "board_info": "subrackBoardInfo",
    }

    # Used for mapping tango attributes to the corresponding value in the
    # health_status dictionary that is polled from the subrack.
    _HEALTH_STATUS_MAP = {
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

    _PSU_HEALTH_DEAD_VOLTAGE_THRESHOLD: Final[float] = 1.0

    SetSubrackFanMode_SCHEMA: Final = json.loads(
        importlib.resources.read_text(
            "ska_low_mccs_spshw.schemas.subrack",
            "MccsSubrack_SetSubrackFanMode.json",
        )
    )

    SetPowerSupplyFanSpeed_SCHEMA: Final = json.loads(
        importlib.resources.read_text(
            "ska_low_mccs_spshw.schemas.subrack",
            "MccsSubrack_SetPowerSupplyFanSpeed.json",
        )
    )

    SetSubrackFanSpeed_SCHEMA: Final = json.loads(
        importlib.resources.read_text(
            "ska_low_mccs_spshw.schemas.subrack",
            "MccsSubrack_SetSubrackFanSpeed.json",
        )
    )

    # --------------
    # Initialization
    # --------------

    def __init__(self: MccsSubrack, *args: Any, **kwargs: Any) -> None:
        """
        Initialise this device object.

        :param args: positional args to the init
        :param kwargs: keyword args to the init
        """
        # We aren't supposed to define initialisation methods for Tango
        # devices; we are only supposed to define an `init_device` method. But
        # we insist on doing so here, just so that we can define some
        # attributes, thereby stopping the linters from complaining about
        # "attribute-defined-outside-init" etc. We still need to make sure that
        # `init_device` re-initialises any values defined in here.
        super().__init__(*args, **kwargs)

        self._health_model: SubrackHealthModel
        self._stopping = False
        self._health_recorder: HealthRecorder | None
        self._health_report = ""
        self.component_manager: SubrackComponentManager

        self._tpm_present: list[bool] = []
        self._tpm_count = 0
        self._tpm_power_states = [PowerState.UNKNOWN] * SubrackData.TPM_BAY_COUNT

        self._hardware_attributes: dict[str, Any] = {}
        self._deferred_fault: bool | None = None

        self._desired_fan_speeds: Optional[list[float]] = None
        self.clock_presence: list[str] = []
        self._update_health_data()

    def init_device(self: MccsSubrack) -> None:
        """
        Initialise the device.

        This is overridden here to change the Tango serialisation model.
        """
        super().init_device()

        # Initialise the map of attribute value filters. For the tpm attributes
        # we create the filter where the filter type and parameters are taken
        # from tango properties.
        self._attribute_value_filters = {
            name: SubrackAttributeFilter(
                filter_type=self.AttributeFilterType,
                max_samples=self.AttributeFilterMaxSamples,
                logger=self.logger,
            )
            for name in ["tpmCurrents", "tpmPowers", "tpmVoltages"]
        }

        self.set_change_event("tpmPresent", True)
        self.set_archive_event("tpmPresent", True)
        self.set_change_event("tpmCount", True)
        self.set_archive_event("tpmCount", True)
        for tpm_number in range(1, SubrackData.TPM_BAY_COUNT + 1):
            self.set_change_event(f"tpm{tpm_number}PowerState", True)
            self.set_archive_event(f"tpm{tpm_number}PowerState", True)
        for attribute_name in MccsSubrack._ATTRIBUTE_MAP.values():
            self.set_change_event(attribute_name, True)
            self.set_archive_event(attribute_name, True)
        self.set_change_event("psuDeadCount", True)
        self.set_archive_event("psuDeadCount", True)

        self._deferred_fault = None

        self._build_state = sys.modules["ska_low_mccs_spshw"].__version_info__
        self._version_id = sys.modules["ska_low_mccs_spshw"].__version__
        device_name = f'{str(self.__class__).rsplit(".", maxsplit=1)[-1][0:-2]}'
        version = f"{device_name} Software Version: {self._version_id}"
        properties = (
            f"Initialised {device_name} device with properties:\n"
            f"\tSubrackIP: {self.SubrackIp}\n"
            f"\tSubrackPort: {self.SubrackPort}\n"
            f"\tUpdateRate: {self.UpdateRate}\n"
            f"\tCommandUpdateRate: {self.CommandUpdateRate}\n"
            f"\tPowerMarshallerTrl: {self.PowerMarshallerTrl}\n"
            f"\tPduTrl: {self.PduTrl}\n"
            f"\tPduPorts: {self.PduPorts}\n"
            f"\tSimulatedPDU: {self.SimulatedPDU}\n"
            f"\tUseAttributesForHealth: {self.UseAttributesForHealth}\n"
        )
        self.logger.info(
            "\n%s\n%s\n%s", str(self.GetVersionInfo()), version, properties
        )
        self.init_completed()

    def delete_device(self: MccsSubrack) -> None:
        """Delete the device."""
        self._stopping = True
        if self._health_recorder is not None:
            self._health_recorder.cleanup()
            self._health_recorder = None

        super().delete_device()

    def _health_changed_new(
        self: MccsSubrack, health: HealthState, health_report: str
    ) -> None:
        """
        Handle an evaluation of this device's health.

        The HealthRecorder calls this hook on every event from a monitored
        attribute. It pushes the health report and the health state every
        time, and Tango change detection suppresses repeated values.

        :param health: the evaluated health value
        :param health_report: the health report
        """
        if self._stopping:
            return

        if self.UseAttributesForHealth:
            # Give both events one timestamp, so that a client can pair them.
            timestamp = time.time()
            self._health_report = health_report
            self.push_change_event(
                "healthReport", health_report, timestamp, AttrQuality.ATTR_VALID
            )
            self.push_archive_event(
                "healthReport", health_report, timestamp, AttrQuality.ATTR_VALID
            )
            self._health_state = (health, timestamp, AttrQuality.ATTR_VALID)

    def _attr_conf_changed(self: MccsSubrack, attribute_name: str) -> None:
        """
        Handle change in attribute configuration.

        This is a workaround as if you configure an attribute
        which is not alarming to have alarm/warning thresholds
        such that it would be alarming, Tango does not push an event
        until the attribute value changes.

        :param attribute_name: the name of the attribute whose
            configuration has changed.
        """
        if self.UseAttributesForHealth:
            if attribute_name in self._HEALTH_SIGNAL_MAP:
                attr_data = self._SignalBusMixin__attr_values.get(attribute_name)
                if (
                    attr_data is not None
                    and attr_data.quality != AttrQuality.ATTR_INVALID
                ):
                    signal_name = self._HEALTH_SIGNAL_MAP[attribute_name]
                    setattr(self, signal_name, attr_data.value)
            elif attribute_name in self._hardware_attributes:
                value_cache = self._hardware_attributes[attribute_name]
                if value_cache is not None:
                    self.push_change_event(attribute_name, value_cache)
                    self.push_archive_event(attribute_name, value_cache)

    def _init_state_model(self: MccsSubrack) -> None:
        super()._init_state_model()
        self._health_state = HealthState.UNKNOWN  # InitCommand.do() does this too late.

        if self.UseAttributesForHealth:
            healthful_attrs = set(self._HEALTH_STATUS_MAP.keys()) | set(
                self._ATTRIBUTE_MAP.values()
            )
            healthful_attrs.add("psuDeadCount")
            healthful_attrs.add("powerSupplyPowerTotal")
            healthful_attrs.add("powerSupplyCurrentTotal")
            healthful_attrs = healthful_attrs - {
                "boardCurrent",
                "cpldPllLocked",
                "powerSupplyCurrents",
                "powerSupplyFanSpeeds",
                "subrackFanModes",
                "subrackPllLocked",
                "subrackTimestamp",
                "tpmCurrents",
                "pduHealth",
                "pduModel",
                "pduPortStates",
                "pduPortCurrents",
                "pduPortVoltages",
                "subrackBoardInfo",
            }

            self._health_recorder = HealthRecorder(
                self.get_name(),
                logger=self.logger,
                attributes=list(healthful_attrs),
                health_callback=self._health_changed_new,
                attr_conf_callback=self._attr_conf_changed,
            )
        else:
            self._health_model = SubrackHealthModel(self._health_changed)
        self.set_change_event("healthState", True, False)
        self.set_archive_event("healthState", True, False)
        self.set_change_event("healthReport", True, True)
        self.set_archive_event("healthReport", True, True)

    def create_component_manager(self: MccsSubrack) -> SubrackComponentManager:
        """
        Create and return a component manager for this device.

        :return: a component manager for this device.
        """
        return SubrackComponentManager(
            self.SubrackIp,
            self.SubrackPort,
            self.logger,
            self.PduTrl,
            self.PduPorts,
            self.PowerMarshallerTrl,
            self.SimulatedPDU,
            self._communication_state_changed,
            self._component_state_changed,
            update_rate=self.UpdateRate,
            command_update_rate=self.CommandUpdateRate,
            max_fan_errors=self.MaxFanErrors,
            max_fan_delta=self.MaxFanRpmDelta,
        )

    # ----------
    # Commands
    # ----------

    # ----------------------
    # Long running commands
    # ----------------------

    @stb.long_running_commands.long_running_command
    def PowerOnTpm(  # pylint: disable=invalid-name
        self: MccsSubrack, tpm_number: int
    ) -> stb.type_hints.TaskFunctionType:
        """
        Power up a TPM.

        :param tpm_number: the logical id of the TPM to power up

        :return: A tuple containing a return code and a string message
            indicating status. The message is for information purposes
            only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.turn_on_tpm(
                tpm_number,
                task_callback=task_callback,
            )

        return task

    @stb.long_running_commands.long_running_command
    def PowerOffTpm(  # pylint: disable=invalid-name
        self: MccsSubrack, tpm_number: int
    ) -> stb.type_hints.TaskFunctionType:
        """
        Power down a TPM.

        :param tpm_number: the logical id of the TPM to power down

        :return: A tuple containing a return code and a string message
            indicating status. The message is for information purposes
            only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.turn_off_tpm(
                tpm_number,
                task_callback=task_callback,
            )

        return task

    @stb.long_running_commands.long_running_command
    def PowerUpTpms(  # pylint: disable=invalid-name
        self: MccsSubrack,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Power up all TPMs.

        :return: A tuple containing a return code and a string message
            indicating status. The message is for information purposes
            only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.turn_on_tpms(
                task_callback=task_callback,
            )

        return task

    @stb.long_running_commands.long_running_command
    def PowerDownTpms(  # pylint: disable=invalid-name
        self: MccsSubrack,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Power down all TPMs.

        :return: A tuple containing a return code and a string message
            indicating status. The message is for information purposes
            only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.turn_off_tpms(
                task_callback=task_callback,
            )

        return task

    @stb.long_running_commands.long_running_command
    @stb.validators.validate_json_args(schema=SetSubrackFanSpeed_SCHEMA)
    def SetSubrackFanSpeed(  # pylint: disable=invalid-name
        self: MccsSubrack,
        subrack_fan_id: int,
        speed_percent: int,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Set the selected subrack backplane fan speed.

        A json dictionary with mandatory keywords

        :param subrack_fan_id: (int) fan id from 1 to 4
        :param speed_percent: (int) fan speed in percent

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            fan_id = int(subrack_fan_id)
            speed = int(speed_percent)
            self._fan_speed_set(fan_id, speed)
            self.component_manager.set_subrack_fan_speed(
                fan_id,
                speed,
                task_callback=task_callback,
            )

        return task

    def _fan_speed_set(self: MccsSubrack, fan_id: int, fan_speed_set: float) -> None:
        if self._desired_fan_speeds is None:
            self._desired_fan_speeds = [0.0] * 4
        self._desired_fan_speeds[fan_id - 1] = fan_speed_set
        self._update_health_data()

    @stb.long_running_commands.long_running_command
    @stb.validators.validate_json_args(schema=SetSubrackFanMode_SCHEMA)
    def SetSubrackFanMode(  # pylint: disable=invalid-name
        self: MccsSubrack,
        fan_id: int,
        mode: FanMode,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Set the selected subrack backplane fan mode.

        A json dictionary with mandatory keywords

        :param fan_id: (int) fan id from 1 to 4
        :param mode: (int) mode: 0=MANUAL, 1=AUTO

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.set_subrack_fan_mode(
                fan_id,
                FanMode(mode),
                task_callback=task_callback,
            )

        return task

    def is_SetPowerSupplyFanSpeed_allowed(  # pylint: disable=invalid-name
        self: MccsSubrack,
        request_type: Optional[LRCReqType] = None,
    ) -> bool:
        """
        Return whether the subrack can set the power supply fan speed.

        :param request_type: whether the command is being queued or executed.
            Both are refused on the same grounds, so this is not read.

        :return: True if the command is allowed.
        """
        board_info = self._hardware_attributes.get("subrackBoardInfo")
        if board_info is None:
            # The API version is unknown until board info has been read, so
            # let the command through and leave any error to the board.
            return True
        if not SubrackData.supports_power_supply_fan_speed(board_info):
            Except.throw_exception(
                "CommandNotAllowed",
                "SetPowerSupplyFanSpeed is not supported by subrack "
                f"API {board_info['SMM']['bios']}.",
                self.get_name(),
            )
        return True

    @stb.long_running_commands.long_running_command(
        fisallowed="is_SetPowerSupplyFanSpeed_allowed"
    )
    @stb.validators.validate_json_args(schema=SetPowerSupplyFanSpeed_SCHEMA)
    def SetPowerSupplyFanSpeed(  # pylint: disable=invalid-name
        self: MccsSubrack,
        power_supply_fan_id: int,
        speed_percent: int,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Set the selected power supply fan speed.

        A json dictionary with mandatory keywords

        :param power_supply_fan_id: (int) power supply fan id from 1 to 2
        :param speed_percent: (int) fan speed in percent

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            fan_id = int(power_supply_fan_id)
            speed = int(speed_percent)
            self.component_manager.set_power_supply_fan_speed(
                fan_id,
                speed,
                task_callback=task_callback,
            )

        return task

    @stb.long_running_commands.long_running_command
    def ScheduleOn(self: MccsSubrack) -> stb.type_hints.TaskFunctionType:
        """
        Turn self on.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            return self.component_manager.schedule_on(
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @stb.long_running_commands.long_running_command
    def ScheduleOff(self: MccsSubrack) -> stb.type_hints.TaskFunctionType:
        """
        Turn self off.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            return self.component_manager.schedule_off(
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @stb.long_running_commands.long_running_command
    def PowerPduPortOn(  # pylint: disable=invalid-name
        self: MccsSubrack, port_number: int
    ) -> stb.type_hints.TaskFunctionType:
        """
        Turn the selected pdu port on.

        :param port_number: pdu port number

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            return self.component_manager.power_pdu_port_on(
                port_number,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @stb.long_running_commands.long_running_command
    def PowerPduPortOff(  # pylint: disable=invalid-name
        self: MccsSubrack, port_number: int
    ) -> stb.type_hints.TaskFunctionType:
        """
        Turn the selected pdu port off.

        :param port_number: pdu port number

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            return self.component_manager.power_pdu_port_off(
                port_number,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @stb.long_running_commands.long_running_command
    def UpdateHealthAttributes(  # pylint: disable=invalid-name
        self: MccsSubrack,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Request the subrack driver to poll the health status attributes.

        :return: A tuple containing a return code and a string message
            indicating status. The message is for information purposes
            only.
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.get_health_status(
                task_callback=task_callback,
            )

        return task

    # ----------
    # Attributes
    # ----------

    @attribute(
        dtype="DevBoolean",
        label="Use Attributes For Health",
        doc="Return if adr115 is in use. "
        "True if attributes quality is being evaluated in health.",
    )
    def useAttributesForHealth(self: MccsSubrack) -> bool:
        """
        Return if adr115 is in use.

        :return: True if attributes quality is
            being evaluated in health.
        """
        return self.UseAttributesForHealth

    @attribute(
        dtype="DevString",
        label="Attribute Filter Type",
        doc="The type of attribute filter applied.",
    )
    def attributeFilterType(self) -> str:
        """
        Get the attribute filter type.

        :return: The attribute filter type.

        """
        return self.AttributeFilterType

    @attribute(
        dtype="DevString",
        format="%s",
        label="Health Model Params",
        doc="Get the health params from the health model.",
    )
    def healthModelParams(self: MccsSubrack) -> str:
        """
        Get the health params from the health model.

        :return: the health params
        """
        if self.UseAttributesForHealth:
            self.logger.warning(
                "Health Model Parameters are not available in the new health model"
            )
            return "Using attributes for health, parameters not available"
        return json.dumps(self._health_model.health_params)

    @healthModelParams.write  # type: ignore[no-redef]
    def healthModelParams(self: MccsSubrack, argin: str) -> None:
        """
        Set the params for health transition rules.

        :param argin: JSON-string of dictionary of health states
        """
        if self.UseAttributesForHealth:
            return
        self._health_model.health_params = json.loads(argin)
        self._health_model.update_health()

    @attribute(
        dtype="DevShort",
        abs_change=1,
        label="TPM Count",
        doc="Read the TPM count of this Subrack.",
    )
    def tpmCount(self: MccsSubrack) -> int:
        """
        Handle a Tango attribute read of TPM count.

        :return: the number of TPMs present in the subrack.
            When communication with the subrack is not established,
            this returns 0.
        """
        return self._tpm_count

    @attribute(
        dtype=(bool,),
        max_dim_x=8,
        label="TPM present",
        doc="Read the presence of TPMs in each Subrack bay.",
    )
    def tpmPresent(self: MccsSubrack) -> list[bool]:  # pylint: disable=invalid-name
        """
        Handle a Tango attribute read of which TPMs are present in the subrack.

        :return: whether a TPM is present in each bay.
            When communication with the subrack is not established,
            this returns an empty list.
        """
        return self._tpm_present

    @attribute(
        dtype=PowerState,
        label="TPM 1 Power State",
        doc="The powerState of the TPM in bay 1.",
    )
    def tpm1PowerState(self: MccsSubrack) -> PowerState:  # pylint: disable=invalid-name
        """
        Handle a Tango attribute read of the power state of TPM 1.

        :return: the power state of TPM 1.
        """
        return self._tpm_power_states[0]

    @attribute(
        dtype=PowerState,
        label="TPM 2 Power State",
        doc="The powerState of the TPM in bay 2.",
    )
    def tpm2PowerState(self: MccsSubrack) -> PowerState:  # pylint: disable=invalid-name
        """
        Handle a Tango attribute read of the power state of TPM 2.

        :return: the power state of TPM 2.
        """
        return self._tpm_power_states[1]

    @attribute(
        dtype=PowerState,
        label="TPM 3 Power State",
        doc="The powerState of the TPM in bay 3.",
    )
    def tpm3PowerState(self: MccsSubrack) -> PowerState:  # pylint: disable=invalid-name
        """
        Handle a Tango attribute read of the power state of TPM 3.

        :return: the power state of TPM 3.
        """
        return self._tpm_power_states[2]

    @attribute(
        dtype=PowerState,
        label="TPM 4 Power State",
        doc="The powerState of the TPM in bay 4.",
    )
    def tpm4PowerState(self: MccsSubrack) -> PowerState:  # pylint: disable=invalid-name
        """
        Handle a Tango attribute read of the power state of TPM 4.

        :return: the power state of TPM 4.
        """
        return self._tpm_power_states[3]

    @attribute(
        dtype=PowerState,
        label="TPM 5 Power State",
        doc="The powerState of the TPM in bay 5.",
    )
    def tpm5PowerState(self: MccsSubrack) -> PowerState:  # pylint: disable=invalid-name
        """
        Handle a Tango attribute read of the power state of TPM 5.

        :return: the power state of TPM 5.
        """
        return self._tpm_power_states[4]

    @attribute(
        dtype=PowerState,
        label="TPM 6 Power State",
        doc="The powerState of the TPM in bay 6.",
    )
    def tpm6PowerState(self: MccsSubrack) -> PowerState:  # pylint: disable=invalid-name
        """
        Handle a Tango attribute read of the power state of TPM 6.

        :return: the power state of TPM 6.
        """
        return self._tpm_power_states[5]

    @attribute(
        dtype=PowerState,
        label="TPM 7 Power State",
        doc="The powerState of the TPM in bay 7.",
    )
    def tpm7PowerState(self: MccsSubrack) -> PowerState:  # pylint: disable=invalid-name
        """
        Handle a Tango attribute read of the power state of TPM 7.

        :return: the power state of TPM 7.
        """
        return self._tpm_power_states[6]

    @attribute(
        dtype=PowerState,
        label="TPM 8 Power State",
        doc="The powerState of the TPM in bay 8.",
    )
    def tpm8PowerState(self: MccsSubrack) -> PowerState:  # pylint: disable=invalid-name
        """
        Handle a Tango attribute read of the power state of TPM 8.

        :return: the power state of TPM 8.
        """
        return self._tpm_power_states[7]

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=2,
        abs_change=0.1,
        label="Backplane Temperatures",
        unit="Celsius",
        doc="Read the backplane temperatures. "
        "Two values are returned, respectively for the first (bays 1-4) "
        "and second (bays 5-8) halves of the backplane.",
    )
    def backplaneTemperatures(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the subrack backplane temperature.

        Two values are returned, respectively for the first (bays 1-4)
        and second (bays 5-8) halves of the backplane.

        :return: the backplane temperatures.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._backplane_temperatures()

    def _backplane_temperatures(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the subrack backplane temperature.

        Two values are returned, respectively for the first (bays 1-4)
        and second (bays 5-8) halves of the backplane.

        :return: the backplane temperatures.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("backplaneTemperatures", None)

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=2,
        abs_change=0.1,
        label="Subrack Board Temperatures",
        unit="Celsius",
        doc="Read the Subrack board temperatures.",
    )
    def boardTemperatures(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the subrack board temperatures.

        Two values are returned.

        :return: the board temperatures.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._board_temperatures()

    def _board_temperatures(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the subrack board temperature.

        Two values are returned.

        :return: the board temperatures.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("boardTemperatures", None)

    @attribute(
        dtype=("DevFloat",),
        abs_change=0.1,
        label="Board Current",
        unit="Ampere",
        doc="Read the total current provided by the two power supplies.",
    )
    def boardCurrent(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of subrack management board current.

        Total current provided by the two power supplies.

        :return: total board current, in a list of length 1.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._board_current()

    def _board_current(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of subrack management board current.

        Total current provided by the two power supplies.

        :return: total board current, in a list of length 1.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("boardCurrent", None)

    @attribute(
        dtype=bool, label="CPLD PLL Locked", doc="Read whether the CPLD PLL is locked."
    )
    def cpldPllLocked(self: MccsSubrack) -> bool | None:
        """
        Handle a Tango attribute read of the subrack CPLD PLL locked attribute.

        :return: whether the CPLD PLL is locked.
        """
        return self._cpld_pll_locked()

    def _cpld_pll_locked(self: MccsSubrack) -> bool | None:
        """
        Handle a Tango attribute read of the subrack CPLD PLL locked attribute.

        :return: whether the CPLD PLL is locked.
        """
        return self._hardware_attributes.get("cpldPllLocked", None)

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=2,
        abs_change=0.1,
        unit="Ampere",
        label="Power Supply Currents",
        doc="Read the currents of the power supplies.",
    )
    def powerSupplyCurrents(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the power supply currents.

        :return: the power supply currents.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._power_supply_currents()

    def _power_supply_currents(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the power supply currents.

        :return: the power supply currents.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("powerSupplyCurrents", None)

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=3,
        abs_change=0.1,
        label="power supply fan speeds",
        doc="Fan speeds of the power supply expressed as a percentage of maximum.",
    )
    def powerSupplyFanSpeeds(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the power supply fan speeds.

        Values expressed in percent of maximum.

        :return: the power supply fan speeds.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._powersupply_fan_speeds()

    def _powersupply_fan_speeds(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the power supply fan speeds.

        Values expressed in percent of maximum.

        :return: the power supply fan speeds.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("powerSupplyFanSpeeds", None)

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=2,
        abs_change=0.1,
        label="Power Supply Powers",
        unit="Watt",
        doc="Output power of Subrack power supplies.",
    )
    def powerSupplyPowers(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the power supply powers.

        :return: A two element array containing power supply output power (W)
            When communication with the subrack is not established,
            this returns none.
        """
        return self._power_supply_powers()

    def _power_supply_powers(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the power supply powers.

        :return: A two element array containing power supply output power (W)
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("powerSupplyPowers", None)

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=2,
        abs_change=0.1,
        label="Power Supply Voltages",
        unit="Volt",
        doc="Output voltage of the Subrack power supplies.",
    )
    def powerSupplyVoltages(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the power supply voltages.

        :return: the power supply voltages.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._power_supply_voltages()

    def _power_supply_voltages(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the power supply voltages.

        :return: the power supply voltages.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("powerSupplyVoltages", None)

    def _power_supply_voltages_in(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the power supply input voltages.

        :return: the power supply input voltages.
            When communication with the subrack is not established,
            this returns none.
        """
        health_status = self.component_manager.read_health_status()
        psu_voltages_in = health_status.get("psus", {}).get("voltage_in", {})
        if not psu_voltages_in:
            return None

        psu1_voltage_in = psu_voltages_in.get("PSU1")
        psu2_voltage_in = psu_voltages_in.get("PSU2")
        if psu1_voltage_in is None or psu2_voltage_in is None:
            return None
        return [float(psu1_voltage_in), float(psu2_voltage_in)]

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=4,
        abs_change=0.1,
        label="Estimated Max Fan Speed",
        unit="RPM",
        doc="Expected Fan Speeds at 100% pwm duty.",
    )
    def subrackMaxFanSpeeds(self: MccsSubrack) -> np.ndarray | None:
        """
        Return the estimated rpm speed of the fans at 100% pwm duty.

        Uses the FanSpeedsPercent attribute to scale up the FanSpeeds attribute
        to what the maximum value would be.

        :return: the scaled subrack fan speeds.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._subrack_max_fan_speeds()

    def _subrack_max_fan_speeds(self: MccsSubrack) -> np.ndarray | None:
        """
        Handle a Tango attribute read of the sclaed subrack fan speeds, in RPM.

        :return: the scaled subrack fan speeds.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("subrackMaxFanSpeeds", None)

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=4,
        abs_change=0.1,
        label="Subrack Fan Speeds",
        unit="RPM",
        doc="Read the Subrack fan speeds.",
    )
    def subrackFanSpeeds(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the subrack fan speeds, in RPM.

        :return: the subrack fan speeds.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._subrack_fan_speeds()

    def _subrack_fan_speeds(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the subrack fan speeds, in RPM.

        :return: the subrack fan speeds.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("subrackFanSpeeds", None)

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=4,
        abs_change=0.1,
        label="Subrack Fan Speeds (%)",
        doc="Subrack fan speeds expressed as a percentage of maximum.",
    )
    def subrackFanSpeedsPercent(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the subrack fan speeds, in percent.

        This is the commanded setpoint; the relation between this level and
        the actual RPMs is not linear. Subrack speed is managed
        automatically by the controller, by default (see
        subrack_fan_mode).

        Commanded speed is the same for fans 1-2 and 3-4.

        :return: the subrack fan speed setpoints in percent.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._subrack_fan_speeds_percent()

    def _subrack_fan_speeds_percent(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the subrack fan speeds, in percent.

        :return: the subrack fan speeds.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("subrackFanSpeedsPercent", None)

    # TODO: https://gitlab.com/tango-controls/pytango/-/issues/483
    # Once this is fixed, we can use dtype=(FanMode,).
    @attribute(
        dtype=(int,),
        max_dim_x=4,
        abs_change=1,
        label="Subrack Fan Modes",
        doc="Read the current Subrack fan modes.",
    )
    def subrackFanModes(self: MccsSubrack) -> list[int] | None:
        """
        Handle a Tango attribute read of the subrack fan modes.

        :return: the subrack fan modes.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("subrackFanModes", None)

    @attribute(dtype=bool, label="PLL Locked", doc="Whether the PLL is locked.")
    def subrackPllLocked(self: MccsSubrack) -> bool | None:
        """
        Handle a Tango attribute read of the subrack PLL locked attribute.

        :return: whether the subrack PLL is locked.
        """
        return self._subrack_pll_locked()

    def _subrack_pll_locked(self: MccsSubrack) -> bool | None:
        """
        Handle a Tango attribute read of the subrack PLL locked attribute.

        :return: whether the subrack PLL is locked.
        """
        return self._hardware_attributes.get("subrackPllLocked", None)

    @attribute(
        dtype="DevLong", abs_change=1, label="Timestamp", doc="Subrack current time."
    )
    def subrackTimestamp(self: MccsSubrack) -> int | None:
        """
        Handle a Tango attribute read of the subrack timestamp attribute.

        :return: the subrack timestamp
        """
        return self._subrack_timestamp()

    def _subrack_timestamp(self: MccsSubrack) -> int | None:
        """
        Handle a Tango attribute read of the subrack timestamp attribute.

        :return: the subrack timestamp
        """
        return self._hardware_attributes.get("subrackTimestamp", None)

    @attribute(
        dtype=str,
        label="Health Status Dictionary",
        doc="Read a dictionary of all Subrack monitoring points.",
    )
    def healthStatus(self: MccsSubrack) -> str | None:
        """
        Handle a dictionary of all available monitoring points.

        :return: A dictionary containing all the monitoring points
        """
        return json.dumps(self.component_manager.read_health_status())

    @attribute(
        dtype=float,
        label="PSU 1 Load",
        doc="Read the load on PSU1 expressed as a fraction of the maximum.",
    )
    def psu1Load(self: MccsSubrack) -> float | None:
        """
        Return the fractional loading on PSU 1.

        :return: the fractional load on psu1
        """
        return self._psu_load(0)

    @attribute(
        dtype=float,
        label="PSU 2 Load",
        doc="Read the load on PSU2 expressed as a fraction of the maximum.",
    )
    def psu2Load(self: MccsSubrack) -> float | None:
        """
        Return the fractional loading on PSU 2.

        :return: the fractional load on psu2
        """
        return self._psu_load(1)

    def _psu_load(self: MccsSubrack, index: int) -> float:
        """
        Return the fractional loading for a PSU.

        :param index: PSU index, where 0 is PSU1 and 1 is PSU2.
        :returns: fractional loading for the requested PSU.
        """
        power_supply_powers = self._hardware_attributes.get("powerSupplyPowers")
        if (
            isinstance(power_supply_powers, list)
            and len(power_supply_powers) > index
            and power_supply_powers[index] is not None
        ):
            return float(power_supply_powers[index]) / PSU_MAX_POWER

        try:
            health_status = self.component_manager.read_health_status()
            psu_key = f"PSU{index + 1}"
            return float(health_status["psus"]["power_out"][psu_key]) / PSU_MAX_POWER
        except (KeyError, TypeError, ValueError):
            # Float attributes should always return a numeric value.
            return float("nan")

    internalVoltages1V1 = attribute_from_signal(  # noqa: N815
        internal_voltages_1v1_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_1V1 Voltage",
        unit="Volt",
        doc="Subrack internal 1V1 supply voltage in Volts.",
    )

    internalVoltages1V5 = attribute_from_signal(  # noqa: N815
        internal_voltages_1v5_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_1V5 Voltage",
        unit="Volt",
        doc="Subrack internal 1V5 supply voltage in Volts.",
    )

    internalVoltages2V5 = attribute_from_signal(  # noqa: N815
        internal_voltages_2v5_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_2V5 Voltage",
        unit="Volt",
        doc="Subrack internal 2V5 supply voltage in Volts.",
    )

    internalVoltages2V8 = attribute_from_signal(  # noqa: N815
        internal_voltages_2v8_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_2V8 Voltage",
        unit="Volt",
        doc="Subrack internal 2V8 supply voltage in Volts.",
    )

    internalVoltages3V = attribute_from_signal(  # noqa: N815
        internal_voltages_3v_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_3V Voltage",
        unit="Volt",
        doc="Subrack internal 3V supply voltage in Volts.",
    )

    internalVoltages3V3 = attribute_from_signal(  # noqa: N815
        internal_voltages_3v3_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_3V3 Voltage",
        unit="Volt",
        doc="Subrack internal 3V3 supply voltage in Volts.",
    )

    internalVoltages5V = attribute_from_signal(  # noqa: N815
        internal_voltages_5v_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_5V Voltage",
        unit="Volt",
        doc="Subrack internal 5V supply voltage in Volts.",
    )

    internalVoltagesARM = attribute_from_signal(  # noqa: N815
        internal_voltages_arm_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_ARM Voltage",
        unit="Volt",
        doc="Subrack internal ARM supply voltage in Volts.",
    )

    internalVoltagesCORE = attribute_from_signal(  # noqa: N815
        internal_voltages_core_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_CORE Voltage",
        unit="Volt",
        doc="Subrack internal CORE supply voltage in Volts.",
    )

    internalVoltagesDDR = attribute_from_signal(  # noqa: N815
        internal_voltages_ddr_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_DDR Voltage",
        unit="Volt",
        doc="Subrack internal DDR supply voltage in Volts.",
    )

    internalVoltagesPOWERIN = attribute_from_signal(  # noqa: N815
        internal_voltages_powerin_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_POWERIN Voltage",
        unit="Volt",
        doc="Subrack power input voltage in Volts.",
    )

    internalVoltagesSOC = attribute_from_signal(  # noqa: N815
        internal_voltages_soc_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="V_SOC Voltage",
        unit="Volt",
        doc="Subrack internal SOC supply voltage in Volts.",
    )

    psu1Present = attribute_from_signal(  # noqa: N815
        psu1_present_signal,
        dtype=bool,
        label="Psu1 Present",
        doc="Presence of PSU1.",
    )

    psu2Present = attribute_from_signal(  # noqa: N815
        psu2_present_signal,
        dtype=bool,
        label="Psu2 Present",
        doc="Presence of PSU2.",
    )

    psu1PowerIn = attribute_from_signal(  # noqa: N815
        psu1_power_in_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="PSU1 Input Power",
        unit="Watt",
        doc="PSU1 input power in Watts.",
    )

    psu2PowerIn = attribute_from_signal(  # noqa: N815
        psu2_power_in_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="PSU2 Input Power",
        unit="Watt",
        doc="PSU2 input power in Watts.",
    )

    psu1PowerOut = attribute_from_signal(  # noqa: N815
        psu1_power_out_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="PSU1 Output Power",
        unit="Watt",
        doc="PSU1 output power in Watts.",
    )

    psu2PowerOut = attribute_from_signal(  # noqa: N815
        psu2_power_out_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="PSU2 Output Power",
        unit="Watt",
        doc="PSU2 output power in Watts.",
    )

    psu1VoltageIn = attribute_from_signal(  # noqa: N815
        psu1_voltage_in_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="PSU1 Input Voltage",
        unit="Volt",
        doc="PSU1 input voltage in Volts.",
    )

    psu2VoltageIn = attribute_from_signal(  # noqa: N815
        psu2_voltage_in_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="PSU2 Input Voltage",
        unit="Volt",
        doc="PSU2 input voltage in Volts.",
    )

    psu1VoltageOut = attribute_from_signal(  # noqa: N815
        psu1_voltage_out_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="PSU1 Output Voltage",
        unit="Volt",
        doc="PSU1 output voltage in Volts.",
    )

    psu2VoltageOut = attribute_from_signal(  # noqa: N815
        psu2_voltage_out_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="PSU2 Output Voltage",
        unit="Volt",
        doc="PSU2 output voltage in Volts.",
    )

    psuDeadCount = attribute_from_signal(  # noqa: N815
        psu_dead_count_signal,
        dtype="DevShort",
        abs_change=1,
        archive_abs_change=1,
        label="Dead PSU Count",
        doc=(
            "Count of PSUs that are present and receive input voltage but "
            "supply no output voltage."
        ),
    )

    powerSupplyPowerTotal = attribute_from_signal(  # noqa: N815
        power_supply_power_total_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="Power Supply Power Total",
        unit="Watt",
        doc="Sum of the output powers of all power supplies.",
    )

    powerSupplyCurrentTotal = attribute_from_signal(  # noqa: N815
        power_supply_current_total_signal,
        dtype="DevDouble",
        abs_change=0.1,
        archive_abs_change=0.1,
        label="Power Supply Current Total",
        unit="Ampere",
        doc="Sum of the output currents of all power supplies.",
    )

    # TODO Enlogic PDUs don't have the ability to get IP or MAC addresses.
    # Need to revisit

    # @attribute(dtype=(str,), label="pdu ip address")
    # def pduIpAddress(self: MccsSubrack) -> str:
    #     """
    #     Handle a Tango attribute read of the pdu ip address.

    #     :return: the pdu ip address.
    #     """
    #     return self._pdu_ip_address()

    # def _pdu_ip_address(self: MccsSubrack) -> str:
    #     """
    #     Handle a Tango attribute read of the pdu ip address.

    #     :return: the pdu ip address.
    #     """
    #     return self._hardware_attributes.get("pduIpAddress", "")

    # @attribute(dtype=(str,), label="pdu mac address")
    # def pduMacAddress(self: MccsSubrack) -> str:
    #     """
    #     Handle a Tango attribute read of the pdu mac address.

    #     :return: the pdu mac address.
    #     """
    #     return self._pdu_mac_address()

    # def _pdu_mac_address(self: MccsSubrack) -> str:
    #     """
    #     Handle a Tango attribute read of the pdu mac address.

    #     :return: the pdu mac address.
    #     """
    #     return self._hardware_attributes.get("pduMacAddress", "")

    @attribute(
        dtype=HealthState, label="PDU Health", doc="The current health of the PDU."
    )
    def pduHealth(self: MccsSubrack) -> HealthState | None:
        """
        Handle a Tango attribute read of the pdu health.

        :return: the pdu health, or None if no PDU is configured.
        """
        return self.component_manager.pdu_health_state()

    @attribute(dtype=str, label="PDU Model", doc="The model of PDU in use.")
    def pduModel(self: MccsSubrack) -> str | None:
        """
        Handle a Tango attribute read of the pdu model type.

        :return: the pdu model type
        """
        return self._pdu_model()

    def _pdu_model(self: MccsSubrack) -> str | None:
        """
        Handle a Tango attribute read of the pdu model type.

        :return: the pdu model type.
        """
        return self.component_manager.pdu_model()

    @attribute(
        dtype="DevShort",
        label="Number of PDU Ports",
        doc="Read the number of PDU ports.",
    )
    def pduNumberPorts(self: MccsSubrack) -> int | None:
        """
        Handle a Tango attribute read of the number of pdu ports.

        :return: the number of pdu ports
        """
        return self.component_manager.pdu_number_of_ports()

    @attribute(dtype=(int,), label="PDU Port States", doc="Read the PDU port states.")
    def pduPortStates(self: MccsSubrack) -> list[int]:
        """
        Handle a Tango attribute read of the state of pdu port.

        :return: the state of the port.
        """
        return self.component_manager.pdu_port_states()

    @attribute(
        dtype=("DevFloat",),
        label="PDU Port Currents",
        unit="Ampere",
        doc="Read the PDU port currents.",
    )
    def pduPortCurrents(self: MccsSubrack) -> list[float]:
        """
        Handle a Tango attribute read of the current of pdu port.

        :return: the state of the port.
        """
        return self.component_manager.pdu_port_currents()

    @attribute(
        dtype=("DevFloat",),
        label="PDU Port Voltages",
        unit="Volt",
        doc="Read the PDU port voltages.",
    )
    def pduPortVoltages(self: MccsSubrack) -> list[float]:
        """
        Handle a Tango attribute read of the current of pdu port.

        :return: the state of the port.
        """
        return self.component_manager.pdu_port_voltages()

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=8,
        abs_change=0.1,
        label="TPM Currents",
        unit="Ampere",
        doc="Read the current of all TPMs.",
    )
    def tpmCurrents(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the TPM currents.

        :return: the TPM currents.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._tpm_currents()

    def _tpm_currents(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the TPM currents.

        :return: the TPM currents.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("tpmCurrents", None)

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=8,
        abs_change=0.1,
        label="TPM Powers",
        unit="Watt",
        doc="Read the powers of all TPMs.",
    )
    def tpmPowers(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the TPM powers.

        :return: The power draw per TPM (W).
            When communication with the subrack is not established,
            this returns none.
        """
        return self._tpm_powers()

    def _tpm_powers(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the TPM powers.

        :return: the TPM powers.
            When communication with the subrack is not established,
            this returns none.
        """
        return self._hardware_attributes.get("tpmPowers", None)

    # Not implemented on SMB
    # @attribute(dtype=("DevFloat",), max_dim_x=8, label="TPM temperatures",
    # abs_change=0.1)
    # def tpmTemperatures(self: MccsSubrack) -> list[float]:
    #     """
    #     Handle a Tango attribute read of the TPM temperatures.

    #     :return: the TPM temperatures.
    #         When communication with the subrack is not established,
    #         this returns none.
    #     """
    #     return self._hardware_attributes.get("tpmTemperatures", None) or []

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=8,
        abs_change=0.1,
        label="TPM Voltages",
        unit="Volt",
        doc="Read the voltages of all TPMs.",
    )
    def tpmVoltages(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the TPM voltages.

        :return: the TPM voltages
        """
        return self._tpm_voltages()

    def _tpm_voltages(self: MccsSubrack) -> list[float] | None:
        """
        Handle a Tango attribute read of the TPM voltages.

        :return: the TPM voltages
        """
        return self._hardware_attributes.get("tpmVoltages", None)

    @attribute(dtype=str, label="Subrack Board Info", doc="Read the Subrack board info")
    def subrackBoardInfo(self: MccsSubrack) -> str | None:
        """
        Handle a Tango attribute read of the Subrack board info.

        :return: the subrack board info as a dict
        """
        return json.dumps(self._hardware_attributes.get("subrackBoardInfo", None))

    @staticmethod
    def _sum_psu_values(values: Any) -> float | None:
        """
        Sum per-PSU values, ignoring PSUs that did not report.

        :param values: the per-PSU values, or None.

        :return: the sum of the reported values, or None if no PSU reported.
        """
        if values is None:
            return None
        # Hardware gives None for a missing value, and _component_state_changed
        # turns None into NaN. Treat both as "not reported", so that one
        # missing PSU still gives the total of the PSUs that do report.
        array = np.array([np.nan if v is None else v for v in values], dtype=float)
        if array.size == 0 or np.all(np.isnan(array)):
            return None
        return float(np.nansum(array))

    def _clear_hardware_attributes(self: MccsSubrack) -> None:
        self._hardware_attributes.clear()
        for signal_name in self._HEALTH_SIGNAL_MAP.values():
            setattr(self, signal_name, None)

        # Ensure the filter buffer is cleared
        self._clear_attribute_value_filters()

        self._update_tpm_present(None)

    def _clear_attribute_value_filters(self) -> None:
        """Clear the attribute value filters."""
        for attribute_filter in self._attribute_value_filters.values():
            attribute_filter.clear()

    # ----------
    # Callbacks
    # ----------
    def _communication_state_changed(
        self: MccsSubrack, communication_state: CommunicationStatus
    ) -> None:
        self.logger.debug(
            "Device received notification from component manager that communication "
            f"with the component is {communication_state.name}."
        )
        if communication_state != CommunicationStatus.ESTABLISHED:
            self._update_tpm_power_states(
                [PowerState.UNKNOWN] * SubrackData.TPM_BAY_COUNT
            )
            self._clear_hardware_attributes()
            if self._health_recorder is not None:
                self._health_recorder.clear_attribute_state()

        super()._communication_state_changed(communication_state)
        if not self.UseAttributesForHealth:
            self._health_model.update_state(
                communicating=(communication_state == CommunicationStatus.ESTABLISHED)
            )

    def _update_op_state_from_component(
        self: MccsSubrack, fault: Optional[bool], power: Optional[PowerState]
    ) -> None:
        """
        Drive the op state model from a component power and/or fault update.

        The power action is applied first, then any fault (the new one, or a
        previously held one) once the op state allows it.

        :param fault: whether the component is in fault or not, if changed.
        :param power: the power state of the component, if changed.
        """
        if power is not None:
            super()._component_state_changed(power=power)
        if power == PowerState.OFF:
            # The op state model cannot hold a fault while off.
            self._deferred_fault = None
            return
        fault_to_apply = fault if fault is not None else self._deferred_fault
        if fault_to_apply is not None:
            self._apply_or_defer_fault(fault_to_apply)

    def _apply_or_defer_fault(self: MccsSubrack, fault: bool) -> None:
        """
        Apply a fault update now if the op state allows it, else hold it.

        Fault actions are only legal in the ON/STANDBY families of op states,
        so while the device is UNKNOWN (e.g. upstream comms lost) or OFF a
        fault update would raise. The latest such update is held, and applied
        by the next component state update that arrives once the op state
        allows it.

        :param fault: whether the component is in fault or not.
        """
        action = "component_fault" if fault else "component_no_fault"
        try:
            if self.op_state_model.is_action_allowed(action):
                super()._component_state_changed(fault=fault)
                self._deferred_fault = None
                return
        except StateModelError:
            # The op state changed under us (e.g. comms dropped on another
            # thread) between checking and acting.
            pass
        self._deferred_fault = fault

    # pylint: disable=too-many-arguments, too-many-branches, too-many-locals
    def _component_state_changed(
        self: MccsSubrack,
        fault: Optional[bool] = None,
        power: Optional[PowerState] = None,
        health: HealthState | int | None = None,
        pdu: Optional[HealthState] = None,
        power_marshaller: Optional[HealthState] = None,
        health_status: Optional[dict] = None,
        **kwargs: Any,
    ) -> None:
        """
        Handle change in the state of the component.

        This is a callback hook, called by the component manager when
        the state of the component changes.

        :param fault: whether the component is in fault or not
        :param power: the power state of the component
        :param health: the health state of a subordinate component.
        :param pdu: any changes to the pdu device.
        :param power_marshaller: any changes to the power_marshaller device.
        :param health_status: any changes to the health_status variables.
        :param kwargs: other state updates
        """
        self._update_op_state_from_component(fault, power)

        # Ensure the attribute filters are up to date with the tango device property
        self._update_attribute_filters()

        if not self.UseAttributesForHealth:
            if power is not None:
                self._health_model.update_state(fault=fault, power=power, health=health)
            else:
                self._health_model.update_state(fault=fault, health=health)
        for key, value in kwargs.items():
            special_update_method = getattr(self, f"_update_{key}", None)
            if special_update_method is None:
                tango_attribute_name = self._ATTRIBUTE_MAP[key]
                if isinstance(value, list) and any(v is None for v in value):
                    # Hardware returns None for powered-off TPM slots; replace with
                    # np.nan so Tango receives a valid numeric array.
                    value = np.array([v if v is not None else np.nan for v in value])

                # Apply filtering to the attribute values to remove noise
                value = self._filter_attribute_value(tango_attribute_name, value)

                # Update the attribute value
                self._hardware_attributes[tango_attribute_name] = value
                if tango_attribute_name == "subrackBoardInfo":
                    if isinstance(value, dict):
                        # Serialise value to match attribute definition.
                        value = json.dumps(value)
                if value is None:
                    self.get_device_attr().get_attr_by_name(
                        tango_attribute_name
                    ).set_quality(quality=AttrQuality.ATTR_INVALID, send_event=True)
                    continue
                try:
                    self.push_change_event(tango_attribute_name, value)
                    self.push_archive_event(tango_attribute_name, value)
                except DevFailed as e:
                    # TODO: Anything that appears here is undesired
                    # and a ticket should be created to resolve.
                    self.logger.warning(
                        "Failed to push Tango events for "
                        "attribute '%s' with value '%s': %s",
                        tango_attribute_name,
                        value,
                        e,
                        exc_info=True,
                    )
            else:
                special_update_method(value)

        # Derive the PSU totals from the per-PSU values just stored.
        if "power_supply_powers" in kwargs:
            self.power_supply_power_total_signal = self._sum_psu_values(
                self._hardware_attributes.get("powerSupplyPowers")
            )
        if "power_supply_currents" in kwargs:
            self.power_supply_current_total_signal = self._sum_psu_values(
                self._hardware_attributes.get("powerSupplyCurrents")
            )

        tpm_power_state = None
        if power == PowerState.OFF:
            tpm_power_state = PowerState.NO_SUPPLY
        elif power == PowerState.UNKNOWN:
            tpm_power_state = PowerState.UNKNOWN

        if tpm_power_state is not None:
            self._update_tpm_power_states([tpm_power_state] * SubrackData.TPM_BAY_COUNT)
            self._clear_hardware_attributes()

        if health_status is not None:
            for key, dict_path in self._HEALTH_STATUS_MAP.items():
                value = health_status
                # health status here is a nested dictionary, so to reach the expected
                # value we take a key, find the dictionary that key leads to and save
                # that dictionary as the default. Repeat until the list of keys is done
                # and we arrive at the desired value.
                for path in dict_path:
                    if value:
                        value = value.get(path, None)
                setattr(self, self._HEALTH_SIGNAL_MAP[key], value)
            dead_psu_count = self._calculate_dead_psu_count(health_status)
            self.psu_dead_count_signal = dead_psu_count

        self._update_health_data()

    def _update_attribute_filters(self) -> None:
        """Update the attribute filter properties."""
        # The AttributeFilterType is defined and set as a tango property. In
        # order to ensure we are up to date with this property value, we sync
        # the filter type when the component model is updated.
        for filter_object in self._attribute_value_filters.values():
            if filter_object.filter_type != self.AttributeFilterType:
                filter_object.filter_type = self.AttributeFilterType

    def _filter_attribute_value(
        self, name: str, value: float | NDArray[np.floating] | None
    ) -> float | NDArray[np.floating] | None:
        """
        Filter the attribute value or return unchanged.

        :param name: The tango attribute name.
        :param value: The raw attribute value.

        :returns: The filtered attribute value

        """
        return self._attribute_value_filters.get(name, lambda x: x)(value)

    def _health_changed(self: MccsSubrack, health: HealthState) -> None:
        """
        Handle change in this device's health state.

        This is a callback hook, called whenever the HealthModel's
        evaluated health state changes. It is responsible for updating
        the tango side of things i.e. making sure the attribute is up to
        date, and events are pushed.

        :param health: the new health value
        """
        if not self.UseAttributesForHealth:
            if self._health_state != health:
                self._health_state = health

    def _update_board_current(self: MccsSubrack, board_current: float) -> None:
        if board_current is None:
            self._hardware_attributes["boardCurrent"] = None
            self.push_change_event("boardCurrent", [])
        else:
            self._hardware_attributes["boardCurrent"] = [board_current]
            self.push_change_event("boardCurrent", [board_current])
            self.push_archive_event("boardCurrent", [board_current])
        self._update_health_data()

    def _calculate_dead_psu_count(
        self: MccsSubrack, health_status: dict[str, Any]
    ) -> int:
        """
        Count dead PSUs from health status payload.

        A PSU is considered dead when it is present, has input voltage,
        but has no output voltage.

        :param health_status: subrack health status payload.

        :return: number of dead PSUs.
        """
        psus = health_status.get("psus", {})
        psu_present = psus.get("present", {})
        psu_v_in = psus.get("voltage_in", {})
        psu_v_out = psus.get("voltage_out", {})

        dead_count = 0
        for psu_name in ("PSU1", "PSU2"):
            present = bool(psu_present.get(psu_name, False))
            voltage_in = psu_v_in.get(psu_name)
            voltage_out = psu_v_out.get(psu_name)

            if voltage_in is None or voltage_out is None:
                continue

            if (
                present
                and voltage_out < self._PSU_HEALTH_DEAD_VOLTAGE_THRESHOLD < voltage_in
            ):
                dead_count += 1

        return dead_count

    def _update_tpm_present(
        self: MccsSubrack, tpm_present: Optional[list[bool]]
    ) -> None:
        if tpm_present is None:
            tpm_present = []
        if self._tpm_present == tpm_present:
            return
        self._tpm_present = tpm_present
        self.push_change_event("tpmPresent", tpm_present)

        tpm_count = tpm_present.count(True)
        if self._tpm_count == tpm_count:
            return
        self._tpm_count = tpm_count
        self.push_change_event("tpmCount", tpm_count)
        self._update_health_data()

    def _update_tpm_on_off(self: MccsSubrack, tpm_on_off: Optional[list[bool]]) -> None:
        if tpm_on_off is None:
            power_states = [PowerState.UNKNOWN] * SubrackData.TPM_BAY_COUNT
        else:
            power_states = [
                PowerState.ON if is_on else PowerState.OFF for is_on in tpm_on_off
            ]
        self._update_tpm_power_states(power_states)

    def _update_tpm_power_states(
        self: MccsSubrack, tpm_power_states: list[PowerState]
    ) -> None:
        changed = False
        for index, power_state in enumerate(tpm_power_states):
            if self._tpm_power_states[index] != power_state:
                changed = True
                self._tpm_power_states[index] = power_state
                self.push_change_event(f"tpm{index+1}PowerState", power_state)
        if changed:
            self._update_health_data()

    def _update_health_data(self: MccsSubrack) -> None:
        """Update the data points for the health model."""
        if self.UseAttributesForHealth:
            return
        data = {
            "board_temps": self._board_temperatures(),
            "backplane_temps": self._backplane_temperatures(),
            "subrack_fan_speeds": self._subrack_fan_speeds_percent(),
            # Note: switched the name to scaled from max fan speed to avoid
            # confusion in the thresholds names (which already use min/max)
            "subrack_scaled_fan_speeds": self._subrack_max_fan_speeds(),
            "board_currents": self._board_current(),
            "tpm_currents": self._tpm_currents(),
            "power_supply_currents": self._power_supply_currents(),
            "tpm_voltages": self._tpm_voltages(),
            "power_supply_voltages": self._power_supply_voltages(),
            "tpm_power_states": self._tpm_power_states,
            "desired_fan_speeds": self._desired_fan_speeds,
            "clock_reqs": self.clock_presence,
            "tpm_present": self._tpm_present,
            "power_supply_loads": self._power_supply_loads(),
            "power_supply_present": self._power_supply_present(),
            "power_supply_voltages_in": self._power_supply_voltages_in(),
        }
        self._health_model.update_data(data)

    def _power_supply_loads(self: MccsSubrack) -> list[float]:
        """
        Return fractional load on both PSUs.

        :returns: Fractional loading on each PSU.
        """
        return [self._psu_load(0), self._psu_load(1)]

    def _power_supply_present(self: MccsSubrack) -> list[bool]:
        """
        Return presence of PSUs.

        :returns: Array of length 2 corresponding to presence of PSUs.
        """
        health_status = self.component_manager.read_health_status()
        psu_present = health_status.get("psus", {}).get("present", {})
        return [
            bool(psu_present.get("PSU1", False)),
            bool(psu_present.get("PSU2", False)),
        ]

    @attribute(
        dtype="DevString",
        label="Health Report",
        doc="The current Subrack health state plus optional additional information.",
    )
    def healthReport(self: MccsSubrack) -> str:
        """
        Get the health report.

        :return: the health report.
        """
        if self.UseAttributesForHealth:
            return self._health_report
        return self._health_model.health_report


# ----------
# Run server
# ----------
def main(*args: str, **kwargs: str) -> int:
    """
    Launch an `MccsSubrack` Tango device server instance.

    :param args: positional arguments, passed to the Tango device
    :param kwargs: keyword arguments, passed to the sever

    :return: the Tango server exit code
    """
    return MccsSubrack.run_server(args=args or None, **kwargs)


if __name__ == "__main__":
    main()
