MccsTile health
===============

Tango attributes and their configuration
-----------------------------------------

Every monitoring point on ``MccsTile`` (temperatures, voltages, currents, PLL
lock status, and so on) is exposed as a Tango attribute. Alongside its value,
every Tango attribute carries a **quality factor**
(``tango.AttrQuality``), which is one of:

- ``ATTR_VALID`` - the value is within its configured normal range.
- ``ATTR_WARNING`` - the value has crossed a configured warning threshold.
- ``ATTR_ALARM`` - the value has crossed a configured alarm threshold.
- ``ATTR_INVALID`` - the value is not currently valid (for example, not yet
  read from hardware).

For numeric attributes, the thresholds that drive this quality factor are
configured on the attribute itself, via the ``min_alarm``, ``max_alarm``,
``min_warning`` and ``max_warning`` parameters. These are the same
parameters returned by
`DeviceProxy.get_attribute_config_ex <https://tango-controls.readthedocs.io/projects/pytango/en/latest/api/client_api/device_proxy.html#tango.DeviceProxy.get_attribute_config_ex>`_,
and they can be inspected or changed at runtime using the standard PyTango
attribute configuration API. **Tango itself** is responsible for comparing
each new value against these thresholds and computing the resulting quality
factor whenever the attribute is updated - ``MccsTile`` does not compute
this quality factor itself.

``MccsTile`` declares a default value for some of these thresholds in the
attribute definition. The chart (class properties) and the platform's helmfile
values (device properties) override these defaults at deployment, and Tango
keeps the result as **configuration in the Tango database**. Thus you can
inspect or retune the thresholds per-deployment without a code change. See
:doc:`/guide/user/attribute_alarm_ranges` for where to set them.

Some non-numeric attributes (for example boolean status flags) do not have
alarm/warning thresholds in the Tango sense. For these, ``MccsTile``
computes the quality factor in software, for example treating a boolean
flag as ``ATTR_ALARM`` when it is in an unexpected state.

Every configured threshold and computed quality factor feeds into the
device's overall ``healthState``, via ``HealthRecorder``, described below.

HealthRecorder
--------------

``MccsTile`` does not derive ``healthState`` by re-evaluating raw monitoring
point values against a separate set of rules. Instead, it delegates this to
`HealthRecorder, documented here <https://developer.skao.int/projects/ska-low-mccs-common/en/latest/reference_material/health_recorder.html>`_,
a class in ``ska_low_mccs_common`` that derives a device's ``healthState``
and ``healthReport`` purely from the Tango **quality factors** of a
configured set of that device's own attributes.

``MccsTile`` uses ``TileHealthRecorder``
(``ska_low_mccs_spshw.tile.tile_health_recorder.TileHealthRecorder``), a
subclass that extends ``HealthRecorder`` to additionally derive **per-group**
health for each of its monitoring groups (temperature, voltage, current,
ADC, timing, I/O and DSP), exposed as the intermediate ``*Health`` attributes
(for example ``temperatureHealth``, ``voltageHealth``) mentioned under
`healthState`_ below. Which attributes belong to which group is itself
derived from ``attribute_monitoring_point_map``, described next.

Everything on this page only applies when the ``UseAttributesForHealth``
device property is ``True`` (the default, per ADR-115). When it is ``False``,
``MccsTile`` instead falls back to the legacy ``TileHealthModel``, which
re-evaluates raw values against its own rules rather than using
``HealthRecorder``. ``UseAttributesForHealth=False`` is **deprecated** and
due to be removed soon, along with ``TileHealthModel``.

Monitored attributes and their TPM monitoring points
-----------------------------------------------------

``MccsTile`` reads raw hardware values from the TPM via the tpm-api's
``get_health_status()`` call, which returns a nested dictionary of
monitoring points (stored on the device as ``tile_health_structure``). To
know which raw monitoring point feeds which Tango attribute, ``MccsTile``
keeps a dictionary, ``attribute_monitoring_point_map``:

- the **key** is the Tango attribute name (for example
  ``temperatures_fpga0``);
- the **value** is the dictionary traversal path (a list of keys) used to
  look up that monitoring point in the tpm-api monitoring point lookup
  table (for example ``["temperatures", "FPGA0"]``).

Each time new values are polled from hardware, ``MccsTile`` walks this path
into ``tile_health_structure`` to fetch the current value for every mapped
attribute, and pushes it as that attribute's new value.

The full map, as of this writing, is:

