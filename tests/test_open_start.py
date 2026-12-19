"""A profile opens its start page the way a person gets there: Reddit's front page first, then the start page from inside Reddit (real
Referer, same-origin). A cold deep link to /login with no referrer and no cookies is what Reddit blocks ("blocked by network security")."""
import pytest

from pigeon.reddit_only import FRONT_PAGE, open_start
from tests.test_pigeon import browser, mock_reddit, needs_browser  # noqa: F401


@pytest.fixture
def page(browser):
    p = browser.new_page()
    p.reqs = []
    p.on("request", lambda r: p.reqs.append(r) if r.is_navigation_request() else None)
    p.route("https://www.reddit.com/**", lambda r: mock_reddit(r, None))
    yield p
    p.close()


@needs_browser
def test_login_is_reached_from_the_front_page_with_a_real_referrer(page):
    page.goto(FRONT_PAGE)  # the state after the search has led to Reddit (enter_reddit is tested in test_reddit_extension)
    page.reqs.clear()
    open_start(page, "https://www.reddit.com/login", settle=(0.1, 0.2))
    navs = [(r.url, r.all_headers().get("referer"), r.all_headers().get("sec-fetch-site")) for r in page.reqs if r.url.startswith("https://www.reddit.com/")]
    login = next(r for r in navs if "/login" in r[0])
    assert login[1] == FRONT_PAGE and login[2] == "same-origin", login  # from inside Reddit, not a cold deep link
    assert page.url.startswith("https://www.reddit.com/login")


@needs_browser
def test_the_front_page_as_start_page_is_opened_once(page):
    page.goto(FRONT_PAGE)
    page.reqs.clear()
    open_start(page, "https://www.reddit.com/", settle=(0.1, 0.2))
    assert [r.url for r in page.reqs if r.url.startswith("https://www.reddit.com/")] == []  # already there: no second visit


def test_the_pause_on_the_front_page_is_a_persons_not_zero():
    class P:
        def __init__(self): self.calls = []
        def goto(self, u, **k): self.calls.append(("goto", u))
        def expect_navigation(self, **k):
            import contextlib
            return contextlib.nullcontext()
        def evaluate(self, js, args): return "#pigeon-start"
        def click(self, sel, **k): self.calls.append(("click", sel))
    p, slept = P(), []
    p.url = "https://www.reddit.com/"  # already on Reddit (reached by a search): no search again, straight to the start page
    open_start(p, "https://www.reddit.com/register", sleep=slept.append)
    assert p.calls == [("click", "#pigeon-start")] and 2.5 <= slept[0] <= 5.0
