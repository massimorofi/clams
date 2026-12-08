"""Task-prompt composition: what the executor agent actually reads.

:mod:`clams.prompt.learnings` owns the relevance gate — only *validated*
(``done``) learnings whose applicability context matches the task are
injected, as one concise section, and unverified or unrelated learnings
never reach the prompt.
"""
from .learnings import (RELEVANT_LEARNINGS_HEADING, compose_task_prompt,
                        relevant_learnings_block, render_relevant_block)

__all__ = ["RELEVANT_LEARNINGS_HEADING", "compose_task_prompt",
           "relevant_learnings_block", "render_relevant_block"]
