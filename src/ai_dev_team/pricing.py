"""Display-time model pricing, in USD per 1M tokens.

Costs are computed when data is *shown*, never stored: the call log keeps
tokens only, so fixing a price later re-prices history correctly.  Matching is
by substring against the model id (provider prefixes stripped), longest match
wins.  Three price tiers, in priority order:

1. Manual overrides from the config (``prices:`` in agents.yaml) — the user
   said so explicitly, so they beat everything. Kept as a fallback for
   correcting individual models; normal use should never need them.
2. Vendor-reported prices, harvested when the app fetches a provider's
   online model list (see ``parse_model_pricing`` and
   ``config_service.auto_prices``). Only OpenRouter's /models entries carry
   a ``pricing`` object today; the plain OpenAI shape carries none, so
   other providers fall through to tier 3.
3. The built-in table below (public list prices), including 0.0/0.0 rows
   for models verified free (``glm-4-flash``: Zhipu's free-tier model).

A model with no known price yields ``None`` — the UI then shows tokens only
instead of inventing a number.  Figures are estimates at public list prices;
free-tier usage still shows its list-price value, which the UI labels as an
estimate.
"""
from __future__ import annotations

import math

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
    # glm-4-flash is Zhipu's free-tier model: it must not fall through to
    # the paid generic "glm" row below (that mis-pricing once produced a
    # $0.087 "estimate" for entirely free usage). Other glm models keep the
    # generic price — in particular glm-5.3-prime is paid, never zero.
    ("glm-4-flash", 0.0, 0.0),
    ("glm", 0.60, 2.20),
]


def parse_model_pricing(entry: dict | None) -> tuple[float, float] | None:
    """(input, output) USD per 1M tokens from one /models entry, or None.

    Only the OpenRouter shape is recognised: entry["pricing"] with "prompt"
    / "completion" in USD per token (strings or numbers). Both legs must
    parse to finite, non-negative numbers — a half price is never guessed.
    "0"/0 on both legs is a genuinely free model (e.g. OpenRouter :free
    variants). Anything else (plain OpenAI shape, missing or malformed
    pricing) yields None so the caller falls back to the built-in table.
    """
    if not isinstance(entry, dict):
        return None
    pricing = entry.get("pricing")
    if not isinstance(pricing, dict):
        return None
    try:
        pin = float(pricing["prompt"]) * 1_000_000
        pout = float(pricing["completion"]) * 1_000_000
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(pin) and math.isfinite(pout)) or pin < 0 or pout < 0:
        return None
    return (pin, pout)


def _price_entries(mapping: dict | None) -> list[tuple[str, float, float]]:
    """Normalise a price mapping to [(lowercased key, in, out)] rows.

    Values may be {"input": .., "output": ..} mappings (manual overrides
    from the config) or (input, output) tuples (vendor-reported prices).
    Malformed or negative rows are dropped, never guessed.
    """
    out: list[tuple[str, float, float]] = []
    for key, val in (mapping or {}).items():
        try:
            if isinstance(val, dict):
                pin, pout = float(val["input"]), float(val["output"])
            else:
                pin, pout = float(val[0]), float(val[1])
        except (TypeError, ValueError, KeyError, IndexError):
            continue
        if pin < 0 or pout < 0:
            continue
        out.append((str(key).lower(), pin, pout))
    return out


def _candidates(model: str) -> list[str]:
    m = (model or "").lower()
    parts = [m, m.rsplit("/", 1)[-1]] if "/" in m else [m]
    return parts


def price_for(model: str | None, overrides: dict | None = None,
              auto: dict | None = None) -> tuple[float, float] | None:
    """(input, output) USD per 1M tokens for ``model``, or None when unknown.

    Priority: manual overrides (explicit user intent) > vendor-reported
    prices harvested from /models lists > built-in table. Within one tier
    the longest substring match wins.
    """
    if not model:
        return None
    # Manual overrides win as a tier; within a tier the longest substring wins.
    for sources in (_price_entries(overrides), _price_entries(auto),
                    DEFAULT_PRICES):
        best: tuple[int, float, float] | None = None
        for cand in _candidates(model):
            for sub, pin, pout in sources:
                if sub and sub in cand and (best is None or len(sub) > best[0]):
                    best = (len(sub), pin, pout)
        if best is not None:
            return best[1], best[2]
    return None


def call_cost(model: str | None, input_tokens: int, output_tokens: int,
              overrides: dict | None = None,
              auto: dict | None = None) -> float | None:
    price = price_for(model, overrides, auto)
    if price is None:
        return None
    pin, pout = price
    return (max(0, input_tokens or 0) * pin + max(0, output_tokens or 0) * pout) / 1_000_000
