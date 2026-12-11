"""Read the results of a fresh Muse side chat through a dedicated Chrome profile."""

from __future__ import annotations

import fcntl
import json
import re
import subprocess
import sys
import time
from contextlib import suppress
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import requests

from .sources import Invalid, choice

PLATFORMS = ("instagram", "facebook", "threads")
HOST_PLATFORMS = {
    "instagram.com": "instagram",
    "facebook.com": "facebook",
    "fb.com": "facebook",
    "fb.watch": "facebook",
    "threads.com": "threads",
    "threads.net": "threads",
}
PROMPT = """Search Instagram, Facebook, and Threads posts for the task below. Use your Meta post search first. Use the web only to fill gaps, and say when you did. This is a read-only research task. Do not message, post, comment, follow, like, buy, connect apps, schedule anything, or save anything to memory. Do not ask me questions. If a site needs a login, do not ask me to sign in; report what you could see without logging in. If the task is unclear, choose the most likely meaning and state it. For each relevant post, give the platform, account handle, date, a one-line summary, engagement counts if shown, and the post link. If you find few or no posts, say so.
Platforms: {platforms}. Date window: {window}.
Task: {query}"""
NEW_THREAD = "https://muse.ai/thread/new"
SNAPSHOT = """(()=>{const a=[...document.querySelectorAll('[data-message-item]')]; return {
 stop:!!document.querySelector('[data-testid=hatch-composer-stop-button]'),
 err:!!document.querySelector('[data-testid=assistant-response-error-notice]'),
 url:location.href,
 vis:document.visibilityState,
 msgs:a.map(m=>({role:m.getAttribute('data-message-role'),txt:m.innerText,links:[...m.querySelectorAll('a[href]')].map(x=>x.href)}))}})()"""
COMPOSER = """(()=>{
    if (location.pathname.startsWith('/access') ||
        document.querySelector('input[aria-label="Mobile number or email"]')) return 'login_required';
    if (location.origin !== 'https://muse.ai') return 'missing';
    const composer = document.querySelector('[data-hatch-composer-root] textarea') ||
        document.querySelector('[data-lexical-editor="true"]');
    if (!composer || !composer.getClientRects().length) return 'missing';
    composer.focus();
    return document.activeElement === composer ? 'ready' : 'missing';
})()"""


def render_prompt(query, platforms=None, from_date=None, to_date=None):
    if from_date and to_date:
        window = f"{from_date} to {to_date}"
    elif from_date:
        window = f"from {from_date}"
    elif to_date:
        window = f"until {to_date}"
    else:
        window = "any"
    return PROMPT.format(
        query=query, platforms=", ".join(platforms or PLATFORMS), window=window
    )


def checked_date(args, key):
    if key not in args:
        return None
    value = args[key]
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise Invalid(f"{key} must be a valid YYYY-MM-DD date")


def unwrap(url):
    parsed = urlsplit(url)
    if parsed.hostname == "l.meta.ai" or (
        parsed.hostname == "l.facebook.com" and parsed.path == "/l.php"
    ):
        return parse_qs(parsed.query).get("u", [url])[0]
    return url


def classify(url):
    host = (urlsplit(url).hostname or "").removeprefix("www.").removeprefix("m.")
    return HOST_PLATFORMS.get(host, "web")


def internal_host(host):
    host = host.rstrip(".")
    return host in {"muse.ai", "meta.ai"} or host.endswith((".muse.ai", ".meta.ai"))


def assistants(snapshot, user_index):
    return [m for m in snapshot["msgs"][user_index + 1 :] if m["role"] == "assistant"]


def last_user(snapshot):
    return next(
        (
            i
            for i in reversed(range(len(snapshot["msgs"])))
            if snapshot["msgs"][i]["role"] == "user"
        ),
        None,
    )


def lines(msg):
    return [line.strip() for line in msg["txt"].splitlines() if line.strip()]


def browser_card(msg):
    return lines(msg)[:1] == ["Browser"]


def secure_store_card(msg):
    return lines(msg)[:1] == ["Secure Store"]


def promo(msg):
    parts = lines(msg)
    links = msg["links"]
    # Match standalone UI messages, not answers that happen to mention the extension.
    if not links:
        return bool(
            re.fullmatch(
                r"While that .+? check runs, grabbing Muse for Chrome can make future "
                r"browser checks like this more reliable, since I can use your Chrome "
                r"browser directly\.",
                " ".join(parts),
            )
        )
    return (
        parts in (["Download Muse for Chrome"], ["Download Muse for Chrome", "muse.ai"])
        and len(links) == 1
        and bool(
            re.fullmatch(
                r"https://(?:www\.)?muse\.ai/chrome-extension(?:[?#].*)?", links[0]
            )
        )
    )


