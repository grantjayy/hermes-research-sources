"""Read-only providers with content-free failure reporting at external boundaries."""

from __future__ import annotations

import importlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from datetime import datetime
from urllib.parse import SplitResult, parse_qs, urlsplit
from typing import TypedDict

import requests
from agent.secret_scope import get_secret
import hermes_constants
from hermes_cli.plugins import PluginContext
from .schemas import JSON, ToolName

ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
SUB = re.compile(r"[A-Za-z0-9_]+\Z")
SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"


class YouTubeSession(requests.Session):
    def __init__(self) -> None:
        super().__init__()
        self.trust_env = False

    def send(
        self, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        # Requests' scalar timeout bounds both connect and read, including redirects.
        # Keep the existing search budget as authority for every YouTube request.
        kwargs["timeout"] = 30
        return super().send(request, **kwargs)


class Invalid(ValueError):
    pass


def text(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or any(ord(c) < 32 for c in value)
    ):
        raise Invalid(label + " must be nonempty text without control characters")
    return value.strip()


def integer(value: object, label: str) -> int:
    if type(value) is not int:
        raise Invalid(label + " must be an integer")
    return value


def choice(value: object, allowed: set[str], label: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise Invalid("Unsupported " + label)
    return value


def https_url(value: str, hosts: set[str]) -> SplitResult:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.netloc not in hosts
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise Invalid("Unsupported URL origin or fragment")
    if "%" in parsed.path or "\\" in value:
        raise Invalid("Encoded or ambiguous URL path is unsupported")
    return parsed


def video_id(value: object) -> str:
    raw = text(value, "url")
    if ID.fullmatch(raw):
        return raw
    url = https_url(
        raw, {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
    )
    query = parse_qs(url.query, keep_blank_values=True)
    if any(
        k not in {"v", "t", "si", "feature"} or len(v) != 1 for k, v in query.items()
    ):
        raise Invalid("Unsupported YouTube URL query")
    if url.netloc == "youtu.be":
        candidate = url.path.removeprefix("/")
    elif url.path == "/watch":
        candidate = query.get("v", [""])[0]
    else:
        match = re.fullmatch(r"/(?:embed|v|shorts|live)/([A-Za-z0-9_-]{11})", url.path)
        candidate = match[1] if match else ""
    if not ID.fullmatch(candidate):
        raise Invalid("Invalid YouTube video ID or path")
    return candidate


def key() -> str:
    return (
        get_secret("YOUTUBE_API_KEY") or get_secret("YOUTUBE_DATA_API_KEY") or ""
    ).strip()


def youtube_search(**args: JSON) -> dict[str, JSON]:
    queries = args.get("queries")
    if not isinstance(queries, list) or not queries:
        raise Invalid("queries must be a nonempty list")
    queries = [text(q, "query") for q in queries]
    params: dict[str, str | int] = {
        "part": "snippet",
        "type": "video",
        "maxResults": max(
            1,
            min(
                50,
                integer(args.get("max_results_per_query", 5), "max_results_per_query"),
            ),
        ),
        "order": choice(
            args.get("order", "relevance"),
            {"relevance", "date", "rating", "viewCount", "title"},
            "order",
        ),
    }
    dates = {}
    for name, field in [
        ("published_after", "publishedAfter"),
        ("published_before", "publishedBefore"),
    ]:
        if name in args:
            value = text(args[name], name)
            if not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})",
                value,
            ):
                raise Invalid("Date must be RFC3339")
            dates[name] = datetime.fromisoformat(value.replace("Z", "+00:00"))
            params[field] = value
    if len(dates) == 2 and dates["published_after"] >= dates["published_before"]:
        raise Invalid("published_after must precede published_before")
    if "video_duration" in args:
        params["videoDuration"] = choice(
            args["video_duration"], {"short", "medium", "long"}, "video_duration"
        )
    if "region_code" in args:
        region = text(args["region_code"], "region_code")
        if not re.fullmatch("[A-Z]{2}", region):
            raise Invalid("region_code must be two uppercase letters")
        params["regionCode"] = region
    api_key = key()
    if not api_key:
        raise Invalid("Missing profile YOUTUBE_API_KEY or YOUTUBE_DATA_API_KEY")
    params["key"] = api_key
    seen = set()
    results = []
    for query in queries:
        with YouTubeSession() as client:
            response = client.get(SEARCH_URL, params=dict(params, q=query))
        response.raise_for_status()
        payload = json_value(response.json())
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise Invalid("Malformed YouTube search response")
        for item in payload["items"]:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("id"), dict)
                or not isinstance(item.get("snippet"), dict)
            ):
                raise Invalid("Malformed YouTube search item")
            vid = item["id"].get("videoId")
            snippet = item["snippet"]
            if not isinstance(vid, str) or not ID.fullmatch(vid):
                raise Invalid("Malformed YouTube result video ID")
            fields = {
                out: snippet.get(field, "")
                for out, field in [
                    ("title", "title"),
                    ("channel_name", "channelTitle"),
                    ("published_at", "publishedAt"),
                    ("description", "description"),
                ]
            }
            if (
                not all(isinstance(v, str) for v in fields.values())
                or not fields["title"]
            ):
                raise Invalid("Malformed YouTube snippet")
            thumbs = snippet.get("thumbnails", {})
            if not isinstance(thumbs, dict):
                raise Invalid("Malformed YouTube thumbnails")
            thumb = next(
                (thumbs[k] for k in ("default", "medium", "high") if k in thumbs), {}
            )
            if not isinstance(thumb, dict) or not isinstance(thumb.get("url", ""), str):
                raise Invalid("Malformed YouTube thumbnail")
            if vid not in seen:
                seen.add(vid)
                results.append(
                    dict(
                        fields,
                        video_id=vid,
                        url="https://www.youtube.com/watch?v=" + vid,
                        thumbnail_url=thumb.get("url", ""),
                    )
                )
    return dict(
        queries=queries,
        results=results,
        result_count=len(results),
        backend="youtube_data_api_v3",
    )


