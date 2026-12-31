# Copyright cocotb contributors
# Licensed under the Revised BSD License, see LICENSE for details.
# SPDX-License-Identifier: BSD-3-Clause

"""Tests focused on RPC between the main pytest parent process and pytest sub-process (HDL simulator)."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from threading import Event, Thread
from xmlrpc.client import Fault, ServerProxy

import pytest

from cocotb_tools.pytest._rpc import Server
from cocotb_tools.pytest._simulation import Simulation, SimulationError, set_environment


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[Server, ServerProxy]]:
    """Create RPC server with client."""
    rpc = Server(tmp_path / "address")
    yield rpc, ServerProxy((tmp_path / "address").read_text(), allow_none=True)
    rpc.close()


def _serve(rpc: Server, count: int) -> Thread:
    """Handle requests as the simulator thread does: answer with JSON describing the request."""

    def run() -> None:
        for _ in range(count):
            request = rpc.get(5)
            assert request is not None
            request.response.set_result(json.dumps([request.method, *request.args]))

    thread = Thread(target=run)
    thread.start()
    return thread


def test_pytest_plugin_rpc_methods(server: tuple[Server, ServerProxy]) -> None:
    """Test that requests are passed to the simulator thread, and responses are returned."""
    rpc, proxy = server
    thread = _serve(rpc, 3)

    assert json.loads(proxy.setup("a.py::t")) == ["setup", "a.py::t"]
    assert json.loads(proxy.call("a.py::t")) == ["call", "a.py::t"]
    assert json.loads(proxy.teardown("a.py::t", "")) == ["teardown", "a.py::t", ""]

    thread.join()


def test_pytest_plugin_rpc_unknown_method(server: tuple[Server, ServerProxy]) -> None:
    """Test that only known methods are available."""
    _, proxy = server

    with pytest.raises(Fault):
        proxy.system.listMethods.__self__.__getattr__("exec")("ls")


def test_pytest_plugin_rpc_error_is_fault(server: tuple[Server, ServerProxy]) -> None:
    """Test that exception from the simulator thread is sent back to the caller."""
    rpc, proxy = server

    def run() -> None:
        request = rpc.get(5)
        assert request is not None
        request.response.set_exception(RuntimeError("boom"))

    thread = Thread(target=run)
    thread.start()

    with pytest.raises(Fault, match="boom"):
        proxy.setup("a.py::t")

    thread.join()


def test_pytest_plugin_rpc_close_fails_pending_requests(
    server: tuple[Server, ServerProxy],
) -> None:
    """Test that stopping the server never leaves a caller waiting forever."""
    rpc, proxy = server

    def run() -> None:
        assert rpc.get(5) is not None  # receive it, never respond
        rpc.close()

    thread = Thread(target=run)
    thread.start()

    with pytest.raises(Fault, match="stopped"):
        proxy.setup("a.py::t")

    thread.join()


def test_pytest_plugin_rpc_get_timeout(server: tuple[Server, ServerProxy]) -> None:
    """Test waiting for a request with a timeout."""
    rpc, _ = server
    assert rpc.get(0.01) is None


def test_pytest_plugin_simulation_not_started() -> None:
    """Test sending a request to simulation that was not started."""
    with pytest.raises(SimulationError, match="not started"):
        Simulation("dut", lambda: None, {}).request("setup", "a")


def test_pytest_plugin_simulation_terminated_before_ready() -> None:
    """Test simulation that ends without providing address of RPC server."""
    simulation = Simulation("dut", lambda: None, {})

    with pytest.raises(SimulationError, match="did not start"):
        simulation.start()

    simulation.stop()


def test_pytest_plugin_simulation_failed_before_ready() -> None:
    """Test that error of simulation is part of the message."""

    def fail() -> None:
        raise ValueError("no simulator")

    with pytest.raises(SimulationError, match="no simulator"):
        Simulation("dut", fail, {}).start()


def test_pytest_plugin_simulation_start_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test timeout of waiting for simulation."""
    release = Event()
    monkeypatch.setenv("COCOTB_PYTEST_START_TIMEOUT", "0.2")
    simulation = Simulation("dut", release.wait, {})

    try:
        with pytest.raises(SimulationError, match="not ready"):
            simulation.start()
    finally:
        release.set()
        simulation.stop()


def test_pytest_plugin_simulation_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that environment variables are set only for the time of starting simulation."""
    monkeypatch.setenv("COCOTB_TEST_A", "old")
    monkeypatch.delenv("COCOTB_TEST_B", raising=False)

    with set_environment({"COCOTB_TEST_A": "new", "COCOTB_TEST_B": "new"}):
        assert os.environ["COCOTB_TEST_A"] == "new"
        assert os.environ["COCOTB_TEST_B"] == "new"

    assert os.environ["COCOTB_TEST_A"] == "old"
    assert "COCOTB_TEST_B" not in os.environ
