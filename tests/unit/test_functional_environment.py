# -*- coding: utf-8 -*-
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""Tests of the functional test environment tiers."""

from __future__ import annotations

import pytest

from tests.functional.environment import Environment, unmet_requirements


@pytest.mark.parametrize(
    ("true_context", "hw_deployment", "expected"),
    [
        (False, False, Environment.TEST_CONTEXT),
        (True, False, Environment.SIMULATED),
        (True, True, Environment.HARDWARE),
        # A hardware deployment is always a true context.
        (False, True, Environment.HARDWARE),
    ],
)
def test_from_flags(
    true_context: bool, hw_deployment: bool, expected: Environment
) -> None:
    """
    Test that the command line flags select the right environment.

    :param true_context: whether --true-context was given.
    :param hw_deployment: whether --hw-deployment was given.
    :param expected: the environment the flags should select.
    """
    assert Environment.from_flags(true_context, hw_deployment) is expected


# Which tier markers each environment can run.
RUNS = {
    Environment.TEST_CONTEXT: {"untagged"},
    Environment.SIMULATED: {"untagged", "true_context", "simulated"},
    Environment.HARDWARE: {"untagged", "true_context", "hardware"},
}


@pytest.mark.parametrize("env", list(Environment))
@pytest.mark.parametrize("tag", ["untagged", "true_context", "simulated", "hardware"])
def test_unmet_requirements(env: Environment, tag: str) -> None:
    """
    Test that each tier marker runs in exactly the right environments.

    :param env: the environment of the run.
    :param tag: the tier marker on the test.
    """
    reasons = unmet_requirements({tag, "XTP-1"}, env)
    assert (not reasons) == (tag in RUNS[env])
