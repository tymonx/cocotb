# Copyright cocotb contributors
# Licensed under the Revised BSD License, see LICENSE for details.
# SPDX-License-Identifier: BSD-3-Clause

"""RPC (Remote Procedure Call) between the main pytest parent process and pytest sub-process (HDL simulator).

The main pytest parent process (controller) is managing HDL simulations. It starts them in the background and
drives them step by step with RPC requests, using the built-in :mod:`xmlrpc` module:

* ``setup(nodeid)``: run setup phase of cocotb test
* ``call(nodeid)``: run call phase of cocotb test
* ``teardown(nodeid, nextnodeid)``: run teardown phase of cocotb test
* ``shutdown()``: finish pytest session and stop HDL simulation

Each of them returns a JSON text with the serialized pytest test report of that phase (``shutdown`` returns
``null``). Reports are sent as JSON text and not as XML-RPC values, because they can contain integers that
do not fit in 32-bit integer (random seeds) and other types that XML-RPC cannot represent.

The server is running in the pytest sub-process (HDL simulator). The simulator thread is executing cocotb tests and
cannot be used to handle requests. Server is running in a separate thread, passes each request to the simulator thread
and waits for the result. The simulator thread is blocked, with the simulation time frozen, while waiting for
the next request.
"""

from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from socketserver import ThreadingMixIn
from threading import Lock, Thread
from typing import Any
from xmlrpc.server import SimpleXMLRPCRequestHandler, SimpleXMLRPCServer

#: Environment variable with path to file where pytest sub-process (simulator) writes URL of its RPC server.
RPC_ADDRESS_FILE_ENV: str = "COCOTB_PYTEST_RPC_ADDRESS_FILE"

#: Environment variable with idle timeout, in seconds, of pytest sub-process (simulator). It is stopping itself when
#: it does not receive any request in that time (the main pytest parent process was killed).
RPC_IDLE_TIMEOUT_ENV: str = "COCOTB_PYTEST_RPC_IDLE_TIMEOUT"

#: Default idle timeout in seconds
RPC_IDLE_TIMEOUT: float = 3600.0

#: Name of RPC methods
METHODS: tuple[str, ...] = ("setup", "call", "teardown", "shutdown")


@dataclass(eq=False)
class Request:
    """RPC request received from the main pytest parent process, to be handled by the simulator thread."""

    method: str
    """Name of RPC method."""

    args: tuple[Any, ...] = ()
    """Arguments of RPC method."""

    response: Future[str] = field(default_factory=Future)
    """Result of RPC method (JSON text). The thread that received RPC request is waiting for it."""


class _Handler(SimpleXMLRPCRequestHandler):
    """Handle only requests to the root path, without access logs."""

    rpc_paths = ("/",)

    def log_message(self, format: str, *args: Any) -> None:
        """Do not log requests to stderr."""


class _XMLRPCServer(ThreadingMixIn, SimpleXMLRPCServer):
    """Handle each request in own thread, so waiting for a response never blocks stopping the server."""

    daemon_threads = True


class Server:
    """XML-RPC server that passes requests to the simulator thread."""

    def __init__(self, address_file: Path | str) -> None:
        """Create and start RPC server, then publish its address.

        Args:
            address_file: Path to file where to write URL of the server. The main pytest parent process
                is waiting for that file. It is created atomically, when the server is ready for requests.
        """
        self._requests: Queue[Request] = Queue()
        self._pending: set[Request] = set()
        self._lock = Lock()

        # Listen only on loopback interface and let the OS choose a free port
        self._server = _XMLRPCServer(
            ("127.0.0.1", 0),
            requestHandler=_Handler,
            logRequests=False,
            allow_none=True,
        )

        for method in METHODS:
            self._server.register_function(self._forward(method), method)

        self._thread = Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="cocotb-pytest-rpc",
            daemon=True,
        )

        self._thread.start()

        host, port = self._server.server_address[:2]
        path = Path(address_file)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(f"http://{host!s}:{port}/")
        temporary.replace(path)  # atomic, the file is never partially written

    def get(self, timeout: float) -> Request | None:
        """Wait for the next request. Blocks the calling thread.

        Args:
            timeout: Maximum time to wait in seconds.

        Returns:
            Next request or :data:`None` if there was no request in the given time.
        """
        try:
            return self._requests.get(timeout=timeout)
        except Empty:
            return None

    def close(self) -> None:
        """Stop the server. Requests that were not responded are failed."""
        with self._lock:
            pending, self._pending = list(self._pending), set()

        for request in pending:
            if not request.response.done():
                request.response.set_exception(
                    RuntimeError("HDL simulation was stopped")
                )

        self._server.shutdown()
        self._server.server_close()

    def _forward(self, method: str) -> Any:
        """Create handler of RPC method that is executed in the server thread.

        Args:
            method: Name of RPC method.

        Returns:
            Function that passes request to the simulator thread and returns its response.
        """

        def handler(*args: Any) -> str:
            request = Request(method=method, args=args)

            with self._lock:
                self._pending.add(request)

            self._requests.put(request)

            try:
                # Raised exception is sent back as XML-RPC fault
                return request.response.result()
            finally:
                with self._lock:
                    self._pending.discard(request)

        return handler
