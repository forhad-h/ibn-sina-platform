"""The web UI in a real browser (Chromium, through Playwright) against a running Ibn Sina.

Run against a server that has the samples ingested and a dev signing key (CI's `browser` job starts one):

    IBN_SINA_E2E_URL=http://127.0.0.1:8000 pytest e2e -q

Every test drives the page as an analyst would: type, click, wait for what the page shows. Nothing calls the API
directly except to confirm what the page did. Screenshots of failures land in e2e-artifacts/.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect  # noqa: E402

URL = os.environ.get("IBN_SINA_E2E_URL", "")
SAMPLES = Path(__file__).resolve().parent.parent / "samples"
ARTIFACTS = Path(os.environ.get("IBN_SINA_E2E_ARTIFACTS", "e2e-artifacts"))
pytestmark = pytest.mark.skipif(not URL, reason="set IBN_SINA_E2E_URL to a running Ibn Sina")
SLOW = 60_000  # ms: answers, briefings and analyses run real code paths


@pytest.fixture
def page(browser, request):
    context = browser.new_context(accept_downloads=True, viewport={"width": 1400, "height": 900})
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


def test_upload_shows_each_file_indexed(page: Page):
    page.set_input_files("#file", str(SAMPLES / "msma-vessel-reporting-policy.md"))
    expect(page.locator("#upload-status")).to_contain_text("msma-vessel-reporting-policy.md:", timeout=SLOW)
    expect(page.locator("#upload-status")).to_contain_text(re.compile(r"indexed"))
    expect(page.locator("#docs")).to_contain_text("vessel", ignore_case=True)


def test_ask_answers_with_citations_and_shows_the_source(page: Page):
    page.fill("#q", "How many visitors can one escort accompany?")
    page.click("#send")
    answer = page.locator("#log .msg.assistant").last
    expect(answer).to_contain_text("4 visitors", timeout=SLOW)
    cite = answer.locator("button.cite").first
    expect(cite).to_be_visible()
    cite.click()
    expect(page.locator("#source-list")).to_contain_text(re.compile(r"escort", re.I))
    # the conversation is kept and offered again
    expect(page.locator("#history option")).not_to_have_count(1, timeout=SLOW)


def test_research_mode_streams_tool_steps_and_a_verified_answer(page: Page):
    page.check("#research")
    page.fill("#q", "Who owns the Kestrel Dawn?")
    page.click("#send")
    stats = page.locator("#log .stats").last
    expect(stats).to_contain_text("tool call", timeout=SLOW)
    expect(page.locator("#log .msg.assistant").last.locator("button.cite").first).to_be_visible()


def test_briefing_is_generated_downloaded_and_verified(page: Page, tmp_path: Path):
    page.click("#tab-brief")
    page.fill("#brief-text", "Brief me on dark vessels in the strait")
    page.click("#brief-go")
    expect(page.locator("#brief-status")).to_contain_text("Done:", timeout=SLOW)
    link = page.locator("#brief-list a", has_text=re.compile(r"Download PDF"))
    expect(link.first).to_be_visible()
    with page.expect_download(timeout=SLOW) as dl:
        link.first.click()
    pdf = tmp_path / "briefing.pdf"
    dl.value.save_as(pdf)
    assert pdf.read_bytes()[:5] == b"%PDF-"
    page.set_input_files("#verify-file", str(pdf))
    expect(page.locator("#verify-status")).to_contain_text("Authentic", timeout=SLOW)
    expect(page.locator("#verify-status")).to_contain_text("Signature: valid")
    # a changed copy is refused
    changed = tmp_path / "changed.pdf"
    data = bytearray(pdf.read_bytes())
    data[len(data) // 2] ^= 0x01
    changed.write_bytes(bytes(data))
    page.set_input_files("#verify-file", str(changed))
    expect(page.locator("#verify-status")).to_contain_text("Not verified", timeout=SLOW)


def test_entity_search_opens_a_dossier_with_evidence(page: Page):
    page.click("#tab-ent")
    page.fill("#ent-q", "Kestrel")
    page.press("#ent-q", "Enter")
    first = page.locator("#ent-list li").first
    expect(first).to_contain_text("Kestrel", timeout=SLOW)
    first.click()
    dossier = page.locator("#dossier")
    expect(dossier).to_be_visible()
    expect(dossier).to_contain_text("Kestrel", timeout=SLOW)
    evidence = dossier.locator("button.cite").first
    expect(evidence).to_be_visible()
    evidence.click()
    expect(page.locator("#evidence-panel")).to_be_visible()
    expect(page.locator("#evidence-list")).not_to_be_empty()


def test_an_analyst_fixes_a_wikidata_link_from_the_dossier(page: Page):
    """Linking follows Wikidata's ranking, so an analyst has to be able to put a link right where they read it."""
    page.click("#tab-ent")
    page.fill("#ent-q", "Kestrel")
    page.press("#ent-q", "Enter")
    first = page.locator("#ent-list li").first
    expect(first).to_contain_text("Kestrel", timeout=SLOW)
    first.click()
    row = page.locator("#wikidata-row")
    expect(row).to_contain_text("Wikidata", timeout=SLOW)

    page.click("#wikidata-fix")
    page.fill("#wikidata-input", "Q842")
    page.fill("#wikidata-note", "checked against the registry")
    page.click("#wikidata-form button[type=submit]")
    expect(page.locator("#wikidata-row")).to_contain_text("Link saved.", timeout=SLOW)
    expect(page.locator("#wikidata-row")).to_contain_text("Q842")
    expect(page.locator("#wikidata-row")).to_contain_text("set by an analyst")

    page.click("#wikidata-undo")  # and an analyst can take their own correction back
    expect(page.locator("#wikidata-row")).to_contain_text("Correction dropped.", timeout=SLOW)
    expect(page.locator("#wikidata-row")).to_contain_text("no item")
    expect(page.locator("#wikidata-undo")).to_have_count(0)


