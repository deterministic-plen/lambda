"""LLVM IR code-generation package for the Lambda compiler.

``compiler.py`` is a thin backward-compatible facade over this package.
"""

from __future__ import annotations

from .driver import DriverMixin
from .expr import ExprMixin
from .prim import PrimMixin
from .adt import AdtMixin
from .array import ArrayMixin
from .closure import ClosureMixin
from .rc import RcMixin
from .verify import VerifyMixin


class Compiler(DriverMixin, ExprMixin, PrimMixin, AdtMixin, ArrayMixin,
               ClosureMixin, RcMixin, VerifyMixin):
    """The LLVM IR backend.

    Composed from one mixin per lowering responsibility (all defined in
    this package); the methods share the compiler state declared by
    :meth:`driver.DriverMixin.__init__`.
    """
