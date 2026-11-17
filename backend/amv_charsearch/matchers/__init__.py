"""Matcher registry: every module in this folder that sets MATCHER_CLASS.

Names come from module file names ("colour_standin.py" -> "colour-standin"),
so listing them imports nothing heavy and two branches that each add one
matcher file never edit the same line.
"""

import importlib
import pkgutil
from pathlib import Path

_SKIP = {"base"}


def available_matchers():
    folder = Path(__file__).resolve().parent
    names = []
    for info in pkgutil.iter_modules([str(folder)]):
        if info.name.startswith("_") or info.name in _SKIP:
            continue
        names.append(info.name.replace("_", "-"))
    return sorted(names)


def matcher_class(name):
    names = available_matchers()
    if name not in names:
        raise ValueError(
            f"Unknown matcher '{name}'. Available matchers: {', '.join(names) or 'none'}."
        )
    module = importlib.import_module(f"{__name__}.{name.replace('-', '_')}")
    cls = getattr(module, "MATCHER_CLASS", None)
    if cls is None:
        raise ValueError(f"Matcher module '{name}' does not define MATCHER_CLASS.")
    cls.name = name
    return cls


def create_matcher(name, settings, ctx):
    return matcher_class(name)(settings, ctx)
