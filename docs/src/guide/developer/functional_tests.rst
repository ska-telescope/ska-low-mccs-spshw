================
Functional tests
================

The functional tests in ``tests/functional`` run against one of three
environments: an in-process Tango test context, or a deployed station with
simulated or real hardware. They are not tied to a particular station.

Environments
------------

=================  ======================================  ================================
Environment        pytest flags                            Devices under test
=================  ======================================  ================================
``test_context``   none                                    started in-process by the harness
``simulated``      ``--true-context``                      a deployed station with
                                                           simulated TPMs and subracks
``hardware``       ``--true-context --hw-deployment``      a deployed hardware station
=================  ======================================  ================================

The pytest header line ``functional environment: ...`` shows the
environment, station, subrack and tile of a run.

The test context starts one SpsStation, one simulated subrack and two tiles
(``tpm01`` and ``tpm02``), with logical tile IDs 0 and 1 as in a
deployment. It has no DAQ and no Tango database.

Tagging scenarios
-----------------

Tag a ``Scenario`` or ``Feature`` with the environments it needs:

``@true_context``
   any deployed station, simulated or hardware.
``@hardware``
   a hardware station only.
``@simulated``
   a deployed simulated station only.

An untagged scenario runs in every environment, including the test
context. A scenario the environment cannot run is skipped at collection,
before its fixtures are set up. Plain pytest tests use
``@pytest.mark.hardware`` and so on. Tags are pytest markers, so ``-m``
selects a tier.

Leave a scenario untagged when the simulators model what it checks. Tag it
when it needs a DAQ, real hardware timing or firmware behaviour.

Running
-------

In the test context:

.. code-block:: bash

   uv run pytest tests/functional -n 16

Against a deployment, ``make k8s-test`` passes ``--true-context``, and
``--hw-deployment`` when ``HW_DEPLOYMENT`` is set. For example, for ral-3:

.. code-block:: bash

   make k8s-install-chart K8S_HELMFILE_ENV=ral-3
   make k8s-test STATION_LABEL=stfc-ral-3 HW_DEPLOYMENT=true

These variables select what a deployed run targets:

``STATION_LABEL``
   The station under test, e.g. ``stfc-ral-3``. When unset, the tests use
   the CI stations: ``real-daq-1`` for the DAQ, bandpass and health tests,
   and ``ci-1`` for the rest.
``SUBRACK_ID``, ``TILE_ID`` (optional)
   The subrack and tile for single-device tests. When unset, the
   lowest-numbered ones in the station's ``SubrackFQDNs`` and
   ``TileFQDNs`` are used.
``HW_DEPLOYMENT``
   Set for a deployment with real TPMs and subracks.

A deployed station is assumed to be available; if it is not, tests fail.

In CI, set the same variables on the job: see ``ral-low-k8s-test`` and
``ral-4-k8s-test`` in ``.gitlab-ci.yml``. To add a station, extend
``ral-low-k8s-test`` and override ``K8S_HELMFILE_ENV``, ``STATION_LABEL``
and the report paths.

Writing tests
-------------

* Get devices from ``functional_test_context``, or from the ``station``,
  ``station_tiles`` and ``stations_devices_exported`` fixtures built on it.
  These work in every environment. Do not create a ``tango.DeviceProxy``
  directly: it cannot reach a device in the test context.
* Read device properties with
  ``functional_test_context.get_device_property(device, name)``, not
  ``DeviceProxy.get_property``. In the test context it returns the value
  the harness configured. Writing properties needs a deployment.
* Use the ``station_label``, ``subrack_id`` and ``tile_id`` fixtures. Do not
  read ``STATION_LABEL`` or hard-code station names or device numbers.
* Choose where a scenario runs with a tag, not a ``Given`` step or
  ``pytest.skip``. Where behaviour differs on hardware, branch on the
  ``hw_context`` fixture: tags decide whether a scenario runs,
  ``hw_context`` decides what it expects.
* A module can change its default station by overriding ``station_label``
  with ``tests.harness.get_station_label(default=...)``. ``STATION_LABEL``
  still takes precedence.

Troubleshooting
---------------

``FileNotFoundError`` for a ``.feature`` file under another path
   Stale ``__pycache__`` files compiled from a checkout at a different
   path. Delete the ``__pycache__`` directories under ``tests`` and
   ``src``.