class Segment(TypedDict):
    text: str
    start: float
    duration: float


def youtube_transcript(**args: JSON) -> dict[str, JSON]:
    vid = video_id(args.get("url"))
    timestamps = args.get("include_timestamps", True)
    if type(timestamps) is not bool:
        raise Invalid("include_timestamps must be boolean")
    maximum = integer(args.get("max_chars", 50000), "max_chars")
    if maximum < 0:
        raise Invalid("max_chars must not be negative")
    language = args.get("language")
    if language is not None:
        language = text(language, "language")
    provider = importlib.import_module("youtube_transcript_api").YouTubeTranscriptApi
    with YouTubeSession() as client:
        api = provider(http_client=client)
        fetched = api.fetch(vid, languages=[language]) if language else api.fetch(vid)
    segments: list[Segment] = []
    for seg in fetched:
        if not isinstance(seg.text, str) or not all(
            type(v) in (int, float) and math.isfinite(v) and v >= 0
            for v in (seg.start, seg.duration)
        ):
            raise Invalid("Malformed caption segment")
        segments.append(
            dict(text=seg.text, start=float(seg.start), duration=float(seg.duration))
        )
    if not segments:
        raise Invalid("No transcript available")
    full = " ".join(s["text"] for s in segments).strip()

    def stamp(seconds: float) -> str:
        hours, rest = divmod(int(seconds), 3600)
        minutes, secs = divmod(rest, 60)
        return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"

    timestamped = (
        "\n".join(stamp(s["start"]) + " " + s["text"] for s in segments)
        if timestamps
        else None
    )
    truncated = bool(
        maximum
        and (
            len(full) > maximum
            or (timestamped is not None and len(timestamped) > maximum)
        )
    )
    return dict(
        video_id=vid,
        language=language,
        segment_count=len(segments),
        segments=segments,
        full_text=full[:maximum] if maximum else full,
        timestamped_text=(timestamped[:maximum] if maximum else timestamped)
        if timestamped is not None
        else None,
        truncated=truncated,
        source="youtube_transcript_api",
        local_transcription_used=False,
    )


