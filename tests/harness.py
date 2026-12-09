# -*- coding: utf-8 -*-
"""This module provides a flexible test harness for testing Tango devices."""

from __future__ import annotations

import os
import time
import unittest.mock
from types import TracebackType
from typing import TYPE_CHECKING, Any, Callable, Iterable

import tango
from ska_control_model import LoggingLevel, SimulationMode, TestMode
from ska_tango_testing.harness import TangoTestHarness, TangoTestHarnessContext
from tango.server import Device

if TYPE_CHECKING:
    from ska_low_mccs_spshw.subrack.subrack_simulator import SubrackSimulator

DEFAULT_STATION_LABEL = "ci-1"  # station 1 of cluster "ci"
# The CI deployment also has a station whose DAQs are real (not simulated).
# DAQ-centric functional tests fall back to this one when no label is given.
REAL_DAQ_STATION_LABEL = "real-daq-1"


def get_station_label(default: str = DEFAULT_STATION_LABEL) -> str:
    """
    Return the label of the station under test.

    The ``STATION_LABEL`` environment variable always takes precedence, so
    that the whole test suite targets the same station. The default only
    applies when it is unset, e.g. in the CI deployment, which hosts more
    than one station.

    :param default: the label to use when ``STATION_LABEL`` is not set.

    :return: the label of the station under test.
    """
    return os.environ.get("STATION_LABEL") or default


def get_facility_name() -> str:
    """
    Return the facility name for the WREN.

    :returns: The facility name

    """
    return "ci"


def get_cabinet_name() -> str:
    """
    Return the cabinet name for the WREN.

    :returns: The cabinet name

    """
    return "A1"


def get_sps_station_name(station_label: str | None = None) -> str:
    """
    Return the SPS station Tango device name.

    :param station_label: name of the station under test.
        Defaults to None, in which case the module default is used.

    :return: the SPS station Tango device name
    """
    return f"low-mccs/spsstation/{station_label or DEFAULT_STATION_LABEL}"


def get_subrack_name(subrack_id: int, station_label: str | None = None) -> str:
    """
    Construct the subrack Tango device name from its ID number.

    :param subrack_id: the ID number of the subrack in the station.
    :param station_label: name of the station under test.
        Defaults to None, in which case the module default is used.

    :return: the subrack Tango device name
    """
    return f"low-mccs/subrack/{station_label or DEFAULT_STATION_LABEL}-sr{subrack_id}"


def get_prototype_subrack_name(
    subrack_id: int, station_label: str | None = None
) -> str:
    """
    Construct the prototype subrack Tango device name from its ID number.

    :param subrack_id: the ID number of the subrack in the station.
    :param station_label: name of the station under test.
        Defaults to None, in which case the module default is used.

    :return: the prototype subrack Tango device name
    """
    label = station_label or DEFAULT_STATION_LABEL
    return f"low-mccs/prototypesubrack/{label}-sr{subrack_id}"


def get_pdu_name() -> str:
    """
    Construct the pdu Tango device name .

    :return: The pdu Tango device name.
    """
    return "low-mccs/pdu/ci-1"


def get_tile_name(tile_id: int, station_label: str | None = None) -> str:
    """
    Construct the tile Tango device name from its ID number.

    :param tile_id: the ID number of the tile in the station.
    :param station_label: name of the station under test.
        Defaults to None, in which case the module default is used.

    :return: the tile Tango device name
    """
    return f"low-mccs/tile/{station_label or DEFAULT_STATION_LABEL}-tpm{tile_id:02}"


def get_lmc_daq_name(station_label: str | None = None) -> str:
    """
    Construct the DAQ Tango device name from its ID number.

    :param station_label: name of the station under test.
        Defaults to None, in which case the module default is used.

    :return: the DAQ Tango device name
    """
    return f"low-mccs/daqreceiver/{station_label or DEFAULT_STATION_LABEL}"


def get_bandpass_daq_name(station_label: str | None = None) -> str:
    """
    Construct the DAQ Tango device name from its ID number.

    :param station_label: name of the station under test.
        Defaults to None, in which case the module default is used.

    :return: the DAQ Tango device name
    """
    return f"low-mccs/daqreceiver/{station_label or DEFAULT_STATION_LABEL}-bandpass"


