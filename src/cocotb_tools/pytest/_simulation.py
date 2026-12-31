# Copyright cocotb contributors
# Licensed under the Revised BSD License, see LICENSE for details.
# SPDX-License-Identifier: BSD-3-Clause

"""HDL simulation managed by the main pytest parent process.

The main pytest parent process starts HDL simulation in the background and keeps it alive as long as cocotb tests
of its cocotb runner are executed. Pytest phases of each cocotb test (setup, call, teardown) are forwarded to the
simulation with RPC requests, see :mod:`cocotb_tools.pytest._rpc`.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Any
from warnings import warn
from xmlrpc.client import Fault, ServerProxy

from cocotb_tools.pytest._rpc import RPC_ADDRESS_FILE_ENV

#: Environment variable with maximum time, in seconds, to wait for HDL simulator to be ready for requests.
START_TIMEOUT_ENV: str = "COCOTB_PYTEST_START_TIMEOUT"

#: Default maximum time, in seconds, to wait for HDL simulator to be ready for requests.
START_TIMEOUT: float = 600.0

#: Maximum time, in seconds, to wait for HDL simulator to stop after shutdown request.
STOP_TIMEOUT: float = 60.0


class SimulationError(RuntimeError):
    """HDL simulation failed, was not started or terminated unexpectedly."""


@contextmanager
def set_environment(environment: Mapping[str, str]) -> Iterator[None]:
    """Temporary set environment variables, they are inherited by started HDL simulator.

    Args:
        environment: Environment variables to set.
    """
    saved: dict[str, str | None] = {name: os.environ.get(name) for name in environment}
    os.environ.update(environment)

    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def run_simulation(**kwargs: Any) -> None:
    """Run simulation, blocking until it ends.

    Pytest is passing values from fixtures as named arguments. The cocotb runner is created with only
    one fixture, the DUT fixture, that returns a callable, shell command or list of command arguments.
    """
    __tracebackhide__ = True

    name, sim = list(kwargs.items())[0]

    if callable(sim):
        sim()
    elif isinstance(sim, str):
        run(sim, check=True, shell=True)
    else:
        try:
            cmd = [str(arg) for arg in sim]
        except (TypeError, ValueError):
            raise TypeError(
                f"Unsupported result type {type(sim)!r} from DUT fixture {name!r}"
            ) from None
        else:
            run(cmd, check=True)


class Simulation:
    """HDL simulation (pytest sub-process) started in the background and controlled by RPC requests."""

    def __init__(self, name: str, sim: object, environment: Mapping[str, str]) -> None:
        """Create new HDL simulation. It is not started yet.

        Args:
            name: Name of DUT fixture.
            sim: Value returned by DUT fixture: callable, shell command or list of command arguments.
            environment: Environment variables for pytest sub-process (simulator).
        """
        self._name: str = name
        self._sim: object = sim
        self._environment: dict[str, str] = dict(environment)
        self._thread: Thread | None = None
        self._proxy: ServerProxy | None = None
        self._directory: TemporaryDirectory[str] | None = None
        self._error: BaseException | None = None

    def start(self) -> None:
        """Start HDL simulation in the background and wait until it is ready for requests.

        The HDL simulation is blocking, so it is running in a separate thread. It will collect cocotb tests and wait
        for requests from the main pytest parent process.

        Raises:
            SimulationError: HDL simulation terminated before it was ready for requests, or timeout expired.
        """
        self._directory = TemporaryDirectory()
        address_file = Path(self._directory.name) / "address"

        environment = {**self._environment, RPC_ADDRESS_FILE_ENV: str(address_file)}
        timeout: float = float(os.environ.get(START_TIMEOUT_ENV) or START_TIMEOUT)

        # Started HDL simulator inherits environment of the main pytest parent process at the time of launching it.
        # Keep variables until it is ready.
        with set_environment(environment):
            self._thread = Thread(
                target=self._run, name="cocotb-simulation", daemon=True
            )
            self._thread.start()
            deadline: float = time.monotonic() + timeout

            while not address_file.exists():
                if not self._thread.is_alive():
                    raise SimulationError(self._terminated("did not start"))

                if time.monotonic() > deadline:
                    raise SimulationError(
                        f"HDL simulation for {self._name!r} was not ready in {timeout:g} seconds"
                    )

                time.sleep(0.02)

        self._proxy = ServerProxy(address_file.read_text(), allow_none=True)

    def request(self, method: str, *args: Any) -> Any:
        """Send RPC request to HDL simulation and wait for response.

        Args:
            method: Name of RPC method.
            args: Arguments of RPC method.

        Returns:
            Decoded JSON response.

        Raises:
            SimulationError: HDL simulation reported an error or terminated unexpectedly.
        """
        if self._proxy is None:
            raise SimulationError(f"HDL simulation for {self._name!r} was not started")

        try:
            return json.loads(getattr(self._proxy, method)(*args))
        except Fault as exception:
            raise SimulationError(
                f"HDL simulation for {self._name!r} failed: {exception.faultString}"
            ) from None
        except (OSError, ValueError) as exception:
            raise SimulationError(
                self._terminated(f"terminated unexpectedly ({exception})")
            ) from None

    def stop(self) -> None:
        """Stop HDL simulation. It is safe to call it many times or when simulation is not running."""
        thread, proxy = self._thread, self._proxy
        self._thread = self._proxy = None

        try:
            if proxy is not None and thread is not None and thread.is_alive():
                try:
                    proxy.shutdown()
                except Exception:
                    pass  # already terminated

            if thread is not None:
                thread.join(STOP_TIMEOUT)

                if thread.is_alive():
                    warn(
                        f"HDL simulation for {self._name!r} did not stop in {STOP_TIMEOUT:g} seconds"
                    )
        finally:
            if self._directory is not None:
                self._directory.cleanup()
                self._directory = None

    def _terminated(self, message: str) -> str:
        """Create message about terminated HDL simulation."""
        text: str = f"HDL simulation for {self._name!r} {message}. Check output from HDL simulator."

        if self._error is not None and not isinstance(self._error, SystemExit):
            text += f" Last error: {self._error!r}"

        return text

    def _run(self) -> None:
        """Run blocking HDL simulation. Runs in a separate thread."""
        try:
            run_simulation(**{self._name: self._sim})
        except BaseException as exception:
            # The cocotb runner terminates (SystemExit) or raises exception, when HDL simulation failed. Test
            # results are already reported by test phases. Remember it to explain unexpected termination.
            self._error = exception