def link_card(msg):
    parts = lines(msg)
    if len(msg["links"]) != 1 or not 2 <= len(parts) <= 3:
        return False
    return bool(re.fullmatch(r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}", parts[-1]))


def assess(snapshot, user_index):
    if snapshot["err"]:
        return "error"
    if urlsplit(snapshot["url"]).path.startswith("/access"):
        return "login_required"
    messages = assistants(snapshot, user_index) if user_index is not None else []
    if any({"Approve", "Allow once", "Deny"}.intersection(lines(m)) for m in messages):
        return "needs_approval"
    if any(map(secure_store_card, messages)):
        return "needs_input"
    if snapshot["stop"] or not any(
        lines(m) and not browser_card(m) and not promo(m) for m in messages
    ):
        return "running"
    if any(
        browser_card(m)
        and not any(
            re.match(r"^(Completed|Failed|Stopped|Cancelled)\b", line)
            for line in lines(m)[1:2]
        )
        for m in messages
    ):
        return "running"
    return "done_candidate"


def extract(snapshot):
    user_index = last_user(snapshot)
    messages = assistants(snapshot, user_index) if user_index is not None else []
    answer = max(
        (
            m["txt"].strip()
            for m in messages
            if not (browser_card(m) or link_card(m) or promo(m) or secure_store_card(m))
        ),
        key=len,
        default="",
    )
    # A credential-capture URL can also appear as text rather than only a card href.
    answer = re.sub(
        r"(?:https?:)?//(?:[a-z0-9-]+\.)*meta\.ai\.?/connect/browser-credentials[^\s<>]*",
        "[Secure Store link omitted]",
        answer,
        flags=re.IGNORECASE,
    )
    citations, seen = [], set()
    for msg in messages:
        for href in msg["links"]:
            try:
                url = unwrap(href)
                parsed = urlsplit(url)
            except ValueError:
                continue
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or internal_host(parsed.hostname)
                or url in seen
            ):
                continue
            seen.add(url)
            citations.append(dict(url=url, platform=classify(url)))
    return dict(
        answer=answer,
        citations=citations,
        browser_used=any(map(browser_card, messages)),
    )


def thread_url(snapshot):
    if snapshot:
        parsed = urlsplit(snapshot["url"])
        if (
            parsed.scheme == "https"
            and parsed.netloc == "muse.ai"
            and re.fullmatch(
                r"/thread/[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
                parsed.path,
            )
        ):
            return "https://muse.ai" + parsed.path
    return None


ERRORS = {
    "muse_busy": "Another Muse query holds the profile lock",
    "muse_browser_unavailable": "The dedicated Muse Chrome browser is unavailable",
    "muse_login_required": "Sign in to Muse in the dedicated Chrome profile",
    "muse_ui_changed": "The Muse composer was not found",
    "muse_error": "Muse could not complete the query",
    "muse_send_failed": "The prompt did not reach Muse",
    "muse_needs_input": "Muse asked for a sign-in or other input; nothing was provided",
    "muse_needs_approval": "Muse asked for approval; no action was approved",
    "muse_timeout": "Muse ran out of time",
}


class MuseFailure(Exception):
    pass


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def pause(deadline, interval):
    delay = min(interval, deadline - time.monotonic())
    if delay > 0:
        time.sleep(delay)


class CDPConnection:
    def __init__(self, socket):
        self.socket = socket
        self.request_id = 0

    def command(self, method, deadline, **params):
        remaining(deadline)
        self.request_id += 1
        self.socket.send(
            json.dumps(dict(id=self.request_id, method=method, params=params))
        )
        while True:
            payload = json.loads(self.socket.recv(timeout=remaining(deadline)))
            if payload.get("id") == self.request_id:
                if "error" in payload:
                    raise MuseFailure("muse_error")
                return payload["result"]

    def close(self):
        with suppress(Exception):
            self.socket.close()


