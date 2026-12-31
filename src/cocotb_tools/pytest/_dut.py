# Copyright cocotb contributors
# Licensed under the Revised BSD License, see LICENSE for details.
# SPDX-License-Identifier: BSD-3-Clause

"""Identity of cocotb runner for (parametrized) DUT fixtures.

A parametrized DUT fixture creates one cocotb runner per parameter set. The main pytest parent process tells
pytest sub-process (simulator) which parameter set it is running for, so only cocotb tests of that parameter set
are collected and executed there.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Sequence
from typing import Any

from _pytest.scope import Scope
from pytest import FixtureDef

#: Environment variable with parameters of cocotb runner as JSON: ``{"argument name": parameter index}``.
DUT_PARAMS_ENV: str = "COCOTB_PYTEST_DUT_PARAMS"


def get_scoped_params(callspec: Any, scope: str) -> dict[str, int]:
    """Get parameters that are creating separate cocotb runners.

    Args:
        callspec: Parameters of test function (``item.callspec``) or :data:`None` if not parametrized.
        scope: Scope of the DUT fixture.

    Returns:
        Mapping from name of argument to index of its parameter, only for arguments with the same or
        higher scope than the DUT fixture. Lower scoped parameters are not creating a new cocotb runner.
    """
    if callspec is None:
        return {}

    return {
        arg: callspec.indices[arg]
        for arg, arg_scope in callspec._arg2scope.items()
        if arg_scope >= Scope(scope)
    }


def _id_from_value(value: object) -> str | None:
    """Convert value to identifier the same way as pytest does."""
    if isinstance(value, bytes):
        return value.decode("ascii", "backslashreplace")

    if isinstance(value, str):
        return value

    if value is None or isinstance(value, (float, int, bool, complex)):
        return str(value)

    if isinstance(value, enum.Enum):
        return str(value)

    if isinstance(value, re.Pattern):
        return str(value.pattern)

    name = getattr(value, "__name__", None)

    return name if isinstance(name, str) else None


def get_param_id(
    callspec: Any,
    argname: str,
    fixturedefs: Sequence[FixtureDef[Any]] | None = None,
) -> str:
    """Get identifier of a parameter, the same one that pytest would use in a test name.

    Args:
        callspec: Parameters of test function (``item.callspec``).
        argname: Name of argument.
        fixturedefs: Definitions of fixture with that name, the last one provides ``ids``.

    Returns:
        Identifier from ``pytest.param(id=...)``, from ``ids`` of the fixture, generated from value or ``argname<index>``.
    """
    index: int = callspec.indices[argname]
    value: object = callspec.params[argname]

    # Pytest already generated identifiers, one per parametrization in the same order as parameters were added.
    # It handles ``pytest.param(id=...)``, ``ids`` and everything else. Use it when it can be mapped to arguments.
    idlist: list[str] = list(getattr(callspec, "_idlist", ()))

    if len(idlist) == len(callspec.params):
        return dict(zip(callspec.params, idlist))[argname]

    fixturedef = fixturedefs[-1] if fixturedefs else None
    ids: Any = getattr(fixturedef, "ids", None)

    if callable(ids):
        generated = ids(value)

        if generated is not None:
            return _id_from_value(generated) or str(generated)

    elif ids is not None and index < len(ids) and ids[index] is not None:
        return _id_from_value(ids[index]) or str(ids[index])

    return _id_from_value(value) or f"{argname}{index}"
