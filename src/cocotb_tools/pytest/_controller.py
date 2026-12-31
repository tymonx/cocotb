# Copyright cocotb contributors
# Licensed under the Revised BSD License, see LICENSE for details.
# SPDX-License-Identifier: BSD-3-Clause

"""Internal cocotb plugin called ``cocotb_controller`` to run on top of cocotb runners.

This part of code is executed only from the main pytest parent process and not from
pytest sub-process (simulator).

Main responsibilities for this internal plugin are:

* Creating cocotb runners (one per DUT fixture and per parameter set of it) that collect cocotb tests from
  HDL simulations and manage them (start, stop)
* Forwarding pytest phases (setup, call, teardown) of cocotb tests to HDL simulation with RPC requests
* Using test reports created by HDL simulation as test reports of cocotb tests
* Combining (mangling) identifiers from cocotb runner with cocotb test to generate new unique identifier
* Attaching additional properties about cocotb tests in JUnit XML tests report

Because cocotb tests are regular test items for the main pytest parent process, selecting them (``-k``, ``-m``,
node identifiers) and distributing them (pytest-xdist) works as for any other test. Each pytest-xdist worker
starts its own HDL simulation for cocotb runners of cocotb tests that were scheduled to it.
"""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Generator, Iterable, Sequence
from inspect import isasyncgenfunction, iscoroutinefunction
from pathlib import Path
from typing import Any
from warnings import warn

from _pytest.fixtures import FuncFixtureInfo
from pytest import (
    CallInfo,
    Class,
    Collector,
    Config,
    FixtureDef,
    Function,
    Item,
    Module,
    Package,
    Session,
    TestReport,
    hookimpl,
)

import cocotb
from cocotb_tools.pytest._collector import (
    REPORTS,
    CocotbRunner,
    CocotbTest,
    RemoteTestFailed,
)
from cocotb_tools.pytest._dut import DUT_PARAMS_ENV, get_param_id, get_scoped_params
from cocotb_tools.pytest._handle import MockSimHandle
from cocotb_tools.pytest._junitxml import JUnitXML

#: Map scopes to scope classes
SCOPES: dict[str, type] = {
    "session": Session,
    "package": Package,
    "module": Module,
    "class": Class,
}

#: Environment variable with node identifier of cocotb runner. Used by pytest sub-process (simulator) to generate
#: identifiers of cocotb tests.
NODEID_ENV: str = "COCOTB_PYTEST_NODEID"

#: List of cocotb options to set as environment variable.
_OPTION_ENVS: tuple[str, ...] = (
    "cocotb_trust_inertial_writes",
    "cocotb_waveform_viewer",
    "cocotb_scheduler_debug",
    "cocotb_log_level",
    "cocotb_resolve_x",
    "cocotb_attach",
    "gpi_log_level",
)