.. csv-table:: Tango attribute to TPM monitoring point mapping
   :header: "Tango attribute", "TPM monitoring point path"
   :widths: 30, 40

   "``timing_pps_present``", "``timing -> pps -> present``"
   "``timing_pps_period``", "``timing -> pps -> period``"
   "``temperatures_fpga0``", "``temperatures -> FPGA0``"
   "``temperatures_fpga1``", "``temperatures -> FPGA1``"
   "``temperatures_board``", "``temperatures -> board``"
   "``io``", "``io``"
   "``dsp``", "``dsp``"
   "``voltages``", "``voltages``"
   "``temperatures``", "``temperatures``"
   "``temperatures_adc0``", "``temperatures -> ADC0``"
   "``temperatures_adc1``", "``temperatures -> ADC1``"
   "``temperatures_adc2``", "``temperatures -> ADC2``"
   "``temperatures_adc3``", "``temperatures -> ADC3``"
   "``temperatures_adc4``", "``temperatures -> ADC4``"
   "``temperatures_adc5``", "``temperatures -> ADC5``"
   "``temperatures_adc6``", "``temperatures -> ADC6``"
   "``temperatures_adc7``", "``temperatures -> ADC7``"
   "``temperatures_adc8``", "``temperatures -> ADC8``"
   "``temperatures_adc9``", "``temperatures -> ADC9``"
   "``temperatures_adc10``", "``temperatures -> ADC10``"
   "``temperatures_adc11``", "``temperatures -> ADC11``"
   "``temperatures_adc12``", "``temperatures -> ADC12``"
   "``temperatures_adc13``", "``temperatures -> ADC13``"
   "``temperatures_adc14``", "``temperatures -> ADC14``"
   "``temperatures_adc15``", "``temperatures -> ADC15``"
   "``adcs``", "``adcs``"
   "``timing``", "``timing``"
   "``currents``", "``currents``"
   "``currents_fe0_mva``", "``currents -> FE0_mVA``"
   "``currents_fe1_mva``", "``currents -> FE1_mVA``"
   "``voltages_avdd3``", "``voltages -> AVDD3``"
   "``voltages_ddr0_vref``", "``voltages -> DDR0_VREF``"
   "``voltages_ddr1_vref``", "``voltages -> DDR1_VREF``"
   "``voltages_man_1v2``", "``voltages -> MAN_1V2``"
   "``voltages_mgt_avcc``", "``voltages -> MGT_AVCC``"
   "``voltages_mgt_avtt``", "``voltages -> MGT_AVTT``"
   "``voltages_mon_5v0``", "``voltages -> MON_5V0``"
   "``voltages_mon_3v3``", "``voltages -> MON_3V3``"
   "``voltages_mon_1v8``", "``voltages -> MON_1V8``"
   "``voltages_sw_avdd1``", "``voltages -> SW_AVDD1``"
   "``voltages_sw_avdd2``", "``voltages -> SW_AVDD2``"
   "``voltages_vin``", "``voltages -> VIN``"
   "``voltages_vm_agp0``", "``voltages -> VM_AGP0``"
   "``voltages_vm_agp1``", "``voltages -> VM_AGP1``"
   "``voltages_vm_agp2``", "``voltages -> VM_AGP2``"
   "``voltages_vm_agp3``", "``voltages -> VM_AGP3``"
   "``voltages_vm_agp4``", "``voltages -> VM_AGP4``"
   "``voltages_vm_agp5``", "``voltages -> VM_AGP5``"
   "``voltages_vm_agp6``", "``voltages -> VM_AGP6``"
   "``voltages_vm_agp7``", "``voltages -> VM_AGP7``"
   "``voltages_vm_clk0b``", "``voltages -> VM_CLK0B``"
   "``voltages_vm_clk1b``", "``voltages -> VM_CLK1B``"
   "``voltages_vm_ddr0_vtt``", "``voltages -> VM_DDR0_VTT``"
   "``voltages_vm_ddr1_vdd``", "``voltages -> VM_DDR1_VDD``"
   "``voltages_vm_ddr1_vtt``", "``voltages -> VM_DDR1_VTT``"
   "``voltages_vm_drvdd``", "``voltages -> VM_DRVDD``"
   "``voltages_vm_dvdd``", "``voltages -> VM_DVDD``"
   "``voltages_vm_fe0``", "``voltages -> VM_FE0``"
   "``voltages_vm_fe1``", "``voltages -> VM_FE1``"
   "``voltages_vm_mgt0_aux``", "``voltages -> VM_MGT0_AUX``"
   "``voltages_vm_mgt1_aux``", "``voltages -> VM_MGT1_AUX``"
   "``voltages_vm_pll``", "``voltages -> VM_PLL``"
   "``voltages_vm_sw_amp``", "``voltages -> VM_SW_AMP``"
   "``adcs_pll_status``", "``adcs -> pll_status``"
   "``io_jesd_interface_qpll_status_fpga0_status``", "``io -> jesd_interface -> qpll_status -> FPGA0``"
   "``io_jesd_interface_qpll_status_fpga0_count``", "``io -> jesd_interface -> qpll_status -> FPGA0``"
   "``io_jesd_interface_qpll_status_fpga1_status``", "``io -> jesd_interface -> qpll_status -> FPGA1``"
   "``io_jesd_interface_qpll_status_fpga1_count``", "``io -> jesd_interface -> qpll_status -> FPGA1``"
   "``io_f2f_interface_pll_status_fpga0_status``", "``io -> f2f_interface -> pll_status -> FPGA0``"
   "``io_f2f_interface_pll_status_fpga0_count``", "``io -> f2f_interface -> pll_status -> FPGA0``"
   "``io_f2f_interface_pll_status_fpga1_status``", "``io -> f2f_interface -> pll_status -> FPGA1``"
   "``io_f2f_interface_pll_status_fpga1_count``", "``io -> f2f_interface -> pll_status -> FPGA1``"
   "``io_f2f_interface_soft_error_fpga0``", "``io -> f2f_interface -> soft_error -> FPGA0``"
   "``io_f2f_interface_soft_error_fpga1``", "``io -> f2f_interface -> soft_error -> FPGA1``"
   "``io_f2f_interface_hard_error_fpga0``", "``io -> f2f_interface -> hard_error -> FPGA0``"
   "``io_f2f_interface_hard_error_fpga1``", "``io -> f2f_interface -> hard_error -> FPGA1``"
   "``timing_pll_status``", "``timing -> pll``"
   "``timing_pll_count``", "``timing -> pll``"
   "``timing_pll_40g_status``", "``timing -> pll_40g``"
   "``timing_pll_40g_count``", "``timing -> pll_40g``"
   "``timing_sync_time``", "``timing -> sync_time``"
   "``adcs_sysref_timing_requirements``", "``adcs -> sysref_timing_requirements``"
   "``adcs_sysref_counter``", "``adcs -> sysref_counter``"
   "``timing_clocks_fpga0``", "``timing -> clocks -> FPGA0``"
   "``timing_clocks_fpga1``", "``timing -> clocks -> FPGA1``"
   "``timing_clock_managers_fpga0_count``", "``timing -> clock_managers -> FPGA0``"
   "``timing_clock_managers_fpga0_status``", "``timing -> clock_managers -> FPGA0``"
   "``timing_clock_managers_fpga1_count``", "``timing -> clock_managers -> FPGA1``"
   "``timing_clock_managers_fpga1_status``", "``timing -> clock_managers -> FPGA1``"
   "``io_jesd_interface_lane_error_count_fpga0``", "``io -> jesd_interface -> lane_error_count -> FPGA0``"
   "``io_jesd_interface_lane_error_count_fpga1``", "``io -> jesd_interface -> lane_error_count -> FPGA1``"
   "``io_jesd_interface_link_status``", "``io -> jesd_interface -> link_status``"
   "``io_jesd_interface_resync_count_fpga0``", "``io -> jesd_interface -> resync_count -> FPGA0``"
   "``io_jesd_interface_resync_count_fpga1``", "``io -> jesd_interface -> resync_count -> FPGA1``"
   "``io_ddr_interface_initialisation``", "``io -> ddr_interface -> initialisation``"
   "``io_ddr_interface_reset_counter_fpga0``", "``io -> ddr_interface -> reset_counter -> FPGA0``"
   "``io_ddr_interface_reset_counter_fpga1``", "``io -> ddr_interface -> reset_counter -> FPGA1``"
   "``io_udp_interface_arp``", "``io -> udp_interface -> arp``"
   "``io_udp_interface_status``", "``io -> udp_interface -> status``"
   "``io_udp_interface_crc_error_count_fpga0``", "``io -> udp_interface -> crc_error_count -> FPGA0``"
   "``io_udp_interface_crc_error_count_fpga1``", "``io -> udp_interface -> crc_error_count -> FPGA1``"
   "``io_udp_interface_bip_error_count_fpga0``", "``io -> udp_interface -> bip_error_count -> FPGA0``"
   "``io_udp_interface_decode_error_count_fpga0``", "``io -> udp_interface -> decode_error_count -> FPGA0``"
   "``io_udp_interface_bip_error_count_fpga1``", "``io -> udp_interface -> bip_error_count -> FPGA1``"
   "``io_udp_interface_decode_error_count_fpga1``", "``io -> udp_interface -> decode_error_count -> FPGA1``"
   "``io_udp_interface_linkup_loss_count_fpga0``", "``io -> udp_interface -> linkup_loss_count -> FPGA0``"
   "``io_udp_interface_linkup_loss_count_fpga1``", "``io -> udp_interface -> linkup_loss_count -> FPGA1``"
   "``io_data_router_status_fpga0``", "``io -> data_router -> status -> FPGA0``"
   "``io_data_router_status_fpga1``", "``io -> data_router -> status -> FPGA1``"
   "``io_data_router_discarded_packets_fpgas``", "``io -> data_router -> discarded_packets``"
   "``dsp_tile_beamf``", "``dsp -> tile_beamf``"
   "``dsp_station_beamf_status``", "``dsp -> station_beamf -> status``"
   "``dsp_station_beamf_ddr_parity_error_count_fpga0``", "``dsp -> station_beamf -> ddr_parity_error_count -> FPGA0``"
   "``dsp_station_beamf_ddr_parity_error_count_fpga1``", "``dsp -> station_beamf -> ddr_parity_error_count -> FPGA1``"
   "``dsp_station_beamf_discarded_or_flagged_packet_count_fpga0``", "``dsp -> station_beamf -> discarded_or_flagged_packet_count -> FPGA0``"
   "``dsp_station_beamf_discarded_or_flagged_packet_count_fpga1``", "``dsp -> station_beamf -> discarded_or_flagged_packet_count -> FPGA1``"


