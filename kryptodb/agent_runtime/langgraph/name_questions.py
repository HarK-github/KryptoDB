"""Understands the user's reply to questions like "Is Bob the same as Bob Smith?"."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

logger = logging.getLogger("kryptodb.agent_runtime.name_questions")

MAX_QUESTIONS = 3  # per reply; more would be an interrogation


@dataclass(frozen=True)
class NameAnswer:
    question: Dict[str, Any]  # name, options, scope, text
    same_as: Optional[str]  # None: none of the options

    def describe(self) -> str:
        name = self.question["name"]
        if self.same_as:
            return f"{name} is {self.same_as}"
        return f"{name} is not {' or '.join(self.question['options'])}"


class _Reply(BaseModel):
    question: int = Field(description="Number of the question")
    answered: bool = Field(description="False if the message does not answer it, or the user does not know")
    option: Optional[int] = Field(default=None, description="Number of the option that is meant; null if it is none of them")


class _Replies(BaseModel):
    replies: List[_Reply] = Field(default_factory=list)
    rest: str = Field(default="", description="What the message says besides answering, copied word for word; empty if nothing")


_PROMPT = """An assistant asked the user what some names mean. Read the user's next message and say for each question whether it answers it.
A message about something else answers nothing: then mark the questions as not answered and copy the whole message to rest.
Text that only answers does not belong in rest."""


def read_answers(llm: Optional[Any], questions: List[Dict[str, Any]], message: str) -> Tuple[List[NameAnswer], str]:
    """Returns the answers and the part of the message that is about something else."""
    if llm is None or not hasattr(llm, "with_structured_output"):
        return _read_plainly(questions, message)
    listed = "\n".join(
        f"{i}. {q['text']} Options: " + ", ".join(f"({j}) {o}" for j, o in enumerate(q["options"], start=1))
        for i, q in enumerate(questions, start=1)
    )
    try:
        result = llm.with_structured_output(_Replies).invoke([
            SystemMessage(content=_PROMPT), HumanMessage(content=f"Questions:\n{listed}\n\nMessage: {message}"),
        ])
        if isinstance(result, dict):
            result = _Replies.model_validate(result)
        if not isinstance(result, _Replies):
            return _read_plainly(questions, message)
    except Exception as exc:
        logger.warning("Could not read the reply to a question about names: %s", exc)
        return _read_plainly(questions, message)

    answers: Dict[int, NameAnswer] = {}
    for reply in result.replies:
        if not reply.answered or not 1 <= reply.question <= len(questions):
            continue
        question = questions[reply.question - 1]
        if reply.option is not None and not 1 <= reply.option <= len(question["options"]):
            continue
        answers[reply.question] = NameAnswer(question, question["options"][reply.option - 1] if reply.option else None)
    rest = result.rest.strip()
    if not answers or rest not in message:
        rest = message  # never lose or invent anything
    return list(answers.values()), rest


def _read_plainly(questions: List[Dict[str, Any]], message: str) -> Tuple[List[NameAnswer], str]:
    """Without a model: only "yes", "no" or one of the options on its own, for a single question."""
    said = " ".join(re.findall(r"\w+", message.casefold()))
    if len(questions) == 1:
        options = questions[0]["options"]
        named = [o for o in options if " ".join(re.findall(r"\w+", o.casefold())) == said]
        if named or (said == "yes" and len(options) == 1):
            return [NameAnswer(questions[0], (named or options)[0])], ""
        if said == "no":
            return [NameAnswer(questions[0], None)], ""
    return [], message
