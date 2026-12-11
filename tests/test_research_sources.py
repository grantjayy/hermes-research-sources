# FORK-FILE research-sources
"""Synthetic provider fixtures through external plugin discovery and dispatch."""

import json
import os
from pathlib import Path

import pytest
import requests
import yaml

from hermes_cli.plugins import PluginManager
from tools.registry import registry

FILES = (
    "plugin.yaml",
    "__init__.py",
    "sources.py",
    "meta_search.py",
    "schemas.py",
    "requirements.txt",
)
NAMES = {"youtube_search", "youtube_transcript", "reddit_search", "reddit_read"}


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parent.parent
    source = root
    home = tmp_path / "profile"
    dest = home / "plugins/hermes-research-sources"
    dest.mkdir(parents=True)
    for name in FILES:
        path = source / name
        assert not path.is_symlink()
        if path.exists():
            assert path.resolve().is_relative_to(root)
            (dest / name).write_bytes(path.read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text(
        yaml.safe_dump({"plugins": {"enabled": ["hermes-research-sources"]}})
    )
    manager = PluginManager()
    manager.discover_and_load()
    assert all(
        registry.get_entry(name, scope=manager.scope_key) is not None for name in NAMES
    ), "Normal discovery must register all four research tools"
    yield manager
    manager.discover_and_load(force=True)


def call(manager, name, **args):
    import jsonschema

    assert registry.current_scope_key() == manager.scope_key
    definitions = {
        d["function"]["name"]: d["function"] for d in registry.get_definitions(NAMES)
    }
    assert set(definitions) == NAMES
    result = json.loads(registry.dispatch(name, args, scope=manager.scope_key))
    if result["success"]:
        jsonschema.validate(args, definitions[name]["parameters"])
    return result


def test_missing_caption_dependency_is_actionable_and_redacted(
    plugin, tmp_path, monkeypatch, capsys, caplog
):
    import sys
    from agent.secret_scope import set_secret_scope, reset_secret_scope

    secret = "synthetic-missing-dependency-secret"
    boundary = tmp_path / "missing-provider"
    boundary.mkdir()
    marker = boundary / "import-attempted"
    (boundary / "youtube_transcript_api.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).touch()\n"
        f"raise ImportError({secret!r})\n"
    )
    # Exercise Python's importer, not a replacement provider or execute handler.
    monkeypatch.syspath_prepend(str(boundary))
    for name in tuple(sys.modules):
        if name == "youtube_transcript_api" or name.startswith(
            "youtube_transcript_api."
        ):
            monkeypatch.delitem(sys.modules, name)
    token = set_secret_scope({"YOUTUBE_API_KEY": secret})
    try:
        entry = registry.get_entry("youtube_transcript", scope=plugin.scope_key)
        assert entry.schema["name"] == "youtube_transcript"
        result = call(plugin, "youtube_transcript", url="abcDEF123_-")
        assert marker.is_file(), "Dispatch must reach the actual dependency import"
        assert result == {
            "success": False,
            "tool": "youtube_transcript",
            "error": "Missing research provider dependency; install plugin requirements",
        }
        captured = capsys.readouterr()
        assert (
            secret not in json.dumps(result) + captured.out + captured.err + caplog.text
        )
    finally:
        reset_secret_scope(token)


def test_missing_native_helper_is_actionable_and_redacted(
    plugin, tmp_path, monkeypatch, capsys, caplog
):
    import hermes_constants
    from agent.secret_scope import set_secret_scope, reset_secret_scope

    # An installation without the bundled helper; retain real path resolution/stat.
    monkeypatch.setattr(
        hermes_constants, "__file__", str(tmp_path / "hermes_constants.py")
    )
    secret = "synthetic-missing-helper-secret"
    token = set_secret_scope({
        "REDDIT_CLIENT_ID": "synthetic",
        "REDDIT_CLIENT_SECRET": secret,
    })
    try:
        for name, args in (
            ("reddit_search", {"query": "synthetic"}),
            ("reddit_read", {"url_or_id": "abc123"}),
        ):
            entry = registry.get_entry(name, scope=plugin.scope_key)
            assert entry.schema["name"] == name
            result = call(plugin, name, **args)
            assert result == {
                "success": False,
                "tool": name,
                "error": "Native reddit-reading helper is missing from this Hermes installation",
            }
            captured = capsys.readouterr()
            assert (
                secret
                not in json.dumps(result) + captured.out + captured.err + caplog.text
            )
    finally:
        reset_secret_scope(token)


def test_search_transport_rejects_ambient_auth_and_proxies(plugin, monkeypatch):
    from agent.secret_scope import set_secret_scope, reset_secret_scope

    ambient = []
    sent = []
    closed = []

    def netrc(*args, **kwargs):
        ambient.append("netrc")
        return ("synthetic-ambient-user", "synthetic-ambient-password")

    def proxies(*args, **kwargs):
        ambient.append("proxy")
        return {"https": "http://synthetic-proxy.invalid:8080"}

    def send(adapter, request, **kwargs):
        sent.append((request, kwargs))
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 302 if len(sent) == 1 else 200
        response._content = b'{"items": []}'
        if len(sent) == 1:
            response.headers["Location"] = "https://www.googleapis.com/redirected"
        return response

    original_close = requests.Session.close

    def close(session):
        closed.append(session)
        original_close(session)

    monkeypatch.setattr(requests.sessions, "get_netrc_auth", netrc)
    monkeypatch.setattr(requests.sessions, "get_environ_proxies", proxies)
    monkeypatch.setattr(requests.utils, "get_environ_proxies", proxies)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(requests.Session, "close", close)
    token = set_secret_scope({"YOUTUBE_API_KEY": "synthetic-scoped-key"})
    try:
        result = call(plugin, "youtube_search", queries=["synthetic"])
        assert result["success"] is True
        assert len(sent) == 2
        assert not ambient, "Search consulted ambient netrc/proxy configuration"
        assert all(
            "Authorization" not in req.headers and not kw["proxies"] for req, kw in sent
        )
        assert "key=synthetic-scoped-key" in sent[0][0].url
        assert len(closed) == 1
    finally:
        reset_secret_scope(token)


def test_youtube_search_real_dispatch(plugin, monkeypatch):
    from agent.secret_scope import set_secret_scope, reset_secret_scope

    token = set_secret_scope({"YOUTUBE_API_KEY": "synthetic-profile-key"})
    seen = []

    def get(adapter, prepared, **kwargs):
        from urllib.parse import parse_qs, urlsplit

        url = urlsplit(prepared.url)
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        seen.append((url._replace(query="").geturl(), params, kwargs["timeout"]))
        assert kwargs["timeout"] == 30
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({
            "items": [
                {
                    "id": {"videoId": "abcDEF123_-"},
                    "snippet": {
                        "title": "Synthetic research",
                        "channelTitle": "Synthetic channel",
                        "publishedAt": "2026-01-01T00:00:00Z",
                        "description": "Synthetic description",
                        "thumbnails": {
                            "default": {"url": "https://i.ytimg.com/synthetic.jpg"}
                        },
                    },
                }
            ]
        }).encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", get)
    try:
        result = call(
            plugin,
            "youtube_search",
            queries=["first synthetic", "second synthetic"],
            max_results_per_query=3,
            order="date",
            published_after="2026-01-01T00:00:00Z",
            video_duration="short",
            region_code="US",
        )
        assert result["success"] is True
        assert result["result_count"] == 1
        assert result["results"][0]["title"] == "Synthetic research"
        assert [row[1]["q"] for row in seen] == ["first synthetic", "second synthetic"]
        assert all(
            row[0] == "https://www.googleapis.com/youtube/v3/search"
            and row[1]["key"] == "synthetic-profile-key"
            and row[1]["videoDuration"] == "short"
            for row in seen
        )
    finally:
        reset_secret_scope(token)


@pytest.mark.parametrize(
    "name,args",
    [
        ("youtube_search", {"queries": "not-a-list"}),
        ("youtube_search", {"queries": ["x"], "order": "invalid"}),
        ("youtube_search", {"queries": ["x"], "max_results_per_query": True}),
        (
            "youtube_transcript",
            {"url": "https://www.youtube.com.evil/watch?v=abcDEF123_-"},
        ),
        ("youtube_transcript", {"url": "https://user@youtube.com/watch?v=abcDEF123_-"}),
        ("youtube_transcript", {"url": "https://youtube.com:443/watch?v=abcDEF123_-"}),
        ("youtube_transcript", {"url": "https://youtu.be/abcDEF123_-/extra"}),
        (
            "youtube_transcript",
            {"url": "https://youtube.com/watch?v=abcDEF123_-&v=abcDEF123_-"},
        ),
        ("reddit_search", {"query": "x", "sort": "hot"}),
        ("reddit_search", {"query": "--help"}),
        ("reddit_search", {"query": "x", "subreddit": "../private"}),
        ("reddit_read", {"url_or_id": "--help"}),
        ("reddit_read", {"url_or_id": "https://reddit.com.evil/r/x/comments/abc123"}),
        (
            "reddit_read",
            {"url_or_id": "https://reddit.com/r/x/comments/abc123?sort=new"},
        ),
        ("reddit_read", {"url_or_id": "https://reddit.com/r/x/comments/abc123/%2e%2e"}),
    ],
)
def test_invalid_inputs_fail_before_transport(plugin, name, args, monkeypatch):
    import subprocess

    def forbidden(*a, **kw):
        raise AssertionError("Invalid input reached transport")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    result = call(plugin, name, **args)
    assert result["success"] is False
    assert result.get("error_type") != "AssertionError"


def test_missing_key_and_malformed_http_are_not_success(plugin, monkeypatch):
    from agent.secret_scope import set_secret_scope, reset_secret_scope

    token = set_secret_scope({})
    try:
        assert call(plugin, "youtube_search", queries=["synthetic"])["success"] is False
    finally:
        reset_secret_scope(token)
    token = set_secret_scope({"YOUTUBE_API_KEY": "synthetic-secret"})
    try:
        for status, body in [
            (200, {}),
            (200, {"items": [None]}),
            (429, {"error": "synthetic-secret"}),
        ]:
            response = requests.Response()
            response.status_code = status
            response._content = json.dumps(body).encode()
            response.url = "https://example.invalid/?key=synthetic-secret"
            monkeypatch.setattr(
                requests.adapters.HTTPAdapter, "send", lambda *a, **kw: response
            )
            result = call(plugin, "youtube_search", queries=["synthetic"])
            assert result["success"] is False
            assert "synthetic-secret" not in json.dumps(result)
            if status == 429:
                assert result["status"] == 429
    finally:
        reset_secret_scope(token)


def test_native_reddit_cli_parser_and_oauth_comments(plugin, monkeypatch):
    """Transport replacement executes the actual native JSON CLI and HTTP parser."""
    import contextlib
    import io
    import runpy
    import subprocess
    import urllib.request
    from agent.secret_scope import set_secret_scope, reset_secret_scope

    seen = []
    http = []
    post = {
        "kind": "t3",
        "data": {
            "title": "Synthetic thread",
            "author": "synthetic-author",
            "subreddit": "synthetic",
            "permalink": "/r/synthetic/comments/abc123/title/",
            "selftext": "Synthetic body",
            "is_self": True,
            "score": 7,
        },
    }
    comment = {
        "kind": "t1",
        "data": {
            "author": "synthetic-reply",
            "body": "Synthetic nested reply",
            "score": 2,
            "replies": "",
        },
    }
    parent = {
        "kind": "t1",
        "data": {
            "author": "synthetic-parent",
            "body": "Synthetic comment",
            "score": 3,
            "replies": {"data": {"children": [comment]}},
        },
    }

    def urlopen(request, timeout):
        http.append(request.full_url)
        if request.full_url.endswith("/api/v1/access_token"):
            payload = {"access_token": "synthetic-oauth-token"}
        elif "/comments/" in request.full_url:
            payload = [{"data": {"children": [post]}}, {"data": {"children": [parent]}}]
        else:
            payload = {"data": {"children": [post]}}
        response = io.BytesIO(json.dumps(payload).encode())
        response.headers = {}
        return response

    def run(argv, **kwargs):
        seen.append((argv, kwargs))
        assert kwargs["shell"] is False
        native = runpy.run_path(argv[1], run_name="synthetic_native_reddit")
        out, err = io.StringIO(), io.StringIO()
        with monkeypatch.context() as child:
            for key in ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET"):
                child.setenv(key, kwargs["env"][key])
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = native["main"](argv[2:])
        return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(subprocess, "run", run)
    token = set_secret_scope({
        "REDDIT_CLIENT_ID": "synthetic-client",
        "REDDIT_CLIENT_SECRET": "synthetic-secret",
    })
    try:
        query = "synthetic ; $(touch forbidden) ' quoted"
        search = call(
            plugin,
            "reddit_search",
            query=query,
            subreddit="synthetic",
            sort="new",
            time_filter="week",
            limit=3,
        )
        assert search["success"] is True
        assert search["data"][0]["body"] == "Synthetic body"
        assert seen[0][0][4] == query
        assert "sort=new" in http[1] and "t=week" in http[1]
        result = call(
            plugin,
            "reddit_read",
            url_or_id="https://old.reddit.com/r/synthetic/comments/abc123/title/?utm_source=synthetic",
        )
        assert result["success"] is True
        assert result["backend"] == "oauth"
        assert result["data"]["comments"][1]["depth"] == 1
        assert result["data"]["comments"][1]["body"] == "Synthetic nested reply"
        result = call(plugin, "reddit_read", url_or_id="abc123")
        assert result["success"] is True
        assert result["data"]["comments"][1]["body"] == "Synthetic nested reply"
        assert all("YOUTUBE_API_KEY" not in kw["env"] for _, kw in seen)
    finally:
        reset_secret_scope(token)


def test_native_atom_parser_and_reduced_coverage(plugin, monkeypatch):
    import contextlib
    import io
    import runpy
    import subprocess
    import urllib.request
    from agent.secret_scope import set_secret_scope, reset_secret_scope

    atom = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Synthetic Atom</title><link href="https://www.reddit.com/r/synthetic/comments/abc123/"/><content type="html">&lt;p&gt;Synthetic feed body&lt;/p&gt;</content></entry></feed>'

    def urlopen(request, timeout):
        assert ".rss?" in request.full_url
        response = io.BytesIO(atom)
        response.headers = {}
        return response

    def run(argv, **kwargs):
        native = runpy.run_path(argv[1], run_name="synthetic_native_reddit")
        out = io.StringIO()
        with monkeypatch.context() as child:
            child.delenv("REDDIT_CLIENT_ID", raising=False)
            child.delenv("REDDIT_CLIENT_SECRET", raising=False)
            with contextlib.redirect_stdout(out):
                code = native["main"](argv[2:])
        return subprocess.CompletedProcess(argv, code, out.getvalue(), "")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(subprocess, "run", run)
    token = set_secret_scope({})
    try:
        result = call(plugin, "reddit_search", query="synthetic")
        assert result["success"] is True
        assert result["data"][0]["body"] == "Synthetic feed body"
        assert result["backend"] == "anonymous-atom"
        assert result["coverage"]["sort_filter_guaranteed"] is False
        assert result["warnings"]
    finally:
        reset_secret_scope(token)


@pytest.mark.parametrize(
    "code,out,err",
    [
        (0, "not json", ""),
        (0, "{}", ""),
        (2, "", "HTTP 429 synthetic-secret"),
        (0, "[]", "OAuth synthetic-secret falling back"),
    ],
)
def test_reddit_external_failures_redacted(plugin, monkeypatch, code, out, err):
    import subprocess

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, code, out, err),
    )
    result = call(plugin, "reddit_search", query="synthetic")
    assert result["success"] is False
    assert "synthetic-secret" not in json.dumps(result)


