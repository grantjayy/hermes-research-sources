"""Native registration; plugin configuration is deferred to dispatch."""

from functools import partial
from hermes_cli.plugins import PluginContext

from .schemas import SCHEMAS, ToolName
from .sources import execute


def register(ctx: PluginContext) -> None:
    for name, schema in SCHEMAS.items():
        ctx.register_tool(
            name=name,
            toolset="research_sources",
            schema=schema,
            handler=partial(dispatch, ctx, name),
            check_fn=meta_search_check(ctx) if name == "meta_search" else None,
            description=schema["description"],
        )


def meta_search_check(ctx: PluginContext):
    """Offer meta_search only where the profile turns it on (it needs the Muse Chrome)."""

    def check() -> bool:
        settings = ctx.get_config("meta_search", {})
        return isinstance(settings, dict) and settings.get("enabled") is True

    try:
        from tools.registry import no_cache_check_fn
    except ImportError:  # Older hosts cache the verdict; dispatch still refuses.
        return check
    return no_cache_check_fn(check)


def dispatch(ctx: PluginContext, name: ToolName, args: object, **kwargs: object) -> str:
    return execute(ctx, name, args)
