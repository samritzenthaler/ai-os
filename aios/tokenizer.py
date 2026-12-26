"""Token counting for context budgeting.

Uses the actual model tokenizer when a callable is supplied (for example the
llama.cpp ``/tokenize`` endpoint).  Otherwise a deliberately conservative
estimator is used so that context rotation happens *before* a real limit is
reached.
"""
from __future__ import annotations

import math
from typing import Any, Callable


DEFAULT_MESSAGE_OVERHEAD = 8
DEFAULT_REPLY_OVERHEAD = 3


class TokenCounter:
    """Counts tokens for plain text and chat messages.

    ``exact_fn(text) -> int`` is optional.  When it is present and works, its
    value is used; however the conservative estimate is never lower than
    ``chars / 4.5`` so a broken tokenizer cannot under-count wildly.
    """

    def __init__(self, exact_fn: Callable[[str], int] | None = None, chars_per_token: float = 3.0,
                 message_overhead: int = DEFAULT_MESSAGE_OVERHEAD):
        self.exact_fn = exact_fn
        self.chars_per_token = max(1.5, float(chars_per_token))
        self.message_overhead = message_overhead
        self._cache: dict[str, int] = {}

    def count_text(self, text: Any) -> int:
        if text is None:
            return 0
        if not isinstance(text, str):
            text = str(text)
        if not text:
            return 0
        cached = self._cache.get(text) if len(text) < 4096 else None
        if cached is not None:
            return cached
        conservative = max(1, math.ceil(len(text) / self.chars_per_token))
        result = conservative
        if self.exact_fn is not None:
            try:
                exact = int(self.exact_fn(text))
                if exact > 0:
                    floor = math.ceil(len(text) / 4.5)
                    result = max(1, exact, floor)
            except Exception:
                result = conservative
        if len(self._cache) < 2048 and len(text) < 4096:
            self._cache[text] = result
        return result

    def count_messages(self, messages: list[dict]) -> int:
        total = DEFAULT_REPLY_OVERHEAD
        for msg in messages or []:
            content = msg.get("content", "")
            total += self.message_overhead + self.count_text(content)
            if msg.get("name"):
                total += self.count_text(msg["name"]) + 1
        return total
