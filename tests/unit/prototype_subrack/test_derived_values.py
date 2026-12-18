#  -*- coding: utf-8 -*
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""
Tests of the subrack values that are computed rather than read.

``DerivedValues`` needs no hardware client, so every test here builds one with
nothing but a logger.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Optional

import pytest

from ska_low_mccs_spshw.prototype_subrack import DerivedValues
from ska_low_mccs_spshw.prototype_subrack.constants import HEALTH_STATUS_KEY
from ska_low_mccs_spshw.subrack.subrack_data import SubrackData

MAX_SPEED = SubrackData.MAX_SUBRACK_FAN_SPEED


def health(**overrides: Any) -> dict[str, Any]:
    """
    Return a health status with both power supplies fitted and supplying.

    :param overrides: fields to replace, named as the health status field and
        the power supply, such as ``voltage_out_psu2``.

    :return: a health status.
    """
    psus: dict[str, Any] = {
        "present": {"PSU1": True, "PSU2": True},
        "voltage_in": {"PSU1": 230.0, "PSU2": 230.0},
        "voltage_out": {"PSU1": 12.0, "PSU2": 12.0},
    }
    for name, value in overrides.items():
        field, psu = name.rsplit("_", 1)
        psus[field][psu.upper()] = value
    return {"psus": psus}


