"""Display-time model pricing, in USD per 1M tokens.

Costs are computed when data is *shown*, never stored: the call log keeps
tokens only, so fixing a price later re-prices history correctly.  Matching is
by substring against the model id (provider prefixes stripped), longest match
wins, and user overrides from the config (``prices:`` in agents.yaml) beat the
built-in table.  A model with no known price yields ``None`` — the UI then
shows tokens only instead of inventing a number.  Figures are estimates at
public list prices; free-tier usage still shows its list-price value, which
the UI labels as an estimate.
"""
from __future__ import annotations

# (substring, input $/1M, output $/1M) — public list prices, longest match wins.
DEFAULT_PRICES: list[tuple[str, float, float]] = [
    ("free", 0.0, 0.0),
    ("deepseek-reasoner", 0.55, 2.19),
    ("deepseek-chat", 0.27, 1.10),
    ("deepseek", 0.27, 1.10),
    ("gpt-4o-mini", 0.15, 0.60),
    ("gpt-4o", 2.50, 10.00),
    ("gpt-5", 1.25, 10.00),
    ("claude-opus", 15.00, 75.00),
    ("claude-sonnet", 3.00, 15.00),
    ("claude-haiku", 0.80, 4.00),
    ("claude", 3.00, 15.00),
    ("gemini-2.5-flash", 0.30, 2.50),
    ("gemini-2.5-pro", 1.25, 10.00),
    ("gemini", 0.30, 2.50),
    ("qwen-max", 0.32, 1.28),
    ("qwen-plus", 0.11, 0.28),
    ("qwen-turbo", 0.05, 0.20),
    ("qwen", 0.20, 0.60),
    ("glm", 0.60, 2.20),
]


def _candidates(model: str) -> list[str]:
    m = (model or "").lower()
    parts = [m, m.rsplit("/", 1)[-1]] if "/" in m else [m]
    return parts


def price_for(model: str | None, overrides: dict | None = None) -> tuple[float, float] | None:
    """(input, output) USD per 1M tokens for ``model``, or None when unknown."""
    if not model:
        return None
    user: list[tuple[str, float, float]] = []
    for key, val in (overrides or {}).items():
        try:
            user.append((str(key).lower(), float(val["input"]), float(val["output"])))
        except (TypeError, ValueError, KeyError):
            continue
    # User overrides win as a tier; within a tier the longest substring wins.
    for sources in (user, DEFAULT_PRICES):
        best: tuple[int, float, float] | None = None
        for cand in _candidates(model):
            for sub, pin, pout in sources:
                if sub and sub in cand and (best is None or len(sub) > best[0]):
                    best = (len(sub), pin, pout)
        if best is not None:
            return best[1], best[2]
    return None


def call_cost(model: str | None, input_tokens: int, output_tokens: int,
              overrides: dict | None = None) -> float | None:
    price = price_for(model, overrides)
    if price is None:
        return None
    pin, pout = price
    return (max(0, input_tokens or 0) * pin + max(0, output_tokens or 0) * pout) / 1_000_000
