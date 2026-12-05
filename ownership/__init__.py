"""Ownership analysis package (moved from semantics.py).

``ownership.linearity.check_linearity``, ``ownership.borrow.infer_borrows``
and ``ownership.world.check_world_linearity`` are the public entry points.
"""

from __future__ import annotations

from . import arena_rc, borrow, linearity, world
from .borrow import infer_borrows
from .linearity import check_linearity
from .world import check_world_linearity

__all__ = ["infer_borrows", "check_linearity", "check_world_linearity"]