healthState
-----------

``MccsTile`` derives its ``healthState`` from the quality factors of its
monitored attributes, via ``HealthRecorder`` (see above), rather than by
re-evaluating raw values against a separate set of rules. Its health always
reflects the **highest severity** quality factor currently reported by any
monitored attribute:

- If **any** monitored attribute is in ``tango.AttrQuality.ATTR_ALARM``,
  the device is ``FAILED``.
- If **none** are in ``ATTR_ALARM`` but **any** are in
  ``tango.AttrQuality.ATTR_WARNING``, the device is ``DEGRADED``.
- If all monitored attributes are ``ATTR_VALID``, the device is ``OK``.
- If none of the above apply (for example, attributes are ``ATTR_INVALID``
  and none are alarming or warning), the device is ``UNKNOWN``.

This severity ordering means a single alarming attribute is enough to fail
the device, regardless of how many other attributes are healthy, and a
single warning is enough to degrade it in the absence of any alarm.

The same worst-of-quality evaluation is also applied per monitoring group
(temperature, voltage, current, ADC, timing, I/O and DSP), each exposed as
its own intermediate ``*Health`` attribute (for example
``temperatureHealth``, ``voltageHealth``). The overall ``healthState`` is
the worst-of-quality result across all monitored attributes on the device.

