"""Accessibility of the web UI, checked with axe-core in a real browser (CI's `browser` job, every engine).

Each view is checked after it has real content on it (an answer with citations, a briefing, a dossier with
evidence, an analysis), against WCAG 2.1 A and AA and axe's best practices. Every violation fails the test, with
the rule, its impact and the elements it found.

    IBN_SINA_E2E_URL=http://127.0.0.1:8000 IBN_SINA_AXE_JS=node_modules/axe-core/axe.min.js pytest e2e -q
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect  # noqa: E402

URL = os.environ.get("IBN_SINA_E2E_URL", "")
AXE = os.environ.get("IBN_SINA_AXE_JS", "")
ARTIFACTS = Path(os.environ.get("IBN_SINA_E2E_ARTIFACTS", "e2e-artifacts"))
pytestmark = pytest.mark.skipif(not (URL and AXE), reason="set IBN_SINA_E2E_URL and IBN_SINA_AXE_JS (axe-core)")
SLOW = 60_000
TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice"]


@pytest.fixture(params=["light", "dark"])
def page(browser, request):
    context = browser.new_context(viewport={"width": 1400, "height": 900}, color_scheme=request.param)
    pg = context.new_page()
    pg.goto(URL)
    yield pg
    if getattr(request.node, "rep_call", None) is not None and request.node.rep_call.failed:
        ARTIFACTS.mkdir(exist_ok=True)
        pg.screenshot(path=str(ARTIFACTS / f"{request.node.name}.png"), full_page=True)
    context.close()


def check(page: Page, view: str) -> None:
    page.add_script_tag(path=AXE)
    result = page.evaluate("async (tags) => await axe.run(document, {runOnly: tags, resultTypes: ['violations']})",
                           TAGS)
    problems = [f"{v['impact']} {v['id']}: {v['help']} -> "
                + "; ".join(" ".join(n["target"]) for n in v["nodes"][:5]) for v in result["violations"]]
    assert problems == [], f"{view}: {len(problems)} accessibility problem(s):\n" + "\n".join(problems)


def test_ask_view(page: Page):
    check(page, "Ask, empty")
    page.fill("#q", "How many visitors can one escort accompany?")
    page.click("#send")
    answer = page.locator("#log .msg.assistant").last
    expect(answer.locator("button.cite").first).to_be_visible(timeout=SLOW)
    answer.locator("button.cite").first.click()
    expect(page.locator("#source-list")).to_contain_text(re.compile(r"escort", re.I))
    check(page, "Ask, with an answer and its sources")


def test_briefings_view(page: Page):
    page.click("#tab-brief")
    check(page, "Briefings, empty")
    page.fill("#brief-text", "Brief me on dark vessels in the strait")
    page.click("#brief-go")
    expect(page.locator("#brief-status")).to_contain_text("Done:", timeout=SLOW)
    check(page, "Briefings, with a briefing")


def test_entities_view(page: Page):
    page.click("#tab-ent")
    page.fill("#ent-q", "Kestrel")
    page.press("#ent-q", "Enter")
    first = page.locator("#ent-list li").first
    expect(first).to_contain_text("Kestrel", timeout=SLOW)
    first.click()
    expect(page.locator("#dossier")).to_contain_text("Kestrel", timeout=SLOW)
    page.locator("#dossier button.cite").first.click()
    expect(page.locator("#evidence-panel")).to_be_visible()
    check(page, "Entities, with a dossier and evidence")


def test_analysis_view(page: Page):
    page.click("#tab-wf")
    check(page, "Analysis, empty")
    page.fill("#wf-q", "The Kestrel Dawn went dark near the strait again. What should we do?")
    page.click("#wf-go")
    expect(page.locator("#wf-status")).to_contain_text("awaiting_review", timeout=2 * SLOW)
    check(page, "Analysis, awaiting review")
