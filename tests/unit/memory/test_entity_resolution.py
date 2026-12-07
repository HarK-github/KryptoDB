"""How names in new facts are matched to stored entities, with a scripted judge."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from kryptodb.core.context import RequestContext
from kryptodb.core.memory.entity_resolution import EntityResolver
from kryptodb.core.memory.memory_service import MemoryService
from kryptodb.core.memory.name_judge import LLMNameJudge, NameCandidate, NameJudgeAnswer, NameJudgement, Verdict
from tests.fakes import FakeEntityNames, FakeMemoryStore


class Memory:
    def __init__(self, similarities=None):
        self.store = FakeMemoryStore()
        self.asked = []  # (name, conversation, {candidate: facts})
        self.answer = None  # what the judge says; None as if no model were available
        self.service = MemoryService(store=self.store, entity_resolver=EntityResolver(
            self.store, FakeEntityNames(self.store, similarities), judge=self._judge
        ))

    def _judge(self, name, fact, conversation, candidates):
        self.asked.append((name, conversation, {c.name: c.facts for c in candidates}))
        return self.answer(candidates) if callable(self.answer) else self.answer

    def context(self, *scopes):
        return RequestContext.create(tenant_id="t", agent_id="a", active_scopes=scopes or ("default",))

    def save(self, s, p, o, scope="default", **kwargs):
        return self.service.propose_memory(s, p, o, self.context("default", "hr"), scope=scope, **kwargs)

    def facts(self):
        return {(f.subject, f.predicate, f.object) for f in self.store.facts.values() if f.status.value == "active"}


def same(name, always=False):
    return NameJudgement(Verdict.SAME, entity=name, always=always)


def unsure(*names):
    return NameJudgement(Verdict.UNSURE, possible=list(names))


DIFFERENT = NameJudgement(Verdict.DIFFERENT)


@pytest.fixture
def memory():
    return Memory()


def test_spelling_variants_need_no_judge(memory):
    memory.save("Checkout API", "OWNED_BY", "Alice")
    for name in ("the Checkout API", "Checkout-API", "checkout api"):
        assert memory.save(name, "DEPENDS_ON", "Redis").subject == "Checkout API"
    assert memory.save("Alice", "WORKS_FOR", "Acme Inc.").object == "Acme Inc."
    assert memory.save("Dana", "WORKS_FOR", "Acme").object == "Acme Inc."
    assert memory.asked == []


def test_companies_with_different_endings_are_compared(memory):
    memory.save("Alice", "WORKS_FOR", "Acme Inc.")
    memory.answer = DIFFERENT
    for _ in range(2):
        assert memory.save("Dana", "WORKS_FOR", "Acme Ltd.").object == "Acme Ltd."
    assert len(memory.asked) == 1


def test_versions_are_never_merged(memory):
    memory.answer = lambda candidates: pytest.fail("must not be compared")
    for name in ("Stripe-v2", "Stripe-v3", "Kubernetes 1.30", "Kubernetes 1.31"):
        assert memory.save(name, "OWNED_BY", "Alice").subject == name


def test_an_established_name_is_judged_once(memory):
    memory.save("PostgreSQL", "OWNED_BY", "Alice")
    memory.answer = same("PostgreSQL", always=True)
    first = memory.save("Postgres", "HOSTED_IN", "Frankfurt", session_id="c1", conversation="Our Postgres moved.")
    assert first.subject == "PostgreSQL" and first.metadata["subject_written"] == "Postgres"
    assert memory.asked == [("Postgres", "Our Postgres moved.", {"PostgreSQL": ["PostgreSQL owned by Alice"]})]
    assert memory.save("postgres", "DEPENDS_ON", "Vault", session_id="c2").subject == "PostgreSQL"
    assert len(memory.asked) == 1


def test_part_of_a_name_is_checked_once_per_chat_even_if_the_judge_calls_it_established(memory):
    memory.save("Bob Smith", "LEADS", "Billing")
    memory.answer = same("Bob Smith", always=True)
    for chat, asked in (("c1", 1), ("c1", 1), ("c2", 2)):
        assert memory.save("Bob", "LIKES", f"tea {chat} {asked}", session_id=chat).subject == "Bob Smith"
        assert len(memory.asked) == asked


def test_the_same_chat_is_checked_again_when_someone_else_comes_up(memory):
    memory.save("Bob Smith", "LEADS", "Billing")
    memory.save("Bob Jones", "LEADS", "Search")
    memory.answer = same("Bob Smith")
    memory.save("Bob", "LIKES", "tea", session_id="c", conversation="Bob Smith is here. Bob likes tea.")
    memory.answer = same("Bob Jones")
    saved = memory.save("Bob", "LIKES", "coffee", session_id="c", conversation="Bob Jones arrived. Bob likes coffee.")
    assert saved.subject == "Bob Jones"


def test_unsure_keeps_names_apart_and_asks_once(memory):
    memory.save("Bob Smith", "LEADS", "Billing")
    memory.answer = unsure("Bob Smith")
    first = memory.save("Bob", "LIKES", "tea", session_id="c")
    assert first.subject == "Bob"
    assert first.metadata["name_question"] == {
        "name": "Bob", "options": ["Bob Smith"], "scope": "default", "text": "Is Bob the same as Bob Smith?",
    }
    assert "name_question" not in memory.save("Bob", "LIKES", "coffee", session_id="c").metadata


def test_the_answer_moves_the_facts_and_is_remembered(memory):
    memory.save("Bob Smith", "LEADS", "Billing")
    memory.answer = unsure("Bob Smith")
    memory.save("Bob", "LIKES", "tea", session_id="c")
    memory.service.answer_name_question("Bob", ["Bob Smith"], "Bob Smith", memory.context(), session_id="c")
    assert ("Bob Smith", "LIKES", "tea") in memory.facts() and ("Bob Smith", "ALSO_KNOWN_AS", "Bob") in memory.facts()
    assert memory.save("Bob", "LIKES", "coffee", session_id="c").subject == "Bob Smith"
    assert len(memory.asked) == 1  # the user just said so


def test_if_several_fit_only_this_chat_is_moved(memory):
    memory.save("Bob Smith", "LEADS", "Billing")
    memory.save("Bob Jones", "LEADS", "Search")
    memory.answer = unsure("Bob Smith", "Bob Jones")
    question = memory.save("Bob", "LIKES", "tea", session_id="c1").metadata["name_question"]
    assert question["text"] == "Who or what do you mean by Bob: Bob Smith or Bob Jones, or none of them?"
    memory.save("Bob", "OWNS", "Boat", session_id="c2")
    memory.service.answer_name_question("Bob", question["options"], "Bob Jones", memory.context(), session_id="c1")
    assert {("Bob Jones", "LIKES", "tea"), ("Bob", "OWNS", "Boat")} <= memory.facts()


def test_a_wrong_merge_can_be_undone(memory):
    memory.save("Bob Smith", "LEADS", "Billing")
    memory.answer = same("Bob Smith")
    memory.save("Bob", "LIKES", "tea")
    memory.service.answer_name_question("Bob", ["Bob Smith"], None, memory.context())
    assert memory.facts() == {("Bob Smith", "LEADS", "Billing"), ("Bob", "LIKES", "tea")}
    assert memory.save("Bob", "LIKES", "coffee").subject == "Bob"


def test_a_stated_nickname_is_used_and_forgotten_again(memory):
    memory.save("Robert", "LEADS", "Billing")
    memory.save("Bob", "LIKES", "tea")
    alias = memory.save("Bob", "ALSO_KNOWN_AS", "Robert")
    assert ("Bob", "LEADS", "Billing") in memory.facts() and (alias.subject, alias.object) == ("Bob", "Robert")
    memory.answer = same("Bob")
    assert memory.save("Robert", "OWNS", "Boat", session_id="c").subject == "Bob"
    assert len(memory.asked) == 1  # a nickname is checked against the context
    memory.service.forget_memory(alias.id, memory.context())
    assert {("Robert", "LEADS", "Billing"), ("Robert", "OWNS", "Boat"), ("Bob", "LIKES", "tea")} == memory.facts()


def test_a_fuller_name_takes_over(memory):
    memory.save("Bob", "LIKES", "tea")
    memory.answer = same("Bob")
    assert memory.save("Bob Smith", "LEADS", "Billing").subject == "Bob Smith"
    assert ("Bob Smith", "LIKES", "tea") in memory.facts()


def test_without_a_judge_names_stay_apart_until_one_is_available(memory):
    memory.save("PostgreSQL", "OWNED_BY", "Alice")
    assert memory.save("Postgres", "HOSTED_IN", "Frankfurt").subject == "Postgres"
    memory.answer = same("PostgreSQL", always=True)
    assert memory.save("Postgres", "DEPENDS_ON", "Vault").subject == "PostgreSQL"
    assert ("PostgreSQL", "HOSTED_IN", "Frankfurt") in memory.facts()


def test_names_of_another_scope_are_not_considered(memory):
    memory.save("Bob Smith", "ON_LEAVE", "May", scope="hr")
    memory.answer = lambda candidates: pytest.fail("must not see the other scope")
    assert memory.save("Bob", "LIKES", "tea").subject == "Bob"


def test_names_close_in_meaning_are_compared():
    memory = Memory({frozenset(("acme payments", "acme billing")): 0.75})
    memory.save("Acme Billing", "OWNED_BY", "Alice")
    memory.answer = DIFFERENT
    memory.save("Acme Payments", "OWNED_BY", "Dana")
    assert memory.asked[0][0] == "Acme Payments"


def test_the_user_is_never_merged(memory):
    assert memory.save("I", "LIKES", "tea").subject == "User"
    with pytest.raises(ValueError, match="user's own name"):
        memory.save("User", "ALSO_KNOWN_AS", "Harshit")


def test_facts_saved_at_once_agree_on_a_new_name(memory):
    memory.save("PostgreSQL", "OWNED_BY", "Alice")
    memory.answer = same("PostgreSQL", always=True)
    with ThreadPoolExecutor(8) as pool:
        saved = list(pool.map(lambda i: memory.save("Postgres", "DEPENDS_ON", f"Thing{i}"), range(8)))
    assert {f.subject for f in saved} == {"PostgreSQL"} and len(memory.asked) == 1


def test_uses_keeps_several_values_and_a_switch_replaces_one(memory):
    python = memory.save("User", "USES", "Python")
    memory.save("User", "USES", "Docker")
    assert {("User", "USES", "Python"), ("User", "USES", "Docker")} <= memory.facts()
    memory.save("User", "USES", "Go", replaces=python.id)
    assert memory.facts() == {("User", "USES", "Docker"), ("User", "USES", "Go")}
    other = memory.save("Dana", "USES", "Vim")
    memory.save("User", "USES", "Emacs", replaces=other.id)  # about someone else, so it stays
    assert ("Dana", "USES", "Vim") in memory.facts()


def test_health_facts_need_approval_and_credentials_are_refused(memory):
    with pytest.raises(ValueError, match="health fact"):
        memory.save("Bob", "DIAGNOSED_WITH", "flu")
    with pytest.raises(ValueError, match="health fact"):
        memory.save("Bob", "HAS", "diabetes", sensitivity="health")
    assert memory.save("Bob", "DIAGNOSED_WITH", "flu", approved=True).object == "flu"
    for fact in (("User", "HAS_PASSWORD", "swordfish"), ("User", "STORED_FACT", "my card is 4111 1111 1111 1111")):
        with pytest.raises(ValueError, match="never stored"):
            memory.save(*fact, approved=True)
    with pytest.raises(ValueError, match="never stored"):
        memory.save("User", "OWNS", "Card", description="number 4111 1111 1111 1111")


def _judge(answer):
    llm = SimpleNamespace(with_structured_output=lambda schema: SimpleNamespace(invoke=lambda messages: answer))
    return LLMNameJudge(lambda: llm)("Bob", "Bob likes tea", None, [NameCandidate("Bob Smith"), NameCandidate("Bob Jones")])


def test_unclear_answers_of_the_model_count_as_unsure():
    assert _judge(NameJudgeAnswer(reasoning="", verdict="same", fitting=[2])).entity == "Bob Jones"
    for fitting in ([], [1, 2], [7]):
        result = _judge(NameJudgeAnswer(reasoning="", verdict="same", fitting=fitting))
        assert (result.verdict, result.possible) == (Verdict.UNSURE, ["Bob Smith", "Bob Jones"])
    assert not _judge(NameJudgeAnswer(reasoning="", verdict="same", fitting=[1], established=True, is_person=True)).always
    assert _judge("no structured answer") is None
    assert LLMNameJudge(lambda: None)("Bob", "", None, [NameCandidate("Bob Smith")]) is None