def reddit_url(value: object) -> str:
    raw = text(value, "url_or_id")
    if re.fullmatch(r"(?:t3_)?[a-z0-9]+", raw):
        # r/all supplies the native CLI's required subreddit without inventing
        # a post's community; Reddit resolves comments by globally unique ID.
        return f"https://www.reddit.com/r/all/comments/{raw.removeprefix('t3_')}/"
    url = https_url(
        raw, {"reddit.com", "www.reddit.com", "old.reddit.com", "np.reddit.com"}
    )
    match = re.fullmatch(
        r"/r/([A-Za-z0-9_]+)/comments/([a-z0-9]+)(?:/[A-Za-z0-9_-]+)?/?", url.path
    )
    if not match:
        raise Invalid("Expected a Reddit post ID or subreddit thread URL")
    query = parse_qs(url.query, keep_blank_values=True)
    if any(
        k
        not in {
            "utm_source",
            "utm_medium",
            "utm_name",
            "utm_term",
            "utm_content",
            "share_id",
        }
        or len(v) != 1
        for k, v in query.items()
    ):
        raise Invalid(
            "Unsupported Reddit query; comment sorting/filtering cannot be preserved"
        )
    return f"https://www.reddit.com/r/{match[1]}/comments/{match[2]}/"


def reddit_helper() -> Path:
    # Public resolvers so HERMES_BUNDLED_SKILLS / HERMES_OPTIONAL_SKILLS package-manager
    # overrides win; otherwise the tree shipped beside hermes_constants stays the default.
    # Bundled first, then optional-skills, where upstream relocated the helper.
    # Only the shipped tree is read; <HERMES_HOME>/skills stays skills_sync's alone.
    root = Path(hermes_constants.__file__).resolve().parent
    relative = "social-media/reddit-reading/scripts/reddit.py"
    bundled = hermes_constants.get_bundled_skills_dir(root / "skills") / relative
    optional = (
        hermes_constants.get_optional_skills_dir(root / "optional-skills") / relative
    )
    return bundled if bundled.is_file() else optional


