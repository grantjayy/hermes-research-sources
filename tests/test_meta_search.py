"""Muse snapshot contracts and offline session/dispatch tests."""

import fcntl
import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from test_research_sources import plugin  # noqa: F401 — shared discovery fixture
from tools.registry import registry

THREAD = "https://muse.ai/thread/00000000-0000-4000-8000-000000000001"
PLATFORMS = ["instagram", "facebook", "threads"]
INTRO = "Search Instagram, Facebook, and Threads posts for the task below. Use your Meta post search first. Use the web only to fill gaps, and say when you did. This is a read-only research task. Do not message, post, comment, follow, like, buy, connect apps, schedule anything, or save anything to memory. Do not ask me questions. If a site needs a login, do not ask me to sign in; report what you could see without logging in. If the task is unclear, choose the most likely meaning and state it. For each relevant post, give the platform, account handle, date, a one-line summary, engagement counts if shown, and the post link. If you find few or no posts, say so."


@pytest.fixture
def muse(plugin):  # noqa: F811
    entry = registry.get_entry("reddit_search", scope=plugin.scope_key)
    return importlib.import_module(entry.handler.func.__module__ + ".meta_search")


def fixture(name):
    return json.loads(
        (Path(__file__).parent / "fixtures/muse" / f"{name}.snapshot.json").read_text()
    )


def message(txt, links=(), role="assistant"):
    return dict(role=role, txt=txt, links=list(links))


def snapshot(*msgs, stop=False, err=False, url=THREAD, vis="visible"):
    return dict(
        stop=stop,
        err=err,
        url=url,
        vis=vis,
        msgs=[message("task", role="user"), *msgs],
    )


@pytest.mark.parametrize(
    "platforms,start,end,platform_text,window",
    [
        (None, None, None, "instagram, facebook, threads", "any"),
        (["facebook"], "2026-11-01", None, "facebook", "from 2026-11-01"),
        (["threads"], None, "2026-11-18", "threads", "until 2026-11-18"),
        (
            ["threads", "instagram"],
            "2026-11-01",
            "2026-11-18",
            "threads, instagram",
            "2026-11-01 to 2026-11-18",
        ),
    ],
)
def test_render_prompt(muse, platforms, start, end, platform_text, window):
    assert muse.render_prompt("sample", platforms, start, end) == (
        f"{INTRO}\nPlatforms: {platform_text}. Date window: {window}.\nTask: sample"
    )


def dispatch(plugin, **args):  # noqa: F811
    return json.loads(registry.dispatch("meta_search", args, scope=plugin.scope_key))


def write_settings(settings):
    config_path = Path(os.environ["HERMES_HOME"]) / "config.yaml"
    config = yaml.safe_load(config_path.read_text())
    config["plugins"]["entries"] = {"hermes-research-sources": {"settings": settings}}
    config_path.write_text(yaml.safe_dump(config))


def offered(plugin):  # noqa: F811
    assert registry.current_scope_key() == plugin.scope_key
    return [d["function"]["name"] for d in registry.get_definitions({"meta_search"})]


def test_meta_search_is_offered_only_when_enabled(plugin, muse, monkeypatch):  # noqa: F811
    def forbidden(*a, **kw):
        pytest.fail("A disabled meta_search reached the session")

    monkeypatch.setattr(muse, "MuseSession", forbidden)
    for settings in ({}, {"meta_search": {}}, {"meta_search": {"enabled": "yes"}}):
        write_settings(settings)
        assert offered(plugin) == []
        result = dispatch(plugin, query="sample")
        assert result["success"] is False and "meta_search is disabled" in result["error"]
    write_settings({"meta_search": {"enabled": True}})
    assert offered(plugin) == ["meta_search"]


