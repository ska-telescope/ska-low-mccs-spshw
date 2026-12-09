# -*- coding: utf-8 -*-
#
# This file is part of the SKA Low MCCS project
#
#
# Distributed under the terms of the BSD 3-clause new license.
# See LICENSE for more info.
"""
Environment tiers for the functional tests.

A functional test run targets one *environment*:

* ``test_context``: no deployment; the harness spins up a Tango test context.
* ``simulated``: a deployed station whose TPMs and subracks are simulated.
* ``hardware``: a deployed station with real TPMs and subracks.

A scenario declares what it needs with a Gherkin tag (which pytest-bdd turns
into a pytest marker), or with ``@pytest.mark.<tier>`` for a plain test:

* ``@true_context``: any deployed station (simulated or hardware).
* ``@hardware``: a hardware station only.
* ``@simulated``: a deployed simulated station only.

A test with none of these tags runs in every environment.
"""

from __future__ import annotations

import enum
import os

import pytest

__all__ = [
    "Environment",
    "ENVIRONMENT_KEY",
    "REQUIREMENTS",
    "unmet_requirements",
]


class Environment(enum.Enum):
    """The kind of deployment a functional test run is against."""

    TEST_CONTEXT = "test_context"
    SIMULATED = "simulated"
    HARDWARE = "hardware"

    @property
    def is_true_context(self) -> bool:
        """
        Return whether this environment is a deployed Tango system.

        :return: whether this environment is a deployed Tango system.
        """
        return self is not Environment.TEST_CONTEXT

    @classmethod
    def from_flags(cls, true_context: bool, hw_deployment: bool) -> Environment:
        """
        Return the environment that the command line flags select.

        ``--hw-deployment`` implies a true context: a hardware station is
        always deployed.

        :param true_context: whether ``--true-context`` (or
            ``TRUE_TANGO_CONTEXT``) was given.
        :param hw_deployment: whether ``--hw-deployment`` was given.

        :return: the selected environment.
        """
        if hw_deployment:
            return cls.HARDWARE
        if true_context:
            return cls.SIMULATED
        return cls.TEST_CONTEXT

    @classmethod
    def from_config(cls, config: pytest.Config) -> Environment:
        """
        Return the environment that the pytest configuration selects.

        :param config: the pytest config.

        :return: the selected environment.
        """
        true_context = bool(
            config.getoption("--true-context") or os.getenv("TRUE_TANGO_CONTEXT")
        )
        return cls.from_flags(true_context, bool(config.getoption("--hw-deployment")))


# Where pytest_configure stores the session's environment.
ENVIRONMENT_KEY = pytest.StashKey[Environment]()

# Each tier marker: a description, and the environments it may run in.
REQUIREMENTS: dict[str, tuple[str, frozenset[Environment]]] = {
    "true_context": (
        "needs a deployed station (simulated or hardware)",
        frozenset({Environment.SIMULATED, Environment.HARDWARE}),
    ),
    "hardware": (
        "needs a hardware station",
        frozenset({Environment.HARDWARE}),
    ),
    "simulated": (
        "needs a deployed simulated station",
        frozenset({Environment.SIMULATED}),
    ),
}


def unmet_requirements(marker_names: set[str], env: Environment) -> list[str]:
    """
    Return the reasons a test cannot run in an environment.

    :param marker_names: the names of the markers on the test.
    :param env: the environment of this run.

    :return: one reason per unmet tier marker; empty if the test can run.
    """
    return [
        description
        for name, (description, allowed) in REQUIREMENTS.items()
        if name in marker_names and env not in allowed
    ]
