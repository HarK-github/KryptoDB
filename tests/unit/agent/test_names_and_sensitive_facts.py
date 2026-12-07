"""Chat behaviour around names, replaced facts, credentials and health facts."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage

from kryptodb.agent_runtime.langgraph.facts import find_retraction_targets
from kryptodb.agent_runtime.langgraph.graph import AgentState, create_extraction_node
from kryptodb.agent_runtime.langgraph.name_questions import _Replies, read_answers
from kryptodb.core.identity.authentication import authenticator
from kryptodb.core.memory.delta_extractor import FactExtractionPatch, FactItem, extract_state_deltas
from kryptodb.core.memory.entity_names import is_speaker
from kryptodb.daemon.app import app

client = TestClient(app)
BOB = {"name": "Bob", "options": ["Bob Smith"], "scope": "default", "text": "Is Bob the same as Bob Smith?"}
WHICH = {"name": "Bob", "options": ["Bob Smith", "Bob Jones"], "scope": "default", "text": "Who do you mean by Bob?"}


class Llm:
    """Returns a fixed structured answer and records what it was asked."""

    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    def with_structured_output(self, schema):
        return SimpleNamespace(invoke=lambda messages: self.prompts.append(messages[-1].content) or self.answer)


@pytest.fixture
def chat():
    key, thread = f"kdb-{uuid.uuid4().hex}", uuid.uuid4().hex
    authenticator.register_agent_key(api_key=key, agent_id="Names-Agent", scopes=["default"], tenant_id="acme")

    def send(message):
        res = client.post("/agent/chat", json={"thread_id": thread, "agent_id": "Names-Agent", "message": message},
                          headers={"Authorization": f"Bearer {key}"})
        assert res.status_code == 200, res.text
        return res.json()

    send.thread = thread
    return send


def posted(daemon, path="/v1/memory/propose"):
    return [r.json for r in daemon.requests if r.path == path]


# ── Questions about names ────────────────────────────────────────────────────


def test_the_question_is_asked_and_the_answer_recorded(memory_daemon, chat):
    memory_daemon.name_question = BOB
    first = chat("Remember that Bob likes tea")
    assert first["agent_response"].endswith(BOB["text"])
    assert [(e["event_type"], e["detail"]) for e in first["system_events"]][-1] == ("MEMORY_QUESTION", BOB["text"])
    sent = posted(memory_daemon)[0]
    assert sent["session_id"] == chat.thread and sent["conversation"] == "User: Remember that Bob likes tea"

    answer = chat("yes")
    assert posted(memory_daemon, "/v1/memory/names") == [
        {"name": "Bob", "options": ["Bob Smith"], "same_as": "Bob Smith", "scope": "default", "session_id": chat.thread}]
    assert "Bob is Bob Smith (recorded)" in answer["agent_response"] and len(posted(memory_daemon)) == 1
    chat("yes")  # no longer an answer
    assert len(posted(memory_daemon, "/v1/memory/names")) == 1


def test_another_subject_leaves_the_question_unanswered(memory_daemon, chat):
    memory_daemon.name_question = BOB
    chat("Remember that Bob likes tea")
    memory_daemon.name_question = None
    chat("Remember that Alice manages Dana")
    assert posted(memory_daemon, "/v1/memory/names") == [] and posted(memory_daemon)[-1]["subject"] == "Alice"


@pytest.mark.parametrize("message, reply, expected, rest", [
    ("The one from billing, Jones. He also likes chess.",
     {"replies": [{"question": 1, "answered": True, "option": 2}], "rest": "He also likes chess."}, ["Bob Jones"], "He also likes chess."),
    ("Neither", {"replies": [{"question": 1, "answered": True, "option": None}]}, [None], ""),
    ("No idea", {"replies": [{"question": 1, "answered": False}], "rest": ""}, [], "No idea"),
    ("Jones", {"replies": [{"question": 1, "answered": True, "option": 5}]}, [], "Jones"),
    ("Jones", {"replies": [{"question": 1, "answered": True, "option": 2}], "rest": "invented"}, ["Bob Jones"], "Jones"),
])
def test_reading_an_answer(message, reply, expected, rest):
    answers, remaining = read_answers(Llm(_Replies.model_validate(reply)), [WHICH], message)
    assert ([a.same_as for a in answers], remaining) == (expected, rest)


def test_reading_an_answer_without_a_model():
    assert read_answers(None, [BOB], "Yes!")[0][0].same_as == "Bob Smith"
    assert read_answers(None, [BOB], "no")[0][0].same_as is None
    assert read_answers(None, [WHICH], "bob jones")[0][0].same_as == "Bob Jones"
    assert read_answers(None, [WHICH], "yes") == ([], "yes")


# ── What the model says about a fact ─────────────────────────────────────────

KNOWN = [{"id": "f1", "subject": "User", "predicate": "USES", "object": "Python", "scope": "default"},
         {"id": "f2", "subject": "User", "predicate": "USES", "object": "Docker", "scope": "default"}]


def extract(text, known=(), **item):
    llm = Llm(FactExtractionPatch(facts=[FactItem(**{"subject": "User", "predicate": "USES", "obj": "Go", **item})]))
    (mutation,) = extract_state_deltas(text, active_entity_state=list(known), llm=llm)
    return mutation, llm.prompts[0]


def test_a_stated_change_replaces_the_known_fact():
    mutation, prompt = extract("I switched from Python to Go.", KNOWN, replaces=1, replaces_because="switched from Python")
    assert (mutation.action.value, mutation.supersedes_fact_id, mutation.old_obj) == ("SUPERSEDE", "f1", "Python")
    assert "1. User USES Python\n2. User USES Docker" in prompt


@pytest.mark.parametrize("claim", [
    {"replaces": 1}, {"replaces": 1, "replaces_because": "stopped using Python"}, {"replaces": 7, "replaces_because": "I use Go"},
])
def test_nothing_is_replaced_unless_the_message_says_so(claim):
    mutation, _ = extract("I use Go.", KNOWN, **claim)
    assert mutation.supersedes_fact_id is None and mutation.action.value == "ADD"


def test_two_names_for_one_thing():
    mutation, _ = extract("Bob is Robert's nickname.", subject="Robert", predicate="IS", obj="Bob", same_entity=True)
    assert mutation.predicate == "ALSO_KNOWN_AS"
    mutation, _ = extract("My name is Harshit.", predicate="HAS_NAME", obj="Harshit", same_entity=True)
    assert mutation.predicate == "HAS_NAME"


@pytest.mark.parametrize("text, subject, obj, expected", [
    ("I live in Pune.", "Harsh", "Pune", "User"),
    ("I gave my dog a toy.", "Bruno", "toy", "Bruno"),
    ("My dog loves walks.", "Bruno", "walks", "Bruno"),
    ("Harsh lives in Pune, I think.", "Harsh", "Pune", "Harsh"),
    ("I think she lives in Pune.", "Meera", "Pune", "Meera"),
])
def test_the_speaker_is_the_user_even_if_their_name_is_known(text, subject, obj, expected):
    fact = FactItem(subject=subject, predicate="HAS", obj=obj)
    history = ["User: I'm Harsh. My sister is Meera, my dog is Bruno."]
    (mutation,) = extract_state_deltas(text, llm=Llm(FactExtractionPatch(facts=[fact])), recent_history=history)
    assert (mutation.subject, mutation.predicate, mutation.obj) == (expected, "HAS", obj)


@pytest.mark.parametrize("quote, expected", [
    ("I also use ... Postgres", "I also use Docker and Postgres"),
    ("use … Postgres", "use Docker and Postgres"),
    ("I also use Postgres", "I also use Docker and Postgres"),
    ("Docker and Postgres", "Docker and Postgres"),
    ("Postgres", "Postgres"),
    ("Postgres ... Docker", "Postgres ... Docker"),
    ("I also use ... MySQL", "I also use ... MySQL"),
])
def test_a_shortened_quote_becomes_the_words_of_the_message(quote, expected):
    mutation, _ = extract("I also use Docker and Postgres", obj="Postgres", quote=quote)
    assert mutation.quote == expected


def test_the_reply_says_what_was_not_saved_or_removed(memory_daemon, chat):
    memory_daemon.fail_with = 500
    assert chat("Remember that Alice manages Bob")["agent_response"].endswith("Not saved: Alice manages Bob.")
    assert "Nothing was removed from memory: no stored fact matches." in chat("forget that I hate tea")["agent_response"]


def test_a_note_can_be_forgotten():
    note = {"id": "n1", "subject": "daily", "predicate": "STORED_FACT", "object": "I hate mushrooms"}
    assert find_retraction_targets("forget that I hate mushrooms", [note]) == [note]
    assert find_retraction_targets("forget that I hate tomatoes", [note]) == []


def test_we_is_not_a_name():
    assert is_speaker("We") and not is_speaker("US")


def test_uses_without_a_model():
    assert [m.predicate for m in extract_state_deltas("Dana uses Docker")] == ["USES"]


# ── Sensitive facts ──────────────────────────────────────────────────────────


def test_a_password_is_not_saved_or_repeated(memory_daemon, chat):
    data = chat("Remember that my wifi password is swordfish")
    assert posted(memory_daemon) == []
    assert "swordfish" not in data["agent_response"] + str(data["system_events"])
    assert "never stored" in data["system_events"][0]["detail"]


def test_a_secret_is_recognised_however_the_model_files_it():
    state = AgentState(messages=[HumanMessage(content="The door code thing: PIN: 4821")], user_scope="default")
    fact = FactItem(subject="Door", predicate="OPENS_WITH", obj="4821", quote="PIN: 4821")
    result = create_extraction_node(Llm(FactExtractionPatch(facts=[fact])))(state)
    assert result["pending_facts"] == [] and "4821" not in str(result["system_events"])


def test_a_health_fact_waits_for_approval(memory_daemon, chat):
    assert chat("Remember that Dana is allergic to peanuts")["status"] == "pending_approval"
    assert posted(memory_daemon) == []
    done = client.post("/agent/approve", json={"thread_id": chat.thread, "approved": True},
                       headers={"Authorization": "Bearer test-admin-key"}).json()
    (sent,) = posted(memory_daemon)
    assert sent["approved"] and sent["sensitivity"] == "health" and done["system_events"][0]["status"] == "SUCCESS"