@pytest.mark.parametrize(
    "args,field",
    [
        ({"from_date": "20261118"}, "from_date"),
        ({"from_date": " 2026-11-18"}, "from_date"),
        ({"to_date": "2026-02-30"}, "to_date"),
        ({"to_date": None}, "to_date"),
        ({"from_date": "2026-11-18", "to_date": "2026-11-17"}, "from_date"),
        ({"platforms": ["youtube"]}, "platform"),
        ({"other": True}, "other"),
    ],
)
def test_validation_before_browser(plugin, muse, monkeypatch, args, field):  # noqa: F811
    def forbidden(*a, **kw):
        pytest.fail("Invalid input reached the session")

    monkeypatch.setattr(muse, "MuseSession", forbidden)
    write_settings({"meta_search": {"enabled": True}})
    result = dispatch(plugin, query="sample", **args)
    if "other" in args:
        # The registry can reject the closed schema before the plugin sees the request.
        assert result["error"] == "Unknown tool arguments" or field in result["error"]
        assert "success" not in result or result["success"] is False
    else:
        assert field in result["error"]
        assert result["success"] is False and result["tool"] == "meta_search"


@pytest.mark.parametrize(
    "url,unwrapped,platform",
    [
        (
            "https://l.meta.ai/?u=https%3A%2F%2Fwww.threads.com%2Fpost%2Fa&h=token",
            "https://www.threads.com/post/a",
            "threads",
        ),
        (
            "https://l.facebook.com/l.php?u=https%3A%2F%2Fm.facebook.com%2Fpost%2Fa",
            "https://m.facebook.com/post/a",
            "facebook",
        ),
        ("https://m.instagram.com/reel/a", None, "instagram"),
        ("https://www.fb.com/post/a", None, "facebook"),
        ("https://fb.watch/a", None, "facebook"),
        ("https://threads.net/a", None, "threads"),
        ("https://instagram.com.invalid/reel/a", None, "web"),
    ],
)
def test_unwrap_and_classify(muse, url, unwrapped, platform):
    target = muse.unwrap(url)
    assert target == (unwrapped or url)
    assert muse.classify(target) == platform


@pytest.mark.parametrize(
    "name,count,platform,browser,prefix",
    [
        (
            "threads_social_search",
            8,
            "threads",
            False,
            "Found 8 relevant Threads posts",
        ),
        ("facebook_page", 4, "facebook", False, "Found 4 posts"),
        (
            "instagram_browser_fallback",
            6,
            "instagram",
            True,
            "Found it, with one correction",
        ),
    ],
)
def test_extract_fixture(muse, name, count, platform, browser, prefix):
    result = muse.extract(fixture(name))
    assert result["answer"].startswith(prefix)
    assert result["browser_used"] is browser
    assert (
        len(result["citations"])
        == len({c["url"] for c in result["citations"]})
        == count
    )
    assert all(
        c["platform"] == platform and "muse.ai" not in c["url"]
        for c in result["citations"]
    )
    if browser:
        assert sum("/reel/" in c["url"] for c in result["citations"]) == 5
        assert result["citations"][-1]["url"].rstrip("/").endswith("/example_brand")


def test_extract_ignores_earlier_turns_and_cards(muse):
    post = "https://facebook.com/post/a"
    s = snapshot(
        message("Long previous answer" * 10),
        message("A second turn", role="user"),
        message("Short answer", [post, "https://example.com/x"]),
        message("Very long Facebook preview label\n\nfacebook.com", [post]),
        message(
            "Download Muse for Chrome\n\nmuse.ai",
            ["https://www.muse.ai/chrome-extension"],
        ),
    )
    assert muse.extract(s) == dict(
        answer="Short answer",
        browser_used=False,
        citations=[
            dict(url=post, platform="facebook"),
            dict(url="https://example.com/x", platform="web"),
        ],
    )


@pytest.mark.parametrize(
    "name", ["threads_social_search", "facebook_page", "instagram_browser_fallback"]
)
def test_assess_fixture(muse, name):
    s = fixture(name)
    assert muse.assess(s, 0) == "done_candidate"
    if name == "instagram_browser_fallback":
        s["msgs"][1]["txt"] = "Browser\nWorking\nOpen preview"
        assert muse.assess(s, 0) == "running"


def test_assess_login_wall(muse):
    s = fixture("facebook_login_wall")
    assert muse.assess(s, muse.last_user(s)) == "needs_input"
    s["msgs"].append(message("Choose\nApprove"))
    assert muse.assess(s, muse.last_user(s)) == "needs_approval"


