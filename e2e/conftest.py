"""Playwright's pytest plugin (pytest-playwright) provides the `browser` fixture; this hook lets a test's fixture
see whether the test failed, to keep a screenshot."""

import pytest


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)
