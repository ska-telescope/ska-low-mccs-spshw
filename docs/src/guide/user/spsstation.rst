=======================
SpsStation Tango Device
=======================

The ``SpsStation`` Tango device orchestrates a number of Tango devices that make up a station's SPS hardware.


.. uml:: device_interactions.uml


Typically, an ``SpsStation`` is responsible for 2 subracks, and 16 TPMs. This is the standard
configuration for a station: each TPM has 32 ADC channels, covering the X and Y polarisations of 16 antennas,
so a station with 16 TPMs has 512 ADC channels in total, i.e. a full 256-antenna
station. This is the typical configuration, but the ``SpsStation`` device can be configured to manage any number
of subracks and TPMs, which is useful for testing in hardware facilities such as the ITF or RAL.

It is worth familiarising yourself with the physical SPS cabinet to 
understand how the Tango Devices map to physical topology.

To understand an ``SpsStation``'s ability to operate, we can use its ``healthState`` and ``healthReport``
attributes (see ``HealthState`` (https://developer.skao.int/projects/ska-control-model/en/latest/health_state.html)).
The health of the SpsStation is illustrated, in simplified form, in the diagrams below:


.. image:: images/sps_station_rollup_failed.png
   :width: 1000pt

|

.. image:: images/sps_station_rollup_degraded.png
   :width: 1000pt


Although potentially beyond the scope of this document, the following image gives some insight into how the
``HealthRollup`` class is used.


.. image:: images/sps_station_rollup.png
   :width: 1000pt

This can help you interpret the reports you can get from the SpsStation device's ``healthReport``, and how to
trace them back to the underlying inputs causing the issue.

Example ``healthReport``
-------------------------

``healthReport`` shows only the health sources that are not ``OK``. For a station with 2 subracks and 4 tiles,
with all sources healthy, ``healthReport`` is empty:

.. code-block:: json

   {}

Each source that is not ``OK`` has an entry, with the name of its ``HealthState`` (``DEGRADED``, ``FAILED`` or
``UNKNOWN``). Tiles and subracks are in the ``subracks`` and ``tiles`` dictionaries, which match the
``k-of-n voting gate`` boxes in the diagrams above. The ``details`` key gives the reason and the remedy of each
source that is not ``OK``.

For example, if ``low-mccs/tile/s8-1-tpm02`` alone reports ``DEGRADED`` because of a high board temperature,
``healthReport`` is:

.. code-block:: json

   {
     "tiles": {
       "low-mccs/tile/s8-1-tpm02": "DEGRADED"
     },
     "details": {
       "low-mccs/tile/s8-1-tpm02": {
         "reason": "temperatures_board is in ATTR_WARNING",
         "remedy": "The tile's own health checks raised this: the attributes named are outside the limits in their attribute configuration. Read them for their current values, and check the tile's logs."
       }
     }
   }

The overall ``healthState`` is still ``OK``. The ``tiles`` threshold is ``(1, 1, 2)``, as the diagrams above
show. Thus one degraded tile does not degrade the station: a second degraded tile is necessary.

For all the sources, reasons and remedies, see :doc:`health_report`.

Drilling down
-------------
If a specific Tile or Subrack is reporting ``DEGRADED`` or ``FAILED``, you should then 
check the ``HealthState`` and ``healthReport`` attributes of the offending device. 
This may already be presented in a dashboard, but if not, 
you can read the attribues directly from the device using the Tango Device API.
(https://tango-controls.readthedocs.io/projects/pytango/en/v10.3.1/tutorial/servers.html).