class Controller:
    """Internal cocotb plugin for pytest dedicated for the main pytest parent process."""

    def __init__(self, config: Config) -> None:
        """Create new instance of internal cocotb plugin for pytest.

        Args:
            config: Configuration object.
        """
        # Pytest configuration object
        self._config: Config = config

        # Collect-only
        self._collectonly: bool = config.option.collectonly

        # Collect without runner
        self._collect_without_runner: bool = config.option.cocotb_collect_without_runner

        # Detect if fixture was already seen (nodeid, fixture_name)
        self._seen: set[tuple[str, str]] = set()

    @hookimpl(tryfirst=True)
    def pytest_configure(self, config: Config) -> None:
        """Configure environment for the main pytest parent process.

        Args:
            config: Pytest configuration object.
        """
        option = config.option

        invocation_dir: Path | str = (
            option.cocotb_pytest_dir or config.invocation_params.dir or Path.cwd()
        )

        invocation_args: Iterable[str] = (
            option.cocotb_pytest_args or config.invocation_params.args or ()
        )

        # Populate environment variables for cocotb runners that will run HDL simulators
        os.environ["PYGPI_USERS"] = ",".join(option.pygpi_users)
        os.environ["COCOTB_RANDOM_SEED"] = str(option.cocotb_seed)
        os.environ["COCOTB_PYTEST_DIR"] = str(Path(invocation_dir).resolve())
        os.environ["COCOTB_PYTEST_ARGS"] = shlex.join(invocation_args)

        # All cocotb environment variables are captured as options by pytest plugin
        for name in _OPTION_ENVS:
            value: object = getattr(option, name, None)
            environment: str = name.upper()

            if value:
                os.environ[environment] = "1" if value is True else str(value)
            elif environment in os.environ:
                del os.environ[environment]

        # Mock cocotb module for the main pytest parent process
        # Otherwise pytest can raise an exception when loading Python module
        #
        # When invoking pytest with --collect-only option, markers like
        # @pytest.mark.skip() or @pytest.mark.skipif() are ignored anyway because
        # test will be skipped during runtime (pytest without --collect-only).
        #
        # There is no need for the main pytest process to collect tests from HDL simulators.
        # Cocotb tests will be properly collected and executed with valid cocotb.top simulation handle by
        # pytest instance that is running from HDL simulator and report back to the main pytest process.
        setattr(cocotb, "SIM_NAME", option.cocotb_simulator)
        setattr(cocotb, "SIM_VERSION", "")
        setattr(cocotb, "top", MockSimHandle())

    @hookimpl(tryfirst=True, wrapper=True)
    def pytest_pycollect_makeitem(
        self, collector: Module | Class, name: str, obj: object
    ) -> Generator[
        None,
        Item | Collector | list[Item | Collector] | None,
        Item | Collector | list[Item | Collector] | None,
    ]:
        """Collect cocotb runners and cocotb tests from Python modules.

        Args:
            collector: Python module or class containing cocotb runners or cocotb tests.
            name: Name of collected item (test function, cocotb runner, cocotb test).
            obj: Object representation of collected item (test function, cocotb runner, cocotb test).

        Yields:
            Collected test function, cocotb runner or cocotb test.
        """
        result: Item | Collector | list[Item | Collector] | None = yield

        if self._collectonly and self._collect_without_runner:
            return result

        if result is None:
            return None

        items: Iterable[Item | Collector] = (
            result if isinstance(result, list) else (result,)
        )

        collected: list[Item | Collector] = []

        for item in items:
            collected.extend(self._collect(collector, item))

        return collected

    @hookimpl(tryfirst=True)
    def pytest_sessionstart(self, session: Session) -> None:
        """Register JUnit XML extension."""
        JUnitXML.register(session.config)

    def _collect(
        self, collector: Module | Class, item: Item | Collector
    ) -> list[Item | Collector]:
        """Collect test items including cocotb runners and cocotb tests.

        Args:
            collector: Collector used to collect test items, mostly Python module.
            item: Collected test item by collector.

        Returns:
            Test items, including cocotb runners and cocotb tests. When running with pytest-xdist,
            the same cocotb runner is returned once per worker (replicas), each with a different shard.
            Empty list if collected test item must be ignored.
        """
        # Expect coroutine function with the @pytest.mark.cocotb marker
        if (
            not isinstance(item, Function)
            or not iscoroutinefunction(item.function)
            or item.get_closest_marker("cocotb") is None
        ):
            return [item]

        if not hasattr(item, "_fixtureinfo") or not item._fixtureinfo.argnames:
            warn(
                f"No fixtures provided for cocotb test. Ignoring test function {item.nodeid!r}"
            )
            return []

        info: FuncFixtureInfo = item._fixtureinfo

        # Name of DUT fixture
        fixture_name: str | None = None

        # Find fixture decorated with the @cocotb_tools.pytest.fixtures.dut decorator
        for argname in info.argnames:
            if argname in info.name2fixturedefs:
                # Fixtures can be stacked, last fixture is passed as argument to test function
                fixturedef: FixtureDef = info.name2fixturedefs[argname][-1]

                # This is set by the @cocotb_tools.pytest.fixtures.dut decorator
                if getattr(fixturedef.func, "__cocotb_dut_fixture__", False):
                    if fixture_name:
                        warn(
                            f"The {fixture_name!r} fixture will be used as DUT fixture. "
                            f"Ignoring redundant DUT fixture {argname!r} for {item.nodeid!r}"
                        )
                    else:
                        fixture_name = argname

        # Fixtures were decorated only with the @pytest.fixture, assume first argument as DUT fixture
        if fixture_name is None:
            fixture_name = info.argnames[0]

        # Fixtures can be stacked, last fixture is passed as argument to test function
        fixturedefs: Sequence[FixtureDef] = info.name2fixturedefs[fixture_name]
        scope: str = fixturedefs[-1].scope
        name: str = fixture_name

        parent: Any = (
            item.parent if scope == "function" else item.getparent(SCOPES[scope])
        )

        # Fixture can be parametrized as well, generate name with [param...] brackets (pytest style).
        # Each parameter set is a separate cocotb runner with its own HDL simulation.
        callspec = getattr(item, "callspec", None)
        dut_params: dict[str, int] = get_scoped_params(callspec, scope)

        if dut_params:
            ids = [
                get_param_id(callspec, arg, info.name2fixturedefs.get(arg))
                for arg in dut_params
            ]
            name += "[" + "-".join(ids) + "]"

        # DUT fixtures should be called once per scope
        # For example, DUT fixture with module scope should be used only once for that module
        seen: tuple[str, str] = (parent.nodeid, name)

        if seen in self._seen:
            return []

        self._seen.add(seen)
        argnames: tuple[str, ...] = (fixture_name,)

        # Node identifier of cocotb runner, it is used to generate identifiers of cocotb tests
        runner_nodeid: str = f"{parent.nodeid}::{name}" if parent.nodeid else name

        return [
            CocotbRunner.from_parent(
                parent=collector,
                name=name,
                callspec=callspec,
                environment={
                    # Only cocotb tests of this cocotb runner will be collected and run by HDL simulation
                    NODEID_ENV: runner_nodeid,
                    DUT_PARAMS_ENV: json.dumps(dut_params),
                },
                fixtureinfo=FuncFixtureInfo(
                    argnames=argnames,
                    initialnames=argnames,
                    names_closure=_runner_fixtures(info, fixture_name),
                    name2fixturedefs=info.name2fixturedefs,
                ),
            )
        ]

    @hookimpl(wrapper=True)
    def pytest_runtest_teardown(
        self, item: Item, nextitem: Item | None
    ) -> Generator[None, object, object]:
        """Run teardown phase of cocotb test in HDL simulation, before tearing down fixtures of main pytest process.

        Args:
            item: Test item that is going to be torn down.
            nextitem: The scheduled-to-be-next test item (or :data:`None`).
        """
        error: Exception | None = None

        if isinstance(item, CocotbTest):
            try:
                item.teardown_remote(nextitem)
            except Exception as exception:
                error = exception  # still release fixtures of main pytest process

        result = yield

        if error is not None:
            raise error

        return result

    @hookimpl(wrapper=True)
    def pytest_runtest_makereport(
        self, item: Item, call: CallInfo[None]
    ) -> Generator[None, TestReport, TestReport]:
        """Use test report created by HDL simulation as test report of cocotb test.

        It has everything: details about failure, captured output and logs, simulation time, properties, xfail.

        Args:
            item: The item (test).
            call: Information about the test phase (setup, call, teardown).

        Returns:
            Test report from HDL simulation. If the main pytest process failed in the same phase,
            for example when releasing fixtures, and HDL simulation did not report a failure,
            test report about that failure.
        """
        report: TestReport = yield

        if not isinstance(item, CocotbTest):
            return report

        remote: TestReport | None = item.stash.get(REPORTS, {}).get(call.when, None)

        if remote is None:
            return report

        if call.excinfo is None or isinstance(call.excinfo.value, RemoteTestFailed):
            return remote

        return remote if remote.failed else report

    def pytest_fixture_setup(
        self, fixturedef: FixtureDef, request: Any
    ) -> object | None:
        """Skip applying async fixture to non-async test functions when fixture autouse was used.

        Args:
            fixturedef: The fixture definition object.
            request: The fixture request object.

        Returns:
            True when async fixture will be skipped. Otherwise None and continue with next plugin.
        """
        fixturefunc = fixturedef.func
        is_coroutine: bool = iscoroutinefunction(fixturefunc)
        is_async_generator: bool = isasyncgenfunction(fixturefunc)
        autouse: bool = getattr(fixturedef, "_autouse", False)

        if autouse and (is_coroutine or is_async_generator):
            cache_key = fixturedef.cache_key(request)
            fixturedef.cached_result = (None, cache_key, None)
            return True

        return None


def _runner_fixtures(info: FuncFixtureInfo, dut_fixture: str) -> list[str]:
    """Get names of fixtures that must be set up by cocotb runner in the main pytest process.

    The first collected cocotb test creates the cocotb runner, but the cocotb runner is shared by all cocotb tests
    that are using the same DUT fixture. Fixtures requested by that first cocotb test (for example asynchronous
    ones) must not leak into the cocotb runner. They are set up only by the pytest sub-process (HDL simulator).
    Dependencies of the DUT fixture are still resolved by pytest on demand.

    Args:
        info: Information about fixtures of the first collected cocotb test.
        dut_fixture: Name of DUT fixture.

    Returns:
        Names of the DUT fixture and fixtures that are enabled for all tests (autouse), in the pytest order.
    """
    return [
        name
        for name in info.names_closure
        if name == dut_fixture
        or any(
            getattr(fixturedef, "_autouse", False)
            for fixturedef in info.name2fixturedefs.get(name, ())
        )
    ]
