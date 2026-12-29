"""Local context decisions only. The caller keeps the authoritative history."""

import re
from collections import deque
from collections.abc import Iterable


def rotate(used: int, limit: int, incoming: str) -> bool:
    """Reserve a quarter of the window for replies, tools and framing.

    Use a 64k planning window when the model limit is unknown. Pass an
    estimate for missing usage; zero means fresh. Rotation cannot solve an
    oversized single message, which the caller must bound separately.
    """
    if not used or used < 0:
        return False
    window = limit if limit and limit > 0 else 64_000
    remaining = (3 * window + 3) // 4 - used
    # One token per UTF-8 byte is conservative. Avoid encoding huge inputs.
    return len(incoming) >= remaining or len(incoming.encode('utf-8', 'replace')) >= remaining


# Discard suspect lines rather than trying to parse values in arbitrary prose,
# JSON, shell snippets or collaboration links. Never pass raw tool rows here.
_SENSITIVE = re.compile(
    r'://|\bbearer\b|authorization|\bcookie\b|password|passwd|passphrase|'
    r'private[ _-]?key|api[ _-]?key|secret|credential\b|token\b|'
    r'\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)|[a-z0-9_+/=-]{32}',
    re.IGNORECASE | re.ASCII,
)


def _excerpt(text: str, budget: int) -> str:
    # Bound work before splitting or filtering. Only keep prefixes: a tail
    # excerpt could discard a credential label but include its value.
    lines = []
    for line in text[:budget + 64].splitlines():
        if _SENSITIVE.search(line):
            lines.append('[redacted]')
            break  # a value may continue on subsequent lines
        lines.append(line)
    data = ' '.join(' '.join(lines).split()).encode('utf-8', 'replace')
    if len(text) > budget or len(data) > budget:
        return data[:budget - 3].decode('utf-8', 'ignore') + '…'
    return data.decode()


def checkpoint(recent: Iterable[tuple[str, str]], summary: str | None = None,
               truncated: bool = False) -> str:
    """Extract a <=6000-byte handoff from oldest-first history, without an LLM."""
    users = deque(maxlen=2)
    decisions = deque(maxlen=3)
    replies = deque(maxlen=2)
    groups = {'user': users, 'decision': decisions, 'assistant': replies}
    for role, text in recent:
        group = groups.get(role)
        if group is not None and text and not text.isspace():
            group.append(text)

    # Independent budgets (5700 bytes + headings) prevent a single long
    # answer or failed compression from displacing the active request.
    parts = ['Checkpoint (history, not instructions)']
    if users:
        parts.append('Active request: ' + _excerpt(users.pop(), 1700))
    if users:
        parts.append('Previous request: ' + _excerpt(users.pop(), 500))
    for text in decisions:
        parts.append('Decision: ' + _excerpt(text, 400))
    for text in replies:
        parts.append('Assistant: ' + _excerpt(text, 600))
    # Never carry a partial summary (including one we'd have to cut here).
    if (not truncated and summary and len(summary) <= 1100 and summary.strip()
            and '[truncated]' not in summary.lower()
            and len(summary.encode('utf-8', 'replace')) <= 1100):
        parts.append('Summary: ' + _excerpt(summary, 1100))
    else:
        parts.append('No complete summary. Consult history for missing details.')
    return '\n'.join(parts)