def reddit(command: str, **args: JSON) -> dict[str, JSON]:
    if command == "search":
        query = text(args.get("query"), "query")
        if query.startswith("-"):
            raise Invalid("query cannot start with '-' in native CLI")
        sort = choice(
            args.get("sort", "relevance"),
            {"relevance", "new", "top", "comments"},
            "Reddit search sort (hot is not supported by native CLI)",
        )
        argv = [
            "search",
            query,
            "--sort",
            sort,
            "--limit",
            str(max(1, min(100, integer(args.get("limit", 10), "limit")))),
        ]
        if args.get("subreddit") is not None:
            sub = text(args["subreddit"], "subreddit").removeprefix("r/")
            if not SUB.fullmatch(sub):
                raise Invalid("Invalid subreddit")
            argv += ["--sub", sub]
        if args.get("time_filter") is not None:
            argv += [
                "--time",
                choice(
                    args["time_filter"],
                    {"hour", "day", "week", "month", "year", "all"},
                    "time_filter",
                ),
            ]
    else:
        argv = ["thread", reddit_url(args.get("url_or_id"))]
    helper = reddit_helper()
    if not helper.is_file():
        raise Invalid(
            "Native reddit-reading helper is missing from this Hermes installation"
        )
    cid, secret = get_secret("REDDIT_CLIENT_ID"), get_secret("REDDIT_CLIENT_SECRET")
    if bool(cid) != bool(secret):
        raise Invalid("Both profile Reddit OAuth credentials are required together")
    # Do not inherit other profiles' credentials, Python hooks, proxies or auth.
    env = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "LANG", "SYSTEMROOT", "TMPDIR")
        if k in os.environ
    }
    if cid and secret:
        env.update(REDDIT_CLIENT_ID=cid, REDDIT_CLIENT_SECRET=secret)
    completed = subprocess.run(
        [sys.executable, str(helper), "--json", *argv],
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
        shell=False,
    )
    if completed.returncode:
        raise Invalid(
            "Native Reddit helper failed"
            + (" (HTTP 429 rate limited)" if "429" in completed.stderr else "")
        )
    # OAuth failure must not masquerade as successful full-coverage retrieval.
    if "falling back" in completed.stderr:
        raise Invalid(
            "Reddit OAuth failed; native helper used reduced anonymous coverage; result refused"
        )
    payload = json_value(json.loads(completed.stdout))
    posts = payload if command == "search" else [payload]
    if not isinstance(posts, list) or not all(
        isinstance(p, dict)
        and isinstance(p.get("title"), str)
        and isinstance(p.get("body"), str)
        and isinstance(p.get("url"), str)
        for p in posts
    ):
        raise Invalid("Malformed native Reddit JSON")
    if command == "thread" and (
        not isinstance(payload, dict)
        or not isinstance(payload.get("comments"), list)
        or not all(
            isinstance(c, dict) and isinstance(c.get("body"), str)
            for c in payload["comments"]
        )
    ):
        raise Invalid("Malformed native Reddit comments")
    backend = "oauth" if cid else "anonymous-atom"
    return dict(
        data=payload,
        raw=payload,
        backend=backend,
        coverage={
            "scores": bool(cid),
            "nested_comments": bool(cid),
            "complete_comments": False,
            "sort_filter_guaranteed": bool(cid),
        },
        warnings=(
            [
                "Atom feeds have reduced coverage; requested sort/filter effectiveness is not guaranteed; scores and comment nesting are unavailable."
            ]
            if not cid
            else [
                "Native reader limits comment depth to 10, returns at most 40 comments, and clips bodies to 4000 characters."
            ]
        ),
    )


def json_value(value: object) -> JSON:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, list):
        return [json_value(item) for item in value]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {str(k): json_value(v) for k, v in value.items()}
    raise Invalid("Malformed provider JSON")


def execute(ctx: PluginContext, name: ToolName, args: object) -> str:
    from .schemas import SCHEMAS

    try:
        args = json_value(args)
        if ctx.get_config("enabled", True) is not True:
            raise Invalid("Research sources disabled in plugin settings")
        if not isinstance(args, dict) or set(args) - set(
            SCHEMAS[name]["parameters"]["properties"]
        ):
            raise Invalid("Unknown tool arguments")
        if name == "meta_search":
            from .meta_search import search

            return json.dumps(search(ctx, args), ensure_ascii=False)
        if name == "youtube_search":
            data = youtube_search(**args)
        elif name == "youtube_transcript":
            data = youtube_transcript(**args)
        else:
            data = reddit("search" if name == "reddit_search" else "thread", **args)
        result = dict(success=True, tool=name, **data)
    except Invalid as exc:
        result = dict(success=False, tool=name, error=str(exc))
    except requests.HTTPError as exc:
        result = dict(
            success=False,
            tool=name,
            error="YouTube HTTP error",
            status=getattr(exc.response, "status_code", None),
        )
    except ImportError:
        result = dict(
            success=False,
            tool=name,
            error="Missing research provider dependency; install plugin requirements",
        )
    except Exception as exc:
        # Provider exceptions can embed URLs, keys and raw response bodies.
        result = dict(
            success=False,
            tool=name,
            error="Research provider failed",
            error_type=type(exc).__name__,
        )
    return json.dumps(result, ensure_ascii=False)