def test_secure_store_link_is_not_returned(muse):
    card = fixture("facebook_login_wall")["msgs"][3]
    link = card["links"][0]
    post = "https://fb.watch/a"
    s = snapshot(
        card,
        message(
            f"Facebook needs a sign-in: {link}",
            [link, "https://meta.ai/", "https://deep.agent.meta.ai/page", post],
        ),
    )
    result = muse.extract(s)
    assert result["answer"].startswith("Facebook needs a sign-in")
    assert "agent.meta.ai" not in json.dumps(result)
    assert result["citations"] == [dict(url=post, platform="facebook")]


def test_standalone_fixture_promos_are_not_answers(muse):
    source = fixture("instagram_browser_fallback")
    user, _, promo_text, promo_card, *_ = source["msgs"]
    for promo in (promo_text, promo_card):
        s = snapshot(user, promo)
        assert muse.assess(s, 0) == "running"
        assert muse.extract(s)["answer"] == ""
        assert muse.extract(s)["citations"] == []


@pytest.mark.parametrize(
    "s,state",
    [
        (snapshot(err=True), "error"),
        (snapshot(url="https://muse.ai/access/verification"), "login_required"),
        (snapshot(message("Click a choice\nAllow once\nDeny")), "needs_approval"),
        (snapshot(message("an answer"), stop=True), "running"),
        (snapshot(), "running"),
        (
            snapshot(
                message("Browser\nClosing the sign-up prompt", []), message("answer")
            ),
            "running",
        ),
        (snapshot(message("Browser\nCancelled"), message("answer")), "done_candidate"),
        (
            snapshot(
                message(
                    "Download Muse for Chrome\n\nmuse.ai",
                    ["https://muse.ai/chrome-extension"],
                )
            ),
            "running",
        ),
        (snapshot(message("Approve is a word, not a control")), "done_candidate"),
    ],
)
def test_assess_synthetic(muse, s, state):
    assert muse.assess(s, 0) == state


class FakeClock:
    now = 0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds


class FakePage:
    def __init__(self, snapshots, composer="ready", before_send=None):
        self.snapshots = snapshots
        self.composer_state = composer
        self.before_send = before_send or dict(
            snapshot(url="https://muse.ai/thread/new"), msgs=[]
        )
        self.prompts = []
        self.closed = 0
        self.reads = 0
        self.events = []

    def restore(self, deadline):
        self.events.append("restore")

    def composer(self, deadline):
        return self.composer_state

    def send(self, prompt, deadline):
        self.prompts.append(prompt)
        self.events.append("send")

    def snapshot(self, deadline):
        if not self.prompts:
            return self.before_send
        current = self.snapshots[min(self.reads, len(self.snapshots) - 1)]
        self.reads += 1
        return current

    def close(self):
        self.closed += 1


@pytest.mark.parametrize("platform", ["Facebook", "Threads", "Example Social"])
def test_text_only_promo_cannot_complete_query(muse, monkeypatch, tmp_path, platform):
    promo = fixture("instagram_browser_fallback")["msgs"][2]["txt"]
    page = FakePage([snapshot(message(promo.replace("Instagram", platform)))])
    clock = FakeClock()
    monkeypatch.setattr(muse, "time", clock)
    session = muse.MuseSession(
        {"user_data_dir": str(tmp_path / "profile"), "timeout_seconds": 20}
    )
    monkeypatch.setattr(session, "open_page", lambda deadline: page)

    result = session.run("sample", PLATFORMS, None, None)

    assert result.get("error_type") == "muse_timeout"
    assert "answer" not in result
    assert clock.now == 20


def run_fake_session(muse, monkeypatch, tmp_path, page, *, timeout_seconds=360):
    clock = FakeClock()
    monkeypatch.setattr(muse, "time", clock)
    session = muse.MuseSession(
        {"user_data_dir": str(tmp_path / "profile"), "timeout_seconds": timeout_seconds}
    )
    monkeypatch.setattr(session, "open_page", lambda deadline: page)
    result = session.run("sample", PLATFORMS, None, None)
    assert page.closed == 1
    with (tmp_path / "profile.lock").open("a") as probe:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return result, clock.now


def test_session_login_wall(muse, monkeypatch, tmp_path):
    s = fixture("facebook_login_wall")
    page = FakePage([dict(s, vis="visible")])
    result, elapsed = run_fake_session(muse, monkeypatch, tmp_path, page)
    assert result["error_type"] == "muse_needs_input"
    assert result["error"] == "Muse asked for a sign-in or other input; nothing was provided"
    assert result["thread_url"] == s["url"]
    assert result["answer"].startswith("Facebook needs a sign-in")
    assert "agent.meta.ai" not in json.dumps(result)
    assert elapsed == 0


