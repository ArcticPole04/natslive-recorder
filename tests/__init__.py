"""Offline test suite for natslive-recorder.

This package is importable as ``tests`` from the repository root, which is
what ``python -m unittest discover -s tests`` relies on. Test modules must
import shared helpers as ``from tests._tiers import ...`` rather than relying
on the tests directory happening to be on ``sys.path``: the latter works
locally but breaks in a clean clone whenever a helper is added without being
committed.
"""
