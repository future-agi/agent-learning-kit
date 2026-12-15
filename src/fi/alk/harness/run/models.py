"""Which model plays which part.

Three different jobs, and one setting for all of them was wrong for every one. The agent under
test and the person talking to it run on every turn of every scenario; the judge runs once per
scenario and is where a wrong answer costs the most; the harness itself writes contracts, worlds
and checks and is a different job again.

The harness's own model is deliberately not here. It is set by ``ALK_HARNESS_MODEL`` and belongs
to the conversation you have with the harness, not to the simulation it runs.

**On Gemini.** The obvious thing to want is Flash for the agent and the simulated user: they are
the two roles that run constantly, and Vertex is already configured. It does not work yet, and
the reason is worth writing down rather than rediscovering. The reconstructed agent runs on the
Claude Agent SDK, which is pointed at Vertex by ``CLAUDE_CODE_USE_VERTEX`` and speaks to
Anthropic models only. Handed a Gemini name it produced a session that said nothing at all: no
turns, no calls, every check red, and a result that read as an agent ignoring the person.

Running the agent on Gemini means giving the spec one of ALK's own endpoint adapters as the
target — ``system_prompt`` resolves an LLM target from a prompt, which is exactly what the
reconstruction is — instead of the harness's own. That also moves tool execution to ALK, which
is a real change and not a configuration one. Until then these stay on what can actually be
driven, and the guard in ``targets.py`` refuses the rest loudly.
"""

from __future__ import annotations

import os

from fi import agentcc
from fi.alk.harness.config import DEFAULT_MODEL

# What the reconstructed agent and the simulated user run on today. Both roles run constantly, so
# this is the setting worth revisiting first once the target can be handed to ALK.
AGENT = "claude-sonnet-4-6"
USER = "claude-sonnet-4-6"
# One model for every role. A judged sub-goal was kept on a stronger model, but a run that mixes
# tiers is slower and harder to reason about, and the checks that decide a pass are code rather
# than judgement wherever they can be. Override with ALK_JUDGE_MODEL when a run needs it.
JUDGE = "claude-sonnet-4-6"


def for_roles(override: str | None = None) -> dict[str, str]:
    """The model each part runs on.

    ``override`` names one model for every role, which is what a caller comparing two models end
    to end is asking for: same suite, same world, one thing changed.
    """
    if override:
        return {"agent": override, "user": override, "judge": override}
    harness = os.environ.get("ALK_HARNESS", "").strip().lower()
    harness_model = os.environ.get("ALK_HARNESS_MODEL", "").strip()
    # The Claude SDK uses a Claude-shaped wire alias when routed through AgentCC (including when
    # ALK_HARNESS is left at its default), and vertex-gemini serves Gemini models directly.
    # Follow ALK_HARNESS_MODEL (or the Gemini default) so the run stage never falls back to a
    # refused Claude model under either documented quickstart option.
    use_harness_model = harness in {"", "claude", "claude-code", "vertex-gemini"} and (
        harness == "vertex-gemini" or agentcc.gateway() is not None
    )
    resolved_harness_model = (harness_model or DEFAULT_MODEL) if use_harness_model else ""
    return {
        "agent": os.environ.get("ALK_AGENT_MODEL") or resolved_harness_model or AGENT,
        "user": os.environ.get("ALK_USER_MODEL") or resolved_harness_model or USER,
        # The judge rides the harness backend, so left on its own default it names a model the
        # configured backend may not be able to drive. Following the harness model keeps the
        # pairing valid with one setting; ALK_JUDGE_MODEL still wins when a run needs it.
        "judge": os.environ.get("ALK_JUDGE_MODEL")
        or harness_model
        or resolved_harness_model
        or JUDGE,
    }
