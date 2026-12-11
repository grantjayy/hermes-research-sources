"""Model interfaces for the research sources plugin."""

from typing import Literal, TypeAlias, TypedDict

ToolName = Literal[
    "youtube_search", "youtube_transcript", "reddit_search", "reddit_read", "meta_search"
]
JSON: TypeAlias = str | int | float | bool | None | list["JSON"] | dict[str, "JSON"]


class Parameters(TypedDict):
    type: Literal["object"]
    properties: dict[str, dict[str, JSON]]
    required: list[str]
    additionalProperties: bool


class ToolSchema(TypedDict):
    name: ToolName
    description: str
    parameters: Parameters


def schema(
    name: ToolName,
    description: str,
    properties: dict[str, dict[str, JSON]],
    required: list[str],
) -> ToolSchema:
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }


SCHEMAS: dict[ToolName, ToolSchema] = {
    "youtube_search": schema(
        "youtube_search",
        "Search public videos using YouTube Data API v3; multiple queries deduplicate by video ID.",
        {
            "queries": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "max_results_per_query": {
                "type": "integer",
                "default": 5,
                "description": "Clamped to 1-50.",
            },
            "order": {
                "type": "string",
                "enum": ["relevance", "date", "rating", "viewCount", "title"],
                "default": "relevance",
            },
            "published_after": {
                "type": "string",
                "description": "RFC3339 lower bound.",
            },
            "published_before": {
                "type": "string",
                "description": "RFC3339 upper bound.",
            },
            "video_duration": {"type": "string", "enum": ["short", "medium", "long"]},
            "region_code": {
                "type": "string",
                "description": "Two-letter uppercase country code.",
            },
        },
        ["queries"],
    ),
    "youtube_transcript": schema(
        "youtube_transcript",
        "Fetch captions only through youtube-transcript-api. No media download or local ASR.",
        {
            "url": {
                "type": "string",
                "description": "YouTube HTTPS URL or eleven-character video ID.",
            },
            "language": {"type": "string"},
            "include_timestamps": {"type": "boolean", "default": True},
            "max_chars": {
                "type": "integer",
                "default": 50000,
                "minimum": 0,
                "description": "Per-text-field truncation; zero means unlimited. Segments remain complete.",
            },
        },
        ["url"],
    ),
    "reddit_search": schema(
        "reddit_search",
        "Search through native Reddit JSON CLI. Atom has reduced coverage; hot search is unsupported and explicitly refused.",
        {
            "query": {"type": "string"},
            "subreddit": {"type": "string"},
            "sort": {
                "type": "string",
                "enum": ["relevance", "hot", "top", "new", "comments"],
                "default": "relevance",
            },
            "time_filter": {
                "type": "string",
                "enum": ["hour", "day", "week", "month", "year", "all"],
            },
            "limit": {
                "type": "integer",
                "default": 10,
                "description": "Clamped to 1-100.",
            },
        },
        ["query"],
    ),
    "reddit_read": schema(
        "reddit_read",
        "Read a Reddit thread and available comments through native JSON CLI.",
        {
            "url_or_id": {
                "type": "string",
                "description": "HTTPS Reddit /r/sub/comments/id URL or base36 post ID (optional t3_ prefix).",
            },
        },
        ["url_or_id"],
    ),
    "meta_search": schema(
        "meta_search",
        "Search public Instagram, Facebook and Threads posts through Meta's Muse agent. "
        "Read-only; slow (1 to 6 minutes). Returns post links.",
        {
            "query": {"type": "string"},
            "platforms": {
                "type": "array",
                "items": {"type": "string", "enum": ["instagram", "facebook", "threads"]},
                "description": "Defaults to all three platforms.",
            },
            "from_date": {"type": "string", "description": "Lower bound, YYYY-MM-DD."},
            "to_date": {"type": "string", "description": "Upper bound, YYYY-MM-DD."},
        },
        ["query"],
    ),
}
