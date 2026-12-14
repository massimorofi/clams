"""Prompt-text tasks: ship the current paragraph excerpt at dispatch time.

A task whose writable scope targets the composed prompt text
(``src/clams/prompts.py``) is hardening a paragraph that already exists. An
executor that has never seen the current text tends to *append* a new parallel
paragraph restating the requirement instead of editing the one the task names
— the prompt then carries two near-duplicate blocks that drift apart on the
next edit.

The fix mirrors the Recorded Learnings precedent
(:func:`clams.planner.dispatch.build_dispatch_brief`): at dispatch time the
planner detects such a task, extracts the paragraph of the *current* effective
prompt templates that the task's objective/acceptance points at, and ships it
in the brief (``Brief.prompt_excerpt``) together with a replace-in-place
instruction. The executor-side builder appends the block to the task prompt,
so the agent edits the existing paragraph where it stands.

A task that does not touch ``src/clams/prompts.py`` ships nothing: its brief
and prompt stay byte-identical to the pre-feature behaviour.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

from ..executor.scope import is_writable

#: The composed prompt text. A task may only harden a paragraph it can see,
#: so this is the file whose writable-scope membership triggers the embedding.
PROMPTS_PATH = "src/clams/prompts.py"

#: Heading of the shipped block; names the file so the agent knows which file
#: the excerpt is the current text of.
HEADING = f"Prompt text under edit — current excerpt from {PROMPTS_PATH}"

#: The instruction that turns the excerpt into an in-place edit instead of a
#: parallel append. Shipped verbatim with every excerpt.
REPLACE_IN_PLACE_INSTRUCTION = (
    "Replace in place: the excerpt above is the CURRENT text of the prompt "
    "paragraph this task hardens. Edit that paragraph where it stands — "
    "reword, extend or tighten the sentences already there. Do not append a "
    "new parallel paragraph elsewhere in the prompt that restates the same "
    "requirement: one requirement, one place.")

#: Wire budget for one excerpt: paragraphs are short prose blocks; the cap
#: only guards against an oversized operator override template sneaking a whole
#: prompt through as one "paragraph".
MAX_EXCERPT_CHARS = 1200

#: Paragraph the selection falls back to when the task text shares no content
#: word with any paragraph: the executor spec paragraph — the block every
#: task-spec hardening task targets.
_SPEC_PARAGRAPH_MARKER = "Modify only files"

_WORD_RE = re.compile(r"[a-z0-9]+")

#: Words too generic to identify a paragraph: plain English plus the
#: meta-vocabulary ("task", "prompt", "paragraph") that every task about the
#: prompts file carries, which would otherwise match every paragraph equally.
_STOP = frozenset("""
a an and are as at be been but by can did do does for from had has have her his
if in into is it its me my not of on or our out per she so than that the their
them then there these they this those to too was were what when which who will
with would you your
task tasks prompt prompts paragraph paragraphs edit edits editing text section
""".split())


def _words(text: str) -> list[str]:
    """Content-word sequence of ``text``: lowercase alphanumeric tokens,
    length >= 4, minus the stop vocabulary, in order."""
    return [w for w in _WORD_RE.findall((text or "").lower())
            if len(w) >= 4 and w not in _STOP]


def _tokens(text: str) -> set[str]:
    """Content words of ``text``: lowercase alphanumeric tokens, length >= 4,
    minus the stop vocabulary."""
    return set(_words(text))


def _relevance(task_words: list[str], para_words: list[str]) -> tuple[int, int]:
    """How strongly a paragraph is the one the task points at, as a comparable
    pair: (longest run of consecutive content words shared verbatim with the
    task, total number of shared words).

    The verbatim run dominates: a task quotes the paragraph it hardens
    ("modify only files allowed by the writable paths"), so the paragraph
    carrying the longest shared phrase is the target even when a much longer
    paragraph accumulates more incidental single-word matches — e.g. the
    planner's "For each task:" section, whose placement guidance names other
    sections in examples without being about them.
    """
    overlap = len(set(task_words) & set(para_words))
    best_run = 0
    for i in range(len(task_words)):
        for j in range(len(para_words)):
            run = 0
            while (i + run < len(task_words) and j + run < len(para_words)
                   and task_words[i + run] == para_words[j + run]):
                run += 1
            if run > best_run:
                best_run = run
    return best_run, overlap


def targets_prompt_text(writable: Iterable[str],
                        forbidden: Iterable[str] = ()) -> bool:
    """True when the task's writable scope reaches the composed prompt text.

    Uses the same glob matching as the scope gate
    (:func:`clams.executor.scope.is_writable`), so a task is detected exactly
    when it could actually write the file — including the forbidden veto: a
    broad writable glob with ``src/clams/prompts.py`` explicitly forbidden does
    not target it.
    """
    return is_writable(PROMPTS_PATH, list(writable or []),
                       list(forbidden or []))


def _paragraphs(conn) -> list[str]:
    """Every paragraph of every effective prompt template, in template order.

    "Effective" is override-aware (``prompts.effective_template``): the excerpt
    must be the text the next render will actually produce, not the built-in
    default an operator edit has replaced.
    """
    from .. import prompts
    out: list[str] = []
    for name in prompts.PROMPTS:
        template = prompts.effective_template(conn, name)
        out.extend(p.strip() for p in template.split("\n\n") if p.strip())
    return out


def current_prompt_excerpt(conn, brief: dict[str, Any]) -> str:
    """The current paragraph the task's spec points at.

    Relevance is the shared-word match between the task's objective+acceptance
    and each paragraph (:func:`_relevance`): the paragraph whose wording the
    task quotes wins, with total word overlap as the tie-break; the
    highest-scoring paragraph wins (first in template order on ties). With no
    overlap at all the executor spec paragraph is returned — the standing
    target of spec-hardening tasks.
    """
    task_words = _words(f"{brief.get('objective', '')} "
                        f"{brief.get('acceptance', '')}")
    paragraphs = _paragraphs(conn)
    best: Optional[str] = None
    best_score: tuple[int, int] = (0, 0)
    for para in paragraphs:
        score = _relevance(task_words, _words(para))
        if score > best_score:
            best, best_score = para, score
    if best is None:
        best = next((p for p in paragraphs if _SPEC_PARAGRAPH_MARKER in p),
                    paragraphs[0] if paragraphs else "")
    return best[:MAX_EXCERPT_CHARS]


def render_block(excerpt: str) -> str:
    """The shipped spec-context block: heading + current excerpt + the
    replace-in-place instruction."""
    return f"{HEADING}\n\n{excerpt}\n\n{REPLACE_IN_PLACE_INSTRUCTION}"


def prompt_excerpt_block(conn, brief: dict[str, Any]) -> str:
    """The block to embed in ``brief``, or ``""`` when the task does not
    target the composed prompt text (or nothing could be extracted)."""
    if not targets_prompt_text(brief.get("writable"),
                               brief.get("forbidden")):
        return ""
    excerpt = current_prompt_excerpt(conn, brief)
    if not excerpt:
        return ""
    return render_block(excerpt)
