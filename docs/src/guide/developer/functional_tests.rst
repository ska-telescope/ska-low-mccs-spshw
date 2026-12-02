=====================================
Running functional tests on a station
=====================================

The functional tests in ``tests/functional`` are not tied to a particular
station. They target whichever station you choose, and work out its layout
from the deployment.

Choosing the station
--------------------

These variables select what the tests run against. ``make k8s-test`` passes
them to the test runner pod.

``STATION_LABEL``
   The station under test, e.g. ``stfc-ral-3``. The tests talk to
   ``low-mccs/spsstation/<STATION_LABEL>`` and its devices.
   When unset, the tests target the CI stations: ``real-daq-1`` for the
   DAQ, bandpass and health tests, and ``ci-1`` for the rest.

``SUBRACK_ID`` and ``TILE_ID`` (optional)
   The subrack and tile to use in tests that exercise one device.
   When unset, the tests read the SpsStation ``SubrackFQDNs`` and
   ``TileFQDNs`` properties and use the lowest-numbered subrack and tile.

``HW_DEPLOYMENT``
   Set this for a deployment with real TPMs and subracks. It passes
   ``--hw-deployment`` to pytest. Scenarios that need hardware only run when
   it is set, and scenarios that need simulators only run when it is not.
   Known differences between hardware and simulators, such as the data
   type the TPMs send, depend on this flag, not on the station name.

For example, to deploy to station ral-3 and test it:

.. code-block:: bash

   make k8s-install-chart K8S_HELMFILE_ENV=ral-3
   make k8s-test STATION_LABEL=stfc-ral-3 HW_DEPLOYMENT=true

In CI, set the same variables on the job. See ``ral-low-k8s-test`` (ral-2)
and ``ral-4-k8s-test`` (ral-4) in ``.gitlab-ci.yml``. ``ral-4-k8s-test``
shows how to add a station: extend ``ral-low-k8s-test`` and override
``K8S_HELMFILE_ENV``, ``STATION_LABEL`` and the report paths.

Writing station-agnostic tests
------------------------------

* Use the ``station_label`` fixture (or ``station_name``, where a step
  provides it). Do not read ``STATION_LABEL`` directly, and do not hard-code
  a station name.
* Use the ``subrack_id`` and ``tile_id`` fixtures rather than fixed device
  numbers.
* If a scenario needs a certain kind of station, start it with
  ``Given this test is running against a hardware station.`` (or
  ``a simulated station``) rather than naming a station.
* If behaviour differs on hardware, branch on the ``hw_context`` fixture.
* A test module can choose a different default station by overriding the
  ``station_label`` fixture with
  ``tests.harness.get_station_label(default=...)``. ``STATION_LABEL`` still
  takes precedence.