def test_hidden_polls_reset_stability_and_restore_once(muse, monkeypatch, tmp_path):
    answer = message("done")
    visible = snapshot(answer)
    hidden = snapshot(answer, vis="hidden")
    page = FakePage(
        [visible, hidden, hidden, visible],
        before_send=dict(hidden, msgs=[], url="https://muse.ai/thread/new"),
    )
    result, elapsed = run_fake_session(muse, monkeypatch, tmp_path, page)
    assert result["success"] and result["answer"] == "done"
    assert page.events == ["restore", "send", "restore", "restore"]
    assert elapsed == 22  # First visible after hidden at 6s, then 16s at 2s intervals.


def test_hidden_delivery_can_restore_past_delivery_deadline(muse, monkeypatch, tmp_path):
    answer = message("done")
    hidden = snapshot(answer, vis="hidden")
    undelivered = dict(hidden, vis="visible", msgs=[], url="https://muse.ai/thread/new")

    class SlowRestorePage(FakePage):
        def restore(self, deadline):
            super().restore(deadline)
            muse.pause(deadline, 3)
            muse.remaining(deadline)

    # Nine polls without a receipt, then a hidden receipt at 18s.
    page = SlowRestorePage([undelivered] * 9 + [hidden, snapshot(answer)])
    result, elapsed = run_fake_session(muse, monkeypatch, tmp_path, page)

    assert result["success"] and result["answer"] == "done"
    assert result["thread_url"] == hidden["url"]
    assert page.events == ["send", "restore"]
    assert elapsed == 39  # Restore ends at 21s; visibility at 23s starts stability.


@pytest.mark.parametrize("missing", ["user", "thread"])
def test_delivery_timeout_does_not_resend(muse, monkeypatch, tmp_path, missing):
    s = snapshot(message("not delivered"))
    if missing == "user":
        s["msgs"] = []
    else:
        s["url"] = "https://muse.ai/thread/new"
    page = FakePage([s])
    result, elapsed = run_fake_session(muse, monkeypatch, tmp_path, page)
    assert result["error_type"] == "muse_send_failed"
    assert result["error"] == "The prompt did not reach Muse"
    assert elapsed == 20 and len(page.prompts) == 1


def test_overall_deadline_during_delivery_reports_timeout(muse, monkeypatch, tmp_path):
    undelivered = dict(snapshot(url="https://muse.ai/thread/new"), msgs=[])
    page = FakePage([undelivered])
    result, elapsed = run_fake_session(muse, monkeypatch, tmp_path, page, timeout_seconds=12)

    assert result["error_type"] == "muse_timeout"
    assert elapsed == 12 and len(page.prompts) == 1


def test_ensure_browser_launch_and_startup_deadline(muse, monkeypatch, tmp_path):
    profile = tmp_path / "profile"
    chrome_app = "/Applications/Test Chrome.app"
    session = muse.MuseSession(
        {
            "cdp_url": "http://127.0.0.1:9333",
            "chrome_app": chrome_app,
            "user_data_dir": str(profile),
        }
    )
    launches = []
    monkeypatch.setattr(muse.subprocess, "run", lambda argv, **kw: launches.append(argv))
    monkeypatch.setattr(muse.sys, "platform", "darwin")
    expected = [
        "open",
        "-na",
        chrome_app,
        "--args",
        "--remote-debugging-port=9333",
        f"--user-data-dir={profile.resolve()}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-background-timer-throttling",
    ]

    clock = FakeClock()
    monkeypatch.setattr(muse, "time", clock)
    monkeypatch.setattr(session, "ready", lambda deadline: clock.now >= 2)
    session.ensure_browser(deadline=60)
    assert launches == [expected]
    assert clock.now == 2

    clock = FakeClock()
    monkeypatch.setattr(muse, "time", clock)
    monkeypatch.setattr(session, "ready", lambda deadline: False)
    with pytest.raises(muse.MuseFailure, match="^muse_browser_unavailable$"):
        session.ensure_browser(deadline=60)
    assert launches == [expected, expected]
    assert clock.now == 30