TPM shutdown on a maximum alarm
-------------------------------

For some attributes, an alarm does more than change ``healthState``. When one
of these attributes goes above its ``max_alarm`` threshold, ``MccsTile`` runs
its ``Off`` command, which turns off the TPM:

- ``temperatures_board``
- ``temperatures_fpga0``
- ``temperatures_fpga1``

If ``MccsTile`` cannot read the alarm status of one of these attributes, it also
turns off the TPM, as a safety measure. ``MccsTile`` does not do this check
while the device is stopping.

healthReport
------------

``healthReport`` is a string attribute used to elaborate on the reason for
the current ``healthState``. Rather than being computed on demand,
``HealthRecorder`` subscribes to Tango change events on the monitored
attributes and keeps ``healthReport`` up to date as those events arrive:

- Whenever a monitored attribute pushes a change event, its latest value
  and quality factor are recorded.
- The device re-evaluates the worst-of-quality attribute(s) and, if the
  resulting ``healthState`` or report text has changed, updates
  ``healthReport`` accordingly.
- The report text identifies which attribute(s) are responsible for the
  current quality level, and their values, so that the cause of a
  ``DEGRADED`` or ``FAILED`` ``healthState`` can be identified without
  having to inspect every monitored attribute individually.

Because ``healthReport`` is driven by change events rather than polling, it
also needs to react to configuration changes that are not accompanied by a
new value - for example, tightening an alarm threshold on an attribute
whose value has not changed since it last updated. ``HealthRecorder``
handles this by also subscribing to attribute configuration change events,
and re-evaluating quality against the latest cached value whenever
thresholds are reconfigured.