def test_a_wikidata_id_the_page_refuses_is_reported_where_it_was_typed(page: Page):
    page.click("#tab-ent")
    page.fill("#ent-q", "Kestrel")
    page.press("#ent-q", "Enter")
    page.locator("#ent-list li").first.click()
    expect(page.locator("#wikidata-row")).to_contain_text("Wikidata", timeout=SLOW)
    page.click("#wikidata-fix")
    page.fill("#wikidata-input", "842")  # not an item id
    page.click("#wikidata-form button[type=submit]")
    expect(page.locator("#wikidata-error")).to_contain_text("Q842", timeout=SLOW)
    expect(page.locator("#wikidata-row")).not_to_contain_text("Link saved.")


def _open_entity(page: Page, query: str) -> None:
    page.click("#tab-ent")
    page.fill("#ent-q", query)
    page.press("#ent-q", "Enter")
    first = page.locator("#ent-list li").first
    expect(first).to_contain_text(query.split()[0], timeout=SLOW)
    first.click()
    expect(page.locator("#dossier")).to_contain_text(query.split()[0], timeout=SLOW)


def test_an_analyst_runs_two_entities_together_and_undoes_it(page: Page):
    """Two people who share a surname are kept apart by the resolver; joining them is the analyst's call."""
    _open_entity(page, "Anton Brask")
    page.click("#merge-open")
    page.fill("#merge-q", "Anna Brask")
    page.click("#merge-form button[type=submit]")
    pick = page.locator("#merge-found button.merge-pick").first
    expect(pick).to_contain_text("Anna Brask", timeout=SLOW)
    pick.click()
    dossier = page.locator("#dossier")
    expect(dossier).to_contain_text("Anna Brask", timeout=SLOW)
    expect(dossier).to_contain_text("Also:")

    decisions = page.locator("#decision-list")
    expect(decisions).to_contain_text("is the same as", timeout=SLOW)

    # and splits them again, which is how a wrong merge is put right
    page.click("#split-open")
    page.locator("#split-form input.split-name[value='Anna Brask']").check()
    page.click("#split-form button[type=submit]")
    expect(decisions).to_contain_text("is not", timeout=SLOW)

    _undo_every_decision(page)
    _open_entity(page, "Anton Brask")
    expect(page.locator("#dossier")).not_to_contain_text("Anna Brask")


