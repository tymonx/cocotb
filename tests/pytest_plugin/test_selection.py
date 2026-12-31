# Copyright cocotb contributors
# Licensed under the Revised BSD License, see LICENSE for details.
# SPDX-License-Identifier: BSD-3-Clause

"""Tests focused on selecting cocotb tests (``-k``, ``-m``, node identifiers) and parametrized DUT fixtures."""

from __future__ import annotations

import pytest
from pytest import Pytester, RunResult

TESTS = """
import pytest

@pytest.mark.cocotb
async def test_fast(dut) -> None:
    pass

@pytest.mark.slow
@pytest.mark.cocotb
async def test_slow(dut) -> None:
    pass

@pytest.mark.cocotb
@pytest.mark.parametrize("value", [1, 2])
async def test_value(dut, value) -> None:
    pass
"""


@pytest.fixture
def project(pytester: Pytester) -> Pytester:
    """Create project with cocotb tests."""
    pytester.makepyfile(test_selecting=TESTS)
    return pytester


@pytest.mark.simulator_required
def test_pytest_plugin_select_by_keyword(project: Pytester) -> None:
    """Test selecting cocotb tests with ``-k`` in a normal run."""
    result: RunResult = project.runpytest("-k", "slow")
    assert not result.ret
    result.assert_outcomes(passed=1, deselected=3)


@pytest.mark.simulator_required
def test_pytest_plugin_select_by_marker(project: Pytester) -> None:
    """Test that custom markers of cocotb tests are visible for the main pytest process (``-m``)."""
    result: RunResult = project.runpytest("-m", "slow")
    assert not result.ret
    result.assert_outcomes(passed=1, deselected=3)

    result = project.runpytest("-m", "not slow")
    result.assert_outcomes(passed=3, deselected=1)


@pytest.mark.simulator_required
def test_pytest_plugin_select_by_nodeid(project: Pytester) -> None:
    """Test selecting cocotb tests by node identifiers."""
    result: RunResult = project.runpytest(
        "test_selecting.py::dut::test_selecting.test_fast",
        "test_selecting.py::dut::test_selecting.test_value[2]",
    )
    assert not result.ret
    result.assert_outcomes(passed=2)


@pytest.mark.simulator_required
def test_pytest_plugin_deselect(project: Pytester) -> None:
    """Test ``--deselect`` of a cocotb test."""
    result: RunResult = project.runpytest(
        "--deselect", "test_selecting.py::dut::test_selecting.test_slow"
    )
    assert not result.ret
    result.assert_outcomes(passed=3, deselected=1)


@pytest.mark.simulator_required
def test_pytest_plugin_exitfirst_stops_remaining_tests(pytester: Pytester) -> None:
    """Test that ``-x`` stops after first failed cocotb test, handled by the main pytest process."""
    pytester.makepyfile(
        test_exit="""
        import pytest

        @pytest.mark.cocotb
        async def test_1(dut) -> None:
            assert False

        @pytest.mark.cocotb
        async def test_2(dut) -> None:
            pass
        """
    )

    result: RunResult = pytester.runpytest("-x")
    assert result.ret
    result.assert_outcomes(failed=1)