class CDPPage(CDPConnection):
    def __init__(self, socket, browser, tab_id, close_tab):
        super().__init__(socket)
        self.browser = browser
        self.tab_id = tab_id
        self.close_tab = close_tab

    def restore(self, deadline):
        window = self.browser.command(
            "Browser.getWindowForTarget", deadline, targetId=self.tab_id
        )
        self.browser.command(
            "Browser.setWindowBounds",
            deadline,
            windowId=window["windowId"],
            bounds={"windowState": "normal"},
        )
        self.command("Page.bringToFront", deadline)

    def evaluate(self, script, deadline):
        result = self.command(
            "Runtime.evaluate", deadline, expression=script, returnByValue=True
        )
        if "exceptionDetails" in result:
            raise MuseFailure("muse_error")
        return result["result"]["value"]

    def composer(self, deadline):
        return self.evaluate(COMPOSER, deadline)

    def send(self, prompt, deadline):
        self.command("Input.insertText", deadline, text=prompt)
        for kind in ("keyDown", "keyUp"):
            self.command(
                "Input.dispatchKeyEvent",
                deadline,
                type=kind,
                key="Enter",
                code="Enter",
                windowsVirtualKeyCode=13,
            )

    def snapshot(self, deadline):
        return self.evaluate(SNAPSHOT, deadline)

    def close(self):
        try:
            self.close_tab(self.tab_id)
        finally:
            super().close()
            self.browser.close()


