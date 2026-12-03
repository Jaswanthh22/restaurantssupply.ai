"""Token estimation and chunking (Phase 10).

Estimates are needed BEFORE a call (does it fit the context window and the budget?). About 4 English characters
make one token; Indian scripts need more tokens per character. The ledger uses the providers' real counts."""
from __future__ import annotations

import math


def est_tokens(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    other = len(text) - ascii_chars  # Indic scripts cost more tokens per character
    return max(1, math.ceil(ascii_chars / 4 + other / 1.5))


def chars_for(text: str, tokens: int) -> int:
    """How many characters of this particular text fit in `tokens`."""
    return max(1, int(tokens * len(text) / max(1, est_tokens(text))))


def chunk_text(text: str, max_tokens: int) -> list[str]:
    """Greedy line-based chunks, each at most max_tokens (hard-splits over-long lines)."""
    chunks: list[str] = []
    cur: list[str] = []
    cur_tokens = 0
    for line in text.split("\n"):
        width = max_tokens * 4 if line.isascii() else max(1, int(max_tokens * 1.5))
        pieces = [line[i:i + width] for i in range(0, len(line), width)] or [""]
        for piece in pieces:
            t = est_tokens(piece) + 1
            if cur and cur_tokens + t > max_tokens:
                chunks.append("\n".join(cur))
                cur, cur_tokens = [], 0
            cur.append(piece)
            cur_tokens += t
    if cur:
        chunks.append("\n".join(cur))
    return chunks
