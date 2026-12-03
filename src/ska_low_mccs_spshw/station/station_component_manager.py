# pylint: disable=too-many-lines, too-many-public-methods
#
#  -*- coding: utf-8 -*
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""This module implements component management for stations."""

from __future__ import annotations

import copy
import functools
import ipaddress
import itertools
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from queue import Empty
from statistics import mean
from typing import Any, Callable, Optional, Sequence, Union, cast

import numpy as np
import tango
from astropy.time import Time  # type: ignore
from ska_control_model import (
    AdminMode,
    CommunicationStatus,
    HealthState,
    PowerState,
    ResultCode,
    TaskStatus,
)
from ska_low_mccs_common import EventSerialiser, LanedTaskExecutor
from ska_low_mccs_common.backoff import exp_backoff
from ska_low_mccs_common.communication_manager import CommunicationManager
from ska_low_mccs_common.component import (
    CompositeCommandResultEvaluator,
    DeviceComponentManager,
    MccsBaseComponentManager,
    MccsCommandProxy,
    MccsCompositeCommandProxy,
)
from ska_low_mccs_common.device_proxy import MccsDeviceProxy
from ska_low_mccs_common.utils import UniqueQueue, lock_power_state, threadsafe
from ska_tango_base.base import check_communicating
from ska_tango_base.executor import TaskExecutorComponentManager
from ska_telmodel_client import TMData  # type: ignore

from ska_low_mccs_spshw.tile.tpm_status import TpmStatus

from ..tile.tile_data import TileData
from .group_utils import group_command, group_write_attribute, raise_for_group_failures
from .station_health_details import HealthDetailText
from .station_self_check_manager import SpsStationSelfCheckManager
from .tests.base_tpm_test import TestResult

__all__ = ["SpsStationComponentManager"]


_LMC_INTEGRATED_MODE_RETRY_DELAY = 0.1
_LMC_INTEGRATED_MODE_RETRY_ATTEMPTS = 3

# The name of the task executor lane that AcquireDataForCalibration runs on. It
# runs for minutes at a time and must not stop other commands - notably Scan -
# from executing, so it does not share the general lane with them.
_CALIBRATION_LANE = "calibration"

# Reported in a tile's channeliserRounding row when that tile's value is
# INVALID. The attribute is DevLong so cannot carry NaN, and valid roundings
# are 0-7, so -1 is unambiguous.
INVALID_CHANNELISER_ROUNDING = -1

# Reported in every element of beamformerTable, beamformerRegions and
# cspRounding when the final tile's value is INVALID. These are DevLong
# attributes so cannot carry NaN, and none of their elements can validly
# be negative, so -1 is unambiguous.
INVALID_FINAL_TILE_VALUE = -1

# Tile attributes for which only the final tile's value is used, so an
# INVALID value from any other tile has nothing to invalidate.
_FINAL_TILE_ATTRIBUTES = frozenset(
    {
        "beamformertable",
        "beamformerregions",
        "csprounding",
        "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0",
        "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1",
    }
)

# Tile attributes whose station-side caches are invalidated when
# communication with that tile is lost.
_CACHED_TILE_ATTRIBUTES = (
    "timing_pps_delay",
    "adminMode",
    "fortyGbCoreConfigurations",
    "fortyGPacketCount",
    "ppsDelayCorrection",
    "staticTimeDelays",
    "adcPower",
    "preaduLevels",
    "pointingDelays",
    "tileProgrammingState",
    "temperatures_board",
    "temperatures_fpga0",
    "temperatures_fpga1",
    "pllLocked",
    "timing_pps_present",
    "testGeneratorActive",
    "isBeamformerRunning",
    "channeliserRounding",
    "beamformerTable",
    "beamformerRegions",
    "cspRounding",
    "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0",
    "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1",
    "healthReport",
)

# A line of a healthReport from ska-low-mccs-common's HealthRecorder:
# "<attribute> is in <quality> with value <value>". Group 1 is the line
# without its value.
_HEALTH_REPORT_ATTRIBUTE_LINE = re.compile(r"^(\S+ is in ATTR_\w+) with value ")

# A line of a healthReport once its value is stripped. Group 1 is the
# attribute's quality.
_HEALTH_REPORT_QUALITY_LINE = re.compile(r"^\S+ is in (ATTR_\w+)$")


def _strip_health_report_values(health_report: str) -> str:
    """
    Remove the attribute values from a tile or subrack healthReport.

    If a health report is caused by an attribute that is outside its
    healthy range, the report will update with the attribute value.

    This generates a lot more reports, while the only relevant info
    is which attribute is the cause (the values are still available
    on the actual device)

    This method removes that value and keeps the attribute name and
    state. This is enough information to provide as part of health
    details

    :param health_report: the device's healthReport.
    :return: the report without values.
    """
    stripped: list[str] = []
    in_attribute_lines = False
    for line in health_report.splitlines():
        match = _HEALTH_REPORT_ATTRIBUTE_LINE.match(line)
        if match:
            stripped.append(match.group(1))
            in_attribute_lines = True
        elif not in_attribute_lines:
            stripped.append(line)
    return "\n".join(stripped)


@dataclass(frozen=True)
class _DaisyChainStage:
    """One stage of the beamformer daisy chain check."""

    name: str
    # Called with the component manager. Returns True if the stage
    # passes, False if it fails, or None if it cannot yet be verified.
    check: Callable[[SpsStationComponentManager], bool | None]
    failure_reason: HealthDetailText
    remedy: HealthDetailText
    # Required if, and only if, check can return None.
    unknown_reason: HealthDetailText | None = None


class _BandpassDaqReadRetryError(RuntimeError):
    """Raised to trigger retry when reading bandpass DAQ integrated mode."""


class _TileProxy(DeviceComponentManager):
    """A proxy to a tile, for a station to use."""

    # pylint: disable=too-many-arguments
    def __init__(
        self: _TileProxy,
        fqdn: str,
        station_id: int,
        logical_tile_id: int,
        logger: logging.Logger,
        communication_state_changed_callback: Callable[[CommunicationStatus], None],
        component_state_changed_callback: Callable[[dict[str, Any]], None],
        attribute_changed_callback: Callable,
        event_serialiser: Optional[EventSerialiser] = None,
    ) -> None:
        """
        Initialise a new instance.

        :param fqdn: the FQDN of the device
        :param station_id: the id of the station to which this station
            is to be assigned
        :param logical_tile_id: the id of the tile within this station.
        :param logger: the logger to be used by this object.
        :param component_state_changed_callback: callback to be
            called when the component state changes
        :param communication_state_changed_callback: callback to be
            called when the status of the communications channel between
            the component manager and its component changes
        :param component_state_changed_callback: callback to be
            called when the component state changes
        :param attribute_changed_callback: callback to be called when
            desired attributes change.
        :param event_serialiser: the event serialiser to be used by this object
        """
        self._station_id = station_id
        self._logical_tile_id = logical_tile_id
        self._attribute_changed_callback = attribute_changed_callback
        super().__init__(
            fqdn,
            logger,
            communication_state_changed_callback,
            component_state_changed_callback,
            event_serialiser=event_serialiser,
        )

    def get_change_event_callbacks(self) -> dict[str, Callable]:
        return {
            **super().get_change_event_callbacks(),
            "adcPower": self._on_attribute_change,
            "staticTimeDelays": self._on_attribute_change,
            "preaduLevels": self._on_attribute_change,
            "timing_pps_delay": self._on_attribute_change,
            "ppsDelayCorrection": self._on_attribute_change,
            "tileProgrammingState": self._on_attribute_change,
            "beamformerTable": self._on_attribute_change,
            "beamformerRegions": self._on_attribute_change,
            "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0": (
                self._on_attribute_change
            ),
            "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1": (
                self._on_attribute_change
            ),
            "temperatures_board": self._on_attribute_change,
            "temperatures_fpga0": self._on_attribute_change,
            "temperatures_fpga1": self._on_attribute_change,
            "fortyGPacketCount": self._on_attribute_change,
            "fortyGbCoreConfigurations": self._on_attribute_change,
            # ================================================================
            # sysrefPresent and clockPresent are not subscribed: they are not
            # yet implemented in ska-low-sps-tpm-api, so the tile never pushes
            # events for them and every subscription attempt logs a failure.
            # "clockPresent": self._on_attribute_change,
            # "sysrefPresent": self._on_attribute_change,
            # ================================================================
            "pllLocked": self._on_attribute_change,
            "timing_pps_present": self._on_attribute_change,
            "testGeneratorActive": self._on_attribute_change,
            "isBeamformerRunning": self._on_attribute_change,
            "channeliserRounding": self._on_attribute_change,
            "cspRounding": self._on_attribute_change,
            "healthReport": self._on_attribute_change,
        }

    def get_timestamped_change_event_callbacks(self) -> dict[str, Callable]:
        # The tile stamps its pointing delays with the time they load at.
        return {"pointingDelays": self._on_attribute_change}

    def _on_attribute_change(self, *args: Any, **kwargs: Any) -> None:
        self._attribute_changed_callback(self._logical_tile_id, *args, **kwargs)

    def _device_admin_mode_changed(
        self: _TileProxy,
        event_name: str,
        event_value: AdminMode,
        event_quality: tango.AttrQuality,
    ) -> None:
        super()._device_admin_mode_changed(event_name, event_value, event_quality)
        # Also pass it on, as the beamformer daisy chain needs all tiles ONLINE.
        self._on_attribute_change(event_name, event_value, event_quality)

    def _device_state_changed(
        self: _TileProxy,
        event_name: str,
        event_value: tango.DevState,
        event_quality: tango.AttrQuality,
    ) -> None:
        if event_value == tango.DevState.ON:
            assert self._proxy is not None  # for the type checker
            try:
                __tile_id = self._proxy.logicalTileId
            except tango.DevFailed:
                __tile_id = None
            try:
                __station_id = self._proxy.stationId
            except tango.DevFailed:
                __station_id = None
            if __station_id is not None and __station_id != self._station_id:
                self.logger.warning(
                    f"Expected {self._proxy.dev_name()} stationId "
                    f"{self._station_id}, tile has stationId {__station_id}. "
                    "Is this a configuration issue?"
                )
            if __tile_id is not None and __tile_id != self._logical_tile_id:
                self.logger.warning(
                    f"Expected {self._proxy.dev_name()} logicalTileId "
                    f"{self._logical_tile_id}, tile has logicalTileID "
                    f"{__tile_id}. "
                    "Is this a configuration issue?"
                )
        super()._device_state_changed(event_name, event_value, event_quality)

    def preadu_levels(self: _TileProxy) -> list[float]:
        """
        Return preAdu levels.

        :return: preAdu levels
        """
        assert self._proxy is not None  # for the type checker
        return self._proxy.preaduLevels

    def adc_power(self: _TileProxy) -> list[float]:
        """
        Return adcPower.

        :return: adcPower
        """
        assert self._proxy is not None  # for the type checker
        return self._proxy.adcPower


class _SubrackProxy(DeviceComponentManager):
    """A proxy to a subrack, for a station to use."""

    # pylint: disable=too-many-arguments
    def __init__(
        self: _SubrackProxy,
        fqdn: str,
        logger: logging.Logger,
        communication_state_changed_callback: Callable[[CommunicationStatus], None],
        component_state_changed_callback: Callable[[dict[str, Any]], None],
        attribute_changed_callback: Callable,
        event_serialiser: Optional[EventSerialiser] = None,
    ) -> None:
        """
        Initialise a new instance.

        :param fqdn: the FQDN of the device
        :param logger: the logger to be used by this object.
        :param communication_state_changed_callback: callback
        :param component_state_changed_callback: callback to be
            called when the component state changes
        :param attribute_changed_callback: callback to be called when
            desired attributes change.
        :param event_serialiser: the event serialiser to be used by this object
        """
        self._attribute_changed_callback = attribute_changed_callback
        super().__init__(
            fqdn,
            logger,
            communication_state_changed_callback,
            component_state_changed_callback,
            event_serialiser=event_serialiser,
        )

    def get_change_event_callbacks(self) -> dict[str, Callable]:
        return {
            **super().get_change_event_callbacks(),
            "healthReport": self._on_attribute_change,
        }

    def _on_attribute_change(self, *args: Any, **kwargs: Any) -> None:
        self._attribute_changed_callback(self._name, *args, **kwargs)


class _LMCDaqProxy(DeviceComponentManager):
    """A proxy to a LMC DAQ, for a station to use."""

    # pylint: disable=too-many-arguments
    def __init__(
        self: _LMCDaqProxy,
        fqdn: str,
        station_id: int,
        logger: logging.Logger,
        communication_state_changed_callback: Callable[[CommunicationStatus], None],
        component_state_changed_callback: Callable[[dict[str, Any]], None],
        event_serialiser: Optional[EventSerialiser] = None,
    ) -> None:
        """
        Initialise a new instance.

        :param fqdn: the FQDN of the device
        :param station_id: the id of the station to which this daq
            is to be assigned
        :param logger: the logger to be used by this object.
        :param component_state_changed_callback: callback to be
            called when the component state changes
        :param communication_state_changed_callback: callback to be
            called when the status of the communications channel between
            the component manager and its component changes
        :param component_state_changed_callback: callback to be
            called when the component state changes
        :param event_serialiser: the event serialiser to be used by this object
        """
        self._station_id = station_id
        super().__init__(
            fqdn,
            logger,
            communication_state_changed_callback,
            component_state_changed_callback,
            event_serialiser=event_serialiser,
        )

    def get_change_event_callbacks(self) -> dict[str, Callable]:
        return {
            **super().get_change_event_callbacks(),
            "dataReceivedResult": self._daq_data_callback,
        }

    def _configure_station_id(self: _LMCDaqProxy) -> None:
        assert self._proxy is not None
        # TODO: This can be removed once production is on Daq  ^4.4.0
        self.logger.warning(
            "Configuring station ID on DAQ."
            "Deprecation warning: This configuration step will be removed in "
            "future versions as this is now done directly in Daq as of 4.4.0."
        )
        cfg = json.dumps({"station_id": self._station_id})
        self._proxy.Configure(cfg)

    def _device_state_changed(
        self: _LMCDaqProxy,
        event_name: str,
        event_value: tango.DevState,
        event_quality: tango.AttrQuality,
    ) -> None:
        if (
            self._communication_state == CommunicationStatus.ESTABLISHED
            and event_value == tango.DevState.ON
        ):
            self._configure_station_id()
        super()._device_state_changed(event_name, event_value, event_quality)

    def _daq_data_callback(
        self: _LMCDaqProxy,
        attribute_name: str,
        attribute_data: Any,
        attribute_quality: Any,
    ) -> None:
        """
        Extract bandpass data or data received from event and call cb to update.

        :param attribute_name: Name of attribute that changed.
        :param attribute_data: New value of attribute.
        :param attribute_quality: Validity of attribute change.
        """
        if self._component_state_callback:
            if attribute_name.lower() == "datareceivedresult":
                self.logger.debug("Processing change event for dataReceivedResult")
                self._component_state_callback(dataReceivedResult=attribute_data)
            else:
                self.logger.error(
                    f"Got unexpected change event for: {attribute_name} "
                    "in DaqProxy._daq_data_callback."
                )

    @property
    def receiverIP(self: _LMCDaqProxy) -> str:
        """
        Return the reciever IP of the DAQ.

        :return: the receiver IP of the DAQ.
        """
        assert self._proxy is not None
        return self._proxy.receiverIP

    @property
    def receiverPorts(self: _LMCDaqProxy) -> list[int]:
        """
        Return the reciever ports of the DAQ.

        :return: the receiver ports of the DAQ.
        """
        assert self._proxy is not None
        return self._proxy.receiverPorts


class _BandpassDaqProxy(DeviceComponentManager):
    """A proxy to a Bandpass DAQ, for a station to use."""

    # pylint: disable=too-many-arguments
    def __init__(
        self: _BandpassDaqProxy,
        fqdn: str,
        station_id: int,
        logger: logging.Logger,
        communication_state_changed_callback: Callable[[CommunicationStatus], None],
        component_state_changed_callback: Callable[[dict[str, Any]], None],
        event_serialiser: Optional[EventSerialiser] = None,
    ) -> None:
        """
        Initialise a new instance.

        :param fqdn: the FQDN of the device
        :param station_id: the id of the station to which this daq
            is to be assigned
        :param logger: the logger to be used by this object.
        :param component_state_changed_callback: callback to be
            called when the component state changes
        :param communication_state_changed_callback: callback to be
            called when the status of the communications channel between
            the component manager and its component changes
        :param component_state_changed_callback: callback to be
            called when the component state changes
        :param event_serialiser: the event serialiser to be used by this object
        """
        self._station_id = station_id
        super().__init__(
            fqdn,
            logger,
            communication_state_changed_callback,
            component_state_changed_callback,
            event_serialiser=event_serialiser,
        )

    def get_change_event_callbacks(self) -> dict[str, Callable]:
        return {
            **super().get_change_event_callbacks(),
            "xPolBandpass": self._daq_data_callback,
            "yPolBandpass": self._daq_data_callback,
        }

    def _configure_station_id(self: _BandpassDaqProxy) -> None:
        assert self._proxy is not None
        # TODO: This can be removed once production is on Daq  ^4.4.0
        self.logger.warning(
            "Configuring station ID on DAQ."
            "Deprecation warning: This configuration step will be removed in "
            "future versions as this is now done directly in Daq as of 4.4.0."
        )
        cfg = json.dumps({"station_id": self._station_id})
        self._proxy.Configure(cfg)

    def _device_state_changed(
        self: _BandpassDaqProxy,
        event_name: str,
        event_value: tango.DevState,
        event_quality: tango.AttrQuality,
    ) -> None:
        if (
            self._communication_state == CommunicationStatus.ESTABLISHED
            and event_value == tango.DevState.ON
        ):
            self._configure_station_id()
        super()._device_state_changed(event_name, event_value, event_quality)

    def _daq_data_callback(
        self: _BandpassDaqProxy,
        attribute_name: str,
        attribute_data: Any,
        attribute_quality: Any,
    ) -> None:
        """
        Extract bandpass data or data received from event and call cb to update.

        :param attribute_name: Name of attribute that changed.
        :param attribute_data: New value of attribute.
        :param attribute_quality: Validity of attribute change.
        """
        if self._component_state_callback:
            if attribute_name.lower() == "xpolbandpass":
                self.logger.debug("Processing change event for xPolBandpass")
                self._component_state_callback(xPolBandpass=attribute_data)
            elif attribute_name.lower() == "ypolbandpass":
                self.logger.debug("Processing change event for yPolBandpass")
                self._component_state_callback(yPolBandpass=attribute_data)
            else:
                self.logger.error(
                    f"Got unexpected change event for: {attribute_name} "
                    "in DaqProxy._daq_data_callback."
                )


class _WrenProxy(DeviceComponentManager):
    """A proxy to a WREN for a station to use."""

    # pylint: disable=too-many-arguments
    def __init__(
        self,
        fqdn: str,
        logger: logging.Logger,
        communication_state_changed_callback: Callable[[CommunicationStatus], None],
        component_state_changed_callback: Callable[[dict[str, Any]], None],
        attribute_changed_callback: Callable,
        event_serialiser: Optional[EventSerialiser] = None,
    ) -> None:
        """
        Initialise a new instance.

        :param fqdn: the FQDN of the device
        :param logger: the logger to be used by this object.
        :param component_state_changed_callback: callback to be
            called when the component state changes
        :param communication_state_changed_callback: callback to be
            called when the status of the communications channel between
            the component manager and its component changes
        :param component_state_changed_callback: callback to be
            called when the component state changes
        :param attribute_changed_callback: callback to be called when
            desired attributes change.
        :param event_serialiser: the event serialiser to be used by this object
        """
        self._attribute_changed_callback = attribute_changed_callback
        super().__init__(
            fqdn,
            logger,
            communication_state_changed_callback,
            component_state_changed_callback,
            event_serialiser=event_serialiser,
        )

        # Create an event to store whether the health state is ok
        self._health_state_ok = threading.Event()

    def get_change_event_callbacks(self) -> dict[str, Callable]:
        return {
            **super().get_change_event_callbacks(),
            # WREN explains its health in healthInfo, not healthReport.
            "healthInfo": self._on_attribute_change,
        }

    def _on_attribute_change(self, *args: Any, **kwargs: Any) -> None:
        self._attribute_changed_callback(self._name, *args, **kwargs)

    def _update_health(
        self,
    ) -> None:
        """Override the _update_health method."""
        # The DeviceComponentManager expects the device to have admin mode
        # ONLINE. The WREN simulator device does not have admin mode so lets
        # just set the health state regardless of the admin mode.
        health = self._device_health_state
        if self._health != health:
            self._health = health
            if self._component_state_callback is not None:
                self._component_state_callback(health=self._health)

        # Update the health state ok event
        self._update_health_state_ok(health)

    def _update_health_state_ok(self, health: HealthState | None) -> None:
        """
        Update the health state ok event.

        :param health: The current health.

        """
        # Set or clear the event depending on whether it is ok
        if health == HealthState.OK:
            self._health_state_ok.set()
        else:
            self._health_state_ok.clear()

    def update_health_state(self) -> None:
        """Update the health state."""
        # Get the health state directly to ensure that if it is already ok and
        # doesn't change we can pass immediately.
        self._health = self._proxy.healthState if self._proxy else None

        # Update the health state ok event
        self._update_health_state_ok(self._health)

    @property
    def health_state_ok(self) -> threading.Event:
        """
        Return the health state ok event.

        :returns: The health state ok event.

        """
        return self._health_state_ok


# pylint: disable=too-many-instance-attributes
class SpsStationComponentManager(
    MccsBaseComponentManager, TaskExecutorComponentManager
):
    """A component manager for a station."""

    RFC_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

    # pylint: disable=too-many-arguments, too-many-locals, too-many-statements
    #  pylint: disable=too-many-branches
    def __init__(
        self: SpsStationComponentManager,
        station_id: int,
        subrack_fqdns: Sequence[str],
        tile_fqdns: Sequence[str],
        lmc_daq_trl: str,
        bandpass_daq_trl: str,
        calibration_daq_trl: str,
        wren_trl: str,
        sdn_first_interface: ipaddress.IPv4Interface,
        sdn_gateway: ipaddress.IPv4Address | None,
        csp_ingest_ip: ipaddress.IPv4Address | None,
        channeliser_rounding: list[int] | None,
        csp_rounding: int,
        antenna_config_uri: Optional[list[str]],
        start_bandpasses_in_initialise: bool,
        bandpass_integration_time: float,
        wren_health_check_fail_on_timeout: bool,
        wren_health_check_timeout: float,
        logger: logging.Logger,
        communication_state_changed_callback: Callable[[CommunicationStatus], None],
        component_state_changed_callback: Callable[..., None],
        tile_health_changed_callback: Callable[[str, Optional[HealthState]], None],
        subrack_health_changed_callback: Callable[[str, Optional[HealthState]], None],
        wren_health_changed_callback: Callable[[str, Optional[HealthState]], None],
        tile_group: tango.Group,
        event_serialiser: Optional[EventSerialiser] = None,
    ) -> None:
        """
        Initialise a new instance.

        :param station_id: the id of this station
        :param subrack_fqdns: FQDNs of the Tango devices which manage this
            station's subracks
        :param tile_fqdns: FQDNs of the Tango devices which manage this
            station's TPMs
        :param lmc_daq_trl: The TRL of this Station's DAQ Receiver for general LMC use.
            Could be empty if the device property is not set.
        :param bandpass_daq_trl: The TRL of this Station's DAQ Receiver for bandpasses.
            Could be empty if the device property is not set.
        :param calibration_daq_trl: The TRL of this Station's DAQ Receiver for
            calibration data. Could be empty if the device property is not set.
        :param wren_trl: The TRL of this Station's WREN instance.
            Could be empty if the device property is not set.
        :param sdn_first_interface: CIDR-style IP address with mask,
            for the first interface in the block assigned for science data
            For example, "10.130.0.1/25" means
            "address 10.130.0.1 on network 10.130.0.0/25".
        :param sdn_gateway: IP address of the SDN gateway,
            or None if the network has no gateway.
        :param csp_ingest_ip: IP address of the CSP ingest for this station.
        :param channeliser_rounding: The channeliser rounding to use for this station.
        :param csp_rounding: The CSP rounding to use for this station.
            An integer value between 0 and 7.
            Currently the underlying library accepts a list of 384 values
            (one for each coarse channel sent to CSP)
            but it actually only uses the first one of these.
            Until it is updated to support a full list,
            we restrict this interface to one integer.
        :param antenna_config_uri: location of the antenna mapping file
        :param start_bandpasses_in_initialise: whether to start bandpasses
            in initialise.
        :param bandpass_integration_time: the integration time for channelised data
            capture started in initialise.
        :param wren_health_check_fail_on_timeout: Should initialise fail in
            WREN health check times-out
        :param wren_health_check_timeout: The timeout for the WREN initialisation
        :param logger: the logger to be used by this object.
        :param communication_state_changed_callback: callback to be
            called when the status of the communications channel between
            the component manager and its component changes
        :param component_state_changed_callback: callback to be
            called when the component state changes
        :param tile_health_changed_callback: callback to be
            called when a tile's health changed
        :param subrack_health_changed_callback: callback to be
            called when a subrack's health changed
        :param wren_health_changed_callback: callback to be
            called when a WREN's health changed
        :param event_serialiser: the event serialiser to be used by this object.
        :param tile_group: An optional injected group.
        """
        self._event_serialiser = event_serialiser
        self._lmc_daq_proxy: Optional[_LMCDaqProxy] = None
        self._bandpass_daq_proxy: Optional[_BandpassDaqProxy] = None
        self._calibration_daq_proxy: Optional[_LMCDaqProxy] = None
        self._wren_proxy: Optional[_WrenProxy] = None
        self._bandpass_integration_time = bandpass_integration_time
        self._station_id = station_id
        self._lmc_daq_trl = lmc_daq_trl
        self._bandpass_daq_trl = bandpass_daq_trl
        self._calibration_daq_trl = calibration_daq_trl
        self._wren_trl = wren_trl
        self._wren_health_check_fail_on_timeout = wren_health_check_fail_on_timeout
        self._wren_health_check_timeout = wren_health_check_timeout
        self._start_bandpasses_in_initialise = start_bandpasses_in_initialise
        self._is_configured = False
        self._on_called = False

        self._device_communication_state_lock = threading.Lock()
        self._communication_states = {
            fqdn: CommunicationStatus.DISABLED
            for fqdn in list(subrack_fqdns) + list(tile_fqdns)
        }

        self._power_state_lock = threading.RLock()
        self._tile_power_states = {fqdn: PowerState.UNKNOWN for fqdn in tile_fqdns}
        self._tile_id_mapping: dict[str, int] = {}  # Now obsolete?
        self._tile_fqdns = list(tile_fqdns)  # indexed by logical tile id
        # The latest healthReport of each tile and subrack, without values.
        self._sub_device_health_reports: dict[str, str] = {}
        self._number_of_tiles = len(tile_fqdns)
        # cppTango doesn't handle None in a list of floats well, so unknown
        # per-tile readings are represented as an np.nan-filled np.ndarray
        # rather than None.
        self._adc_power: dict[int, np.ndarray] = {}
        self._static_delays: dict[int, np.ndarray] = {}
        self._preadu_levels: dict[int, np.ndarray] = {}
        self._hw_pointing_delays: dict[int, np.ndarray] = {}
        # The Unix time each tile's pointing delays load at, or None if unknown.
        self._hw_pointing_delays_load_time: dict[int, Optional[float]] = {}
        # None until the tile has reported, or when its reading is INVALID.
        self._tile_admin_modes: dict[int, AdminMode | None] = {}
        self._tile_40g_packet_counts: dict[int, dict[str, Any] | None] = {}
        self._beamformer_daisy_chain_valid: Optional[bool] = None
        self._tile_40g_core_configs: dict[int, list[dict[str, Any]] | None] = {}
        self._tile_data_routing_valid: Optional[bool] = None
        self._beamformer_daisy_chain_details: dict[str, str] | None = None
        # None when the final tile's count is INVALID.
        self._final_tile_fpga0_flagged_count: Optional[int] = 0
        self._final_tile_fpga1_flagged_count: Optional[int] = 0
        self._final_tile_beamformer_flagged_count_ok: Optional[bool] = None
        self._final_tile_beamformer_flagged_count_details: dict[str, str] | None = None
        for logical_tile_id in range(self._number_of_tiles):
            self._adc_power[logical_tile_id] = np.full(TileData.ADC_CHANNELS, np.nan)
            self._static_delays[logical_tile_id] = np.full(
                TileData.ADC_CHANNELS, np.nan
            )
            self._preadu_levels[logical_tile_id] = np.full(
                TileData.ADC_CHANNELS, np.nan
            )
            self._hw_pointing_delays[logical_tile_id] = np.full((48, 32), np.nan)
            self._tile_admin_modes[logical_tile_id] = None
            self._tile_40g_packet_counts[logical_tile_id] = None
            self._tile_40g_core_configs[logical_tile_id] = None
        # TODO
        # tile proxies should be a list (ordered, indexable) not a dictionary.
        # logical tile ID is assigned globally, is not a property assigned
        # by the station
        self._tile_proxies: dict[str, _TileProxy] = {}
        for logical_tile_id, tile_fqdn in enumerate(tile_fqdns):
            self._tile_proxies[tile_fqdn] = _TileProxy(
                tile_fqdn,
                station_id,
                logical_tile_id,
                logger,
                functools.partial(self._device_communication_state_changed, tile_fqdn),
                functools.partial(self._tile_state_changed, tile_fqdn),
                self._on_tile_attribute_change,
                event_serialiser=self._event_serialiser,
            )
            # TODO: Extracting tile id from TRL of the form "low-mccs/tile/s8-1-tpm01"
            # But this code should not be relying on assumptions about TRL structure
            self._tile_id_mapping[tile_fqdn.split("-")[-1][3:]] = logical_tile_id

        self._tile_group = tile_group

        self._subrack_proxies = {
            subrack_fqdn: _SubrackProxy(
                subrack_fqdn,
                logger,
                functools.partial(
                    self._device_communication_state_changed, subrack_fqdn
                ),
                functools.partial(self._subrack_state_changed, subrack_fqdn),
                self._on_subrack_attribute_change,
                event_serialiser=self._event_serialiser,
            )
            for subrack_id, subrack_fqdn in enumerate(subrack_fqdns)
        }
        if self._lmc_daq_trl:
            # TODO: Detect a bad daq trl.
            self._lmc_daq_proxy = _LMCDaqProxy(
                self._lmc_daq_trl,
                station_id,
                logger,
                functools.partial(
                    self._device_communication_state_changed, self._lmc_daq_trl
                ),
                functools.partial(self._lmc_daq_state_changed, self._lmc_daq_trl),
                event_serialiser=self._event_serialiser,
            )
            self._lmc_daq_power_state = {lmc_daq_trl: PowerState.UNKNOWN}
        if self._bandpass_daq_trl:
            # TODO: Detect a bad daq trl.
            self._bandpass_daq_proxy = _BandpassDaqProxy(
                self._bandpass_daq_trl,
                station_id,
                logger,
                functools.partial(
                    self._device_communication_state_changed, self._bandpass_daq_trl
                ),
                functools.partial(
                    self._bandpass_daq_state_changed, self._bandpass_daq_trl
                ),
                event_serialiser=self._event_serialiser,
            )
            self._bandpass_daq_power_state = {bandpass_daq_trl: PowerState.UNKNOWN}
        if self._calibration_daq_trl:
            self._calibration_daq_proxy = _LMCDaqProxy(
                self._calibration_daq_trl,
                station_id,
                logger,
                functools.partial(
                    self._device_communication_state_changed, self._calibration_daq_trl
                ),
                functools.partial(
                    self._calibration_daq_state_changed, self._calibration_daq_trl
                ),
                event_serialiser=self._event_serialiser,
            )
            self._calibration_daq_power_state = {
                calibration_daq_trl: PowerState.UNKNOWN
            }

        # Create the WREN proxy and WREN power state variable. If the WREN TRL
        # isn't set, create an empty dict for the WREN power state
        if self._wren_trl:
            # TODO: Detect a bad wren trl.
            self._wren_proxy = _WrenProxy(
                self._wren_trl,
                logger,
                functools.partial(
                    self._device_communication_state_changed, self._wren_trl
                ),
                functools.partial(self._wren_state_changed, self._wren_trl),
                self._on_wren_attribute_change,
                event_serialiser=self._event_serialiser,
            )
            self._wren_power_state = {wren_trl: PowerState.UNKNOWN}
        else:
            self._wren_power_state = {}

        self._subrack_power_states = {
            fqdn: PowerState.UNKNOWN for fqdn in subrack_fqdns
        }
        self._tile_health_changed_callback = tile_health_changed_callback
        self._subrack_health_changed_callback = subrack_health_changed_callback
        self._wren_health_changed_callback = wren_health_changed_callback
        # configuration parameters
        # more to come
        self._csp_ingest_address = str(csp_ingest_ip) if csp_ingest_ip else "0.0.0.0"
        self._csp_ingest_port = 4660
        self._csp_source_port = 0xF0D0
        self._csp_spead_format = "SKA"

        # TODO: this needs to be scaled,
        self.tile_attributes_to_subscribe = [
            "adcPower",
            "staticTimeDelays",
            "preaduLevels",
            "timing_pps_delay",
            "tileProgrammingState",
        ]

        self._source_port = 0xF0D0
        self._destination_port: int = 4660

        self._sdn_first_address = sdn_first_interface.ip
        self._sdn_netmask = str(sdn_first_interface.netmask)
        self._sdn_gateway: str | None = str(sdn_gateway) if sdn_gateway else None

        self._lmc_integrated_mode_locked = False
        self._lmc_integrated_mode = "1G"
        self._lmc_integrated_ip = "0.0.0.0"
        self._lmc_integrated_port = self._destination_port
        self._lmc_channel_payload_length = 1024
        self._lmc_beam_payload_length = 1024

        self._lmc_mode = "10G"
        self._lmc_ip = "0.0.0.0"
        self._lmc_port = self._destination_port
        self._lmc_payload_length = 8192

        self._calibration_ip = "0.0.0.0"
        self._calibration_port = self._destination_port

        self._desired_beamformer_table = np.zeros(shape=(48, 7), dtype=int)
        self._desired_beamformer_table[0] = [128, 0, 0, 0, 0, 0, 0]
        self._beamformer_table = np.zeros(shape=(48, 7), dtype=int)
        self._beamformer_table[0] = [128, 0, 0, 0, 0, 0, 0]
        self._beamformer_regions = np.zeros(shape=(48, 8), dtype=int)
        self._pps_delays = [0] * 16
        self._pps_delay_spread = 0
        self._pps_delays_reported: set[int] = set()
        self._pps_delay_corrections = [0] * 16
        self._tile_programming_state: list[str] = ["Unknown"] * self._number_of_tiles
        self._channeliser_rounding = channeliser_rounding or ([3] * 512)
        # The configured rounding, written back to the tiles, and the final
        # tile's reported rounding, which may be INVALID.
        self._desired_csp_rounding = [csp_rounding] * 384
        self._csp_rounding = [csp_rounding] * 384

        # Caches kept current from tile change-event subscriptions (see
        # _on_tile_attribute_change), so that reading a station-level
        # summary attribute doesn't require a live per-tile round trip.
        # The temperature caches back attributes that expose a list of
        # floats directly to Tango (boardTemperaturesSummary/
        # fpgaTemperaturesSummary), and cppTango doesn't handle None in a
        # list of floats well -- so unknown values are represented as
        # np.nan rather than None.
        self._board_temperatures: np.ndarray = np.full(self._number_of_tiles, np.nan)
        self._fpga1_temperatures: np.ndarray = np.full(self._number_of_tiles, np.nan)
        self._fpga2_temperatures: np.ndarray = np.full(self._number_of_tiles, np.nan)
        # These caches only ever back a single scalar DevBoolean attribute
        # (via all()/any()), so there's no list-of-floats-with-a-hole for
        # cppTango to choke on -- None is fine here.
        self._pll_locked: list[bool | None] = [None] * self._number_of_tiles
        self._pps_present: list[bool | None] = [None] * self._number_of_tiles
        self._test_generator_active: list[bool | None] = [None] * self._number_of_tiles
        self._is_beamformer_running: list[bool | None] = [None] * self._number_of_tiles
        self._channeliser_roundings: np.ndarray = np.zeros([16, 512], dtype=np.int32)
        self._pps_delay_corrections_reported: set[int] = set()
        # Logical ids of tiles we currently have communication established
        # with, so that caches are only invalidated when a tile drops out,
        # and events from a tile we have lost are dropped. Only touched on
        # the event serialiser thread (when there is one), in order with
        # the tile's attribute events, so needs no lock.
        self._tiles_established: set[int] = set()
        self._desired_static_delays: None | list[float] = None
        self._desired_preadu_levels: None | list[float] = None
        self._base_mac_address = 0x620000000000 + int(self._sdn_first_address)

        self._antenna_info: dict[int, dict[str, Union[int, dict[str, float]]]] = {}

        self._antenna_mapping: dict[int, dict[str, int]] = {}
        self._cable_lengths: dict[int, float] = {}
        self.last_pointing_delays = [0.0] * 513

        # Flag for whether to execute MccsTile batch commands async or sync.
        self.excecute_async = True

        self._power_command_in_progress = (
            threading.Lock()
        )  # Used to lock DevState during power command execution.

        super().__init__(
            logger,
            communication_state_changed_callback,
            component_state_changed_callback,
            power=PowerState.UNKNOWN,
            fault=None,
            is_configured=None,
            adc_power=None,
        )

        # TaskExecutorComponentManager hard-codes the task executor it creates and
        # offers no hook to substitute one, so swap in the station's own
        # concurrency mechanism here. Nothing has been submitted to the executor
        # created by the superclass, so discarding it is safe.
        # It is possible to change the base class behaviour, however as we might
        # be deleting the component managers anyway, this little bit of jank can live.
        self._task_executor.shutdown()
        self._task_executor = LanedTaskExecutor(  # type: ignore[assignment]
            extra_lanes=[_CALIBRATION_LANE],
            unhandled_exception_callback=self._on_unhandled_exception,
        )

        optional_devices: dict[str, DeviceComponentManager] = {}
        if self._lmc_daq_proxy:
            optional_devices[self._lmc_daq_trl] = self._lmc_daq_proxy
        if self._bandpass_daq_proxy:
            optional_devices[self._bandpass_daq_trl] = self._bandpass_daq_proxy
        if self._calibration_daq_proxy:
            optional_devices[self._calibration_daq_trl] = self._calibration_daq_proxy
        if self._wren_proxy:
            optional_devices[self._wren_trl] = self._wren_proxy

        self._communication_manager = CommunicationManager(
            self._update_communication_state,
            self._update_component_state,
            self.logger,
            self._subrack_proxies,
            self._tile_proxies,
            optional_devices,
        )

        self.self_check_manager = SpsStationSelfCheckManager(
            component_manager=self,
            logger=self.logger,
            tile_trls=list(self._tile_proxies.keys()),
            subrack_trls=list(self._subrack_proxies.keys()),
            daq_trl=self._lmc_daq_trl,
            wren_trl=self._wren_trl,
        )

        self.acquiring_data_for_calibration = threading.Event()
        self.calibration_data_received_queue = UniqueQueue(logger=self.logger)
        # TRL of the DAQ actually targeted by the in-progress calibration
        # acquisition (LMC and Calibration DAQ may both be configured and
        # both live -- only events from this one should feed the queue).
        self._active_calibration_daq_trl = ""

        if antenna_config_uri:
            logger.debug("Retrieving antenna mapping.")
            self._get_mappings(antenna_config_uri)
        else:
            logger.debug("No antenna mapping provided, skipping")

    def cleanup(self: SpsStationComponentManager) -> None:
        """
        Cleanup resources held by the component manager.

        This includes cleaning up resources held by all sub-component managers.
        """
        self._communication_manager.shutdown()
        if self._lmc_daq_proxy:
            self._lmc_daq_proxy.cleanup()
        if self._bandpass_daq_proxy:
            self._bandpass_daq_proxy.cleanup()
        if self._calibration_daq_proxy:
            self._calibration_daq_proxy.cleanup()
        if self._wren_proxy:
            self._wren_proxy.cleanup()
        for tile_proxy in self._tile_proxies.values():
            tile_proxy.cleanup()
        for subrack_proxy in self._subrack_proxies.values():
            subrack_proxy.cleanup()
        self.self_check_manager.cleanup()
        super().cleanup()

        # Superclass cleanup currently not implemented.
        # Expected in future versions.
        # super().cleanup()

    def submit_calibration_task(
        self: SpsStationComponentManager,
        func: Callable,
        args: Any = None,
        kwargs: Any = None,
        is_cmd_allowed: Optional[Callable[[], bool]] = None,
        task_callback: Optional[Callable] = None,
    ) -> tuple[TaskStatus, str]:
        """
        Submit a task to the calibration lane of the task executor.

        Tasks submitted here run independently of the tasks submitted with
        :py:meth:`!submit_task`, so a calibration acquisition does not stop other
        commands from executing. ``Abort`` still aborts them, as it aborts every
        lane.

        :param func: function/bound method to be run
        :param args: positional arguments to the function
        :param kwargs: keyword arguments to the function
        :param is_cmd_allowed: sanity check for func
        :param task_callback: callback to be called whenever the status of the
            task changes.

        :return: tuple of TaskStatus & message
        """
        return self._laned_task_executor.submit_to(
            _CALIBRATION_LANE,
            func,
            args,
            kwargs,
            is_cmd_allowed,
            task_callback=task_callback,
        )

    @property
    def _laned_task_executor(
        self: SpsStationComponentManager,
    ) -> LanedTaskExecutor:
        """
        Return the task executor, typed as the laned one this station installs.

        :return: this station's task executor.
        """
        return cast(LanedTaskExecutor, self._task_executor)

    def _read_lmc_integrated_mode_from_bandpass_daq(
        self: SpsStationComponentManager,
        log_context: str,
    ) -> str | None:
        """
        Read integrated mode selection from the bandpass DAQ device.

        :param log_context: short string describing the caller for logging.

        :returns: "1G" or "40G" on successful attribute read, else None.
        """
        try:
            return self._read_lmc_integrated_mode_from_bandpass_daq_with_retry(
                log_context
            )
        except _BandpassDaqReadRetryError as exc:
            if (
                self._bandpass_daq_proxy is None
                or self._bandpass_daq_proxy._proxy is None
            ):
                self.logger.warning(
                    "Bandpass DAQ proxy not ready during "
                    f"{log_context}; defaulting integrated mode to 1G."
                )
            else:
                last_error = exc.__cause__ or exc
                self.logger.warning(
                    "Unable to read bandpassLoadBalancerEnabled during "
                    f"{log_context}; defaulting integrated mode to 1G. "
                    f"Last error: {last_error}"
                )
            return None

    @exp_backoff(
        _BandpassDaqReadRetryError,
        max_tries=_LMC_INTEGRATED_MODE_RETRY_ATTEMPTS,
        initial_delay=_LMC_INTEGRATED_MODE_RETRY_DELAY,
        factor=1.0,
    )
    def _read_lmc_integrated_mode_from_bandpass_daq_with_retry(
        self: SpsStationComponentManager,
        log_context: str,
    ) -> str | None:
        """
        Read integrated mode selection from the bandpass DAQ device with retry.

        This is just so the calling func does not raise exceptions on retry exhaust.

        :param log_context: short string describing the caller for logging.

        :returns: "1G" or "40G" on successful attribute read, else None.

        :raises _BandpassDaqReadRetryError: if the bandpass DAQ proxy is not ready or
            the attribute read fails.
        """
        if self._bandpass_daq_proxy is None or self._bandpass_daq_proxy._proxy is None:
            self.logger.info(
                "Bandpass DAQ proxy not ready during " f"{log_context}. Retrying."
            )
            raise _BandpassDaqReadRetryError("Bandpass DAQ proxy not ready")
        try:
            use_1g = self._bandpass_daq_proxy._proxy.bandpassLoadBalancerEnabled
            mode = "40G" if use_1g is False else "1G"
            self.logger.info(
                "Resolved LMC integrated mode from bandpass DAQ during "
                f"{log_context}: {mode}"
            )
            return mode
        except AttributeError:
            self.logger.info(
                "Bandpass DAQ does not expose bandpassLoadBalancerEnabled "
                f"during {log_context}; defaulting integrated mode to 1G."
            )
            return None
        except tango.DevFailed as exc:
            self.logger.info(
                "Bandpass DAQ not ready to read bandpassLoadBalancerEnabled "
                f"during {log_context}. Retrying."
            )
            raise _BandpassDaqReadRetryError(
                "Unable to read bandpassLoadBalancerEnabled"
            ) from exc

    def _port_to_antenna_order(
        self: SpsStationComponentManager,
        antenna_mapping: dict[int, dict[str, int]],
        data: np.ndarray,
    ) -> np.ndarray:
        """
        Reorder bandpass data from port order to antenna order.

        Data is a 2D array expected in blocks ordered by TPM number and each block
            is expected in TPM port order.

        :param antenna_mapping: A mapping of antenna to tpm and ports.
            dict[ant_id: (tpm_id, tpm_x_port, tpm_y_port)]
        :param data: Full station data in TPM and port order.
        :returns: Full station data in Antenna order or `None` if the operation failed.
        """
        if antenna_mapping == {}:
            self.logger.warning(
                "No antenna mapping provided, returning data unmodified and exiting.",
            )
            return data
        ordered_data = np.zeros(data.shape)
        nof_antennas_per_tile = TileData.ANTENNA_COUNT
        skipped_antennas: bool = False
        try:
            for antenna in range(1, data.shape[0] + 1):  # 1 based antenna numbering
                tpm_number = int(antenna_mapping[antenna]["tpm"])
                tile_base_index = tpm_number * nof_antennas_per_tile
                # So long as X and Y pols are always on adjacent ports this should work.
                tpm_port_number = antenna_mapping[antenna]["tpm_x_channel"]
                port_offset = int(tpm_port_number // 2)
                antenna_index = tile_base_index + port_offset
                ordered_data[antenna - 1, :] = data[antenna_index, :]
        except KeyError:
            # Generally we'll get here when we have fewer than 256 antennas.
            # Keep a note if we skipped some but don't flood the logs.
            skipped_antennas = True
        except Exception as e:  # pylint: disable=broad-exception-caught
            self.logger.error(
                "Caught exception in "
                f"SpsStationComponentManager._port_to_antenna_order: {repr(e)}"
            )
        if skipped_antennas:
            self.logger.warning(
                "Data remapped but some antennas that were not found were skipped."
            )

        return ordered_data

    @staticmethod
    def _find_by_key(data: dict, target: str) -> Any:
        """
        Search nested dict breadth-first for the first target key and return its value.

        This method is used to find station and antenna config within Low platform spec
        files, and should eventually be replaced by functions specifically designed to
        parse these files, aware of schema versions, etc, probably within ska-telmodel.

        :param data: generic nested dictionary to traverse through.
        :param target: key to find the first value of.

        :returns: the next value for given key.
        """
        bfs_queue = list(data.items())
        while bfs_queue:
            key, value = bfs_queue.pop(0)
            if key == target:
                return value
            if isinstance(value, dict):
                bfs_queue.extend(value.items())
        return None

    def _get_mappings(
        self: SpsStationComponentManager,
        antenna_config_uri: list[str],
    ) -> None:
        """
        Get mappings from TelModel.

        :param antenna_config_uri: Repo and filepath for antenna mapping config
        """
        (
            antenna_mapping_uri,
            antenna_mapping_filepath,
        ) = antenna_config_uri

        try:
            tmdata = TMData([antenna_mapping_uri])
        except Exception as e:  # pylint: disable=broad-except
            self.logger.error(f"Unable to create TMData object, check uri. Error: {e}")
            return

        try:
            full_dict = tmdata[antenna_mapping_filepath].get_dict()
        except Exception as e:  # pylint: disable=broad-except
            self.logger.error(
                "Unable to create dictionary from imported TMData,"
                f"check uploaded TelModel data. Error: {e}"
            )
            return

        stations = self._find_by_key(full_dict, "stations")
        if not stations:
            self.logger.error(
                f"Couldn't find station {self._station_id} in imported TMData."
            )
            return

        # Look through all the stations on this cluster, find antennas on this station.
        antennas = {}
        tpms = {}
        for station_config in stations.values():
            if station_config["id"] == self._station_id:
                antennas = self._find_by_key(station_config, "antennas")
                tpms = self._find_by_key(station_config, "tpms")
                break

        if not antennas:
            self.logger.error(f"Couldn't find antennas on station {self._station_id}.")
            return

        if not tpms:
            self.logger.error(f"Couldn't find tpms on station {self._station_id}.")
            return

        try:
            for _, antenna_config in antennas.items():
                antenna_number: int = int(antenna_config["eep"])  # 1 based numbering
                tpm_name: str = antenna_config["tpm"]
                # Look up the TPM's logical ID from the TPMs config
                if tpm_name not in tpms:
                    self.logger.warning(
                        f"Antenna {antenna_number} references unknown TPM {tpm_name}"
                    )
                    continue
                tpm_id: int = tpms[tpm_name]["id"]
                self._antenna_mapping[antenna_number] = {
                    "tpm": tpm_id,  # 0-based logical TPM ID
                    "tpm_x_channel": antenna_config["tpm_x_channel"],
                    "tpm_y_channel": antenna_config["tpm_y_channel"],
                    "delay": antenna_config["delay"],
                }
                # Construct labels for bandpass data.
                self._antenna_info[antenna_number] = {
                    "station_id": self._station_id,
                    "tpm_id": tpm_id,
                    "antenna_location": antenna_config["location_offset"],
                }
        except KeyError as err:
            self.logger.error(
                "Antenna mapping dictionary structure not as expected, skipping, "
                f"err: {err}",
            )

        self.logger.debug("Successfully loaded antenna mapping.")

    def _update_static_delays(
        self: SpsStationComponentManager,
    ) -> list[float]:
        """
        Fetch static delays from the TelModel config.

        :returns: list of static delays in tile/channel order
        """
        tile_delays = [
            [0] * TileData.ADC_CHANNELS for _ in range(len(self._tile_proxies))
        ]
        for antenna_config in self._antenna_mapping.values():
            tile_logical_id = antenna_config["tpm"]
            if tile_logical_id >= len(self._tile_proxies):
                self.logger.warning(
                    f"Antenna references tile with logical ID {tile_logical_id}, "
                    f"but only {len(self._tile_proxies)} tiles are deployed. "
                    "Skipping this antenna."
                )
                continue
            tile_delays[tile_logical_id][antenna_config["tpm_x_channel"]] = (
                antenna_config.get("delay_x", antenna_config["delay"])
            )
            tile_delays[tile_logical_id][antenna_config["tpm_y_channel"]] = (
                antenna_config.get("delay_y", antenna_config["delay"])
            )
        for tile_no, tile in enumerate(tile_delays):
            self.logger.debug(f"Delays for tile logcial id {tile_no} = {tile}")
        return [
            channel_delay
            for channel_delays in tile_delays
            for channel_delay in channel_delays
        ]

    def _calculate_delays_per_tile(
        self: SpsStationComponentManager,
        antenna_order_delays: list[float],
    ) -> dict[int, list[float]]:
        # Distribute delays, in EEP antenna order, to individual tiles.
        beam_index = antenna_order_delays[0]

        # pre-allocate arrays for each of our tiles
        tile_delays: dict[int, list] = {}
        # element 0: beam index
        # odd elements: delay
        # even elements: delay rate
        for tile_proxy in self._tile_proxies.values():
            assert tile_proxy._proxy is not None
            tile_no = tile_proxy._proxy.logicalTileId
            tile_delays[tile_no] = [beam_index] + [0.0] * TileData.ADC_CHANNELS

        # remove element 0 from antenna_order_delays to aid in indexing,
        # we have used it now
        antenna_order_delays = antenna_order_delays[1:]

        # This array should now be of even length as it corresponds to pairs of
        # delay/delay rates
        assert len(antenna_order_delays) % 2 == 0

        for antenna_id in self._antenna_mapping:
            antenna_no = antenna_id - 1  # Keep it zero-based

            delay = antenna_order_delays[antenna_no * 2]
            delay_rate = antenna_order_delays[antenna_no * 2 + 1]

            # Fetch which tpm this antenna belongs to
            tile_no = self._antenna_mapping[antenna_no + 1]["tpm"]
            channel = (
                self._antenna_mapping[antenna_no + 1]["tpm_y_channel"] // 2
            )  # y channel, even

            # We may have mapping for devices we don't have deployed
            if tile_no in tile_delays:
                tile_delays[tile_no][(channel) * 2 + 1] = delay
                tile_delays[tile_no][(channel) * 2 + 2] = delay_rate

        return tile_delays

    def _pointing_delays_at_newest_load_time(
        self: SpsStationComponentManager,
    ) -> tuple[Optional[float], dict[int, np.ndarray]]:
        """
        Bring every tile's pointing delays to the newest load time of any tile.

        Each tile reads back its delays at its own time, so tiles can be on
        different delay sets. The firmware applies each delay as
        delay + delay_rate * (t - load_time). So each tile's delays are moved to
        the newest load time with its own delay rates, and all tiles then
        describe the same instant. A tile with no load time is NaN.

        :return: the newest load time as a Unix time, or None if no tile has
            one, and each tile's delays and delay rates at that time.
        """
        load_times = [
            load_time
            for load_time in self._hw_pointing_delays_load_time.values()
            if load_time is not None
        ]
        newest = max(load_times) if load_times else None
        delays_at_newest: dict[int, np.ndarray] = {}
        for tile, delays in self._hw_pointing_delays.items():
            load_time = self._hw_pointing_delays_load_time.get(tile)
            if newest is None or load_time is None:
                delays_at_newest[tile] = np.full_like(delays, np.nan, dtype=float)
                continue
            moved = np.array(delays, dtype=float)
            # Columns alternate delay and delay rate, one pair per antenna.
            moved[:, 0::2] += moved[:, 1::2] * (newest - load_time)
            delays_at_newest[tile] = moved
        return newest, delays_at_newest

    def _pointing_delays_to_eep_order(
        self: SpsStationComponentManager,
        tile_delays: dict[int, np.ndarray],
    ) -> np.ndarray:
        """
        Reorder pointing delays read back from the tiles into EEP antenna order.

        This is the inverse of _calculate_delays_per_tile. So the readback has
        the same layout as the LoadPointingDelays argument, without the beam index.
        Each row is a beam. Antenna eep owns columns 2*(eep-1) and 2*(eep-1)+1,
        which hold its delay and delay rate. An antenna with no mapping, or whose
        tile has not reported, is NaN.

        :param tile_delays: the readback of each tile by logical ID.
            Each has one row per beam and a delay and delay rate per TPM channel.

        :return: the delays and delay rates in EEP antenna order.
        """
        # 48 beams. 256 antennas, each with a delay and a delay rate.
        eep_delays = np.full((48, 2 * 256), np.nan)
        for eep, mapping in self._antenna_mapping.items():
            delays = tile_delays.get(mapping["tpm"])
            if delays is None or not 1 <= eep <= 256:
                continue
            # Use the same channel as _calculate_delays_per_tile.
            channel = mapping["tpm_y_channel"] // 2
            column = 2 * (eep - 1)
            eep_delays[:, column : column + 2] = np.asarray(delays)[
                :, 2 * channel : 2 * channel + 2
            ]
        return eep_delays

    def start_communicating(self: SpsStationComponentManager) -> None:
        """Establish communication with the station components."""
        # Reset cached validation state so that tile events received after
        # reconnection will re-fire the state callbacks even when the values
        # have not changed from the pre-disconnect values.  Without this,
        # health_rollup components that were reset to UNKNOWN by
        # HealthStateRollup.online = True would never recover.
        self._beamformer_daisy_chain_valid = None
        self._tile_data_routing_valid = None
        self._beamformer_daisy_chain_details = None
        self._final_tile_beamformer_flagged_count_ok = None
        self._final_tile_beamformer_flagged_count_details = None
        self._communication_manager.start_communicating()

    def stop_communicating(self: SpsStationComponentManager) -> None:
        """Break off communication with the station components."""
        self._pps_delays_reported.clear()
        self._communication_manager.stop_communicating()

    def _device_communication_state_changed(
        self: SpsStationComponentManager,
        fqdn: str,
        communication_state: CommunicationStatus,
    ) -> None:
        tile_proxy = self._tile_proxies.get(fqdn)
        if tile_proxy is not None:
            tile_id = tile_proxy._logical_tile_id
            if self._event_serialiser is not None:
                # The tile's attribute events are delivered through the
                # serialiser, so events queued before the unsubscribe may
                # not have been processed yet. Queue behind them, so that
                # they can't repopulate the caches after we invalidate.
                self._event_serialiser.queue_event(
                    fqdn,
                    "communicationstate",
                    communication_state,
                    tango.AttrQuality.ATTR_VALID,
                    callback=lambda _name, state, _quality: (
                        self._tile_communication_state_changed(tile_id, state)
                    ),
                )
            else:
                self._tile_communication_state_changed(tile_id, communication_state)
        self._communication_manager.update_communication_status(
            fqdn, communication_state
        )

    def _tile_communication_state_changed(
        self: SpsStationComponentManager,
        logical_tile_id: int,
        communication_state: CommunicationStatus,
    ) -> None:
        """
        Track which tiles we are talking to, invalidating any we have lost.

        :param logical_tile_id: the logical id of the tile.
        :param communication_state: the tile's new communication state.
        """
        if communication_state == CommunicationStatus.ESTABLISHED:
            self._tiles_established.add(logical_tile_id)
        elif logical_tile_id in self._tiles_established:
            # Only a tile we were talking to has readings worth
            # invalidating; before first connection the caches are
            # already invalid.
            self._tiles_established.discard(logical_tile_id)
            try:
                self._invalidate_tile_caches(logical_tile_id)
            except Exception:  # pylint: disable=broad-exception-caught
                # Must not escape, or the communication status update
                # would be skipped when not using the event serialiser.
                self.logger.exception(
                    f"Failed to invalidate cached values for tile {logical_tile_id}"
                )

    def _invalidate_tile_caches(
        self: SpsStationComponentManager, logical_tile_id: int
    ) -> None:
        """
        Invalidate every cached reading for a tile we are no longer talking to.

        A tile that loses communication pushes no ATTR_INVALID events, so
        without this its last reported values would be exposed as current.

        :param logical_tile_id: the logical id of the tile to invalidate.
        """
        # Mark everything first, then publish each aggregate once, rather
        # than re-publishing (and re-evaluating health) per attribute.
        invalidated = [
            attribute_name
            for attribute_name in _CACHED_TILE_ATTRIBUTES
            if self._invalidate_tile_attribute(logical_tile_id, attribute_name.lower())
        ]
        self._publish_invalidated_tile_attributes(invalidated)

    def _on_tile_attribute_change(
        self: SpsStationComponentManager,
        logical_tile_id: int,
        attribute_name: str,
        attribute_value: Any,
        attribute_quality: tango.AttrQuality,
        event_timestamp: Optional[float] = None,
    ) -> None:
        attribute_name = attribute_name.lower()
        if logical_tile_id not in self._tiles_established:
            # An event delivered after we lost the tile, e.g. one already
            # in flight when we unsubscribed. Its value is stale.
            self.logger.debug(
                f"Dropping {attribute_name} event from tile {logical_tile_id}, "
                "which we are not communicating with."
            )
            return
        if attribute_quality == tango.AttrQuality.ATTR_INVALID:
            if self._invalidate_tile_attribute(logical_tile_id, attribute_name):
                self._publish_invalidated_tile_attributes([attribute_name])
            elif attribute_name not in _FINAL_TILE_ATTRIBUTES:
                self.logger.debug(
                    f"Tile {logical_tile_id} attribute {attribute_name} "
                    f"has quality {attribute_quality}. "
                    "SpsStation is not yet capable of handling this. "
                    "Ignoring!"
                )
            return
        self._update_tile_attribute(
            logical_tile_id, attribute_name, attribute_value, event_timestamp
        )

    def _invalidate_tile_attribute(
        self: SpsStationComponentManager,
        logical_tile_id: int,
        attribute_name: str,
    ) -> bool:
        """
        Mark one tile's cached reading of an attribute as invalid.

        This only updates the cache; the caller is responsible for
        publishing the affected aggregates, see
        :py:meth:`_publish_invalidated_tile_attributes`.

        :param logical_tile_id: the logical id of the tile.
        :param attribute_name: the lower-cased tile attribute name.

        :return: whether a cached reading was invalidated, and so needs
            publishing.
        """
        if (
            attribute_name in _FINAL_TILE_ATTRIBUTES
            and logical_tile_id != self._number_of_tiles - 1
        ):
            # Certain attributes should only be considered for
            # the last tile, as such, if we see that attribute from
            # a different tile, we skip
            return False
        match attribute_name:
            case "timing_pps_delay":
                self._pps_delays_reported.discard(logical_tile_id)
            case "ppsdelaycorrection":
                self._pps_delay_corrections_reported.discard(logical_tile_id)
            case "statictimedelays":
                self._static_delays[logical_tile_id] = np.full(
                    TileData.ADC_CHANNELS, np.nan
                )
            case "adcpower":
                self._adc_power[logical_tile_id] = np.full(
                    TileData.ADC_CHANNELS, np.nan
                )
            case "preadulevels":
                self._preadu_levels[logical_tile_id] = np.full(
                    TileData.ADC_CHANNELS, np.nan
                )
            case "pointingdelays":
                self._hw_pointing_delays[logical_tile_id] = np.full((48, 32), np.nan)
                self._hw_pointing_delays_load_time[logical_tile_id] = None
            case "tileprogrammingstate":
                self._tile_programming_state[logical_tile_id] = "Unknown"
                self._pps_delays_reported.discard(logical_tile_id)
            case "adminmode":
                self._tile_admin_modes[logical_tile_id] = None
            case "fortygpacketcount":
                self._tile_40g_packet_counts[logical_tile_id] = None
            case "fortygbcoreconfigurations":
                self._tile_40g_core_configs[logical_tile_id] = None
            case "temperatures_board":
                self._board_temperatures[logical_tile_id] = np.nan
            case "temperatures_fpga0":
                self._fpga1_temperatures[logical_tile_id] = np.nan
            case "temperatures_fpga1":
                self._fpga2_temperatures[logical_tile_id] = np.nan
            case "plllocked":
                self._pll_locked[logical_tile_id] = None
            case "timing_pps_present":
                self._pps_present[logical_tile_id] = None
            case "testgeneratoractive":
                self._test_generator_active[logical_tile_id] = None
            case "isbeamformerrunning":
                self._is_beamformer_running[logical_tile_id] = None
            case "channeliserrounding":
                self._channeliser_roundings[logical_tile_id, :] = (
                    INVALID_CHANNELISER_ROUNDING
                )
            case "beamformertable":
                self._beamformer_table = np.full(
                    (48, 7), INVALID_FINAL_TILE_VALUE, dtype=int
                )
            case "beamformerregions":
                self._beamformer_regions = np.full(
                    (48, 8), INVALID_FINAL_TILE_VALUE, dtype=int
                )
            case "csprounding":
                # Only the reported value: the configured value written back
                # to the tiles is kept in self._desired_csp_rounding.
                self._csp_rounding = [INVALID_FINAL_TILE_VALUE] * 384
            case "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0":
                self._final_tile_fpga0_flagged_count = None
            case "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1":
                self._final_tile_fpga1_flagged_count = None
            case "healthreport":
                # Nothing to publish: the next health change has no details.
                self._sub_device_health_reports.pop(
                    self._tile_fqdns[logical_tile_id], None
                )
            case _:
                return False
        return True

    def _publish_invalidated_tile_attributes(
        self: SpsStationComponentManager,
        attribute_names: Sequence[str],
    ) -> None:
        """
        Publish the station aggregates affected by invalidated tile attributes.

        Each affected aggregate is published, and each derived check run,
        exactly once however many of its inputs were invalidated.

        :param attribute_names: the tile attributes that were invalidated.
        """
        names = {name.lower() for name in attribute_names}
        if self._component_state_callback:
            publishers: dict[str, Callable[[], dict[str, Any]]] = {
                "statictimedelays": lambda: {"staticTimeDelays": self.static_delays},
                "adcpower": lambda: {
                    "adc_power": np.concatenate(list(self._adc_power.values()))
                },
                "preadulevels": lambda: {"preaduLevels": self.preadu_levels},
                "tileprogrammingstate": lambda: {
                    "tileProgrammingState": self._tile_programming_state
                },
                "plllocked": lambda: {"pllLockedSummary": self.pll_locked_summary()},
                "timing_pps_present": lambda: {
                    "ppsPresentSummary": self.pps_present_summary()
                },
                "isbeamformerrunning": lambda: {
                    "isBeamformerRunning": self.is_beamformer_running
                },
                "channeliserrounding": lambda: {
                    "channeliserRounding": self.channeliser_rounding
                },
                "beamformertable": lambda: {
                    "beamformerTable": self._beamformer_table.flatten().tolist()
                },
                "beamformerregions": lambda: {
                    "beamformerRegions": self._beamformer_regions.flatten().tolist()
                },
            }
            for name, state in publishers.items():
                if name in names:
                    self._component_state_callback(**state())
        if names & {"timing_pps_delay", "tileprogrammingstate"}:
            self._fire_pps_delay_spread()
        if names & {
            "adminmode",
            "tileprogrammingstate",
            "fortygbcoreconfigurations",
            "isbeamformerrunning",
            "fortygpacketcount",
        }:
            self._validate_beamformer_daisy_chain()
        if "fortygbcoreconfigurations" in names:
            self._validate_tile_data_routing()
        if names & {
            "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0",
            "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1",
        }:
            self._update_beamformer_flagged_count_health()

    # pylint: disable=too-many-branches
    def _update_tile_attribute(
        self: SpsStationComponentManager,
        logical_tile_id: int,
        attribute_name: str,
        attribute_value: Any,
        event_timestamp: Optional[float] = None,
    ) -> None:
        """
        Update the station's cache from a valid tile attribute reading.

        :param logical_tile_id: the logical id of the tile.
        :param attribute_name: the lower-cased tile attribute name.
        :param attribute_value: the new value.
        :param event_timestamp: the attribute timestamp, for the attributes
            that are subscribed with one.
        """
        match attribute_name:
            case "healthreport":
                self._sub_device_health_report_changed(
                    self._tile_fqdns[logical_tile_id], attribute_value
                )
            case "adcpower":
                self._adc_power[logical_tile_id] = np.array(
                    attribute_value, dtype=float
                )
                if self._component_state_callback:
                    self._component_state_callback(
                        adc_power=np.concatenate(list(self._adc_power.values()))
                    )
            case "statictimedelays":
                self._static_delays[logical_tile_id] = np.array(
                    attribute_value, dtype=float
                )
                if self._component_state_callback:
                    self._component_state_callback(staticTimeDelays=self.static_delays)
            case "preadulevels":
                # Note: Currently all we do is update the attribute value.
                self._preadu_levels[logical_tile_id] = np.array(
                    attribute_value, dtype=float
                )
                if self._component_state_callback:
                    self._component_state_callback(preaduLevels=self.preadu_levels)
            case "timing_pps_delay":
                # Cache the value regardless of tile state so that when the
                # tile later becomes Synchronised the value is available.
                self._pps_delays[logical_tile_id] = attribute_value
                self._pps_delays_reported.add(logical_tile_id)
                # Spread is computed only from currently-Synchronised tiles to
                # avoid pre-sync divergent values causing spurious DEGRADED.
                self._fire_pps_delay_spread()
            case "tileprogrammingstate":
                previous_programming_state = self._tile_programming_state[
                    logical_tile_id
                ]
                self._tile_programming_state[logical_tile_id] = attribute_value
                if previous_programming_state in (
                    "Initialised",
                    "Synchronised",
                ) and attribute_value not in ("Initialised", "Synchronised"):
                    # State dropped below Initialised: the cached pps delay is
                    # stale (tile has power-cycled or re-programmed).  Evict it
                    # so spread is not polluted by the old reading.
                    self._pps_delays_reported.discard(logical_tile_id)
                if self._component_state_callback:
                    self._component_state_callback(
                        tileProgrammingState=self._tile_programming_state
                    )
                # Re-compute spread: the Synchronised set may have changed.
                self._fire_pps_delay_spread()
                self._validate_beamformer_daisy_chain()

            case "beamformertable":
                if logical_tile_id == len(self._tile_proxies) - 1:
                    reshaped_table = np.reshape(
                        np.pad(attribute_value, (0, (48 * 7 - len(attribute_value)))),
                        (48, 7),
                    )
                    # An invalidated cache was not a local value, so a
                    # readback differing from it is expected.
                    if not np.all(
                        self._beamformer_table == INVALID_FINAL_TILE_VALUE
                    ) and not np.array_equal(reshaped_table, self._beamformer_table):
                        filtered_old = self._beamformer_table[
                            ~np.all(self._beamformer_table == 0, axis=1)
                        ]
                        filtered_new = reshaped_table[
                            ~np.all(reshaped_table == 0, axis=1)
                        ]
                        self.logger.warning(
                            "Received HW readback of beamformer "
                            "table which doesn't match local cache. "
                            "Overwriting local cache with HW table. "
                            f"\nNew table: \n{filtered_new} "
                            f"\nOld table: \n{filtered_old}"
                        )
                    self._beamformer_table = reshaped_table
                    if self._component_state_callback:
                        self._component_state_callback(beamformerTable=attribute_value)
            case "beamformerregions":
                if logical_tile_id == len(self._tile_proxies) - 1:
                    reshaped_table = np.reshape(
                        np.pad(attribute_value, (0, (48 * 8 - len(attribute_value)))),
                        (48, 8),
                    )
                    self._beamformer_regions = reshaped_table
                    if self._component_state_callback:
                        self._component_state_callback(
                            beamformerRegions=attribute_value
                        )
            case "pointingdelays":
                self._hw_pointing_delays[logical_tile_id] = np.asarray(
                    attribute_value, dtype=float
                )
                self._hw_pointing_delays_load_time[logical_tile_id] = event_timestamp
                if self._component_state_callback:
                    load_time, delays = self._pointing_delays_at_newest_load_time()
                    self._component_state_callback(
                        pointingdelaystimestamp=load_time,
                        pointingdelays=self._pointing_delays_to_eep_order(delays),
                    )
            case "adminmode":
                self._tile_admin_modes[logical_tile_id] = AdminMode(attribute_value)
                self._validate_beamformer_daisy_chain()
            case "fortygpacketcount":
                try:
                    self._tile_40g_packet_counts[logical_tile_id] = json.loads(
                        attribute_value
                    )
                except (TypeError, ValueError) as e:
                    self.logger.error(
                        f"Unable to parse fortyGPacketCount of tile "
                        f"{logical_tile_id}: {repr(e)}"
                    )
                    self._tile_40g_packet_counts[logical_tile_id] = None
                self._validate_beamformer_daisy_chain()
            case "fortygbcoreconfigurations":
                try:
                    self._tile_40g_core_configs[logical_tile_id] = json.loads(
                        attribute_value
                    )
                except (TypeError, ValueError) as e:
                    self.logger.error(
                        f"Unable to parse fortyGbCoreConfigurations of tile "
                        f"{logical_tile_id}: {repr(e)}"
                    )
                    self._tile_40g_core_configs[logical_tile_id] = None
                self._validate_beamformer_daisy_chain()
                self._validate_tile_data_routing()
            case "dsp_station_beamf_discarded_or_flagged_packet_count_fpga0":
                if logical_tile_id == self._number_of_tiles - 1:
                    self._final_tile_fpga0_flagged_count = int(attribute_value)
                    self._update_beamformer_flagged_count_health()
            case "dsp_station_beamf_discarded_or_flagged_packet_count_fpga1":
                if logical_tile_id == self._number_of_tiles - 1:
                    self._final_tile_fpga1_flagged_count = int(attribute_value)
                    self._update_beamformer_flagged_count_health()
            case "ppsdelaycorrection":
                self._pps_delay_corrections[logical_tile_id] = attribute_value
                self._pps_delay_corrections_reported.add(logical_tile_id)
            case "temperatures_board":
                self._board_temperatures[logical_tile_id] = attribute_value
            case "temperatures_fpga0":
                self._fpga1_temperatures[logical_tile_id] = attribute_value
            case "temperatures_fpga1":
                self._fpga2_temperatures[logical_tile_id] = attribute_value
            case "plllocked":
                self._pll_locked[logical_tile_id] = bool(attribute_value)
                if self._component_state_callback:
                    self._component_state_callback(
                        pllLockedSummary=self.pll_locked_summary()
                    )
            case "timing_pps_present":
                self._pps_present[logical_tile_id] = bool(attribute_value)
                if self._component_state_callback:
                    self._component_state_callback(
                        ppsPresentSummary=self.pps_present_summary()
                    )
            case "testgeneratoractive":
                self._test_generator_active[logical_tile_id] = bool(attribute_value)
            case "isbeamformerrunning":
                self._is_beamformer_running[logical_tile_id] = bool(attribute_value)
                if self._component_state_callback:
                    self._component_state_callback(
                        isBeamformerRunning=self.is_beamformer_running
                    )
                self._validate_beamformer_daisy_chain()
            case "channeliserrounding":
                try:
                    self._channeliser_roundings[logical_tile_id, :] = attribute_value
                except ValueError as e:
                    self.logger.error(
                        f"Unable to update channeliserRounding cache for tile "
                        f"{logical_tile_id}: {repr(e)}"
                    )
                else:
                    if self._component_state_callback:
                        self._component_state_callback(
                            channeliserRounding=self.channeliser_rounding
                        )
            case "csprounding":
                if logical_tile_id == self._number_of_tiles - 1:
                    self._csp_rounding = list(attribute_value)
            case _:
                self.logger.error(
                    f"Unrecognised tile attribute changing {attribute_name} "
                    "Nothing is updated."
                )

    def _validate_beamformer_daisy_chain(
        self: SpsStationComponentManager,
    ) -> None:
        """
        Validate the station beamformer daisy chain, publishing any change.

        The chain is checked in stages, each of which relies on the ones
        before it:

        1. every tile is ON;
        2. every tile is ONLINE (or ENGINEERING);
        3. every tile is initialised;
        4. the tiles' beamformer destination IPs form the chain;
        5. while the beamformer is running, every tile but the first is
           receiving data from the previous tile.

        The result is True if every stage passes, otherwise the result of
        the first stage that does not: False if it failed, or None if it
        cannot yet be verified. If every tile is OFF, there is no chain to
        check, so the result is True.

        Unless the result is True, the details give the reason that stage
        failed, or cannot be verified, and a remedy.
        """
        valid: Optional[bool] = True
        details: dict[str, str] | None = None
        failed_stage = ""
        power_states = list(self._tile_power_states.values())
        if not all(power == PowerState.OFF for power in power_states):
            # Stop at the first stage that does not pass
            for stage in self._DAISY_CHAIN_STAGES:
                valid = stage.check(self)
                if valid:
                    continue
                failed_stage = stage.name
                reason = (
                    stage.unknown_reason
                    if valid is None and stage.unknown_reason is not None
                    else stage.failure_reason
                )
                details = {"reason": reason.value, "remedy": stage.remedy.value}
                break

        if (valid, details) == (
            self._beamformer_daisy_chain_valid,
            self._beamformer_daisy_chain_details,
        ):
            return
        if failed_stage:
            self.logger.warning(
                f"Beamformer daisy chain check {failed_stage} returned {valid}"
            )
        self._beamformer_daisy_chain_valid = valid
        self._beamformer_daisy_chain_details = details
        if self._component_state_callback:
            self._component_state_callback(
                beamformerDaisyChainValid=valid,
                beamformerDaisyChainDetails=details,
            )

    def _check_daisy_chain_tiles_on(
        self: SpsStationComponentManager,
    ) -> bool:
        """
        Check that every tile in the daisy chain is ON.

        :return: True if every tile is ON, False if not.
        """
        power_states = list(self._tile_power_states.values())
        return all(power == PowerState.ON for power in power_states)

    def _check_daisy_chain_tiles_online(
        self: SpsStationComponentManager,
    ) -> bool:
        """
        Check that every tile in the daisy chain is ONLINE (or ENGINEERING).

        :return: True if every tile is ONLINE, False if not.
        """
        admin_modes = list(self._tile_admin_modes.values())
        return all(
            admin_mode in (AdminMode.ONLINE, AdminMode.ENGINEERING)
            for admin_mode in admin_modes
        )

    def _check_daisy_chain_tiles_initialised(
        self: SpsStationComponentManager,
    ) -> bool:
        """
        Check that every tile in the daisy chain is initialised.

        :return: True if every tile is Initialised or Synchronised, False if
            not.
        """
        return all(
            programming_state in ("Initialised", "Synchronised")
            for programming_state in self._tile_programming_state
        )

    def _validate_beamformer_daisy_chain_ips(
        self: SpsStationComponentManager,
    ) -> bool | None:
        """
        Validate the beamformer destination IPs of the daisy chain.

        Check whether non-last tiles have their beamformer destination IPs
        configured to form a correct daisy chain.

        For every tile except the last the expected destinations are the source
        IPs of the next tile.  The last tile's destination IPs are not validated
        (it is free to point wherever the operator configures).  If any checked
        tile's IPs are empty or not yet known the check is deferred, since it
        cannot yet be verified.

        :return: True if the destination IPs form the chain, False if they
            do not, or None if they are not yet known.
        """
        last = self._number_of_tiles - 1
        for tile_id in range(last):
            # The station beam is sent on ARP table entry 0 of each core.
            dst_ips = {
                config.get("core_id"): config.get("destination_ip")
                for config in self._tile_40g_core_configs[tile_id] or []
                if config.get("arp_table_entry") == 0
            }
            # This is the same as dstip40gfpga1 and 2
            ip1, ip2 = dst_ips.get(0), dst_ips.get(1)
            if not ip1 or not ip2:
                return None
            exp1 = str(self._sdn_first_address + 2 * tile_id + 2)
            exp2 = str(self._sdn_first_address + 2 * tile_id + 3)
            if ip1 != exp1 or ip2 != exp2:
                self.logger.warning(
                    f"Tile {tile_id} has incorrect beamformer destination IPs: "
                    f"Expected ({exp1}, {exp2}), got ({ip1}, {ip2})"
                )
                return False
        return True

    def _check_daisy_chain_tiles_receiving(
        self: SpsStationComponentManager,
    ) -> bool:
        """
        Check that every tile but the first receives data from the previous tile.

        A tile is receiving if any of its active 40G cores has received
        packets. This is only checked while the station beamformer is
        running, as no data flows along the chain otherwise.

        :return: True if every tile is receiving (or the beamformer is not
            running), False if not.
        """
        if not self.is_beamformer_running:
            return True
        # Tile 0 starts the chain, so has no previous tile to receive from.
        for tile_id in range(1, self._number_of_tiles):
            packet_counts = self._tile_40g_packet_counts[tile_id]
            if packet_counts is None:
                return False
            receiving = any(
                core.get("rx_received", 0) > 0 for core in packet_counts.values()
            )
            if not receiving:
                return False
        return True

    # The stages of the beamformer daisy chain check in order.
    _DAISY_CHAIN_STAGES: tuple[_DaisyChainStage, ...] = (
        _DaisyChainStage(
            name="tiles_on",
            check=_check_daisy_chain_tiles_on,
            failure_reason=HealthDetailText.DAISY_CHAIN_TILES_NOT_ON_REASON,
            remedy=HealthDetailText.DAISY_CHAIN_TILES_NOT_ON_REMEDY,
        ),
        _DaisyChainStage(
            name="tiles_online",
            check=_check_daisy_chain_tiles_online,
            failure_reason=HealthDetailText.DAISY_CHAIN_TILES_NOT_ONLINE_REASON,
            remedy=HealthDetailText.DAISY_CHAIN_TILES_NOT_ONLINE_REMEDY,
        ),
        _DaisyChainStage(
            name="tiles_initialised",
            check=_check_daisy_chain_tiles_initialised,
            failure_reason=HealthDetailText.DAISY_CHAIN_TILES_NOT_INITIALISED_REASON,
            remedy=HealthDetailText.DAISY_CHAIN_TILES_NOT_INITIALISED_REMEDY,
        ),
        _DaisyChainStage(
            name="destination_ips",
            check=_validate_beamformer_daisy_chain_ips,
            failure_reason=HealthDetailText.DAISY_CHAIN_IPS_WRONG_REASON,
            remedy=HealthDetailText.DAISY_CHAIN_IPS_REMEDY,
            unknown_reason=HealthDetailText.DAISY_CHAIN_IPS_UNKNOWN_REASON,
        ),
        _DaisyChainStage(
            name="tiles_receiving",
            check=_check_daisy_chain_tiles_receiving,
            failure_reason=HealthDetailText.DAISY_CHAIN_NOT_RECEIVING_REASON,
            remedy=HealthDetailText.DAISY_CHAIN_NOT_RECEIVING_REMEDY,
        ),
    )

    def _validate_tile_data_routing(
        self: SpsStationComponentManager,
    ) -> None:
        """
        Validate that the station beam is routed to CSP ingest, publishing any change.

        The routing is valid if the last tile sends the station beam to CSP
        ingest, and unknown if the last tile's routes are not known. If no
        CSP ingest address is configured (e.g. at a test facility without
        CSP), there is nothing to check against, so the routing is valid.
        """
        unconfigured = self._csp_ingest_address == "0.0.0.0"
        valid = True if unconfigured else self._check_csp_ingest_routes()
        if valid == self._tile_data_routing_valid:
            return
        if unconfigured:
            self.logger.warning(
                "CSP ingest address is not configured, "
                "so the station beam routing is not checked"
            )
        details: dict[str, str] | None = None
        if valid is False:
            details = {
                "reason": HealthDetailText.TILE_DATA_ROUTING_WRONG_REASON.value,
                "remedy": HealthDetailText.TILE_DATA_ROUTING_WRONG_REMEDY.value,
            }
        elif valid is None:
            details = {
                "reason": HealthDetailText.TILE_DATA_ROUTING_UNKNOWN_REASON.value,
                "remedy": HealthDetailText.TILE_DATA_ROUTING_UNKNOWN_REMEDY.value,
            }
        self._tile_data_routing_valid = valid
        if self._component_state_callback:
            self._component_state_callback(
                tileDataRoutingValid=valid, tileDataRoutingDetails=details
            )

    def _check_csp_ingest_routes(
        self: SpsStationComponentManager, log_mismatches: bool = True
    ) -> Optional[bool]:
        """
        Check that the last tile sends the station beam to CSP ingest.

        :param log_mismatches: whether to log a warning for a route that
            does not match.

        :return: True if every route matches, False if not, or None if the
            last tile's routes are not known.
        """
        last = self._number_of_tiles - 1
        core_configs = self._tile_40g_core_configs[last]
        if core_configs is None:
            return None
        routes = {
            (config.get("core_id"), config.get("arp_table_entry")): config
            for config in core_configs
        }
        expected = {
            "destination_ip": self._csp_ingest_address,
            "destination_port": self._csp_ingest_port,
        }
        for core_id in range(2):
            for arp_table_entry in (0, 1):
                route = routes.get((core_id, arp_table_entry))
                if route is None:
                    if log_mismatches:
                        self.logger.warning(
                            f"Tile {last} core {core_id} ARP table entry "
                            f"{arp_table_entry} has no route to CSP ingest: "
                            f"Expected {expected}"
                        )
                    return False
                actual = {field: route.get(field) for field in expected}
                if actual != expected:
                    if log_mismatches:
                        self.logger.warning(
                            f"Tile {last} core {core_id} ARP table entry "
                            f"{arp_table_entry} is not routed to CSP ingest: "
                            f"Expected {expected}, got {actual}"
                        )
                    return False
        return True

    def _update_beamformer_flagged_count_health(
        self: SpsStationComponentManager,
    ) -> None:
        """
        Update the station health from the final tile's beamformer flagged count.

        Fires a state callback whenever the OK/not-OK status changes. A
        non-zero count is not OK even if the other count is INVALID; if
        neither count is non-zero but one is INVALID, the status is unknown
        (None).
        """
        fpga = {
            "fpga0": self._final_tile_fpga0_flagged_count,
            "fpga1": self._final_tile_fpga1_flagged_count,
        }
        non_zero = [f for f, c in fpga.items() if c is not None and c != 0]
        invalid = [f for f, c in fpga.items() if c is None]
        ok: Optional[bool]
        details: dict[str, str] | None = None
        final_tile_id = self._number_of_tiles - 1
        if non_zero:
            ok = False
            details = {
                "reason": HealthDetailText.FLAGGED_COUNT_NON_ZERO_REASON.format(
                    tile_id=final_tile_id, fpgas=", ".join(non_zero)
                ),
                "remedy": HealthDetailText.FLAGGED_COUNT_NON_ZERO_REMEDY.value,
            }
        elif invalid:
            ok = None
            details = {
                "reason": HealthDetailText.FLAGGED_COUNT_INVALID_REASON.format(
                    tile_id=final_tile_id, fpgas=", ".join(invalid)
                ),
                "remedy": HealthDetailText.FLAGGED_COUNT_INVALID_REMEDY.value,
            }
        else:
            ok = True
        # Fire on a change of details too, e.g. the other FPGA is now non-zero.
        if (ok, details) == (
            self._final_tile_beamformer_flagged_count_ok,
            self._final_tile_beamformer_flagged_count_details,
        ):
            return
        self._final_tile_beamformer_flagged_count_ok = ok
        self._final_tile_beamformer_flagged_count_details = details
        if self._component_state_callback:
            self._component_state_callback(
                finalTileBeamformerFlaggedCountOk=ok,
                finalTileBeamformerFlaggedCountDetails=details,
            )

    def _update_communication_state(
        self: SpsStationComponentManager,
        communication_state: CommunicationStatus,
    ) -> None:
        """
        Update the status of communication with the component.

        Overridden here to fire the "is configured" callback whenever
        communication is freshly established

        :param communication_state: the status of communication with
            the component
        """
        super()._update_communication_state(communication_state)
        if communication_state == CommunicationStatus.ESTABLISHED:
            self._update_component_state(is_configured=self.is_configured)

    @threadsafe
    def _tile_state_changed(
        self: SpsStationComponentManager,
        fqdn: str,
        power: Optional[PowerState] = None,
        health: Optional[HealthState] = None,
        fault: Optional[bool] = None,
    ) -> None:
        if power is not None:
            with self._power_state_lock:
                self._tile_power_states[fqdn] = power
                if self._component_state_callback is not None:
                    self._component_state_callback(device_name=fqdn, power=power)

                self._evaluate_power_state()
            self._validate_beamformer_daisy_chain()

        if health is not None:
            # Old health model.
            self._tile_health_changed_callback(fqdn, HealthState(health))
            # New health model.
            if self._component_state_callback is not None:
                self._component_state_callback(
                    device_name=fqdn,
                    health=health,
                    health_details=self._sub_device_health_details(fqdn, health),
                )

    @threadsafe
    def _subrack_state_changed(
        self: SpsStationComponentManager,
        fqdn: str,
        power: Optional[PowerState] = None,
        health: Optional[HealthState] = None,
        fault: Optional[bool] = None,
    ) -> None:
        if power is not None:
            with self._power_state_lock:
                self._subrack_power_states[fqdn] = power
                if self._component_state_callback is not None:
                    self._component_state_callback(device_name=fqdn, power=power)
                self._evaluate_power_state()
        # Old health model.
        if health is not None:
            self._subrack_health_changed_callback(fqdn, HealthState(health))
        # New health model.
        if self._component_state_callback is not None and health is not None:
            self._component_state_callback(
                device_name=fqdn,
                health=health,
                health_details=self._sub_device_health_details(fqdn, health),
            )

    def _on_subrack_attribute_change(
        self: SpsStationComponentManager,
        fqdn: str,
        attribute_name: str,
        attribute_value: Any,
        attribute_quality: tango.AttrQuality,
    ) -> None:
        if attribute_name.lower() == "healthreport":
            self._sub_device_health_report_changed(
                fqdn,
                (
                    ""
                    if attribute_quality == tango.AttrQuality.ATTR_INVALID
                    else attribute_value
                ),
            )

    def _sub_device_health_report_changed(
        self: SpsStationComponentManager, fqdn: str, health_report: str
    ) -> None:
        """
        Handle a new healthReport from a tile or subrack.

        healthState and healthReport arrive as separate events, in either
        order, so a changed report is passed on with the device's current
        health. Values are stripped first, so a report that differs only
        in its values is not passed on. "Health is OK" is treated as no
        report: it explains nothing, and may be stale if it arrived before
        a change of health.

        :param fqdn: the FQDN of the tile or subrack.
        :param health_report: the device's new healthReport.
        """
        health_report = _strip_health_report_values(health_report)
        if health_report.strip().rstrip(".") == "Health is OK":
            health_report = ""
        if self._sub_device_health_reports.get(fqdn, "") == health_report:
            # skip reports that we have already
            return
        self._sub_device_health_reports[fqdn] = health_report

        proxy: DeviceComponentManager | None
        if fqdn in self._tile_proxies:
            proxy = self._tile_proxies[fqdn]
        elif fqdn in self._subrack_proxies:
            proxy = self._subrack_proxies[fqdn]
        else:
            self.logger.error(
                f"Health report update failed: {fqdn} not found in "
                f"{self._tile_proxies} or {self._subrack_proxies}"
            )
            return

        if (
            proxy is not None
            and proxy.health is not None
            and self._component_state_callback is not None
        ):
            self._component_state_callback(
                device_name=fqdn,
                health=proxy.health,
                health_details=self._sub_device_health_details(fqdn, proxy.health),
            )

    def _sub_device_health_details(
        self: SpsStationComponentManager, fqdn: str, health: HealthState
    ) -> dict[str, str]:
        """
        Return the health details of a tile or subrack, from its healthReport.

        The remedy depends on what the report says:

        * attributes in ATTR_WARNING or ATTR_ALARM: outside their limits;
        * attributes in ATTR_INVALID: the device cannot read them;
        * anything else, such as text from the old health rules;
        * no report at all: only a remedy, and the station's generic
          reason.

        :param fqdn: the FQDN of the tile or subrack.
        :param health: the device's health.
        :return: the reason, where there is a report, and the remedy.
        """
        health_report = self._sub_device_health_reports.get(fqdn, "")
        device_type = "tile" if fqdn in self._tile_proxies else "subrack"
        if not health_report:
            return {
                "remedy": HealthDetailText.SUB_DEVICE_NO_REPORT_REMEDY.format(
                    device_type=device_type
                ),
            }
        qualities = {
            match.group(1)
            for line in health_report.splitlines()
            if (match := _HEALTH_REPORT_QUALITY_LINE.match(line))
        }
        if qualities & {"ATTR_WARNING", "ATTR_ALARM"}:
            remedy = HealthDetailText.SUB_DEVICE_OUT_OF_LIMITS_REMEDY
        elif "ATTR_INVALID" in qualities or health == HealthState.UNKNOWN:
            remedy = HealthDetailText.SUB_DEVICE_UNREADABLE_REMEDY
        else:
            remedy = HealthDetailText.SUB_DEVICE_RULES_REMEDY
        return {
            "reason": health_report,
            "remedy": remedy.format(device_type=device_type),
        }

    @threadsafe
    def _lmc_daq_state_changed(
        self: SpsStationComponentManager,
        fqdn: str,
        power: Optional[PowerState] = None,
        **state_change: Any,
    ) -> None:
        if power is not None:
            with self._power_state_lock:
                self._lmc_daq_power_state[fqdn] = power
                self._evaluate_power_state()
        if "dataReceivedResult" in state_change:
            data_received_result: tuple[str, str] = state_change.get(
                "dataReceivedResult", ("", "")
            )
            self._handle_daq_data_received(fqdn, data_received_result)

    @threadsafe
    def _calibration_daq_state_changed(
        self: SpsStationComponentManager,
        fqdn: str,
        power: Optional[PowerState] = None,
        **state_change: Any,
    ) -> None:
        if power is not None:
            with self._power_state_lock:
                self._calibration_daq_power_state[fqdn] = power
                self._evaluate_power_state()
        if "dataReceivedResult" in state_change:
            data_received_result: tuple[str, str] = state_change.get(
                "dataReceivedResult", ("", "")
            )
            self._handle_daq_data_received(fqdn, data_received_result)

    def _handle_daq_data_received(
        self: SpsStationComponentManager,
        fqdn: str,
        data_received_result: tuple[str, str],
    ) -> None:
        """
        Handle a ``dataReceivedResult`` event raised by an LMC or Calibration DAQ.

        The LMC and Calibration DAQ proxies can both be configured and both
        live at once, but only one of them is actually targeted by any given
        calibration acquisition. A correlator result is only fed into the
        calibration queue if it came from the DAQ currently selected for
        that acquisition, so an unrelated/stale result from the other DAQ
        can't be mistaken for the one being waited on.

        :param fqdn: TRL of the DAQ that raised the event.
        :param data_received_result: the event payload: a (mode, JSON
            metadata) tuple.
        """
        if (
            fqdn == self._active_calibration_daq_trl
            and data_received_result[0] in ("correlator", "tc_correlator")
            and self.acquiring_data_for_calibration.is_set()
        ):
            self.calibration_data_received_queue.put(
                json.loads(data_received_result[1])["file_name"]
            )
            if self._component_state_callback is not None:
                self._component_state_callback(dataReceivedResult=data_received_result)

    def _get_calibration_daq(
        self: SpsStationComponentManager,
    ) -> tuple[Optional[_LMCDaqProxy], str]:
        """
        Return the DAQ proxy/TRL to use for calibration data.

        Prefers the Calibration DAQ if it is configured and we hold a proxy
        for it, falling back to the LMC DAQ otherwise. Either may be unset
        (proxy ``None``/TRL ``""``) if neither DAQ is configured.

        :return: a tuple of the DAQ proxy to use (or None), and its TRL.
        """
        if (
            self._calibration_daq_proxy is not None
            and self._calibration_daq_proxy._proxy is not None
        ):
            return self._calibration_daq_proxy, self._calibration_daq_trl
        return self._lmc_daq_proxy, self._lmc_daq_trl

    def calibration_daq_path(self: SpsStationComponentManager) -> str:
        """
        Return the data directory of the DAQ that calibration uses.

        This is the DAQ that ``_get_calibration_daq`` selects. Its Start
        sets an ADR-55 directory with a new scan ID, so the path is
        different for each calibration sweep. The directory stays set after
        the DAQ stops, so a read after the acquisition still gives the path
        of that sweep.

        :return: the data directory, or an empty string if no DAQ is
            available.
        """
        daq_proxy, _ = self._get_calibration_daq()
        if daq_proxy is None or daq_proxy._proxy is None:
            return ""
        return json.loads(daq_proxy._proxy.getconfiguration())["directory"]

    @threadsafe
    def _bandpass_daq_state_changed(
        self: SpsStationComponentManager,
        fqdn: str,
        power: Optional[PowerState] = None,
        **state_change: Any,
    ) -> None:
        if power is not None:
            with self._power_state_lock:
                self._bandpass_daq_power_state[fqdn] = power
                self._evaluate_power_state()
        if "xPolBandpass" in state_change:
            x_bandpass_data = state_change.get("xPolBandpass")
            if self._component_state_callback is not None:
                self._component_state_callback(xPolBandpass=x_bandpass_data)
        if "yPolBandpass" in state_change:
            y_bandpass_data = state_change.get("yPolBandpass")
            if self._component_state_callback is not None:
                self._component_state_callback(yPolBandpass=y_bandpass_data)

    @threadsafe
    def _wren_state_changed(
        self: SpsStationComponentManager,
        fqdn: str,
        power: Optional[PowerState] = None,
        health: Optional[HealthState] = None,
        fault: Optional[bool] = None,
    ) -> None:
        """
        Handle the WREN state changed.

        :param fqdn: The WREN TRL
        :param power: The power state
        :param health: The health state
        :param fault: The fault state.

        """
        # Handle the power state change
        if power is not None:
            with self._power_state_lock:
                self._wren_power_state[fqdn] = power
                self._evaluate_power_state()
            if self._component_state_callback is not None:
                self._component_state_callback(device_name=fqdn, power=power)

        # Handle the health state change
        if health is not None:
            # Old health model.
            self._wren_health_changed_callback(fqdn, HealthState(health))

            # New health model.
            if self._component_state_callback is not None:
                self._component_state_callback(
                    device_name=fqdn,
                    health=health,
                    health_details=self._wren_health_details(fqdn),
                )

    def _on_wren_attribute_change(
        self: SpsStationComponentManager,
        fqdn: str,
        attribute_name: str,
        attribute_value: Any,
        attribute_quality: tango.AttrQuality,
    ) -> None:
        """
        Handle a change of WREN's healthInfo.

        healthInfo is a list of the reasons WREN is not OK, and is empty
        when it is OK. It is pushed on every poll, so a reason is passed on,
        with WREN's current health, only when it changes.

        :param fqdn: the FQDN of the WREN.
        :param attribute_name: the name of the attribute.
        :param attribute_value: the new value.
        :param attribute_quality: the quality of the new value.
        """
        if attribute_name.lower() != "healthinfo":
            return
        reason = (
            ""
            if attribute_quality == tango.AttrQuality.ATTR_INVALID
            or attribute_value is None
            else "\n".join(attribute_value)
        )
        if self._sub_device_health_reports.get(fqdn, "") == reason:
            return
        self._sub_device_health_reports[fqdn] = reason
        health = self._wren_proxy.health if self._wren_proxy else None
        if health is not None and self._component_state_callback is not None:
            self._component_state_callback(
                device_name=fqdn,
                health=health,
                health_details=self._wren_health_details(fqdn),
            )

    def _wren_health_details(
        self: SpsStationComponentManager, fqdn: str
    ) -> dict[str, str] | None:
        """
        Return the health details of WREN, from its healthInfo.

        The remedy is added by the station device.

        :param fqdn: the FQDN of the WREN.
        :return: the reason, or None if WREN has given none.
        """
        reason = self._sub_device_health_reports.get(fqdn)
        return {"reason": reason} if reason else None

    def _evaluate_power_state(
        self: SpsStationComponentManager,
    ) -> None:
        # 1. Any Tile ON, result = ON. (Subrack must therefore be on.)
        # 2. Any Subrack ON, All Tile OFF/NO_SUPP, result = STANDBY
        # 3. All Subrack NO_SUPP, All Tile NO_SUPP, result = NO_SUPP
        # 4. All Subracks OFF/NO_SUPP, All Tiles OFF/NO_SUPP, result = OFF
        # 5. Any subrack UNKNOWN AND no subrack ON |OR| Any tile UNKNOWN AND no tile ON
        if self._power_command_in_progress.locked():
            # Suppress power state evaluation whilst power command in progress.
            # This is to prevent the Station changing to DevState.ON before all tiles
            # have had a chance to turn on.
            return
        if self._communication_state != CommunicationStatus.ESTABLISHED:
            # An update to the base classes 1.3.2 -> 1.4.0 has a more strict
            # power transition model. When NOT_ESTABILISHED we are UNKNOWN
            # Once we are ESTABLISHED we can now proceed to update Power from
            # UNKNOWN. This flag is used to gate this transition, only transition
            # after communication has been established.
            return
        with self._power_state_lock:
            tile_power_states = list(self._tile_power_states.values())
            subrack_power_states = list(self._subrack_power_states.values())

            # Get the WREN power state. At the moment, we just log the power
            # state, the WREN power state does not have an effect on the
            # evaluated_power_state.
            wren_power_state = self._wren_power_state.values()

            # Assume that with any Tile ON the subrack must also be ON.
            if any(power_state == PowerState.ON for power_state in tile_power_states):
                evaluated_power_state = PowerState.ON  # 1
            elif any(
                power_state == PowerState.ON for power_state in subrack_power_states
            ) and all(
                power_state in [PowerState.OFF, PowerState.NO_SUPPLY]
                for power_state in tile_power_states
            ):
                evaluated_power_state = PowerState.STANDBY  # 2
            elif all(
                power_state == PowerState.NO_SUPPLY
                for power_state in subrack_power_states
            ) and all(
                power_state == PowerState.NO_SUPPLY for power_state in tile_power_states
            ):
                evaluated_power_state = PowerState.NO_SUPPLY  # 3
            elif all(
                power_state in [PowerState.OFF, PowerState.NO_SUPPLY]
                for power_state in subrack_power_states
            ) and all(
                power_state in [PowerState.OFF, PowerState.NO_SUPPLY]
                for power_state in tile_power_states
            ):
                evaluated_power_state = PowerState.OFF  # 4
            else:
                # We get here by:
                # Any subrack UNKNOWN AND no subrack ON
                # Any tile UNKNOWN AND no tile ON
                self.logger.debug(f"tile powers: {tile_power_states}")
                self.logger.debug(f"subrack powers: {subrack_power_states}")
                self.logger.debug(f"WREN power: {wren_power_state}")
                evaluated_power_state = PowerState.UNKNOWN  # 5

            self.logger.debug(
                "In SpsStationComponentManager._evaluatePowerState with:\n"
                f"\tsubracks: {self._subrack_power_states.values()}\n"
                f"\ttiles: {self._tile_power_states.values()}\n"
                f"\tWREN: {self._wren_power_state.values()}\n"
                f"\tresult: {str(evaluated_power_state)}"
            )
            self._update_component_state(power=evaluated_power_state)

    def off(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
    ) -> tuple[TaskStatus, str]:
        """
        Submit the _off method.

        This method returns immediately after it submitted
        `self._off` for execution.

        :param task_callback: Update task state, defaults to None

        :return: a result code and response message
        """
        return self.submit_task(self._off, task_callback=task_callback)

    @lock_power_state
    @check_communicating
    def _off(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Turn off this station by turning off its subracks.

        A subrack turns off through its PDU ports, which also removes power
        from its TPMs. So the tiles need no command of their own.

        The command ends when every subrack finishes its own ``Off``. The
        station state follows later, from the subrack and tile power events.

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        """
        if task_callback:
            task_callback(status=TaskStatus.IN_PROGRESS)
        off_commands = MccsCompositeCommandProxy(self.logger, task_abort_event)
        for subrack_trl in self._subrack_proxies:
            off_commands += MccsCommandProxy(subrack_trl, "Off", self.logger)
        # A prototype subrack shuts its SMM down before it switches its PDU
        # ports. Its Off usually takes about a minute, but its own waits add
        # up to about 150s, so this timeout must be longer than that.
        result_code, message = off_commands(
            command_evaluator=CompositeCommandResultEvaluator(), timeout=180
        )

        if result_code == ResultCode.OK:
            task_status = TaskStatus.COMPLETED
            message = "Off Command Completed"
        elif result_code == ResultCode.ABORTED:
            self.logger.error(f"Off aborted: {message}")
            task_status = TaskStatus.ABORTED
        else:
            self.logger.error(f"Off failed: {message}")
            task_status = TaskStatus.FAILED
        if task_callback:
            task_callback(status=task_status, result=(result_code, message))

    @check_communicating
    def standby(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
    ) -> tuple[TaskStatus, str]:
        """
        Submit the _standby method.

        This method returns immediately after it submitted
        `self._standby` for execution.

        :param task_callback: Update task state, defaults to None

        :return: a task status and response message
        """
        return self.submit_task(self._standby, task_callback=task_callback)

    @lock_power_state
    @check_communicating
    def _standby(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Put the station in standby: subracks on, tiles off.

        The order to turn a station on is: subrack, then tiles

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        """
        self.logger.debug(
            "Starting standby. State transitions suppressed during power command."
        )
        result_code = ResultCode.OK  # default if nothing to do
        if task_callback:
            task_callback(status=TaskStatus.IN_PROGRESS)
        if not all(
            power_state == PowerState.ON
            for power_state in self._subrack_power_states.values()
        ):
            self.logger.debug("Starting on sequence on subracks")
            result_code, message = self._turn_on_subracks(task_abort_event)
            if result_code != ResultCode.OK and task_callback:
                task_callback(
                    status=TaskStatus.FAILED,
                    result=(result_code, f"Failed to turn on subracks: {message}"),
                )
                return
        self.logger.debug("Subracks now on")
        self.logger.debug(f"Tile power states: {self._tile_power_states.values()}")
        self.logger.debug("Starting off sequence on tiles")
        results = []
        for proxy in self._tile_proxies.values():
            [task_status, task_id] = proxy.off()
            time.sleep(0.25)  # stagger power off by 0.25 seconds per tile
            results.append(task_status)
        if ResultCode.FAILED in results:
            result_code = ResultCode.FAILED
        else:
            result_code = ResultCode.OK
        if result_code in [ResultCode.OK, ResultCode.STARTED, ResultCode.QUEUED]:
            timeout = 60
            tick = 2
            while timeout > 0:
                if all(
                    states == PowerState.OFF
                    for states in self._tile_power_states.values()
                ) and all(
                    programmmingstate == "Off"
                    for programmmingstate in self._tile_programming_state
                ):
                    break
                timeout -= tick
                time.sleep(tick)
            if timeout > 0:
                self.logger.debug("End standby")
                task_status = TaskStatus.COMPLETED
                message = "Standby command completed."
            else:
                self.logger.debug("Timeout in standby")
                task_status = TaskStatus.FAILED
                result_code = ResultCode.FAILED
                message = "Standby command timeout."
        else:
            task_status = TaskStatus.FAILED
            message = ""
        if task_callback:
            task_callback(status=task_status, result=(result_code, message))

    def on(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
    ) -> tuple[TaskStatus, str]:
        """
        Submit the _on method.

        This method returns immediately after it submitted
        `self._on` for execution.

        :param task_callback: Update task state, defaults to None

        :return: a task status and response message
        """
        return self.submit_task(self._on, task_callback=task_callback)

    @lock_power_state
    @check_communicating
    def _on(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Turn on this station.

        The order to turn a station on is: subrack, then tiles

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        """
        # pylint: disable=too-many-branches
        message: str = ""
        failure_step: str = ""
        self.logger.info("Starting on sequence.")
        self.logger.info("State transitions suppressed during power command.")
        if task_callback:
            task_callback(status=TaskStatus.IN_PROGRESS)
        result_code = ResultCode.OK

        # TODO MCCS-2212 Must revise the possible cases, avoiding potential deadlocks.
        if all(
            proxy._proxy is not None
            and proxy._proxy.tileProgrammingState in {"Initialised", "Synchronised"}
            for proxy in self._tile_proxies.values()
        ):
            self.logger.info("Tiles already initialised")
            result_code = ResultCode.OK
            if task_callback:
                task_callback(
                    status=TaskStatus.COMPLETED,
                    result=(result_code, "On Command Completed"),
                )
            return

        # Now, if the wren proxy is set, wait for the WREN to initialise
        if self._wren_proxy and result_code == ResultCode.OK:
            self.logger.info("Waiting for WREN")
            result_code, failure_step = self._wait_for_wren(
                task_callback,
                task_abort_event,
                timeout=self._wren_health_check_timeout,
                fail_on_timeout=self._wren_health_check_fail_on_timeout,
            )

        if result_code == ResultCode.OK and not all(
            power_state == PowerState.ON
            for power_state in self._subrack_power_states.values()
        ):
            self.logger.info("Starting on sequence on subracks")
            result_code, failure_step = self._turn_on_subracks(task_abort_event)
        if result_code == ResultCode.OK:
            self.logger.info("Subracks now on")

        if result_code == ResultCode.OK:
            self.logger.info("Setting tile source IPs before initialisation")
            result_code, failure_step = self._set_tile_source_ips(
                task_callback, task_abort_event
            )

        if result_code == ResultCode.OK and not all(
            power_state == PowerState.ON
            for power_state in self._tile_power_states.values()
        ):
            self.logger.info("Starting on sequence on tiles")
            result_code, failure_step = self._turn_on_tiles(
                task_callback, task_abort_event
            )

        if result_code == ResultCode.OK:
            self.logger.info("Initialising tiles")
            result_code, failure_step = self._initialise_tile_parameters(
                task_callback, task_abort_event
            )
            # End of the actual power on sequence.

        if result_code == ResultCode.OK:
            self.logger.info("Initialising station")
            result_code, failure_step = self._initialise_station(
                task_callback, task_abort_event
            )

        if result_code == ResultCode.OK:
            self.logger.info("Waiting for ARP table")
            result_code, failure_step = self._wait_for_arp_table(
                task_callback, task_abort_event
            )

        if result_code == ResultCode.OK:
            self.logger.info("Routing data")
            result_code, failure_step = self._route_data(
                None, task_callback, task_abort_event
            )

        if result_code == ResultCode.OK:
            self.logger.info("Checking synchronisation")
            result_code, failure_step = self._check_station_synchronisation(
                task_callback, task_abort_event
            )

        if result_code in [ResultCode.OK, ResultCode.STARTED, ResultCode.QUEUED]:
            self.logger.info("End initialisation")
            task_status = TaskStatus.COMPLETED
            message = "On Command Completed"
        elif result_code is ResultCode.ABORTED:
            self.logger.error(f"Initialisation aborted at: {failure_step}")
            task_status = TaskStatus.ABORTED
            message = f"On Command aborted: {failure_step}"
        else:
            self.logger.error(f"Initialisation failed at: {failure_step}")
            task_status = TaskStatus.FAILED
            message = f"On Command failed: {failure_step}"

        if task_callback:
            task_callback(status=task_status, result=(result_code, message))

    @check_communicating
    # pylint: disable=too-many-branches
    def initialise(  # noqa: C901
        self: SpsStationComponentManager,
        start_bandpasses: Optional[bool] = None,
        force_reprogramming: bool = True,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Initialise this station.

        :param start_bandpasses: Whether to configure TPMs to send
            integrated data.
        :param force_reprogramming: whether to erase and reprogram the tile
            FPGAs. If false, the tiles keep their firmware and are only
            re-initialised (used by ReInitialise).
        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        """
        name = "Initialisation" if force_reprogramming else "Reinitialisation"
        message: str = ""
        failure_step: str = ""
        self.logger.info(f"Starting {name.lower()} sequence")
        if task_callback:
            task_callback(status=TaskStatus.IN_PROGRESS)
        result_code = ResultCode.OK

        if result_code == ResultCode.OK:
            result_code, failure_step = self._check_subrack_power_state(PowerState.ON)
        if result_code == ResultCode.OK:
            result_code, failure_step = self._check_tile_power_state(PowerState.ON)

        # Now, if the wren proxy is set, wait for the WREN to initialise
        if result_code == ResultCode.OK:
            result_code, failure_step = self._wait_for_wren_initilised(
                progress=5,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        if result_code == ResultCode.OK:
            self.logger.info("Setting tile source IPs before initialisation")
            result_code, failure_step = self._set_tile_source_ips(
                task_callback, task_abort_event
            )

        if result_code == ResultCode.OK and task_callback:
            task_callback(progress=10)

        if result_code == ResultCode.OK:
            self.logger.info(f"Re-initialising tiles ({force_reprogramming=})")
            result_code, failure_step = self._reinitialise_tiles(
                task_callback,
                task_abort_event,
                progress_start=10,
                progress_end=65,
                force_reprogramming=force_reprogramming,
            )
            # Progress is reported incrementally inside _reinitialise_tiles

        if result_code == ResultCode.OK:
            self.logger.info("Initialising tile parameters")
            result_code, failure_step = self._initialise_tile_parameters(
                task_callback,
                task_abort_event,
            )

        if result_code == ResultCode.OK:
            if task_callback:
                task_callback(progress=70)
            self.logger.info("Initialising station")
            result_code, failure_step = self._initialise_station(
                task_callback, task_abort_event
            )

        if result_code == ResultCode.OK:
            if task_callback:
                task_callback(progress=75)
            self.logger.info("Waiting for ARP table")
            result_code, failure_step = self._wait_for_arp_table(
                task_callback, task_abort_event
            )
            if task_callback:
                task_callback(progress=85)

        if result_code == ResultCode.OK:
            self.logger.info("Routing data")
            result_code, failure_step = self._route_data(
                start_bandpasses,
                task_callback,
                task_abort_event,
            )

        if result_code == ResultCode.OK:
            if task_callback:
                task_callback(progress=90)
            self.logger.info("Checking synchronisation")
            result_code, failure_step = self._check_station_synchronisation(
                task_callback, task_abort_event
            )

        if result_code in [ResultCode.OK, ResultCode.STARTED, ResultCode.QUEUED]:
            if task_callback:
                task_callback(progress=95)
            self.logger.info(f"End {name.lower()}")
            task_status = TaskStatus.COMPLETED
            message = f"{name} Complete"

            self.logger.info(
                "Starting station beamformer with empty channel_groups "
                f"to start the beamformer daisy chain during station {name.lower()}"
            )
            start_time = (datetime.now(timezone.utc) + timedelta(seconds=4)).strftime(
                self.RFC_FORMAT
            )
            self.start_beamformer(
                start_time=start_time, duration=-1, channel_groups=[], scan_id=0
            )
        else:
            self.logger.error(f"{name} failed: {failure_step}")
            task_status = TaskStatus.FAILED
            message = f"{name} Failed: {failure_step}"
        if task_callback:
            task_callback(status=task_status, result=(result_code, message))

    def _check_tile_power_state(
        self: SpsStationComponentManager, desired_state: PowerState
    ) -> tuple[ResultCode, str]:
        """
        Check if the tiles are in the correct PowerState.

        :param desired_state: The desired PowerState for all the tiles
        :return: ResultCode and message
        """
        if not all(
            power_state == desired_state
            for power_state in self._tile_power_states.values()
        ):
            msg = f"Tiles are not in state: {desired_state}"
            self.logger.info(msg)
            return (ResultCode.FAILED, msg)
        return (ResultCode.OK, "")

    def _check_subrack_power_state(
        self: SpsStationComponentManager, desired_state: PowerState
    ) -> tuple[ResultCode, str]:
        """
        Check if the subracks are in the correct PowerState.

        :param desired_state: The desired PowerState for all the subracks
        :return: ResultCode and message
        """
        if not all(
            power_state == desired_state
            for power_state in self._subrack_power_states.values()
        ):
            msg = f"Subracks are not in state: {desired_state}"
            self.logger.info(msg)
            return (ResultCode.FAILED, msg)
        return (ResultCode.OK, "")

    def _wait_for_wren_initilised(
        self: SpsStationComponentManager,
        progress: int,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> tuple[ResultCode, str]:
        """
        Wait for the WREN to be initialised if available.

        :param progress: progress callback update value
        :param task_callback: Update task state
        :param task_abort_event: Abort the task
        :return: ResultCode and message
        """
        if not self._wren_proxy:
            return (ResultCode.OK, "")

        self.logger.debug("Waiting for WREN")
        result_code, failure_step = self._wait_for_wren(
            task_callback,
            task_abort_event,
            timeout=self._wren_health_check_timeout,
            fail_on_timeout=self._wren_health_check_fail_on_timeout,
        )
        if task_callback:
            task_callback(progress=progress)

        return (result_code, failure_step)

    @check_communicating
    def _turn_on_subracks(
        self: SpsStationComponentManager,
        task_abort_event: Optional[threading.Event] = None,
    ) -> tuple[ResultCode, str]:
        """
        Turn on subracks if not already on.

        :param task_abort_event: Abort the task
        :return: a result code and message
        """
        # Snapshot copy: event handlers may update power states concurrently.
        subracks_to_turn_on = [
            fqdn
            for fqdn, power_state in dict(self._subrack_power_states).items()
            if power_state in (PowerState.OFF, PowerState.NO_SUPPLY)
        ]
        if subracks_to_turn_on:
            on_commands = MccsCompositeCommandProxy(self.logger, task_abort_event)
            for fqdn in subracks_to_turn_on:
                on_commands += MccsCommandProxy(fqdn, "On", self.logger)
            # A prototype subrack On waits up to 30s for its PDU ports to
            # switch, so this timeout must be longer than that.
            result_code, message = on_commands(
                command_evaluator=CompositeCommandResultEvaluator(), timeout=40
            )
            if result_code != ResultCode.OK:
                msg = f"subracks failed to power on: {message}"
                self.logger.error(msg)
                return result_code, msg

        tick = 2
        deadline = time.time() + 180

        # wait for subracks to come up
        while time.time() < deadline:
            if all(
                power_state == PowerState.ON
                for power_state in self._subrack_power_states.values()
            ):
                return ResultCode.OK, ""
            if task_abort_event and task_abort_event.is_set():
                self.logger.info("subrack power command has been aborted")
                return ResultCode.ABORTED, "task aborted"
            time.sleep(tick)
        self.logger.error("Timed out waiting for subracks to come up")
        return ResultCode.FAILED, "timed out waiting for subracks to come up"

    @check_communicating
    def _turn_on_tiles(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> tuple[ResultCode, str]:
        """
        Turn on tiles if not already on.

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        :return: a result code and message
        """
        if not all(
            power_state == PowerState.ON
            for power_state in self._tile_power_states.values()
        ):
            results = {}
            for proxy in self._tile_proxies.values():
                if proxy._proxy is None:
                    msg = f"tile proxy {proxy} not formed"
                    self.logger.error(msg)
                    return ResultCode.FAILED, msg
                self.logger.debug(f"Powering on tile {proxy._proxy.name()}")
                results[proxy._proxy.name()] = proxy.on()
                time.sleep(0.25)  # stagger power on by 0.25 seconds per tile
            failed = [
                name
                for name, (status, _) in results.items()
                if status in (TaskStatus.REJECTED, TaskStatus.FAILED)
            ]
            if failed:
                msg = f"tiles failed to power on: {failed}"
                self.logger.error(msg)
                return ResultCode.FAILED, msg
        # wait for tiles to come up
        timeout = 180  # Seconds. Switch may take up to 3 min to recognize a new link
        tick = 2
        start_time = time.time()
        last_time = start_time + timeout
        desired_states = ["Synchronised"]
        while time.time() < last_time:
            time.sleep(tick)
            if task_abort_event and task_abort_event.is_set():
                self.logger.info("_turn_on_tiles task has been aborted")
                return ResultCode.ABORTED, "task aborted"
            states = self._tile_programming_state
            self.logger.debug(f"tileProgrammingState: {states}")
            if all(state in desired_states for state in states):
                self.logger.info(
                    f"All {len(states)} tiles reached {desired_states} "
                    f"in {time.time() - start_time:.0f}s"
                )
                return ResultCode.OK, ""

        not_ready = {
            trl: state
            for trl, state in zip(
                self._tile_proxies.keys(),
                self._tile_programming_state,
            )
            if state not in desired_states
        }
        msg = (
            f"timed out waiting for tiles to reach {desired_states}: "
            f"tiles not in desired state: {not_ready}"
        )
        self.logger.error(msg)
        return ResultCode.FAILED, msg

    @check_communicating
    def _set_tile_source_ips(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> tuple[ResultCode, str]:
        """
        Set source IPs on tiles before initialising.

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        :return: a result code and message
        """
        src_ips1 = [
            str(self._sdn_first_address + 2 * tile_id)
            for tile_id in range(self._number_of_tiles)
        ]
        src_ips2 = [
            str(self._sdn_first_address + 2 * tile_id + 1)
            for tile_id in range(self._number_of_tiles)
        ]
        for tile_id, (src_ip1, src_ip2) in enumerate(zip(src_ips1, src_ips2)):
            self.logger.debug(
                f"Setting source IPs on tile {tile_id}: {src_ip1}, {src_ip2}"
            )
        raise_for_group_failures(
            "write srcip40gfpga1",
            group_write_attribute(
                self._tile_group, "srcip40gfpga1", src_ips1, multi=True
            ),
        )
        raise_for_group_failures(
            "write srcip40gfpga2",
            group_write_attribute(
                self._tile_group, "srcip40gfpga2", src_ips2, multi=True
            ),
        )
        return ResultCode.OK, ""

    @check_communicating
    def _wait_for_arp_table(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> tuple[ResultCode, str]:
        """
        Wait for ARP tables on tiles before continuing.

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        :return: a result code and message
        """
        timeout = 30
        tick = 2
        start_time = time.time()
        for tile_trl, tile_proxy in self._tile_proxies.items():
            last_time = time.time() + timeout
            tile = tile_proxy._proxy
            if tile is None:
                msg = f"{tile_trl} proxy not set up"
                self.logger.error(msg)
                return ResultCode.FAILED, msg
            while time.time() < last_time:
                self.logger.debug(f"Waiting on {tile_trl} ARP table.")
                if tile.GetArpTable() != '{"0": [], "1": []}':
                    break
                time.sleep(tick)
            if tile.GetArpTable() == '{"0": [], "1": []}':
                msg = f"failed to populate ARP table of {tile_trl}"
                self.logger.error(msg)
                return ResultCode.FAILED, msg
            self.logger.debug(f"Got ARP table for {tile_trl}")
        self.logger.info(
            f"ARP tables populated for all {len(self._tile_proxies)} tiles "
            f"in {time.time() - start_time:.0f}s"
        )
        return ResultCode.OK, ""

    @check_communicating
    def _reinitialise_tiles(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
        progress_start: int = 0,
        progress_end: int = 100,
        force_reprogramming: bool = True,
    ) -> tuple[ResultCode, str]:
        """
        Initialise tiles.

        Initialise tiles by reconfiguring all internal peripherals, and
        optionally reprogramming the FPGAs. This is required prior to
        station synchronization.

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        :param progress_start: progress percentage at the start of this step,
            used to interpolate progress callbacks during the polling wait.
        :param progress_end: progress percentage reported once tiles are ready.
        :param force_reprogramming: whether to erase and reprogram the FPGAs.
            If false, the tiles keep their firmware.
        :return: a result code and message

        """
        progress_window = progress_end - progress_start
        # The LRC id of each tile's ReInitialise command, by tile TRL.
        command_ids: dict[str, str] = {}
        rejected: list[str] = []
        for tile_trl, proxy in self._tile_proxies.items():
            if proxy._proxy is None:
                msg = f"tile proxy {proxy} not formed"
                self.logger.error(msg)
                return ResultCode.FAILED, msg
            self.logger.debug(f"Re-initialising tile {proxy._proxy.name()}")
            [result_code], [command_id] = proxy._proxy.ReInitialise(
                json.dumps({"force_reprogramming": force_reprogramming})
            )
            time.sleep(0.25)  # stagger initialisation by 0.25 seconds per tile
            if result_code in [ResultCode.FAILED, ResultCode.REJECTED]:
                rejected.append(f"{tile_trl}: {command_id}")
            command_ids[tile_trl] = command_id
        if rejected:
            msg = f"tiles failed to start initialising: {rejected}"
            self.logger.error(msg)
            return ResultCode.FAILED, msg

        # wait for tiles to come up
        timeout = 180  # Seconds. Switch may take up to 3 min to recognize a new link
        tick = 2
        start_time = time.time()
        last_time = start_time + timeout
        desired_states = ["Synchronised"]
        last_reported_count = 0
        n_tiles = len(self._tile_proxies)
        while time.time() < last_time:
            time.sleep(tick)
            states = self.tile_programming_state()
            self.logger.debug(f"tileProgrammingState: {states}")
            # Wait for each tile to finish initialise and reach the correct state
            ready_count = 0
            for (tile_trl, proxy), state in zip(self._tile_proxies.items(), states):
                finished = self._get_lrc_finished(proxy, command_ids[tile_trl])
                if finished is None:
                    continue
                if finished["status"] != TaskStatus.COMPLETED.name:
                    msg = (
                        f"{tile_trl} failed to initialise: "
                        f"{finished['status']} {finished.get('result')}"
                    )
                    self.logger.error(msg)
                    return ResultCode.FAILED, msg
                if state in desired_states:
                    ready_count += 1
            if ready_count == n_tiles:
                self.logger.info(
                    f"All {n_tiles} tiles reached {desired_states} "
                    f"in {time.time() - start_time:.0f}s"
                )
                if task_callback:
                    task_callback(progress=progress_end)
                return ResultCode.OK, ""
            if task_callback and ready_count != last_reported_count:
                # Fire a callback only when another tile reaches the desired state,
                # interpolating the progress window across the number of tiles.
                progress = int(progress_start + progress_window * ready_count / n_tiles)
                task_callback(progress=progress)
                last_reported_count = ready_count
        msg = "timed out waiting for tiles to come up"
        self.logger.error(msg)
        return ResultCode.FAILED, msg

    def _get_lrc_finished(
        self: SpsStationComponentManager,
        proxy: _TileProxy,
        command_id: str,
    ) -> Optional[dict[str, Any]]:
        """
        Return a tile's finished entry for a long running command.

        :param proxy: the proxy of the tile that ran the command.
        :param command_id: the id of the long running command.
        :return: the command's entry from the tile's ``lrcFinished``, with its
            ``status`` and ``result``, or None if it has not finished yet.
        """
        assert proxy._proxy is not None  # for the type checker
        for finished in proxy._proxy.lrcFinished or []:
            entry = json.loads(finished)
            if entry.get("uid") == command_id:
                return entry
        return None

    @check_communicating
    def _wait_for_wren(
        self,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
        timeout: float = 120,
        poll_interval: float = 0.1,
        fail_on_timeout: bool = False,
    ) -> tuple[ResultCode, str]:
        """
        Wait for the WREN to be health.

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        :param timeout: The timeout (seconds)
        :param poll_interval: The polling interval (seconds)
        :param fail_on_timeout: Return failed on timeout

        :return: a result code and message

        """
        # Ensure we have the WREN Proxy object
        assert self._wren_proxy is not None, "WREN Proxy is None"

        # Get the health once directly and thereafter wait for change events.
        self._wren_proxy.update_health_state()

        # Start polling
        start_time = time.time()
        while True:
            # If abort is set then return early
            if task_abort_event and task_abort_event.is_set():
                self.logger.info("_wait_for_wren task has been aborted")
                return ResultCode.ABORTED, "task aborted"

            # Now check if the WREN health is ok
            if self._wren_proxy.health_state_ok.is_set():
                return ResultCode.OK, ""

            # Check if we should abort. Put this here to ensure we run the loop
            # once even if timeout == 0
            if time.time() - start_time > timeout:
                break

            # Wait for a moment
            time.sleep(poll_interval)

        # If we timeout then log a message with the final health state.
        message = (
            "Timed out waiting for WREN to come up, "
            f"current state is '{self._wren_proxy.health}'"
        )

        # If the feature flag is set log an error and return FAILED. If the
        # feature flag is not set then result OK
        self.logger.error(message)
        return ResultCode.FAILED if fail_on_timeout else ResultCode.OK, message

    @check_communicating
    def _initialise_tile_parameters(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> tuple[ResultCode, str]:
        """
        Initialise tile parameters.

        Inilitalse parameters which are individually set in each tile,
        after the tile has been programmed.

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        :return: a result code and message
        """
        n_tiles = self._number_of_tiles
        last_tile = n_tiles - 1

        def _per_tile_slices(values: list[Any]) -> list[Any]:
            return [
                values[i * TileData.ADC_CHANNELS : (i + 1) * TileData.ADC_CHANNELS]
                for i in range(n_tiles)
            ]

        if self._desired_preadu_levels is not None:
            self.logger.info(
                "Initialise routine overriding MccsTile instance PreaduAttenuation "
            )
            raise_for_group_failures(
                "write preaduLevels",
                group_write_attribute(
                    self._tile_group,
                    "preaduLevels",
                    _per_tile_slices(self._desired_preadu_levels),
                    multi=True,
                ),
            )
        if self._desired_static_delays is not None:
            self.logger.info(
                "Initialise routine overriding MccsTile instance StaticTimeDelays "
            )
            raise_for_group_failures(
                "write staticTimeDelays",
                group_write_attribute(
                    self._tile_group,
                    "staticTimeDelays",
                    _per_tile_slices(self._desired_static_delays),
                    multi=True,
                ),
            )
        raise_for_group_failures(
            "write channeliserRounding",
            group_write_attribute(
                self._tile_group, "channeliserRounding", self._channeliser_rounding
            ),
        )
        raise_for_group_failures(
            "write cspRounding",
            group_write_attribute(
                self._tile_group, "cspRounding", self._desired_csp_rounding
            ),
        )
        raise_for_group_failures(
            "write cspSpeadFormat",
            group_write_attribute(
                self._tile_group, "cspSpeadFormat", self._csp_spead_format
            ),
        )
        raise_for_group_failures(
            "write ppsDelayCorrection",
            group_write_attribute(
                self._tile_group,
                "ppsDelayCorrection",
                self._pps_delay_corrections[:n_tiles],
                multi=True,
            ),
        )
        raise_for_group_failures(
            "run ConfigureStationBeamformer",
            group_command(
                self._tile_group,
                "ConfigureStationBeamformer",
                [
                    json.dumps(
                        {"is_first": tile_no == 0, "is_last": tile_no == last_tile}
                    )
                    for tile_no in range(n_tiles)
                ],
                multi=True,
                arg_type=tango.CmdArgType.DevString,
            ),
        )
        self._set_beamformer_table()
        return ResultCode.OK, ""

    @check_communicating
    def _initialise_station(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> tuple[ResultCode, str]:
        """
        Initialise complete station.

        Set parameters in individual tiles which depend on the whole station.

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        :return: a result code and message
        """
        #
        # Configure 40G ports.
        # Each TPM has 2 IP addresses starting at the provided address
        # Each TPM 40G port point to the corresponding
        # Last TPM uses CSP ingest address and port
        #
        # ip_head, ip_tail = self._fortygb_network_address.rsplit(".", maxsplit=1)
        # base_ip3 = int(ip_tail)
        last_tile_id = self._number_of_tiles - 1

        def _csp_download_args(tile_id: int) -> str:
            if tile_id == last_tile_id:
                is_last_tile = True
                dst_ip1 = self._csp_ingest_address
                dst_ip2 = self._csp_ingest_address
                src_port = self._csp_source_port
                dst_port = self._csp_ingest_port
            else:
                is_last_tile = False
                dst_ip1 = str(self._sdn_first_address + 2 * tile_id + 2)
                dst_ip2 = str(self._sdn_first_address + 2 * tile_id + 3)
                src_port = self._source_port
                dst_port = self._destination_port
            return json.dumps(
                {
                    "source_port": src_port,
                    "destination_ip_1": dst_ip1,
                    "destination_ip_2": dst_ip2,
                    "destination_port": dst_port,
                    "is_last": is_last_tile,
                    "netmask": self._sdn_netmask,
                    "gateway": self._sdn_gateway,
                }
            )

        raise_for_group_failures(
            "run SetCspDownload",
            group_command(
                self._tile_group,
                "SetCspDownload",
                [
                    _csp_download_args(tile_id)
                    for tile_id in range(self._number_of_tiles)
                ],
                multi=True,
                arg_type=tango.CmdArgType.DevString,
            ),
        )
        return ResultCode.OK, ""

    @check_communicating
    def _check_station_synchronisation(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> tuple[ResultCode, str]:
        """
        Check tile synchronization.

        Wait for a second boundary and check all FPGAs in all tiles report
        the same time
        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        :return: a result code and message
        """
        tiles = list(self._tile_proxies.values())
        tile0 = tiles[0]._proxy
        assert tile0 is not None

        for i in range(5):
            time0 = (tile0.GetFpgaUnixTime())[0]
            timeout = 15
            while (tile0.GetFpgaUnixTime())[0] == time0:
                if timeout == 0:
                    self.logger.error("Timeout waiting for FPGA time second tick")
                    return (
                        ResultCode.FAILED,
                        "timeout waiting for FPGA time second tick",
                    )
                time.sleep(0.1)
                timeout = timeout - 1
            result: list[int] = []
            time.sleep(0.4)  # Wait till mid second
            for proxy in tiles:
                assert proxy._proxy is not None
                result = result + list(proxy._proxy.GetFpgaUnixTime())
            self.logger.debug(f"Current FPGA times:{result}")
            if any(result[0] != time_n for time_n in result):
                self.logger.warning("FPGA time counters not synced, try again")
                time.sleep(1)
            else:
                self.logger.info(
                    f"Station synchronised: all {len(result)} FPGA times = {result[0]}"
                )
                return ResultCode.OK, ""

        # Loop over tiles, comparing tile n FPGA0, FPGA1 reference time to tile 1 FPGA0
        # reference time, if they differ we add the to the erorr message.
        ref_time = result[0]
        not_synced = {
            trl: result[2 * i : 2 * i + 2]
            for i, trl in enumerate(self._tile_proxies.keys())
            if any(t != ref_time for t in result[2 * i : 2 * i + 2])
        }
        msg = (
            f"FPGA time counters not synced after 5 retries "
            f"(ref={ref_time}): {not_synced}"
        )
        self.logger.error(msg)
        return ResultCode.FAILED, msg

    def _route_data(
        self: SpsStationComponentManager,
        start_bandpasses: Optional[bool] = None,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> tuple[ResultCode, str]:
        """
        Route data streams to relevant DAQs.

        Route integrated data (for bandpasses) over the 1G to bandpass DAQ, route
        channelised data (for calibration) over the 10G to the calibration DAQ
        (if available) and everything else over the 10G to the LMC DAQ.

        :param start_bandpasses: whether to start sending
            integrated data, defaults to deployed default.
        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Abort the task
        :return: a result code and message
        """
        if self._lmc_daq_proxy is not None and self._lmc_daq_proxy._proxy is not None:
            lmc_daq_status = json.loads(self._lmc_daq_proxy._proxy.DaqStatus())
            self._lmc_ip = lmc_daq_status["Receiver IP"][0]
            self._lmc_port = lmc_daq_status["Receiver Ports"][0]

        if (
            self._calibration_daq_proxy is not None
            and self._calibration_daq_proxy._proxy is not None
        ):
            calibration_daq_status = json.loads(
                self._calibration_daq_proxy._proxy.DaqStatus()
            )
            self._calibration_ip = calibration_daq_status["Receiver IP"][0]
            self._calibration_port = calibration_daq_status["Receiver Ports"][0]

        if (
            self._bandpass_daq_proxy is not None
            and self._bandpass_daq_proxy._proxy is not None
        ):
            bandpass_daq_status = json.loads(
                self._bandpass_daq_proxy._proxy.DaqStatus()
            )
            self._lmc_integrated_ip = bandpass_daq_status["Receiver IP"][0]
            self._lmc_integrated_port = bandpass_daq_status["Receiver Ports"][0]
        if not self._lmc_integrated_mode_locked:
            mode = self._read_lmc_integrated_mode_from_bandpass_daq(
                log_context="route_data"
            )
            if mode is not None:
                self._lmc_integrated_mode = mode
                self._lmc_integrated_mode_locked = True

        self.logger.info(
            "Configuring LMC Integrated Download: "
            f"{self._lmc_integrated_ip}:{self._lmc_integrated_port}"
        )
        integrated_result_code, integrated_message = self.set_lmc_integrated_download(
            mode=self._lmc_integrated_mode,
            dst_ip=self._lmc_integrated_ip,
            dst_port=self._lmc_integrated_port,
            channel_payload_length=self._lmc_channel_payload_length,
            beam_payload_length=self._lmc_beam_payload_length,
            lock_mode=False,
        )
        if integrated_result_code[0] != ResultCode.OK:
            msg = (
                f"Failed to configure LMC integrated download: {integrated_message[0]}"
            )
            self.logger.error(msg)
            return ResultCode.FAILED, msg

        self.logger.info(f"Configuring LMC Download: {self._lmc_ip}:{self._lmc_port}")
        lmc_result_code, lmc_message = self.set_lmc_download(
            mode=self._lmc_mode,
            dst_ip=self._lmc_ip,
            dst_port=self._lmc_port,
            payload_length=self._lmc_payload_length,
        )
        if lmc_result_code[0] != ResultCode.OK:
            msg = f"Failed to configure LMC download: {lmc_message[0]}"
            self.logger.error(msg)
            return ResultCode.FAILED, msg

        if (
            self._calibration_daq_proxy is not None
            and self._calibration_daq_proxy._proxy is not None
        ):
            self.logger.info(
                "Sending channelised data to Calibration Daq: "
                f"{self._calibration_ip}:{self._calibration_port}"
            )
            calibration_result_code, calibration_message = self.set_lmc_download(
                mode=self._lmc_mode,
                data_type="channelised",
                dst_ip=self._calibration_ip,
                dst_port=self._calibration_port,
                payload_length=self._lmc_payload_length,
            )
            if calibration_result_code[0] != ResultCode.OK:
                msg = (
                    "Failed to configure sending channelised data to "
                    f"calibration daq: {calibration_message[0]}"
                )
                self.logger.error(msg)
                return ResultCode.FAILED, msg

        if (
            start_bandpasses
            if start_bandpasses is not None
            else self._start_bandpasses_in_initialise
        ):
            self.logger.info("Starting integrated channel data stream.")
            self.configure_integrated_channel_data(
                integration_time=self._bandpass_integration_time,
                first_channel=0,
                last_channel=511,
            )
        return ResultCode.OK, ""

    @property  # type: ignore[misc]
    @check_communicating
    def is_configured(self: SpsStationComponentManager) -> bool:
        """
        Return whether this station component manager is configured.

        :return: whether this station component manager is configured.
        """
        return self._is_configured

    def self_check(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Run all self check tests.

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Check for abort, defaults to None
        """
        if task_callback is not None:
            task_callback(status=TaskStatus.IN_PROGRESS)

        test_results = self.self_check_manager.run_tests()

        if all(test_result == TestResult.NOT_RUN for test_result in test_results):
            if task_callback is not None:
                task_callback(
                    status=TaskStatus.FAILED,
                    result=(
                        ResultCode.FAILED,
                        "No tests ran, test requirements not met, check logs.",
                    ),
                )
            return
        if all(
            test_result in [TestResult.PASSED, TestResult.NOT_RUN]
            for test_result in test_results
        ):
            if task_callback is not None:
                task_callback(
                    status=TaskStatus.COMPLETED,
                    result=(ResultCode.OK, "Tests completed OK."),
                )
            return
        if task_callback is not None:
            task_callback(
                status=TaskStatus.FAILED,
                result=(
                    ResultCode.FAILED,
                    "Not all tests passed or skipped, check report.",
                ),
            )

    def run_test(
        self: SpsStationComponentManager,
        count: int,
        test_name: str,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Run a specific self check test.

        :param count: how many times to run the test.
        :param test_name: which test to run.
        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Check for abort, defaults to None
        """
        if test_name not in self.test_list and task_callback is not None:
            task_callback(
                status=TaskStatus.REJECTED,
                result=(
                    ResultCode.REJECTED,
                    f"{test_name} not in available tests: {self.test_list}",
                ),
            )
            return

        if task_callback is not None:
            task_callback(status=TaskStatus.IN_PROGRESS)

        test_results = self.self_check_manager.run_test(
            test_name=test_name, count=count
        )

        if all(test_result == TestResult.PASSED for test_result in test_results):
            if task_callback is not None:
                task_callback(
                    status=TaskStatus.COMPLETED,
                    result=(ResultCode.OK, "Tests completed OK."),
                )
            return
        if all(test_result == TestResult.NOT_RUN for test_result in test_results):
            if task_callback is not None:
                task_callback(
                    status=TaskStatus.REJECTED,
                    result=(
                        ResultCode.REJECTED,
                        "Tests requirements not met, check logs.",
                    ),
                )
            return
        if task_callback is not None:
            task_callback(
                status=TaskStatus.FAILED,
                result=(
                    ResultCode.FAILED,
                    "Not all tests passed, check report.",
                ),
            )

    # ----------
    # Attributes
    # ----------
    @property
    def pps_delays(self: SpsStationComponentManager) -> list[int]:
        """
        Get PPS delay.

        Array of one value per tile. Returns the PPS delay,
        Values are internally rounded to 1.25 ns steps

        :return: Array of one value per tile, in nanoseconds
        """
        # self._pps_delays is kept current by _on_tile_attribute_change's
        # "timing_pps_delay" case on every subscribed change event, so no live
        # per-tile read is needed here.
        return copy.deepcopy(self._pps_delays)

    def _fire_pps_delay_spread(self: SpsStationComponentManager) -> None:
        """Recompute ppsDelaySpread from Synchronised tiles and fire callback."""
        reported_sync = {
            i: self._pps_delays[i]
            for i in range(self._number_of_tiles)
            if i in self._pps_delays_reported
            and self._tile_programming_state[i] == "Synchronised"
        }
        self._pps_delay_spread = (
            max(reported_sync.values()) - min(reported_sync.values())
            if reported_sync
            else 0
        )
        if self._component_state_callback:
            self._component_state_callback(
                ppsDelaySpread=self._pps_delay_spread,
                synchronisedPpsDelays=reported_sync,
            )

    @property
    def beamformer_daisy_chain_valid(
        self: SpsStationComponentManager,
    ) -> Optional[bool]:
        """
        Return whether the station beamformer daisy chain is correctly configured.

        None until every stage of the daisy chain can be verified.

        :return: True if correctly configured, False if misconfigured, None if unknown.
        """
        return self._beamformer_daisy_chain_valid

    @property
    def tile_data_routing_valid(
        self: SpsStationComponentManager,
    ) -> Optional[bool]:
        """
        Return whether the TPMs route the station beam to CSP ingest.

        :return: True if correctly routed, False if not, None if unknown.
        """
        return self._tile_data_routing_valid

    @property
    def final_tile_beamformer_flagged_count_ok(
        self: SpsStationComponentManager,
    ) -> Optional[bool]:
        """
        Return whether the final tile's station beamformer flagged count is zero.

        None until the final tile has reported its flagged packet counts,
        or while a count is INVALID and the other is zero.

        :return: True if both FPGA counts are zero, False otherwise, None if unknown.
        """
        return self._final_tile_beamformer_flagged_count_ok

    @property
    def pps_delay_spread(self: SpsStationComponentManager) -> int:
        """
        Get PPS delay delta.

        Returns the difference between the maximum and minimum delays so
        that users can track an observed pps drift.
        Returns a result in samples, each sample is 1.25ns.

        :return: Maximum delay difference between tiles in samples.
        """
        return self._pps_delay_spread

    @property
    def pps_delay_corrections(self: SpsStationComponentManager) -> list[int]:
        """
        Get the PPS delay correction.

        :return: Array of pps delay corrections, one value per tile, in nanoseconds
        """
        # self._pps_delay_corrections is kept current by
        # _on_tile_attribute_change's "ppsdelaycorrection" case, so no live
        # per-tile read is needed here.
        return copy.deepcopy(self._pps_delay_corrections)

    @pps_delay_corrections.setter
    def pps_delay_corrections(
        self: SpsStationComponentManager, delays: list[int]
    ) -> None:
        """
        Set PPS delay correction.

        This will be applied during the following Initialisation.

        :param delays: Array of one value per tile, in nanoseconds.
            Values are internally rounded to 1.25 ns steps
        """
        raise_for_group_failures(
            "write ppsDelayCorrection",
            group_write_attribute(
                self._tile_group,
                "ppsDelayCorrection",
                delays[: self._number_of_tiles],
                multi=True,
            ),
        )

    @property
    def static_delays(self: SpsStationComponentManager) -> list[float]:
        """
        Get static time delay correction.

        Array of one value per antenna/polarization (32 per tile), in range +/-124.
        Delay in nanoseconds (positive = increase the signal delay) to correct for
        static delay mismathces, e.g. cable length.

        Tiles that have not yet reported a value, or whose last reported
        value was flagged invalid, contribute NaN for their 32 entries so
        that every other tile's entries stay at their correct antenna
        offset.

        :return: Array of one value per antenna/polarization (32 per tile),
            NaN where a tile's static delays are unknown or invalid.
        """
        return np.concatenate(
            [
                self._static_delays[logical_tile_id]
                for logical_tile_id in range(self._number_of_tiles)
            ]
        ).tolist()

    @static_delays.setter
    def static_delays(
        self: SpsStationComponentManager, delays: list[int | float]
    ) -> None:
        """
        Set static time delay correction.

        :param delays: Array of one value per antenna/polarization (32 per tile)

        :raises RuntimeError: When the tiles logicalTileId is not known,
            this information is required to ensure the delays are applied
            to the correct TPM.
        """
        self._desired_static_delays = delays
        per_tile_delays = []
        for proxy in self._tile_proxies.values():
            assert proxy._proxy is not None  # for the type checker
            __tile_id = proxy._proxy.logicalTileId
            if __tile_id is None:
                raise RuntimeError(
                    "logicalTileId is not valid. "
                    "Unable to set static delays without knowledge of mapping"
                )
            start_entry = (__tile_id) * TileData.ADC_CHANNELS
            end_entry = (__tile_id + 1) * TileData.ADC_CHANNELS
            per_tile_delays.append(delays[start_entry:end_entry])
        raise_for_group_failures(
            "write staticTimeDelays",
            group_write_attribute(
                self._tile_group, "staticTimeDelays", per_tile_delays, multi=True
            ),
        )

    @property
    def channeliser_rounding(self: SpsStationComponentManager) -> np.ndarray:
        """
        Channeliser rounding.

        Number of LS bits dropped in each channeliser frequency channel.
        Valid values 0-7 Same value applies to all antennas and
        polarizations. A tile whose value is INVALID reports -1 for
        every channel.

        :returns: list of 512 values for each Tile, one per channel.
        """
        # self._channeliser_roundings is kept current by
        # _on_tile_attribute_change's "channeliserrounding" case, so no live
        # per-tile read is needed here.
        return self._channeliser_roundings.copy()

    @property
    def csp_rounding(self: SpsStationComponentManager) -> list[int] | None:
        """
        CSP formatter rounding.

        Rounding from 16 to 8 bits in final stage of the
        station beamformer, before sending data to CSP.
        Array of (up to) 384 values, one for each logical channel.
        Range 0 to 7, as number of discarded LS bits.

        :return: CSP formatter rounding for each logical channel.
        """
        # self._csp_rounding is set at construction, kept current on every
        # write, and kept current by _on_tile_attribute_change's
        # "csprounding" case, so no live tile read is needed here. It is
        # -1 for every channel while the final tile's value is INVALID.
        return copy.deepcopy(self._csp_rounding)

    @csp_rounding.setter
    def csp_rounding(self: SpsStationComponentManager, truncation: list[int]) -> None:
        """
        Set CSP formatter rounding.

        :param truncation: list of up to 384 values in the range 0-7.
            Current hardware supports only a single value, thus oly 1st value is used
        """
        self._desired_csp_rounding = copy.deepcopy(truncation)
        self._csp_rounding = copy.deepcopy(truncation)
        final_tile = list(self._tile_proxies.values())[-1]
        assert final_tile._proxy is not None  # for the type checker
        final_tile._proxy.cspRounding = truncation

    @property
    def preadu_levels(self: SpsStationComponentManager) -> list[float]:
        """
        Get attenuator level of preADU channels, one per input channel.

        :return: Array of one value per antenna/polarization (32 per tile)
        """
        return np.concatenate(list(self._preadu_levels.values())).tolist()

    @preadu_levels.setter
    def preadu_levels(self: SpsStationComponentManager, levels: list[float]) -> None:
        """
        Set attenuator level of preADU channels, one per input channel.

        :param levels: ttenuator level of preADU channels, one per input channel, in dB
        """
        n_tiles = self._number_of_tiles
        per_tile_levels = [
            levels[i * TileData.ADC_CHANNELS : (i + 1) * TileData.ADC_CHANNELS]
            for i in range(n_tiles)
        ]
        raise_for_group_failures(
            "write preaduLevels",
            group_write_attribute(
                self._tile_group, "preaduLevels", per_tile_levels, multi=True
            ),
        )
        # Only remember levels the hardware accepted, otherwise every
        # subsequent Initialise would re-apply (and re-fail on) them.
        self._desired_preadu_levels = levels

    @property
    def beamformer_table(self: SpsStationComponentManager) -> list[list[int]]:
        """
        Get beamformer region table.

        Bidimensional array of one row for each 8 channels, with elements:
        0. start physical channel
        1. beam number
        2. subarray ID
        3. subarray_logical_channel
        4. subarray_beam_id
        5. substation_id
        6. aperture_id

        Each row is a set of 7 consecutive elements in the list.

        :return: list of up to 7*48 values
        """
        return copy.deepcopy(self._beamformer_table.tolist())

    @property
    def beamformer_regions(self: SpsStationComponentManager) -> list[list[int]]:
        """
        Get beamformer region table.

        Bidimensional array of one row for each 8 channels, with elements:
        0. start physical channel
        1. number of channels
        2. beam index
        3. subarray ID
        4. subarray_logical_channel
        5. subarray_beam_id
        6. substation_id
        8. aperture_id

        Each row is a set of 8 consecutive elements in the list.

        :return: list of up to 8*48 values
        """
        return copy.deepcopy(self._beamformer_regions.tolist())

    @beamformer_regions.setter
    def beamformer_regions(
        self: SpsStationComponentManager, regions: np.ndarray
    ) -> None:
        """
        Set beamformer region table.

        :param regions: bidimensional array of one row for each 8 channels,
            with elements:
            0. start physical channel
            1. number of channels
            2. beam index
            3. subarray ID
            4. subarray_logical_channel
            5. subarray_beam_id
            6. substation_id
            7. aperture_id

        Each row is a set of 8 consecutive elements in the list.
        """
        self._beamformer_regions = regions

    @property
    def forty_gb_network_address(self: SpsStationComponentManager) -> str:
        """
        Get 40Gb network address.

        :return: IP network address for station network
        """
        return str(self._sdn_first_address)

    @property
    def csp_ingest_address(self: SpsStationComponentManager) -> str:
        """
        Get 40Gb CSP address.

        :return: IP address for CSP ingest port
        """
        return self._csp_ingest_address

    @property
    def csp_ingest_port(self: SpsStationComponentManager) -> int:
        """
        Get 40Gb CSP ingest port.

        :return: UDP port for CSP ingest port
        """
        return self._csp_ingest_port

    @property
    def csp_source_port(self: SpsStationComponentManager) -> int:
        """
        Get 40Gb CSP source port.

        :return: UDP port for CSP source port
        """
        return self._csp_source_port

    @property
    def is_programmed(self: SpsStationComponentManager) -> bool:
        """
        Get TPM programming state.

        :return: True if all TPMs are programmed
        """
        return all(
            programming_state in {"Programmed", "Initialised", "Synchronised"}
            for programming_state in self.tile_programming_state()
        )

    @property
    def test_generator_active(self: SpsStationComponentManager) -> bool:
        """
        Get test generator state.

        :return: True if at least one TPM uses test generator
        """
        # self._test_generator_active is kept current by
        # _on_tile_attribute_change's "testgeneratoractive" case, so no live
        # per-tile read is needed here.
        return any(self._test_generator_active)

    @property
    def is_beamformer_running(self: SpsStationComponentManager) -> bool:
        """
        Get station beamformer state.

        :return: Get station beamformer state
        """
        # self._is_beamformer_running is kept current by
        # _on_tile_attribute_change's "isbeamformerrunning" case, so no live
        # per-tile read is needed here.
        return all(self._is_beamformer_running)

    def tile_programming_state(self: SpsStationComponentManager) -> list[str]:
        """
        Get TPM programming state.

        :return: list of programming state for all TPMs
        """
        # self._tile_programming_state is kept current by
        # _on_tile_attribute_change's "tileprogrammingstate" case on every
        # subscribed change event, so no live per-tile read is needed here.
        return self._tile_programming_state.copy()

    def adc_power(self: SpsStationComponentManager) -> list[float]:
        """
        Get input RMS levels.

        :return: list of RMS levels of ADC inputs
        """
        rms_values: list[float] = []
        for proxy in self._tile_proxies.values():
            assert proxy._proxy is not None  # for the type checker
            rms_values = rms_values + list(proxy.adc_power())
        return rms_values

    def board_temperature_summary(
        self: SpsStationComponentManager,
    ) -> list[float] | None:
        """
        Get summary of board temperatures.

        :return: minimum, average and maximum of board temperatures
        """
        # self._board_temperatures is kept current by
        # _on_tile_attribute_change's "temperatures_board" case, so no live
        # per-tile read is needed here.
        board_temperatures = self._board_temperatures[
            ~np.isnan(self._board_temperatures)
        ]
        if len(board_temperatures) == 0:
            self.logger.info("No data available for summary.")
            return None
        return [
            float(np.min(board_temperatures)),
            float(np.mean(board_temperatures)),
            float(np.max(board_temperatures)),
        ]

    def fpga_temperature_summary(
        self: SpsStationComponentManager,
    ) -> list[float] | None:
        """
        Get summary of FPGAs temperatures.

        :return: minimum, average and maximum of FPGAs temperatures
        """
        # self._fpga1_temperatures/_fpga2_temperatures are kept current by
        # _on_tile_attribute_change's "temperatures_fpga0"/"temperatures_fpga1"
        # cases, so no live per-tile read is needed here.
        fpga_1_temperatures = self._fpga1_temperatures[
            ~np.isnan(self._fpga1_temperatures)
        ]
        fpga_2_temperatures = self._fpga2_temperatures[
            ~np.isnan(self._fpga2_temperatures)
        ]
        if len(fpga_1_temperatures) == 0 or len(fpga_2_temperatures) == 0:
            self.logger.info("No data available for summary.")
            return None
        fpga_temperatures = np.concatenate([fpga_1_temperatures, fpga_2_temperatures])
        return [
            float(np.min(fpga_temperatures)),
            float(np.mean(fpga_temperatures)),
            float(np.max(fpga_temperatures)),
        ]

    def pps_delay_summary(self: SpsStationComponentManager) -> list[float] | None:
        """
        Get summary of PPS delays.

        :return: minimum, average and maximum of PPS delays
        """
        # self._pps_delays/_pps_delays_reported are kept current by
        # _on_tile_attribute_change's "timing_pps_delay" case, so no live per-tile
        # read is needed here.
        pps_delays = [self._pps_delays[i] for i in self._pps_delays_reported]
        if len(pps_delays) == 0:
            self.logger.info("No data available for summary.")
            return None

        return [min(pps_delays), mean(pps_delays), max(pps_delays)]

    def sysref_present_summary(self: SpsStationComponentManager) -> bool:
        """
        Get summary of SYSREF presence.

        :return: TRUE if SYSREF is present in all tiles. Always False for
            now, as sysrefPresent is not yet implemented in
            ska-low-sps-tpm-api and so is not subscribed to.
        """
        return False

    def pll_locked_summary(self: SpsStationComponentManager) -> bool:
        """
        Get summary of PLL lock state.

        :return: TRUE if PLL locked in all tiles
        """
        # self._pll_locked is kept current by _on_tile_attribute_change's
        # "plllocked" case, so no live per-tile read is needed here.
        return all(self._pll_locked)

    def pps_present_summary(self: SpsStationComponentManager) -> bool:
        """
        Get summary of PPS presence.

        :return: TRUE if PPS is present in all tiles
        """
        # self._pps_present is kept current by _on_tile_attribute_change's
        # "timing_pps_present" case, so no live per-tile read is needed here.
        return all(self._pps_present)

    def clock_present_summary(self: SpsStationComponentManager) -> bool:
        """
        Get summary of 10 MHz clock presence.

        :return: TRUE if 10 MHz clock is present in all tiles. Always False
            for now, as clockPresent is not yet implemented in
            ska-low-sps-tpm-api and so is not subscribed to.
        """
        return False

    def forty_gb_network_errors(self: SpsStationComponentManager) -> list[int]:
        """
        Get summary of network errors.

        :return: list of 40Gb network errors for all tiles
        """
        result: list[int] = []
        for tile in self._tile_proxies.values():
            assert tile._proxy is not None  # for the type checker
            result = result + [0, 0]
        return result

    @property
    def test_logs(self: SpsStationComponentManager) -> str:
        """
        Get logs of most recently run self-check test set.

        :return: logs of most recently run self-check test set.
        """
        return self.self_check_manager._test_logs

    @property
    def test_report(self: SpsStationComponentManager) -> str:
        """
        Get report of most recently run self-check test set.

        :return: report of most recently run self-check test set.
        """
        return self.self_check_manager._test_report

    @property
    def test_list(self: SpsStationComponentManager) -> list[str]:
        """
        Get list of self-check tests available.

        :return: list of self-check tests available.
        """
        return self.self_check_manager._tpm_test_names

    @property
    def last_test_results(self: SpsStationComponentManager) -> list[int]:
        """
        Get the last result of each self-check test in testList order.

        :return: list of TestResult integer values, one per test.
        """
        return self.self_check_manager.last_test_results

    @property
    def keep_test_data(self: "SpsStationComponentManager") -> bool:
        """
        Get whether test data will be kept from the self_check_manager.

        :return: whether the test data will be kept.
        """
        return self.self_check_manager.keep_test_data

    @keep_test_data.setter
    def keep_test_data(self: "SpsStationComponentManager", value: bool) -> None:
        """
        Set whether test data will be kept from the self_check_manager.

        :param value: whether or not to keep test data.
        """
        self.self_check_manager.keep_test_data = value

    # ------------
    # commands
    # ------------
    def set_lmc_download(
        self: SpsStationComponentManager,
        mode: str,
        payload_length: int,
        dst_ip: str,
        data_type: str | None = None,
        src_port: int = 0xF0D0,
        dst_port: int = 4660,
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Configure link and size of LMC channel.

        :param mode: '1G' or '10G'
        :param payload_length: SPEAD payload length for LMC packets
        :param dst_ip: Destination IP, defaults to None
        :param data_type: Data type to configure or `None` for all.
        :param src_port: source port, defaults to 0xF0D0
        :param dst_port: destination port, defaults to 4660

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        json_param = json.dumps(
            {
                "mode": mode,
                "data_type": data_type,
                "payload_length": payload_length,
                "destination_ip": dst_ip,
                "destination_port": int(dst_port),
                "source_port": src_port,
                "netmask_40g": self._sdn_netmask,
                "gateway_40g": self._sdn_gateway,
            }
        )
        return self._execute_async_on_tiles("SetLmcDownload", json_param)

    def set_lmc_integrated_download(
        self: SpsStationComponentManager,
        mode: str,
        channel_payload_length: int,
        beam_payload_length: int,
        dst_ip: str = "",
        src_port: int = 0xF0D0,
        dst_port: int = 4660,
        lock_mode: bool = True,
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Configure link and size of integrated LMC channel.

        :param mode: '1G' or '10G'
        :param channel_payload_length: SPEAD payload length for
            integrated channel data
        :param beam_payload_length: SPEAD payload length for integrated
            beam data
        :param dst_ip: Destination IP, defaults to None
        :param src_port: source port, defaults to 0xF0D0
        :param dst_port: destination port, defaults to 4660
        :param lock_mode: whether this call should lock integrated-mode auto refresh.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        if mode.upper() == "40G":
            # 1G means NSDN, 10G means 40G (now 100G) SDN
            # Terminology needs refactoring.
            mode = "10G"
        self._lmc_integrated_mode = mode
        if lock_mode:
            self._lmc_integrated_mode_locked = True
        self._lmc_channel_payload_length = channel_payload_length
        self._lmc_beam_payload_length = beam_payload_length
        if dst_ip == "":
            dst_ip = self._lmc_integrated_ip
        json_param = json.dumps(
            {
                "mode": mode,
                "channel_payload_length": channel_payload_length,
                "beam_payload_length": beam_payload_length,
                "destination_ip": dst_ip,
                "source_port": src_port,
                "destination_port": int(dst_port),
                "netmask_40g": self._sdn_netmask,
                "gateway_40g": self._sdn_gateway,
            }
        )
        return self._execute_async_on_tiles("SetLmcIntegratedDownload", json_param)

    def set_csp_ingest(
        self: SpsStationComponentManager,
        dst_ip: str,
        src_port: int,
        dst_port: int,
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Configure last tile link for CSP ingest channel.

        :param dst_ip: Destination IP, defaults to None
        :param src_port: source port, defaults to 0xF0D0
        :param dst_port: destination port, defaults to 4660

        :return: tuple containing Resultcode and message.
        """
        self._csp_ingest_address = dst_ip
        self._csp_ingest_port = dst_port
        self._csp_source_port = src_port

        fqdn, proxy = list(self._tile_proxies.items())[-1]
        assert proxy._proxy is not None  # for the type checker
        if self._tile_power_states[fqdn] != PowerState.ON:
            # The last tile can't be reconfigured, so it still routes the
            # station beam wherever it did before.
            self._validate_tile_data_routing()
            return ([ResultCode.FAILED], [f"{fqdn} is not in PowerState.ON"])

        result = proxy._proxy.SetCspDownload(
            json.dumps(
                {
                    "source_port": self._csp_source_port,
                    "destination_ip_1": self._csp_ingest_address,
                    "destination_ip_2": self._csp_ingest_address,
                    "destination_port": self._csp_ingest_port,
                    "is_last": True,
                    "netmask": self._sdn_netmask,
                    "gateway": self._sdn_gateway,
                }
            )
        )
        # The last tile reports its new routes shortly, which re-checks the
        # routing. Checking before then would briefly report it as wrong, so
        # only check now if that report won't come: the command failed, or the
        # routes were already right (unchanged routes may not be reported).
        command_failed = result[0][0] != ResultCode.OK
        routes_already_match = self._check_csp_ingest_routes(log_mismatches=False)
        if command_failed or routes_already_match:
            self._validate_tile_data_routing()
        return result

    def set_beamformer_table(
        self: SpsStationComponentManager, beamformer_table: list[list[int]]
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Set the frequency regions to be beamformed into each beam.

        :param beamformer_table: a list encoding up to 48 regions, with each
            region corresponding to 8 channels. Entry items specify:

        * start physical channel
        * beam_index:  subarray beam used for this region, range [0:48)
        * subarray_id: ID of the subarray [1:48]
        * subarray_logical_channel: Logical channel in the subarray
            it is the same for all (sub)stations in the subarray
            Defaults to station logical channel
        * subarray_beam_id: ID of the subarray beam
            Defaults to beam index
        * substation_ID: ID of the substation
            Defaults to 0 (no substation)
        * aperture_id:  ID of the aperture (station*100+substation?)

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        number_entries = len(beamformer_table)
        for i in range(number_entries):
            self._desired_beamformer_table[i] = beamformer_table[i]
        for i in range(number_entries, 48):
            self._desired_beamformer_table[i] = [0, 0, 0, 0, 0, 0, 0]
        return self._set_beamformer_table()

    def _set_beamformer_table(
        self: SpsStationComponentManager,
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Set the frequency regions to be beamformed into a single beam.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        # At least one entry in the beamformer table must be not null
        # Entries with start channel & subarray ID = 0 are ignored in MccsTile
        if all(
            (entry[0] == 0 and entry[2] == 0)  # At least one region must exist
            for entry in self._desired_beamformer_table
        ):
            self._desired_beamformer_table[0] = [128, 0, 0, 0, 0, 0, 0]
            self.logger.warning("No regions specified, providing a default one")
        last_entry = 0
        using_channel_0 = False
        # transmit only entries up to the last valid one
        for index, entry in enumerate(self._desired_beamformer_table):
            if entry[0] != 0 or entry[2] != 0:  # valid entry
                last_entry = index
                if entry[0] == 0:  # DC channel is not properly handled in HW
                    using_channel_0 = True
        if using_channel_0:
            self.logger.warning("Using channel 0: DC channel not handled in hardware")
        beamformer_regions = []
        for entry in self._desired_beamformer_table[0 : last_entry + 1]:
            beamformer_regions.append(list([entry[0], 8]) + list(entry[1:7]))
        return self._execute_async_on_tiles(
            "SetBeamformerRegions",
            list(itertools.chain.from_iterable(beamformer_regions)),
        )

    def load_calibration_coefficients(
        self: SpsStationComponentManager, calibration_coefficients: list[float]
    ) -> None:
        """
        Load calibration coefficients.

        These may include any rotation matrix (e.g. the
        parallactic angle), but do not include the geometric delay.

        :param calibration_coefficients: a bidirectional complex array of
            coefficients, flattened into a list
        """
        antenna = int(calibration_coefficients[0])
        tile = antenna // 16
        tile_antenna = antenna % 16
        proxies = list(self._tile_proxies.values())
        proxy = proxies[tile]._proxy
        assert proxy is not None  # for the type checker
        coefs = copy.deepcopy(calibration_coefficients)
        coefs[0] = float(tile_antenna)
        proxy.LoadCalibrationCoefficients(list(coefs))

    def load_calibration_coefficients_for_channels(
        self: SpsStationComponentManager,
        calibration_coefficients: list[float],
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Load calibration coefficients for all antennas and specific channels.

        :param calibration_coefficients: a tridimensional complex array of
            coefficients, indexed by channels, antennas, polarizations,
            flattened into a list. First element is first channel.
            Dimension of antennas is 256, in tile antenna order,
            Dimension of polarizations is 4.
        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Check for abort, defaults to None

        :raises ValueError: when the number of coefficients is insufficient or
            not a multiple of 2048 (i.e. 8 coefficients per channel per antenna)
        """
        if len(calibration_coefficients) < 2047:
            self.logger.error("Insufficient calibration coefficients")
            raise ValueError("Insufficient calibration coefficients")
        if len(calibration_coefficients) % 2048 != 1:
            self.logger.error(
                "Incomplete specification of coefficient. "
                "Needs 8 values (4 complex Jones) per channel per antenna"
            )
            raise ValueError("Incomplete specification of coefficient")
        if task_callback:
            task_callback(status=TaskStatus.IN_PROGRESS)

        first_channel = calibration_coefficients[0]
        coefficients = np.array(calibration_coefficients[1:]).reshape([-1, 256, 8])
        n_tiles = self._number_of_tiles
        per_tile_coefficients = [
            [first_channel]
            + list(coefficients[:, (t * 16) : ((t + 1) * 16), :].reshape([-1]))
            for t in range(n_tiles)
        ]
        raise_for_group_failures(
            "run LoadCalibrationCoefficientsForChannels",
            group_command(
                self._tile_group,
                "LoadCalibrationCoefficientsForChannels",
                per_tile_coefficients,
                multi=True,
                arg_type=tango.CmdArgType.DevVarDoubleArray,
            ),
        )

        if task_callback:
            task_callback(
                status=TaskStatus.COMPLETED,
                result=(ResultCode.OK, "Command Executed without issue"),
            )

    def apply_calibration(
        self: SpsStationComponentManager, switch_time: str
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Switch the calibration bank.

        (i.e. apply the calibration coefficients previously loaded by
        :py:meth:`load_calibration_coefficients`).

        :param switch_time: an optional time at which to perform the
            switch

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        return self._execute_async_on_tiles("ApplyCalibration", switch_time)

    def load_pointing_delays(
        self: SpsStationComponentManager, delay_list: list[float]
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Specify the delay in seconds and the delay rate in seconds/second.

        The delay_array specifies the delay and delay rate for each antenna.
        First element in the array is beam_index: specifies which beam is
        desired (range 0-47, limited to 7 in the current firmware)
        Other elements are pairs of delay and delay rate for each antenna,
        in EEP antenna order.
        delay_list[2*eep_index -1] is delay, in seconds, and
        delay_list[2*eep] is the delay rate, in second/second, for antenna
        with given EEP index (range 1-256)

        Only Synchronised tiles will accept pointing delays; tiles that
        aren't are skipped (nothing is committed until the subsequent
        :py:meth:`apply_pointing_delays`).

        :param delay_list: delay in seconds, and delay rate in seconds/second

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        tile_delays = self._calculate_delays_per_tile(delay_list)

        self.last_pointing_delays = delay_list

        per_tile_delays = []
        for tile_proxy in self._tile_proxies.values():
            assert tile_proxy._proxy is not None
            tile_no = tile_proxy._proxy.logicalTileId
            per_tile_delays.append(tile_delays[tile_no])

        replies = group_command(
            self._tile_group,
            "LoadPointingDelays",
            per_tile_delays,
            multi=True,
            arg_type=tango.CmdArgType.DevVarDoubleArray,
        )
        skipped_tiles = [reply.dev_name() for reply in replies if reply.has_failed()]

        if skipped_tiles:
            return [ResultCode.FAILED], [
                "Failed to set pointing delays for 1 or more Tiles: "
                f"{skipped_tiles}."
            ]
        return [ResultCode.OK], ["LoadPointingDelays command completed OK"]

    def apply_pointing_delays(
        self: SpsStationComponentManager, load_time: str
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Load the pointing delay at a specified time.

        :param load_time: time at which to load the pointing delay

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        return self._execute_async_on_tiles("ApplyPointingDelays", load_time)

    def start_beamformer(
        self: SpsStationComponentManager,
        start_time: Optional[str] = None,
        duration: int = -1,
        channel_groups: Optional[list[int]] = None,
        scan_id: int = 0,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Start the beamformer at the specified time.

        NOTE: Supplying ``start_time`` is recommended. Transient station
        beamformer error spikes at startup are caused by non-synchronised TPM
        beamformer start (SKB-1397). Simultaneous starts avoid the issue.
        A start time 4 seconds in the future is typically sufficient for
        the request to arrive on the TPMs.

        :param start_time: time at which to start the beamformer,
            defaults to 0
        :param duration: duration for which to run the beamformer,
            defaults to -1 (run forever)
        :param channel_groups: Channel groups to which the command applies.
        :param scan_id: ID of the scan which is started.
        :param task_callback: Update task state, defaults to None.
        :param task_abort_event: Check for abort, defaults to None
        """
        if task_callback is not None:
            task_callback(status=TaskStatus.IN_PROGRESS)

        parameter_list: dict[str, Any] = {
            "start_time": start_time,
            "duration": duration,
            "scan_id": scan_id,
        }
        if channel_groups is not None:
            parameter_list["channel_groups"] = channel_groups
        json_argument = json.dumps(parameter_list)
        start_beamformer_commands = MccsCompositeCommandProxy(self.logger)
        for tile_trl in self._tile_proxies:
            start_beamformer_commands += MccsCommandProxy(
                device_name=tile_trl,
                command_name="StartBeamformer",
                logger=self.logger,
                default_args=json_argument,
            )
        result, message = start_beamformer_commands(
            command_evaluator=CompositeCommandResultEvaluator(),
        )
        if task_callback is not None:
            task_callback(
                status=TaskStatus.COMPLETED,
                result=(result, message),
            )

    def stop_beamformer_for_channels(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
        *,
        channel_groups: Optional[list[int]] = None,
    ) -> None:
        """
        Run the stop_beamformer method.

        :param channel_groups: Channel groups to which the command applies.
        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Check for abort, defaults to None
        """
        logging.info(f"stop_beamformer called for channel_groups {channel_groups}")
        self.stop_beamformer(
            channel_groups=channel_groups,
            task_callback=task_callback,
            task_abort_event=task_abort_event,
        )

    def stop_beamformer(
        self: SpsStationComponentManager,
        channel_groups: Optional[list[int]],
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Stop the beamformer.

        :param channel_groups: Channel groups to which the command applies.
        :param task_callback: Update task state, defaults to None.
        :param task_abort_event: Check for abort, defaults to None
        """
        parameter_list = {}
        parameter_list = {"channel_groups": channel_groups}
        json_argument = json.dumps(parameter_list)
        if task_callback is not None:
            task_callback(status=TaskStatus.IN_PROGRESS)

        stop_beamformer_commands = MccsCompositeCommandProxy(self.logger)
        for tile_trl in self._tile_proxies:
            stop_beamformer_commands += MccsCommandProxy(
                device_name=tile_trl,
                command_name="StopBeamformer",
                logger=self.logger,
                default_args=json_argument,
            )
        result, message = stop_beamformer_commands(
            command_evaluator=CompositeCommandResultEvaluator()
        )
        if task_callback is not None:
            task_callback(
                status=TaskStatus.COMPLETED,
                result=(result, message),
            )

    def load_scan_id(
        self: SpsStationComponentManager,
        scan_id: int,
        channel_groups: list[int],
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Load or change the scan ID to a set of channel groups.

        Used in the Scan/EndScan ObsMode command to update the scan ID
        at the beginning of a scan, without stopping the beamformer

        :param scan_id: the new scan ID to set
        :param channel_groups: list of channel groups, in range 0:48.
                group 0 for channels 0-7, to group 47 for channels 380-383

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        json_arg = json.dumps({"channel_groups": channel_groups, "scan_id": scan_id})
        return self._execute_async_on_tiles("LoadScanId", json_arg)

    def beamformer_running_for_channels(
        self: SpsStationComponentManager,
        channel_groups: list[int] | None,
    ) -> bool:
        """
        Check if the beamformer is running in a list of channel blocks.

        :param channel_groups: List of channel blocks to check

        :return: True if the beamformer is running
        """
        json_arg = json.dumps({"channel_groups": channel_groups})
        return all(
            tile._proxy is not None
            and tile._proxy.BeamformerRunningForChannels(json_arg)
            for tile in self._tile_proxies.values()
        )

    def configure_integrated_channel_data(
        self: SpsStationComponentManager,
        integration_time: float,
        first_channel: int,
        last_channel: int,
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Configure and start the transmission of integrated channel data.

        Configure with the
        provided integration time, first channel and last channel. Data are sent
        continuously until the StopIntegratedData command is run.

        :param integration_time: integration time in seconds, defaults to 0.5
        :param first_channel: first channel
        :param last_channel: last channel

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        parameter_list = {
            "integration_time": integration_time,
            "first_channel": first_channel,
            "last_channel": last_channel,
        }
        json_argument = json.dumps(parameter_list)
        return self._execute_async_on_tiles(
            "ConfigureIntegratedChannelData", json_argument
        )

    def configure_integrated_beam_data(
        self: SpsStationComponentManager,
        integration_time: float,
        first_channel: int,
        last_channel: int,
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Configure and start the transmission of integrated channel data.

        Configure with the
        provided integration time, first channel and last channel. Data are sent
        continuously until the StopIntegratedData command is run.

        :param integration_time: integration time in seconds, defaults to 0.5
        :param first_channel: first channel
        :param last_channel: last channel

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        parameter_list = {
            "integration_time": integration_time,
            "first_channel": first_channel,
            "last_channel": last_channel,
        }
        json_argument = json.dumps(parameter_list)
        return self._execute_async_on_tiles(
            "ConfigureIntegratedBeamData", json_argument
        )

    def stop_integrated_data(
        self: SpsStationComponentManager,
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Stop the integrated data.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        return self._execute_async_on_tiles("StopIntegratedData")

    def send_data_samples(
        self: SpsStationComponentManager, argin: str, force: bool = False
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Front end for send_xxx_data methods.

        :param argin: Json encoded parameter List
        :param force: whether to cancel ongoing requests first.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        pending_requests = [
            dev._proxy.pendingDataRequests
            for dev in self._tile_proxies.values()
            if dev._proxy is not None
        ]
        if any(pending_requests):
            if not force:
                return [ResultCode.REJECTED], [
                    f"Current pending data requests: {pending_requests}."
                    " Call with 'force: True' to abort current send operations."
                ]
            result_code, message = self.stop_data_transmission()

            if result_code[0] != ResultCode.OK:
                return result_code, [f"Couldn't stop data transmission: {message[0]}"]
        return self._execute_async_on_tiles("SendDataSamples", argin)

    def stop_data_transmission(
        self: SpsStationComponentManager,
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Stop data transmission for send_channelised_data_continuous.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        return self._execute_async_on_tiles("StopDataTransmission")

    def configure_test_generator(
        self: SpsStationComponentManager, argin: str
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Distribute to tiles command configure_test_generator.

        :param argin: Json encoded parameter List

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        return self._execute_async_on_tiles("ConfigureTestGenerator", argin)

    @check_communicating
    def start_acquisition(
        self: SpsStationComponentManager,
        start_time: Optional[str] = None,
        delay: Optional[int] = 2,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Start acquisition using slow command.

        :param start_time: the time at which to start data acquisition, defaults to None
        :param delay: delay start, defaults to 2
        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Check for abort, defaults to None
        """
        if task_callback:
            task_callback(status=TaskStatus.IN_PROGRESS)

        if start_time is None:
            start_time = Time(int(time.time() + 2), format="unix").isot + "Z"
        else:
            delay = 0

        parameter_list = {"start_time": start_time, "delay": delay}
        json_argument = json.dumps(parameter_list)
        raise_for_group_failures(
            "run StartAcquisition",
            group_command(self._tile_group, "StartAcquisition", json_argument),
        )

        if task_callback:
            task_callback(
                status=TaskStatus.COMPLETED,
                result=(ResultCode.OK, "Start acquisition has completed"),
            )

    def _start_daq(
        self: SpsStationComponentManager,
        daq_mode: str,
    ) -> None:
        # Stop any consumers left by a previous run so Start begins from idle.
        self._stop_daq()
        self.logger.info(f"Starting daq to capture in mode {daq_mode}")
        on_command = MccsCommandProxy(
            self._active_calibration_daq_trl, "Start", self.logger
        )
        result, message = on_command(json.dumps({"modes_to_start": daq_mode}))
        if result != ResultCode.OK:
            raise ValueError(f"DAQ failed to start in {daq_mode}: {message}")

    def _stop_daq(self: SpsStationComponentManager) -> None:
        self.logger.info("Stopping DAQ")
        off_command = MccsCommandProxy(
            self._active_calibration_daq_trl, "Stop", self.logger
        )
        result, message = off_command()
        if result != ResultCode.OK:
            raise ValueError(f"DAQ failed to stop: {message}")

    @check_communicating
    def acquire_data_for_calibration(
        self: SpsStationComponentManager,
        first_channel: int,
        last_channel: int,
        start_time: str | None = None,
        daq_mode: str = "TCC",
        nof_samples: int = 1835008,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Acquire data for calibration.

        :param start_time: UTC Time for start sending data.
        :param first_channel: first channel to calibrate for
        :param last_channel: last channel to calibrate for
        :param daq_mode: the correlator mode to start, xGPU or TCC.
        :param nof_samples: the number of samples to integrate, only variable in TCC.
        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Check for abort, defaults to None
        """
        self.acquiring_data_for_calibration.set()
        transmission_started = False
        try:
            states = self.tile_programming_state()
            self.logger.debug(f"tileProgrammingState: {states}")
            if any(state != TpmStatus.SYNCHRONISED.pretty_name() for state in states):
                if task_callback:
                    task_callback(
                        status=TaskStatus.REJECTED,
                        result=(
                            ResultCode.REJECTED,
                            "AcquireDataForCalibration failed. Tiles not synchronised.",
                        ),
                    )
                return

            def _check_aborted() -> bool:
                if task_abort_event and task_abort_event.is_set():
                    self.logger.info(
                        "ConfigureStationForCalibration task has been aborted"
                    )
                    if task_callback:
                        task_callback(
                            status=TaskStatus.ABORTED,
                            result=(ResultCode.ABORTED, "Task aborted"),
                        )
                    return True
                return False

            if task_callback:
                task_callback(status=TaskStatus.IN_PROGRESS)
            config_result_code, config_message = self.configure_station_for_calibration(
                nof_correlator_samples=nof_samples,
                nof_tiles=(16 if daq_mode.lower() == "xgpu" else self._number_of_tiles),
            )
            match config_result_code:
                case ResultCode.ABORTED:
                    if task_callback:
                        task_callback(
                            status=TaskStatus.ABORTED,
                            result=(ResultCode.ABORTED, config_message),
                        )
                    return
                case ResultCode.OK:
                    pass
                case _:
                    message = (
                        "AcquireDataForCalibration failed to configure station "
                        f"for calibration: {config_message}"
                    )
                    self.logger.error(message)
                    if task_callback:
                        task_callback(
                            status=TaskStatus.FAILED,
                            result=(ResultCode.FAILED, message),
                        )
                    return
            self._start_daq(
                "CORRELATOR_DATA"
                if daq_mode.lower() == "xgpu"
                else "TC_CORRELATOR_DATA"
            )
            if start_time is None:
                self.logger.info(
                    "No start_time defined. Defaulting to 2 seconds in the future."
                )
                start_time = (
                    datetime.now(timezone.utc) + timedelta(seconds=2)
                ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            # Send data from tpms
            send_result_codes, send_messages = self.send_data_samples(
                json.dumps(
                    {
                        "start_time": start_time,
                        "data_type": "channel",
                        "first_channel": first_channel,
                        "last_channel": last_channel,
                        "n_samples": nof_samples,
                    }
                )
            )
            if send_result_codes[0] != ResultCode.OK:
                message = (
                    "AcquireDataForCalibration failed to send data samples: "
                    f"{send_messages[0]}"
                )
                self.logger.error(message)
                if task_callback:
                    task_callback(
                        status=TaskStatus.FAILED,
                        result=(ResultCode.FAILED, message),
                    )
                return
            transmission_started = True
            self.logger.debug(
                f"Channel spigot sent for {first_channel=}, {last_channel=}"
            )
            dropped_channels = list(range(first_channel, last_channel + 1))
            self.logger.debug("Waiting for data to be received...")
            success = True
            while True:
                if _check_aborted():
                    return
                try:
                    filename = self.calibration_data_received_queue.get(
                        timeout=10
                    ).split("correlation_burst_")[1]
                except Empty:
                    self.logger.error("Failed to receive data in 10 seconds.")
                    if len(dropped_channels) == last_channel - first_channel + 1:
                        success = False
                    break
                channel = int(filename.split("_")[0])
                if channel in dropped_channels:
                    dropped_channels.remove(channel)
                else:
                    # DAQ can emit the same event more than once, and a stale
                    # event can name a channel outside the requested range.
                    # Either way the channel is not dropped, so just note it.
                    self.logger.warning(
                        f"Received unexpected data for channel {channel}. "
                        "It is a duplicate, or outside the requested range of "
                        f"{first_channel} to {last_channel}."
                    )
                if channel == last_channel:
                    self.logger.info(
                        f"Got data for {channel}, this is the last channel expected."
                    )
                    break
                self.logger.debug(
                    f"Got data for {channel}, waiting "
                    f"for {last_channel}, {last_channel - channel} more."
                )
            self.logger.info("Data acquisition finished; tearing down.")
        finally:
            # Always stop producers then consumers, on every exit path, so a
            # failed run cannot leave data flowing into the next one.
            if transmission_started:
                try:
                    self.stop_data_transmission()
                except Exception:  # pylint: disable=broad-except
                    self.logger.exception("Failed to stop TPM transmission on teardown")
            self.acquiring_data_for_calibration.clear()
            self.calibration_data_received_queue = UniqueQueue(logger=self.logger)
            # Only stop a DAQ this run actually selected. If we bailed out
            # before configure_station_for_calibration ran, no DAQ is pinned
            # and there's nothing of ours to stop (and guessing could stop a
            # DAQ that is in use for something else).
            if self._active_calibration_daq_trl:
                try:
                    self._stop_daq()
                except Exception:  # pylint: disable=broad-except
                    self.logger.exception("Failed to stop DAQ on teardown")
            self._active_calibration_daq_trl = ""

        if task_callback:
            if success:
                task_callback(
                    status=TaskStatus.COMPLETED,
                    result=(
                        ResultCode.OK,
                        {"dropped_channels": dropped_channels},
                    ),
                )
            else:
                task_callback(
                    status=TaskStatus.FAILED,
                    result=(
                        ResultCode.FAILED,
                        "No channels processed, maybe no data reached DAQ?",
                    ),
                )

    @check_communicating
    def configure_station_for_calibration(
        self: SpsStationComponentManager,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
        **daq_config: Any,
    ) -> tuple[ResultCode, str]:
        """
        Configure station for calibration.

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Check for abort, defaults to None
        :param daq_config: any extra config to configure DAQ with

        :return: A tuple containing the result code and a human-readable
            status message.
        """
        calibration_daq_proxy, calibration_daq_trl = self._get_calibration_daq()
        assert calibration_daq_proxy is not None
        self._active_calibration_daq_trl = calibration_daq_trl
        if task_callback:
            task_callback(status=TaskStatus.IN_PROGRESS)

        def _check_aborted() -> bool:
            if task_abort_event and task_abort_event.is_set():
                self.logger.info("ConfigureStationForCalibration task has been aborted")
                if task_callback:
                    task_callback(
                        status=TaskStatus.ABORTED,
                        result=(ResultCode.ABORTED, "Task aborted"),
                    )
                return True
            return False

        def _fail(message: str) -> tuple[ResultCode, str]:
            self.logger.error(message)
            if task_callback:
                task_callback(
                    status=TaskStatus.FAILED,
                    result=(ResultCode.FAILED, message),
                )
            return ResultCode.FAILED, message

        base_config = {
            "nof_tiles": 16,  # always 16 for correlation mode.
            "directory": "correlator_data",  # Appended to ADR-55 path.
            "nof_correlator_samples": 1835008,
            "description": "Data from AcquireDataForCalibration",
        }
        base_config.update(daq_config)

        try:
            self._stop_daq()
        except ValueError as stop_error:
            return _fail(
                "Failed to stop DAQ before configuring for calibration: "
                f"{stop_error}"
            )
        if _check_aborted():
            return ResultCode.ABORTED, "Task aborted"

        configure_command = MccsCommandProxy(
            calibration_daq_trl, "Configure", self.logger
        )
        result_code, message = configure_command(json.dumps(base_config), is_lrc=False)
        if result_code != ResultCode.OK:
            return _fail(f"Failed to configure DAQ for calibration: {message}")
        if _check_aborted():
            return ResultCode.ABORTED, "Task aborted"

        [download_result_code], [download_message] = self.set_lmc_download(
            mode="10g",
            payload_length=8192,  # Default for using 10g
            dst_ip=calibration_daq_proxy.receiverIP,
            data_type="channelised",
            dst_port=calibration_daq_proxy.receiverPorts[0],
        )
        if download_result_code != ResultCode.OK:
            return _fail(
                f"Failed to set LMC download for calibration: {download_message}"
            )

        message = "Station configured for calibration."
        if task_callback:
            task_callback(
                status=TaskStatus.COMPLETED,
                result=(ResultCode.OK, message),
            )
        return ResultCode.OK, message

    @property
    def csp_spead_format(self: SpsStationComponentManager) -> str:
        """
        Get CSP SPEAD format.

        CSP format is: AAVS for the format used in AAVS2-AAVS3 system,
        using a reference Unix time specified in the header.
        SKA for the format defined in SPS-CBF ICD, based on TAI2000 epoch.

        :return: CSP Spead format. AAVS or SKA
        """
        return self._csp_spead_format

    @csp_spead_format.setter  # type: ignore[no-redef]
    def csp_spead_format(self: SpsStationComponentManager, spead_format: str) -> None:
        """
        Set CSP SPEAD format.

        CSP format is: AAVS for the format used in AAVS2-AAVS3 system,
        using a reference Unix time specified in the header.
        SKA for the format defined in SPS-CBF ICD, based on TAI2000 epoch.

        :param spead_format: format used in CBF SPEAD header: "AAVS" or "SKA"
        """
        if spead_format in ["AAVS", "SKA"]:
            self._csp_spead_format = spead_format
        else:
            self.logger.error("Invalid SPEAD format: should be AAVS or SKA")
            return
        raise_for_group_failures(
            "write cspSpeadFormat",
            group_write_attribute(self._tile_group, "cspSpeadFormat", spead_format),
        )

    @property
    def wren_health_check_fail_on_timeout(self) -> bool:
        """
        Get whether WREN health checking is enabled during initialisation.

        :returns: True if WREN health checking is enabled, False otherwise.

        """
        return self._wren_health_check_fail_on_timeout

    @wren_health_check_fail_on_timeout.setter  # type: ignore[no-redef]
    def wren_health_check_fail_on_timeout(self, enabled: bool) -> None:
        """
        Set whether WREN health checking is enabled during initialisation.

        :param enabled: True to enable WREN health checking, False to disable.

        """
        self._wren_health_check_fail_on_timeout = enabled

    @property
    def wren_health_check_timeout(self) -> float:
        """
        Get the timeout for WREN health checking during initialisation.

        :returns: The timeout in seconds for WREN health checking.

        """
        return self._wren_health_check_timeout

    @wren_health_check_timeout.setter  # type: ignore[no-redef]
    def wren_health_check_timeout(self, timeout: float) -> None:
        """
        Set the timeout for WREN health checking during initialisation.

        :param timeout: The timeout in seconds for WREN health checking.

        """
        self._wren_health_check_timeout = timeout

    @check_communicating
    def set_channeliser_rounding(
        self: SpsStationComponentManager,
        channeliser_rounding: np.ndarray | list[int],
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Set the channeliserRounding in all Tiles.

        :param channeliser_rounding: the number of LS bits dropped in
            each channeliser frequency channel.
        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Check for abort, defaults to None
        """
        if task_callback:
            task_callback(status=TaskStatus.IN_PROGRESS)

        self._channeliser_rounding = list(channeliser_rounding)

        self.logger.debug("Writing channeliserRounding to all tiles")
        replies = group_write_attribute(
            self._tile_group, "channeliserRounding", channeliser_rounding
        )

        if any(reply.has_failed() for reply in replies):
            result_code = ResultCode.FAILED
            message = "Failed to set channeliserRounding for 1 or more Tiles."
        else:
            result_code = ResultCode.OK
            message = "channeliserRounding loaded into all Tiles successfully."

        if task_callback:
            task_callback(
                status=TaskStatus.COMPLETED,
                result=(result_code, message),
            )

    @check_communicating
    def trigger_adc_equalisation(
        self: SpsStationComponentManager,
        target_adc: float = 17.0,
        bias: float = 0.0,
        task_callback: Optional[Callable] = None,
        task_abort_event: Optional[threading.Event] = None,
    ) -> None:
        """
        Equalise adc using slow command.

        :param task_callback: Update task state, defaults to None
        :param task_abort_event: Check for abort, defaults to None
        :param target_adc: adc value in ADU units. Defaults to 17.
        :param bias: user specifed bias in dB added to the antenna preadu levels.
                Defaults to 0.
        """
        if task_callback:
            task_callback(status=TaskStatus.IN_PROGRESS)

        tpms = self._tile_proxies.values()
        num_samples = 20

        adc_data = np.empty([num_samples, 32 * len(tpms)])
        for i in range(num_samples):
            time.sleep(1)
            adc_data[i] = self.adc_power()

        # calculate difference in dB between current and target values
        adc_medians = np.median(adc_data, axis=0)

        zero_list = np.where(adc_medians == 0)[0]
        # this should not happen in production as adc values are always >0
        # however, in the unlikely event it does happen we should make the
        # error clear.
        if zero_list.size > 0:
            err_msg = (
                "Adc median values contain one or more 0 value(s) at the "
                f"following location(s): {zero_list}"
            )
            self.logger.error(err_msg)
            if task_callback:
                task_callback(
                    status=TaskStatus.FAILED,
                    result=(ResultCode.FAILED, err_msg),
                )
                return

        # adc deltas
        # The maximum attenuation is 127/4=31.75 dB
        # 10^(-31.75/10) = 0.000668
        # any target_adc < 0.000668 will be larger than the limit set.
        # We allow a 32 dB bias range -> reduce to 4.2*10^(-7) from:
        # 10^(-3.175-3.2) = 10^(-6.375)
        adc_deltas = 20 * np.log10(adc_medians / max(target_adc, 4.2e-7))

        # calculate ideal attenuation
        preadu_levels = np.concatenate([t.preadu_levels() for t in tpms])
        desired_levels = preadu_levels + adc_deltas + bias * np.ones(32 * len(tpms))

        # quantise and clip to valid range
        sanitised_levels = (desired_levels * 4).round().clip(0, 127) / 4

        # apply new preADU levels to the station
        self.preadu_levels = sanitised_levels

        if task_callback:
            task_callback(
                status=TaskStatus.COMPLETED,
                result=(ResultCode.OK, "ADC equalisation complete."),
            )

    def start_adcs(
        self: SpsStationComponentManager,
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Start ADCs on all tiles.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        return self._execute_async_on_tiles("StartADCs")

    def stop_adcs(
        self: SpsStationComponentManager,
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Stop ADCs on all tiles.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        return self._execute_async_on_tiles("StopADCs")

    def describe_test(self, test_name: str) -> str:
        """
        Return the doc string of a given self-check test.

        :param test_name: name of the test.

        :returns: the doc string of a given self-check test.
        """
        docs = self.self_check_manager._tpm_tests[test_name].__doc__
        if docs is None:
            return f"{test_name} appears to have no description."
        return docs

    # pylint: disable=broad-exception-caught
    def _execute_async_on_tiles(
        self: SpsStationComponentManager,
        command_name: str,
        command_args: Optional[Any] = None,
    ) -> tuple[list[ResultCode], list[Optional[str]]]:
        """
        Execute a given command on all tile proxies, in parallel.

        This is for commands which return a DevVarLongStringArrayType.

        Whether a given tile is ready for this command is enforced by
        MccsTile's own ``fisallowed`` checks: a tile that rejects the
        command raises a ``tango.DevFailed``, which is caught below and
        reported as a per-tile ``ResultCode.FAILED``.

        :param command_name: command to execute.
        :param command_args: args to execute commands with.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        self.logger.debug(f"calling {command_name} with {command_args=}")
        command_args = [command_args] if command_args is not None else []

        connected_proxies = [
            dev._proxy for dev in self._tile_proxies.values() if dev._proxy is not None
        ]

        if not connected_proxies:
            msg = (
                f"{command_name} wouldn't be called on any MccsTiles."
                " Check MccsTile adminMode."
            )
            self.logger.error(msg)
            return [ResultCode.REJECTED], [msg]

        if not self.excecute_async:
            self.logger.debug(f"Calling {command_name} synchronously.")

            # Ideally we wouldn't handle the exceptions, and let them hit the
            # user. However we need to do more work in MccsTile before that.
            # I'd like to get to a situation where MccsTile returns
            # ResultCode.FAILED if we're OK with the failure (e.g failed to
            # acquire lock), but raises an exception to us if something
            # really janky happened, which should be sent straight to the
            # user.
            def _run_while_handling_errors(
                proxy: MccsDeviceProxy,
            ) -> tuple[list[ResultCode], list[Optional[str]]]:
                try:
                    return proxy.command_inout(
                        command_name,
                        *command_args,
                    )
                except Exception as e:
                    self.logger.error(
                        f"Error running {command_name} on {proxy.dev_name()}: {e}"
                    )
                    return [ResultCode.FAILED], [
                        f"Command raised {str(type(e))}, check logs."
                    ]

            results = [_run_while_handling_errors(proxy) for proxy in connected_proxies]
            dev_names = [proxy.dev_name() for proxy in connected_proxies]
        else:
            arg = command_args[0] if command_args else None
            replies = group_command(self._tile_group, command_name, arg)
            results = []
            dev_names = []
            for reply in replies:
                dev_names.append(reply.dev_name())
                if reply.has_failed():
                    results.append(
                        (
                            [ResultCode.FAILED],
                            [f"Command raised {reply.get_err_stack()}, check logs."],
                        )
                    )
                else:
                    results.append(reply.get_data())

        labelled = [f"{name}: {result}" for name, result in zip(dev_names, results)]
        self.logger.debug(f"Tiles response from {command_name}: {'; '.join(labelled)}")
        failures = [
            f"{name}: {result}"
            for name, result in zip(dev_names, results)
            if result[0][0] != ResultCode.OK
        ]
        if not failures:
            return [ResultCode.OK], [f"{command_name} finished OK."]
        return [ResultCode.FAILED], [
            f"{command_name} didn't finish OK on {len(failures)} of "
            f"{len(results)} tiles. Failures: {'; '.join(failures)}"
        ]