class MuseSession:
    def __init__(self, config):
        if not isinstance(config, dict):
            raise Invalid("meta_search settings must be an object")
        self.timeout = config.get("timeout_seconds", 360)
        if type(self.timeout) not in (int, float) or not 0 < self.timeout <= 400:
            raise Invalid(
                "meta_search.timeout_seconds must be positive and at most 400"
            )
        self.cdp_url = self.setting(config, "cdp_url", "http://127.0.0.1:9223").rstrip(
            "/"
        )
        try:
            parsed = urlsplit(self.cdp_url)
            self.port = parsed.port
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError
            if self.port is None:
                self.port = 443 if parsed.scheme == "https" else 80
        except ValueError:
            raise Invalid("Invalid meta_search.cdp_url") from None
        self.user_data_dir = (
            Path(self.setting(config, "user_data_dir", "~/.hermes/chrome-muse"))
            .expanduser()
            .resolve()
        )
        self.chrome_app = self.setting(
            config, "chrome_app", "/Applications/Google Chrome.app"
        )

    @staticmethod
    def setting(config, key, default):
        value = config.get(key, default)
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise Invalid(f"Invalid meta_search.{key}")
        return value

    def http(self, method, path, timeout):
        with requests.Session() as client:
            client.trust_env = False
            response = client.request(
                method, self.cdp_url + path, timeout=timeout, allow_redirects=False
            )
            if not 200 <= response.status_code < 300:
                raise MuseFailure("muse_browser_unavailable")
            return response

    def ready(self, deadline):
        try:
            self.http("GET", "/json/version", min(2, remaining(deadline)))
            return True
        except (requests.RequestException, MuseFailure, TimeoutError):
            return False

    def ensure_browser(self, deadline):
        if self.ready(deadline):
            return
        if sys.platform != "darwin":
            # Only macOS can launch the Muse Chrome; other hosts reach it through cdp_url.
            raise MuseFailure("muse_browser_unavailable")
        startup = min(deadline, time.monotonic() + 30)
        subprocess.run(
            [
                "open",
                "-na",
                self.chrome_app,
                "--args",
                f"--remote-debugging-port={self.port}",
                f"--user-data-dir={self.user_data_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--disable-background-timer-throttling",
            ],
            check=True,
            timeout=remaining(startup),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        while time.monotonic() < startup:
            if self.ready(startup):
                return
            pause(startup, 1)
        raise MuseFailure("muse_browser_unavailable")

    def close_tab(self, tab_id):
        with suppress(Exception):
            self.http("GET", "/json/close/" + quote(tab_id, safe=""), 2)

    def open_page(self, deadline):
        from websockets.sync.client import connect

        def open_socket(url):
            return connect(
                url,
                proxy=None,
                open_timeout=min(5, remaining(deadline)),
                close_timeout=2,
                compression=None,
                logger=_cdp_logger(),
            )

        browser = tab_id = page = None
        try:
            self.ensure_browser(deadline)
            version = self.http("GET", "/json/version", min(5, remaining(deadline))).json()
            browser = CDPConnection(open_socket(version["webSocketDebuggerUrl"]))
            target = browser.command(
                "Target.createTarget",
                min(deadline, time.monotonic() + 5),
                url=NEW_THREAD,
                newWindow=True,
            )
            tab_id = target["targetId"]
            tabs = self.http("GET", "/json/list", min(5, remaining(deadline))).json()
            tab = next(tab for tab in tabs if tab["id"] == tab_id)
            page = CDPPage(open_socket(tab["webSocketDebuggerUrl"]), browser, tab_id, self.close_tab)
            return page
        except Exception:
            raise MuseFailure("muse_browser_unavailable") from None
        finally:
            if page is None:
                if tab_id:
                    self.close_tab(tab_id)
                if browser is not None:
                    browser.close()

    def run(self, query, platforms, from_date, to_date):
        start = time.monotonic()
        deadline = start + self.timeout
        page = latest = None
        lock_path = self.user_data_dir.with_name(self.user_data_dir.name + ".lock")
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock = lock_path.open("a")
        except OSError:
            return self.failure("muse_browser_unavailable", None)
        with lock:
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    pause(deadline, 0.25)
                except OSError:
                    return self.failure("muse_browser_unavailable", None)
            else:
                return self.failure("muse_busy", None)
            try:
                page = self.open_page(deadline)
                composer_deadline = min(deadline, time.monotonic() + 20)
                composer = "missing"
                while time.monotonic() < composer_deadline:
                    try:
                        composer = page.composer(composer_deadline)
                    except TimeoutError:
                        break
                    if composer == "login_required":
                        raise MuseFailure("muse_login_required")
                    if composer == "ready":
                        break
                    pause(composer_deadline, 0.5)
                if time.monotonic() >= deadline:
                    raise TimeoutError
                if time.monotonic() >= composer_deadline or composer != "ready":
                    raise MuseFailure("muse_ui_changed")
                if page.snapshot(deadline).get("vis") != "visible":
                    page.restore(deadline)
                page.send(render_prompt(query, platforms, from_date, to_date), deadline)
                delivery_deadline = min(deadline, time.monotonic() + 20)
                delivered = False
                stable_since = previous = None
                while True:
                    poll_deadline = deadline if delivered else delivery_deadline
                    try:
                        remaining(poll_deadline)
                        latest = page.snapshot(poll_deadline)
                        remaining(poll_deadline)
                        user_index = last_user(latest)
                        if not delivered:
                            # A hidden tab can confirm delivery, but not completion.
                            delivered = user_index is not None and thread_url(latest) is not None
                        hidden = latest.get("vis") != "visible"
                        if hidden:
                            page.restore(deadline if delivered else delivery_deadline)
                    except TimeoutError:
                        if not delivered and time.monotonic() < deadline:
                            raise MuseFailure("muse_send_failed") from None
                        raise
                    if not delivered:
                        pause(delivery_deadline, 2)
                        continue
                    state = "running" if hidden else assess(latest, user_index)
                    if state in {"error", "needs_approval", "needs_input", "login_required"}:
                        raise MuseFailure("muse_" + state)
                    now = time.monotonic()
                    if state != "done_candidate":
                        stable_since = None
                    elif stable_since is None or latest["msgs"] != previous:
                        stable_since = now
                    elif now - stable_since >= 15 and now < deadline:
                        result = extract(latest)
                        degraded = not any(
                            c["platform"] != "web" for c in result["citations"]
                        )
                        return dict(
                            success=True,
                            provider="muse",
                            tool="meta_search",
                            query=query,
                            platforms=platforms,
                            thread_url=thread_url(latest),
                            elapsed_seconds=round(now - start, 3),
                            degraded=degraded,
                            degraded_reason="No Meta platform citations"
                            if degraded
                            else None,
                            **result,
                        )
                    previous = latest["msgs"]
                    pause(deadline, 2)
            except TimeoutError:
                return self.failure("muse_timeout", latest)
            except MuseFailure as exc:
                return self.failure(exc.args[0], latest)
            except ImportError:
                raise
            except Exception:
                return self.failure("muse_error", latest)
            finally:
                if page is not None:
                    page.close()
                # Closing the descriptor releases flock even if page cleanup fails.

    @staticmethod
    def failure(kind, latest):
        result = dict(
            success=False, tool="meta_search", error=ERRORS[kind], error_type=kind
        )
        if url := thread_url(latest):
            result["thread_url"] = url
        if kind in {"muse_timeout", "muse_needs_input"} and latest:
            if partial := extract(latest)["answer"]:
                result["answer"] = partial
        return result


def _cdp_logger():
    # The websocket's debug logs can include handshake headers and page frames.
    import logging

    logger = logging.Logger("meta_search.cdp")
    logger.disabled = True
    return logger


def search(ctx, args):
    settings = ctx.get_config("meta_search", {})
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        raise Invalid("meta_search is disabled; set meta_search.enabled in plugin settings")
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise Invalid("query must be nonempty text")
    platforms = args.get("platforms", list(PLATFORMS))
    if not isinstance(platforms, list):
        raise Invalid("platforms must be an array")
    platforms = [choice(p, set(PLATFORMS), "platform") for p in platforms] or list(
        PLATFORMS
    )
    start, end = checked_date(args, "from_date"), checked_date(args, "to_date")
    if start and end and start > end:
        raise Invalid("from_date must be on or before to_date")
    return MuseSession(ctx.get_config("meta_search", {})).run(
        query, platforms, start, end
    )