def get_calibration_daq_name(station_label: str | None = None) -> str:
    """
    Construct the DAQ Tango device name from its ID number.

    :param station_label: name of the station under test.
        Defaults to None, in which case the module default is used.

    :return: the DAQ Tango device name
    """
    return f"low-mccs/daqreceiver/{station_label or DEFAULT_STATION_LABEL}-calibration"


def get_wren_name() -> str:
    """
    Construct the WREN Tango device name from its facility and cabinet.

    :return: the WREN Tango device name

    """
    facility = get_facility_name()
    cabinet = get_cabinet_name()
    return f"low-sat/endnode/{facility}-{cabinet}"


class SpsTangoTestHarnessContext:
    """Handle for the SPSHW test harness context."""

    def __init__(
        self: SpsTangoTestHarnessContext,
        tango_context: TangoTestHarnessContext,
        station_label: str,
        device_properties: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """
        Initialise a new instance.

        :param tango_context: handle for the underlying test harness
            context.
        :param station_label: name of the station under test.
        :param device_properties: the properties the harness started
            each device with, keyed by lower-case device name; empty or
            None if it started no devices, in which case properties are
            read from the Tango database of the deployment.
        """
        self._station_label = station_label
        self._tango_context = tango_context
        self._device_properties = device_properties or {}
        self._station_devices: dict[str, list[tango.DeviceProxy]] | None = None

    def get_station_devices(
        self: SpsTangoTestHarnessContext,
    ) -> dict[str, list[tango.DeviceProxy]]:
        """
        Get the devices of the station under test, by group.

        These are the devices the station is configured with: from the
        harness in a test context, or from the station's properties in
        a deployment. Proxies are created once and then reused.

        :returns: lists of device proxies, keyed by "Station", "Tiles",
            "Subracks" and "DAQs".
        """
        if self._station_devices is not None:
            return self._station_devices

        station_proxy = self.get_sps_station_device()
        station_name = get_sps_station_name(self._station_label)

        def _trls(property_name: str) -> list[str]:
            values = self.get_device_property(station_name, property_name)
            # Unset TRL properties read back as [], [""] or [" "]: skip those.
            return [trl for trl in values if trl.strip()]

        # A station has at most one DAQ of each kind.
        daq_trls = (
            _trls("LMCDaqTRL")[:1]
            + _trls("BandpassDaqTRL")[:1]
            + _trls("CalibrationDaqTRL")[:1]
        )
        self._station_devices = {
            "Station": [station_proxy],
            "Tiles": [self.get_device(trl) for trl in _trls("TileFQDNs")],
            "Subracks": [self.get_device(trl) for trl in _trls("SubrackFQDNs")],
            "DAQs": [self.get_device(trl) for trl in daq_trls],
        }
        return self._station_devices

    def get_device_property(
        self: SpsTangoTestHarnessContext, device_name: str, property_name: str
    ) -> list[str]:
        """
        Get a device property, as the Tango database would return it.

        A test context has no Tango database, so a client cannot read
        device properties from it. For a device the harness started,
        this returns the value the harness configured it with instead.
        Otherwise it reads the property from the database.

        :param device_name: the TRL of the device.
        :param property_name: the name of the property.

        :returns: the property's values as strings; empty if it is unset.
        """
        properties = self._device_properties.get(device_name.lower())
        if properties is None:
            return list(
                self.get_device(device_name)
                .get_property(property_name)
                .get(property_name, [])
            )
        if property_name not in properties:
            return []
        value = properties[property_name]
        # The database stores every property as a list of strings.
        values = value if isinstance(value, (list, tuple, range)) else [value]
        return [str(item) for item in values]

    def get_device(
        self: SpsTangoTestHarnessContext, device_name: str
    ) -> tango.DeviceProxy:
        """
        Get a proxy to any Tango device by name.

        In a true context (no devices added to the harness) this is a
        proxy resolved through the Tango database.

        :param device_name: the TRL of the device.

        :returns: a proxy to the Tango device.
        """
        return self._tango_context.get_device(device_name)

    def get_sps_station_device(self: SpsTangoTestHarnessContext) -> tango.DeviceProxy:
        """
        Get a proxy to the SPS station Tango device.

        :returns: a proxy to the SPS station Tango device.
        """
        return self._tango_context.get_device(get_sps_station_name(self._station_label))

    def get_subrack_device(
        self: SpsTangoTestHarnessContext, subrack_id: int
    ) -> tango.DeviceProxy:
        """
        Get a subrack Tango device by its ID number.

        :param subrack_id: the ID number of the subrack.

        :returns: a proxy to the subrack Tango device.
        """
        return self._tango_context.get_device(
            get_subrack_name(subrack_id, station_label=self._station_label)
        )

    def get_prototype_subrack_device(
        self: SpsTangoTestHarnessContext, subrack_id: int
    ) -> tango.DeviceProxy:
        """
        Get a prototype subrack Tango device by its ID number.

        :param subrack_id: the ID number of the subrack.

        :returns: a proxy to the prototype subrack Tango device.
        """
        return self._tango_context.get_device(
            get_prototype_subrack_name(subrack_id, station_label=self._station_label)
        )

    def get_subrack_address(
        self: SpsTangoTestHarnessContext, subrack_id: int
    ) -> tuple[str, int]:
        """
        Get the address of the subrack server.

        :param subrack_id: the ID number of this subrack instance.

        :returns: the address (hostname and port) of the DAQ server.
        """
        return self._tango_context.get_context(f"subrack_{subrack_id}")

    def get_pdu_device(
        self: SpsTangoTestHarnessContext,
    ) -> tango.DeviceProxy:
        """
        Get a pdu Tango device.

        :returns: a proxy to the tile Tango device.
        """
        return self._tango_context.get_device(get_pdu_name())

    def get_tile_device(
        self: SpsTangoTestHarnessContext, tile_id: int
    ) -> tango.DeviceProxy:
        """
        Get a tile Tango device by its ID number.

        :param tile_id: the ID number of the tile.

        :returns: a proxy to the tile Tango device.
        """
        return self._tango_context.get_device(
            get_tile_name(tile_id, station_label=self._station_label)
        )

    def get_daq_device(self: SpsTangoTestHarnessContext) -> tango.DeviceProxy:
        """
        Get the DAQ receiver Tango device.

        :raises RuntimeError: if the device fails to become ready.

        :returns: a proxy to the DAQ receiver Tango device.
        """
        device_name = get_lmc_daq_name(self._station_label)
        device_proxy = self._tango_context.get_device(device_name)

        # TODO: This should simply be
        #     return device_proxy
        # but sadly, when we test against a fresh k8s deployment,
        # the device is not actually ready to be tested
        # until many seconds after the readiness probe reports it to be ready.
        # This should be fixed in the k8s readiness probe,
        # but for now we have to check for readiness here.
        for sleep_time in [0, 1, 2, 4, 8, 15, 30, 60]:
            if sleep_time:
                print(f"Sleeping {sleep_time} second(s)...")
                time.sleep(sleep_time)
            try:
                if device_proxy.state() != tango.DevState.INIT:
                    return device_proxy
                print(f"Device {device_name} still initialising.")
            except tango.DevFailed as dev_failed:
                print(
                    f"Device {device_name} raised DevFailed on state() call:\n"
                    f"{repr(dev_failed)}."
                )
        raise RuntimeError(f"Device {device_name} failed readiness.")


class SpsTangoTestHarness:
    """A test harness for testing monitoring and control of SPS hardware."""

    def __init__(self: SpsTangoTestHarness, station_label: str | None = None) -> None:
        """
        Initialise a new test harness instance.

        :param station_label: name of the station under test.
            Defaults to None, in which case "ci-1" is used.
        """
        self._station_label = station_label or DEFAULT_STATION_LABEL
        self._tango_test_harness = TangoTestHarness()
        # Properties of every device added, keyed by lower-case name, so
        # the context can serve them without a Tango database.
        self._device_properties: dict[str, dict[str, Any]] = {}

    def _add_device(
        self: SpsTangoTestHarness,
        device_name: str,
        device_class: type[Device] | str,
        **properties: Any,
    ) -> None:
        """
        Add a device to the underlying harness, remembering its properties.

        :param device_name: the TRL of the device.
        :param device_class: the device class, or its name.
        :param properties: the device's properties.
        """
        self._device_properties[device_name.lower()] = properties
        self._tango_test_harness.add_device(device_name, device_class, **properties)

    def set_sps_station_device(  # pylint: disable=too-many-arguments
        self: SpsTangoTestHarness,
        sdn_first_interface: str = "10.0.0.152/25",
        sdn_gateway: str = "10.0.0.254",
        subrack_ids: Iterable[int] = range(1, 3),
        csp_ingest_ip: str = "0.0.0.0",
        tile_ids: Iterable[int] = range(1, 17),
        lmc_daq_trl: str = "",
        bandpass_daq_trl: str = "",
        calibration_daq_trl: str = "",
        wren_trl: str = "",
        logging_level: int = int(LoggingLevel.DEBUG),
        device_class: type[Device] | str = "ska_low_mccs_spshw.SpsStation",
    ) -> None:
        """
        Set the SPS station Tango device in the test harness.

        This test harness currently only permits one SPS station device.

        :param sdn_first_interface: the first interface in the block
            allocated to this station for science data
        :param sdn_gateway: the IP address of the SDN gateway
        :param subrack_ids: IDs of the subracks in this station.
        :param csp_ingest_ip: the IP address CSP ingests station beams on.
        :param tile_ids: IDS of the tiles in this station.
        :param lmc_daq_trl: TRL of this Station's LMC DAQ.
        :param bandpass_daq_trl: TRL of this Station's Bandpass DAQ.
        :param calibration_daq_trl: TRL of this Station's Calibration DAQ.
        :param wren_trl: TRL of this Station's WREN.
        :param logging_level: the Tango device's default logging level.
        :param device_class: The device class to use.
            This may be used to override the usual device class,
            for example with a patched subclass.
        """
        tile_trls = [
            get_tile_name(tile_id, station_label=self._station_label)
            for tile_id in tile_ids
        ]
        subrack_trls = [
            get_subrack_name(subrack_id, station_label=self._station_label)
            for subrack_id in subrack_ids
        ]
        self._add_device(
            get_sps_station_name(self._station_label),
            device_class,
            StationId=1,
            LMCDaqTRL=lmc_daq_trl,
            BandpassDaqTRL=bandpass_daq_trl,
            CalibrationDaqTRL=calibration_daq_trl,
            WRENTRL=wren_trl,
            TileFQDNs=tile_trls,
            SubrackFQDNs=subrack_trls,
            SdnFirstInterface=sdn_first_interface,
            SdnGateway=sdn_gateway,
            CspIngestIp=csp_ingest_ip,
            LoggingLevelDefault=logging_level,
        )

    def add_subrack_simulator(
        self: SpsTangoTestHarness,
        subrack_id: int,
        subrack_simulator: SubrackSimulator | None = None,
    ) -> None:
        """
        And a subrack simulator to the test harness.

        :param subrack_id: an ID number for the subrack.
        :param subrack_simulator: the subrack simulator to be added to
            the harness.
        """
        # Defer importing from ska_low_mccs_spshw
        # until we know we need to launch a subrack simulator to test against.
        # This ensures that we can use this harness to run tests against a real cluster,
        # from within a pod that does not have ska_low_mccs_spshw installed.
        # pylint: disable-next=import-outside-toplevel
        from ska_low_mccs_spshw.subrack.subrack_simulator_server import (
            SubrackServerContextManager,
        )

        self._tango_test_harness.add_context_manager(
            f"subrack_{subrack_id}",
            SubrackServerContextManager(subrack_simulator),
        )

    def add_subrack_device(  # pylint: disable=too-many-arguments, too-many-locals
        self: SpsTangoTestHarness,
        subrack_id: int,
        address: tuple[str, int] | None = None,
        update_rate: float = 1.0,
        command_update_rate: float = 15.0,
        logging_level: int = int(LoggingLevel.DEBUG),
        device_class: type[Device] | str = "ska_low_mccs_spshw.MccsSubrack",
        simulated_pdu: bool = True,
        use_attribute_for_health: bool = True,
        define_parent_trl: bool = True,
        filter_type: str | None = None,
        filter_max_samples: int = 5,
    ) -> None:
        """
        Add a subrack Tango device to the test harness.

        :param subrack_id: An ID number for the subrack.
        :param address: address of the subrack to be
            monitored and controlled by this Tango device.
            It is a tuple of hostname or IP address, and port.
        :param update_rate: How often to update monitored attributes.
        :param command_update_rate: How often to poll command-style data
            such as health status.
        :param logging_level: the Tango device's default logging level.
        :param device_class: The device class to use.
            This may be used to override the usual device class,
            for example with a patched subclass.
        :param simulated_pdu: if the subrack has a simulated pdu
        :param use_attribute_for_health: True if we want to
            use this new feature.
        :param define_parent_trl: True if we want to define the parentTRL.
            you may want to disable for unittests.
        :param filter_type: The type of filter to use for TPM attributes
        :param filter_max_samples: Maximum number of samples in filter buffer
        """
        port: Callable[[dict[str, Any]], int] | int  # for the type checker

        if address is None:
            server_id = f"subrack_{subrack_id}"

            host = "localhost"

            def port(context: dict[str, Any]) -> int:
                return context[server_id][1]

        else:
            host, port = address

        optional_properties = {}
        if define_parent_trl:
            optional_properties.update(
                {"ParentTRL": get_sps_station_name(self._station_label)}
            )

        self._add_device(
            get_subrack_name(subrack_id, station_label=self._station_label),
            device_class,
            SubrackIp=host,
            SubrackPort=port,
            UpdateRate=update_rate,
            CommandUpdateRate=command_update_rate,
            LoggingLevelDefault=logging_level,
            UseAttributesForHealth=use_attribute_for_health,
            AttributeFilterType=filter_type,
            AttributeFilterMaxSamples=filter_max_samples,
            Simulated_PDU=simulated_pdu,
            PduTrl=get_pdu_name(),
            PowerMarshallerTrl="low-mccs/powermarshaller/powermarshaller",
            **optional_properties,
        )

    # pylint: disable-next=too-many-arguments, too-many-locals
    def add_prototype_subrack_device(
        self: SpsTangoTestHarness,
        subrack_id: int,
        address: tuple[str, int] | None = None,
        update_rate: float = 1.0,
        logging_level: int = int(LoggingLevel.DEBUG),
        device_class: type[Device] | str = "ska_low_mccs_spshw.MccsPrototypeSubrack",
        filter_type: str = "none",
        filter_max_samples: int = 5,
        max_fan_errors: int = 5,
        max_fan_rpm_delta: int = 25,
        device_name: str | None = None,
        define_parent_trl: bool = False,
        pdu_trl: str | None = None,
        pdu_ports: list[int] | None = None,
    ) -> None:
        """
        Add a prototype subrack Tango device to the test harness.

        :param subrack_id: An ID number for the subrack.
        :param address: address of the subrack to be monitored by this Tango
            device. It is a tuple of hostname or IP address, and port. Defaults
            to None, in which case the address of the subrack simulator added
            under the same ID number is used.
        :param update_rate: How often to poll the subrack, in seconds.
        :param logging_level: the Tango device's default logging level.
        :param device_class: The device class to use.
            This may be used to override the usual device class,
            for example with a patched subclass.
        :param filter_type: The type of filter to use for TPM attributes.
        :param filter_max_samples: Maximum number of samples in filter buffer.
        :param max_fan_errors: How many consecutive bad fan rpm estimates to
            replace, per fan.
        :param max_fan_rpm_delta: The tolerance, as a percentage of the maximum
            fan speed, outside which a fan rpm estimate counts as bad.
        :param device_name: The Tango device name to serve the device at.
            Defaults to None, in which case the prototype subrack name is
            used. Pass the subrack name to stand the device in for
            ``MccsSubrack``.
        :param define_parent_trl: True to make the SPS station the parent
            that the device inherits its modes from.
        :param pdu_trl: The TRL of the PDU that feeds the subrack. Defaults to
            None, in which case the device follows no PDU.
        :param pdu_ports: The PDU ports that feed the subrack. Defaults to
            None, in which case the device follows no PDU.
        """
        port: Callable[[dict[str, Any]], int] | int  # for the type checker

        if address is None:
            server_id = f"subrack_{subrack_id}"

            host = "localhost"

            def port(context: dict[str, Any]) -> int:
                return context[server_id][1]

        else:
            host, port = address

        optional_properties: dict[str, Any] = {}
        if define_parent_trl:
            optional_properties.update(
                {"ParentTRL": get_sps_station_name(self._station_label)}
            )
        if pdu_trl is not None:
            optional_properties["PduTrl"] = pdu_trl
        if pdu_ports is not None:
            optional_properties["PduPorts"] = pdu_ports

        self._add_device(
            device_name
            or get_prototype_subrack_name(
                subrack_id, station_label=self._station_label
            ),
            device_class,
            SubrackIp=host,
            SubrackPort=port,
            UpdateRate=update_rate,
            LoggingLevelDefault=logging_level,
            AttributeFilterType=filter_type,
            AttributeFilterMaxSamples=filter_max_samples,
            MaxFanErrors=max_fan_errors,
            MaxFanRpmDelta=max_fan_rpm_delta,
            **optional_properties,
        )

    def add_power_marshaller_device(self: SpsTangoTestHarness) -> None:
        """Add power marshaller device."""
        self._add_device(
            "low-mccs/powermarshaller/powermarshaller",
            "ska_low_mccs_spshw.PowerMarshaller",
            LoggingLevelDefault=5,
        )

    def add_pdu_device(  # pylint: disable=too-many-arguments
        self: SpsTangoTestHarness,
        model: str,
        host: str,
        v2_community: str,
        logging_level: int = int(LoggingLevel.DEBUG),
        device_class: type[Device] | str = "ska_low_mccs_spshw.MccsPdu",
        define_parent_trl: bool = False,
        port: int | None = None,
        update_rate: float | None = None,
    ) -> None:
        """
        Add a pdu Tango device to the test harness.

        :param model: The type of pdu device.
        :param host: the host address of the pdu
        :param v2_community: type of v2_community
        :param logging_level: the Tango device's default logging level.
        :param device_class: The device class to use.
            This may be used to override the usual device class,
            for example with a patched subclass.
        :param define_parent_trl: True if we want to define the parentTRL.
            you may want to disable for unittests.
        :param port: the SNMP port of the pdu. Defaults to None, in which
            case the device default is used.
        :param update_rate: How often to poll the pdu, in seconds. Defaults
            to None, in which case the device default is used.
        """
        optional_properties: dict[str, Any] = {}
        if define_parent_trl:
            optional_properties.update(
                {"ParentTRL": get_sps_station_name(self._station_label)}
            )
        if port is not None:
            optional_properties["Port"] = port
        if update_rate is not None:
            optional_properties["UpdateRate"] = update_rate

        self._add_device(
            get_pdu_name(),
            device_class,
            Model=model,
            Host=host,
            V2Community=v2_community,
            LoggingLevelDefault=logging_level,
            **optional_properties,
        )

    def add_mock_subrack_device(
        self: SpsTangoTestHarness,
        subrack_id: int,
        mock: unittest.mock.Mock,
    ) -> None:
        """
        Add a mock subrack Tango device to this test harness.

        :param subrack_id: An ID number for the mock subrack.
        :param mock: the mock to be used as a mock subrack device.
        """
        self._tango_test_harness.add_mock_device(
            get_subrack_name(subrack_id, station_label=self._station_label), mock
        )

    def add_mock_station_device(
        self: SpsTangoTestHarness,
        mock: unittest.mock.Mock,
    ) -> None:
        """
        Add a mock spsstation Tango device to this test harness.

        :param mock: the mock to be used as a mock station device.
        """
        self._tango_test_harness.add_mock_device(
            get_sps_station_name(self._station_label), mock
        )

    def add_tile_device(  # pylint: disable=too-many-arguments
        self: SpsTangoTestHarness,
        tile_id: int,
        subrack_id: int = 1,
        subrack_bay: int = 1,
        logging_level: int = int(LoggingLevel.DEBUG),
        device_class: type[Device] | str = "ska_low_mccs_spshw.MccsTile",
        use_attributes_for_health: bool = False,
        define_parent_trl: bool = True,
        logical_tile_id: int | None = None,
    ) -> None:
        """
        Add a tile Tango device to the test harness.

        :param tile_id: ID number of the tile.
        :param subrack_id: ID number of this tile's subrack.
        :param subrack_bay: the bay position of this tile in the subrack.
        :param logging_level: the Tango device's default logging level.
        :param device_class: The device class to use.
            This may be used to override the usual device class,
            for example with a patched subclass.
        :param use_attributes_for_health: True to use new healthModel.
        :param define_parent_trl: True if we want to define the parentTRL.
            you may want to disable for unittests.
        :param logical_tile_id: the tile's position in its station's
            ``TileFQDNs``, which the station expects as its
            ``logicalTileId`` (deployments number them from 0). Defaults
            to ``tile_id``.
        """
        optional_properties = {}
        if define_parent_trl:
            optional_properties.update(
                {"ParentTRL": get_sps_station_name(self._station_label)}
            )
        self._add_device(
            get_tile_name(tile_id, station_label=self._station_label),
            device_class,
            TileId=tile_id if logical_tile_id is None else logical_tile_id,
            SimulationConfig=int(SimulationMode.TRUE),
            TestConfig=int(TestMode.TEST),
            SubrackFQDN=get_subrack_name(subrack_id, station_label=self._station_label),
            SubrackBay=subrack_bay,
            AntennasPerTile=8,
            LoggingLevelDefault=logging_level,
            TpmIp="10.0.10.201",
            TpmCpldPort=10000,
            TpmVersion="tpm_v1_6",
            PollRate=0.01,
            HardwareVersion="v1.6.7a",
            BiosVersion="0.5.0",
            PreAduFitted=[True, True],
            UseAttributesForHealth=use_attributes_for_health,
            **optional_properties,
        )

    def add_mock_tile_device(
        self: SpsTangoTestHarness,
        tile_id: int,
        mock: unittest.mock.Mock,
    ) -> None:
        """
        Add a mock tile Tango device to this test harness.

        :param tile_id: An ID number for the mock tile.
        :param mock: the mock to be used as a mock tile device.
        """
        self._tango_test_harness.add_mock_device(
            get_tile_name(tile_id, station_label=self._station_label), mock
        )

    def add_mock_lmc_daq_device(
        self: SpsTangoTestHarness,
        mock: unittest.mock.Mock,
        bandpass: bool = False,
    ) -> None:
        """
        Add a mock daq Tango device to this test harness.

        :param mock: the mock to be used as a mock daq device.
        :param bandpass: whether this is a bandpass DAQ.
        """
        self._tango_test_harness.add_mock_device(
            get_lmc_daq_name(self._station_label), mock
        )

    def add_mock_bandpass_daq_device(
        self: SpsTangoTestHarness,
        mock: unittest.mock.Mock,
        bandpass: bool = False,
    ) -> None:
        """
        Add a mock daq Tango device to this test harness.

        :param mock: the mock to be used as a mock daq device.
        :param bandpass: whether this is a bandpass DAQ.
        """
        self._tango_test_harness.add_mock_device(
            get_bandpass_daq_name(self._station_label), mock
        )

    def add_mock_calibration_daq_device(
        self: SpsTangoTestHarness,
        mock: unittest.mock.Mock,
    ) -> None:
        """
        Add a mock daq Tango device to this test harness.

        :param mock: the mock to be used as a mock daq device.
        """
        self._tango_test_harness.add_mock_device(
            get_calibration_daq_name(self._station_label), mock
        )

    def add_mock_wren_device(
        self: SpsTangoTestHarness,
        mock: unittest.mock.Mock,
    ) -> None:
        """
        Add a mock WREN Tango device to this test harness.

        :param mock: the mock to be used as a mock WREN device.
        """
        self._tango_test_harness.add_mock_device(get_wren_name(), mock)

    def __enter__(
        self: SpsTangoTestHarness,
    ) -> SpsTangoTestHarnessContext:
        """
        Enter the context.

        :return: the entered context.
        """
        return SpsTangoTestHarnessContext(
            self._tango_test_harness.__enter__(),
            self._station_label,
            self._device_properties,
        )

    def __exit__(
        self: SpsTangoTestHarness,
        exc_type: type[BaseException] | None,
        exception: BaseException | None,
        trace: TracebackType | None,
    ) -> bool | None:
        """
        Exit the context.

        :param exc_type: the type of exception thrown in the with block,
            if any.
        :param exception: the exception thrown in the with block, if
            any.
        :param trace: the exception traceback, if any,

        :return: whether the exception (if any) has been fully handled
            by this method and should be swallowed i.e. not re-
            raised
        """
        return self._tango_test_harness.__exit__(exc_type, exception, trace)
