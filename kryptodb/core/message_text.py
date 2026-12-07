"""Plain text of chat messages, whichever content format the model provider uses."""

from __future__ import annotations

from typing import Any


def message_text(message: Any) -> str:
    """Returns the text of a message or of its raw content.

    Some providers (Gemini, for example) return a list of content blocks instead of a string.
    Blocks without text, such as signatures and reasoning, are left out.
    """
    content = getattr(message, "content", message)
    if content is None:
        return ""
    if not isinstance(content, (list, tuple)):
        return str(content)
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type", "text") == "text":
            parts.append(block.get("text") or "")
    return "".join(parts)
