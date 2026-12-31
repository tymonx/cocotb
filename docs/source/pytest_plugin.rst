.. _pytest-plugin:

*************
Pytest Plugin
*************

.. warning::
    The pytest plugin is under active development and the API **will** change in breaking ways over the next release or two.

    You can still use pytest with the :ref:`Python runners <runner-with-pytest>` for building designs and running simulations,
    and you can also still use pytest features in cocotb tests, such :func:`pytest.raises`, :func:`pytest.skip`, or pytest's assertion rewriting.

The pytest plugin runs cocotb tests with `pytest`_.
It builds your HDL design, runs the simulator, and reports every cocotb test as a regular pytest test.
You get pytest `fixtures`_, `marks`_, parametrization, `plugins`_ like `pytest-xdist`_, and the usual pytest command line.

The plugin is split into two pages:

* This page teaches how to use the plugin: a :ref:`tutorial <pytest-plugin-tutorial>`,
  :ref:`how-to guides <pytest-plugin-how-to>` and an :ref:`explanation <pytest-plugin-explanation>` of how it works.
* :ref:`api-pytest-plugin` describes fixtures, markers, the runner and all options.


.. _pytest-plugin-tutorial:

Tutorial: your first cocotb test with pytest
============================================

In this tutorial you will test a small D flip-flop.
You need Python, `pytest`_, cocotb and one of the :ref:`supported simulators <simulator-support>`
(this tutorial uses Icarus Verilog; the plugin picks the first simulator it finds).

Create the following project:

.. code:: text

    my_project/
    ├── pyproject.toml
    ├── conftest.py
    ├── dff.sv
    └── tests/
        └── test_dff.py

The HDL design, ``dff.sv``:

