"""Sign-in in a real browser against a real Keycloak: the page's Authorization Code + PKCE flow through Keycloak's
own login form, roles and clearance on the page, an upload and a cited answer as a signed-in analyst, a viewer
refused an upload, and sign-out ending the session and revoking the token.

Run against an API started with IBN_SINA_AUTH=oidc and the development realm (deploy/keycloak; CI's `keycloak`
job starts both):

    IBN_SINA_E2E_OIDC_URL=http://localhost:8000 pytest e2e/test_signin.py -q

The users and passwords are the development realm's fictional accounts.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect  # noqa: E402

URL = os.environ.get("IBN_SINA_E2E_OIDC_URL", "")
SAMPLES = Path(__file__).resolve().parent.parent / "samples"
ARTIFACTS = Path(os.environ.get("IBN_SINA_E2E_ARTIFACTS", "e2e-artifacts"))
pytestmark = pytest.mark.skipif(not URL, reason="set IBN_SINA_E2E_OIDC_URL to an Ibn Sina with OIDC sign-in")
SLOW = 60_000
DEV_USERS = {"ana": "ana-dev-password", "vic": "vic-dev-password"}  # deploy/keycloak/ibn-sina-realm.json


@pytest.fixture
def page(browser, request):
    context = browser.new_context(viewport={"width": 1400, "height": 900})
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


def sign_in(page: Page, user: str) -> None:
    expect(page.locator("#who")).to_contain_text("Sign in to use Ibn Sina", timeout=SLOW)
    page.click("#oidc-signin")
    page.wait_for_selector("#kc-form-login", timeout=SLOW)  # Keycloak's own login page
    assert "/realms/ibn-sina/" in page.url
    page.fill("#username", user)
    page.fill("#password", DEV_USERS[user])
    page.click("#kc-login")
    page.wait_for_url(re.compile(re.escape(URL.rstrip("/")) + r"/?$"), timeout=SLOW)
    expect(page.locator("#who")).to_contain_text(user, timeout=SLOW)


def test_analyst_signs_in_works_and_signs_out(page: Page):
    sign_in(page, "ana")
    expect(page.locator("#who")).to_contain_text("analyst")
    expect(page.locator("#who")).to_contain_text("cleared SECRET")
    assert "code=" not in page.url  # the single-use code is kept out of the address bar
    token = page.evaluate("sessionStorage.getItem('ibn-sina-token')")
    assert token

    page.set_input_files("#file", str(SAMPLES / "msma-port-access-procedures.pdf"))
    expect(page.locator("#upload-status")).to_contain_text("indexed", timeout=SLOW)
    page.fill("#q", "How many visitors can one escort accompany?")
    page.click("#send")
    answer = page.locator("#log .msg.assistant").last
    expect(answer).to_contain_text("4 visitors", timeout=SLOW)
    expect(answer.locator("button.cite").first).to_be_visible()

    page.click("#signout")
    page.wait_for_url(re.compile(re.escape(URL.rstrip("/")) + r"/?$"), timeout=SLOW)
    expect(page.locator("#oidc-signin")).to_be_visible(timeout=SLOW)
    expect(page.locator("#who")).to_contain_text("Sign in to use Ibn Sina")
    assert page.evaluate("sessionStorage.getItem('ibn-sina-token')") is None
    documents = "async (t) => (await fetch('/api/documents', {headers: {Authorization: 'Bearer ' + t}})).status"
    assert page.evaluate(documents, token) == 401  # signing out revoked the token, though it hasn't expired

    # Keycloak's session ended too: signing in again asks for the password
    page.click("#oidc-signin")
    page.wait_for_selector("#kc-form-login", timeout=SLOW)


def test_viewer_may_read_but_not_upload(page: Page):
    sign_in(page, "vic")
    expect(page.locator("#who")).to_contain_text("viewer")
    expect(page.locator("#who")).to_contain_text("cleared UNCLASSIFIED")
    page.set_input_files("#file", str(SAMPLES / "msma-vessel-reporting-policy.md"))
    expect(page.locator("#upload-status")).to_contain_text("Upload failed", timeout=SLOW)


def test_page_says_when_its_sign_in_has_ended(page: Page):
    """The page's token stops working while the page is open (signed out in another tab, revoked by an admin):
    the next request tells the analyst to sign in again instead of carrying on as anonymous."""
    sign_in(page, "ana")
    revoked = page.evaluate("""async () => (await fetch('/api/auth/logout', {method: 'POST',
        headers: {Authorization: 'Bearer ' + sessionStorage.getItem('ibn-sina-token')}})).json()""")
    assert revoked == {"revoked": True}
    page.fill("#q", "How many visitors can one escort accompany?")
    page.click("#send")
    expect(page.locator("#who")).to_contain_text("Your sign-in has ended", timeout=SLOW)
    expect(page.locator("#oidc-signin")).to_be_visible()
    expect(page.locator("#signout")).to_be_hidden()
    assert page.evaluate("sessionStorage.getItem('ibn-sina-token')") is None
