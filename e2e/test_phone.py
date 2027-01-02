"""The web UI on a phone-sized screen (CI's `browser` job): Chromium as a Pixel 7, WebKit as an iPhone 13 (touch,
mobile viewport), Firefox at the same size without touch emulation, which it doesn't offer.

Checks that no view is wider than the screen, that an analyst can ask, tap a citation and see the source, find
an entity and read its dossier, and that axe-core finds nothing, including WCAG 2.2's minimum tap-target size.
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
pytestmark = pytest.mark.skipif(not URL, reason="set IBN_SINA_E2E_URL to a running Ibn Sina")
SLOW = 60_000
DEVICES = {"chromium": "Pixel 7", "webkit": "iPhone 13"}


@pytest.fixture
def phone(playwright, browser, browser_name, request):
    if browser_name in DEVICES:
        options = dict(playwright.devices[DEVICES[browser_name]])
        options.pop("default_browser_type", None)
    else:  # Firefox: no mobile or touch emulation, so a phone-sized window
        options = {"viewport": {"width": 390, "height": 844}}
    context = browser.new_context(**options)
    pg = context.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    pg.goto(URL)
    yield pg
    if getattr(request.node, "rep_call", None) is not None and request.node.rep_call.failed:
        ARTIFACTS.mkdir(exist_ok=True)
        pg.screenshot(path=str(ARTIFACTS / f"{request.node.name}.png"), full_page=True)
    context.close()
    assert errors == [], f"JavaScript errors on the page: {errors}"


def no_sideways_scroll(page: Page, view: str) -> None:
    wide = page.evaluate("""() => {
        const w = document.documentElement.clientWidth;
        const name = (e) => e.tagName.toLowerCase() + (e.id ? '#' + e.id : '')
            + (e.className ? '.' + String(e.className).split(' ')[0] : '');
        const over = [...document.querySelectorAll('body *')].filter(e => {
            const r = e.getBoundingClientRect();
            return r.width > 0 && r.right > w + 1 && getComputedStyle(e).position !== 'fixed';
        }).filter(e => !e.closest('.tabs, pre, table, #graph, .text'));  // these scroll inside themselves
        return {page: document.documentElement.scrollWidth, screen: w, over: over.slice(0, 5).map(name)};
    }""")
    assert wide["page"] <= wide["screen"] + 1 and not wide["over"], f"{view} is wider than the screen: {wide}"


def in_view(page: Page, selector: str) -> bool:
    return page.evaluate("""(sel) => { const r = document.querySelector(sel).getBoundingClientRect();
        return r.top < innerHeight && r.bottom > 0; }""", selector)


def test_every_view_fits_the_screen(phone: Page):
    no_sideways_scroll(phone, "Ask")
    for tab, view in (("#tab-brief", "Briefings"), ("#tab-ent", "Entities"), ("#tab-wf", "Analysis"),
                      ("#tab-chat", "Ask")):
        phone.click(tab)
        no_sideways_scroll(phone, view)


def test_ask_and_tap_a_citation(phone: Page):
    phone.fill("#q", "How many visitors can one escort accompany?")
    phone.click("#send")
    answer = phone.locator("#log .msg.assistant").last
    expect(answer).to_contain_text("4 visitors", timeout=SLOW)
    no_sideways_scroll(phone, "Ask, with an answer")
    answer.locator("button.cite").first.click()
    expect(phone.locator("#source-list")).to_contain_text(re.compile(r"escort", re.I))
    phone.wait_for_function("""() => { const r = document.querySelector('#sources').getBoundingClientRect();
        return r.top < innerHeight && r.bottom > 0; }""", timeout=5_000)
    assert in_view(phone, "#sources"), "the tapped citation's source is off screen"


def test_find_an_entity_and_read_its_dossier(phone: Page):
    phone.click("#tab-ent")
    phone.fill("#ent-q", "Kestrel")
    phone.press("#ent-q", "Enter")
    expect(phone.locator("#dossier")).to_contain_text("Kestrel", timeout=SLOW)
    no_sideways_scroll(phone, "Entities, with a dossier")


def test_an_analyst_fixes_a_link_from_a_phone(phone: Page):
    """The dossier's analyst controls open inline rows of fields and buttons, which have to fit a phone."""
    phone.click("#tab-ent")
    phone.fill("#ent-q", "Kestrel")
    phone.press("#ent-q", "Enter")
    expect(phone.locator("#dossier")).to_contain_text("Kestrel", timeout=SLOW)

    phone.click("#wikidata-fix")
    no_sideways_scroll(phone, "Entities, with the link form open")
    phone.fill("#wikidata-input", "Q842")
    phone.click("#wikidata-form button[type=submit]")
    expect(phone.locator("#wikidata-row")).to_contain_text("Link saved.", timeout=SLOW)
    no_sideways_scroll(phone, "Entities, after saving a link")

    phone.click("#merge-open")
    no_sideways_scroll(phone, "Entities, with the merge form open")
    if phone.locator("#split-open").count():
        phone.click("#split-open")
        no_sideways_scroll(phone, "Entities, with the split form open")

    phone.click("#wikidata-undo")  # leave the graph as the documents left it
    expect(phone.locator("#wikidata-row")).to_contain_text("Correction dropped.", timeout=SLOW)


@pytest.mark.skipif(not AXE, reason="set IBN_SINA_AXE_JS (axe-core)")
def test_no_accessibility_problems_on_a_phone(phone: Page):
    phone.fill("#q", "How many visitors can one escort accompany?")
    phone.click("#send")
    expect(phone.locator("#log .msg.assistant button.cite").first).to_be_visible(timeout=SLOW)
    for tab in ("#tab-chat", "#tab-brief", "#tab-ent", "#tab-wf"):
        phone.click(tab)
        phone.add_script_tag(path=AXE)
        result = phone.evaluate("async () => await axe.run(document, {runOnly: ['wcag2a', 'wcag2aa', 'wcag21a', "
                                "'wcag21aa', 'wcag22aa', 'best-practice'], resultTypes: ['violations']})")
        problems = [f"{v['impact']} {v['id']}: {v['help']} -> "
                    + "; ".join(" ".join(n["target"]) for n in v["nodes"][:5]) for v in result["violations"]]
        assert problems == [], f"{tab} on a phone: " + "\n".join(problems)