def test_ensure_browser_never_launches_off_macos(muse, monkeypatch, tmp_path):
    session = muse.MuseSession({"user_data_dir": str(tmp_path / "profile")})
    launches = []
    monkeypatch.setattr(muse.subprocess, "run", lambda argv, **kw: launches.append(argv))
    monkeypatch.setattr(muse.sys, "platform", "linux")
    monkeypatch.setattr(session, "ready", lambda deadline: True)
    session.ensure_browser(deadline=60)
    monkeypatch.setattr(session, "ready", lambda deadline: False)
    with pytest.raises(muse.MuseFailure, match="^muse_browser_unavailable$"):
        session.ensure_browser(deadline=60)
    assert launches == []


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("success", None),
        ("answer_with_extension_link", None),
        ("degraded", None),
        ("stability_reset", None),
        ("timeout", "muse_timeout"),
        ("approval", "muse_needs_approval"),
        ("error", "muse_error"),
        ("logged_out", "muse_login_required"),
        ("missing", "muse_ui_changed"),
        ("busy", "muse_busy"),
        ("unavailable", "muse_browser_unavailable"),
    ],
)
def test_session(muse, tmp_path, monkeypatch, scenario, expected):
    valid = snapshot(message("this is an answer", ["https://threads.com/post/x"]))
    facebook_post = "https://facebook.com/post/a"
    answer = "I found a relevant Facebook post. Muse for Chrome is also available."
    scripts = {
        "answer_with_extension_link": [
            snapshot(
                message(answer, [facebook_post, "https://muse.ai/chrome-extension"])
            )
        ],
        "timeout": [snapshot(message("partial"), stop=True)],
        "approval": [snapshot(message("Please confirm\nApprove"))],
        "error": [snapshot(err=True)],
        "stability_reset": [valid, snapshot(message("a changed answer")), valid],
        "degraded": [snapshot(message("Only web", ["https://example.com/x"]))],
    }
    page = FakePage(
        scripts.get(scenario, [valid]),
        {
            "logged_out": "login_required",
            "missing": "missing",
        }.get(scenario, "ready"),
    )
    monkeypatch.setattr(muse, "time", FakeClock())
    session = muse.MuseSession(
        {
            "user_data_dir": str(tmp_path / "profile"),
            "timeout_seconds": 22 if scenario in {"missing", "stability_reset"} else 20,
        }
    )
    lock_path = tmp_path / "profile.lock"
    opened = []

    def open_page(deadline):
        opened.append(deadline)
        with lock_path.open("a") as probe:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if scenario == "unavailable":
            raise muse.MuseFailure("muse_browser_unavailable")
        return page

    monkeypatch.setattr(session, "open_page", open_page)
    with lock_path.open("a") as lock:
        if scenario == "busy":
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = session.run("sample", PLATFORMS, None, None)
        if scenario == "busy":
            assert not opened and muse.time.now == 20
            with lock_path.open("a") as probe:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock, fcntl.LOCK_UN)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert page.closed == int(scenario not in {"busy", "unavailable"})
    assert len(page.prompts) == int(
        scenario not in {"busy", "unavailable", "logged_out", "missing"}
    )
    assert result["success"] is (expected is None)
    assert result.get("error_type") == expected
    if scenario == "timeout":
        assert result["answer"] == "partial" and result["thread_url"] == THREAD
    if result["success"]:
        assert result["elapsed_seconds"] == (
            20 if scenario == "stability_reset" else 16
        )
        assert result["degraded"] is (scenario == "degraded")
        assert bool(result["degraded_reason"]) is result["degraded"]
    if scenario == "answer_with_extension_link":
        assert result["answer"] == answer
        assert result["citations"] == [dict(url=facebook_post, platform="facebook")]