def test_caption_provider_parser_and_failures(plugin, monkeypatch):
    state = {
        "captions": True,
        "xml": '<transcript><text start="1.5" dur="2">Synthetic &amp; caption</text><text start="65" dur="1">Second segment</text></transcript>',
    }
    seen = []

    def request(adapter, prepared, **kwargs):
        method, url = prepared.method, prepared.url
        seen.append((method, url, kwargs))
        assert kwargs["timeout"] == 30, (
            "Caption adapter has no enforced search-authority timeout"
        )
        response = requests.Response()
        response.request = prepared
        response.url = url
        response.status_code = 200
        if method.upper() == "POST":
            assert json.loads(prepared.body)["videoId"] == "abcDEF123_-"
            payload = {"playabilityStatus": {"status": "OK"}}
            if state["captions"]:
                payload["captions"] = {
                    "playerCaptionsTracklistRenderer": {
                        "captionTracks": [
                            {
                                "baseUrl": "https://www.youtube.com/api/timedtext?v=abcDEF123_-",
                                "name": {"runs": [{"text": "English"}]},
                                "languageCode": "en",
                            }
                        ]
                    }
                }
            body = json.dumps(payload)
        elif "/watch?" in url:
            body = '"INNERTUBE_API_KEY":"synthetic-key"'
        else:
            body = state["xml"]
        response._content = body.encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", request)
    result = call(
        plugin, "youtube_transcript", url="abcDEF123_-", language="en", max_chars=10
    )
    assert result["success"] is True
    assert result["segments"][0] == {
        "text": "Synthetic & caption",
        "start": 1.5,
        "duration": 2.0,
    }
    assert result["segment_count"] == 2 and result["truncated"] is True
    assert len(result["full_text"]) == 10
    assert [row[0] for row in seen] == ["GET", "POST", "GET"]
    state["xml"] = "<transcript/>"
    assert call(plugin, "youtube_transcript", url="abcDEF123_-")["success"] is False
    state["xml"] = "malformed"
    assert call(plugin, "youtube_transcript", url="abcDEF123_-")["success"] is False
    state["captions"] = False
    result = call(plugin, "youtube_transcript", url="abcDEF123_-")
    assert result["success"] is False and result["error_type"] == "TranscriptsDisabled"


