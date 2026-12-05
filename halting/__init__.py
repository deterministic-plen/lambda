"""Halting / termination analysis package (moved from semantics.py).

``halting.driver.check_halting`` is the public entry point; the submodules
implement the path-fact, rank, summary, size-change and witness domains.
"""

from __future__ import annotations

from . import core, facts, rank, summaries, witness, driver
from .driver import check_halting
from .summaries import compute_halting_summaries

__all__ = ["check_halting", "compute_halting_summaries"]
