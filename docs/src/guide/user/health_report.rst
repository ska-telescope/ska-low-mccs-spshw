===========================
SpsStation health report
===========================

This page explains the ``healthReport`` attribute of the ``SpsStation`` device. It applies to the new health
model, which uses the ``HealthRollup`` class of ska-control-model. For an overview of the station health, see
:doc:`spsstation`.

Purpose
-------

``healthReport`` tells an operator two things:

1. Which health sources of the station are not ``OK``.
2. For each of these sources, the reason and the remedy.

The station also has ``healthState``. This is one value for the full station, for example ``DEGRADED``.
``healthReport`` gives the details behind that value.

Definitions
-----------

.. list-table::
   :header-rows: 1
   :widths: 20 80

   * - Term
     - Definition
   * - Health source
     - Any subdevices or check that provides the SpsStation with a health value that is used to determine the overall health of the station.
   * - Rollup
     - The Rollup mechanism is used to determine the overall health of a device from it's sources. This mechanism aggregates the health based on a set of pre defined rules.
   * - Summary
     - A dictionary containing all the health sources that failed and their health state.
   * - Details
     - A dictionary containing all the health sources that failed, detailed reasons and remedies.
   * - Report
     - The ``healthReport`` text. The station makes it from the summary and the details.

The full flow
-------------

.. figure:: images/health_report_flow.png
   :alt: The flow of health information from the tiles, subracks, WREN and tile attributes, through the
         station component manager and the rollup, to the healthState and healthReport events.

   The full flow, from the health sources to the ``healthReport`` event.

The health sources
------------------

The station has two types of health source.

**A. The station's own checks.** The station calculates these itself.

.. list-table::
   :header-rows: 1
   :widths: 25 50 25

   * - Source
     - What the station checks
     - Health when the check fails
   * - ``self``
     - Verifies that the PPS delay spread (``ppsDelaySpread``) of the Synchronised tiles is within correct ranges.
     - ``DEGRADED`` or ``FAILED``, from the thresholds.
   * - ``tile_programming_state``
     - Healthy if all tiles are Synchronised, or if all tiles are Off.
     - ``FAILED``
   * - ``beamformer_daisy_chain``
     - The beamformer chain, in stages: tiles on, tiles online, tiles initialised, destination IPs, data
       received.
     - ``FAILED``, or ``UNKNOWN`` if the station cannot verify it.
   * - ``tile_data_routing``
     - The last tile sends the station beam to CSP ingest. The station checks this only after CSP ingest is
       configured.
     - ``FAILED``, or ``UNKNOWN``.
   * - ``beamformer_flagged_count``
     - The last tile does not discard or flag beamformer packets.
     - ``DEGRADED``, or ``UNKNOWN`` if the count is invalid.

**B. Sub-devices.** These are each tile, each subrack, and WREN. Each device sends its own ``healthState``. The
station uses the TRL of the device as the source name.

The rollup puts the tiles in the group ``tiles``, and the subracks in the group ``subracks``.
Each group has thresholds. For example: one ``FAILED`` tile makes the station ``FAILED``, and two ``DEGRADED``
tiles make the station ``DEGRADED``.

Where the reason and the remedy come from
-----------------------------------------

.. figure:: images/health_report_reasons.png
   :alt: A source that is not OK gets its reason and remedy from a station check, from the tile or subrack
         healthReport, from WREN, or from a generic text.

   The four origins of a reason and a remedy.

**Station checks.** All the text is in the ``HealthDetailText`` enum, in ``station_health_details.py``. Some
texts contain values, for example the PPS delay of each tile. For the daisy chain, the first stage that fails
gives the reason. Thus the operator sees the step that went wrong.

**Tiles and subracks.** The station subscribes to the ``healthReport`` of each device. Then the station does
these steps:

1. It removes the attribute values from each line. This is done to avoid report spam from attributes moving outside their alarm thresholds.
2. It ignores "Health is OK".
3. It uses the remaining text as the reason.
4. It chooses the remedy from the attribute quality in the text:

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Text in the device report
     - Remedy
   * - ``ATTR_WARNING`` or ``ATTR_ALARM``
     - ``SUB_DEVICE_OUT_OF_LIMITS_REMEDY``: an attribute is out of its limits.
   * - ``ATTR_INVALID``, or the health is ``UNKNOWN``
     - ``SUB_DEVICE_UNREADABLE_REMEDY``: the device cannot read the attribute.
   * - Other text
     - ``SUB_DEVICE_RULES_REMEDY``: the health rules of the device found a problem.
   * - No report
     - ``SUB_DEVICE_NO_REPORT_REMEDY``, with the generic reason.

A device sends ``healthState`` and ``healthReport`` as two events, in either order. When the report changes,
the station sends it again with the current health of the device.

**WREN.** WREN use a ``healthInfo`` attribute to provide users with details and this is what is returned in the ``healthReport`` of the station.

If a source becomes ``OK``, the station removes its details. Thus old details cannot stay after the problem stops.
If a source is not ``OK`` and has no details, the report shows a generic reason and an empty remedy.

The effect of adminMode
-----------------------

.. figure:: images/health_report_admin_mode.png
   :alt: When adminMode is OFFLINE, all sources are UNKNOWN with the offline reason. When adminMode is ONLINE
         or ENGINEERING, each source is UNKNOWN with an awaiting reason until it reports.

   The reasons and remedies that adminMode sets.

As the station goes offline, the health state becomes UNKNOWN and each health source is labelled the same, and all the reasons and remedies given explain that the station is offline.

The health rollup works normal when it's online.

The report format
-----------------

This example comes from the real functions:

.. code-block:: json

   {
     "beamformer_daisy_chain": {"beamformer_daisy_chain": "FAILED"},
     "tiles": {"low-mccs/tile/t2": "DEGRADED"},
     "details": {
       "beamformer_daisy_chain": {"reason": "...", "remedy": "..."},
       "low-mccs/tile/t2": {"reason": "low-mccs/tile/t2 is DEGRADED", "remedy": ""}
     }
   }

* **The top part** is the standard ``health_report(summary)`` from ska-control-model. It shows only the
  sources that are not ``OK``, in their groups. Other tools already read this format, so it does not change.
* **The** ``details`` **key** is new. It is flat: each source is a key, whatever group it is in.

Threads and the push
--------------------

Many threads change the health: the event thread, the component manager threads, and the Tango command
threads. These threads do not make the report. They only emit a signal on the signal bus of ska-tango-base.

.. figure:: images/health_report_push.png
   :alt: Each thread calls _push_health_report, which emits a signal to the signal bus queue. The bus thread
         makes the report and pushes it if it changed.

   Only the bus thread makes and pushes ``healthReport``.

* Only the bus thread makes and pushes the report. Thus the reports go out in the correct order, and no lock
  is necessary.
* A thread that emits the signal does not wait. Thus a command that holds the Tango device monitor cannot
  deadlock with a push.
* The ``healthReport`` event and the ``healthState`` event have the same timestamp (``_health_timestamp``).
* If a command holds the Tango device monitor for more than 3.2 seconds, the push fails. The bus thread writes
  the error to the log. The next change sends a new report.

The old health model
--------------------

The old model is ``SpsStationHealthModel``. When the station uses the old model, the ``healthReport``
attribute gives the report of the old model. The new path still keeps its report, but it does not push it.

