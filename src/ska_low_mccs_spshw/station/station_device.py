# pylint: disable=too-many-lines, too-many-public-methods
#
#  -*- coding: utf-8 -*
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""This module implements the MCCS station device."""

from __future__ import annotations

import importlib
import ipaddress
import itertools
import json
import sys
import threading
import time
from datetime import datetime, timezone
from functools import wraps
from typing import Any, Callable, Final, Iterator, Optional, Sequence, cast

import numpy as np
import ska_tango_base as stb
import tango
from jsonschema import validate
from numpy import ndarray
from ska_control_model import (
    AdminMode,
    CommunicationStatus,
    HealthState,
    PowerState,
    ResultCode,
)
from ska_control_model.health_rollup import HealthRollup, HealthSummary, health_report
from ska_low_mccs_common import MccsBaseDevice
from ska_tango_base.faults import CmdNotAllowedError
from ska_tango_base.long_running_commands import LRCReqType
from ska_tango_base.obs import SKAObsDevice
from ska_tango_base.software_bus import Signal, listen_to_signal
from tango import AttrQuality
from tango.server import attribute, command, device_property

from .station_component_manager import SpsStationComponentManager
from .station_health_details import HealthDetailText
from .station_health_model import SpsStationHealthModel
from .station_obs_state_model import SpsStationObsStateModel

DevVarLongStringArrayType = tuple[list[ResultCode], list[Optional[str]]]

__all__ = ["SpsStation", "main"]


# The station's own health sources, with what to check when one has not
# reported since the station came online. The other sources are tiles,
# subracks and WREN.
_AWAITING_HEALTH_REMEDIES = {
    "self": HealthDetailText.AWAITING_PPS_REMEDY,
    "tile_programming_state": HealthDetailText.AWAITING_TILE_PROGRAMMING_STATE_REMEDY,
    "beamformer_daisy_chain": HealthDetailText.AWAITING_DAISY_CHAIN_REMEDY,
    "tile_data_routing": HealthDetailText.AWAITING_TILE_DATA_ROUTING_REMEDY,
    "beamformer_flagged_count": HealthDetailText.AWAITING_FLAGGED_COUNT_REMEDY,
}


def _sources_not_ok(summary: HealthSummary) -> Iterator[tuple[str, HealthState]]:
    """
    Yield each source in a health summary that is not OK, with its health.

    Subordinate rollups are walked, so only sources themselves (the
    station's own sources and device TRLs) are yielded, not rollup names.

    :param summary: the health summary to walk.
    :yield: each source that is not OK, and its health.
    """
    for source, health in summary.items():
        if isinstance(health, dict):
            yield from _sources_not_ok(health)
        elif health != HealthState.OK:
            yield source, health


def _detailed_health_report(
    summary: HealthSummary, details: dict[str, dict[str, str]]
) -> dict[str, Any]:
    """
    Reduce a health summary to a report of the sources that are not OK.

    The report is ska-control-model's ``health_report``, unchanged, so that
    tools that already read rolled-up health reports still work. To it is
    added a "details" key, which maps each source that is not OK to the
    reason it is not OK and a remedy. It is flat: a device is given by its
    TRL, whichever rollup it is in. A source that gives no details has a
    generic reason, "<source> is <state>", and an empty remedy.

    :param summary: the health summary to reduce.
    :param details: the reason and remedy of each source that gives them.
    :return: a report of the sources that are not OK, with their details.
    """
    report: dict[str, Any] = dict(health_report(summary))
    sources_details = {
        source: {
            "reason": HealthDetailText.GENERIC_REASON.format(
                source=source, state=health.name
            ),
            "remedy": "",
            **details.get(source, {}),
        }
        for source, health in _sources_not_ok(summary)
    }
    if sources_details:
        report["details"] = sources_details
    return report


def _admin_mode_health_details(
    admin_mode: AdminMode,
    devices: Sequence[str],
    wren_trl: str,
    timestamp: float,
) -> dict[str, dict[str, str]]:
    """
    Return the health details of every source, for a new adminMode.

    While the station is not ONLINE or ENGINEERING, its health is not
    evaluated, so every source is given the offline reason. When it comes
    online, every source is given the awaiting reason, and what to check,
    until it reports.

    :param admin_mode: the station's new adminMode.
    :param devices: the TRLs of the tiles, subracks and WREN in the rollup.
    :param wren_trl: the TRL of WREN, whose remedy differs.
    :param timestamp: the time of the change, in seconds since the epoch.
    :return: the reason and remedy of each source.
    """
    if admin_mode not in (AdminMode.ONLINE, AdminMode.ENGINEERING):
        offline_details = {
            "reason": HealthDetailText.OFFLINE_REASON.format(
                admin_mode=admin_mode.name
            ),
            "remedy": HealthDetailText.OFFLINE_REMEDY.value,
        }
        return {
            source: dict(offline_details)
            for source in [*_AWAITING_HEALTH_REMEDIES, *devices]
        }
    since = datetime.fromtimestamp(timestamp, timezone.utc)
    reason = HealthDetailText.AWAITING_REASON.format(
        since=since.isoformat(timespec="seconds")
    )
    details = {
        source: {"reason": reason, "remedy": remedy.value}
        for source, remedy in _AWAITING_HEALTH_REMEDIES.items()
    }
    for device in devices:
        # WREN's health does not depend on its adminMode.
        remedy = (
            HealthDetailText.WREN_AWAITING_REMEDY
            if device == wren_trl
            else HealthDetailText.AWAITING_DEVICE_REMEDY
        )
        details[device] = {"reason": reason, "remedy": remedy.format(device=device)}
    return details


def _wren_health_details(
    wren_trl: str,
    health: HealthState,
    details: dict[str, str] | None,
) -> dict[str, str]:
    """
    Add WREN's generic reason and remedy to the details it gives.

    WREN gives at most a reason, from its healthInfo, so the station adds
    the remedy. The generic reason is used if WREN gives none.

    :param wren_trl: the TRL of WREN.
    :param health: WREN's health state.
    :param details: the details from WREN's healthInfo, or None.
    :return: the reason and the remedy.
    """
    generic_reason = (
        HealthDetailText.WREN_UNKNOWN_REASON
        if health == HealthState.UNKNOWN
        else HealthDetailText.WREN_REASON
    )
    return {
        "reason": generic_reason.format(device=wren_trl, state=health.name),
        "remedy": HealthDetailText.WREN_REMEDY.format(device=wren_trl),
        **(details or {}),
    }


def engineering_mode_required(func: Callable) -> Callable:
    """
    Return a decorator for engineering only commands.

    :param func: the command which is engineering mode only.

    :returns: decorator to check for engineering mode before running command.
    """

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> DevVarLongStringArrayType:
        device: MccsBaseDevice = args[0]
        if device._admin_mode != AdminMode.ENGINEERING:
            return (
                [ResultCode.REJECTED],
                [
                    f"Device in adminmode {device._admin_mode.name}, "
                    "this command requires engineering."
                ],
            )
        return func(*args, **kwargs)

    return wrapper


# pylint: disable=too-many-instance-attributes, too-many-ancestors
class SpsStation(MccsBaseDevice, SKAObsDevice):
    """An implementation of an  SPS Station Tango device for MCCS."""

    InitCommand = None  # type: ignore[assignment]

    DEFAULT_CSP_SRC_PORT: Final = 0xF0D0
    DEFAULT_CSP_DST_PORT: Final = 4660

    # -----------------
    # Device Properties
    # -----------------
    StationId = device_property(dtype=int, default_value=0)
    TileFQDNs = device_property(dtype=(str,), default_value=[])
    SubrackFQDNs = device_property(dtype=(str,), default_value=[])

    # IP address and mask of first interface in allocated block for science data,
    # using CIDR-style slash notation.
    # e.g. "10.130.0.1/25" means "address 10.130.0.1 on network 10.130.0.0/25"
    SdnFirstInterface = device_property(dtype=str)
    SdnGateway = device_property(dtype=str, default_value="")
    CspIngestIp = device_property(dtype=str, default_value="0.0.0.0")
    ChanneliserRounding = device_property(dtype=(int,), default_value=[])
    CspRounding = device_property(dtype=int, default_value=4)

    LMCDaqTRL = device_property(dtype=str, default_value="")
    BandpassDaqTRL = device_property(dtype=str, default_value="")
    CalibrationDaqTRL = device_property(dtype=str, default_value="")
    WRENTRL = device_property(dtype=str, default_value="")

    AntennaConfigURI = device_property(
        dtype=(str,),
        default_value=[],
    )
    StartBandpassesInInitialise = device_property(dtype=bool, default_value=True)
    BandpassIntegrationTime = device_property(dtype=float, default_value=5.0)

    # Feature flags for WREN device. When WRENHealthCheckFailOnTimeout is True,
    # the device will wait until WREN is ok during initialisation. If WREN
    # times-out then device will not initialise.
    WRENHealthCheckFailOnTimeout = device_property(dtype=bool, default_value=False)
    WRENHealthCheckTimeout = device_property(dtype=float, default_value=5 * 60)

    TileGroupTimeout = device_property(
        dtype=float,
        doc=(
            "Set the timeout [ms] for all devices in the tile group. "
            "Any method which takes longer than "
            "this time to execute will throw an exception."
        ),
        default_value=2400,  # [ms]
    )

    # Emitted whenever the health may have changed. Its value is unused.
    _health_report_outdated = Signal[None]()

    # JSON value containing the health pps delay thresholds
    HealthPPSDelayThresholds = device_property(
        dtype=str,
        mandatory=True,
        doc=(
            "The health PPS delay theshholds are provided as a JSON string where "
            "keys are `pps_delta_degraded` or `pps_delta_failed` and indicate the "
            "change in the PPS value that triggers degraded or failed health status."
        ),
    )

    # JSON value containing all the health rollup thresholds
    HealthRollupThresholds = device_property(
        dtype=str,
        mandatory=True,
        doc=(
            "The health rollup theshholds are provided as a JSON string where "
            "keys are the devices names and values are an array of "
            "three elements corresponding to the rollup levels."
        ),
    )

    # ---------------
    # Initialisation
    # ---------------
    def __init__(self, *args: Any, **kwargs: Any) -> None:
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

        self._health_report: str = ""
        # The reason and remedy of each source that is not OK, where the
        # source gives them: {source: {"reason": ..., "remedy": ...}}.
        self._health_details: dict[str, dict[str, str]] = {}
        self._health_details_lock = threading.Lock()
        self._health_summary: HealthSummary = {}
        self._health_timestamp: float
        # Need to dynamically define the health rollup members based on deployment.
        self._use_new_health_model: bool
        self._health_model: SpsStationHealthModel
        self._health_rollup: HealthRollup
        self._health_rollup_devices: list[str]
        self._health_rollup_thresholds: dict[str, tuple[int, int, int]]
        self._health_pps_delay_thresholds: dict[str, int]
        self.component_manager: SpsStationComponentManager
        self._obs_state_model: SpsStationObsStateModel
        self._adc_power: Optional[list[float]] = None
        self._data_received_result: tuple[str, str] = ("", "")
        self._beamformer_table: Optional[list[int]] = None
        self._beamformer_regions: Optional[list[int]] = None
        self._hw_pointing_delays: np.ndarray = np.full((48, 512), np.nan)
        # The time the delays are valid at, and whether every tile is on them.
        self._hw_pointing_delays_timestamp = time.time()

        # Keep this call at the end of __init__ so that everything setup above
        # doesn't need reinitialing in init_device.  Keep in mind that Tango calls
        # init_device from within the Device super class.
        super().__init__(*args, **kwargs)

        # This needs to be after the __init__ otherwise the correct values
        # won't be setup to allow signalling of changes.
        # NOTE: This is actually from the ska-tango-base::base::BaseInterface
        self._health_state = HealthState.UNKNOWN

    def init_device(self: SpsStation) -> None:
        """Initialise the device."""
        self._use_new_health_model = True

        # This needs to be called before any properties are used because the
        # Tango framework sets properties up in this method.
        super().init_device()

        self._is_calibrated = False
        self._build_state = sys.modules["ska_low_mccs_spshw"].__version_info__
        self._version_id = sys.modules["ska_low_mccs_spshw"].__version__
        device_name = f'{str(self.__class__).rsplit(".", maxsplit=1)[-1][0:-2]}'
        version = f"{device_name} Software Version: {self._version_id}"
        properties = (
            f"Initialised {device_name} device with properties:\n"
            f"\tStationId: {self.StationId}\n"
            f"\tTileFQDNs: {self.TileFQDNs}\n"
            f"\tLMCDaqTRL: {self.LMCDaqTRL}\n"
            f"\tBandpassDaqTRL: {self.BandpassDaqTRL}\n"
            f"\tCalibrationDaqTRL: {self.CalibrationDaqTRL}\n"
            f"\tWRENTRL: '{self.WRENTRL}'\n"
            f"\tWRENHealthCheckFailOnTimeout: {self.WRENHealthCheckFailOnTimeout}\n"
            f"\tWRENHealthCheckTimeout: {self.WRENHealthCheckTimeout}\n"
            f"\tSubrackFQDNs: {self.SubrackFQDNs}\n"
            f"\tSdnFirstInterface: {self.SdnFirstInterface}\n"
            f"\tSdnGateway: {self.SdnGateway}\n"
            f"\tCspIngestIp: {self.CspIngestIp}\n"
            f"\tChanneliserRounding: {self.ChanneliserRounding}\n"
            f"\tCspRounding: {self.CspRounding}\n"
            f"\tAntennaConfigURI: {self.AntennaConfigURI}\n"
            f"\tStartBandpassesInInitialise: {self.StartBandpassesInInitialise}\n"
            f"\tBandpassIntegrationTime: {self.BandpassIntegrationTime}\n"
            f"\tParentTRL: {self.ParentTRL}\n"
            f"\tHealthPPSDelayThresholds: {self.HealthPPSDelayThresholds}\n"
            f"\tHealthRollupThresholds: {self.HealthRollupThresholds}\n"
        )
        self.logger.info(
            "\n%s\n%s\n%s", str(self.GetVersionInfo()), version, properties
        )
        self.init_completed()

    def _init_state_model(self: SpsStation) -> None:
        super()._init_state_model()

        self._obs_state_model = SpsStationObsStateModel(
            self.logger, self._update_obs_state
        )
        self.set_change_event("healthReport", True, True)
        self.set_archive_event("healthReport", True, True)
        self._health_timestamp = time.time()

        try:
            pps_delay_thresholds = json.loads(self.HealthPPSDelayThresholds)
            validate(
                instance=pps_delay_thresholds, schema=self.PPSDelayThresholds_SCHEMA
            )

            self._health_pps_delay_thresholds = pps_delay_thresholds

            rollup_thresholds = json.loads(self.HealthRollupThresholds)
            validate(instance=rollup_thresholds, schema=self.RollupThresholds_SCHEMA)

            self._health_rollup_thresholds = {
                key: tuple(value) for key, value in rollup_thresholds.items()
            }

        except Exception as ee:  # pylint: disable=broad-exception-caught
            self.logger.error(f"Caught exception reading threshold properties:\n {ee}")
            tango.Except.throw_exception(
                "Property Parsing Failed",
                "Failed to parse a property",
                f"Exception: {ee}",
                tango.ErrSeverity.PANIC,
            )

        self._health_rollup, self._health_rollup_devices = self._setup_health_rollup()
        self._health_model = SpsStationHealthModel(
            self.SubrackFQDNs,
            self.TileFQDNs,
            self.WRENTRL if self.WRENTRL != " " else "",
            self._old_health_changed,
        )
        # Update thresholds so we don't have to define ppsDelta in two places.
        # This combines everything under the health params for the model/rules
        # TODO: This seems messy and should be refactored in the model/rules
        # TODO: This is also hacky since we're merging different types
        self._health_model.health_params = dict[str, Any](
            self._health_pps_delay_thresholds
            | self._health_rollup_thresholds
            | self._health_model.health_params
        )

        self._setup_change_and_archive_events()

        # pylint: disable=attribute-defined-outside-init
        self._x_bandpass_data: np.ndarray = np.zeros(shape=(256, 512), dtype=float)
        # pylint: disable=attribute-defined-outside-init
        self._y_bandpass_data: np.ndarray = np.zeros(shape=(256, 512), dtype=float)

    def _setup_change_and_archive_events(self: SpsStation) -> None:
        self.set_change_event("healthState", True, False)
        self.set_change_event("xPolBandpass", True, False)
        self.set_change_event("yPolBandpass", True, False)
        self.set_change_event("antennaInfo", True, False)
        self.set_change_event("ppsDelaySpread", True, False)
        self.set_change_event("tileProgrammingState", True, False)
        self.set_change_event("adcPower", True, False)
        self.set_change_event("dataReceivedResult", True, False)
        self.set_change_event("beamformerTable", True, False)
        self.set_change_event("beamformerRegions", True, False)
        self.set_change_event("beamformerDaisyChainValid", True, False)
        self.set_change_event("tileDataRoutingValid", True, False)
        self.set_change_event("finalTileBeamformerFlaggedCountOk", True, False)
        self.set_change_event("staticTimeDelays", True, False)
        self.set_change_event("preaduLevels", True, False)
        self.set_change_event("channeliserRounding", True, False)
        self.set_change_event("pllLockedSummary", True, False)
        self.set_change_event("ppsPresentSummary", True, False)
        self.set_change_event("isBeamformerRunning", True, False)
        self.set_change_event("pointingDelays", True, False)
        self.set_archive_event("xPolBandpass", False)
        self.set_archive_event("yPolBandpass", False)
        self.set_archive_event("antennaInfo", True, True)
        self.set_archive_event("tileProgrammingState", True, True)
        self.set_archive_event("adcPower", True, True)
        self.set_archive_event("dataReceivedResult", True, True)
        self.set_archive_event("ppsDelaySpread", True, True)
        self.set_archive_event("beamformerTable", True, True)
        self.set_archive_event("beamformerRegions", True, True)
        self.set_archive_event("beamformerDaisyChainValid", True, True)
        self.set_archive_event("tileDataRoutingValid", True, True)
        self.set_archive_event("finalTileBeamformerFlaggedCountOk", True, True)
        self.set_archive_event("staticTimeDelays", False)
        self.set_archive_event("preaduLevels", False)
        self.set_archive_event("channeliserRounding", False)
        self.set_archive_event("pllLockedSummary", False)
        self.set_archive_event("ppsPresentSummary", False)
        self.set_archive_event("isBeamformerRunning", False)
        self.set_archive_event("pointingDelays", True, True)

    def create_component_manager(
        self: SpsStation,
    ) -> SpsStationComponentManager:
        """
        Create and return a component manager for this device.

        :return: a component manager for this device.
        """
        # A single group over all tiles,
        # Constructed using device_properties.
        # As it stands a builder pattern seemed overkill for this.
        # We are constructing here since this hook is commonly overriden for
        # injection in tests.
        tile_group = tango.Group(f"station-{self.StationId}-tiles")

        for tile_fqdn in self.TileFQDNs:
            tile_group.add(tile_fqdn)

        tile_group.set_timeout_millis(  # pylint: disable=no-member
            self.TileGroupTimeout
        )

        return SpsStationComponentManager(
            self.StationId,
            self.SubrackFQDNs,
            self.TileFQDNs,
            # It appears the test context inputs a space into empty strings.
            self.LMCDaqTRL if self.LMCDaqTRL != " " else "",
            self.BandpassDaqTRL if self.BandpassDaqTRL != " " else "",
            self.CalibrationDaqTRL if self.CalibrationDaqTRL != " " else "",
            self.WRENTRL if self.WRENTRL != " " else "",
            ipaddress.IPv4Interface(self.SdnFirstInterface),
            ipaddress.IPv4Address(self.SdnGateway) if self.SdnGateway else None,
            ipaddress.IPv4Address(self.CspIngestIp) if self.CspIngestIp else None,
            self.ChanneliserRounding,
            self.CspRounding,
            self.AntennaConfigURI,
            self.StartBandpassesInInitialise,
            self.BandpassIntegrationTime,
            self.WRENHealthCheckFailOnTimeout,
            self.WRENHealthCheckTimeout,
            self.logger,
            self._communication_state_changed,
            self._component_state_changed,
            self._health_model.tile_health_changed,
            self._health_model.subrack_health_changed,
            self._health_model.wren_health_changed,
            tile_group,
            event_serialiser=self._event_serialiser,
        )

    ReInitialise_SCHEMA: Final = json.loads(
        importlib.resources.read_text(
            "ska_low_mccs_spshw.schemas.station",
            "SpsStation_Initialise.json",
        )
    )

    AcquireDataForCalibration_SCHEMA: Final = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": {
            "first_channel": {"type": "integer", "minimum": 1, "maximum": 512},
            "last_channel": {"type": "integer", "minimum": 1, "maximum": 512},
            "start_time": {"type": "string"},
            "nof_samples": {"type": "integer"},
            "daq_mode": {"type": "string", "enum": ["xGPU", "TCC"]},
        },
        "required": ["first_channel", "last_channel"],
    }

    TriggerAdcEqualisation_SCHEMA: Final = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": {
            "target_adc": {"type": "number", "minimum": 0},
            "bias": {"type": "number", "minimum": -32, "maximum": 32},
        },
        "required": [],
    }

    RunTest_SCHEMA: Final = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": {
            "test_name": {"type": "string"},
            "count": {"type": "integer"},
        },
        "required": ["test_name"],
    }

    StartBeamformer_SCHEMA: Final = json.loads(
        importlib.resources.read_text(
            "ska_low_mccs_spshw.schemas.station",
            "SpsStation_StartBeamformer.json",
        )
    )

    StopBeamformerForChannels_SCHEMA: Final = json.loads(
        importlib.resources.read_text(
            "ska_low_mccs_spshw.schemas.station",
            "SpsStation_StopBeamformerForChannels.json",
        )
    )

    BeamformerRunningForChannels_SCHEMA: Final = json.loads(
        importlib.resources.read_text(
            "ska_low_mccs_spshw.schemas.station",
            "SpsStation_BeamformerRunningForChannels.json",
        )
    )

    LoadScanId_SCHEMA: Final = json.loads(
        importlib.resources.read_text(
            "ska_low_mccs_spshw.schemas.station",
            "SpsStation_LoadScanId.json",
        )
    )

    PPSDelayThresholds_SCHEMA: Final = json.loads(
        importlib.resources.read_text(
            "ska_low_mccs_spshw.schemas.station",
            "SpsStation_PPSDelayThresholds.json",
        )
    )

    RollupThresholds_SCHEMA: Final = json.loads(
        importlib.resources.read_text(
            "ska_low_mccs_spshw.schemas.station",
            "SpsStation_RollupThresholds.json",
        )
    )

    def _setup_health_rollup(
        self: SpsStation,
    ) -> tuple[HealthRollup, list[str]]:
        #   Rollup is based on three configurable thresholds:
        # * the number of FAILED (or UNKNOWN) sources that cause health
        #   to roll up to overall FAILED;
        # * the number of FAILED (or UNKNOWN) sources that cause health
        #   to roll up to overall DEGRADED;
        # * the number of DEGRADED sources that cause health to roll up to
        #   overall DEGRADED.

        # Here the "self" entry represets SpsStation specific health changes
        # such as ppsSpread.
        rollup_members = [
            "self",
            "tile_programming_state",
            "beamformer_daisy_chain",
            "tile_data_routing",
            "beamformer_flagged_count",
        ]
        # TODO: Make these thresholds fully dynamic based on deployment.
        thresholds = {
            "self": (1, 1, 1),
            "tile_programming_state": (1, 1, 1),
            "beamformer_daisy_chain": (1, 1, 1),
            "tile_data_routing": (1, 1, 1),
            "beamformer_flagged_count": (1, 1, 1),
        }
        if len(self.SubrackFQDNs) > 0:
            rollup_members.append("subracks")
            thresholds["subracks"] = self._health_rollup_thresholds["subracks"]
        if len(self.TileFQDNs) > 0:
            rollup_members.append("tiles")
            thresholds["tiles"] = self._health_rollup_thresholds["tiles"]

        # Add WREN device to rollup members. For reasons that are unclear to
        # me, but which seems to affect other device properties too, if the
        # WRENTRL is set to "" during testing it will be exposed here as " ",
        # so let's strip the trl of surrounding white space
        if self.WRENTRL not in ["", " "]:
            rollup_members.append("wren")
            thresholds["wren"] = self._health_rollup_thresholds["wren"]

        health_rollup = HealthRollup(
            rollup_members,
            thresholds["self"],
            self._health_changed,
            self._health_summary_changed,
        )

        health_rollup_devices = []

        if "subracks" in rollup_members:
            # Subrack Default Thresholds: 1 failed = failed, 1 failed = deg, 1 deg = deg
            health_rollup.define("subracks", self.SubrackFQDNs, thresholds["subracks"])
            health_rollup_devices.extend(self.SubrackFQDNs)
        if "tiles" in rollup_members:
            # Tile Default Thresholds: 1 failed = failed, 1 failed = deg, 2 deg = deg
            health_rollup.define("tiles", self.TileFQDNs, thresholds["tiles"])
            health_rollup_devices.extend(self.TileFQDNs)
        if "wren" in rollup_members:
            health_rollup.define("wren", [self.WRENTRL], thresholds["wren"])
            health_rollup_devices.extend([self.WRENTRL])

        health_rollup.define(
            "tile_programming_state",
            ["tile_programming_state"],
            thresholds["tile_programming_state"],
        )
        health_rollup.define(
            "beamformer_daisy_chain",
            ["beamformer_daisy_chain"],
            thresholds["beamformer_daisy_chain"],
        )
        health_rollup.define(
            "tile_data_routing",
            ["tile_data_routing"],
            thresholds["tile_data_routing"],
        )
        health_rollup.define(
            "beamformer_flagged_count",
            ["beamformer_flagged_count"],
            thresholds["beamformer_flagged_count"],
        )

        return health_rollup, health_rollup_devices

    def _redefine_health_rollup(self: SpsStation) -> None:
        """
        Redefine the health rollup members and thresholds.

        Redefines the health rollup following a change in subdevice thresholds.
        This pulls the old/current healths from the health summary, instantiates
        a new health_rollup instance and restores those healthstates.
        """

        def _flatten_dict(d: dict[str, Any]) -> dict[str, Any]:
            """
            Return a flattened dictionary given nested dicts.

            Returns a flattened dictionary containing the key-value pairs
            of the nested dictionaries. Where a key-value pair is itself
            a dictionary this will also be flattened and the parent key
            omitted.

            :param d: the nested dictionary to flatten
            :return: flattened dictionary.
            """

            def _flatten(d: dict[str, Any]) -> dict[str, Any]:
                items: list[Any] = []
                for k, v in d.items():
                    if isinstance(v, dict):
                        items.extend(_flatten(v).items())
                    else:
                        items.append((k, v))
                return dict(items)

            return _flatten(d)

        # Pull out the old healthstates.
        old_subdevice_healths = _flatten_dict(self._health_summary)
        self._health_timestamp = time.time()
        old_online = self._health_rollup.online
        self._health_rollup, self._health_rollup_devices = self._setup_health_rollup()
        self._health_rollup.online = old_online
        # Restore old healthstates, and their details.
        for subdevice, health in old_subdevice_healths.items():
            self._rollup_health_changed(
                subdevice,
                cast(HealthState, health),
                self._health_details.get(subdevice),
            )

    def _rollup_health_changed(
        self: SpsStation,
        source: str,
        health: HealthState,
        details: dict[str, str] | None = None,
    ) -> None:
        """
        Report a change in the health of a source to the health rollup.

        The timestamp is taken before the rollup is updated, because the
        rollup calls the healthState and healthReport callbacks
        synchronously, and both of them read this timestamp.

        :param source: name of the source whose health changed.
        :param health: the new health state of the source.
        :param details: why the source is not OK ("reason") and what to
            do about it ("remedy"), or None if the source does not give
            them.
        """
        self._health_timestamp = time.time()
        if self._health_rollup.online:
            # Like the rollup, ignore updates while offline.
            self._update_health_details(source, health, details)
        self._health_rollup.health_changed(source, health)
        # In case only the details changed, and the rollup pushed nothing.
        self._push_health_report()

    def _sub_device_health_changed(
        self: SpsStation,
        device_name: str,
        health: HealthState,
        details: dict[str, str] | None,
    ) -> None:
        """
        Report a change in the health of a sub-device to the health rollup.

        :param device_name: the TRL of the sub-device.
        :param health: the new health state of the sub-device.
        :param details: the reason and remedy that the component manager
            gives for the sub-device, or None if it gives none.
        """
        if device_name not in self._health_rollup_devices:
            self.logger.warning(f"{device_name} is not in health rollup")
            return
        if device_name == self.WRENTRL:
            details = _wren_health_details(device_name, health, details)
        self._rollup_health_changed(device_name, health, details)

    def _update_health_details(
        self: SpsStation,
        source: str,
        health: HealthState,
        details: dict[str, str] | None,
    ) -> None:
        """
        Record the details of a source's health.

        A source that is OK, or that gives no details, is removed, so that
        details never outlive the health they explain.

        :param source: name of the source whose health changed.
        :param health: the new health state of the source.
        :param details: why the source is not OK ("reason") and what to
            do about it ("remedy"), or None if the source does not give
            them.
        """
        new_details = None if health == HealthState.OK else details
        with self._health_details_lock:
            if self._health_details.get(source) == new_details:
                return
            health_details = dict(self._health_details)
            if new_details is None:
                del health_details[source]
            else:
                health_details[source] = new_details
            self._health_details = health_details

    def _push_health_report(self: SpsStation) -> None:
        """
        Have healthReport rebuilt, and pushed if it changed.

        This only emits a signal: it does not wait for the report to be
        built or pushed, so it can be called from any thread, holding any
        lock or the Tango device monitor. The report is rebuilt on the
        signal bus thread, by ``_rebuild_health_report``.
        """
        self._health_report_outdated = None

    @listen_to_signal(_health_report_outdated)
    def _rebuild_health_report(self: SpsStation, _: None) -> None:
        """
        Rebuild healthReport, and push it if it changed.

        This runs only on the signal bus thread

        The events carry the timestamp of the latest health change, as
        the healthState event does. Nothing is pushed until the rollup has
        given a summary: an empty summary would report every source as OK.

        A push fails if a command holds the Tango device monitor for longer
        than the monitor timeout. The signal bus logs the error, and the
        next change of healthReport is pushed as usual.

        :param _: the emitted value, which is unused.
        """
        if not self._health_summary:
            return
        report = json.dumps(
            _detailed_health_report(self._health_summary, self._health_details)
        )
        if report == self._health_report:
            return
        self._health_report = report
        if self._use_new_health_model:
            self.push_change_event(
                "healthReport",
                report,
                self._health_timestamp,
                AttrQuality.ATTR_VALID,
            )
            self.push_archive_event(
                "healthReport",
                report,
                self._health_timestamp,
                AttrQuality.ATTR_VALID,
            )

    # ----------
    # Callbacks
    # ----------
    def _communication_state_changed(
        self: SpsStation,
        communication_state: CommunicationStatus,
    ) -> None:
        """
        Handle change in communications status between component manager and component.

        This is a callback hook, called by the component manager when
        the communications status changes. It is implemented here to
        drive the op_state.

        :param communication_state: the status of communications
            between the component manager and its component.
        """
        super()._communication_state_changed(communication_state)
        self._health_model.update_state(
            communicating=(communication_state == CommunicationStatus.ESTABLISHED)
        )

    def _update_admin_mode(self: SpsStation, admin_mode: AdminMode) -> None:
        super()._update_admin_mode(admin_mode)
        self._health_timestamp = time.time()
        online = admin_mode in [AdminMode.ENGINEERING, AdminMode.ONLINE]
        # Hold the lock while switching the rollup, so that no source update
        # can change the details in between.
        with self._health_details_lock:
            # Offline, every source goes to UNKNOWN, with the offline
            # reason. Coming online, every source gets the awaiting reason
            # until it reports. Moving between ONLINE and ENGINEERING keeps
            # the details the sources already gave.
            if not online or not self._health_rollup.online:
                self._health_details = _admin_mode_health_details(
                    admin_mode,
                    self._health_rollup_devices,
                    self.WRENTRL,
                    self._health_timestamp,
                )
            self._health_rollup.online = online
        self._push_health_report()

    # TODO: Upstream this interface change to SKABaseDevice
    # pylint: disable-next=arguments-differ, too-many-branches, too-many-statements, too-many-locals # noqa
    def _component_state_changed(  # type: ignore[override] # noqa: C901
        self: SpsStation,
        *,
        fault: Optional[bool] = None,
        power: Optional[PowerState] = None,
        health: HealthState | int | None = None,
        **state_change: Any,
    ) -> None:
        """
        Handle change in the state of the component.

        This is a callback hook, called by the component manager when
        the state of the component changes.

        :param fault: whether the component is in fault or not
        :param power: the power state of the component
        :param health: the health state of a subordinate component.
        :param state_change: other state updates
        """
        bandpass_data_shape = (256, 512)

        # Helper function to *expand* a numpy array to a shape and pad with zeros.
        def to_shape(a: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
            y_, x_ = shape
            y, x = a.shape
            y_pad = y_ - y
            x_pad = x_ - x
            return np.pad(
                a,
                (
                    (y_pad // 2, y_pad // 2 + y_pad % 2),
                    (x_pad // 2, x_pad // 2 + x_pad % 2),
                ),
                mode="constant",
            )

        device_name = state_change.get("device_name")
        if device_name is not None:
            device_name = state_change["device_name"]
            health = None if health is None else HealthState(health)
            self.logger.debug(
                f"{device_name} changed state to "
                f"power = {power}, "
                f"fault = {fault}, "
                f"health = {None if health is None else health.name} "
            )
            if health is not None:
                self._sub_device_health_changed(
                    device_name, health, state_change.get("health_details")
                )
        else:
            if power is not None:
                self._health_model.update_state(fault=fault, power=power)
            else:
                self._health_model.update_state(fault=fault)
            super()._component_state_changed(fault=fault, power=power)

        if state_change.get("is_configured") is not None:
            is_configured = cast(bool, state_change.get("is_configured"))
            self._obs_state_model.is_configured_changed(is_configured)

        if state_change.get("adc_power") is not None:
            self._adc_power = state_change.get("adc_power")
            self.push_change_event("adcPower", self._adc_power)
            self.push_archive_event("adcPower", self._adc_power)

        if state_change.get("dataReceivedResult") is not None:
            self._data_received_result = state_change.get("dataReceivedResult", "")
            self.push_change_event("dataReceivedResult", self._data_received_result)
            self.push_archive_event("dataReceivedResult", self._data_received_result)

        if state_change.get("beamformerTable") is not None:
            self._beamformer_table = state_change.get("beamformerTable")
            self.push_change_event("beamformerTable", self._beamformer_table)
            self.push_archive_event("beamformerTable", self._beamformer_table)

        if state_change.get("beamformerRegions") is not None:
            self._beamformer_regions = state_change.get("beamformerRegions")
            self.push_change_event("beamformerRegions", self._beamformer_regions)
            self.push_archive_event("beamformerRegions", self._beamformer_regions)

        x_bandpass_data = state_change.get("xPolBandpass")
        if x_bandpass_data is not None:
            if isinstance(x_bandpass_data, np.ndarray):
                x_pol_bandpass_ordered: np.ndarray = np.zeros(
                    shape=bandpass_data_shape, dtype=float
                )
                try:
                    # Resize data to match attr.
                    x_bandpass_data = to_shape(x_bandpass_data, bandpass_data_shape)
                    # Change bandpass data from port order to antenna order.
                    x_pol_bandpass_ordered = (
                        self.component_manager._port_to_antenna_order(
                            self.component_manager._antenna_mapping, x_bandpass_data
                        )
                    )
                    # pylint: disable=attribute-defined-outside-init
                    self._x_bandpass_data = x_pol_bandpass_ordered
                    self.push_change_event("xPolBandpass", x_pol_bandpass_ordered)
                except Exception as e:  # pylint: disable=broad-exception-caught
                    self.logger.error(
                        f"Caught exception setting station X bandpass:\n {e}"
                    )
            else:
                self.logger.error(
                    "X polarised bandpass data has incorrect format.\
                        Expected np.ndarray, got %s",
                    type(x_bandpass_data),
                )

        y_bandpass_data = state_change.get("yPolBandpass")
        if y_bandpass_data is not None:
            if isinstance(y_bandpass_data, np.ndarray):
                y_pol_bandpass_ordered: np.ndarray = np.zeros(
                    shape=bandpass_data_shape, dtype=float
                )
                try:
                    # Resize data to match attr.
                    y_bandpass_data = to_shape(y_bandpass_data, bandpass_data_shape)
                    # Change bandpass data from port order to antenna order.
                    y_pol_bandpass_ordered = (
                        self.component_manager._port_to_antenna_order(
                            self.component_manager._antenna_mapping, y_bandpass_data
                        )
                    )
                    # pylint: disable=attribute-defined-outside-init
                    self._y_bandpass_data = y_pol_bandpass_ordered
                    self.push_change_event("yPolBandpass", y_pol_bandpass_ordered)
                except Exception as e:  # pylint: disable=broad-exception-caught
                    self.logger.error(
                        f"Caught exception setting station Y bandpass:\n {e}"
                    )
            else:
                self.logger.error(
                    "Y polarised bandpass data has incorrect format. \
                    Expected np.ndarray, got %s",
                    type(y_bandpass_data),
                )

        # TODO: Refactor this into an extensible health related method.
        pps_delay_spread = state_change.get("ppsDelaySpread")
        if pps_delay_spread is not None:
            self.push_change_event("ppsDelaySpread", pps_delay_spread)
            self.push_archive_event("ppsDelaySpread", pps_delay_spread)
            self._health_model.update_state(pps_delay_spread=pps_delay_spread)
            # Check if pps_delay_spread is beyond thresholds, update health.
            pps_degraded_threshold = self._health_pps_delay_thresholds[
                "pps_delta_degraded"
            ]
            pps_failed_threshold = self._health_pps_delay_thresholds["pps_delta_failed"]
            if pps_delay_spread > pps_failed_threshold:
                pps_health_state = HealthState.FAILED
            elif pps_delay_spread >= pps_degraded_threshold:
                pps_health_state = HealthState.DEGRADED
            else:
                pps_health_state = HealthState.OK
            pps_details = {
                "reason": HealthDetailText.PPS_REASON.format(
                    spread=pps_delay_spread,
                    degraded=pps_degraded_threshold,
                    failed=pps_failed_threshold,
                    delays=state_change.get("synchronisedPpsDelays"),
                ),
                "remedy": HealthDetailText.PPS_REMEDY.value,
            }
            self._rollup_health_changed("self", pps_health_state, pps_details)

        if "beamformerDaisyChainValid" in state_change:
            # None means the chain can no longer be verified (e.g. a tile's
            # destination IPs became unknown), so withdraw any earlier result.
            daisy_chain_valid = state_change["beamformerDaisyChainValid"]
            self.push_change_event("beamformerDaisyChainValid", bool(daisy_chain_valid))
            self.push_archive_event(
                "beamformerDaisyChainValid", bool(daisy_chain_valid)
            )
            if daisy_chain_valid is None:
                daisy_chain_health = HealthState.UNKNOWN
            elif daisy_chain_valid:
                daisy_chain_health = HealthState.OK
            else:
                daisy_chain_health = HealthState.FAILED
            self._rollup_health_changed(
                "beamformer_daisy_chain",
                daisy_chain_health,
                state_change.get("beamformerDaisyChainDetails"),
            )

        if "tileDataRoutingValid" in state_change:
            routing_valid = state_change["tileDataRoutingValid"]
            self.push_change_event("tileDataRoutingValid", bool(routing_valid))
            self.push_archive_event("tileDataRoutingValid", bool(routing_valid))
            if routing_valid is None:
                routing_health = HealthState.UNKNOWN
            elif routing_valid:
                routing_health = HealthState.OK
            else:
                routing_health = HealthState.FAILED
            self._rollup_health_changed(
                "tile_data_routing",
                routing_health,
                state_change.get("tileDataRoutingDetails"),
            )

        if "finalTileBeamformerFlaggedCountOk" in state_change:
            # None means a final tile count is INVALID, so the result can no
            # longer be verified; withdraw any earlier result.
            flagged_count_ok = state_change["finalTileBeamformerFlaggedCountOk"]
            self.push_change_event(
                "finalTileBeamformerFlaggedCountOk", bool(flagged_count_ok)
            )
            self.push_archive_event(
                "finalTileBeamformerFlaggedCountOk", bool(flagged_count_ok)
            )
            if flagged_count_ok is None:
                flagged_count_health = HealthState.UNKNOWN
            elif flagged_count_ok:
                flagged_count_health = HealthState.OK
            else:
                flagged_count_health = HealthState.DEGRADED
            self._rollup_health_changed(
                "beamformer_flagged_count",
                flagged_count_health,
                state_change.get("finalTileBeamformerFlaggedCountDetails"),
            )

        static_time_delays = state_change.get("staticTimeDelays")
        if static_time_delays is not None:
            self.push_change_event("staticTimeDelays", static_time_delays)

        preadu_levels = state_change.get("preaduLevels")
        if preadu_levels is not None:
            self.push_change_event("preaduLevels", preadu_levels)

        channeliser_rounding = state_change.get("channeliserRounding")
        if channeliser_rounding is not None:
            self.push_change_event("channeliserRounding", channeliser_rounding)

        pll_locked_summary = state_change.get("pllLockedSummary")
        if pll_locked_summary is not None:
            self.push_change_event("pllLockedSummary", pll_locked_summary)

        pps_present_summary = state_change.get("ppsPresentSummary")
        if pps_present_summary is not None:
            self.push_change_event("ppsPresentSummary", pps_present_summary)

        is_beamformer_running = state_change.get("isBeamformerRunning")
        if is_beamformer_running is not None:
            self.push_change_event("isBeamformerRunning", is_beamformer_running)

        tile_programming_state = state_change.get("tileProgrammingState")
        if tile_programming_state is not None:
            self.push_change_event("tileProgrammingState", tile_programming_state)
            self.push_archive_event("tileProgrammingState", tile_programming_state)
            if all(tpm_state == "Off" for tpm_state in tile_programming_state) or all(
                tpm_state == "Synchronised" for tpm_state in tile_programming_state
            ):
                self._rollup_health_changed("tile_programming_state", HealthState.OK)
            else:
                tiles_by_state: dict[str, list[int]] = {}
                for tile_id, tpm_state in enumerate(tile_programming_state):
                    tiles_by_state.setdefault(tpm_state, []).append(tile_id)
                self._rollup_health_changed(
                    "tile_programming_state",
                    HealthState.FAILED,
                    {
                        "reason": HealthDetailText.TILE_PROGRAMMING_STATE_REASON.format(
                            tiles_by_state=tiles_by_state
                        ),
                        "remedy": HealthDetailText.TILE_PROGRAMMING_STATE_REMEDY.value,
                    },
                )
        pointing_delays = state_change.get("pointingdelays")
        if pointing_delays is not None:
            # The component manager has already put these in EEP antenna order.
            self._hw_pointing_delays = pointing_delays
            # The time every tile's delays load at.
            self._hw_pointing_delays_timestamp = state_change["pointingdelaystimestamp"]
            for push_event in (self.push_change_event, self.push_archive_event):
                push_event(
                    "pointingDelays",
                    self._hw_pointing_delays,
                    self._hw_pointing_delays_timestamp,
                    AttrQuality.ATTR_VALID,
                )

    def _health_changed(self: SpsStation, health: HealthState) -> None:
        """
        Handle change in this device's health state.

        This is a callback hook, called whenever the HealthModel's
        evaluated health state changes. It is responsible for updating
        the tango side of things i.e. making sure the attribute is up to
        date, and events are pushed.

        :param health: the new health value
        """
        if self._use_new_health_model:
            # The healthReport event carries the same timestamp.
            self._health_state = (
                health,
                self._health_timestamp,
                AttrQuality.ATTR_VALID,
            )

    def _old_health_changed(self: SpsStation, health: HealthState) -> None:
        """
        Handle change in this device's health state.

        This is a callback hook, called whenever the HealthModel's
        evaluated health state changes. It is responsible for updating
        the tango side of things i.e. making sure the attribute is up to
        date, and events are pushed.

        :param health: the new health value
        """
        if not self._use_new_health_model:
            if self._health_state != health:
                self._health_state = health

    def _health_summary_changed(
        self: SpsStation, health_summary: HealthSummary
    ) -> None:
        """
        Handle change in this device's health summary.

        This is a callback hook, called whenever this device's
        evaluated health summary changes. It is responsible for updating
        the tango side of things i.e. making sure the attribute is up to
        date, and events are pushed.

        :param health_summary: the new health summary
        """
        self._health_summary = health_summary
        self._push_health_report()

    # ----------
    # Attributes
    # ----------

    @attribute(
        dtype=str,
        label="CSP Ingest Config",
        doc="Report the CSP Ingest configuration in use for this station.",
    )
    def cspIngestConfig(self: SpsStation) -> str:
        """
        Report the CspIngest configuration in use for this station.

        :return: json string with CspIngest configuration.
        """
        return json.dumps(
            {
                "destination_ip": self.component_manager.csp_ingest_address,
                "source_port": self.component_manager.csp_source_port,
                "destination_port": self.component_manager.csp_ingest_port,
            }
        )

    @attribute(
        dtype=(("DevFloat",),),
        max_dim_x=512,  # Channels
        max_dim_y=256,  # Antennas
        archive_period=5000,
        label="X-Polarisation Bandpass",
        doc="Read the last bandpass plot for the x-polarisation.",
    )
    def xPolBandpass(self: SpsStation) -> np.ndarray:
        """
        Read the last bandpass plot data for the x-polarisation.

        :return: The last block of x-polarised bandpass data.
        """
        return self._x_bandpass_data

    @attribute(
        dtype=(("DevFloat",),),
        max_dim_x=512,  # Channels
        max_dim_y=256,  # Antennas
        archive_period=5000,
        label="Y-Polarisation Bandpass",
        doc="Read the last bandpass plot for the y-polarisation.",
    )
    def yPolBandpass(self: SpsStation) -> np.ndarray:
        """
        Read the last bandpass plot data for the y-polarisation.

        :return: The last block of y-polarised bandpass data.
        """
        return self._y_bandpass_data

    @attribute(
        dtype=("str",),
        max_dim_x=2,  # Always the last result (unique_id, JSON-encoded result)
        archive_period=5000,
        label="Data Received Result",
        doc="Read the result of the receiving of data. "
        "A tuple containing the data mode and a json string with additional info.",
    )
    def dataReceivedResult(self: SpsStation) -> tuple[str, str] | None:
        """
        Read the result of the receiving of data.

        :return: A tuple containing the data mode of transmission and a json
            string with any additional data about the data such as the file
            name.
        """
        return self._data_received_result

    @attribute(
        dtype=str,
        label="LMC Daq TRL",
        doc="The TRL of this SpsStation's LMC Daq instance.",
    )
    def LMCdaqTRL(self: SpsStation) -> str:
        """
        Report the Tango Resource Locator for this SpsStation's LMC DAQ instance.

        :return: Return the current DAQ TRL.
        """
        return self.LMCDaqTRL

    @LMCdaqTRL.write  # type: ignore[no-redef]
    def LMCdaqTRL(self: SpsStation, value: str) -> None:
        """
        Set the Tango Resource Locator for this SpsStation's LMC DAQ instance.

        :param value: The new DAQ TRL.
        """
        self.LMCDaqTRL = value
        self.component_manager._lmc_daq_trl = value

    @attribute(
        dtype=str,
        label="Bandpass Daq TRL",
        doc="The TRL of this SpsStation's Bandpass Daq instance.",
    )
    def BandpassdaqTRL(self: SpsStation) -> str:
        """
        Report the Tango Resource Locator for this SpsStation's Bandpass DAQ instance.

        :return: Return the current DAQ TRL.
        """
        return self.BandpassDaqTRL

    @BandpassdaqTRL.write  # type: ignore[no-redef]
    def BandpassdaqTRL(self: SpsStation, value: str) -> None:
        """
        Set the Tango Resource Locator for this SpsStation's Bandpass DAQ instance.

        :param value: The new DAQ TRL.
        """
        self.BandpassDaqTRL = value
        self.component_manager._bandpass_daq_trl = value

    @attribute(
        dtype=str,
        label="WREN TRL",
        doc="The TRL of this SpsStation's White Rabbit End Node (WREN) instance.",
    )
    def WrenTRL(self: SpsStation) -> str:
        """
        Report the Tango Resource Locator for this SpsStation's WREN instance.

        :return: Return the current WREN TRL.

        """
        return self.WRENTRL

    @attribute()
    def WrenHealthCheckFailOnTimeout(self) -> bool:
        """
        Return whether the WREN Health Check feature is enabled.

        :returns: The WREN Health Check feature is enabled.

        """
        return self.component_manager.wren_health_check_fail_on_timeout

    @WrenHealthCheckFailOnTimeout.write  # type: ignore[no-redef]
    def WrenHealthCheckFailOnTimeout(self, enabled: bool) -> None:
        """
        Set whether the WREN Health Check feature is enabled.

        :param enabled: True to enable WREN Health Check, False to disable.

        """
        self.component_manager.wren_health_check_fail_on_timeout = enabled

    @attribute()
    def WrenHealthCheckTimeout(self) -> float:
        """
        Return the WREN Health Check timeout in seconds.

        :returns: The WREN Health Check timeout.

        """
        return self.component_manager.wren_health_check_timeout

    @WrenHealthCheckTimeout.write  # type: ignore[no-redef]
    def WrenHealthCheckTimeout(self, timeout: float) -> None:
        """
        Set the WREN Health Check timeout in seconds.

        :param timeout: The timeout in seconds for WREN Health Check.

        """
        self.component_manager.wren_health_check_timeout = timeout

    @attribute(
        dtype="DevBoolean",
        label="Is Calibrated",
        doc="Return a flag indicating whether this station is currently calibrated.",
    )
    def isCalibrated(self: SpsStation) -> bool:
        """
        Return a flag indicating whether this station is currently calibrated or not.

        :return: a flag indicating whether this station is currently
            calibrated or not.
        """
        return self._is_calibrated

    @attribute(
        dtype="DevBoolean",
        label="Is Configured",
        doc="Return a flag indicating whether this station is currently configured.",
    )
    def isConfigured(self: SpsStation) -> bool:
        """
        Return a flag indicating whether this station is currently configured or not.

        :return: a flag indicating whether this station is currently
            configured or not.
        """
        return self.component_manager._is_configured

    @attribute(
        dtype="DevString",
        label="Antenna Mapping",
        doc="Return a mapping of antenna number to TPM port number.",
    )
    def antennasMapping(self: SpsStation) -> str:
        """
        Return the mappings of the antennas.

        Returns a mapping of antenna number to
            TPM port number.

        :return: json string containing antenna mappings
        """
        return json.dumps(self.component_manager._antenna_mapping)

    @attribute(
        dtype="DevString",
        archive_period=5000,
        label="Antenna Info",
        doc="Return a json string coded by antenna number containing an antenna's "
        "Station_ID, Tile_ID and location information.",
    )
    def antennaInfo(self: SpsStation) -> str:
        """
        Return antenna information.

        Returns a json string representing a dictionary coded
            by antenna number and presenting that antenna's
            station_id, tile_id and location information.

        :return: json string containing antenna information.
        """
        return json.dumps(self.component_manager._antenna_info)

    @attribute(
        dtype=("DevDouble",),
        max_dim_x=512,
        label="Static Time Delays",
        unit="Nanoseconds",
        doc="Get the current static time delays. "
        "Array of one value per antenna/polarization (32 per tile), in range +/-124. "
        "Delay in nanoseconds (positive = increase the signal delay) to correct for "
        "static delay mismatches, e.g. cable length. "
        "NaN for every channel of a tile whose value is invalid.",
    )
    def staticTimeDelays(self: SpsStation) -> list[float]:
        """
        Get static time delay correction.

        Array of one value per antenna/polarization (32 per tile), in range +/-124.
        Delay in nanoseconds (positive = increase the signal delay) to correct for
        static delay mismatches, e.g. cable length. A tile whose value is
        invalid reports NaN for every channel.

        :return: Array of one value per antenna/polarization (32 per tile)
        """
        return self.component_manager.static_delays

    @staticTimeDelays.write  # type: ignore[no-redef]
    def staticTimeDelays(self: SpsStation, delays: list[float]) -> None:
        """
        Set static time delay.

        :param delays: Delay in nanoseconds (positive = increase the signal delay)
             to correct for static delay mismatches, e.g. cable length.
             2 values per antenna (pol. X and Y), 32 values per tile, 512 total.
        """
        self.component_manager.static_delays = delays

    @attribute(
        dtype=(("DevLong",),),
        max_dim_x=512,  # Channels
        max_dim_y=16,  # Tiles
        label="Channeliser Rounding",
        doc=(
            "Number of LS bits dropped in each channeliser freq channel. "
            "-1 for every channel of a tile whose value is invalid."
        ),
    )
    def channeliserRounding(self: SpsStation) -> ndarray:
        """
        Channeliser rounding.

        Number of LS bits dropped in each channeliser frequency channel.
        Valid values 0-7 Same value applies to all antennas and
        polarizations. A tile whose value is invalid reports -1 for
        every channel.

        :returns: A list of 512 values for every tile, one per channel.
        """
        return self.component_manager.channeliser_rounding

    @attribute(
        dtype=("DevLong",),
        max_dim_x=384,
        label="CSP Rounding",
        unit="Decibel",
        doc="CSP formatter rounding. Range 0 to 7, as number of discarded LS bits. "
        "-1 for every channel while the final tile's value is invalid.",
    )
    def cspRounding(self: SpsStation) -> list[int]:
        """
        CSP formatter rounding.

        Rounding from 16 to 8 bits in final stage of the
        station beamformer, before sending data to CSP.
        Array of (up to) 384 values, one for each logical channel.
        Range 0 to 7, as number of discarded LS bits.

        :return: CSP formatter rounding for each logical channel.
        """
        return self.component_manager.csp_rounding

    @cspRounding.write  # type: ignore[no-redef]
    def cspRounding(self: SpsStation, rounding: list[int]) -> None:
        """
        Set CSP formatter rounding.

        :param rounding: list of up to 384 values in the range 0-7.
            Current hardware supports only a single value, thus oly 1st value is used
        """
        self.component_manager.csp_rounding = rounding

    @attribute(
        dtype=("DevDouble",),
        max_dim_x=512,
        label="Pre-ADU Levels",
        doc="Get attenuator level of preADU channels, one per input channel. "
        "NaN for every channel of a tile whose value is invalid.",
    )
    def preaduLevels(self: SpsStation) -> list[float]:
        """
        Get attenuator level of preADU channels, one per input channel.

        A tile whose value is invalid reports NaN for every channel.

        :return: Array of one value per antenna/polarization (32 per tile)
        """
        return self.component_manager.preadu_levels

    @preaduLevels.write  # type: ignore[no-redef]
    def preaduLevels(self: SpsStation, levels: list[float]) -> None:
        """
        Set attenuator level of preADU channels, one per input channel.

        :param levels: attenuator level of preADU channels, one per input
            channel (2 per antenna, 32 per tile, 512 total), in dB
        """
        self.component_manager.preadu_levels = levels

    @attribute(
        dtype=("DevLong",),
        max_dim_x=16,
        label="PPS Delays",
        unit="Clock Cycle (/1.25ns)",
        doc="Get PPS delay, one value per tile.",
    )
    def ppsDelays(self: SpsStation) -> list[int]:
        """
        Get PPS delay, one per tile.

        :return: Array of PPS delay in nanoseconds, one value per tile.
        """
        return self.component_manager.pps_delays

    @attribute(
        dtype=("DevLong",),
        max_dim_x=16,
        label="PPS Delay Corrections",
        unit="Clock Cycle (/1.25ns)",
        doc="Get PPS delay corrections, one value per tile.",
    )
    def ppsDelayCorrections(self: SpsStation) -> list[int]:
        """
        Return PPS delay correction, one per tile.

        :return: Array of PPS delay correction in nanoseconds, one value per tile.
        """
        return self.component_manager.pps_delay_corrections

    @ppsDelayCorrections.write  # type: ignore[no-redef]
    def ppsDelayCorrections(self: SpsStation, delays: list[int]) -> None:
        """
        Set PPS delay correction, one per tile.

        Note: this will be set in the next initialisation.

        :param delays: PPS delay correction in nanoseconds, one value per tile.
            Values are internally rounded to 1.25 ns units.
        """
        self.component_manager.pps_delay_corrections = delays

    @attribute(
        dtype="DevLong",
        archive_period=5000,
        label="PPS Delay Spread",
        unit="Clock Cycle (/1.25ns)",
        doc="Returns the difference between the max and min PPS delays across all "
        "tiles in this Station.",
    )
    def ppsDelaySpread(self: SpsStation) -> int:
        """
        Get difference between maximum and minimum delays.

        Returns the difference between max and min delays used for this station.
        This can be used to detect "drifting" delays.

        :return: Difference between maximum and minimum delays.
        """
        return self.component_manager.pps_delay_spread

    @attribute(
        dtype="DevBoolean",
        label="Beamformer Daisychain Valid",
        doc="Return whether all TPMs are correctly daisy-chained for beamforming.",
    )
    def beamformerDaisyChainValid(self: SpsStation) -> bool:
        """
        Return whether all TPMs are correctly daisy-chained for beamforming.

        True once every tile is ON, ONLINE and initialised, has reported
        destination IPs that match the expected daisy-chain topology (each
        tile pointing to the next tile's source IPs), and, while the
        beamformer is running, every tile but the first is receiving data
        from the previous tile.

        :return: True if the daisy chain is correctly configured.
        """
        return bool(self.component_manager.beamformer_daisy_chain_valid)

    @attribute(
        dtype="DevBoolean",
        label="Tile Data Routing Valid",
        doc="Return whether the TPMs route the station beam to CSP ingest.",
    )
    def tileDataRoutingValid(self: SpsStation) -> bool:
        """
        Return whether the TPMs route the station beam to CSP ingest.

        True once the last tile reports 40G routes to the CSP ingest
        address and port on ARP table entries 0 and 1 of both cores. Also
        True if no CSP ingest address is configured, as the routing is then
        not checked.

        :return: True if the tile data routing is correctly configured.
        """
        return bool(self.component_manager.tile_data_routing_valid)

    @attribute(
        dtype="DevBoolean",
        label="Final Tile Beamformer Flagged Count OK",
        doc="Return whether the final tile's station beamformer flagged packet "
        "count is zero.",
    )
    def finalTileBeamformerFlaggedCountOk(self: SpsStation) -> bool:
        """
        Return whether the final tile's station beamformer flagged packet count is zero.

        True when both fpga0 and fpga1 discarded_or_flagged_packet_count values on
        the final tile are 0.
        False (and station health DEGRADED) when either is non-zero.
        False (and station health UNKNOWN) when one is invalid and the other
        is zero.
        This defaults to False when value has not been updated yet.

        :return: True if the final tile beamformer flagged count is zero.
        """
        return bool(self.component_manager.final_tile_beamformer_flagged_count_ok)

    @attribute(
        dtype=("DevLong",),
        max_dim_x=336,
        archive_period=5000,
        label="Beamformer Table",
        doc="Get beamformer table. "
        "Bidimensional array of one row for each 8 channels, with elements: "
        "0. start physical channel, "
        "1. beam number, "
        "2. subarray ID, "
        "3. subarray_logical_channel, "
        "4. subarray_beam_id, "
        "5. substation_id, "
        "6. aperture_id "
        "Each row is a set of 7 consecutive elements in the list. "
        "Every element is -1 while the final tile's value is invalid.",
    )
    def beamformerTable(self: SpsStation) -> list[int] | None:
        """
        Get beamformer table.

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
        return list(
            itertools.chain.from_iterable(self.component_manager.beamformer_table)
        )

    @attribute(
        dtype=("DevLong",),
        max_dim_x=384,
        archive_period=5000,
        label="Beamformer Regions",
        doc="Get beamformer region table."
        "Bidimensional array of one row for each 8 channels, with elements: "
        "0. start physical channel, "
        "1. number of channels, "
        "2. beam index, "
        "3. subarray ID, "
        "4. subarray_logical_channel, "
        "5. subarray_beam_id, "
        "6. substation_id, "
        "8. aperture_id. "
        "Each row is a set of 8 consecutive elements in the list. "
        "Every element is -1 while the final tile's value is invalid.",
    )
    def beamformerRegions(self: SpsStation) -> list[int] | None:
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
        7. aperture_id

        Each row is a set of 8 consecutive elements in the list.

        :return: list of up to 8*48 values
        """
        return list(
            itertools.chain.from_iterable(self.component_manager.beamformer_regions)
        )

    @attribute(
        dtype="DevString",
        label="40Gb Network Address",
        doc="Get the 40Gb network address for this station.",
    )
    def fortyGbNetworkAddress(self: SpsStation) -> str:
        """
        Get 40Gb network address for this station.

        :return: IP subnet address
        """
        return self.component_manager.forty_gb_network_address

    @attribute(
        dtype="DevString",
        label="CSP Ingest Address",
        doc="Get the CSP ingest address for this station.",
    )
    def cspIngestAddress(self: SpsStation) -> str:
        """
        Get CSP ingest IP address.

        CSP ingest address and port are set by the SetCspIngest command

        :return: IP net address for CSP ingest port
        """
        return self.component_manager.csp_ingest_address

    @attribute(
        dtype="DevLong",
        label="CSP Ingest Port",
        doc="Get the CSP ingest port for this station.",
    )
    def cspIngestPort(self: SpsStation) -> int:
        """
        Get CSP ingest port.

        CSP ingest address and port are set by the SetCspIngest command

        :return: UDP port for the CSP ingest port
        """
        return self.component_manager.csp_ingest_port

    @attribute(
        dtype="DevLong",
        label="CSP Source Port",
        doc="Get the CSP source port for this station.",
    )
    def cspSourcePort(self: SpsStation) -> int:
        """
        Get CSP source port.

        CSP source port is set by the SetCspIngest command

        :return: UDP port for the CSP source port
        """
        return self.component_manager.csp_source_port

    @attribute(
        dtype="DevBoolean",
        label="Is Programmed",
        doc="Return a flag indicating whether of not the TPM boards are programmed. "
        "Attribute is False if at least one TPM is not programmed.",
    )
    def isProgrammed(self: SpsStation) -> bool:
        """
        Return a flag indicating whether of not the TPM boards are programmed.

        Attribute is False if at least one TPM is not programmed.

        :return: whether of not the TPM boards are programmed
        """
        return self.component_manager.is_programmed

    @attribute(
        dtype="DevBoolean",
        label="Test Generator Active",
        doc="Get the state of the test generator across this station's tiles. "
        "Returns ``True`` if the test generator is active in at least one tile. "
        "A tile whose value is invalid is treated as inactive.",
    )
    def testGeneratorActive(self: SpsStation) -> bool:
        """
        Get the state of the test generator.

        :return: true if the test generator is active in at least one tile
        """
        return self.component_manager.test_generator_active

    @attribute(
        dtype="DevBoolean",
        label="Is Beamformer Running",
        doc="Get the state of the beamformer across this station's tiles. "
        "Returns ``True`` if the beamformer is active in all tiles. "
        "Returns ``False`` if any tile's value is invalid.",
    )
    def isBeamformerRunning(self: SpsStation) -> bool:
        """
        Get the state of the beamformer.

        :return: true if the beamformer is active in all tiles.
        """
        return self.component_manager.is_beamformer_running

    @attribute(
        dtype=("DevString",),
        max_dim_x=16,
        archive_period=5000,
        label="Tile Programming State",
        doc="Returns the Tile Programming State of all tiles in this Station.",
    )
    def tileProgrammingState(self: SpsStation) -> list[str]:
        """
        Get the tile programming state.

        :return: a list of strings describing the programming state of the tiles
        """
        return self.component_manager.tile_programming_state()

    @attribute(
        dtype=("DevDouble",),
        max_dim_x=512,
        archive_period=5000,
        label="ADC Power",
        unit="ADC units",
        doc="Get the ADC RMS input levels for all input signals. "
        "NaN for every channel of a tile whose value is invalid.",
    )
    def adcPower(self: SpsStation) -> list[float] | None:
        """
        Get the ADC RMS input levels for all input signals.

        Returns an array of 2 values (X and Y polarizations) per antenna, 32
        per tile, 512 per station. A tile whose value is invalid reports NaN
        for every channel.

        :return: the ADC RMS input levels, in ADC units
        """
        return self._adc_power

    @attribute(
        dtype=("DevDouble",),
        max_dim_x=3,
        label="Board Temperatures Summary",
        unit="Celsius",
        doc="Get summary of board temperatures (minimum, average, maximum). "
        "Tiles whose value is invalid are excluded.",
    )
    def boardTemperaturesSummary(self: SpsStation) -> list[float] | None:
        """
        Get summary of board temperatures (minimum, average, maximum).

        :returns: minimum, average, maximum board temperatures, in deg Celsius
        """
        return self.component_manager.board_temperature_summary()

    @attribute(
        dtype=("DevDouble",),
        max_dim_x=3,
        label="FPGA Temperatures Summary",
        unit="Celsius",
        doc="Get summary of FPGA temperatures (minimum, average, maximum). "
        "Tiles whose value is invalid are excluded.",
    )
    def fpgaTemperaturesSummary(self: SpsStation) -> list[float] | None:
        """
        Get summary of FPGA temperatures (minimum, average, maximum).

        :returns: minimum, average, maximum board temperatures, in deg Celsius
        """
        return self.component_manager.fpga_temperature_summary()

    @attribute(
        dtype=("DevDouble",),
        max_dim_x=3,
        label="PPS Delay Summary",
        unit="Clock Cycle (/1.25ns)",
        doc="Get summary of PPS delays (minimum, average, maximum).",
    )
    def ppsDelaySummary(self: SpsStation) -> list[float] | None:
        """
        Get summary of PPS delay (minimum, average, maximum).

        :returns: minimum, average, maximum PPS delays.
        """
        return self.component_manager.pps_delay_summary()

    @attribute(
        dtype="DevBoolean",
        label="SYSREF Present Summary",
        doc="Get summary of SYSREF present status for all tiles. "
        "True if SYSREF signal is present in all tiles.",
    )
    def sysrefPresentSummary(self: SpsStation) -> bool:
        """
        Get summary of SYSREF present status for all tiles.

        :returns: True if SYSREF signal is present in all tiles
        """
        return self.component_manager.sysref_present_summary()

    @attribute(
        dtype="DevBoolean",
        label="PLL Locked Summary",
        doc="Get summary of PLL locked status for all tiles. "
        "True if PLL is locked to reference in all tiles. "
        "False if any tile's value is invalid.",
    )
    def pllLockedSummary(self: SpsStation) -> bool:
        """
        Get summary of PLL locked status for all tiles.

        :returns: True if PLL is locked to reference in all tiles
        """
        return self.component_manager.pll_locked_summary()

    @attribute(
        dtype="DevBoolean",
        label="PPS Present Summary",
        doc="Get summary of PPS present status for all tiles. "
        "True if PPS signal is present in all tiles. "
        "False if any tile's value is invalid.",
    )
    def ppsPresentSummary(self: SpsStation) -> bool:
        """
        Get summary of PPS present status for all tiles.

        :returns: True if PPS signal is present in all tiles
        """
        return self.component_manager.pps_present_summary()

    @attribute(
        dtype="DevBoolean",
        label="Clock Present Summary",
        doc="Get a summary of clock present status for all tiles. "
        "True if 10 MHz clock signal is present in all tiles.",
    )
    def clockPresentSummary(self: SpsStation) -> bool:
        """
        Get summary of clock present status for all tiles.

        :returns: True if 10 MHz clock signal is present in all tiles
        """
        return self.component_manager.clock_present_summary()

    @attribute(
        dtype=("DevLong",),
        max_dim_x=32,
        label="40Gb Network Errors",
        doc="Get the number of network errors for all 40Gb interfaces.",
    )
    def fortyGbNetworkErrors(self: SpsStation) -> list[int]:
        """
        Get number of network errors for all 40 Gb interfaces.

        :return: Total number of errors on each interface (2 per tile)
        """
        return self.component_manager.forty_gb_network_errors()

    @attribute(
        dtype="DevString",
        format="%s",
        label="Health PPS Delay Thresholds (New health model)",
        doc="Get the current health PPS delay thresholds in use. (New health model.)",
    )
    def healthPPSDelayThresholds(self: SpsStation) -> str:
        """
        Get the health PPS delay threshold params from the health model.

        Default health thresholds:

            "pps_delta_degraded": 4,
                int: PPS delay spread in 1.25ns units that triggers degraded health.
            "pps_delta_failed": 9,
                int: PPS delay spread in 1.25ns units that triggers failed health.

        :return: the health params
        """
        if not self._use_new_health_model:
            self.logger.warning(
                "These are thresholds used by the new health model. "
                "Old health model is in use. "
                "To see old health model thresholds use healthModelParams."
            )
        return json.dumps(self._health_pps_delay_thresholds)

    @healthPPSDelayThresholds.write  # type: ignore[no-redef]
    @stb.validators.validate_json_args(schema=PPSDelayThresholds_SCHEMA)
    def healthPPSDelayThresholds(
        self: SpsStation,
        pps_delta_degraded: Optional[int] = None,
        pps_delta_failed: Optional[int] = None,
    ) -> None:
        """
        Set the params for health PPS delay threshold values.

        Default health pps delay thresholds:

            "pps_delta_degraded": 4,
                int: PPS delay spread in 1.25ns units that triggers degraded health.
            "pps_delta_failed": 9,
                int: PPS delay spread in 1.25ns units that triggers failed health.

        :param pps_delta_degraded: Value for delta that results in degraded status.
        :param pps_delta_failed: Value for delta that results in failed status.
        """
        if not self._use_new_health_model:
            self.logger.warning(
                "Old health model is in use. "
                "These thresholds are for the new health model. "
                "Thresholds will be updated but will not be used unless the "
                "new health model is activated. "
                "To update old health model thresholds use healthModelParams."
            )

        if pps_delta_degraded:
            self._health_pps_delay_thresholds["pps_delta_degraded"] = pps_delta_degraded

        if pps_delta_failed:
            self._health_pps_delay_thresholds["pps_delta_failed"] = pps_delta_failed

        # If old health model is around, update it too.
        if self._health_model is not None:
            self._health_model.health_params = (
                self._health_model.health_params | self._health_pps_delay_thresholds
            )

    @attribute(
        dtype="DevString",
        format="%s",
        label="Health Rollup Thresholds (New health model)",
        doc="Get the current health rollup thresholds in use. (New health model.)",
    )
    def healthRollupThresholds(self: SpsStation) -> str:
        """
        Get the health rollup params from the health model.

        Default health rollup thresholds:

            "subracks": (f2f, d2f, d2d),
                tuple(int, int, int): Number of subracks failed before health failed,
                                      Number of subracks degraded before health failed,
                                      Number of subracks degraded before health degraded
            "tiles": (f2f, d2f, d2d),
                tuple(int, int, int): Number of tiles failed before health failed,
                                      Number of tiles degraded before health failed,
                                      Number of tiles degraded before health degraded.

        :return: the health rollup params
        """
        if not self._use_new_health_model:
            self.logger.warning(
                "These are thresholds used by the new health model. "
                "Old health model is in use. "
                "To see old health model thresholds use healthModelParams."
            )
        return json.dumps(self._health_rollup_thresholds)

    @healthRollupThresholds.write  # type: ignore[no-redef]
    @stb.validators.validate_json_args(schema=RollupThresholds_SCHEMA)
    def healthRollupThresholds(
        self: SpsStation,
        tiles: Optional[list[int]] = None,
        subracks: Optional[list[int]] = None,
        wren: Optional[list[int]] = None,
    ) -> None:
        """
        Set the params for health rollup thresholds.

        Default health thresholds:

            "subracks": (f2f, d2f, d2d),
                tuple(int, int, int): Number of subracks failed before health failed,
                                      Number of subracks degraded before health failed,
                                      Number of subracks degraded before health degraded
            "tiles": (f2f, d2f, d2d),
                tuple(int, int, int): Number of tiles failed before health failed,
                                      Number of tiles degraded before health failed,
                                      Number of tiles degraded before health degraded.


        :param tiles: Array of 3 ints representing the threshold values.
        :param subracks: Array of 3 ints representing the threshold values.
        :param wren: Array of 3 ints representing the threshold values.
        """
        if not self._use_new_health_model:
            self.logger.warning(
                "Old health model is in use. "
                "These thresholds are for the new health model. "
                "Thresholds will be updated but will not be used unless the "
                "new health model is activated. "
                "To update old health model thresholds use healthModelParams."
            )

        # Don't forget this has to be a copy otherwise it is just another
        # pointer to the same object!
        old_health_rollup_thresholds = self._health_rollup_thresholds.copy()
        if tiles:
            self.logger.info("Setting tiles rollup to: %s", tiles)
            self._health_rollup_thresholds["tiles"] = tuple(tiles)

        if subracks:
            self.logger.info("Setting subrack rollup to: %s", subracks)
            self._health_rollup_thresholds["subracks"] = tuple(subracks)

        if wren:
            self.logger.info("Setting wren rollup to: %s", wren)
            self._health_rollup_thresholds["wren"] = tuple(wren)

        self.logger.info(
            "Old: %s and new: %s rollup settings",
            old_health_rollup_thresholds,
            self._health_rollup_thresholds,
        )

        # TODO: Modify rollup classes to allow this.
        # Redefine health thresholds if needed.
        # if key == "tiles":
        #     self._health_rollup.define("tiles", self.TileFQDNs, threshold)
        # if key == "subracks":
        #     self._health_rollup.define("subracks", self.SubrackFQDNs, threshold)

        # If we changed thresholds for subdevices, redefine health rollup.
        if old_health_rollup_thresholds != self._health_rollup_thresholds:
            self.logger.info("Reconfiguring subdevice health thresholds.")
            self._redefine_health_rollup()

        # If old health model is around, update it too.
        if self._health_model is not None:
            self._health_model.health_params = (
                # TODO: Squishing all the thresholds into one parameter in the model
                # TODO: seems messy and could do with refactoring/removing
                self._health_model.health_params
                | self._health_rollup_thresholds
            )

    @attribute(
        dtype="DevString",
        format="%s",
        label="Health Model Params (old Health Model)",
        doc="Get the health model parameters (old Health Model).",
    )
    def healthModelParams(self: SpsStation) -> str:
        """
        Get the health params from the health model.

        These are the thresholds for the old health model.

        :return: the health params
        """
        if self._use_new_health_model:
            self.logger.warning(
                "These are the thresholds for the old health model. "
                "New health model is currently in use. "
                "To see new health model thresholds use"
                "healthRollupThresholds and healthPPSDelayThresholds."
            )
        return json.dumps(self._health_model.health_params)

    @healthModelParams.write  # type: ignore[no-redef]
    def healthModelParams(self: SpsStation, argin: str) -> None:
        """
        Set the params for health transition rules.

        These are the thresholds for the old health model.

        :param argin: JSON-string of dictionary of health states
        :param argin: JSON-string of dictionary of health thresholds
        """
        if self._use_new_health_model:
            self.logger.warning(
                "New health model is in use. "
                "These thresholds are for the old health model."
                "Thresholds will be updated but will not "
                "be used unless the old health model is activated. "
                "To update new health model thresholds use"
                "healthRollupThresholds and healthPPSDelayThresholds"
            )
        self._health_model.health_params = json.loads(argin)
        self._health_model.update_health()

    @attribute(
        dtype="DevString",
        label="Health Report",
        doc=(
            "JSON object reporting each health source that is not OK by "
            "the name of its health state, nested by group. Under the "
            '"details" key, each of those sources (a device by its TRL) '
            'is mapped to {"reason": ..., "remedy": ...}. '
            "A source that gives no reason has a generic one, and an "
            "empty remedy. "
            "(New health model.)"
        ),
    )
    def healthReport(self: SpsStation) -> str:
        """
        Get the health report.

        :return: the health report.
        """
        if self._use_new_health_model:
            return self._health_report
        return self._health_model.health_report

    @attribute(
        dtype="DevString",
        format="%s",
        label="Test Logs",
        doc="Get logs of the most recently run self-check test.",
    )
    def testLogs(self: SpsStation) -> str:
        """
        Get logs of the most recently run self-check test.

        :return: the logs of the most recently run self-check test.
        """
        return self.component_manager.test_logs

    @attribute(
        dtype="DevString",
        format="%s",
        label="Test Report",
        doc="Get the report for the most recently run self-check test set.",
    )
    def testReport(self: SpsStation) -> str:
        """
        Get the report for the most recently run self-check test set.

        :return: the report for the most recently run self-check test set.
        """
        return self.component_manager.test_report

    @attribute(
        dtype=("DevString",),
        format="%s",
        max_dim_x=32,
        label="Test List",
        doc="Get the list of available self-check tests.",
    )
    def testList(self: SpsStation) -> list[str]:
        """
        Get the list of self-check tests available.

        :return: the list of self-check tests available.
        """
        return self.component_manager.test_list

    @attribute(
        dtype=("DevShort",),
        max_dim_x=32,
    )
    def testResults(self: SpsStation) -> list[int]:
        """
        Get the last result of each self-check test, in testList order.

        Values correspond to TestResult: PASSED=0, FAILED=1, ERROR=2, NOT_RUN=3.

        :return: list of TestResult integer values, one per test.
        """
        return self.component_manager.last_test_results

    @attribute(
        dtype="DevString",
        label="CSP SPEAD Format",
        doc="Gets the SPEAD format currently in use. (AAVS or SKA)",
    )
    def cspSpeadFormat(self: SpsStation) -> str:
        """
        Get CSP SPEAD format.

        CSP format is: AAVS for the format used in AAVS2-AAVS3 system,
        using a reference Unix time specified in the header.
        SKA for the format defined in SPS-CBF ICD, based on TAI2000 epoch.

        :return: CSP Spead format. AAVS or SKA
        """
        return self.component_manager.csp_spead_format

    @cspSpeadFormat.write  # type: ignore[no-redef]
    def cspSpeadFormat(self: SpsStation, spead_format: str) -> None:
        """
        Set CSP SPEAD format.

        CSP format is: AAVS for the format used in AAVS2-AAVS3 system,
        using a reference Unix time specified in the header.
        SKA for the format defined in SPS-CBF ICD, based on TAI2000 epoch.

        :param spead_format: format used in CBF SPEAD header: "AAVS" or "SKA"
        """
        if spead_format in ["AAVS", "SKA"]:
            self.component_manager.csp_spead_format = spead_format
        else:
            self.logger.error("Invalid SPEAD format: should be AAVS or SKA")

    @attribute(
        dtype=("DevFloat",),
        max_dim_x=513,
        label="Last Pointing Delays",
        doc="Return the last pointing delays applied to the tiles. "
        "Values in antenna EEP order.",
    )
    def lastPointingDelays(self: SpsStation) -> list:
        """
        Return last pointing delays applied to the tiles.

        Values are initialised to 0.0 if they haven't been set.
        These values are in antenna EEP order.

        :returns: last pointing delays applied to the tiles.
        """
        return self.component_manager.last_pointing_delays

    @attribute(
        dtype="DevBoolean",
        label="Execute Async",
        doc="Whether to execute MccsTile methods asynchronously.",
    )
    def executeAsync(self: SpsStation) -> bool:
        """
        Return whether to execute MccsTile methods asynchronously.

        We can either execute MccsTile methods in serial or sequence,
        this attribute dictates which.

        :returns: whether to execute MccsTile methods asynchronously.
        """
        return self.component_manager.excecute_async

    @executeAsync.write  # type: ignore[no-redef]
    def executeAsync(self: SpsStation, execute_async: bool) -> None:
        """
        Set whether to execute MccsTile methods asynchronously.

        We can either execute MccsTile methods in serial or sequence,
        this attribute dictates which.

        :param execute_async: whether to execute MccsTile methods asynchronously.
        """
        self.component_manager.excecute_async = execute_async

    @attribute(
        dtype="DevBoolean",
        label="Keep Test Data",
        doc="Whether to keep or discard test data after self-check tests are run.",
    )
    def keepTestData(self: SpsStation) -> bool:
        """
        Return whether to keep test data.

        We can either keep or discard test data after tests are run.

        :returns: whether to keep test data.
        """
        return self.component_manager.keep_test_data

    @keepTestData.write  # type: ignore[no-redef]
    def keepTestData(self: SpsStation, keep_test_data: bool) -> None:
        """
        Set whether to keep test data.

        We can either keep or discard test data after tests are run.

        :param keep_test_data: whether to keep test data.
        """
        self.component_manager.keep_test_data = keep_test_data

    @attribute(
        dtype="DevBoolean",
        label="Use New Health Model",
        doc="Return a flag indicating whether the new health model is in use.",
    )
    def useNewHealthModel(self: SpsStation) -> bool:
        """
        Return a flag indicating whether this station is using the new health model.

        :return: a flag indicating whether this station is currently
            using the new health model.
        """
        return self._use_new_health_model

    @useNewHealthModel.write  # type: ignore[no-redef]
    def useNewHealthModel(self: SpsStation, argin: bool) -> None:
        """
        Set a flag indicating whether this station is using the new health model.

        :param argin: a flag indicating whether this station is currently
            using the new health model.
        """
        self._use_new_health_model = argin

    @attribute(
        dtype="DevString",
        label="Daq Path",
        doc=(
            "The folder location where the calibration DAQ stores data files. "
            "This is the Calibration DAQ if there is one, else the LMC DAQ."
        ),
    )
    def daqPath(self: SpsStation) -> str:
        """
        Get the data path of the DAQ that calibration uses.

        :return: Path where the calibration DAQ stores data files.
        """
        return self.component_manager.calibration_daq_path()

    @attribute(
        dtype=(("DevFloat",),),
        max_dim_x=512,  # 256 antennas * (delay, delay rate)
        max_dim_y=48,  # Beams
        label="Pointing Delays",
        doc=(
            "Read the last pointing delays received from hardware, "
            "in EEP antenna order."
        ),
    )
    def pointingDelays(
        self: SpsStation,
    ) -> tuple[np.ndarray, float, AttrQuality]:
        """
        Read the last pointing delays received from HW.

        Each row is a beam. The columns use the same EEP antenna order as the
        LoadPointingDelays argument, without the beam index. Antenna eep owns
        columns 2*(eep-1) and 2*(eep-1)+1, which hold its delay and delay rate.
        An antenna with no mapping is NaN.

        The readback is the delay table staged in each tile. It is published
        once every tile with delays has read back the same set. A timed apply
        loads the set on every tile at one time. An immediate apply loads it
        on each tile up to half a second apart, and the delays are not moved
        to a common time. The timestamp is the latest load time, and it may
        still be in the future. A tile with no readback is NaN.

        :return: the last pointing delays received from HW, their timestamp,
            and their quality.
        """
        return (
            self._hw_pointing_delays,
            self._hw_pointing_delays_timestamp,
            AttrQuality.ATTR_VALID,
        )

    # -------------
    # Slow Commands
    # -------------

    def _check_not_acquiring_for_calibration(
        self: SpsStation, command_name: str
    ) -> bool:
        """
        Check that no calibration acquisition would be disrupted by a command.

        A calibration acquisition now executes concurrently with other commands,
        so the handful of commands that would pull the station out from under it -
        by resynchronising the TPMs, or by repointing the LMC data stream - have to
        be rejected for its duration. The beamformer commands used by a scan are
        deliberately not among them: scanning while calibrating is the point.

        :param command_name: name of the command being checked, used in the
            error message.

        :return: True if the command is allowed.

        :raises CmdNotAllowedError: if an acquisition is in progress.
        """
        if self.component_manager.acquiring_data_for_calibration.is_set():
            raise CmdNotAllowedError(
                f"{command_name} would disrupt the calibration acquisition in "
                "progress. Wait for it to finish, or Abort it first."
            )
        return True

    def is_Initialise_allowed(
        self: SpsStation,
        request_type: LRCReqType | None = LRCReqType.ENQUEUE_REQ,
    ) -> bool:
        """
        Return whether the Initialise command is allowed.

        :param request_type: the request type.

        :return: True if the command is allowed.
        """
        return self._check_not_acquiring_for_calibration("Initialise")

    def is_ReInitialise_allowed(
        self: SpsStation,
        request_type: LRCReqType | None = LRCReqType.ENQUEUE_REQ,
    ) -> bool:
        """
        Return whether the ReInitialise command is allowed.

        :param request_type: the request type.

        :return: True if the command is allowed.
        """
        return self._check_not_acquiring_for_calibration("ReInitialise")

    def is_StartAcquisition_allowed(
        self: SpsStation,
        request_type: LRCReqType | None = LRCReqType.ENQUEUE_REQ,
    ) -> bool:
        """
        Return whether the StartAcquisition command is allowed.

        :param request_type: the request type.

        :return: True if the command is allowed.
        """
        return self._check_not_acquiring_for_calibration("StartAcquisition")

    def is_ConfigureStationForCalibration_allowed(
        self: SpsStation,
        request_type: LRCReqType | None = LRCReqType.ENQUEUE_REQ,
    ) -> bool:
        """
        Return whether the ConfigureStationForCalibration command is allowed.

        :param request_type: the request type.

        :return: True if the command is allowed.
        """
        return self._check_not_acquiring_for_calibration(
            "ConfigureStationForCalibration"
        )

    def is_SetLmcDownload_allowed(
        self: SpsStation,
        request_type: LRCReqType | None = LRCReqType.ENQUEUE_REQ,
    ) -> bool:
        """
        Return whether the SetLmcDownload command is allowed.

        :param request_type: the request type. Unused, as SetLmcDownload is a fast
            command, but accepted so that this keeps working if it ever becomes an
            LRC.

        :return: True if the command is allowed.
        """
        return self._check_not_acquiring_for_calibration("SetLmcDownload")

    @stb.long_running_commands.long_running_command
    def Initialise(
        self: SpsStation,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Initialise the station.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:
            >>> dp = tango.DeviceProxy("mccs/station/001")
            >>> dp.command_inout("Initialise")
        """  # noqa: E501, D202

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.initialise(
                task_callback=task_callback, task_abort_event=task_abort_event
            )

        return task

    @stb.long_running_commands.long_running_command
    @stb.validators.validate_json_args
    def ReInitialise(  # pylint: disable=line-too-long
        self: SpsStation,
        start_bandpasses: Optional[bool] = None,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Reinitialise the station with overridable defaults.

        This runs the same sequence as Initialise, except that the tiles are
        re-initialised without reprogramming their FPGAs.

        :param start_bandpasses: whether to start the bandpasses after initialisation
            defaults to true. A json string adhering to the initialise schema:

            .. literalinclude:: /../../src/ska_low_mccs_spshw/schemas/station/SpsStation_Initialise.json
                    :language: json

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:
            >>> dp = tango.DeviceProxy("mccs/station/001")
            >>> dp.command_inout("Reinitialise")
        """  # noqa: E501, D202

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.initialise(
                start_bandpasses,
                force_reprogramming=False,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @stb.long_running_commands.long_running_command
    def SetChanneliserRounding(
        self: SpsStation, channeliser_rounding: list[int]
    ) -> stb.type_hints.TaskFunctionType:
        """
        Set the ChanneliserRounding to all Tiles in this Station.

        Number of LS bits dropped in each channeliser frequency channel.
        Valid values 0-7 Same value applies to all antennas and
        polarizations

        :param channeliser_rounding: list of 512 values, one per channel.
            this will apply to all Tiles in this station.
        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:
            >>> dp = tango.DeviceProxy("low-mccs/station/aavs3")
            >>> dp.command_inout("SetChanneliserRounding", np.array([2]*512))
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.set_channeliser_rounding(
                channeliser_rounding,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @stb.long_running_commands.long_running_command
    @stb.validators.validate_json_args
    def StartAcquisition(
        self: SpsStation, start_time: Optional[str] = None, delay: Optional[int] = None
    ) -> stb.type_hints.TaskFunctionType:
        """
        Start the acquisition synchronously for all tiles, checks for synchronisation.

        If a start time isn't given, it will default to 'now'.

        :param start_time: Start acquisition time in ISO9601 format
        :param delay: Optional delay in seconds before starting acquisition
        :return: A tuple containing a return code and a string message indicating
            status. The message is for information purpose only.

        :example:
            >>> dp = tango.DeviceProxy("mccs/station/001")
            >>> dp.command_inout("StartAcquisition", "20230101T12:34:55.000Z")
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.start_acquisition(
                start_time,
                delay,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @command(dtype_in="DevString", dtype_out="DevVarLongStringArray")
    @stb.long_running_commands.mark_long_running
    @stb.validators.validate_json_args
    def AcquireDataForCalibration(
        self: SpsStation,
        first_channel: int,
        last_channel: int,
        start_time: str | None = None,
        daq_mode: str = "TCC",
        nof_samples: int = 1835008,
    ) -> DevVarLongStringArrayType:
        """
        Start acquiring data for calibration.

        This is a long running command, but unlike the station's other LRCs it does
        not execute on the general lane of the task executor. An acquisition runs
        for as long as it takes the requested channels to arrive, and the station
        must stay available for other commands - notably Scan - throughout. It
        therefore executes on the calibration lane, and is reported through the
        usual LRC attributes alongside whatever else is executing. Abort aborts
        every lane, so it stops this too.

        A JSON string containing the keys:

        :param first_channel: the first channel to acquire, in the range 0-511
        :param last_channel: the last channel to acquire, in the range 0-511
        :param start_time: optional start acquisition time in ISO9601 format
            defaults to 'now'
        :param daq_mode: the DAQ mode to use for acquisition, either "TCC" or "DSS"
            defaults to "TCC"
        :param nof_samples: the number of samples to acquire
            defaults to 1835008 (corresponding to 1 subband of data at 8kHz resolution)

        :return: A tuple containing a return code and a string message indicating
            status. The message is for information purpose only.

        :example:
            >>> dp = tango.DeviceProxy("low-mccs/spsstation/ci-1")
            >>> argin = json.dumps({"first_channel": 64, "last_channel": 448})
            >>> dp.command_inout("AcquireDataForCalibration", argin)
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.acquire_data_for_calibration(
                first_channel,
                last_channel,
                start_time,
                daq_mode,
                nof_samples,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        command_id, task_callback = self.allocate_lrc("AcquireDataForCalibration")
        status, message = self.component_manager.submit_calibration_task(
            task, task_callback=task_callback
        )
        return cast(
            DevVarLongStringArrayType,
            self.convert_submission_result_to_lrc_return(command_id, status, message),
        )

    @stb.long_running_commands.long_running_command
    def ConfigureStationForCalibration(
        self: SpsStation,
        daq_config: str,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Configure the station for calibration.

        :param daq_config: a JSON string containing optional additions/overrides to
            default DAQ configuration.

        :return: A tuple containing a return code and a string message indicating
            status. The message is for information purpose only.

        :example:
            >>> dp = tango.DeviceProxy("low-mccs/spsstation/ci-1")
            >>> json_arg = json.dumps({"description" : "Calibration data for s8-2"})
            >>> dp.command_inout("ConfigureStationForCalibration", json_arg)
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            self.component_manager.configure_station_for_calibration(
                **json.loads(daq_config),
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @stb.long_running_commands.long_running_command
    @stb.validators.validate_json_args
    def TriggerAdcEqualisation(
        self: SpsStation,
        target_adc: float = 17.0,
        bias: float = 0.0,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Get the equalised ADC values.

        Getting the equalised values takes up to 20 seconds (to get an average to
        avoid spikes). So we trigger the collection and publish to dbmPowers

        A JSON string containing:

        :param target_adc: the expected average power received by antennas in ADU units.
            Has an input minimum of 0, but in code its limited to 4.2e-7
            (corresponds to the maxiumum output of 31.75 dB). There is no maximum
            value, however, 40 ADUs will result in 0 dB with no bias and 1600 ADUs
            will result in 0 dB with the maxiumum bias allowed of 32dB.
            Defaults to 17.
        :param bias: user specifed bias in dB added to the antenna preadu levels.
            Bias input value rounded as part of value sanitation and as a result
            it increases in steps of 0.25. Ranges from -32 to 32 with default 0.

        :return: A tuple containing a return code and a string message indicating
            status. The message is for information purpose only.

        :example:
            >>> dp = tango.DeviceProxy("mccs/station/001")
            >>> json_arg = json.dumps({"target_adc" : "18"})
            >>> dp.command_inout("TriggerAdcEqualisation", json_arg)
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            return self.component_manager.trigger_adc_equalisation(
                target_adc=target_adc,
                bias=bias,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @engineering_mode_required
    @stb.long_running_commands.long_running_command
    def SelfCheck(self: SpsStation) -> stb.type_hints.TaskFunctionType:
        """
        Run all the self-check tests once.

        :return: A tuple containing a return code and a string message indicating
            status. The message is for information purpose only.

        :example:
            >>> dp = tango.DeviceProxy("low-mccs/spsstation/aavs3")
            >>> dp.SelfCheck()
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            return self.component_manager.self_check(
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @engineering_mode_required
    @stb.long_running_commands.long_running_command
    @stb.validators.validate_json_args
    def RunTest(
        self: SpsStation,
        test_name: str,
        count: int = 1,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Run a self-check test an optional amount of times.

        A json-string containing a required 'test_name', and optional
            'count'

        :param test_name: the name of the test to run,
            should be one of the available tests in testList attribute.
        :param count: the number of times to run the test,
            defaults to 1 if not specified.

        :return: A tuple containing a return code and a string message indicating
            status. The message is for information purpose only.

        :example:
            >>> dp = tango.DeviceProxy("low-mccs/spsstation/aavs3")
            >>> dp.RunTest(json.dumps({"test_name" : "my_test", "count" : 5}))
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            return self.component_manager.run_test(
                count=count,
                test_name=test_name,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @command(
        dtype_in="DevString",
        dtype_out="DevString",
    )
    def DescribeTest(self: SpsStation, test_name: str) -> str:
        """
        Fetch the docstring of a given test.

        :param test_name: the name of the test you wish to fetch the details of.

        :returns: the docstring of a given test.
        """
        if test_name not in self.component_manager.test_list:
            return (
                f"{test_name} not in available tests: "
                f"{self.component_manager.test_list}"
            )

        return self.component_manager.describe_test(test_name)

    @command(dtype_out="DevVarLongStringArray")
    def UpdateStaticDelays(self: SpsStation) -> DevVarLongStringArrayType:
        """
        Update static delays from TelModel.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        """
        self.component_manager.static_delays = (
            self.component_manager._update_static_delays()
        )
        return ([ResultCode.OK], ["UpdateStaticDelays command completed OK"])

    @command(
        dtype_in="DevString",
        dtype_out="DevVarLongStringArray",
    )
    def SetLmcDownload(self: SpsStation, argin: str) -> DevVarLongStringArrayType:
        """
        Specify whether control data will be transmitted over 1G or 40G networks.

        :param argin: json dictionary with optional keywords:

            * mode - (string) '1G' or '10G' (Mandatory) (use '10G' for 40G also)
            * data_type - (string) Data type to configure (omit for all).
            * payload_length - (int) SPEAD payload length for channel data
            * destination_ip - (string) Destination IP.
            * source_port - (int) Source port for integrated data streams
            * destination_port - (int) Destination port for integrated data streams

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >> dp = tango.DeviceProxy("mccs/tile/01")
        >> dict = {"mode": "1G", "payload_length": 1024, "destination_ip": "10.0.1.23"}
        >> jstr = json.dumps(dict)
        >> dp.command_inout("SetLmcDownload", jstr)
        """
        params = json.loads(argin)
        mode = params.get("mode", "10G")

        if mode.upper() == "40G":
            mode = "10G"
        payload_length = params.get("payload_length", None)
        if payload_length is None:
            if mode in ("10g", "10G"):
                payload_length = 8192
            else:
                payload_length = 1024
        dst_ip = params.get("destination_ip", None)
        src_port = params.get("source_port", self.DEFAULT_CSP_SRC_PORT)
        dst_port = params.get("destination_port", self.DEFAULT_CSP_DST_PORT)
        data_type = params.get("data_type", None)

        return self.component_manager.set_lmc_download(
            mode=mode,
            data_type=data_type,
            payload_length=payload_length,
            dst_ip=dst_ip,
            src_port=src_port,
            dst_port=dst_port,
        )

    @command(
        dtype_in="DevString",
        dtype_out="DevVarLongStringArray",
    )
    def SetLmcIntegratedDownload(
        self: SpsStation, argin: str
    ) -> DevVarLongStringArrayType:
        """
        Configure link and size for integrated data packets, for all tiles.

        :param argin: json dictionary with optional keywords:

            * mode - (string) '1G' '10G' '40G' - default 40G
            * channel_payload_length - (int) SPEAD payload length for integrated
                 channel data
            * beam_payload_length - (int) SPEAD payload length for integrated beam data
            * destination_ip - (string) Destination IP
            * source_port - (int) Source port for integrated data streams
            * destination_port - (int) Destination port for integrated data streams

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dict = {"mode": "1G", "channel_payload_length":4,
                    "beam_payload_length": 1024, "destination_ip"="10.0.1.23"}
        >>> jstr = json.dumps(dict)
        >>> dp.command_inout("SetLmcIntegratedDownload", jstr)
        """
        params = json.loads(argin)
        mode: str = params.get("mode", "40G")

        channel_payload_length = params.get("channel_payload_length", 1024)
        beam_payload_length = params.get("beam_payload_length", 1024)
        dst_ip = params.get("destination_ip", None)
        src_port = params.get("source_port", self.DEFAULT_CSP_SRC_PORT)
        dst_port = params.get("destination_port", self.DEFAULT_CSP_DST_PORT)

        return self.component_manager.set_lmc_integrated_download(
            mode,
            channel_payload_length,
            beam_payload_length,
            dst_ip,
            src_port,
            dst_port,
        )

    @command(
        dtype_in="DevString",
        dtype_out="DevVarLongStringArray",
    )
    def SetCspIngest(self: SpsStation, argin: str) -> DevVarLongStringArrayType:
        """
        Configure link for beam data packets to CSP.

        :param argin: json dictionary with optional keywords:

            * destination_ip - (string) Destination IP
            * source_port - (int) Source port for integrated data streams
            * destination_port - (int) Destination port for integrated data streams

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dict = {"destination_ip"="10.0.1.23"}
        >>> jstr = json.dumps(dict)
        >>> dp.command_inout("SetCspIngest", jstr)
        """
        params = json.loads(argin)
        dst_ip = params.get("destination_ip", None)
        src_port = params.get("source_port", self.DEFAULT_CSP_SRC_PORT)
        dst_port = params.get("destination_port", self.DEFAULT_CSP_DST_PORT)

        return self.component_manager.set_csp_ingest(
            dst_ip,
            src_port,
            dst_port,
        )

    @command(
        dtype_out="DevVarLongStringArray",
    )
    def ResetCspIngest(self: SpsStation) -> DevVarLongStringArrayType:
        """
        Reset link for beam data packets to CSP to defaults.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        return self.component_manager.set_csp_ingest(
            dst_ip=self.CspIngestIp,
            src_port=self.DEFAULT_CSP_SRC_PORT,
            dst_port=self.DEFAULT_CSP_DST_PORT,
        )

    @command(
        dtype_in="DevVarLongArray",
        dtype_out="DevVarLongStringArray",
    )
    def SetBeamFormerTable(
        self: SpsStation, argin: list[int]
    ) -> DevVarLongStringArrayType:
        """
        Set the beamformer table which are going to be beamformed into each beam.

        region_array is defined as a flattened 2D array, for a maximum of 48 entries.
        Each entry corresponds to 8 consecutive frequency channels.
        This is equivalent to SetBeamFormerRegions, with a different way
        to specify the bandwidth of each spectral region.
        Input is consistent with the beamformerTable attribute

        :param argin: list of regions. Each region comprises:

        * start_channel - (int) region starting channel, must be even in range 0 to 510
        * beam_index - (int) beam used for this region with range 0 to 47
        * subarray_id - (int) Subarray
        * subarray_logical_channel - (int) logical channel # in the subarray
        * subarray_beam_id - (int) ID of the subarray beam
        * substation_id - (int) Substation
        * aperture_id:  ID of the aperture (station*100+substation?)

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :raises ValueError: if parameters are illegal or inconsistent

        :example:

        >>> regions = [[4, 0, 0, 0, 3, 1, 101], [26, 1, 0, 24, 4, 2, 102]]
        >>> input = list(itertools.chain.from_iterable(regions))
        >>> dp = tango.DeviceProxy("mccs/station/01")
        >>> dp.command_inout("SetBeamFormerTable", input)
        """
        if len(argin) < 7:
            self.logger.error("Insufficient parameters specified")
            raise ValueError("Insufficient parameters specified")
        if len(argin) > (48 * 7):
            self.logger.error("Too many channel groups specified")
            raise ValueError("Too many channel groups specified")
        if len(argin) % 7 != 0:
            self.logger.error(
                "Incomplete specification of region. Groups specified by 7 values"
            )
            raise ValueError("Incomplete specification of channel group")
        beamformer_table: list[list[int]] = []
        for i in range(0, len(argin), 7):
            group = argin[i : i + 7]  # noqa: E203
            start_channel = group[0]
            if start_channel % 2 != 0:
                self.logger.error("Start channel in group must be even")
                raise ValueError("Start channel in group must be even")
            beam_index = group[1]
            if beam_index < 0 or beam_index > 47:
                self.logger.error("Beam_index is out side of range 0-47")
                raise ValueError("Beam_index is out side of range 0-47")
            beamformer_table.append(group)
        return self.component_manager.set_beamformer_table(beamformer_table)

    @command(
        dtype_in="DevVarLongArray",
        dtype_out="DevVarLongStringArray",
    )
    def SetBeamFormerRegions(
        self: SpsStation, argin: list[int]
    ) -> DevVarLongStringArrayType:
        """
        Set the frequency regions which are going to be beamformed into each beam.

        region_array is defined as a flattened 2D array, for a maximum of 48 regions.
        Total number of channels must be <= 384.

        :param argin: list of regions. Each region comprises:

        * start_channel - (int) region starting channel, must be even in range 0 to 510
        * num_channels - (int) size of the region, must be a multiple of 8
        * beam_index - (int) beam used for this region with range 0 to 47
        * subarray_id - (int) Subarray
        * subarray_logical_channel - (int) logical channel # in the subarray
        * subarray_beam_id - (int) ID of the subarray beam
        * substation_id - (int) Substation
        * aperture_id:  ID of the aperture (station*100+substation?)

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :raises ValueError: if parameters are illegal or inconsistent

        :example:

        >>> regions = [[4, 24, 0, 0, 0, 3, 1, 101], [26, 40, 1, 0, 24, 4, 2, 102]]
        >>> input = list(itertools.chain.from_iterable(regions))
        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dp.command_inout("SetBeamFormerRegions", input)
        """
        if len(argin) < 8:
            self.logger.error("Insufficient parameters specified")
            raise ValueError("Insufficient parameters specified")
        if len(argin) > (48 * 8):
            self.logger.error("Too many regions specified")
            raise ValueError("Too many regions specified")
        if len(argin) % 8 != 0:
            self.logger.error(
                "Incomplete specification of region. Regions specified by 8 values"
            )
            raise ValueError("Incomplete specification of region")
        beamformer_table: list[list[int]] = []
        total_chan = 0
        for i in range(0, len(argin), 8):
            region = list(argin[i : i + 8])  # noqa: E203
            start_channel = region[0]
            if start_channel % 2 != 0:
                self.logger.error("Start channel in region must be even")
                raise ValueError("Start channel in region must be even")
            nchannels = region[1]
            if (nchannels % 8 != 0) or (nchannels == 0):
                self.logger.error("Nos. of channels in region must be multiple of 8")
                raise ValueError("Nos. of channels in region must be multiple of 8")
            beam_index = region[2]
            if beam_index < 0 or beam_index > 47:
                self.logger.error("Beam_index is out side of range 0-47")
                raise ValueError("Beam_index is out side of range 0-47")
            total_chan += nchannels
            if total_chan > 384:
                self.logger.error("Too many channels specified > 384")
                raise ValueError("Too many channels specified > 384")
            subarray_logical_channel = region[4]
            for channel_0 in range(start_channel, start_channel + nchannels, 8):
                entry = [channel_0] + region[2:8]
                entry[3] = subarray_logical_channel
                subarray_logical_channel = subarray_logical_channel + 8
                beamformer_table.append(entry)
        self.component_manager.beamformer_regions = np.reshape(
            np.pad(argin, (0, (48 * 8 - len(argin)))),
            (48, 8),
        )
        return self.component_manager.set_beamformer_table(beamformer_table)

    @command(
        dtype_in="DevVarDoubleArray",
        dtype_out="DevVarLongStringArray",
    )
    def LoadCalibrationCoefficients(
        self: SpsStation, argin: list[float]
    ) -> DevVarLongStringArrayType:
        """
        Load the calibration coefficients, but does not apply them.

        This is performed by apply_calibration.
        The calibration coefficients may include any rotation
        matrix (e.g. the parallactic angle), but do not include the geometric delay.

        :param argin: list comprises:

        * antenna - (int) is the antenna to which the coefficients will be applied.
        * calibration_coefficients - [array] a bidimensional complex array comprising
            calibration_coefficients[channel, polarization], with each element
            representing a normalized coefficient, with (1.0, 0.0) being the
            normal, expected response for an ideal antenna.

            * channel - (int) channel is the index specifying the channels at the
                              beamformer output, i.e. considering only those channels
                              actually processed and beam assignments.
            * polarization index ranges from 0 to 3.

                * 0: X polarization direct element
                * 1: X->Y polarization cross element
                * 2: Y->X polarization cross element
                * 3: Y polarization direct element

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        :raises ValueError: if parameters are illegal or inconsistent

        :example:

        >>> antenna = 2
        >>> complex_coefficients = [[complex(3.4, 1.2), complex(2.3, 4.1),
        >>>            complex(4.6, 8.2), complex(6.8, 2.4)]]*5
        >>> inp = list(itertools.chain.from_iterable(complex_coefficients))
        >>> out = ([v.real, v.imag] for v in inp]
        >>> coefficients = list(itertools.chain.from_iterable(out))
        >>> coefficients.insert(0, float(antenna))
        >>> input = list(itertools.chain.from_iterable(coefficients))
        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dp.command_inout("LoadCalibrationCoefficients", input)
        """
        if len(argin) < 9:
            self.logger.error("Insufficient calibration coefficients")
            raise ValueError("Insufficient calibration coefficients")
        if len(argin[1:]) % 8 != 0:
            self.logger.error(
                "Incomplete specification of coefficient. "
                "Needs 8 values (4 complex Jones) per channel"
            )
            raise ValueError("Incomplete specification of coefficient")

        self.component_manager.load_calibration_coefficients(argin)

        return ([ResultCode.OK], ["LoadCalibrationCoefficients command completed OK"])

    @stb.long_running_commands.long_running_command
    def LoadCalibrationCoefficientsForChannels(
        self: SpsStation, calibration_coefficients: list[float]
    ) -> stb.type_hints.TaskFunctionType:
        """
        Load the calibration coefficients, but does not apply them.

        This is performed by apply_calibration.
        The calibration coefficients may include any rotation
        matrix (e.g. the parallactic angle), but do not include the geometric delay.

        :param calibration_coefficients: list comprises:

        * first_channel - (int) is the first channel in the block of channels
            to which the coefficients will be applied.
        * calibration_coefficients - [array] a flatteded tridimensional complex
            array comprising calibration_coefficients[channel, antenna, pol],
            with each element representing a normalized coefficient, with
            (1.0, 0.0) being the normal, expected response for an ideal antenna.

            * channel - (int) channel is the index specifying the channels at the
                              beamformer output, i.e. considering only those
                              channels actually processed and beam assignments.

            * antenna - (int) antenna index ranging from 0 to 255, in
                              (tile, antenna) order

            * polarization index ranges from 0 to 3.

                * 0: X polarization direct element
                * 1: X->Y polarization cross element
                * 2: Y->X polarization cross element
                * 3: Y polarization direct element

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> first_channel = 8
        >>> complex_coefficients = [[complex(3.4, 1.2), complex(2.3, 4.1),
        >>>            complex(4.6, 8.2), complex(6.8, 2.4)]]*256*8
        >>> inp = list(itertools.chain.from_iterable(complex_coefficients))
        >>> out = ([v.real, v.imag] for v in inp]
        >>> coefficients = list(itertools.chain.from_iterable(out))
        >>> coefficients.insert(0, float(first_channel))
        >>> input = list(itertools.chain.from_iterable(coefficients))
        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dp.command_inout("LoadCalibrationCoefficientsForChannels", input)
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            return self.component_manager.load_calibration_coefficients_for_channels(
                calibration_coefficients,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @command(
        dtype_in="DevString",
        dtype_out="DevVarLongStringArray",
    )
    def ApplyCalibration(self: SpsStation, argin: str) -> DevVarLongStringArrayType:
        """
        Load the calibration coefficients at the specified time delay.

        :param argin: switch time, in ISO formatted time. Default: now

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dp.command_inout("ApplyCalibration", "")
        """
        switch_time = argin

        return self.component_manager.apply_calibration(switch_time)

    @command(
        dtype_in="DevVarDoubleArray",
        dtype_out="DevVarLongStringArray",
    )
    def LoadPointingDelays(
        self: SpsStation, argin: list[float]
    ) -> DevVarLongStringArrayType:
        """
        Set the pointing delay parameters of this Station's Tiles.

        :param argin: an array containing a beam index followed by
            pairs of antenna delays + delay rates, delay in seconds
            and the delay rate in seconds/second. In order of antenna EEP.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        :raises ValueError: if parameters are illegal or inconsistent

        :example:

        >>> # example delays: 256 values from -32 to +32 ns, rates = 0
        >>> delays = [step * 0.25e-9 for step in list(range(-128, 128))]
        >>> rates = [0.0]*256
        >>> beam = 0.0
        >>> dp = tango.DeviceProxy("mccs/station/01")
        >>> arg = [beam]
        >>> for i in range(256)
        >>>   arg.append(delays[i])
        >>>   arg.append(rates[i])
        >>> dp.command_inout("LoadPointingDelays", arg)
        """
        if len(argin) < 513:  # self._antennas_per_tile * 2 + 1:
            self.component_manager.logger.error("Insufficient parameters")
            raise ValueError("Insufficient parameters")
        beam_index = int(argin[0])
        if beam_index < 0 or beam_index > 47:
            self.component_manager.logger.error("Invalid beam index")
            raise ValueError("Invalid beam index")

        return self.component_manager.load_pointing_delays(argin)

    @command(
        dtype_in="DevString",
        dtype_out="DevVarLongStringArray",
    )
    def ApplyPointingDelays(self: SpsStation, argin: str) -> DevVarLongStringArrayType:
        """
        Set the pointing delay parameters of this Station's Tiles.

        :param argin: switch time, in ISO formatted time. Default: now

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/station/01")
        >>> time_string = switch time as ISO formatted time
        >>> dp.command_inout("ApplyPointingDelays", time_string)
        """
        return self.component_manager.apply_pointing_delays(argin)

    @stb.long_running_commands.long_running_command
    @stb.validators.validate_json_args
    def StartBeamformer(
        self: SpsStation,
        start_time: Optional[str] = None,
        duration: int = -1,
        channel_groups: Optional[list[int]] = None,
        scan_id: int = 0,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Start the beamformer at the specified time delay.

        NOTE: Supplying ``start_time`` is recommended. Transient station
        beamformer error spikes at startup are caused by non-synchronised TPM
        beamformer start (SKB-1397). Simultaneous starts avoid the issue.
        A start time 4 seconds in the future is typically sufficient for
        the request to arrive on the TPMs.

        A json dictionary with optional keywords:

        :param start_time: (str, ISO UTC time) start time
        :param duration: (int) if > 0 is a duration in seconds
               if < 0 run forever
        :param channel_groups: (list(int)) : list of channel groups to be started
               Command affects only beamformed channels for given groups
               Default: all channels
        :param scan_id: (int) The unique ID for the started scan. Default 0

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dict = {"StartTime": "2022-01-02T34:56:08.987Z", "Duration": 30.0}
        >>> jstr = json.dumps(dict)
        >>> dp.command_inout("StartBeamformer", jstr)
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            return self.component_manager.start_beamformer(
                start_time,
                duration,
                channel_groups,
                scan_id,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @stb.long_running_commands.long_running_command
    def StopBeamformer(self: SpsStation) -> stb.type_hints.TaskFunctionType:
        """
        Stop the beamformer for all channel groups.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dp.command_inout("StopBeamformer")
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            return self.component_manager.stop_beamformer(
                channel_groups=None,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @stb.long_running_commands.long_running_command
    @stb.validators.validate_json_args
    def StopBeamformerForChannels(
        self: SpsStation,
        channel_groups: Optional[list[int]] = None,
    ) -> stb.type_hints.TaskFunctionType:
        """
        Stop the beamformer for given channel groups.

        A json dictionary with optional keywords:

        :param channel_groups: (list(int)) : list of channel groups to be started
            Command affects only beamformed channels for given groups
            Default: all channels

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dict = {"channel_groups": [0,1,4] }
        >>> jstr = json.dumps(dict)
        >>> dp.command_inout("StopBeamformerForChannels", jstr)
        """

        def task(
            task_callback: stb.type_hints.TaskCallbackType,
            task_abort_event: threading.Event,
        ) -> None:
            return self.component_manager.stop_beamformer_for_channels(
                channel_groups=channel_groups,
                task_callback=task_callback,
                task_abort_event=task_abort_event,
            )

        return task

    @command(dtype_in="DevString", dtype_out="DevVarLongStringArray")
    @stb.validators.validate_json_args(schema=LoadScanId_SCHEMA)
    def LoadScanId(
        self: SpsStation,
        scan_id: int,
        channel_groups: list[int] | None = None,
    ) -> DevVarLongStringArrayType:
        """
        Set the scan ID for specified channel groups.

        :param scan_id: unique scan ID to assign to the channel groups,
        :param channel_groups: Channel groups to be affected, default all

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/station/01")
        >>> dict = {"channel_groups": [0,1,4,5], "scan_id": 12345603}
        >>> jstr = json.dumps(dict)
        >>> dp.command_inout("LoadScanId", jstr)
        """
        if channel_groups is None:
            channel_groups = list(range(48))
        return self.component_manager.load_scan_id(scan_id, channel_groups)

    @command(
        dtype_in="DevString",
        dtype_out="DevVarLongStringArray",
    )
    def ConfigureIntegratedChannelData(
        self: SpsStation, argin: str
    ) -> DevVarLongStringArrayType:
        """
        Configure and start the transmission of integrated channel data.

        Using the provided integration time, first channel and last channel.
        Data are sent continuously until the StopIntegratedData command is run.

        :param argin: json dictionary with optional keywords:

        * integration_time - (float) in seconds (default = 0.5)
        * first_channel - (int) default 0
        * last_channel - (int) default 511

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dict = {"integration_time": 0.2, "first_channel":0, "last_channel": 191}
        >>> jstr = json.dumps(dict)
        >>> dp.command_inout("ConfigureIntegratedChannelData", jstr)
        """
        params = json.loads(argin)
        integration_time = params.get("integration_time", 0.5)
        first_channel = params.get("first_channel", 0)
        last_channel = params.get("last_channel", 511)

        return self.component_manager.configure_integrated_channel_data(
            integration_time, first_channel, last_channel
        )

    @command(
        dtype_in="DevString",
        dtype_out="DevVarLongStringArray",
    )
    def ConfigureIntegratedBeamData(
        self: SpsStation, argin: str
    ) -> DevVarLongStringArrayType:
        """
        Configure the transmission of integrated beam data.

        Using the provided integration time, the first channel and the last channel.
        The data are sent continuously until the StopIntegratedData command is run.

        :param argin: json dictionary with optional keywords:

        * integration_time - (float) in seconds (default = 0.5)
        * first_channel - (int) default 0
        * last_channel - (int) default 191

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dict = {"integration_time": 0.2, "first_channel":0, "last_channel": 191}
        >>> jstr = json.dumps(dict)
        >>> dp.command_inout("ConfigureIntegratedBeamData", jstr)
        """
        params = json.loads(argin)
        integration_time = params.get("integration_time", 0.5)
        first_channel = params.get("first_channel", 0)
        last_channel = params.get("last_channel", 191)

        return self.component_manager.configure_integrated_beam_data(
            integration_time, first_channel, last_channel
        )

    @command(
        dtype_out="DevVarLongStringArray",
    )
    def StopIntegratedData(self: SpsStation) -> DevVarLongStringArrayType:
        """
        Stop the integrated  data.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.
        """
        return self.component_manager.stop_integrated_data()

    @command(
        dtype_in="DevString",
        dtype_out="DevVarLongStringArray",
    )
    def SendDataSamples(self: SpsStation, argin: str) -> DevVarLongStringArrayType:
        """
        Transmit a snapshot containing raw antenna data.

        :param argin: json dictionary with optional keywords:

        * data_type - type of snapshot data (mandatory): "raw", "channel",
                    "channel_continuous", "narrowband", "beam"
        * start_time - Time (UTC string) to start sending data. Default immediately
        * seconds - (float) Delay if timestamp is not specified. Default 0.2 seconds
        * force - (bool) Whether or not to cancel ongoing data requests.

        Depending on the data type:
        raw:

        * sync: bool: send synchronised samples for all antennas, vs. round robin
            larger snapshot from each antenna

        channel:

        * n_samples: Number of samples per channel, default 1024
        * first_channel - (int) first channel to send, default 0
        * last_channel - (int) last channel to send, default 511

        channel_continuous

        * channel_id - (int) channel_id (Mandatory)
        * n_samples -  (int) number of samples to send per packet, default 128

        narrowband:

        * frequency - (int) Sky frequency for band centre, in Hz (Mandatory)
        * round_bits - (int)  Specify whow many bits to round
        * n_samples -  (int) number of spectra to send

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :raises ValueError: if mandatory parameters are missing

        :example:

        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dict = {"data_type": "raw", "Sync":True, "Seconds": 0.2}
        >>> jstr = json.dumps(dict)
        >>> dp.command_inout("SendDataSamples", jstr)
        """
        params: dict = json.loads(argin)

        # Check for mandatory parameters and syntax.
        # argin is left as is and forwarded to tiles
        data_type = params.get("data_type", None)
        if data_type is None:
            self.component_manager.logger.error("data_type is a mandatory parameter")
            raise ValueError("data_type is a mandatory parameter")
        if data_type not in [
            "raw",
            "channel",
            "channel_continuous",
            "narrowband",
            "beam",
        ]:
            self.component_manager.logger.error("Invalid data_type specified")
            raise ValueError("Invalid data_type specified")
        if data_type == "channel_continuous":
            channel_id = params.get("channel_id", None)
            if channel_id is None:
                self.component_manager.logger.error(
                    "channel_id is a mandatory parameter"
                )
                raise ValueError("channel_id is a mandatory parameter")
            if channel_id < 1 or channel_id > 511:
                self.component_manager.logger.error(
                    "channel_id must be between 1 and 511"
                )
                raise ValueError("channel_id must be between 1 and 511")
        if data_type == "narrowband":
            frequency = params.get("frequency", None)
            if frequency is None:
                self.component_manager.logger.error(
                    "frequency is a mandatory parameter"
                )
                raise ValueError("frequency is a mandatory parameter")
            if frequency < 1e6 or frequency > 390e6:
                self.component_manager.logger.error(
                    "frequency must be between 1 and 390 MHz"
                )
                raise ValueError("frequency must be between 1 and 390 MHz")
        force = params.pop("force", False)
        argin = json.dumps(params)
        return self.component_manager.send_data_samples(argin, force=force)

    @command(
        dtype_out="DevVarLongStringArray",
    )
    def StopDataTransmission(self: SpsStation) -> DevVarLongStringArrayType:
        """
        Stop data transmission from board.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dp.command_inout("StopDataTransmission")
        """
        return self.component_manager.stop_data_transmission()

    @command(
        dtype_in="DevString",
        dtype_out="DevVarLongStringArray",
    )
    def ConfigureTestGenerator(
        self: SpsStation, argin: str
    ) -> DevVarLongStringArrayType:
        """
        Set the test signal generator.

        :param argin: json dictionary with keywords:

        * tone_frequency: first tone frequency, in Hz. The frequency
            is rounded to the resolution of the generator. If this
            is not specified, the tone generator is disabled.
        * tone_amplitude: peak tone amplitude, normalized to 31.875 ADC
            units. The amplitude is rounded to 1/8 ADC unit. Default
            is 1.0. A value of -1.0 keeps the previously set value.
        * tone_2_frequency: frequency for the second tone. Same
            as ToneFrequency.
        * tone_2_amplitude: peak tone amplitude for the second tone.
            Same as ToneAmplitude.
        * noise_amplitude: RMS amplitude of the pseudorandom Gaussian
            white noise, normalized to 26.03 ADC units.
        * pulse_frequency: frequency of the periodic pulse. A code
            in the range 0 to 7, corresponding to (16, 12, 8, 6, 4, 3, 2)
            times the ADC frame frequency.
        * pulse_amplitude: peak amplitude of the periodic pulse, normalized
            to 127 ADC units. Default is 1.0. A value of -1.0 keeps the
            previously set value.
        * set_time: time at which the generator is set, for synchronization
            among different TPMs. In UTC ISO format (string)
        * adc_channels: list of adc channels which will be substituted with
            the generated signal. 32 bit integer, with each bit representing
            an input channel. Default: all if at least 1 source is specified,
            none otherwises.

        :return: A tuple containing a return code and a string
            message indicating status. The message is for
            information purpose only.

        :example:

        >>> dp = tango.DeviceProxy("mccs/tile/01")
        >>> dict = {"tone_frequency": 150e6, "tone_amplitude": 0.1,
                "noise_amplitude": 0.9, "pulse_frequency": 7,
                "set_time": "2022-08-09T12:34:56.7Z"}
        >>> jstr = json.dumps(dict)
        >>> values = dp.command_inout("ConfigureTestGenerator", jstr)
        """
        return self.component_manager.configure_test_generator(argin)

    # -------------
    # Fast commands
    # -------------
    @command(dtype_in="DevString", dtype_out="DevBoolean")
    @stb.validators.validate_json_args
    def BeamformerRunningForChannels(
        self: SpsStation, channel_groups: list[int] | None = None
    ) -> bool:
        """
        Check whether the beamformer is running for the given channel groups.

        :param channel_groups: list of channel groups to check.
            If None, check all channel groups.

        * channel_groups - (list) List of channel groups

        :return: Whether the beamformer is running

        :example:

        >>> dp = tango.DeviceProxy("mccs/station/01")
        >>> dict = {"channel_groups": [0,1,4,5]}
        >>> jstr = json.dumps(dict)
        >>> running = dp.command_inout("BeamformerRunningForChannels", jstr)
        """
        return self.component_manager.beamformer_running_for_channels(
            channel_groups=channel_groups
        )


# ----------
# Run server
# ----------
def main(*args: str, **kwargs: str) -> int:  # pragma: no cover
    """
    Entry point for module.

    :param args: positional arguments
    :param kwargs: named arguments

    :return: exit code
    """
    return SpsStation.run_server(args=args or None, **kwargs)


if __name__ == "__main__":
    main()
