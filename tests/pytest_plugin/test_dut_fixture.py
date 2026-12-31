# Copyright cocotb contributors
# Licensed under the Revised BSD License, see LICENSE for details.
# SPDX-License-Identifier: BSD-3-Clause

"""Tests focused on parametrized DUT fixtures and on the identity of cocotb runners."""

from __future__ import annotations

import pytest
from pytest import Pytester, RunResult

from cocotb_tools.pytest._dut import get_param_id

CONFTEST = """
import pytest

from cocotb_tools.pytest import fixtures


@fixtures.dut(name="width", params=PARAMS, IDS)
def width_fixture(request, runner):
    runner.build(hdl_toplevel="dff", sources=[__import__("pathlib").Path(__file__).parent / "dff.sv"])
    return runner
"""

DFF = """
module dff(input logic clk, input logic d, output logic q);
  always_ff @(posedge clk) q <= d;
endmodule
"""

TESTS = """
import pytest

@pytest.mark.cocotb
async def test_1(width) -> None:
    pass

@pytest.mark.cocotb
async def test_2(width) -> None:
    pass

@pytest.mark.cocotb
async def test_3(width) -> None:
    pass
"""


def _project(pytester: Pytester, params: str, ids: str) -> None:
    pytester.makeconftest(CONFTEST.replace("PARAMS", params).replace("IDS", ids))
    pytester.makefile(".sv", dff=DFF)
    pytester.makepyfile(test_width=TESTS)


@pytest.mark.simulator_required
@pytest.mark.parametrize(
    ("params", "ids", "names"),
    [
        ("[8, 16]", "ids=['8bit', '16bit']", ("width[[]8bit]", "width[[]16bit]")),
        ("[8, 16]", "", ("width[[]8]", "width[[]16]")),
        ("[8, 16]", "ids=lambda w: f'w{w}'", ("width[[]w8]", "width[[]w16]")),
        (
            "[pytest.param(8, id='narrow'), 16]",
            "",
            ("width[[]narrow]", "width[[]16]"),
        ),
    ],
)
def test_pytest_plugin_parametrized_dut_fixture_names(
    pytester: Pytester, params: str, ids: str, names: tuple[str, str]
) -> None:
    """Test that each parameter set is a separate cocotb runner, named with the declared identifier."""
    _project(pytester, params, ids)

    result: RunResult = pytester.runpytest("--collect-only", "-q")
    assert not result.ret
    result.stdout.fnmatch_lines(
        [f"*CocotbRunner {names[0]}>*", f"*CocotbRunner {names[1]}>*"]
    )


@pytest.mark.simulator_required
def test_pytest_plugin_parametrized_dut_fixture_run(pytester: Pytester) -> None:
    """Test that each cocotb runner runs only its own cocotb tests."""
    _project(pytester, "[8, 16]", "ids=['8bit', '16bit']")

    result: RunResult = pytester.runpytest("-rA")
    assert not result.ret

    # 3 cocotb tests for each of 2 parameter sets, not 12
    result.assert_outcomes(passed=6)
    result.stdout.fnmatch_lines(
        [
            "PASSED test_width.py::width[[]8bit]::test_width.test_1[[]8bit]",
            "PASSED test_width.py::width[[]16bit]::test_width.test_1[[]16bit]",
        ]
    )


@pytest.mark.simulator_required
def test_pytest_plugin_parametrized_dut_fixture_select_one(
    pytester: Pytester,
) -> None:
    """Test running only cocotb tests of one cocotb runner (parameter set)."""
    _project(pytester, "[8, 16]", "ids=['8bit', '16bit']")

    result: RunResult = pytester.runpytest("-k", "16bit")
    assert not result.ret
    result.assert_outcomes(passed=3, deselected=3)


@pytest.mark.parametrize(
    ("ids", "expected"),
    [
        (None, "8"),
        (["narrow", "wide"], "narrow"),
        (lambda value: f"w{value}", "w8"),
    ],
)
def test_pytest_plugin_get_param_id(ids: object, expected: str) -> None:
    """Test identifiers of parameters without pytest generated identifiers."""

    class Callspec:
        indices = {"width": 0}
        params = {"width": 8}

    class Definition:
        pass

    definition = Definition()
    definition.ids = ids  # type: ignore[attr-defined]

    assert get_param_id(Callspec(), "width", [definition]) == expected  # type: ignore[arg-type]
