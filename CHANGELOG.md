# Version History

## Unreleased

* [THORN-827] Add `powerSupplyPowerTotal` and `powerSupplyCurrentTotal` (the sums over the PSUs) to health on MccsSubrack and MccsPrototypeSubrack. The chart sets their limits to warning 1200 W / alarm 2400 W and warning 100 A / alarm 200 A, so a load that one PSU could not carry alone is flagged. The per-PSU output power limits are unchanged.
* [THORN-713] Added sphinx-last-updated-by-git and changelog to RtD

## 20.0.0

* [THORN-494] SpsStation `pointingDelays` is now in EEP antenna order, the same order as the `LoadPointingDelays` argument. It used to be in TPM order. MccsStation can now compare the readback with the delays it sent and convert it to a sky position. Antennas with no mapping are NaN. Each MccsTile `pointingDelays` attribute is still in TPM order.
* [THORN-494] The MccsTile and SpsStation `pointingDelays` timestamp is now the time the firmware loads those delays, which may still be in the future. MccsTile reads the firmware `beamf_fd.load_time` register before and after the delay table, and only publishes the delays when both reads agree and the delays have been applied. Otherwise the attribute keeps its last value. MccsTile reads its pointing delays back after each `ApplyPointingDelays` and once per poll cycle, so each tile publishes every delay set it applies, at any pointing update rate. SpsStation publishes `pointingDelays` once every tile with delays has read back the same set, with the latest tile load time. Tile load times up to 0.5 s apart count as one set, because an immediate `ApplyPointingDelays` loads each tile at its own current frame. The delays are not moved to a common time, so the readback of an immediate set is slightly off for the tiles that loaded first. This needs ska-low-mccs-common with timestamped change event callbacks.
* [THORN-494] New MccsTile `acquisitionStartTime` attribute. It is the UTC time at which the tile started acquisition, read from the firmware `sync_time_actual_val` register. It can be later than `fpgaReferenceTime`, which is the global sync time. The value is invalid until acquisition starts. This needs ska-low-sps-tpm-api 5.4.0.
* [THORN-553] Fix stressed_tiles fixture use
* [THORN-838] SpsStation `daqPath` now reports the directory of the DAQ that calibration uses. This is the Calibration DAQ if `CalibrationDaqTRL` is set, else the LMC DAQ. It used to always read the LMC DAQ, so a station with a Calibration DAQ reported ".". The station calibrator then failed to store the path of every sweep after the first, because `path_to_data` is unique in the calibration store.
* [THORN-357] `sonar-scan` now runs automatically on `main` only (manual elsewhere). Fixed the SonarQube config and applied some trivial code fixes for some issues found by sonarqube.
* [THORN-831] Fix WREN simulator deployment for testing
* [THORN-793] Fix attribute converters to handle None
* [THORN-672] Use unsigned Tango types for MccsTile health counters that could overflow `DevShort` (maximum 32767). The firmware registers behind them are 16-bit or 32-bit unsigned counters.
  * `DevShort` to `DevUShort`: `dsp_station_beamf_ddr_parity_error_count_fpga0`, `dsp_station_beamf_ddr_parity_error_count_fpga1`, `dsp_station_beamf_discarded_or_flagged_packet_count_fpga0` and `dsp_station_beamf_discarded_or_flagged_packet_count_fpga1`.
  * `DevShort` to `DevULong`: `io_udp_interface_crc_error_count_fpga0` and `io_udp_interface_crc_error_count_fpga1`.
  * `DevShort` spectrum to `DevULong` spectrum: `io_udp_interface_bip_error_count_fpga0`, `io_udp_interface_bip_error_count_fpga1`, `io_udp_interface_decode_error_count_fpga0` and `io_udp_interface_decode_error_count_fpga1`.
* [THORN-824] Build a slim runtime image on ska-python 1.1.5.
* [THORN-824] Remove runtime dependencies that SPSHW does not use, among them ska-low-mccs-daq, matplotlib, pyqt5, mongoengine and scapy.
* [THORN-824] Update fastapi to 0.162.5, uvicorn to 0.54.0 and httpx to 0.28.1 to fix advisories.
* [THORN-824] Update black to 26.10.1, pylint to 4.1.5, pytest to 9.1.1 and pytest-bdd to 7.3.0 to fix advisories.

## 19.0.0

* [SKB-1699] Bump TPM firmware from 12.0.0 to 13.1.0. Drop support for TPMs with BIOS older than 1.0.0, which loaded firmware 10.0.0.
* [SKB-1699] Remove the SpsStation and MccsTile `globalReferenceTime` attributes, and the `global_reference_time` arguments of SpsStation `ReInitialise` and MccsTile `StartAcquisition`. Firmware 13.0.0 and later counts frames from the TAI2000 epoch.
* [SKB-1699] MccsTile always starts acquisition at the end of initialisation, so `On` and `Initialise` take a tile to `Synchronised`. SpsStation waits for all tiles to reach `Synchronised`.
* [SKB-1699] Remove SpsStation `timeToFrameCounterWrap`. Firmware 13.0.0 counts frames from TAI2000 and does not wrap until about 2077.
* [SKB-1699] MccsTile `currentFrame` is now `DevLong64`, because firmware 13.0.0 counts frames from the TAI2000 epoch.
* [SKB-1699] Update ska-low-mccs-daq from 9.0.3 to 10.2.2. Firmware 13.1.0 sends the 51-bit LMC SPEAD timestamp header, which DAQ 10.1.0 and later can decode. DAQ 9.0.3 logged "Unknown item 0x00001028" for every packet and lost correlator data.
* [SKB-1699] The tile simulator now sends its station ID in the SPEAD headers. It used to send station 0, so DAQ 10.2.0 and later put `receivingDataForStation` in ALARM and reported FAILED health.

## 18.1.0

