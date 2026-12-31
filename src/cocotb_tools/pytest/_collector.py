# Copyright cocotb contributors
# Licensed under the Revised BSD License, see LICENSE for details.
# SPDX-License-Identifier: BSD-3-Clause

"""Cocotb runners, cocotb tests and their collector for the main pytest parent process.

Cocotb tests can be collected only by pytest running inside HDL simulator, because only there
the ``cocotb.top`` handle and the real design are available. The flow is:

1. The :class:`CocotbRunner` collector is created for each DUT fixture (and for each parameter set of it).
   It owns the :class:`CocotbRunnerItem`: hidden test item that sets up the DUT fixture, builds HDL design
   and starts HDL simulation.
2. When collecting, :class:`CocotbRunner` runs HDL simulation with the ``COCOTB_PYTEST_COLLECT_ONLY``
   environment variable set. Pytest sub-process (:class:`cocotb_tools.pytest._regression.RegressionManager`)
   collects cocotb tests, stores collect reports in the file provided by the ``COCOTB_PYTEST_COLLECT_REPORT_FILE``
   environment variable (NDJSON, one report per line, one line per collected Python module) and exits.
3. :class:`CocotbRunner` creates one :class:`CocotbTest` for each collected cocotb test. Selecting them
   (``-k``, ``-m``, node identifiers, ``--deselect``, pytest-xdist, ...) is done by the main pytest parent
   process as for any other test.
4. When running, the first :class:`CocotbTest` of the cocotb runner sets up :class:`CocotbRunnerItem`,
   it starts HDL simulation in the background. Setup, call and teardown phases of each :class:`CocotbTest` are
   forwarded to that HDL simulation with RPC requests, which returns test reports. HDL simulation is stopped
   when the last :class:`CocotbTest` of the cocotb runner is torn down.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from _pytest.fixtures import FuncFixtureInfo
from _pytest.mark.structures import Mark, MarkDecorator
from pytest import (
    CallInfo,
    Collector,
    CollectReport,
    Function,
    Item,
    StashKey,
    TestReport,
)

from cocotb_tools.pytest._simulation import (
    Simulation,
    SimulationError,
    run_simulation,
    set_environment,
)

#: Environment variable that switches pytest sub-process (HDL simulator) to collect only mode.
COLLECT_ONLY_ENV: str = "COCOTB_PYTEST_COLLECT_ONLY"

#: Environment variable with path to NDJSON file where pytest sub-process stores collect reports.
COLLECT_REPORT_FILE_ENV: str = "COCOTB_PYTEST_COLLECT_REPORT_FILE"


#: Reports received from HDL simulation for each phase (setup, call, teardown) of cocotb test.
REPORTS: StashKey[dict[str, TestReport]] = StashKey()

#: Markers evaluated by pytest sub-process (HDL simulator). Copying them to cocotb tests would evaluate them twice.
_IGNORED_MARKERS: frozenset[str] = frozenset(
    ("skip", "skipif", "xfail", "usefixtures", "filterwarnings", "parametrize")
)


class RemoteTestFailed(Exception):
    """Phase of cocotb test did not pass in HDL simulation. Test report is provided by HDL simulation."""


def _run_simulation(**kwargs: Any) -> None:
    # No docstring, pytest prints it when collecting with the --verbose option
    run_simulation(**kwargs)


def _restore_tuples(data: dict[str, Any]) -> dict[str, Any]:
    """Restore tuples in serialized test report, JSON has only lists.

    Pytest expects tuples in some places, for example the reason of skipped test is ``(path, line, reason)``.

    Args:
        data: Serialized test report decoded from JSON.

    Returns:
        The same serialized test report with restored tuples.
    """
    for key in ("location", "longrepr"):
        value = data.get(key)

        if isinstance(value, list) and (key == "location" or len(value) == 3):
            data[key] = tuple(value)

    for key in ("sections", "user_properties"):
        data[key] = [tuple(value) for value in data.get(key) or ()]

    return data


class CocotbRunnerItem(Function):
    """Hidden test item of the cocotb runner: sets up DUT fixture and manages HDL simulation.

    It is the parent of all cocotb tests of the cocotb runner. Pytest sets up it once, before the first cocotb test,
    and tears it down once, after the last cocotb test (or when scope of DUT fixture ends).
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Create new cocotb runner item."""
        super().__init__(*args, **kwargs)

        self.environment: dict[str, str] = {}
        """Environment variables for pytest sub-process (HDL simulator)."""

        self.collecting: bool = False
        """If True, setup does not start HDL simulation in the background. Used when collecting cocotb tests."""

        self.simulation: Simulation | None = None
        """HDL simulation that is running in the background, if started."""

    def setup(self) -> None:
        """Set up DUT fixture (build HDL design) and start HDL simulation in the background."""
        # Cocotb runner can be set up many times: when collecting and many times when running cocotb tests
        self._initrequest()
        super().setup()

        if self.collecting:
            return

        name: str = self._fixtureinfo.argnames[0]
        simulation = Simulation(name, self.funcargs[name], self.environment)

        # Registered after finalizers of DUT fixture, so HDL simulation is stopped first
        self.simulation = simulation
        self.addfinalizer(self._stop)
        simulation.start()

    def _stop(self) -> None:
        """Stop HDL simulation."""
        simulation, self.simulation = self.simulation, None

        if simulation is not None:
            simulation.stop()


class CocotbTest(Item):
    """Collected cocotb test that was reported by pytest sub-process (HDL simulator).

    It is only a representation of cocotb test used by the main pytest parent process. Pytest phases
    (setup, call, teardown) are executed by HDL simulation of its cocotb runner. Test reports created there
    are used by the main pytest parent process as they are.
    """

    @property
    def runner(self) -> CocotbRunnerItem:
        """Get cocotb runner of this cocotb test."""
        parent = self.parent
        assert isinstance(parent, CocotbRunnerItem)
        return parent

    def setup(self) -> None:
        """Run setup phase in HDL simulation."""
        self.stash[REPORTS] = {}
        self._request("setup", self.nodeid)

    def runtest(self) -> None:
        """Run call phase in HDL simulation."""
        self._request("call", self.nodeid)

    def teardown_remote(self, nextitem: Item | None) -> None:
        """Run teardown phase in HDL simulation.

        Args:
            nextitem: Next item scheduled to be run by pytest. Used by HDL simulation to decide which
                fixtures (module, class, ...) can be kept for the next cocotb test.
        """
        # Setup of the cocotb runner failed or HDL simulation was not started: nothing to tear down
        if "setup" not in self.stash.get(REPORTS, {}):
            return

        # Fixtures are shared only by cocotb tests that are running in the same HDL simulation
        same: bool = isinstance(nextitem, CocotbTest) and nextitem.runner is self.runner

        self._request(
            "teardown", self.nodeid, nextitem.nodeid if same and nextitem else ""
        )

    def _request(self, when: str, *args: str) -> None:
        """Send RPC request to HDL simulation and keep test report from it.

        Args:
            when: Pytest phase: ``setup``, ``call`` or ``teardown``.
            args: Arguments for RPC request.

        Raises:
            SimulationError: HDL simulation is not running or failed.
            RemoteTestFailed: Reported pytest phase did not pass (failed, skipped, expected failure).
        """
        simulation = self.runner.simulation

        if simulation is None:
            raise SimulationError(f"HDL simulation for {self.nodeid!r} is not running")

        data = _restore_tuples(simulation.request(when, *args))
        report = self.config.hook.pytest_report_from_serializable(
            config=self.config, data=data
        )

        self.stash.setdefault(REPORTS, {})[when] = report

        if not report.passed:
            raise RemoteTestFailed(self.nodeid)


class CocotbRunner(Collector):
    """Collector to collect cocotb tests from HDL simulation with cocotb pytest plugin.

    Running HDL simulation to only collect cocotb tests can be costly (build of HDL design, starting simulator).
    Use the ``--cocotb-collect-without-runner`` option to collect cocotb tests statically.
    """

    def __init__(
        self,
        *args: Any,
        fixtureinfo: FuncFixtureInfo,
        callspec: Any = None,
        environment: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Create a new instance of collector that will collect cocotb tests from HDL simulator.

        Args:
            args: Positional arguments passed to the :class:`pytest.Collector` class.
            fixtureinfo: Fixtures needed by the cocotb runner: DUT fixture and fixtures with autouse.
            callspec: Parameters of the DUT fixture, if it is parametrized.
            environment: Environment variables for pytest sub-process (HDL simulator).
            kwargs: Keyword arguments passed to the :class:`pytest.Collector` class.
        """
        super().__init__(*args, **kwargs)

        self.item: CocotbRunnerItem = CocotbRunnerItem.from_parent(
            parent=self,
            name=self.name,
            originalname=fixtureinfo.argnames[0],
            callobj=_run_simulation,
            callspec=callspec,
            fixtureinfo=fixtureinfo,
        )
        """Hidden test item that sets up DUT fixture and manages HDL simulation of this cocotb runner."""

        self.item.environment = dict(environment or {})
        self.item.add_marker("cocotb")

    def collect(self) -> Iterable[Item | Collector]:
        """Collect cocotb tests from HDL simulation.

        Returns:
            Representation of cocotb tests that were collected by pytest sub-process (HDL simulator).

        Raises:
            Collector.CollectError: Collecting of cocotb tests failed in HDL simulator
                or HDL simulator terminated without producing a report.
            Exception: Any exception raised by the cocotb runner, for example from a failed DUT fixture.
                Skipped cocotb runner is reported by pytest as skipped collector.
        """
        items: list[Item | Collector] = []
        reports: list[CollectReport] = []

        # Environment variables are inherited by pytest sub-process when running HDL simulation.
        # Reports are appended to a single NDJSON file, one line per collected Python module.
        # The file is created by pytest sub-process inside a temporary directory instead of using an open
        # temporary file, because other process cannot reopen still open temporary file on some platforms (Windows).
        with TemporaryDirectory() as directory:
            report_file: Path = Path(directory) / "collect_report.ndjson"

            environment: dict[str, str] = {
                **self.item.environment,
                COLLECT_REPORT_FILE_ENV: str(report_file),
                COLLECT_ONLY_ENV: "1",
            }

            # Do not leak collect-only mode to HDL simulations started later by the main pytest process
            with set_environment(environment):
                self.item.collecting = True

                try:
                    call: CallInfo[None] = CallInfo.from_call(
                        self._call, when="collect"
                    )
                finally:
                    self.item.collecting = False

            if call.excinfo is not None:
                # Cocotb runner is calling sys.exit() when HDL simulator failed and did not produce results,
                # for example when Python module with cocotb tests cannot be imported by HDL simulator.
                # Do not let it terminate the main pytest process, report it as collection error.
                if isinstance(call.excinfo.value, SystemExit):
                    raise Collector.CollectError(
                        f"Collecting cocotb tests from HDL simulation failed with exit code {call.excinfo.value.code!r}. "
                        "Check output from HDL simulator."
                    )

                raise call.excinfo.value

            reports = self._read_reports(report_file)

        failed: list[str] = [
            str(report.longrepr) for report in reports if report.failed
        ]

        if failed:
            raise Collector.CollectError("\n".join(failed))

        for report in reports:
            # Node identifiers are already mangled by pytest sub-process (cocotb runner + cocotb test)
            for test in getattr(report, "tests", ()):
                nodeid: str = test["nodeid"]

                item = CocotbTest.from_parent(
                    parent=self.item,
                    name=nodeid.rpartition("::")[2],
                    nodeid=nodeid,
                )

                item.add_marker("cocotb")

                # Selecting cocotb tests is done by the main pytest process (-k, -m)
                item.extra_keyword_matches.update(test.get("keywords", ()))

                for marker in test.get("markers", ()):
                    if marker["name"] not in _IGNORED_MARKERS:
                        mark = Mark(
                            marker["name"],
                            tuple(marker["args"]),
                            dict(marker["kwargs"]),
                            _ispytest=True,
                        )
                        item.add_marker(MarkDecorator(mark, _ispytest=True))

                items.append(item)

        return items

    def _read_reports(self, path: Path) -> list[CollectReport]:
        """Read all collect reports created by pytest sub-process (HDL simulator).

        Args:
            path: Path to NDJSON file with collect reports, one line per collected Python module.

        Returns:
            Collect reports in the same order as they were created. The list is empty when
            HDL simulator did not collect any Python module (the file does not exist).
        """
        config = self.config
        reports: list[CollectReport] = []

        if not path.is_file():
            return reports

        with path.open() as fp:
            for line in fp:
                if not line.strip():
                    continue

                report = config.hook.pytest_report_from_serializable(
                    config=config, data=json.loads(line)
                )

                if isinstance(report, CollectReport):
                    reports.append(report)

        return reports

    def _call(self) -> None:
        """Call item with setup and teardown.

        This is a minimal version of the pytest runtest protocol without creating test reports.
        Teardown is always called to release resources created by fixtures, even if setup or call failed.
        """
        item = self.item
        ihook = item.ihook

        try:
            ihook.pytest_runtest_setup(item=item)
            ihook.pytest_runtest_call(item=item)
        finally:
            ihook.pytest_runtest_teardown(item=item, nextitem=None)
