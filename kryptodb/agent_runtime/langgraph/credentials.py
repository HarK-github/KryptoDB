"""Per-run identity for the agent's memory tools.

The daemon serves many principals from one process, so a run's credentials cannot live in
os.environ. They are held in a ContextVar, which LangGraph copies into its worker threads.
They are deliberately not part of AgentState or the run config: both are written to the
checkpoint database, and API keys must not be.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import FrozenSet, Iterator, Optional


@dataclass(frozen=True)
class AgentCredentials:
    api_key: str = field(repr=False)
    agent_id: str
    tenant_id: str
    scopes: FrozenSet[str]


_current: ContextVar[Optional[AgentCredentials]] = ContextVar("kryptodb_agent_credentials", default=None)


def current_credentials() -> Optional[AgentCredentials]:
    return _current.get()


@contextmanager
def use_credentials(credentials: AgentCredentials) -> Iterator[None]:
    """Binds credentials to the current thread/task for the duration of one graph run."""
    token = _current.set(credentials)
    try:
        yield
    finally:
        _current.reset(token)
