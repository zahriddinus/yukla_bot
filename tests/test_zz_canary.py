"""Canary: proves a failing test blocks the deploy. Removed in the next commit."""


def test_canary_must_fail():
    assert False, "deliberate failure"