def test_dispatch(plugin, muse, monkeypatch, tmp_path):  # noqa: F811
    page = FakePage([snapshot(message("Result", ["https://fb.watch/x"]))])
    monkeypatch.setattr(muse, "time", FakeClock())
    monkeypatch.setattr(muse.MuseSession, "open_page", lambda self, deadline: page)
    entry = registry.get_entry("meta_search", scope=plugin.scope_key)
    assert entry is not None
    settings: dict = {"meta_search": {"enabled": True, "user_data_dir": str(tmp_path / "profile")}}
    config_path = Path(os.environ["HERMES_HOME"]) / "config.yaml"
    config = yaml.safe_load(config_path.read_text())
    config["plugins"]["entries"] = {"hermes-research-sources": {"settings": settings}}
    config_path.write_text(yaml.safe_dump(config))
    schema = entry.schema["parameters"]
    assert schema["required"] == ["query"] and schema["additionalProperties"] is False
    assert schema["properties"]["platforms"]["items"]["enum"] == PLATFORMS
    assert dispatch(
        plugin, query="sample", from_date="2026-11-18", to_date="2026-11-18"
    ) == {
        "success": True,
        "provider": "muse",
        "tool": "meta_search",
        "query": "sample",
        "platforms": PLATFORMS,
        "answer": "Result",
        "citations": [{"url": "https://fb.watch/x", "platform": "facebook"}],
        "browser_used": False,
        "thread_url": THREAD,
        "elapsed_seconds": 16,
        "degraded": False,
        "degraded_reason": None,
    }
    settings["enabled"] = False
    config_path.write_text(yaml.safe_dump(config))
    plugin.discover_and_load(force=True)
    result = dispatch(plugin, query="sample")
    assert result["success"] is False and "disabled" in result["error"]
    assert page.closed == 1 and len(page.prompts) == 1


def test_timeout_config_rejected(muse):
    with pytest.raises(muse.Invalid, match="timeout_seconds"):
        muse.MuseSession({"timeout_seconds": 401})


@pytest.mark.parametrize("fail_page", [False, True])
def test_own_window_restores_and_closes_target(muse, monkeypatch, tmp_path, caplog, fail_page):
    monkeypatch.setattr(muse, "time", FakeClock())
    session = muse.MuseSession({"user_data_dir": str(tmp_path / "profile")})
    events = []
    browser_url = "ws://test.invalid/browser/token-private"
    page_url = "ws://test.invalid/page/token-private"
    replies = {
        "Target.createTarget": {"targetId": "test-tab"},
        "Browser.getWindowForTarget": {"windowId": 7},
        "Browser.setWindowBounds": {},
        "Page.bringToFront": {},
    }

    class Socket:
        def __init__(self, name):
            self.name = name

        def send(self, payload):
            self.request = json.loads(payload)
            events.append((self.name, self.request["method"], self.request["params"]))

        def recv(self, timeout):
            return json.dumps(dict(id=self.request["id"], result=replies[self.request["method"]]))

        def close(self):
            events.append((self.name, "close"))

    def http(method, path, timeout):
        events.append((method, path))
        data = {
            "/json/version": {"webSocketDebuggerUrl": browser_url},
            "/json/list": [{"id": "test-tab", "webSocketDebuggerUrl": page_url}],
            "/json/close/test-tab": None,
        }[path]
        return SimpleNamespace(json=lambda: data)

    def connect(url, **kw):
        if url == browser_url:
            return Socket("browser")
        assert url == page_url
        if fail_page:
            raise OSError("token-private")
        return Socket("page")

    monkeypatch.setattr(session, "http", http)
    monkeypatch.setattr("websockets.sync.client.connect", connect)
    if fail_page:
        result = session.run("sample", PLATFORMS, None, None)
        assert result["error_type"] == "muse_browser_unavailable"
        assert "token-private" not in json.dumps(result) + caplog.text
    else:
        page = session.open_page(60)
        try:
            page.restore(60)
        finally:
            page.close()

    create = ("browser", "Target.createTarget", {"url": muse.NEW_THREAD, "newWindow": True})
    close = ("GET", "/json/close/test-tab")
    assert events.count(create) == 1
    assert events.count(close) == 1
    assert events.count(("browser", "close")) == 1
    assert events.index(create) < events.index(("GET", "/json/list")) < events.index(close)
    if not fail_page:
        assert events[events.index(("GET", "/json/list")) + 1 : events.index(close)] == [
            ("browser", "Browser.getWindowForTarget", {"targetId": "test-tab"}),
            (
                "browser", "Browser.setWindowBounds",
                {"windowId": 7, "bounds": {"windowState": "normal"}},
            ),
            ("page", "Page.bringToFront", {}),
        ]
        assert events.count(("page", "close")) == 1