@pytest.mark.parametrize("failure_at", [1, 2, 3])
def test_caption_timeout_closes_and_redacts(
    plugin, monkeypatch, failure_at, capsys, caplog
):
    seen = []
    closed = []
    original_close = requests.Session.close

    def close(session):
        closed.append(session)
        original_close(session)

    def send(adapter, prepared, **kwargs):
        seen.append(prepared.method)
        assert kwargs["timeout"] == 30, (
            "Caption adapter has no enforced search-authority timeout"
        )
        if len(seen) == failure_at:
            raise requests.ReadTimeout("synthetic-private-caption-secret")
        response = requests.Response()
        response.status_code = 200
        response.url = prepared.url
        response.request = prepared
        if prepared.method == "POST":
            body = json.dumps({
                "playabilityStatus": {"status": "OK"},
                "captions": {
                    "playerCaptionsTracklistRenderer": {
                        "captionTracks": [
                            {
                                "baseUrl": "https://www.youtube.com/api/timedtext?v=abcDEF123_-",
                                "name": {"runs": [{"text": "English"}]},
                                "languageCode": "en",
                            }
                        ]
                    }
                },
            })
        else:
            body = '"INNERTUBE_API_KEY":"synthetic-key"'
        response._content = body.encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(requests.Session, "close", close)
    result = call(plugin, "youtube_transcript", url="abcDEF123_-")
    assert result == {
        "success": False,
        "tool": "youtube_transcript",
        "error": "Research provider failed",
        "error_type": "ReadTimeout",
    }
    assert len(seen) == failure_at and len(closed) == 1
    captured = capsys.readouterr()
    assert (
        "synthetic-private-caption-secret"
        not in json.dumps(result) + captured.out + captured.err + caplog.text
    )


def test_profile_disabled_tools_keep_schema_and_refuse_transport(plugin, monkeypatch):
    home = Path(os.environ["HERMES_HOME"])
    (home / "config.yaml").write_text(
        yaml.safe_dump({
            "plugins": {
                "enabled": ["hermes-research-sources"],
                "entries": {"hermes-research-sources": {"settings": {"enabled": False}}},
            }
        })
    )
    plugin.discover_and_load(force=True)
    for name in NAMES:
        entry = registry.get_entry(name, scope=plugin.scope_key)
        assert entry is not None
        assert entry.schema["name"] == name
        result = call(plugin, name)
        assert result["success"] is False and "disabled" in result["error"]