class TestDerivedValues:  # pylint: disable=too-many-public-methods
    """
    Tests of the values that are computed rather than read.

    The mean and median arithmetic has its own tests, in
    ``tests/unit/subrack/test_subrack_attribute_filter.py``.
    """

    @staticmethod
    def _derived(logger: logging.Logger, **kwargs: Any) -> DerivedValues:
        """
        Return a derived values object.

        :param logger: a logger.
        :param kwargs: overrides passed to the constructor.

        :return: a derived values object.
        """
        return DerivedValues(logger, **kwargs)

    # ----------------
    # The fan rpm estimate
    # ----------------
    def test_estimate_scales_by_pwm_duty(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        A fan at half duty must estimate to twice its measured rpm.

        ``max_fan_errors`` is zero and the expected answer is not the maximum
        fan speed, so the replacement rule cannot supply the asserted value.

        :param logger: a logger.
        """
        derived = self._derived(logger, max_fan_errors=0)

        estimates = derived.estimate_max_fan_rpm([2600.0] * 4, [50.0] * 4)

        assert estimates == pytest.approx([5200.0] * 4)

    def test_unknown_input_gives_unknown_estimate(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        An unknown input must give an unknown estimate.

        :param logger: a logger.
        """
        derived = self._derived(logger)

        assert derived.estimate_max_fan_rpm(None, [50.0] * 4) is None
        assert derived.estimate_max_fan_rpm([100.0] * 4, None) is None

    def test_duty_is_floored(self: TestDerivedValues, logger: logging.Logger) -> None:
        """
        A zero pwm duty must not divide by zero.

        :param logger: a logger.
        """
        derived = self._derived(logger, max_fan_errors=0)

        estimates = derived.estimate_max_fan_rpm([1200.0] * 4, [0.0] * 4)

        assert estimates is not None
        # Floored at 10% duty, so 1200 rpm scales to 12000 rpm.
        assert estimates == pytest.approx([12000.0] * 4)

    def test_bad_value_is_replaced_then_reported(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        A bad estimate must be replaced, but only for a bounded number of calls.

        A fan that is genuinely slow must eventually be reported as measured.

        :param logger: a logger.
        """
        derived = self._derived(logger, max_fan_errors=3)
        stalled = [0.0] * SubrackData.FAN_COUNT
        full_duty = [100.0] * SubrackData.FAN_COUNT

        for _ in range(3):
            assert derived.estimate_max_fan_rpm(stalled, full_duty) == pytest.approx(
                [MAX_SPEED] * 4
            )

        assert derived.estimate_max_fan_rpm(stalled, full_duty) == pytest.approx(
            [0.0] * 4
        )

    def test_a_good_value_resets_the_counter(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        A good estimate must reset the counter for that fan.

        :param logger: a logger.
        """
        derived = self._derived(logger, max_fan_errors=2)
        full_duty = [100.0] * 4

        derived.estimate_max_fan_rpm([0.0] * 4, full_duty)
        assert derived.fan_error_counts == [1, 1, 1, 1]

        derived.estimate_max_fan_rpm([MAX_SPEED] * 4, full_duty)
        assert derived.fan_error_counts == [0, 0, 0, 0]

    def test_the_counter_is_per_fan(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        One bad fan must not use up the allowance of the others.

        :param logger: a logger.
        """
        derived = self._derived(logger, max_fan_errors=5)

        derived.estimate_max_fan_rpm(
            [0.0, MAX_SPEED, MAX_SPEED, MAX_SPEED], [100.0] * 4
        )

        assert derived.fan_error_counts == [1, 0, 0, 0]

    def test_tolerance_comes_from_max_fan_rpm_delta(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        A value inside the tolerance must pass through unchanged.

        :param logger: a logger.
        """
        derived = self._derived(logger, max_fan_rpm_delta=25.0)
        # 20% below the maximum, so inside the 25% tolerance.
        inside = [MAX_SPEED * 0.8] * 4

        estimates = derived.estimate_max_fan_rpm(inside, [100.0] * 4)

        assert estimates == pytest.approx(inside)
        assert derived.fan_error_counts == [0, 0, 0, 0]

    def test_unknown_input_clears_the_counters(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        An unknown reading must reset the fan counters.

        :param logger: a logger.
        """
        derived = self._derived(logger, max_fan_errors=5)
        derived.estimate_max_fan_rpm([0.0] * 4, [100.0] * 4)
        assert derived.fan_error_counts == [1, 1, 1, 1]

        derived.estimate_max_fan_rpm(None, None)

        assert derived.fan_error_counts == [0, 0, 0, 0]

    # ----------------
    # The noise filter
    # ----------------
    def test_every_filtered_key_is_filtered_on_its_own_samples(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        Each filtered key must be averaged, and only against its own samples.

        Two samples per key make the mean observable, and the three keys use
        different magnitudes, so a key that shares a buffer with another or
        skips filtering altogether gives the wrong answer.

        :param logger: a logger.
        """
        derived = self._derived(
            logger, attribute_filter_type="mean", attribute_filter_max_samples=5
        )

        derived.apply(
            {"tpm_currents": [0.0], "tpm_powers": [0.0], "tpm_voltages": [0.0]}
        )
        values: dict[str, Any] = {
            "tpm_currents": [10.0],
            "tpm_powers": [200.0],
            "tpm_voltages": [24.0],
        }
        derived.apply(values)

        assert values["tpm_currents"] == pytest.approx([5.0])
        assert values["tpm_powers"] == pytest.approx([100.0])
        assert values["tpm_voltages"] == pytest.approx([12.0])

    def test_a_bay_that_is_off_reads_as_nan(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        A bay the board reports as ``None`` must read as ``nan``.

        The board reports ``None`` for a bay whose TPM is powered off. Tango
        cannot push ``None`` inside a float spectrum, so the whole attribute
        would fail to update and the bays that are on would be lost with it.

        :param logger: a logger.
        """
        derived = self._derived(logger)
        values: dict[str, Any] = {"tpm_voltages": [12.0, None, 11.9, None]}

        derived.apply(values)

        assert values["tpm_voltages"][0] == pytest.approx(12.0)
        assert values["tpm_voltages"][2] == pytest.approx(11.9)
        assert math.isnan(values["tpm_voltages"][1])
        assert math.isnan(values["tpm_voltages"][3])

    @pytest.mark.parametrize("filter_type", ["mean", "median"])
    def test_a_bay_that_is_off_is_left_out_of_the_filter(
        self: TestDerivedValues, logger: logging.Logger, filter_type: str
    ) -> None:
        """
        A bay that is off must not drag down the average of the bays that are on.

        The filter skips ``nan``, so the bays that are on average against each
        other alone. Passing the board's ``None`` straight in raises instead.

        :param logger: a logger.
        :param filter_type: the noise filter to apply.
        """
        derived = self._derived(
            logger, attribute_filter_type=filter_type, attribute_filter_max_samples=5
        )

        derived.apply({"tpm_voltages": [12.0, None]})
        values: dict[str, Any] = {"tpm_voltages": [11.0, None]}
        derived.apply(values)

        assert values["tpm_voltages"][0] == pytest.approx(11.5)
        assert math.isnan(values["tpm_voltages"][1])

    def test_unknown_value_clears_the_filter(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        An unknown value must clear the sample window and stay unknown.

        A reading after the gap is averaged only against readings after it.

        :param logger: a logger.
        """
        derived = self._derived(
            logger, attribute_filter_type="mean", attribute_filter_max_samples=5
        )

        derived.apply({"tpm_currents": [10.0]})

        unknown: dict[str, Any] = {"tpm_currents": None}
        derived.apply(unknown)
        assert unknown["tpm_currents"] is None

        fresh: dict[str, Any] = {"tpm_currents": [20.0]}
        derived.apply(fresh)

        assert fresh["tpm_currents"] == pytest.approx([20.0])

    @pytest.mark.parametrize(
        "busy",
        [
            pytest.param({}, id="nothing read"),
            pytest.param({"subrack_fan_speeds": [4000.0] * 4}, id="no duty"),
            pytest.param({"subrack_fan_speeds_percent": [50.0] * 4}, id="no rpm"),
        ],
    )
    def test_an_absent_value_keeps_the_state(
        self: TestDerivedValues,
        logger: logging.Logger,
        busy: dict[str, Any],
    ) -> None:
        """
        A key the board was too busy to read must change nothing.

        Nothing is derived from an absent key, so the device keeps its last
        value. The filter samples and the fan counters are kept, so the next
        reading is still averaged against the one before the gap. The health
        status is absent in every case, so no count is derived either.

        :param logger: a logger.
        :param busy: the poll values, missing what the board was too busy for.
        """
        derived = self._derived(
            logger,
            max_fan_errors=5,
            attribute_filter_type="mean",
            attribute_filter_max_samples=5,
        )
        derived.apply(
            {
                "tpm_currents": [10.0],
                "subrack_fan_speeds": [1000.0] * 4,
                "subrack_fan_speeds_percent": [100.0] * 4,
            }
        )
        counts = derived.fan_error_counts
        assert counts != [0, 0, 0, 0], "the setup should leave a count to keep"

        values = dict(busy)
        derived.apply(values)

        assert values == busy, "nothing should be derived from an absent key"
        assert derived.fan_error_counts == counts

        after: dict[str, Any] = {"tpm_currents": [20.0]}
        derived.apply(after)

        assert after["tpm_currents"] == pytest.approx([15.0])

    def test_apply_reports_the_estimate(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        The estimate must reach the poll values when both fan readings do.

        :param logger: a logger.
        """
        values: dict[str, Any] = {
            "subrack_fan_speeds": [2600.0] * 4,
            "subrack_fan_speeds_percent": [50.0] * 4,
        }

        self._derived(logger, max_fan_errors=0).apply(values)

        assert values["subrack_max_fan_speeds"] == pytest.approx([5200.0] * 4)

    def test_clear_forgets_everything(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        ``clear`` must drop the fan counters and the filter samples.

        The client calls this when a poll fails.

        :param logger: a logger.
        """
        derived = self._derived(
            logger,
            max_fan_errors=5,
            attribute_filter_type="mean",
            attribute_filter_max_samples=5,
        )
        derived.apply({"tpm_currents": [10.0]})
        derived.estimate_max_fan_rpm([0.0] * 4, [100.0] * 4)
        assert derived.fan_error_counts == [1, 1, 1, 1]

        derived.clear()

        assert derived.fan_error_counts == [0, 0, 0, 0]
        fresh: dict[str, Any] = {"tpm_currents": [20.0]}
        derived.apply(fresh)
        assert fresh["tpm_currents"] == pytest.approx([20.0])

    # ----------------
    # The derived TPM currents
    # ----------------
    def test_tpm_currents_are_derived_from_powers_and_voltages(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        From API 1.8.0 each TPM current must be its power over its voltage.

        A bay with an unknown reading is unknown, which reads as ``nan``, and a
        bay with no voltage draws no current.

        :param logger: a logger.
        """
        values: dict[str, Any] = {
            "tpm_powers": [24.0, None, 6.0, 0.0],
            "tpm_voltages": [12.0, 12.0, None, 0.0],
        }

        self._derived(logger).apply(values, derive_tpm_currents=True)

        current, no_power, no_voltage, unpowered = values["tpm_currents"]
        assert current == pytest.approx(2.0)
        assert math.isnan(no_power)
        assert math.isnan(no_voltage)
        assert unpowered == 0.0

    def test_derived_tpm_currents_are_filtered(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        Derived TPM currents must pass through the filter, like read ones.

        :param logger: a logger.
        """
        derived = self._derived(
            logger, attribute_filter_type="mean", attribute_filter_max_samples=5
        )

        derived.apply(
            {"tpm_powers": [12.0], "tpm_voltages": [12.0]}, derive_tpm_currents=True
        )
        values: dict[str, Any] = {"tpm_powers": [36.0], "tpm_voltages": [6.0]}
        derived.apply(values, derive_tpm_currents=True)

        # The mean of 1 A and 6 A. Deriving from the filtered powers and
        # voltages would give 24 W / 9 V instead.
        assert values["tpm_currents"] == pytest.approx([3.5])

    def test_tpm_currents_are_unknown_when_the_powers_are(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        TPM powers the board could not supply must give unknown TPM currents.

        :param logger: a logger.
        """
        values: dict[str, Any] = {"tpm_powers": None, "tpm_voltages": [12.0]}

        self._derived(logger).apply(values, derive_tpm_currents=True)

        assert values["tpm_currents"] is None

    @pytest.mark.parametrize(
        "values",
        [{"tpm_voltages": [12.0]}, {"tpm_powers": [24.0]}],
        ids=["no powers", "no voltages"],
    )
    def test_tpm_currents_are_not_derived_when_an_input_was_not_read(
        self: TestDerivedValues, logger: logging.Logger, values: dict[str, Any]
    ) -> None:
        """
        A board that turned busy before both inputs were read gives no currents.

        The TPM currents are left out, so they keep their last value and their
        filter history, the same as any value a busy board does not read.

        :param logger: a logger.
        :param values: the poll values, with one input absent.
        """
        self._derived(logger).apply(values, derive_tpm_currents=True)

        assert "tpm_currents" not in values

    def test_read_tpm_currents_are_kept_unless_derived(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        Before API 1.8.0 the read TPM currents must stand as the board gave them.

        :param logger: a logger.
        """
        values: dict[str, Any] = {
            "tpm_currents": [0.5],
            "tpm_powers": [24.0],
            "tpm_voltages": [12.0],
        }

        self._derived(logger).apply(values)

        assert values["tpm_currents"] == pytest.approx([0.5])

    # ----------------
    # The dead power supply count
    # ----------------
    @pytest.mark.parametrize(
        ("health_status", "expected"),
        [
            pytest.param(health(), 0, id="both supplying"),
            pytest.param(health(voltage_out_psu2=0.0), 1, id="one not supplying"),
            pytest.param(
                health(voltage_out_psu1=0.0, voltage_out_psu2=0.0),
                2,
                id="neither supplying",
            ),
            pytest.param(
                health(present_psu2=False, voltage_out_psu2=0.0),
                0,
                id="one not fitted",
            ),
            pytest.param(
                health(voltage_in_psu2=0.0, voltage_out_psu2=0.0),
                0,
                id="one not fed",
            ),
        ],
    )
    def test_counting_dead_supplies(
        self: TestDerivedValues,
        logger: logging.Logger,
        health_status: dict[str, Any],
        expected: int,
    ) -> None:
        """
        A supply counts as dead only when it is fitted, fed and not supplying.

        :param logger: a logger.
        :param health_status: the health status to count from.
        :param expected: the count it should give.
        """
        assert self._derived(logger).count_dead_psus(health_status) == expected

    @pytest.mark.parametrize(
        ("health_status", "expected"),
        [
            pytest.param(None, None, id="no health status"),
            pytest.param("", None, id="a string"),
            pytest.param({}, None, id="no supplies"),
            pytest.param({"psus": ""}, None, id="supplies not a mapping"),
            pytest.param({"psus": {}}, None, id="no fields"),
            pytest.param(
                {"psus": {"present": {"PSU1": True, "PSU2": True}}},
                None,
                id="no voltages",
            ),
            pytest.param(
                {
                    "psus": {
                        "present": {"PSU1": True, "PSU2": True},
                        "voltage_in": {"PSU1": 230.0, "PSU2": 230.0},
                        "voltage_out": {"PSU1": 12.0},
                    }
                },
                None,
                id="one supply short of a reading",
            ),
            pytest.param(
                {
                    "psus": {
                        "voltage_in": {"PSU1": 230.0, "PSU2": 230.0},
                        "voltage_out": {"PSU1": 0.0, "PSU2": 0.0},
                    }
                },
                None,
                id="fitted not reported",
            ),
        ],
    )
    def test_a_health_status_that_does_not_say(
        self: TestDerivedValues,
        logger: logging.Logger,
        health_status: Any,
        expected: Optional[int],
    ) -> None:
        """
        A health status that does not say enough must not report a supply dead.

        The board does not always answer with a mapping, so a string has to be
        tolerated as well as a missing one.

        :param logger: a logger.
        :param health_status: the health status to count from.
        :param expected: the count it should give.
        """
        assert self._derived(logger).count_dead_psus(health_status) == expected

    @pytest.mark.parametrize(
        ("health_status", "expected"),
        [
            pytest.param(health(voltage_out_psu1=0.0), 1, id="one not supplying"),
            pytest.param(None, None, id="no health status"),
        ],
    )
    def test_apply_reports_the_count(
        self: TestDerivedValues,
        logger: logging.Logger,
        health_status: Any,
        expected: Optional[int],
    ) -> None:
        """
        The count must reach the poll values, as the other computed value does.

        :param logger: a logger.
        :param health_status: the health status to count from.
        :param expected: the count it should report.
        """
        values: dict[str, Any] = {HEALTH_STATUS_KEY: health_status}

        self._derived(logger).apply(values)

        assert values["psu_dead_count"] == expected

    # ----------------
    # The TPM count
    # ----------------
    @pytest.mark.parametrize(
        ("tpm_present", "expected"),
        [
            pytest.param([True, False, True, False, False, False, False, True], 3),
            pytest.param([False] * 8, 0, id="empty"),
            pytest.param(None, None, id="unknown"),
        ],
    )
    def test_apply_counts_the_tpms(
        self: TestDerivedValues,
        logger: logging.Logger,
        tpm_present: Optional[list[bool]],
        expected: Optional[int],
    ) -> None:
        """
        The count must reach the poll values, and be unknown when presence is.

        :param logger: a logger.
        :param tpm_present: whether each bay holds a TPM.
        :param expected: the count it should report.
        """
        values: dict[str, Any] = {"tpm_present": tpm_present}

        self._derived(logger).apply(values)

        assert values["tpm_count"] == expected

    def test_a_busy_presence_read_leaves_the_count_out(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        A count must not be reported when the board was too busy to read it.

        :param logger: a logger.
        """
        values: dict[str, Any] = {}

        self._derived(logger).apply(values)

        assert "tpm_count" not in values

    # ----------------
    # The power supply loads
    # ----------------
    @pytest.mark.parametrize(
        ("power_supply_powers", "health_status", "expected"),
        [
            pytest.param([600.0, 300.0], None, [0.5, 0.25], id="from the powers"),
            pytest.param(
                [600.0, 300.0],
                {"psus": {"power_out": {"PSU1": 120.0, "PSU2": 240.0}}},
                [0.5, 0.25],
                id="the powers come first",
            ),
            pytest.param(
                [600.0, None],
                {"psus": {"power_out": {"PSU1": 120.0, "PSU2": 240.0}}},
                [0.5, 0.2],
                id="one supply from the health status",
            ),
            pytest.param(
                None,
                {"psus": {"power_out": {"PSU1": 120.0, "PSU2": 240.0}}},
                [0.1, 0.2],
                id="both from the health status",
            ),
            pytest.param(None, None, [None, None], id="unknown"),
            pytest.param(None, "", [None, None], id="health status a string"),
        ],
    )
    def test_apply_reports_the_loads(
        self: TestDerivedValues,
        logger: logging.Logger,
        power_supply_powers: Optional[list[Optional[float]]],
        health_status: Any,
        expected: list[Optional[float]],
    ) -> None:
        """
        Each load must come from the powers, or else from the health status.

        :param logger: a logger.
        :param power_supply_powers: the output power of each supply.
        :param health_status: the health status to fall back on.
        :param expected: the load on each supply.
        """
        values: dict[str, Any] = {
            "power_supply_powers": power_supply_powers,
            HEALTH_STATUS_KEY: health_status,
        }

        self._derived(logger).apply(values)

        assert [values["psu1_load"], values["psu2_load"]] == pytest.approx(expected)

    def test_a_busy_power_read_leaves_the_loads_out(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        No load must be reported when the board was too busy to read the powers.

        The health status alone is not enough, because the powers are the
        first source. So a busy read keeps the last load, as it does for every
        other key.

        :param logger: a logger.
        """
        values: dict[str, Any] = {
            HEALTH_STATUS_KEY: {"psus": {"power_out": {"PSU1": 120.0, "PSU2": 240.0}}}
        }

        self._derived(logger).apply(values)

        assert "psu1_load" not in values
        assert "psu2_load" not in values

    # ----------------
    # The power supply totals
    # ----------------
    @pytest.mark.parametrize(
        ("readings", "expected"),
        [
            pytest.param([600.0, 300.0], 900.0, id="both supplies"),
            pytest.param([600.0, None], 600.0, id="one supply None"),
            pytest.param([math.nan, 300.0], 300.0, id="one supply nan"),
            pytest.param([None, math.nan], None, id="no supply reports"),
            pytest.param([], None, id="empty"),
            pytest.param(None, None, id="unknown"),
            pytest.param("", None, id="a string"),
        ],
    )
    def test_psu_total(
        self: TestDerivedValues,
        readings: Any,
        expected: Optional[float],
    ) -> None:
        """
        The total must sum the supplies that report, and be unknown if none do.

        :param readings: the reading of each supply.
        :param expected: the total.
        """
        assert DerivedValues.psu_total(readings) == pytest.approx(expected)

    def test_apply_reports_the_totals(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        The power and current totals must come from the per supply reads.

        :param logger: a logger.
        """
        values: dict[str, Any] = {
            "power_supply_powers": [600.0, 300.0],
            "power_supply_currents": [50.0, 25.0],
        }

        self._derived(logger).apply(values)

        assert values["power_supply_power_total"] == pytest.approx(900.0)
        assert values["power_supply_current_total"] == pytest.approx(75.0)

    def test_a_busy_read_leaves_the_totals_out(
        self: TestDerivedValues, logger: logging.Logger
    ) -> None:
        """
        No total must be reported when the board was too busy to read it.

        :param logger: a logger.
        """
        values: dict[str, Any] = {}

        self._derived(logger).apply(values)

        assert "power_supply_power_total" not in values
        assert "power_supply_current_total" not in values