def _undo_every_decision(page: Page) -> None:
    """Leave the graph as the documents left it, so the decisions don't follow the next test."""
    undo = page.locator("#decision-list button.undo")
    for _ in range(12):
        if undo.count() == 0:
            return
        undo.first.click()
        page.wait_for_timeout(300)
    raise AssertionError("analyst decisions are still listed after twelve undos")


def _click_a_typed_relation(page: Page) -> str:
    """Click the first typed relation line the browser lets an analyst click, and return its label.

    Lines cross in a graph, so a given line can be covered at the point Playwright aims for; an analyst just
    clicks one that isn't. Each line is tried in turn, and the test fails if none can be clicked at all.
    """
    titles = _graph_titles(page, "#graph line.hit")
    typed = [i for i, t in enumerate(titles) if " mentioned with " not in t]
    assert typed, f"no typed relation line in the graph: {titles}"
    for i in typed:
        try:
            page.locator("#graph line.hit").nth(i).click(timeout=5_000)
            return titles[i]
        except playwright.Error:  # the module variable is playwright.sync_api itself
            continue
    raise AssertionError(f"none of the {len(typed)} typed relation lines could be clicked: {titles}")


def _graph_titles(page: Page, selector: str) -> list[str]:
    return page.eval_on_selector_all(selector, "els => els.map(e => e.querySelector('title').textContent)")


def test_graph_circles_open_dossiers_and_lines_show_evidence(page: Page):
    page.click("#tab-ent")
    circles = page.locator("#graph circle")
    expect(circles.first).to_be_visible(timeout=SLOW)
    expect(page.locator("#graph-title")).to_contain_text("most connected")
    # a click on a circle opens that entity and centres the graph on it
    name = _graph_titles(page, "#graph circle")[0].rsplit(" (", 1)[0]
    circles.first.click()
    expect(page.locator("#dossier")).to_contain_text(name, timeout=SLOW)
    expect(page.locator("#graph-title")).to_contain_text(f"Graph around {name}", timeout=SLOW)
    # a click on a typed relation line shows the sentences behind it
    titles = _graph_titles(page, "#graph line.hit")
    # no two lines lie on top of each other: each pair and relation is drawn once, side by side where a pair has
    # several, so every line can be clicked
    assert len(titles) == len(set(titles)), f"two lines for one relation: {titles}"
    ends = page.eval_on_selector_all(
        "#graph line.hit", "els => els.map(e => [e.getAttribute('x1'), e.getAttribute('y1'),"
                           " e.getAttribute('x2'), e.getAttribute('y2')].join(','))")
    assert len(ends) == len(set(ends)), f"two lines in the same place: {ends}"
    _click_a_typed_relation(page)
    expect(page.locator("#evidence-panel")).to_be_visible(timeout=SLOW)
    expect(page.locator("#evidence-list")).not_to_be_empty()


def test_graph_works_from_the_keyboard(page: Page):
    page.click("#tab-ent")
    circles = page.locator("#graph circle")
    expect(circles.first).to_be_visible(timeout=SLOW)
    names = [t.rsplit(" (", 1)[0] for t in _graph_titles(page, "#graph circle")]
    second = circles.nth(1)
    expect(second).to_have_attribute("role", "button")
    second.focus()
    page.keyboard.press("Enter")
    expect(page.locator("#dossier")).to_contain_text(names[1], timeout=SLOW)
    line = page.locator("#graph line.hit").first
    expect(line).to_be_visible(timeout=SLOW)
    line.focus()
    page.keyboard.press(" ")
    expect(page.locator("#evidence-panel")).to_be_visible(timeout=SLOW)
    expect(page.locator("#evidence-list")).not_to_be_empty()


def test_analysis_runs_to_review(page: Page):
    page.click("#tab-wf")
    page.fill("#wf-q", "The Kestrel Dawn went dark near the strait again. What should we do?")
    page.click("#wf-go")
    expect(page.locator("#wf-status")).to_contain_text("awaiting_review", timeout=2 * SLOW)
    expect(page.locator("#wf-lanes")).not_to_be_empty()
    expect(page.locator("#wf-review")).not_to_be_empty()