.. code:: systemverilog

    `timescale 1ns/1ps

    module dff #(
        parameter WIDTH = 8
    ) (
        input  logic             clk,
        input  logic             rst,
        input  logic [WIDTH-1:0] d,
        output logic [WIDTH-1:0] q
    );
        always_ff @(posedge clk) begin
            if (rst) q <= '0;
            else     q <= d;
        end
    endmodule

Enable the plugin in ``pyproject.toml``:

.. code:: toml

    [tool.pytest.ini_options]
    addopts = "-p cocotb_tools.pytest.plugin"

Tell the plugin how to build the design in ``conftest.py``.
A *DUT fixture* builds the HDL design and returns what is needed to run the simulation:

.. code:: python

    from pathlib import Path

    import pytest
    from cocotb.clock import Clock

    from cocotb_tools.pytest import fixtures
    from cocotb_tools.pytest.runner import FixtureRunner


    @fixtures.dut(name="dut", scope="module")
    def dff(runner: FixtureRunner) -> FixtureRunner:
        """Build the HDL design once per Python module with cocotb tests."""
        runner.build(hdl_toplevel="dff", sources=[Path(__file__).parent / "dff.sv"])
        return runner


    @pytest.fixture(autouse=True)
    async def clock(dut):
        """Start a clock before each cocotb test. It runs inside the simulator."""
        Clock(dut.clk, 10, unit="ns").start()
        yield

Write cocotb tests in ``tests/test_dff.py``.
They are ``async`` functions marked with ``@pytest.mark.cocotb`` that request the ``dut`` fixture:

.. code:: python

    import pytest
    from cocotb.triggers import RisingEdge


    @pytest.fixture
    async def reset(dut):
        """Reset the DUT before a test."""
        dut.rst.value = 1
        dut.d.value = 0
        await RisingEdge(dut.clk)
        await RisingEdge(dut.clk)
        dut.rst.value = 0


    @pytest.mark.cocotb
    async def test_reset(dut, reset):
        await RisingEdge(dut.clk)
        assert dut.q.value == 0


    @pytest.mark.cocotb
    @pytest.mark.parametrize("value", [1, 42, 255])
    async def test_capture(dut, reset, value):
        dut.d.value = value
        await RisingEdge(dut.clk)
        await RisingEdge(dut.clk)
        assert dut.q.value == value

Run it:

.. code:: shell

    pytest -rA

.. code:: text

    collected 1 item

    tests/test_dff.py .

    =========================== short test summary info ============================
    PASSED tests/test_dff.py::dut::test_dff.test_reset
    PASSED tests/test_dff.py::dut::test_dff.test_capture[1]
    PASSED tests/test_dff.py::dut::test_dff.test_capture[42]
    PASSED tests/test_dff.py::dut::test_dff.test_capture[255]
    ============================== 4 passed in 1.05s ===============================

The plugin built the design, started the simulator and ran all four cocotb tests.
You can list what the simulator will run without running the tests:

.. code:: shell

    pytest --collect-only

.. code:: text

    <Dir my_project>
      <Dir tests>
        <Module test_dff.py>
          <CocotbRunner dut>
            <CocotbTest test_dff.test_reset>
            <CocotbTest test_dff.test_capture[1]>
            <CocotbTest test_dff.test_capture[42]>
            <CocotbTest test_dff.test_capture[255]>

From here, continue with the how-to guides below.


.. _pytest-plugin-how-to:

How-to guides
=============

.. _pytest-plugin-enable:

Enable the plugin
-----------------

Use ``addopts`` in ``pyproject.toml`` (as in the tutorial) or in ``pytest.ini``:

.. code:: ini

    [pytest]
    addopts = -p cocotb_tools.pytest.plugin

Alternatively, load it from the ``conftest.py`` in the root of your project:

.. code:: python

    pytest_plugins = ("cocotb_tools.pytest.plugin",)

Or from the command line:

.. code:: shell

    pytest -p cocotb_tools.pytest.plugin

If you publish a Python package that depends on cocotb, register the plugin for all its users with an entry point:

.. code:: toml

    [project.entry-points.pytest11]
    cocotb = "cocotb_tools.pytest.plugin"


.. _pytest-plugin-build-system:

Use your own build system or simulator command
----------------------------------------------

The DUT fixture decides how the simulation is started.
The value it returns can be:

* a :class:`~cocotb_tools.pytest.runner.FixtureRunner` or any other callable, which is called,
* a string, which is run as a shell command,
* a list of arguments, which is run as a command.

.. code:: python

    from cocotb_tools.pytest import fixtures


    @fixtures.dut(name="dut", scope="module")
    def dut_from_make(request):
        return ["make", "-C", "hdl", "sim"]

The command must start a simulator with cocotb.
See :ref:`custom-flows` for how to do that.
The plugin passes its configuration to the command with ``COCOTB_*`` environment variables.
If the simulator does not start, the cocotb tests of that DUT fixture fail with a setup error and the output of the simulator is shown.


Set up and tear down the DUT with fixtures
------------------------------------------

Fixtures requested by cocotb tests run inside the simulator, so they can be ``async``, ``async`` generators or plain functions,
and they can drive the DUT.
Use ``autouse=True`` to apply a fixture to every test (see the clock in the :ref:`tutorial <pytest-plugin-tutorial>`).
Code after ``yield`` runs after the test:

.. code:: python

    @pytest.fixture(autouse=True)
    async def idle_dut(dut):
        dut.valid.value = 0
        yield
        dut.valid.value = 0
        await FallingEdge(dut.clk)


Parametrize, skip and expect failures
-------------------------------------

Pytest marks work on cocotb tests:

.. code:: python

    @pytest.mark.cocotb
    @pytest.mark.parametrize("value", [1, 42, 255])
    async def test_capture(dut, value): ...


    @pytest.mark.cocotb
    @pytest.mark.skipif(sys.platform == "win32", reason="not supported")
    async def test_posix_only(dut): ...


    @pytest.mark.cocotb
    @pytest.mark.xfail(reason="known issue")
    async def test_known_issue(dut): ...

Existing tests that use ``@cocotb.test(...)`` and ``@cocotb.parametrize(...)`` keep working.
The plugin turns their arguments (``skip``, ``expect_fail``, ``timeout_time``, ...) into the equivalent pytest marks.


Limit simulation time
---------------------

Fail a test when it runs longer than a given *simulation* time with :deco:`~cocotb_tools.pytest.mark.cocotb_timeout`:

.. code:: python

    @pytest.mark.cocotb
    @pytest.mark.cocotb_timeout(duration=200, unit="ns")
    async def test_dut_feature(dut): ...


Build with different parameters, simulators or options
-------------------------------------------------------

Every ``--cocotb-*`` command line option can also be set in the configuration file (use underscores instead of dashes and drop the leading ``--``)
or with an environment variable.
For example, to override HDL parameters and rebuild the design:

.. code:: shell

    pytest --cocotb-parameters WIDTH=16 --cocotb-always

.. code:: toml

    [tool.pytest.ini_options]
    cocotb_simulator = "verilator"
    cocotb_parameters = ["WIDTH=16"]
    cocotb_waves = true

Command line options take precedence over the configuration file, which takes precedence over environment variables.
The full list is in :ref:`pytest-plugin-options`.
To set options per design from code, pass arguments to ``runner.build()`` and ``runner.test()`` in the DUT fixture
(see :class:`~cocotb_tools.pytest.runner.FixtureRunner`).


Reproduce a failure, record waves or debug in the GUI
-----------------------------------------------------

A failed test prints the random seed it used.
Run again with the same seed, and optionally enable waveforms or the simulator GUI:

.. code:: shell

    pytest --cocotb-seed 1391658036 --cocotb-waves
    pytest --cocotb-gui


See the results of cocotb tests
-------------------------------

Pytest shows the result of every cocotb test.
List them in the pytest summary with ``-r``, or watch results live together with the simulator output with ``-s``:

.. code:: shell

    pytest -rA
    pytest -s -v

Add ``--cocotb-summary`` to get a table with simulation time, real time and speed of each test:

.. code:: shell

    pytest --cocotb-summary

.. code:: text

    ** TEST                                                STATUS  SIM TIME (ns)  REAL TIME (s)  RATIO (ns/s) **
    --------------------------------------------------------------------------------
    ** tests/test_dff.py::dut::test_dff.test_reset          PASS          10.00           0.00      15313.27  **
    ** tests/test_dff.py::dut::test_dff.test_capture[1]     PASS          20.00           0.00      23817.74  **
    ...


Select tests
------------

List the tests the simulator would run, without running them:

.. code:: shell

    pytest --collect-only
    pytest --collect-only -q -k "capture and 42"

Collecting needs the simulator, because cocotb tests are discovered inside it.
To only look at test names without building the design or starting a simulator, use
``--cocotb-collect-without-runner``.
The result can differ from a real run, because the DUT is not available.

Cocotb tests are regular pytest tests, so every selection method works for them: expressions (``-k``, ``-m``),
node identifiers and ``--deselect``:

.. code:: shell

    pytest -k "capture and 42"
    pytest -m "not slow"
    pytest "tests/test_dff.py::dut::test_dff.test_capture[42]"
    pytest --deselect "tests/test_dff.py::dut::test_dff.test_reset"

Markers of cocotb tests (for example a custom ``slow`` marker) are visible to ``-m``.

See :ref:`pytest-plugin-selection` for how it works.


Run tests in parallel
---------------------

Install `pytest-xdist`_ and use ``-n``:

.. code:: shell

    pytest -n 4

The cocotb tests of one design are distributed between workers: every worker builds the design in its own directory
and runs the cocotb tests that were scheduled to it.
Every cocotb test runs exactly once and test identifiers do not change.
See :ref:`pytest-plugin-parallel` for details and limitations.


Create a JUnit XML report
-------------------------

cocotb generates a JUnit XML test report file for every regression.
See :ref:`junit` for the general behavior of this file and :ref:`junit-reference` for its schema.
Use pytest's ``--junit-xml`` command line option to specify the output file name:

.. code:: shell

    pytest --junit-xml=junit.xml

:ref:`Attachments <junit-attachments>` are added only when the ``junit_logging`` pytest option is set to
``system-out`` or ``all``:

.. code:: shell

    pytest --override-ini=junit_logging=system-out --junit-xml=junit.xml

The path hint used to convert absolute paths to relative ones (see :ref:`junit-paths`)
is the directory where ``pytest`` was invoked.
Override it with the :envvar:`COCOTB_RESULTS_RELATIVE_TO` environment variable:

.. code:: shell

    COCOTB_RESULTS_RELATIVE_TO=$(pwd)/cocotb_subproject pytest --junit-xml=junit.xml


.. _pytest-plugin-explanation:

Explanation
===========

.. _pytest-plugin-how-it-works:

How it works
------------

.. image:: diagrams/svg/pytest_plugin_overview.svg

Cocotb tests must run *inside* the simulator, but you start ``pytest`` outside of it.
So the plugin runs pytest twice, in two processes that complement each other.

The main process is the ``pytest`` you started.
For each DUT fixture it creates a *cocotb runner* (``dut`` in the tutorial).
The cocotb runner builds the design, starts the simulator in the background and keeps it running
as long as the cocotb tests of that cocotb runner are running.
Cocotb tests are regular pytest tests for the main process, so selecting them, ordering them, stopping on first failure
(``-x``) and plugins like `pytest-xdist`_ work as for any other test.
The main process runs setup, call and teardown of each cocotb test by asking the simulator to do it with RPC
(Remote Procedure Call, :mod:`xmlrpc`), and uses the test report it receives as the report of that cocotb test.
Other pytest plugins (JUnit XML, ``-rA``, ...) see every cocotb test.

The second pytest runs inside the simulator.
It imports your test modules, collects cocotb tests, and waits for requests from the main process.
It sets up fixtures, runs tests (``async`` fixtures and tests are run by cocotb) and tears them down on request.
Both processes use the same command line arguments, so options like ``-v`` or ``-s`` apply to both.

Cocotb tests are named after their cocotb runner and Python module:
``tests/test_dff.py::dut::test_dff.test_capture[42]``.

Cocotb tests must be known before they are run, so selection and ordering can be applied.
The main process runs each cocotb runner with ``--collect-only`` first: the simulator only collects tests and reports
their names, markers and keywords, and exits.
That is why collecting needs the HDL design to be built.

.. _pytest-plugin-selection:

How test selection works
------------------------

The simulator collects all cocotb tests, regardless of ``-k``, ``-m`` and ``--deselect``,
and reports them with their markers and keywords.
The main process creates a test item for each of them and applies the selection as for any other test.
Only the selected cocotb tests are requested from the simulator.

.. _pytest-plugin-parallel:

Parallel execution
------------------

`pytest-xdist`_ distributes cocotb tests between workers as any other tests.
Each worker starts its own simulation for the cocotb runners of the cocotb tests that were scheduled to it,
so cocotb tests of one design run in parallel in many simulators.

* Test identifiers do not depend on the number of workers.
* Each worker uses its own build directory (``<build_dir>/<worker>``, for example ``gw0``).
  This is done for :class:`~cocotb_tools.pytest.runner.FixtureRunner`.
  If your DUT fixture builds in another way, workers must not share build and result directories.
* The design is built once per worker that runs any of its cocotb tests.
* ``--dist loadscope`` and ``--dist loadfile`` keep cocotb tests of the same module or file in the same worker,
  so the design is built once and one simulator is used.


.. _pytest: https://docs.pytest.org/en/stable/contents.html
.. _fixtures: https://docs.pytest.org/en/stable/explanation/fixtures.html#about-fixtures
.. _plugins: https://docs.pytest.org/en/stable/reference/plugin_list.html#plugin-list
.. _marks: https://docs.pytest.org/en/stable/how-to/mark.html
.. _pytest-xdist: https://github.com/pytest-dev/pytest-xdist
