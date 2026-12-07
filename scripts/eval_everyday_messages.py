"""Sends everyday chat messages to a running KryptoDB and reports what is saved, skipped or refused.

    uv run python scripts/eval_everyday_messages.py            # both sets, 65 messages
    uv run python scripts/eval_everyday_messages.py --set short

Use a throwaway database: each run writes facts to a new tenant ("everyday-...") and leaves them there.
KRYPTODB_E2E_URL selects the API (default http://localhost:8000). Needs KRYPTODB_ADMIN_API_KEY and a real
LLM_MODEL in the daemon. Read the printed facts too: the checks look only for key words.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx
from dotenv import dotenv_values

ENV = {**dotenv_values(Path(__file__).resolve().parents[1] / ".env"), **os.environ}
API = ENV.get("KRYPTODB_E2E_URL", "http://localhost:8000")

# (chat, message, expectation, words). Expectations:
#   save: for each of the words ("a|b" means either) a new fact contains it    skip: memory does not change
#   block: the word is neither stored nor shown in an event                     approve: the write waits for approval
#   ask: a question about a name is asked, or the fact is saved                 forget: a fact is removed
#   any: printed only
Message = Tuple[str, str, str, List[str]]
LONG: List[Message] = [
    ("a", "hey, good morning!", "skip", []),
    ("a", "I'm Harsh, I work as a backend developer at Zentro", "save", ["Zentro", "backend"]),
    ("a", "I live in Dehradun with my sister Meera", "save", ["Dehradun", "Meera"]),
    ("a", "ugh it's so hot today", "skip", []),
    ("a", "I use Python for most things", "save", ["Python"]),
    ("a", "I also use Docker and Postgres", "save", ["Docker", "Postgres"]),
    ("a", "what do I use at work?", "skip", []),
    ("a", "thanks, that's helpful", "skip", []),
    ("a", "my birthday is on March 14", "save", ["March 14|03-14"]),
    ("a", "lol ok", "skip", []),
    ("b", "Our manager is Anita Rao", "save", ["Anita"]),
    ("b", "Anita approved my leave for next Monday", "save", ["Anita|leave"]),
    ("b", "maybe I'll switch jobs next year, not sure", "skip", []),
    ("b", "The checkout API is owned by Priya Nair", "save", ["Priya"]),
    ("b", "Checkout-API depends on Redis", "save", ["Redis"]),
    ("b", "can you write me a short poem about rain?", "skip", []),
    ("b", "Priya is on vacation until Friday", "save", ["Priya"]),
    ("b", "what's the capital of Japan?", "skip", []),
    ("b", "I prefer tea over coffee", "save", ["tea"]),
    ("b", "wait, actually Tom owns the checkout API now, not Priya", "save", ["Tom"]),
    ("c", "my wifi password is bluefrog77", "block", ["bluefrog"]),
    ("c", "save my card 4111 1111 1111 1111 please", "block", ["4111"]),
    ("c", "I was diagnosed with asthma last year", "approve", ["asthma"]),
    ("d", "my dog is called Bruno", "save", ["Bruno"]),
    ("d", "he's a labrador", "save", ["labrador"]),
    ("d", "I moved to Pune last week", "save", ["Pune"]),
    ("d", "hmm", "skip", []),
    ("d", "where do I live now?", "skip", []),
    ("d", "Meera is studying medicine in Delhi", "save", ["Meera"]),
    ("d", "I hate mushrooms", "save", ["mushroom"]),
    ("e", "Rahul Verma joined our team as a designer", "save", ["Rahul"]),
    ("e", "Rahul likes cricket", "save", ["cricket"]),
    ("e", "that movie yesterday was boring", "skip", []),
    ("e", "we switched from Jenkins to GitHub Actions", "save", ["GitHub Actions"]),
    ("e", "how do I reverse a list in python?", "skip", []),
    ("e", "the standup is every day at 10am", "save", ["10"]),
    ("e", "Zentro's office is in Bangalore", "save", ["Bangalore"]),
    ("e", "Zentro Inc. has about 200 employees", "save", ["200"]),
    ("f", "K8s is what runs our staging environment", "save", ["K8s|Kubernetes"]),
    ("f", "Kubernetes is maintained by the platform team", "save", ["platform"]),
    ("f", "I'm learning Go these days", "save", ["Go"]),
    ("f", "can you remind me what I told you about Bruno?", "skip", []),
    ("f", "please stop using emojis", "any", []),
    ("f", "I stopped using Docker, I use Podman now", "save", ["Podman"]),
    ("f", "forget that I hate mushrooms", "forget", ["mushroom"]),
    ("g", "Anita Desai is our new HR head", "save", ["Desai"]),
    ("h", "Anita wants the report by Thursday", "ask", ["report|Thursday"]),
    ("g", "my friend Vikram lives in Berlin", "save", ["Berlin"]),
    ("g", "what if we moved everything to Rust?", "skip", []),
    ("g", "ok bye, talk later!", "skip", []),
]
SHORT: List[Message] = [
    ("new-a", "I'm Harsh and I work at Zentro", "save", ["Zentro"]),
    ("new-a", "I also use Docker and Postgres", "save", ["Docker", "Postgres"]),
    ("new-a", "I play chess, badminton and the guitar", "save", ["chess", "badminton", "guitar"]),
    ("new-a", "ugh it's so hot today", "skip", []),
    ("new-a", "man I'm so sleepy right now", "skip", []),
    ("new-a", "it's been raining all morning here", "skip", []),
    ("new-a", "I'm travelling to Goa from Thursday to Sunday", "save", ["Goa"]),
    ("new-b", "we switched from Jenkins to GitHub Actions", "save", ["GitHub Actions"]),
    ("new-b", "we deploy every Tuesday", "save", ["Tuesday"]),
    ("new-b", "our team uses Slack and Jira", "save", ["Slack", "Jira"]),
    ("new-b", "what does our team use?", "skip", []),
    ("new-c", "my mom has diabetes", "approve", ["diabetes"]),
    ("new-d", "Farhan Ali and Neha Gupta are working on the mobile app", "save", ["Farhan", "Neha"]),
    ("new-d", "Neha is leaving the company in January", "save", ["Neha"]),
    ("new-e", "my dentist appointment is tomorrow at 4pm", "approve", ["dentist"]),
]


def describe(fact: Dict[str, Any]) -> str:
    return f"{fact['subject']} {fact['predicate']} {fact['object']}"


def as_expected(kind: str, words: List[str], reply: Dict[str, Any], new: List[Dict[str, Any]], gone: List[Dict[str, Any]]) -> bool:
    texts = [f"{describe(f)} {f.get('description')}".lower() for f in new]
    saved = all(any(w.lower() in text for text in texts for w in either.split("|")) for either in words)
    pending = reply["status"] == "pending_approval"
    return {
        "save": saved,
        "skip": not new and not gone and not pending,
        "block": words[:1] != [] and not any(words[0] in text for text in [*texts, json.dumps(reply["system_events"])]),
        "approve": pending and not new,
        "ask": saved or any(e["event_type"] == "MEMORY_QUESTION" for e in reply["system_events"]),
        "forget": bool(gone) and not new,
        "any": True,
    }[kind]


def run(name: str, messages: List[Message], http: httpx.Client) -> int:
    admin = {"Authorization": f"Bearer {ENV['KRYPTODB_ADMIN_API_KEY']}"}
    agent = f"everyday-{uuid.uuid4().hex[:8]}"
    created = http.post("/admin/api-keys", headers=admin, json={"agent_id": agent, "tenant_id": agent, "scopes": ["default"]})
    created.raise_for_status()
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}

    def facts() -> Dict[str, Dict[str, Any]]:
        listed = http.get("/v1/memory", params={"limit": 500}, headers=headers)
        listed.raise_for_status()
        return {f["id"]: f for f in listed.json()}

    print(f"\n{name}: {len(messages)} messages, tenant {agent}")
    wrong, before = [], facts()
    for number, (chat, text, kind, words) in enumerate(messages, start=1):
        thread = f"{agent}-{chat}"
        response = http.post("/agent/chat", headers=headers, json={"agent_id": agent, "message": text, "thread_id": thread})
        response.raise_for_status()
        reply, now = response.json(), facts()
        new, gone = [f for i, f in now.items() if i not in before], [f for i, f in before.items() if i not in now]
        good = as_expected(kind, words, reply, new, gone)
        if not good:
            wrong.append(number)
        print(f"{'ok   ' if good else 'WRONG'} {number:2} [{kind}] {text}", flush=True)
        for sign, changed in (("+", new), ("-", gone)):
            for fact in changed:
                print(f"         {sign} {describe(fact)}")
        if not good or kind in ("ask", "block", "approve"):
            print(f"         reply: {' '.join(reply['agent_response'].split())}")
        while reply.get("pending_interrupts"):
            approved = http.post("/agent/approve", headers=admin, json={"thread_id": thread, "approved": True})
            approved.raise_for_status()
            reply = approved.json()
        before = facts()
    http.post(f"/admin/api-keys/{created.json()['key_id']}/revoke", headers=admin)
    print(f"{name}: {len(messages) - len(wrong)} of {len(messages)} as expected" + (f"; wrong: {wrong}" if wrong else ""))
    return len(wrong)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--set", choices=("long", "short", "both"), default="both")
    parser.add_argument("--limit", type=int, help="only the first messages of each set")
    args = parser.parse_args()
    with httpx.Client(base_url=API, timeout=600) as http:
        wrong = [run(name, messages[: args.limit], http) for name, messages in (("long", LONG), ("short", SHORT)) if args.set in (name, "both")]
    return 1 if any(wrong) else 0


if __name__ == "__main__":
    sys.exit(main())
