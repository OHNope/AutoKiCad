"""Semantic worker budget and harness counter contracts."""
from argparse import Namespace
from typing import Any


SEMANTIC_BUDGET_TOOL_CALLS = 18
SEMANTIC_BUDGET_BASE_TOKENS = 144000
SEMANTIC_BUDGET_TOKENS_PER_OPEN_ITEM = 300
SEMANTIC_BUDGET_MAX_TOKENS = 200000


def semantic_worker_budget(open_items: int, *, max_tool_calls: int | None = None,
                           max_total_tokens: int | None = None) -> dict[str, Any] | None:
    """The advisory budget for the semantic worker; explicit zeros disable it."""
    tool_calls = max_tool_calls if max_tool_calls is not None else SEMANTIC_BUDGET_TOOL_CALLS
    tokens = (max_total_tokens if max_total_tokens is not None else min(
        SEMANTIC_BUDGET_MAX_TOKENS,
        SEMANTIC_BUDGET_BASE_TOKENS + SEMANTIC_BUDGET_TOKENS_PER_OPEN_ITEM * open_items,
    ))
    for name, value in (("max_tool_calls", tool_calls), ("max_total_tokens", tokens)):
        if not isinstance(value, int) or value < 0:
            raise ValueError(f"semantic worker {name} must be a non-negative integer")
    if not tool_calls and not tokens:
        return None
    return {
        "max_tool_calls": tool_calls or None,
        "max_total_tokens": tokens or None,
        "source": "explicit" if max_tool_calls is not None or max_total_tokens is not None
        else "default_from_open_items",
        "on_exhaustion": (
            "stop investigating; return every unexamined partition as unknown with failure "
            "code budget_exhausted rather than guessing a pass"
        ),
    }


def budget_usage(budget: dict[str, Any] | None, *, tool_call_count: int | None,
                 total_tokens: int | None) -> dict[str, Any]:
    """Compare reported worker usage with the packet budget; unreported is never estimated."""
    def status(limit: Any, used: int | None) -> str:
        if not limit:
            return "no_budget"
        if used is None:
            return "unreported"
        return "exceeded" if used > limit else "within"
    budget = budget or {}
    return {
        "max_tool_calls": budget.get("max_tool_calls"),
        "max_total_tokens": budget.get("max_total_tokens"),
        "tool_calls": status(budget.get("max_tool_calls"), tool_call_count),
        "total_tokens": status(budget.get("max_total_tokens"), total_tokens),
    }


def count_tokens(total_tokens: int | None, input_tokens: int | None,
                  output_tokens: int | None) -> int | None:
    if total_tokens is not None:
        return total_tokens
    if input_tokens is not None and output_tokens is not None:
        return input_tokens + output_tokens
    return None


def require_ingest_counts(args: Namespace) -> None:
    reason = args.counts_unavailable
    if reason is not None:
        if not reason.strip() or any(value is not None for value in (
                args.tool_call_count, args.input_tokens, args.output_tokens, args.total_tokens, args.cached_tokens)):
            raise ValueError("--counts-unavailable needs a reason and excludes all worker counters")
    elif args.tool_call_count is None or count_tokens(args.total_tokens, args.input_tokens, args.output_tokens) is None:
        raise ValueError("ingest requires --tool-call-count and total or input/output tokens, or --counts-unavailable")
