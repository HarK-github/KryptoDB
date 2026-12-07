"""Recent-chat window, pronoun handling and time words in the agent."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from kryptodb.agent_runtime.langgraph.graph import (
    AgentState,
    create_extraction_node,
    create_intent_classifier_node,
    create_reasoning_node,
    create_recall_node,
    time_filters,
)
from kryptodb.core.memory.conversation import copied_from_context, is_pronoun, recent_turns, replace_pronouns
from kryptodb.core.memory.delta_extractor import FactExtractionPatch, FactItem, extract_state_deltas
from kryptodb.core.memory.turn_analysis import (
    AnalyzedSegment,
    LLMTurnAnalyzer,
    MentionedEntity,
    PronounCandidates,
    PronounCandidatesResult,
    SegmentType,
    TurnAnalysisResult,
)
from kryptodb.core.memory.write_policy import WritePolicyViolation, validate_proposal
from kryptodb.core.retrieval.memory_context import format_injected_memory_context
from kryptodb.core.retrieval.time_range import describe_calendar, parse_time_range

CHAT = [
    HumanMessage(content="Alice manages Bob."),
    AIMessage(content="", tool_calls=[{"name": "query_memory_tool", "args": {}, "id": "c1"}]),
    ToolMessage(content="{}", tool_call_id="c1"),
    AIMessage(content="Noted."),
]


# ── Recent turns ─────────────────────────────────────────────────────────────


def test_recent_turns_hold_only_what_was_said_before_the_current_message():
    window = recent_turns([*CHAT, HumanMessage(content="Hi"), AIMessage(content="later")], current="Hi")
    assert window.turns == [("user", "Alice manages Bob."), ("assistant", "Noted.")]
    assert not window.omitted


def test_recent_turns_are_limited_by_count_and_length():
    chat = [m for i in range(4) for m in (HumanMessage(content=f"q{i}"), AIMessage(content=f"a{i}"))]
    by_count = recent_turns(chat, max_turns=2)
    assert [t for _, t in by_count.turns] == ["q2", "a2", "q3", "a3"] and by_count.omitted
    by_length = recent_turns(chat, max_chars=5)
    assert [t for _, t in by_length.turns] == ["q3", "a3"] and by_length.omitted
    assert recent_turns(chat, max_turns=0).turns == []


def test_the_model_sees_the_recent_conversation_when_it_answers():
    llm = MagicMock()
    llm.invoke.return_value = AIMessage(content="You said Alice manages Bob.")
    question = "What did I say first?"
    create_reasoning_node(llm)(
        AgentState(intent="inquiry", inquiry_text=question, messages=[*CHAT, HumanMessage(content=question)])
    )
    system, *chat = llm.invoke.call_args.args[0]
    assert isinstance(system, SystemMessage)
    assert [(m.type, m.content) for m in chat] == [
        ("human", "Alice manages Bob."), ("ai", "Noted."), ("human", question),
    ]


# ── Pronouns ─────────────────────────────────────────────────────────────────


def _analyzer(*entities, segment="She lives in Paris.", kind=SegmentType.STATEMENT, durable=True):
    analyzer = MagicMock()
    analyzer.analyze_turn.return_value = TurnAnalysisResult(
        segments=[AnalyzedSegment(text=segment, type=kind, durable=durable)], mentioned_entities=list(entities)
    )
    return analyzer


def _extractor(*facts):
    llm = MagicMock()
    llm.with_structured_output.return_value.invoke.return_value = FactExtractionPatch(facts=list(facts))
    return llm


def test_the_extractor_is_given_the_conversation():
    llm = _extractor(FactItem(subject="Alice", predicate="LIVES_IN", obj="Paris", quote="She lives in Paris."))
    text = "She lives in Paris."
    result = create_extraction_node(llm)(
        AgentState(user_scope="default", info_text=text, messages=[*CHAT, HumanMessage(content=text)])
    )
    prompt = llm.with_structured_output.return_value.invoke.call_args.args[0][-1].content
    assert "User: Alice manages Bob." in prompt
    assert [(f["subject"], f["obj"]) for f in result["pending_facts"]] == [("Alice", "Paris")]


def test_an_old_fact_from_the_conversation_is_not_saved_again():
    llm = _extractor(
        FactItem(subject="Alice", predicate="LIVES_IN", obj="Paris"),
        FactItem(subject="Alice", predicate="LIVES_IN", obj="Berlin"),
    )
    text = "Alice now lives in Berlin."
    result = create_extraction_node(llm)(AgentState(
        user_scope="default", info_text=text,
        messages=[HumanMessage(content="Alice lives in Paris."), HumanMessage(content=text)],
    ))
    assert [f["obj"] for f in result["pending_facts"]] == ["Berlin"]


@pytest.mark.parametrize(
    ("subject", "obj", "statement", "copied"),
    [
        ("Alice", "Bob", "She manages him.", False),
        ("Falcon", "Friday", "Move the review to Friday.", False),
        ("User", "tea", "I prefer tea.", False),
        ("Alice", "vegetarian", "Alice eats no meat.", False),
        ("Alice", "Paris", "She now lives in Berlin.", True),
        ("Alice", "2026-12-14 to 2026-12-20", "Alice is on leave all next week.", False),
    ],
)
def test_copied_from_context(subject, obj, statement, copied):
    assert copied_from_context(subject, obj, statement, ["User: Alice lives in Paris with Bob. Falcon. Go to work."]) is copied


def test_an_unclear_pronoun_is_not_stored_and_the_reply_asks():
    unclear = MentionedEntity(surface="She", resolved_to=None, resolution="unresolved")
    message = HumanMessage(content="She lives in Paris.")
    update = create_intent_classifier_node(analyzer=_analyzer(unclear, durable=False))(AgentState(messages=[message]))
    assert update["references"] == {"she": None}
    assert not update["should_store_memory"] and update["info_text"] is None

    llm = MagicMock()
    llm.invoke.return_value = AIMessage(content="Who is she?")
    reply = create_reasoning_node(llm)(AgentState(**{**update, "messages": [message]}))
    assert reply["final_response"] == "Who is she?"
    assert "unclear who or what these words mean: she" in llm.invoke.call_args.args[0][0].content


@pytest.mark.parametrize("candidates, expected", [
    (["Ingrid"], "Ingrid"),
    (["Ingrid", "Petra"], None),
    ([], None),
    (["Zelda"], None),  # named nowhere in the conversation
    (["they"], None),
])
def test_an_unclear_pronoun_is_rechecked_and_resolved_only_if_one_name_fits(candidates, expected):
    text = "She opens at six."
    first = TurnAnalysisResult(
        segments=[AnalyzedSegment(text=text, type=SegmentType.STATEMENT, durable=False)],
        mentioned_entities=[MentionedEntity(surface="She", resolved_to=None, resolution="unresolved")],
    )
    second = PronounCandidatesResult(pronouns=[PronounCandidates(pronoun="she", candidates=candidates)])
    llm = MagicMock()
    llm.with_structured_output.side_effect = lambda schema: MagicMock(
        invoke=MagicMock(return_value=first if schema is TurnAnalysisResult else second)
    )
    chat = [HumanMessage(content="Ingrid and Petra run the bakery."), AIMessage(content="Noted.")]
    result = LLMTurnAnalyzer(llm=llm).analyze_turn(text, [*chat, HumanMessage(content=text)])
    assert result.mentioned_entities[0].resolved_to == expected
    assert result.segments[0].durable is (expected is not None)


def test_forgetting_works_with_a_pronoun():
    text = "Forget that she lives in Paris."
    alice = MentionedEntity(surface="she", resolved_to="Alice", resolution="coreference")
    analyzer = _analyzer(alice, segment=text, kind=SegmentType.RETRACTION, durable=False)
    message = HumanMessage(content=text)
    update = create_intent_classifier_node(analyzer=analyzer)(AgentState(messages=[message]))
    fact = {"id": "f1", "subject": "Alice", "predicate": "LIVES_IN", "object": "Paris", "scope": "default"}
    result = create_extraction_node()(AgentState(**{**update, "messages": [message], "recalled_facts": [fact]}))
    assert [f["fact_id"] for f in result["pending_facts"]] == ["f1"]


def test_pronouns_are_never_accepted_as_names():
    for subject, obj in (("She", "Paris"), ("Alice", "him"), ("it", "Redis")):
        with pytest.raises(WritePolicyViolation, match="Use the name"):
            validate_proposal(subject, "LIVES_IN", obj)
    validate_proposal("IT", "USES", "Redis")
    assert not is_pronoun("Sheila")
    assert replace_pronouns("he and the theatre", {"he": "Bob"}) == "Bob and the theatre"


# ── Time words ───────────────────────────────────────────────────────────────

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 12, 7, 12, 43, tzinfo=IST)  # a Monday


@pytest.mark.parametrize(
    ("text", "since", "until"),
    [
        ("What did I say yesterday?", "2026-12-06", "2026-12-07"),
        ("the day before yesterday", "2026-12-05", "2026-12-06"),
        ("earlier today", "2026-12-07", "2026-12-08"),
        ("last Tuesday", "2026-12-01", "2026-12-02"),
        ("last Monday", "2026-11-30", "2026-12-01"),
        ("on Monday", "2026-12-07", "2026-12-08"),
        ("last week", "2026-11-30", "2026-12-07"),
        ("this month", "2026-12-01", "2027-01-01"),
        ("12 months ago", "2025-12-01", "2026-01-01"),
        ("three days ago", "2026-12-04", "2026-12-05"),
        ("last year", "2025-01-01", "2026-01-01"),
        ("in March", "2026-03-01", "2026-04-01"),
        ("between 2026-11-02 and 2026-11-04", "2026-11-02", "2026-11-05"),
    ],
)
def test_time_words_become_calendar_ranges(text, since, until):
    found = parse_time_range(text, NOW)
    assert found.since == datetime.fromisoformat(since).replace(tzinfo=IST)
    assert found.until == datetime.fromisoformat(until).replace(tzinfo=IST)


def test_rolling_and_open_ranges():
    assert parse_time_range("in the last 2 hours", NOW).since == NOW - timedelta(hours=2)
    since_tuesday = parse_time_range("since Tuesday", NOW)
    assert (since_tuesday.since.day, since_tuesday.until) == (1, NOW)


@pytest.mark.parametrize("text", ["Where does Alice live?", "Who may I ask?", "on 2026-02-31", "2030-01-01", "Is Friday here?"])
def test_text_without_a_past_period_gives_no_range(text):
    assert parse_time_range(text, NOW) is None


def test_saved_then_and_true_then_are_searched_differently():
    assert set(time_filters("What did I tell you yesterday?")) == {"recorded_since", "recorded_until"}
    for question in ("Where did Alice live last week?", "Where did Alice previously live?"):
        assert time_filters(question) == {"include_superseded": True}
    for question in ("Where does Alice live?", "Where is Alice today?", ""):
        assert time_filters(question) == {}


def test_time_filters_survive_the_models_keyword_choice():
    llm = MagicMock()
    llm.bind_tools.return_value.invoke.return_value = AIMessage(
        content="",
        tool_calls=[{"name": "query_memory_tool", "args": {"query": "Alice", "recorded_since": "1999"}, "id": "c1"}],
    )
    question = "Where did Alice previously live?"
    update = create_recall_node(llm)(
        AgentState(intent="inquiry", inquiry_text=question, messages=[HumanMessage(content=question)])
    )
    searches = [call["args"] for call in update["messages"][0].tool_calls]
    assert [args["query"] for args in searches] == ["Alice", question]
    assert all(args["include_superseded"] is True and "recorded_since" not in args for args in searches)


@pytest.mark.parametrize("message, references, queries", [
    ("Where does she work?", {"she": "Alice"}, ["keywords", "Where does Alice work?"]),
    ("What did I tell you yesterday?", {}, ["keywords"]),
])
def test_the_question_itself_is_searched_too(message, references, queries):
    llm = MagicMock()
    llm.bind_tools.return_value.invoke.return_value = AIMessage(
        content="", tool_calls=[{"name": "query_memory_tool", "args": {"query": "keywords"}, "id": "c1"}]
    )
    update = create_recall_node(llm)(AgentState(
        intent="inquiry", inquiry_text=message, references=references, messages=[HumanMessage(content=message)]
    ))
    assert [call["args"]["query"] for call in update["messages"][0].tool_calls] == queries


def test_both_searches_reach_the_prompt():
    def result(call_id, *names):
        facts = [{"id": n, "subject": n, "predicate": "KNOWS", "object": "Bob"} for n in names]
        return ToolMessage(content=json.dumps({"status": "ok", "facts": facts}), name="query_memory_tool", tool_call_id=call_id)

    update = create_recall_node()(AgentState(
        messages=[HumanMessage(content="Who?"), result("c1", "a", "b", "c"), result("c2", "x", "b")]
    ))
    assert [f["id"] for f in update["recalled_facts"]] == ["a", "x", "b", "c"]


@pytest.mark.parametrize("count", [0, 1, 10])
def test_the_model_is_told_what_a_question_about_a_period_covers(count):
    facts = [{"id": f"f{i}", "subject": "Alice", "predicate": "KNOWS", "object": f"P{i}"} for i in range(count)]
    llm = MagicMock()
    llm.invoke.return_value = AIMessage(content="ok")
    question = "What did I tell you yesterday?"
    create_reasoning_node(llm)(AgentState(
        intent="inquiry", inquiry_text=question, messages=[HumanMessage(content=question)], recalled_facts=facts
    ))
    prompt = llm.invoke.call_args.args[0][0].content
    assert "across all conversations" in prompt
    assert ("No memories were recorded in it" in prompt) is not bool(facts)
    assert ("more may have been recorded" in prompt) is (len(facts) > 1)


# ── Extraction and prompt rules ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("subject", "predicate", "obj", "quote", "stored_as"),
    [
        ("Bob", "MIGRATED_TO", "Berlin", "Bob moved to Berlin.", "LIVES_IN"),
        ("bob", "RELOCATED_TO", "Berlin", "bob relocated to Berlin.", "LIVES_IN"),
        ("Bob", "MEMBER_OF", "Marketing", "Bob moved to marketing.", "MEMBER_OF"),
        ("Bob", "USES", "Linux", "Bob uses Linux.", "USES"),
        ("Billing", "MIGRATED_TO", "Postgres 16", "Billing moved to Postgres 16.", "RUNS"),
        ("Billing", "UPGRADED_TO", "Redis 8", "Billing upgraded to Redis 8.", "RUNS"),
    ],
)
def test_only_people_with_a_home_change_it_by_moving(subject, predicate, obj, quote, stored_as):
    llm = _extractor(FactItem(subject=subject, predicate=predicate, obj=obj, quote=quote))
    home = {"subject": "Bob", "predicate": "LIVES_IN", "object": "Paris"}
    [mutation] = extract_state_deltas(quote, active_entity_state=[home], llm=llm)
    assert mutation.predicate == stored_as


def test_the_extractor_gets_the_dates_for_temporary_states():
    assert describe_calendar(NOW) == (
        "Today is Monday 2026-12-07. Last week was 2026-11-30 to 2026-12-06, "
        "this week is 2026-12-07 to 2026-12-13, next week is 2026-12-14 to 2026-12-20."
    )
    llm = _extractor(FactItem(subject="Priya", predicate="ON_LEAVE", obj="2026-12-14 to 2026-12-20"))
    extract_state_deltas("Priya is on leave all next week.", llm=llm)
    prompt = llm.with_structured_output.return_value.invoke.call_args.args[0][0].content
    assert "next week is" in prompt and "Temporary States" in prompt


@pytest.mark.parametrize("facts", [[], [{"subject": "Bob", "predicate": "LIVES_IN", "object": "Berlin"}]])
def test_memory_rules_allow_general_requests_and_hold_no_quotable_refusal(facts):
    block = format_injected_memory_context(facts)
    assert "creative writing or general knowledge, are answered normally" in block
    assert "Never guess or invent" in block
    assert "ask the user" not in block


def test_superseded_memories_are_explained_to_the_model():
    current = {"subject": "Bob", "predicate": "LIVES_IN", "object": "Berlin", "status": "active"}
    old = {**current, "object": "Paris", "status": "superseded", "summary": "[superseded] Bob LIVES_IN Paris"}
    assert "were true until" in format_injected_memory_context([current, old])
    assert "were true until" not in format_injected_memory_context([current])


@pytest.mark.parametrize("surface, text, saved", [
    ("I", "I'm on leave tomorrow.", True),
    ("my flight", "Remember, my flight is at 6.", True),
    ("She", "She is on leave tomorrow.", False),
    ("the service", "Remember, the service is down.", False),
])
def test_the_speaker_is_never_unclear(surface, text, saved):
    result = TurnAnalysisResult(
        segments=[AnalyzedSegment(text=text, type=SegmentType.STATEMENT, durable=True)],
        mentioned_entities=[MentionedEntity(surface=surface, resolved_to=None, resolution="unresolved")],
    )
    assert LLMTurnAnalyzer()._enforce_safety_rules(result, text).segments[0].durable is saved
