"""Synthetic scale-test tooling: deterministic fleet, in-process fake ATS, staged runner."""

from cse.bench.fake_ats import FakeAts
from cse.bench.fleet import board_for, make_fleet
from cse.bench.render import render
from cse.bench.runner import run_scale_test

__all__ = ["FakeAts", "board_for", "make_fleet", "render", "run_scale_test"]
