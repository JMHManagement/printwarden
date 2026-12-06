"""The test helpers that build 3MF zips must give the same bytes on every call. print_from_link's fake fetch
rebuilds the model each time and the tool compares digests, so a clock-dependent zip made the suite flaky."""
import time

import pytest

from test_preflight import sliced
from test_print_from_link import project


@pytest.mark.parametrize("build", [project, sliced])
def test_zip_helpers_do_not_depend_on_the_clock(build, monkeypatch):
    real = time.time()
    monkeypatch.setattr(time, "time", lambda: real)
    first = build()
    monkeypatch.setattr(time, "time", lambda: real + 5)
    assert build() == first
