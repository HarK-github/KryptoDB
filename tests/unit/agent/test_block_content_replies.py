"""Models such as Gemini reply with a list of content blocks instead of a string."""

from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from kryptodb.agent_runtime.langgraph.graph import AgentState, create_reasoning_node
from kryptodb.core.message_text import message_text

BLOCKS = [
    {"type": "thinking", "thinking": "hidden"},
    {"type": "text", "text": "Alice manages ", "extras": {"signature": "c2ln"}},
    {"type": "text", "text": "Bob."},
]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (AIMessage(content="plain"), "plain"),
        (AIMessage(content=BLOCKS), "Alice manages Bob."),
        (BLOCKS, "Alice manages Bob."),
        (["a", "b"], "ab"),
        (None, ""),
    ],
)
def test_message_text(message, expected):
    assert message_text(message) == expected


def _reason(reply):
    llm = MagicMock()
    llm.invoke.return_value = reply
    state = AgentState(
        agent_id="a",
        user_scope="default",
        intent="inquiry",
        inquiry_text="Who does Alice manage?",
        messages=[HumanMessage(content="Who does Alice manage?")],
    )
    update = create_reasoning_node(llm)(state)
    llm.invoke.assert_called_once()
    AgentState(**{**state.model_dump(), **update})  # the 500 came from this validation
    return update


def test_block_reply_becomes_a_plain_answer():
    update = _reason(AIMessage(content=BLOCKS))
    assert update["final_response"] == update["reasoning_output"] == "Alice manages Bob."
    assert update["messages"][0].content == "Alice manages Bob."


def test_reply_without_text_falls_back_to_the_stored_facts():
    update = _reason(AIMessage(content=[{"type": "thinking", "thinking": "hidden"}]))
    assert "don't have anything stored" in update["final_response"]