* [SKB-1579] Optimisations and logs.
  * The "lock held for" warning, logged when the hardware lock is held for longer than half `DefaultLockTimeout`, now splits the time into CPU, run-queue (node CPU contention), blocked (GIL or TPM I/O) and lock-wait time.
  * Bump tpm-api 5.0.1 -> 5.3.1 (<https://gitlab.com/ska-telescope/ska-low-sps-tpm/ska-low-sps-tpm-api/-/releases/5.3.1>). Optimisation to polled methods, expect decrease CPU demand and increase speed.
* [THORN-727] The prototype subrack powers itself on and off through the PDU ports named by its `PduTrl` and `PduPorts` properties. Without both properties it rejects `On` and `Off`.
  * `On` switches every port on, then waits up to 30 s for the PDU to report every port on.
  * `Off` first shuts the SMM down with `poweroff_subrack` and waits for it to leave the network, then switches every port off and waits up to 30 s for the PDU to report every port off. The shutdown is skipped when the ports are already off.
  * When the board does not answer and every port is off, the subrack reports `OFF` and its TPMs report `NO_SUPPLY`.
* [THORN-819] Upload pod logs with the soak test.
* [THORN-791] Fix AttributeErrors in pduPortStates, pduPortCurrents, pduPortVoltages.
  * There was an index error 1-based system but indexing with zero.
  * Enlogic does not have pduPort{}Voltage attribute.
  * attributes return [] instead of None.
* [THORN-728] On the new health model, SpsStation `healthReport` now has a `details` key. It gives a reason and a remedy for each health source that is not OK: the station's own checks, tiles, subracks and WREN.
* [THORN-723] Added new health checks for spsstation that check the beamformer daisy chain, verifying
  each tile's admin mode, programming state and data routing including csp ingest.
* [THORN-813] Fix prototype subrack feature flag for deployments not using the command `spshw`.
* [THORN-813] Prototype subrack only sets fan speeds for fan pairs that the poll reads in `AUTO`.
* [THORN-812] Update PyTango to 10.3.2.
* [THORN-690] Use MccsCommandProxy to listen for the real result of a
subrack's On() command during SpsStation's power-on sequence, instead of
firing it and forgetting the reply. A rejected/failed On() (e.g. because a
subrack is administratively OFFLINE) now fails fast instead of causing a
blind 180s timeout.
* [THORN-802] Updated thresholds for every TPM attribute which the new SPS thresholds give. No new attrbutes have thresholds, but many have been updated.
* [THORN-615] The OK results of MccsTile ApplyCalibration and ApplyPointingDelays now say when the switch occurs (immediately, at a given frame, or in a number of frames with the time in seconds).
* [THORN-615] MccsTile time validation errors now include the requested time. This applies to "Time too early" from SendDataSamples, StartBeamformer, ApplyCalibration, ApplyPointingDelays and ConfigureTestGenerator, and to "Invalid time" from StartAcquisition and ConfigureTestGenerator.

## 18.0.0

* [THORN-757] bump TPM API to 5.0.1.
  * timing_pps_present: previously mapped to status now maps to present
  * timing_pps_period introduced as new monitoring point from TPM API
* [THORN-791] MccsSubrack `pduHealth` is now a `HealthState` enum, not a string. Reading it used to fail with "TypeError: can't translate python object to C char*", because the PDU's `healthState` enum was passed to a string attribute.
* [THORN-757] Rename `MccsTile` Tango attributes used for monitoring TPM health, using the convention of the full TPM API path with the leading category (`temperatures_`, `voltages_`, `currents_`, `alarms_`, `adcs_`, `timing_`, `io_`, `dsp_`). The mapping of attributes to monitoring points is in the MccsTile health page of the documentation.
  * `src/ska_low_mccs_spshw/tile/tile_device.py`:
    * Renamed the attributes, and updated the signal maps, `attribute_monitoring_point_map` and the attributes excluded from health to match.
    * FPGA numbering now follows the TPM API: `fpga1Temperature` -> `temperatures_fpga0`, `fpga2Temperature` -> `temperatures_fpga1`.
    * Renamed `ppsDelay` -> `timing_pps_delay` and `ppsDrift` -> `timing_pps_drift`.
    * Corrected the `ppsDrift_signal` type from `list[int]` to `int`, matching the `DevLong` attribute.
    * Renamed the `AttrSignal`s backing the renamed attributes to `<attribute_name>_signal` (e.g. `fpga0_temperature_signal` -> `temperatures_fpga0_signal`), and updated the signal maps and `tests/unit/tile/test_tile_device.py` to match.
  * `src/ska_low_mccs_spshw/station/station_health_rules.py`: pps delay spread health reports now refer to `timing_pps_delay`.
  * `src/ska_low_mccs_spshw/station/station_component_manager.py`: `_TileProxy` subscriptions and the `SpsStation` tile attribute caches now use the new temperature, PPS and beamformer flagged count names.
  * `charts/ska-low-mccs-spshw/values.yaml`: renamed the `MccsTile` alarm and warning threshold properties.
  * `charts/ska-low-mccs-spshw/data/eda-config.yaml`:
    * Renamed `MccsTile` attributes with updated names.
    * Corrected entries left outdated by [THORN-656]: `fpga0_data_router_status` and `fpga1_data_router_status`, and `f2f_soft_errors`, `f2f_hard_errors`, `f2f_pll_lock_status` and `f2f_pll_counter`, which are now split per FPGA.
    * Removed `lane_status`, which no longer exists.
  * `tests/unit/charts/test_eda_config.py`: new unit test that every `MccsTile` attribute in the EDA config exists on the device.
  * `tests/data/default_values.yaml`
    * renamed the threshold properties to match `values.yaml`.
    * deleted deprecated `voltageMon`
  * `tests/test_tools.py`: updated `TileWrapper` read-only attributes to the new names, replaced entries that no longer existed with their per-FPGA attributes, and removed `lane_status`.
  * `tests/unit`, `tests/integration` and `tests/functional`: updated to the new attribute names, including the attributes excluded from bulk attribute reads.
  * `docs/src/reference/tile_health.rst`, `docs/src/reference/tile_device_methods.rst`, `docs/src/api/tile/tile_device_class_diagram.uml`: updated to the new attribute names.
* [THORN-802] MccsPrototypeSubrack exposes every SMM monitoring point that the SPS thresholds give a limit or an expected value for.
  * 14 new attributes have limits in the chart and feed health.
    * SMM `boardPower`, `boardMaxPower` and `boardPllTemperature`.
    * PLL counters `boardApllUnlockCount`, `boardDpllUnlockCount` and `boardSysclkEventCount`.
    * PSU `powerSupplyFanSpeedsRpm`, `powerSupplyFetTemperatures` and `powerSupplyInletTemperatures`.
    * Peak hold values `internalVoltagesPOWERINMIN`, `internalVoltagesPOWERINMAX`, `tpmMinVoltages`, `tpmMaxVoltages` and `tpmMaxPowers`.
  * 27 new attributes report status values and do not feed health.
    * PLL, PPS and REF `pllSource`, `ppsPresent`, `ppsFaultCount`, `ppsPhase`, `ppsPhaseStdev`, `ppsPhaseOutliers`, `refPresent` and `refFaultCount`.
    * SMM `backplanePowerGood` and `cpldPings`.
    * PSU `powerSupplyBusy`, `powerSupplyOff` and `powerSupplyPowerGood`.
    * PSU faults `powerSupplyCmlFaults`, `powerSupplyFanFaults`, `powerSupplyInputFaults`, `powerSupplyIoutFaults`, `powerSupplyIoutOcFaults`, `powerSupplyTempFaults`, `powerSupplyVinUvFaults`, `powerSupplyVoutFaults`, `powerSupplyVoutOvFaults`, `powerSupplyOtherFaults` and `powerSupplyUnknownFaults`.
    * TPM slot `tpmFaults`, `tpmPings` and `tpmSinglewire`.
  * An element that the board reports as None, such as a powered off TPM bay, reads as NaN or False, so it does not fail the health. A point the board omits entirely reads as invalid. The health recorder is built after the first poll that reads the board info, and rebuilt when the BIOS version changes, because API 1.6.0 has no peak hold values or PLL counters and those attributes do not feed its health. The simulator now reports SMM power, the SMM PLL temperature, slot singlewire status and PSU fan speeds in rpm.
* [THORN-802] MccsPrototypeSubrack sets every backplane fan to MANUAL each time it can read the board again. The speed is 85% at cabinet position 3 and 70% at other positions. The cabinet position comes from the last octet of SubrackIp. A host name gives no position, so the fans of a simulator are not set.
* [SKB-1579] Fix MccsTile concurrency and reconnection issues seen under CPU contention.
  * New `LockTimeoutError` (a subclass of `TimeoutError`) is raised when the hardware lock cannot be acquired. A lock timeout during a poll or connect now counts as "hardware busy". It no longer triggers a reconnect or a fault re-evaluation. A long running command that cannot get the lock is marked failed.
  * `update_fault_state` and `_is_connected` no longer block when the hardware lock is held by another thread. They keep the last known state.
  * The subrack power-on callback no longer connects to the TPM from the event thread. It asks the polling loop to reconnect, and initialisation runs from there once connected.
  * A failed connect now disconnects fully, so a half-connected TPM (e.g. plugins not loaded) no longer blocks the next reconnect.
  * `firmware_version` is no longer read from an unprogrammed TPM.
  * New `PollLockStarvationTimeout` property. If every poll is skipped because the hardware lock is busy for longer than this many seconds, report FAULT.

## 17.1.0

* [SKB-1660] Update ska-low-mccs-common to 4.10.1. HealthRecorder now calls its health callback on every monitored attribute event, and Tango change detection decides which events to push. A new subscriber can get one repeat of the current value.
* [SKB-1660] Tile, Subrack and SpsStation push healthState and healthReport with the same timestamp. Subrack and SpsStation now push healthReport change and archive events.
* [SKB-1660] SpsStation builds its healthReport with the ska-control-model 1.4.0 health_report helper. The report lists only the sources that are not OK, by name.
* [SKB-1660] Tile no longer logs health changes, and restores its intermediate health attributes after power OFF.
* [THORN-795] Added a PDU simulator. It is snmpsim serving data recorded from a real Enlogic PDU, with a variation module that switches an outlet when its control object is written.
* [THORN-759] MccsPrototypeSubrack gets the same support as current subrack for SMM 1.8.0. It derives tpmCurrents and rejects SetPowerSupplyFanSpeed on SMM 1.8.0. A board command fails when command_completed reports that it failed.

## 17.0.0

* [THORN-759] Update MccsSubrack to support SMM 1.8.0
  * Extra information exposed in subrackBoardInfo and healthStatus.
  * SetPowerSupplyFanSpeed is rejected when not available (SMM version 1.8.0 does not support this.)
  * tpmCurrents is derived when device interfacing with SMM 1.8.0
* [THORN-772] Updated chart default thresholds for Subrack.MaxFanSpeed, added a docs page for users.
* [THORN-755] Modified subrack simulator to support different api versions. Added a manual parity test that makes sure the simulator has the same attributes and commands as the actual api. Added some docs for the simulator.
  * New in `1.8.0`:
    * Commands: `get_pll_phase_offset`, `set_pll_phase_offset`, `get_pps_phase_window`, `set_pps_phase_window`.
    * Attributes: `tpm_powers` replaces `tpm_currents`.
    * Removed command: `set_power_supply_fan_speed`.
    * `get_health_status` reports the new monitoring points (slot faults, min/max peak-hold values, PLL/PPS/REF status and counters, `BkplnPowerGood`).
    * `command_completed` also returns `failed` and `info`.
    * A failed attribute read returns `value: null`.
  * New simulator methods: `bios_version` property, `simulate_attribute_failure(name, failing=True)`.
  * Reading or writing an attribute not in the simulator, now returns `retvalue: ""`, like the real API.

## 16.0.3

* [THORN-773] Update base images. ska-python to 1.1.4, tango-dsconfig to 1.9.2, build-python-uv to 0.4.1.

## 16.0.2

* [THORN-657] Bump tpm-api version 4.0.2 -> 4.1.2
* [THORN-657] Fix firmwareName reporting wrong cache. This is now deprecated in favour of tile_info, if the cache.
* [THORN-657] Remove the SpsStation `On` workaround. The `OnWorkaroundFlag` device property, the `OnWorkaround` attribute and the brute-force `ensure_tpms_on()` fallback have been deleted.
* [THORN-657] Remove the unused `AttributeManager` classes (`ska_low_mccs_spshw.tile.attribute_managers`) and their tests. MccsTile attributes are signal backed since THORN-650.

## 16.0.1

* [SKB-1647] Attribute source from hardware. Writes to MccsTile `phaseTerminalCount`, `channeliserRounding`, `staticTimeDelays`, `cspRounding` and `preaduLevels` no longer push the written value from the software cache. The attribute now reports the value read back from hardware after the write, so it reflects any quantisation or rejection by the hardware (e.g. `staticTimeDelays` in 1.25 ns steps, `preaduLevels` in 0.25 dB steps).
* [SKB-1647] MccsTile `abs_change` is now set to a negligible value (`1e-300`) on all attributes, so that any change in value, however small, produces a change event. `archive_abs_change` is unchanged.
  * `abs_change=0` cannot be used: Tango treats it as "Not specified", and clients then fail to subscribe to change events (`API_EventPropertiesNotSet`).
  * Repeated identical values still do not produce a change event. A transition through `INVALID` and back to `VALID` with the same value does.
* [THORN-770] Bump ska-telmodel dependency
* [THORN-769] Added test if initialising TPMs without reprogramming leads to broken signal chain

## 16.0.0

* [THORN-717] Add CalibrationDaqTRL property to SpsStation. Update .deploy submodule to deploy 3 instances of Daq per station: Bandpass, Calibration and LMC. Change Calibration operations and Initialise/route_data to prefer the Calibration daq when it is available and fallback to LMC daq when it is not.
* [SKB-1228] SpsStation.SelfCheck now reports FAILED when no test runs. It reported OK before, because it counted a skipped test as a pass.
* [SKB-1228] Added the SpsStation `testResults` attribute. It gives the last result of each self-check test, in `testList` order. Each value is a `TestResult` (`PASSED`=0, `FAILED`=1, `ERROR`=2, `NOT_RUN`=3). A test that has not run reports `NOT_RUN`.
* [SKB-1420] Fix subrack device stuck in UNKNOWN state when upstream (PDU/PowerMarshaller) communication is established after the subrack is already being polled and is ON. The cached hardware power state is now re-asserted when all upstream connections are established. Fault updates received when the op state does not allow them (UNKNOWN or OFF) are now held and applied once legal, instead of raising illegal op-state transitions.
* [SKB-1445] Fix bug in AcquireDataForCalibration when receiving duplicate events from DAQ (usually from EventSystemDown errors)

## 15.2.2

* [THORN-768] HotFix: remove `rfiBlankingEnabledAntennas` from tile health. (this is currently broken when polling enabled on attribute.)
* [THORN-732] Reworking SpsStation.Reinitialise to not reprogram the FPGAs
* [THORN-732] Added MccsTile.ReInitialise, which takes a `force_reprogramming` argument. SpsStation.ReInitialise uses it to re-initialise the tiles without reprogramming the FPGAs.
* [THORN-735] Added Functional test for SpsStation.Reinitialise

## 15.2.1

* [LOW-2103] Update ska-tango-devices to 0.17.0. This version fixes per-device-server labels, allowing us to label station-specific K8s resources with their station name.
* [THORN-749] Use CLUSTER_DOMAIN for aws migration.
* [THORN-749] Correct some dev_init race conditions. Observed in SKB-1579 logs.
* [THORN-749] Correct preadu cache error. A incorrect (i.e out of range) value written directly to the SpsStation populated a cache with incorrect values. This caused all subsequent initialisations to fail.

## 15.2.0

* [SKB-1482] Reject User from calling StartBeamformer when not SYNCHRONISED.
* [THORN-752] Update CODEOWNERS.
* [THORN-680] SpsStation aggregate attributes are now served from a cache kept up to date by change-event subscriptions on each MccsTile, rather than by reading every tile serially over the network on each read.
* [THORN-680] Fix reporting of aggregate SpsStation attributes when a tile has no value. Previously, an aggregate attribute such as `staticTimeDelays` could return `[tile1, tile2, tile4]`, making it unclear which tile was missing. Tile positions are now preserved, e.g. `[tile1, tile2, nan, tile4]`.
* [THORN-89] Report INVALID tile attributes in aggregate SpsStation attributes. An INVALID tile value is now shown as `nan` in per-tile float arrays (`staticTimeDelays`, `preaduLevels`, `adcPower`) and as `Unknown` in `tileProgrammingState`. It is left out of the temperature summaries, and it makes `isBeamformerRunning`, `pllLockedSummary` and `ppsPresentSummary` report `False`.
  * `channeliserRounding` is a DevLong attribute and cannot carry `nan`, so an invalid tile reports `-1` for every channel (valid values are 0-7).
  * An INVALID `beamformerTable`, `beamformerRegions` or `cspRounding` from the final tile is reported as `-1` in every element. The configured `cspRounding` written to tiles by `Initialise` is unaffected.
  * An INVALID beamformer flagged count from the final tile makes `finalTileBeamformerFlaggedCountOk` report `False`, and its contribution to health `UNKNOWN`, unless the other count is non-zero. In that case it still reports `False` with health `DEGRADED`.
  * These final-tile attributes are also invalidated when communication with the final tile is lost. INVALID values from other tiles are ignored, since only the final tile's values are used.
* [THORN-680] SpsStation now pushes change events for `staticTimeDelays`, `preaduLevels`, `channeliserRounding`, `pllLockedSummary`, `ppsPresentSummary` and `isBeamformerRunning`, and change and archive events for `tileProgrammingState`.
* [THORN-680] When the beamformer daisy chain can no longer be verified (e.g. a tile's 40G destination IPs become unknown), its contribution to SpsStation health is now `UNKNOWN` rather than keeping the previous result, and `beamformerDaisyChainValid` reports `False`.
* [THORN-680] MccsTile `testGeneratorActive` is now signal-backed, so it pushes change events when `ConfigureTestGenerator` is called.
* [SP-7403] Add `MccsPrototypeSubrack`, a simplified subrack device that can replace `MccsSubrack`. It drives the subrack management board through a plain HTTP polling client, with no component manager and no driver. It has the same attributes as `MccsSubrack`, except the PDU attributes and the old health model attributes. It has the same TPM power and fan commands. A health attribute with no value gives `FAILED` health, where `MccsSubrack` gives `UNKNOWN`, in line with newest base classes. It has no `On` or `Off` command, and it does not control its PDU port. The `stfc-ral-2-sr2` subrack now uses it.
* [THORN-724] Add the `MCCS_SUBRACK_IMPLEMENTATION` environment variable to the spshw server. With `prototype`, the server serves `MccsPrototypeSubrack` under the Tango class name `MccsSubrack`, so the Tango DB rows do not change. The default is `legacy`. Set it per device server instance through `helm_values`.

## 15.1.1

* [THORN-430] Added tangodiffdoc to the documentation pipeline
* [THORN-748] Update dependencies.
* [THORN-704] Updated power distribution docs
* [SKB-1579] Fix over-emission issue in MccsTile.

## 15.1.0

* [SKB-1550] Pull in upsteam fixes, meaning that power is evaluated after exception raised in decorated command.
* [THORN-651] Expose 40g information as an attribute `forty_gb_core_configurations`.
This is semi-static, the configuration can be altered at runtime using SetLmcDownload, SetCspDownload and Configure40GCore commands.
* [THORN-651] Avoid attempting to claim the lock multiple times in SetLmcDownload, SetCspDownload and Configure40GCore commands.
* [SKB-1482] Update `tpm-api` from **4.0.1** to **4.0.2**.
* [SKB-767] Update the minimum integration_time for Integrated LMC Data
* [THORN-647] Fix Subrack fast adminmode switching test by removing sleeps. Update mccs-common for a new version of the CommunicationManager which emits a `NOT_ESTABLISHED` event when communications are attempting a transition from `DISABLED` to `ESTABLISHED` directly so that the OpStateMachine is properly driven.
* [THORN-650] Convert tile attributes to be signal backed. Add test to read/write/readback attribute values. Removes usage of AttributeManager in MccsTile.

## 15.0.0

* [SPRTS-1067] Don't reset tile ref time on subrack events, reset on actual TPM connection.
* [THORN-671] Bump tpm firmware version used when bios version > 1.0.0 from 11.0.0 -> 12.0.0.
This comes with some 48 beam support. Removing 8 beam limitations and adding visibility of all 48 beams pointingDelays.
* [SKB-1328] Restrict the VerifyEvents property to archive events only. Change events are now always pushed (detect=False).
* [LOW-2454] Improve error detection, handling and logging during SpsStation's initialise sequence. All MccsTile command failures should now cause initialisation to fail, some critical operations are retried, and initialisation steps are logged at INFO level rather than DEBUG.
* [THORN-698] Fix AcquireDataForCalibration when DAQ is running.
* [THORN-680] Make use of tango.Groups to parallelise writes and commands in spsstation.
* [THORN-681] Move tile-readiness gating (Initialised/Synchronised) from ad-hoc `tileProgrammingState`
checks in `SpsStationComponentManager` onto `MccsTile`'s own `fisallowed` checks, adding a new
`_is_synchronised` check. `LoadPointingDelays` and `ApplyPointingDelays` are now gated to require a
Synchronised tile (previously ungated).
* [THORN-530] Expose timestamp_cnt rollover in Tile health attributes

## 14.1.0

* [THORN-682] Update ska-low-mccs-daq reference to 7.0.2
* [THORN-682] ``SpsStation.AcquireDataForCalibration`` no longer blocks other commands. It is still a long running command, reported through the usual LRC attributes, but the station's task executor now provides two independent lanes and the acquisition executes on a calibration lane of its own, rather than occupying the general lane for the whole acquisition. A scan can therefore be started and stopped while calibration data is being acquired. ``Abort`` stops an acquisition as before. The commands that would disrupt an acquisition in progress - ``Initialise``, ``ReInitialise``, ``StartAcquisition``, ``ConfigureStationForCalibration`` and ``SetLmcDownload`` - are now rejected for its duration.
* [SKB-1397] Apply start_time in StartBeamformer calls during SpsStation.Initialise() to squish transient failed health blip. Manual calls should
set a scheduled start time too to avoid this blip,
4s is typically enough.
* [THORN-613] SpsStation waits for WREN to be OK during initialise

## 14.0.2

* [THORN-322] Add docs for Health of hardware facing devices.
* [SKB-1445] Update ``AcquireDataForCalibration`` to be more resilient to DAQ errors.
* [THORN-125] Improve observability when UNPROGRAMMED.
* [THORN-611] Add `WrenTRL` device property to SpsStation for WREN TRL

## 14.0.1

* [SKB-1462] Update `tpm-api` from **4.0.0** to **4.0.1**.
* [THORN-607] Add conditional ska-sat-lmc dependency to ska-low-mccs-spshw chart. To disable please set ska-sat-lmc.enabled = false

## 14.0.0

* [THORN-656] Updated `tpm-api` from **3.2.1** to **4.0.0**.
  * Restructured the F2F interface attributes to reflect the hardware architecture, where each FPGA has its own F2F interface:
    * `f2f_pll_lock_status` → `io_f2f_interface_pll_status_fpga0`, `io_f2f_interface_pll_status_fpga1`
    * `f2f_pll_counter` → `io_f2f_interface_pll_status_fpga0_counter`, `io_f2f_interface_pll_status_fpga1_counter`
    * `f2f_soft_errors` → `io_f2f_interface_soft_error_fpga0`, `io_f2f_interface_soft_error_fpga1`
    * `f2f_hard_errors` → `io_f2f_interface_hard_error_fpga0`, `io_f2f_interface_hard_error_fpga1`
  * Renamed `fpga0_data_router_status` and `fpga1_data_router_status` to `io_data_router_status_fpga0` and `io_data_router_status_fpga1`. The semantics have also changed: previously, values **> 0** indicated that one or more data router errors had been detected. The attribute now returns `1` when no errors are detected and `0` when one or more errors are detected.
  * Removed the `lane_status` attribute.
  * Updated `tile_info` to report only static information. 40G core configuration should now be obtained using the `Get40GCoreConfiguration` command.
  * Removed the `MaxBroadbandRfi` command, as the same information is available via the `rfiCount` attribute.
* [SKB-1440] Hotfix: After upgrading from **3.1.1** to **3.2.1**, the execution time of the `adcs` group in the health dictionary increased significantly. This caused the hardware lock to be held for much longer, interfering with observations. The root cause is still under investigation. As a temporary mitigation, the polling groups have been reduced in size so that the hardware lock is held for a shorter period while the underlying issue is investigated.
* [THORN-640] Added "subrackMaxFanSpeeds" attribute to subrack as a health parameter. This attributes uses the rpm and pwm readouts from the subrack fans to determine the expected maximum rpm speed of the fans
* [THORN-623] Added attributes to Subrack: psuXPresent, psuXPowerIn, psuXPowerOut, psuXVoltageIn, psuXVoltageOut, psuXLoad. Added new Subrack health rules: Degraded if a psu is over 50% load, failed if both psus are dead or any psu near 100% load. Added new subrack health rules: Degraded if one PSU has failed, Failed if both PSUs have failed. A failed PSU is defined as a PSU which is present and has an input voltage but no output voltage.
* [SKB-1430] Refactor MccsTile attribute reads to reduce time spent holding the hardware lock, moving `allLiveCal`/`allStagedCal` to commands.
* [THORN-639] Add subrack attribute filtering for power smoothing
* [THORN-654] Reduce flakiness of test_off_and_on

## 13.0.0

* [SKB-1402] Bump tpm-api 3.1.1 -> 3.2.1
* [SKB-1402] Reduce hang in read method when power cut to TPM while in flight.
  (
    symptoms of this issue are a hang during power OFF of > 220 s. Expect ~12s hang after this patch,
    this time may vary slightly and is due to UCP timeout
  )
* [SKB-1341] Remove `Object of type int32 is not JSON serializable. Converting it to a str` warning by correcting command invokation
* [SKB-1341] Remove invalid taskstatus transition QUEUED to QUEUED deprecation warnings.
* [SKB-1341] Refactor `On` and `Off` commands to remove use of deprecated command objects.
  A side effect of this is that we now raise an exception rather than Rejecting the ``On`` command when in the on state (major change)
* [THORN-529] Add attribute to report seconds until frame counter wrap.
* [THORN-641] Fix type being pushed. It appears on pytango 10.3.0 (and before, unsure at what version this appeared) that pushing None in a list is invalid. Instead you must push nan.
* [THORN-641] Clean up Queued to Queued invalid transition logs.
* [THORN-593] Report Subrack Per TPM Attributes in Tile

## 12.2.2

* [THORN-157] Fix SpsStation.HealthState under adminmode switches.

## 12.2.1

* [SKB-1399] Fix bug in MccsSubrack leading to incorrect reporting of LRC results.
* [SDR-1687] Upgrade to PyTango 10.3.0 and ska-low-mccs-common 4.5.6.
* [LOW-2275] Fix PDU device for Raritan PDUs.
* [THORN-581] Update attribute cache from hardware read rather than software cache.

## 12.2.0

* [SKB-1379] Move Discarded or Flagged Packet Count "<https://developer.skao.int/projects/ska-low-sps-tpm-api/en/3.2.0/generated/monitoring_points/dsp.html#discarded-or-flagged-packet-count>" to rollup into Spsstation health not MccsTile.
* [SKB-1373] Fix healthState for OFF TPMs/Subracks.

## 12.1.2

* [REL-3106] Update version pulled in by chart.

## 12.1.1 (RELEASED chart has old OCI image.)

* [THORN-416] Changed datatypes of tile and subrack attributes to match hardware datatypes

## 12.1.0 (RELEASED chart has old OCI image.)

* [THORN-157] Added command LoadScanId to SpsStation and MccsTile, which propagates it down to the station beamformer in tiles.
* [THORN-440] Update MccsSubrack to use attribute_from_signal
* [THORN-432] MccsTile Move remaining attributes to use attribute_from_signal
* [THORN-436] Removed deprecated lrc attributes from tests. Added a LRC manager class.
* [SKB-1047] Add beamformer daisy chain health to SpsStation rollup.

## 12.0.4

* [SKB-1347] Integrate fix via update to ska-low-mccs-common.
* [THORN-420] Report progress during SPSStation initialise()

## 12.0.3

* [THORN-449] Update functional tests to cover automatic transmission and reception of bandpasses after Station.Initialise.

## 12.0.2

* [SKB-1128] Add `RfiCount` and `TileBeamformerFrame` to Tile's Initialised polling list. This fixes an issue where a Tile would get into `HealthState.UNKNOWN` when `Initialise` is called in `TileProgrammingState.SYNCHRONISED` with `globalReferenceTime` not set.

## 12.0.1

* [SKB-1318] Update ska-tango-base to bring in fix to PollingComponentManager.

## 12.0.0

* [THORN-547] Add dual TPM firmware support with automated BIOS-based selection during Tile initialise. Keep default firmware 10.0.0 for BIOS < 1.0.0, add support for firmware 11.0.0 for BIOS >= 1.0.0, and update simulator BIOS/version handling and firmware artifact naming.

## 11.5.0

* [THORN-434] Update SpsStation to route integrated channel data over the 40G link instead of the 1G link if possible. This is determined by the daq attribute `bandpassLoadbalancerEnabled` - if `True` or the attribute is not present then we default to using the 1G link, if `False` then we default to using the 40G link. Any user-provided value via `SetLmcIntegratedDownload` will override this. Note: This will require TPMs to be re-initialised in existing deployments.
* [THORN-562] Update Sonar project key

## 11.4.6

* [THORN-518] Reintegrate spshw with daq. Bump daq version: 5.0.1 -> 6.0.0.

## 11.4.5

* [REL-2780] Exclude pointingDelays from health evaluation. Post updates for `ppsDelay` after cache invalidation (e.g. during adminMode cycle.) to prevent Tiles getting stuck in `HealthState.UNKNOWN`

## 11.4.4

* [THORN-532] Update ska-tango-base to bring in WOM-1114 fixes, remove MCCS workarounds.

## 11.4.3

* [SKB-1285] Reworked tile simulator interface compliance to be driven by TileComponentManager usage. `test_tile_simulator_interface` now derives required methods from `self.tile.<method>(...)` call sites in `tile_component_manager.py` (AST-based extraction), and enforces all CM-required API methods as strict pass/fail. Added simulator implementations for `enable_all_adcs`, `disable_all_adcs`, `set_phase_terminal_count`, `test_generator_set_delay`, and `disconnect` (as a `cleanup()` alias).

## 11.4.2

* [THORN-526] Add better error logging and result message for SpsStation.On()/Initialise()
* [THORN-526] Fix ensure_tpms_on() workaround

## 11.4.1

* [THORN-512] Convert MccsTile boardTemperature to use attribute_from_signal
* [THORN-421] Remove deprecated command objects.
* [THORN-509] Fix MccsTile getting stuck in `DevState.ALARM` after a failed power-on sequence when the tile subsequently reported as off. The bug presented as a tile with status and tileProgrammingState indicating the device was off, polling reporting normal connection errors to an off tile, and all attribute qualities clear, while the device state remained ALARM until `Init()` was called. Root cause was stale cached values in `AttributeManager`: invalidating a boolean attribute changed its quality to `ATTR_INVALID` but left the previous cached `False` value in place, so `MccsTile.dev_state()` continued to force ALARM from that stale boolean state. The fix clears the cached attribute value when an attribute is invalidated, removing the stale boolean latch. Added a device-level regression test for powering off after a boolean alarm and a focused attribute-manager unit test covering stale invalidation behaviour.
* [SKB-1225] Add a unit test to check that when SpsStation.StartBeamformer is called that it reports FAILED if the composite command fails on any Tile.

## 11.4.0

* [THORN-475] Add HW readback for pointing. SpsStation has a TPM/adc channel ordered set of per beam pointing delays.

## 11.3.4

* [THORN-444] Add Vulcan notebook workaround to SpsStation.On controllable via SpsStation DeviceProperty `OnWorkaroundFlag` or attribute `OnWorkaround`.

## 11.3.3

* [THORN-466] Add temporary workaround for segfault (introduced after pytango update.)
* [THORN-455] Remove all calls to setting Tango serial model to NO_SYNC. This turns off the tango serialisation monitor which we should not be doing.
* [THORN-390] Migrate from poetry to uv
* [THORN-464] Fix TriggerAdcEqualisation so you can pass in empty args
* [THORN-454] Add background step to wipe threshold values in the database before tests
* [THORN-459] Revert behaviour change after tango base update. Do not allow On when DevState is already ON.
* [THORN-459] Improve synchronisation checker thread cleanup to remove sleep.
* [SPRTS-859] update thresholds for currentFE0, currentFE1 and voltageMGT_AVTT according to the latest information from suppliers.

## 11.3.2

* [THORN-413] update pytango 10.0.3 -> 10.1.3
* [THORN-413] update ska-tango-base 1.3.2 -> 1.4.2
* [THORN-413] update ska-low-mccs-common 4.4.5 -> 4.4.6

## 11.3.1

* [SKB-1200] Update subrack simulator to push slightly varying backplane temps in order to trigger health updates properly when cycling adminMode.

* [SKB-1231] SPS cold start after power cut, remove reference to power marshaller in subrack

## 11.3.0

* [SKB-1200] Change apply pointing to use LogicalTileId rather than extracting from the Tile's TRL. Change get_mappings to map antennas to the correct LogicalTileID. Update mccs-common 4.4.3->4.4.5
* [THORN-389] Bump TPM-API version 2.2.1 -> 2.3.0
  * Added Tile attribute: fortyGPacketCount - Packet counts per active core.
  * Added Tile attribute: allStagedCal - Returns all staged calibration coefficients.
  * Added Tile attribute: allLiveCal - Returns all live calibration coefficients.
  * Added Tile command: LoadCalibrationCoefficientsForChannels - Loads calibration coefficients for specified channels.
* [THORN-405] Re-implement intermediate healths in MccsTile, fix old health model in MccsTile.
* [THORN-377] Use configuration properties in health.
* [THORN-377] handle single health attribute failure.
* [SKB-1181] During Station Initialise, start the beamformer with an empty channel_groups to start the beamformer daisy chain. This will still report beamformer_is_running as False but packets for station beam data will start flowing from all the tiles except the last tile because the channel_groups is empty.

## 11.2.0

* [THORN-402] Configure pipeline to ignore sonar scan results.
* [THORN-404] Update station standby to wait for tileprogrammingstate to be Off.
* [THORN-404] Update RAL deployment hardware specification.
* [THORN-404] Avoid lock timeout when evaluating fault.
* [THORN-372] Added command  'LoadCalibrationCoefficientForChannels ' to MccsTile & SpsStation
* [THORN-389] Bumping TPM FPGA firmware version to 9.0.0
  * Increased bitwidth of subarray and substation ID
  * Calibration coefficients are automatically copied back when banks are switched
* [THORN-361] Add job to `gitlab-ci.yml` for RAL soak testing. Runs k8s-test 10 times by default. Requires gitlab variable `SOAK_TEST=true` and nof iterations can be controlled by using the `SOAK_ITERATIONS` gitlab variable.
* [LOW-2034] Remove unused EDA config ConfigMap
* [THORN-353] Fixed subrack functional tests at RAL.
* [THORN-349] Fixed spead capture functional tests at RAL.
* [SKB-1089] Prevent attempts to communicate with FPGA via CPLD when in unprogrammed state.
presenting themselves in initialisation.
* [SKB-1089] Add workaround for I2C race condition when setting an LED after FPGA is erased.

## 11.1.0

* [SKB-1171] Devices which fail to connect to their parent device for adminmode inheritance will now retry forever, however the device will go to alarm if the connection has been failing for the timeout length, the device will go to ALARM. The timeout length defaults to 120s however is configurable through the ParentConnectionTimeout device property.
* [THORN-351] Fix health functional tests at RAL.
* [THORN-347] Fix bandpass functional tests at RAL.
* [THORN-354] Fix spshw functional tests in test_tile.py, process omni_queue before deleting_device
* [SKB-1079] Add device cleanup to MccsTile.
* [SKB-1133] Fix SpsStation thread cleanup issues.
* [SKB-1133] Update ska-low-mccs-common 4.1.1 -> 4.4.0
* [THORN-358] RAL Calendar CICD Queue: Running tests at RAL can now be queued
* [LOW-1956] Update ska-tango-devices chart dependency to v0.13.0, thus gaining access to support for headless services, and read-only volume mounts.
* [JANUS-305] Bumping TPM API version to 2.2.1 for fix to stop_data_transmission with continuous channel data

## 11.0.0

* [THORN-343] Change pll attribute names:
  * adc_pll_status -> adc_pll_lock_status
  * timing_pll_status -> timing_pll_lock_status
  * timing_pll_40g_status -> timing_pll_40g_lock_status
  * f2f_pll_status -> f2f_pll_lock_status
* [THORN-343] Update ska-low-sps-tpm-api for better logs.
* [SKB-1079] Update tile->TPM disconnect to clear the socket.
* [THORN-343] Update TPM firmware 6.7.1 -> 8.0.0
* [JANUS-271] Safely stopping channelised data in burst mode when stop_data_transmission() is called
* [LOW-1935] Fix the message returned on success by the MccsTile.ApplyPointingDelays command, which had been copied from another command and not changed.
* [THORN-362] Force pipeline hardware tests to run

## 10.5.0

* [SKB-1131] Remove archiving for xPolBandpass and yPolBandpass in SpsStation. Please use the duplicate attribute in MccsDaq for archiving.
* [THORN-365] Add attribute event checking to `rfiBlankingEnabledAntennas` and `broadbandRfiFactor`.
* [SKB-1086] Correct reccursion error in SKB-1089 workaround.
* [LOW-1841] Upgrade ska-tango-devices dependency from 0.10.0 to 0.10.1.
* [THORN-288] Update new RFI methods from tpm-api.
  * Added MccsTile attributes: `rfiBlankingEnabledAntennas`, `broadbandRfiFactor`
  * Added MccsTile commands: `EnableBroadbandRfiBlanking`, `DisableBroadbandRfiBlanking`, `SetBroadbandRfiFactor`, `ReadBroadbandRfi`, `MaxBroadbandRfi`, `ClearBroadbandRfi`
* [SKB-1131] Set SpsStation archive events to use `detect=True` in order to make use of Tango filtering. For these attrs `archive_period` has a default of 5s set in most cases. This can be overridden in the values file at deploy-time.
* [THORN-331] Updates to AcquireDataForCalibration. Removed some old DAQ workarounds, added configurable integration time, it now reports dropped channels.
* [THORN-330] Optimise dockerfile to cache steps better under repeated builds during development.
* [THORN-332] Add SonarQube configuration
* [SKB-1120] Fix backward compatibility with BIOS 0.5.0
* [THORN-334] Fixed set preAdu values bug

## 10.4.0

* [THORN-316] SelfCheck directory watch to only watch relevant folders
* [THORN-262] Add timeout to pytest configuration. This should be set to slightly less than the pipeline timeout so that test reports are generated before the job is killed.
* [SKB-1079] Cleanup. Ensure that we are not defining important cleanup information in init, this is executed after

## 10.3.0

* [SKB-610] Remove configuring Daq from SpsStation on start_communication. This is now done from the helmfile templates in the Daq device directly.
* [THORN-264] Update subrack to use an ADR-115 health model
* [THORN-317] Fixed bios version read bug and health status value update bug
* [THORN-254] Added default attribute alarm configuration for Tile and Subrack to `values.yaml`

## 10.2.0

* [THORN-275] Added faultReport attribute to assist with fault diognosis.
* [THORN-275] Added MccsTile.UpdateThresholdCache
* [THORN-275] Replace SetFirmwareTemperatureThresholds with firmwareTemperatureThresholds
* [THORN-275] Replace SetVoltageWarningThresholds/GetVoltageWarningThresholds with firmwareVoltageThresholds
* [THORN-275] Replace SetCurrentWarningThresholds/GetCurrentWarningThresholds with firmwareCurrentThresholds
* [THORN-317] Fixed bios version read bug and health status value update bug
* [THORN-292] Added SpsStation.daqPath which returns the directory DAQ is currently configured to.
* [SKB-1086] Correct segfault during dev_init in MccsTile.
* [LOW-1787] Remove deprecated voltageMon attribute

## 10.1.1

* [THORN-313] Loop over antennas present in mapping in station_component_manager._calculate_delays_per_tile instead of looping over delays. Improved some messages/docstrings.

## 10.1.0

* [SKB-1086] Increase hardware serialisation lock for power_callback and poll_timeout.
Expose these as configurable properties PollLockTimeout and PowerCallbackLockTimeout.
* [SKB-1089] Add workaround to corrupt XML during programming. This occured at an approximate ~4%. The workaround is to erase and reprogram the TPM.
* [THORN-261] Added property UseAttributesForHealth. A new feature toggle activating ADR-115 in MccsTile. By default this is True, when True the attribute
quality factor will be used to inform health.
* [THORN-261] bump ska-low-sps-tpm-api 1.0.0 -> 1.0.1 (<https://gitlab.com/ska-telescope/ska-low-sps-tpm/ska-low-sps-tpm-api/-/releases/1.0.1>)
* [LOW-1801] Make SpsStation `UpdateStaticDelays` use `delay_x` and `delay_y` instead of the deprecated `delay`.

## 10.0.0

* [THORN-261] Deprecate healthModelParams when feature flag UseAttributesForHealth is True

* [THORN-261] Removed temperatureHealth, voltageHealth, currentHealth, alarmHealth, adcHealth, timingHealth, ioHealth, dspHealth when feature flag UseAttributesForHealth is True

* [THORN-261] Alarms added to adc_pll_status, fpga0_station_beamformer_error_count, fpga1_station_beamformer_error_count, fpga0_station_beamformer_flagged_count, fpga1_station_beamformer_flagged_count, fpga0_crc_error_count, fpga1_crc_error_count, fpga0_bip_error_count, fpga1_bip_error_count, fpga0_decode_error_count, fpga1_decode_error_count, fpga0_linkup_loss_count, fpga1_linkup_loss_count, fpga0_data_router_status, fpga1_data_router_status, fpga0_ddr_reset_counter, fpga1_ddr_reset_counter, f2f_soft_errors, f2f_hard_errors, fpga0_resync_count, fpga1_resync_count, fpga0_lane_error_count, fpga1_lane_error_count, fpga0_clock_managers_count, fpga1_clock_managers_count, fpga0_clock_managers_status, fpga1_clock_managers_status, fpga0_clocks, fpga1_clocks, adc_sysref_counter, adc_sysref_timing_requirements, fpga0_qpll_status, fpga0_qpll_counter, fpga1_qpll_status, fpga1_qpll_counter, f2f_pll_status, f2f_pll_counter, timing_pll_status, timing_pll_count, timing_pll_40g_status, timing_pll_40g_count, station_beamformer_status, tile_beamformer_status, arp, udp_status, ddr_initialisation, lane_status, link_status

* [THORN-261] `adc_pll_status` converted from a JSON string of the form:
  `{"ADC0": [true, true], ..., "ADC15": [true, true]}`
  → Now a 2D array: `[[1]*16, [1]*16]`
  * First list: PLL lock status per ADC
  * Second list: Loss of PLL lock count per ADC

* [THORN-261] `station_beamformer_error_count` converted from:
  `{"FPGA0": 0, "FPGA1": 0}`
  → Now:
  * `fpga0_station_beamformer_error_count -> 0`
  * `fpga1_station_beamformer_error_count -> 0`

* [THORN-261] `station_beamformer_flagged_count` converted from:
  `{"FPGA0": 0, "FPGA1": 0}`
  → Now:
  * `fpga0_station_beamformer_flagged_count -> 0`
  * `fpga1_station_beamformer_flagged_count -> 0`

* [THORN-261] `crc_error_count` converted from:
  `{"FPGA0": 0, "FPGA1": 0}`
  → Now:
  * `fpga0_crc_error_count -> 0`
  * `fpga1_crc_error_count -> 0`

* [THORN-261] `bip_error_count` converted from:
  `{"FPGA0": {"lane0": 0, ..., "lane3": 0}, "FPGA1": {"lane0": 6, ..., "lane3": 7}}`
  → Now:
  * `fpga0_bip_error_count -> [0, 0, 0, 0]`
  * `fpga1_bip_error_count -> [6, 6, 5, 7]`

* [THORN-261] `decode_error_count` converted from same format as above
  → Now:
  * `fpga0_decode_error_count -> [0, 0, 0, 0]`
  * `fpga1_decode_error_count -> [6, 6, 5, 7]`

* [THORN-261] `linkup_loss_count` converted from:
  `{"FPGA0": 0, "FPGA1": 0}`
  → Now:
  * `fpga0_linkup_loss_count -> 0`
  * `fpga1_linkup_loss_count -> 0`

* [THORN-261] `data_router_status` converted from:
  `{"FPGA0": 0, "FPGA1": 0}`
  → Now:
  * `fpga0_data_router_status -> 0`
  * `fpga1_data_router_status -> 0`

* [THORN-261] `ddr_reset_counter` converted from:
  `{"FPGA0": 0, "FPGA1": 0}`
  → Now:
  * `fpga0_ddr_reset_counter -> 0`
  * `fpga1_ddr_reset_counter -> 0`

* [THORN-261] `resync_count` converted from:
  `{"FPGA0": 0, "FPGA1": 0}`
  → Now:
  * `fpga0_resync_count -> 0`
  * `fpga1_resync_count -> 0`

* [THORN-261] `lane_error_count` converted from nested JSON:
  `{"FPGA0": {"Core0": {"lane0": 0, ..., "lane7": 0}, "Core1": {...}}, "FPGA1": {...}}`
  → Now:
  * `fpga0_lane_error_count -> [[0, ..., 0], [0, ..., 0]]`
  * `fpga1_lane_error_count -> [[0, ..., 0], [0, ..., 0]]`
  * Each sub-list represents `[Core0], [Core1]`

* [THORN-261] `clocks` converted from:
  `{"FPGA0": {"JESD": true, "DDR": true, "UDP": true}, "FPGA1": {...}}`
  → Now:
  * `fpga0_clocks -> [1, 1, 1]`
  * `fpga1_clocks -> [1, 1, 1]`
  * Mapping: `[JESD, DDR, UDP]`

* [THORN-261] `clock_managers` converted from:
  `{"FPGA0": {"C2C_MMCM": [true, 0], ...}, "FPGA1": {...}}`
  → Now includes:
  * `fpga0_clock_managers_status -> [1, 1, 1]`
  * `fpga0_clock_managers_count  -> [0, 0, 0]`
  * `fpga1_clock_managers_status -> [1, 1, 1]`
  * `fpga1_clock_managers_count  -> [0, 0, 0]`
  * Order: `[C2C_MMCM, JESD_MMCM, DSP_MMCM]`

* [THORN-261] `qpll_status` converted from:
  `{"FPGA0": [true, 0], "FPGA1": [true, 0]}`
  → Now:
  * `fpga0_qpll_status -> 1`
  * `fpga0_qpll_counter -> 0`
  * `fpga1_qpll_status -> 1`
  * `fpga1_qpll_counter -> 0`

* [THORN-261] `f2f_pll_status` converted from:
  `[true, 0]`
  → Now:
  * `f2f_pll_status -> 1`
  * `f2f_pll_counter -> 0`

* [THORN-261] `timing_pll_40g_status` converted from:
  `[true, 0]`
  → Now:
  * `timing_pll_40g_status -> 1`
  * `timing_pll_40g_count -> 0`

* [THORN-261] `timing_pll_status` converted from:
  `[true, 0]`
  → Now:
  * `timing_pll_status -> 1`
  * `timing_pll_count -> 0`

* [THORN-261] Add abs_change and archive_abs_change configuration to attributes.

## 9.1.0

* [THORN-249] Add attribute pfb_version to MccsTile.
* [THORN-249] Bump firmware version 6.6.1 -> 6.7.1
* [SKB-1035] Added tile programming state to the health rollup
* [THORN-311] Added target_adc and bias parameters to TriggerAdcEqualisation

## 9.0.0

* [JANUS-38] Adopting changes made in ska-low-sps-tpm-api 1.0.0 - Simplified tile 40G ethernet configuration

## 8.0.2

* [THORN-289] Add ResetCspIngest command to SpsStation. Improve message in SetCspIngest. Add cspIngestConfig attribute to SpsStation.
* [THORN-298] Fix issue where last attribute was being marked as invalid
* [SKB-872] Fix the response code for a number of commands that we incorrectly reporting ResultCode.OK when failing
* [SKB-999] fix the mapping of fitted preADUs to ADC channels when verifying preADU attenuation hardware readback.
* [THORN-239] MccsSubrack now has internal voltage attributes and actively polls health status attributes
* [LOW-1745] Bump ska-tango-devices to 0.10.0, with support for suppressing the deployment of check-dependencies initContainers that wait for databaseDS, when deploying to a persistent platform.
* [THORN-307] Small bug fix for station_component_manager set_lmc_download and set_lmc_integrated_download

## 8.0.1

* [SKB-872] MccsTile now only polls a subset of health values on each poll.
* [SKB-872] MccsTile attributes which do a hardware read are now only allowed if the TPM is programmed.

## 8.0.0

* [THORN-172] The old two pod DAQ version has been removed.

## 7.4.2

* [SKB-1033] Bumping TPM firmware to 6.6.1 to resolve bug with subarray ID and substation ID
  Bug was introduced in TPM firmware 6.4.0
* [SPRTS-487] Move boardTemperature attribute higher up the list (workaround no longer necessary due to cppTango fix).

## 7.4.1

* [THORN-248] Update to new ska-low-mccs-common MccsCommandProxy interface.

## 7.4.0

* [LOW-1593] Eliminate dependency on bitnami images / charts.
* [THORN-244] Update yaml configuration for RAL.
* [THORN-207] Add HW readback for channeliser truncation.
* [SKB-999] Correct PreAduPresent property to account for both preadu.renamed to array property PreAduFitted (default [True, True])
* [SKB-955] Correct transient transition to ON when MccsTile is turning OFF.

## 7.3.0

* [THORN-218] Added 51 monitoring points as tango device attributes in tile. (ADC temperatures, FE currents and voltages)
* [THORN-241] Add cleanup code to delete_device. This fixes an issue where multiple calls to init() lead to multiple polling threads.
* [SKB-928] Remove configuration attributes from polling. Configuration is now 'read_on_connect' or 'read_on_change'
* [SKB-928] SpsStation staticTimeDelay now raised RuntimeError when information for TPM mapping not present
* [SKB-928] Expose exceptions to tango API for MccsTile methods staticTimeDelays and ConfigureStationBeamformer.
* [SKB-928] stationId no longer has an initial value (this was software only and was not necessarilty True. It is now read from TPM as soon as possible.) (NOTE: property StationID will be used as the value to initialise the TPM with and writing to stationId will take precedence over the property but will not be persisted.)
* [SKB-928] logicalTileId no longer has an initial value (this was software only and was not necessarilty True. It is now read from TPM as soon as possible.) (NOTE: property TileId will be used as the value to initialise the TPM with and writing to LogicalTileId will take precedence over the property but will not be persisted.)

## 7.2.0

* [THORN-195] Add HardwareVerificationError.
* [THORN-214] Added HardwareVersion property to MccsTile. If not defined ADC0 -> ADC15 temperature attributes are not evaluated in health
* [THORN-214] Added BiosVersion property to MccsTile. If not defined pll_40g attribute is not evaluated in health
* [THORN-214] Added PreAduPresent property to MccsTile (default == True). When false we expect currents FE0_mVA and FE1_mVA to be 0 with some tolerance.

## 7.1.0

* [THORN-238] Add SpsStation.BandpassIntegrationTime device property for setting bandpass integration time in Initialise().
* [THORN-238] Update chart.yaml to allow for separate DAQ chart version.
* [JANUS-215] Support for TPM API to 0.6.0, manage whole TPM external label
* [THORN-206] Clarify when Tile is sending data
* [THORN-183] changed health threshold for tpm and subrack using updated values: <https://jira.skatelescope.org/browse/SPRTS-274>

## 7.0.1

* [THORN-214] Correct HealthRules to account for new monitoring points.
* [THORN-214] Correct runningBeams KeyError

## 7.0.0

* [THORN-175] Added beamfomer control on individual beams.
* [THORN-175] MccsTile.StartBeamformer and StopBeamformer accepts `channel_groups` parameter
* [THORN-175] Added command MccsTile.BeamformerRunningForChannels and attribute RunningBeams
* [THORN-175] Added commands SpsStation.BeamformerRunningForChannels and StopBeamformerForChannels
* [THORN-214] Correct SpsStation healthstate update to evaluate only when the power of spstation changes.
* [THORN-214] Reset initial pps_delay after initialisation.
* [THORN-214] Improve hardware test visibility and reliability.

## 6.5.2

* [THORN-220] Add cleanup for proxies and component managers.
* [THORN-215] Add validation to Daq Configure command.

## 6.5.1

* [THORN-214] make PduTrl optional in componentmanager.

## 6.5.0

* [THORN-133] SpsStation to StartAcquisition during Initialise

## 6.4.0

* [THORN-11] New self check test added 'TestAntennaBuffer'
* [THORN-11] Attribute ddr_write_size added to the MccsTile device
* [THORN-11] ska-low-mccs-daq-interface dependency 1.0.0-> 1.0.1
* [THORN-11] Update helm ska-low-mccs-daq dependency 2.0.0 -> 2.0.4-dev.c6b8c425d
* [THORN-214] Update RAL platform spec.
* [THORN-68] Added stationBeamFlagEnabled attribute

## 6.3.0

* [THORN-11] ska-low-sps-tpm-api dependency 0.2.2 -> 0.3.0
* [THORN-11] Add ability to configure a ramp in ConfigurePatternGenerator.
* [THORN-214] Update RAL pipeline k8s runner tango host.
* [THORN-214] Update RAL pipeline to run on schedule.
* [THORN-71] Update to include command schemas in docs

## 6.2.2

* [THORN-182] Update TPM current thresholds to 10.5/10A

## 6.2.1

* [SKB-804] HotFix: Revert changes to force reprogramming.

## 6.2.0

* [SKB-804] ska-low-sps-tpm-api dependency 0.1.2 -> 0.2.2 (allow re-configuring of LMC routing.)
* [SKB-804] Only force reprogramming if programmed.
* [SKB-804] Improve logging for INVALID attributes.
* [SKB-804] Add missing attributes to attr_map.
* [SKB-804] Speedup subrack tests.
* [SPRTS-364] fix tile hardware lock TimeoutError message
* [THORN-93] Link PDU device to subrack via TANGO commands
* [SPRTS-441] added a VerifyEvents boolean property to MccsTile,
  which defaults to True and determines whether pushed archive and change events
  are verified by Tango against the rel_change and abs_change attribute properties.

## 6.1.3

* [THORN-117] Correct claiming of lock in ping method.
* [SPRTS-436] add 2Gi memory limit to spshw Pods.

## 6.1.2

* [THORN-165] Add missing hardware_lock to methods.
* [SKB-816] Remove subrack tpm_power_state attribute cache upon RequestError.

## 6.1.1

* [SPRTS-436] Update to sps-tpm-api (0.1.0 -> 0.1.2) to include fix for memory leak.

## 6.1.0

* [SPRTS-433] The timeout for acquiring access to the HW in MccsTile is now a device property, configurable from deployment.

## 6.0.0

* [THORN-97] SpsStation.Initialise() reverted to not taking arguments. The version of initialise which
  does is SpsStation.ReInitialise(json_arg)
* [SKB-816] Changed _component_state_changed() callback to keep track of previous tpm states when subrack looses conection to device

## 5.0.2

* [THORN-152] Remove daqs from log message.

## 5.0.1

* [THORN-152] Handle missing DAQ TRL.

## 5.0.0

* [SKB-872] MccsTile.StartBeamformer/StopBeamformer commands are now long running commands,
  they are submitted to the polling loop to be picked up on the next poll, but the command returns
  before the beamformer has actually started/stopped.

## 4.0.0

* [THORN-97] Update SpsStation.Initialise() to route general LMC data to DAQ and
  bandpasses to the bandpass DAQ. This means we now have a 'BandpassDAQ'
  property to populate on SpsStation.
* [THORN-97] SpsStation also has the 'StartBandpassesInInitialise',
  this is optional, defaults to True. If set to false we won't send integrated data during
  SpsStation.Initialise()
* [THORN-97] SpsStation.Initialise() now accepts a json argument, at present it only has one
  optional argument 'start_bandpasses' which is a boolean, if not given the value in the device
  property is used.

## 3.1.1

* [THORN-110] Updated daq refs after repo reorganisation, updated imports.
* [THORN-149] Migrate from AAVSSystem and PyFabil to ska-low-sps-tpm-api

## 3.1.0

* [SKB-861] Add optional argument start_time to AcquireDataForCalibration
* [SKB-861] Update AcquireDataForCalibration default start_time to 2 seconds in future.

## 3.0.3

* [THORN-144] Re-release of 3.0.2 with correct image.

## 3.0.2

* [THORN-144] DAQ was going to ON before doing its automatic starting/stopping of receivers, this meant code waiting on DAQ turning to ON would think the DAQ is ready too soon. Now DAQ reports ON after it has finished automatically starting/stopping consumers.

## 3.0.1

* pyfabil 2.1.0 -> 2.1.1 (<https://gitlab.com/ska-telescope/pyfabil/-/releases>)
* aavs-system 2.1.3 -> 2.1.6 (<https://gitlab.com/ska-telescope/aavs-system/-/releases>)
* TPM firmware version 6.2.0 -> 6.2.1

## 3.0.0

* Update ska-tango-base 1.3.1 -> 1.3.2 (<https://gitlab.com/ska-telescope/ska-tango-base/-/releases>)
* [THORN-99] Prune logging.
* [THORN-108] Update STFC RAL ref to use persistent DB.
* [THORN-121] Add deploy stage to pipeline.
* [THORN-134] Added ska-low-mccs-common ref.
* [SKB-843] Add a NumberOfTiles property to MccsDaqReceiver
* [LOW-1272] Update to latest ska-tango-devices 0.2.0 -> 0.2.1 (<https://gitlab.com/ska-telescope/ska-tango-devices/-/releases>)
* [THORN-91] Update PDU charts to match new configuration
* [LOW-1304] Update for upstream bugfixes

## 2.0.0

* [THORN-126] Allow AcquireDataForCalibration to work when daq in Engineering AdminMode.
* [THORN-117] Reduce cpu time per poll spend on redundant evaluation of TpmStatus.
* [THORN-117] Add EvaluateTileProgrammingState command to MccsTile.
* [LOW-1216] Breaking changes to helm chart values schema.
  The `ska-low-mccs-spshw` helm chart now uses `ska-tango-devices`
  to configure and deploy its Tango devices.
  For details, see the "Direct deployment of helm charts" section of the
  "Deploying" page in the documentation.

## 1.5.0

* [THORN-103] SpsStation.AcquireDataForCalibration now launches a frequency sweep, as such the interface has changed. It now expected a json-ified dictionary containing the keys first_channel and last_channel.
* [THORN-96] Add optional property StaticTimeDelays to MccsTile.
* [THORN-123] Add FAULT when subrack reports TPM ON and TPM is not connectable.
* [THORN-86] SpsStation now uses the CommunicationManager from ska-low-mccs-common to manage it's communication status, this should
flush out issues with rapid changes of adminmode.

## 1.4.0

* [THORN-21] Added antenna buffer control methods.

## 1.3.0

* [THORN-122] HotFix issue 'devstate not accounting ppsPresent attribute'
* [THORN-122] HotFix issue 'unable with deploying MccsTile when TPM OFF state.'
* [SKB-520] Mark attributes as INVALID.
* [THORN-85] Update devices to serialise their events through the EventSerialiser. This should have no operational
changes, but an attribute EventHistory is now available on all devices to debug which events this device received,
where they came from, the order they came in, and what callbacks were executed with those events. It is a json-ified list of lists.

## 1.2.0

* [THORN-54] Update SpsStation to use new health model.

## 1.1.0

* [SKB-765] Update SpsStation.AcquireDataForCalibration to not configure DAQ, this is now done in SpsStation.ConfigureStationForCalibration
* [SKB-765] AcquireDataForCalibration now starts DAQ, sends data, waits for receipt of data then stops daq.

## 1.0.0

* [THORN-17] 1.0.0 release - all MCCS repos

## 0.25.0

* [SKB-761] Hardcode nof_antenna to number expected from library build.
* [THORN-24] Update devices to use MccsBaseDevice for mode inheritance.
* [THORN-27] Add `BandpassDaq` property to DaqReceiver. Where this is `True` these Daqs will automatically attempt to keep bandpass monitoring running.

## 0.24.0

* [SKB-766] Reject multiple calls to DAQ.Start() in a row.
* [SKB-746] MccsTile.Off() now works in DevState ALARM.

## 0.23.1

* [SKB-702] SpsStation takes multiple attempts for all calibration coefficients to be applied
* [THORN-5] Add Tile beamformer test to self-check.
* [THORN-12] Add methods/attribute to measure data rate through DAQ network interface.
* [THORN-13] Add station beam data rate test to self-check.

## 0.23.0

* [MCCS-2256] Removed cabinetbanks.

## 0.22.0

* [MCCS-2330] Seperate alarms attribute into constituents.

## 0.21.3

* [SKB-705] Allow graceful handling of DaqReceiver restart. Restart running tasks on DaqHandler
* [THORN-2] Extend Tile Control and Health Monitoring following Firmware Release 6.2.0
* [MCCS-2330] Update pytango to 10.0.0
* [THORN-10] Update self-check to mark test data

## 0.21.2

* [THORN-3] Bump TPM FPGA Firmware to version 6.2.0 in SPSHW
* [THORN-59] Fix race condition (intermittent failure in unit test)
* [THORN-48] Fix mock tile device builder by including attributes
* [THORN-64] Fix rficount change events

## 0.21.1

* [THORN-57] Fix python package build bug that prevented publication of python wheel for 0.21.0

## 0.21.0

* [SKB-687] Do not automatically initialise TPM when initialised or synchronised.
* [THORN-48] Update deploy submodule.
* [THORN-50] Add PreaduAttenuation device property to MccsTile
* [SKB-683] SpsStation initialise fails fpgatimes check
* [SKB-703] Add a thread that establishes communication with the DAQ client
* [THORN-49] Fix shared register map bug.
* [THORN-39] Update ska-low-mccs-common to 0.15.6

## 0.20.1

* [THORN-37] Pull in downstream update for proxies to use DevSource.DEV
* [THORN-40] Update RAL platform spec for new TPMs

## 0.20.0

* [THORN-47] Add CspRounding property to SpsStation

## 0.19.0

* [LOW-1131] Expose SPS Station as a LoadBalancer
* [THORN-1] Multi-class device server endpoint
* [MCCS-2026] Add RFI counters
* [MCCS-2299] Add functional test for reading attributes on hardware.
* [MCCS-2319] ddr_interface points failing health when running a scan
* [MCCS-2328] Add enable/disable ADCs, add delays to test generator

## 0.18.1

* [SKB-610] Add StationID to Daq config and propagate to HDF5 metadata.

## 0.18.0

* [MCCS-2273] Add DAQ tests so SpsStation.SelfCheck()
* [SKB-609] Revert changes made in SKB-520.
* [MCCS-2265] Fix abortCommand() when turning station on.
* [MCCS-2309] Add property "device_property" for setting arbitrary properties.
* [MCCS-2182] Deploy PDU device with MCCS
* [MCCS-2300] Add support for starting/stopping/configuring the pattern generator in MccsTile.
* [MCCS-2278] Change health and state rollup/aggregation for SpsStation to reduce frequency of it entering `DevState.UNKNOWN`.

## 0.17.7

* [SKB-596] MccsTile producing too many logs

## 0.17.6

* [SKB-507] Added `ppsDelaySpread` attribute to `SpsStation` to track `ppsDelay` drifts. This has been incorporated into the HealthModel and will result in HealthState.DEGRADED when the `ppsDelaySpread` is observed to be >4 samples and FAILED when >10. Added `ppsDelayDrift` attribute to `MccsTile` to track difference between current `ppsDelay` and its value at initialisation. Results in Tile HealthState.DEGRADED when >4 samples and FAILED when >10.

## 0.17.5

* [MCCS-2295] Mark attributes as invalid when MccsTile is OFF
* [SKB-520] Correct Tile attribute quality reporting bug.
* [MCCS-2258] Add test_ral_low manual stage to pipeline.
* [SKB-447] Subrack health board current fix

## 0.17.4

* [SKB-519] Prevent subrack from sticking in UNKNOWN after a failed poll.

## 0.17.3

* [SKB-433] Allow aborting of SendDataSamples()
* [MCCS-2259] Add channeliser rounding property

## 0.17.2

* [MCCS-1979] Correct tile health monitoring for single 40g QSFP
* [SKB-426] Remove ADA voltages from health rollup
* [SKB-526] Fix channeliser rounding ordering
* [SKB-431] Converted Daq.Stop to a LongRunningCommand to avoid CORBA timeouts.
* [SKB-433] Update SpsStation to use ThreadPools

## 0.17.1

* [SKB-524] Update ska-low-mccs-daq dependency to allow specifying resources for DAQ receiver Pods.
* [LOW-995] Speed up SpsStation initialisation by reducing delay between TPM operations.
* [LOW-991] Fix bug in platform spec parsing introduced by new spec schema.
* [MCCS-2230] Respect default receiver interface configured in DAQ receivers via environment.
* [SKB-494] Update DAQ to support new SPEAD format.

## 0.17.0

* [MCCS-2141] Update ska-tango-base to 1.0.0
* [MCCS-2222] Include MccsTile attributes added as part of MCCS-2059 in the EDA config.

## 0.16.1

* [LOW-952] Point at ska-low-tmdata for AA0.5 telmodel data
* [MCCS-2216] Support nulls in chart values
* [MCCS-2223] Fix static delay docs

## 0.16.0

* [MCCS-2135] Pull versions of aavs-system and pyfabil based on tags rather than specific commits.
* [MCCS-2014] Add support for SP-3800 in MccsTile and SpsStation.
* [MCCS-2213] Remove local platform specs and templates and instead pull them from TelModel.
* [MCCS-2215] Update to latest version of `ska-low-mccs-common`
* [MCCS-2190] Update attributes to only push change events when the value changes.
* [SKB-452] Update Tile so that if not initialised or synchronised when its subrack reports power `ON` it will initialise itself.
* [SKB-324] [SKB-387] Change subrack fan speed parameter to require an integer to avoid an exception being raised by the SMB. Update local cached value of `SpsStation.SetChanneliserRounding` properly.
* [SKB-460] Fix inconsistency in `ApplyPointingDelays` command naming. Fix an off-by-one error in `ApplyPointingDelays`. Add attributes to Tile and Station containing the last pointing delays.
* [MCCS-2202] Update to the latest platform specs, helm templates and daq version.
* [MCCS-2200] Re-order attributes to greatly reduce the chance of encountering a cpptango segfault.
* [MCCS-2191] Move a lot of Daq configuration to the Daq repo and remove from this one.
* [MCCS-2210] Fix `UpdateStaticDelays` bug to properly allow Tiles to have different delays.
* [SKB-435] Improve defaults for some parameters, cast tuples to lists when comparing with lists, add info metadata block. Generally improve Tile health issues.
* [MCCS-2200] Add `retry_command_on_exception` to improve reliability when facing timeouts.
* [MCCS-2059] Add monitoring point attributes to MccsTile.
            Update ska-tango-util to 0.4.11
            Rename 'CHANGELOG' to 'CHANGELOG.md'
* [LOW-938] Add `ska-low-deployment` as `.deploy` submodule containing all helmfile templates and remove them locally.
* [MCCS-1508] Improve monitoring of overheating event.
* [MCCS-2200] Remove tile_info from polling loop (takes too long) and add claiming of hardware lock from a bad rebase.
* [MCCS-2189] Add ability to expose Daq's data services. Update relevant helmfile templates.
* [MCCS-2197] Correct `AcquireDataForCalibration` command to properly clear the LRC queue so it doesn't fill to capacity.
* [MCCS-2195] Fix an "off by one" indexing error in station component manager.
* [MCCS-1507] Reimplement TileComponentManager as a PollingComponentManager. Removes TileOrchestrator. Fixes SKB-281.
* [SKB-408] Change polling to push archive events when a value is polled instead of only on change.
* [MCCS-2189] Update to latest daq version and 0.6.0 specs
* [MCCS-2078] Add `tile.tile_info` attribute

## 0.15.0

* [MCCS-2176] Update RAL Platform Spec
* [MCCS-2044]: Fix automerge issues
* [MCCS-2044] Add AcquireDataForCalibration method to SpsStation.
* [MCCS-1530] Add functional testing for health computation and aggregation
* [MCCS-2180] CSP ingest IP
* [MCCS-2153] Add MCCS schemas to TelModel
* [MCCS-2048] [MCCS-2114] Add InitialiseStation to the self check list + set src IP before initialise
* [SPRTS-101]: prevent subrack from staying in UNKNOWN when polling fails
* [MCCS-2116]: Fix timeout error in spsStation.StopDataTransmission
* [MCCS-2121]: Update platform spec
* [MCCS-2117] Update ska-low-mccs-daq-interface to use gRPC wait_for_ready flag.
* [MCCS-2041] remove references to pyfabil tpm
* [MCCS-2120] Support DAQ data sync
* [MCCS-2109]: Reject calls to SpsStation.Off.
* [MCCS-2041]: Add configurable shutdown temperatures.
* [MCCS-2111]: Correct TileProgrammingState pushing.
* [MCCS-2113]: Remove the postgresql dependency. No longer used.
* [MCCS-2048] StationSelfCheckManager
* [MCCS-2021]: Changes to get mccs deployed at RAL
* [MCCS-2108] Fix docs
* [MCCS-2107] remove deprecated environments
* [MCCS-1507] update test to use tile simulator
* [MCCS-2054] [MCCS-2035] Remove calibration devices
* [MCCS-2103] gateway support
* [MCCS-2037] Update Tile temperatures to push ALARM
* [MCCS-1507] update tile simulator interface
* [MCCS-2060] Add eda-config.yaml with all spshw attributes.
* [MCCS-2095] Fix antenna mapping bug
* [SPRTS-126]: expose missing health structures and fix default health parameters
* [MCCS-2089] Add PyPi as source for Poetry and update daq image used.
* [MCCS-2040] Link functional tests to requirements
* [MCCS-2084] Fix cluster domain configuration issue.
* [MCCS-1793] Update aavs system tag
* [MCCS-1883] Add bandpass attribute to sps station
* [MCCS-2070] string keys
* [MCCS-2076] Update ska-low-mccs-common dependency
* [MCCS-1988] Add SpsStation.UpdateCalibration()
* [MCCS-1998] - Update spsstation task_callback with command result
* [MCCS-2008] Fix Tile Simulator crash in timing thread
* [MCCS-2056] Make antenna config as agnostic as possible
* [MCCS-2066] station address handling
* [MCCS-1995] -dirty fix
* [MCCS-1780] Cannot stop beam data
* [MCCS-1982] Implement single 40G connection in MCCS
* [MCCS-1995] values schema
* [MCCS-1970] Fix tile state discovery and add test
* [MCCS-1961] Update rounding attributes
* [MCCS-1986] Fix delay mapping
* [MCCS-1986] Fix adc_data
* [MCCS-1551] Functional tests for the bandpass monitor process
* [MCCS-1983] Map antenna order to channel order in SpsStation.LoadPointingDelays
* [MCCS-1793] Fix pps-delay bug. It was being used for a correction and a delay incorrectly
* [MCCS-1978] infra-managed Low ITF credentials
* [MCCS-1925] Update ppsPresent to a DevBoolean, the EDA is configured for a boolean.
* [MCCS-2176] Update RAL platform spec to 0.5.0

## 0.14.0

* [MCCS-1957] Support deployment namespace override
* [SKB-280] Change type of SpsStation.preadulevels from int to float
* [SKB-278] Handle numpy arrays in SpsStationComponentManager.adc_power()
* [MCCS-1925] Update ppsPresent to push change events
* [MCCS-1880] Implement mechanism in SpsStation to retrieve antenna locations
* [MCCS-1959] Remove TaskExcecutorComponentManager base class from TpmDriver
* [MCCS-1884] Update SpsStation adcPower to push change and archive events
* [MCCS-1885] Add 'cadence' as arg to bandpass monitor
* [MCCS-1961] Update preaduLevels to push change events
* [SKB-273], [MCCS-1960] Add StationID as tango device property on MccsTile, set TileID property to be continuous 0-15
* [MCCS-1961] Fix FPGA Temperature Summary on SpsStation
* [MCCS-1966] Use infa-issued credentials for AAVS3
* [MCCS-1961] Update statis tile delays attribute to push
* [MCCS-1975] cabinet subnet handling
* [MCCS-1905] Latest TPM Firmware, AAVS-System and PyFABIL (sbf510 bitfiles)
* [MCCS-1918] Implement ADC equalisation in MCCS as tango command
* [MCCS-1764] MccsTIle bugs corrected

## 0.13.0

* [SKB-276] fix typo in MccsTile pps_delays -> pps_delay
* [SKB-274] Set SpsStation's proxies' source to DevSource.Dev

## 0.12.1

* [MCCS-1939] AAVS3 staging environment for MCCS repos
* [MCCS-1829] Helmfile cannot create more than 1 daq-server.
* [MCCS-1944] Get Chart.lock files under version control
* [MCCS-1949] Improve ska-low-mccs-spshw chart flexibility
* [MCCS-1881] Add property to SPSStation for a DAQ TRL
* [SKB-272] Tile stuck in Programmed "tileprogrammingstate"

## 0.12.0

* [LOW-637] Move pyfabil dependency from Alessio's BitBucket to SKA GitLab
* [LOW-637] Update ska-tango-util to 0.4.9
* [LOW-637] Update ska-low-mccs-daq to 0.6.0
* [LOW-612] Fix old pyfabil ref
* [LOW-637] Update makefile repo and use appVersion as default tag in Helm chart
* [MCCS-1023] Corrected On sequence in SpsStation. Added SpsStation.Initialise command to reinitialise tiles. Corrected TileSimulator to manage configuration commands
* [MCCS-1867] DAQ directory subsystem slug incorrect
* [MCCS-1859] support arbitrary helm values
* [MCCS-1857] refactor helmfile templates
* [MCCS-1797] Configure EDA for bandpass data
* [MCCS-1805] Update calibration table field to DOUBLE PRECISION
* [MCCS-1631] Add bandpass monitoring
* [MCCS-1811] - Add functional tests using daq-handler.
* [MCCS-1805] Update station calibrator chart.
* [MCCS-1830] Remove skip on test.
* [MCCS-1592] Gherkin for bandpass monitor functional tests
* [LOW-612] move preADU set/get to pyaavs

## 0.11.0

* [MCCS-1851] Update dependencies
* [MCCS-1845] Support disabling SPS
* [MCCS-1831] SKUID as a platform service
* [LOW-589] PreADU attenuations aren't set correctly
* [MCCS-1752] Dashboard for SpsStation
* [MCCS-1724] Add SPEAD test
* [MCCS-1758] Make logging ADR-55 compliant
* [MCCS-1791] ignore external stimuli when offline
* [MCCS-1783] TANGO state not being updated in MccsTile.
* [MCCS-1781] Fix indentation bug in values file.
* [MCCS-1777] Fix DAQ.Start task_callback error.
* [LOW-612] Move preADU set/get methods to pyaavs.

## 0.10.0

* [MCCS-1775] Fix bug in deployment configuration for minikube platforms
* [MCCS-1762] update to pytango 9.4.2
* [MCCS-1697] Support tangodb being provided as a platform service, so we don't need to deploy it ourselves

## 0.9.0

* [MCCS-1690] remove ska-tango-base
* [MCCS-1682] pull in daq chart
* [MCCS-1681] remote platform spec
* [MCCS-1678] pair programming updates
* [MCCS-1587] Outline plan to implement the Functional test shows DAQ metadata are
* [MCCS-1671] Fix intermittent SpsStation Initialise test
* [MCCS-1670] support multiple stations in clusters
* [MCCS-1593] Connect metadata to daq output
* [MCCS-1664] Add noise to the simulated bandpass
* [MCCS-1610] helmfile
* [MCCS-1663] Fix key error in stop_sending_data.
* [MCCS-1546] Update the IntegratedChannelDataSimulator to create simulated bandpass data

## 0.8.0

* [MCCS-1547] Tile Component Manager and TpmDriver to use the new TileSimulator
* [MCCS-1650] Updating TPM Firmware to sbf416 version

## 0.7.1

* Updated make submodule.

## 0.7.0

* [MCCS-1565] Updated TPM Driver to Support 40G Gateway
* [MCCS-1644] Update station name to spsstation
* [MCCS-1623] Update tango preadulevels type.
* [MCCS-1456] DAQ Functional Tests
* [MCCS-1623] Modified TPM driver to support TPM 1.6 preADU
* [MCCS-1636] Use ska-ser-sphinx-theme
* [MCCS-1633] Update /docs/src/_static/img/ in MCCS repos
* [MCCS-1589] Skuid added in the spshw umbrella
* [MCCS-1579] Add calibration store device, and PostgreSQL database for data storage
* [MCCS-1518] No warning given if tile device initialised without subrack fqdn
* [MCCS-1605] Fix intermittent health state test
* [MCCS-1627] Dependency update
* [MCCS-1613] Add version logging to device init

## 0.6.0

* [MCCS-1539] DAQ receiver Tango device
* [MCCS-1529] Kwargs refactor
* [MCCS-1569] [MCCS-1570] [MCCS-1572] Calibration store device, mock field station device, station calibrator device
* [MCCS-1451] Tile simulator improvements
* [mccs-1419] Jupyter notebooks to generate 4 and 8 beams.
* [MCCS-1525] Tile health model fixes
* [MCCS-1387] Subrack health

## 0.5.0

* [MCCS-1412] Chart fixes and improvements
* [MCCS-1390] Add rules for Tile health
* [MCCS-1388] Add rules for SpsStation Health
* [MCCS-1493] Bugfix: correct lmc_param keys
* [MCCS-1408] new AAVS3 and Low-ITF facility spec
* [MCCS-1501] chart template bugfix

## 0.4.0

* [MCCS-1495] Inline facility data
* [MCCS-1418] Added notebook to generate a beam from a single TPM input.
* [MCCS-1441] Update tile simulator
* [MCCS-1449] Health cleanup
* [MCCS-1267] Added Station commands to set pointing delays
* [MCCS-1427] JSON validation
* [MCCS-1081] Modify MCCS tile to support AAVS tile monitoring points
* [MCCS-1438] support enable above instance level
* [MCCS-1429] Update iTPM bitfiles to version sbf415
* [MCCS-1257] Station initialisation.
* [MCCS-1360] Fix bug in MccsTile config
* [MCCS-1325] Station test harness

## 0.3.2

* LOW-386 - UNKNOWN / OFF bugfix
* MCCS-1351 - Revert subrack_fan_speeds change
* MCCS-1346 - TPM initialisation bugfix

## 0.3.1

* LOW-386   - subrack_fan_speeds -> subrack_fan_speed

## 0.3.0

* MCCS-1343 - Final static type check of tile tests post refactor
* MCCS-1339 - use ska-tango-testing
* MCCS-1324 - Static type checking of tile in ska-low-mccs-spshw
* MCCS-1239 - xray upload
* MCCS-1216 - Add Ingress to Jupyterhub
* MCCS-1225 - k8s-test-psi-low
* MCCS-1257 - Added skeleton SpshwStation device.
* LOW-386   - use correct component manager attr in GetArpTable
* MCCS-1236 - Attach xray tickets to feature file
* MCCS-1258 - new subrack device

## 0.2.1

* MCCS-1318 - Fix pyfabil/aavs commit SHAs
* MCCS-1316/ MCCS-1319 - add facility yaml files

## 0.2.0

* MCCS-1256 - External simulator
* MCCS-1148 - Fix bug with incorrect reporting of Tile On/Off result

## 0.1.0

* MCCS-1292 - Move any changed tile & subrack files from ska-low-mccs
* MCCS-1218 - Generate new repository mccs-spshw
