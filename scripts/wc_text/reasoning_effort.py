"""Which effort levels a model takes (supported_reasoning_efforts mirrors src/utils/reasoningEffort.ts), and how each
provider is asked to think (Python-owned).

The backend resolves the level itself (the client forwards the user's raw setting), so a level a model does
not take is never sent and the app's default applies when the user never chose one.
"""
import math
import re
from typing import Any, Dict, List, Optional

REASONING_EFFORTS = ["default", "minimal", "low", "medium", "high", "xhigh"]
DEFAULT_REASONING_EFFORT = "low"

_SUPPORT_TABLE: Dict[str, List[Dict[str, Any]]] = {
    "grok": [
        {"match": re.compile(r"grok-4\.20", re.I), "levels": ["default"]},
        {"match": re.compile(r"grok-4\.(?:3|6|7)(?!\d)", re.I), "levels": ["default", "low", "medium", "high", "xhigh"]},
        {"match": re.compile(r"grok-4\.5", re.I), "levels": ["default", "low", "medium", "high"]},
        {"match": re.compile(r"grok-3-mini", re.I), "levels": ["default", "low", "high"]},
    ],
    "openai": [
        {"match": re.compile(r"^gpt-5(?:-mini|-nano)?(?:-\d{4}-\d{2}-\d{2})?$", re.I), "levels": ["default", "minimal", "low", "medium", "high"]},
        {"match": re.compile(r"^gpt-5\.1(?!\d)", re.I), "levels": ["default", "low", "medium", "high"]},
        {"match": re.compile(r"^gpt-(?:5\.(?:[2-9]|\d\d)|[6-9])", re.I), "levels": ["default", "low", "medium", "high", "xhigh"]},
        {"match": re.compile(r"^o[1-9]", re.I), "levels": ["default", "low", "medium", "high"]},
    ],
    "anthropic": [
        {"match": re.compile(r"claude-(?:opus|sonnet|haiku|fable)-[5-9]|claude-opus-4-[7-9]", re.I),
         "levels": ["default", "low", "medium", "high", "xhigh"]},
        {"match": re.compile(r"claude-(?:opus|sonnet)-4-6", re.I), "levels": ["default", "low", "medium", "high"]},
        {"match": re.compile(r"claude-(?:3-7|opus-4|sonnet-4|haiku-4)", re.I), "levels": ["default", "low", "medium", "high"]},
    ],
    "gemini": [
        {"match": re.compile(r"gemini-(?:[3-9]|\d\d)|gemini-(?:flash|flash-lite|pro)-latest", re.I), "levels": ["default", "low", "medium", "high"]},
        {"match": re.compile(r"gemini-2\.5", re.I), "levels": ["default", "minimal", "low", "medium", "high"]},
    ],
    "ollama": [
        {"match": re.compile(r"muse-glimmer", re.I), "levels": ["default", "low", "medium", "high", "xhigh"]},
    ],
    "runpod": [
        {"match": re.compile(r"muse-glimmer", re.I), "levels": ["default", "low", "medium", "high", "xhigh"]},
    ],
    "moonshot": [
        {"match": re.compile(r"kimi-k3", re.I), "levels": ["default", "low", "high", "xhigh"]},
    ],
    "fireworks": [
        {"match": re.compile(r".", re.I), "levels": ["default", "low", "medium", "high", "xhigh"]},
    ],
}

# Thinking budgets for the providers that take a number instead of a word.
# Anthropic requires budget < max_tokens; Gemini treats 0 as off and -1 as
# dynamic. These are deliberately modest — the point of the setting is to stop
# a model from thinking for three minutes.
_THINKING_BUDGET_TOKENS = {"minimal": 512, "low": 1024, "medium": 4096, "high": 16384, "xhigh": 32768}

_ADAPTIVE_RE = re.compile(r"claude-(?:opus|sonnet|haiku|fable)-[5-9]|claude-(?:opus|sonnet)-4-[6-9]", re.I)


def supported_reasoning_efforts(provider: str, model: str) -> List[str]:
    for entry in _SUPPORT_TABLE.get(provider, []):
        if entry["match"].search(model or ""):
            return list(entry["levels"])
    return ["default"]


# The request shaping below (resolve_reasoning_effort and the *_thinking fields)
# is Python-owned since 2026-12-03: its TypeScript went (the tab never ran it),
# and scripts/parity/fixtures/reasoning_effort_server.json is its golden file.
# supported_reasoning_efforts above still mirrors src/utils/reasoningEffort.ts.
#
# Note the two distinct "nothing chosen" cases: None means the user never
# touched the setting and gets this app's default, while an explicit 'default'
# means "let the provider decide" and sends no parameter at all. Anything the
# model does not accept collapses to None.
def resolve_reasoning_effort(provider: str, model: str, effort: Optional[str]) -> Optional[str]:
    """The level worth sending: the app's default when never chosen, None for 'default' or a level the model does not take."""
    chosen = effort if effort is not None else DEFAULT_REASONING_EFFORT
    if chosen == "default":
        return None
    return chosen if chosen in supported_reasoning_efforts(provider, model) else None


# How a Claude model is asked to think at a resolved level (the request fields,
# merged into the body by wc_providers/anthropic.py).
#
# Measured 2026-10-10: Opus 4.7+ and every 5.x model refuse
# `thinking: {type: "enabled", budget_tokens}` ("Use thinking.type.adaptive
# and output_config.effort"); 4.6 takes either; 4.5 and earlier refuse
# adaptive thinking and the effort field. Several 5.x models also refuse
# `{type: "disabled"}`, so "no thinking" is sent as no thinking field at all.
# `display: "summarized"` is accepted by every family (measured) and makes
# 5.x stream its thinking, which it otherwise omits (the chat shows it live).
# A budget must leave room for the answer: at most half of max_tokens, and
# at least the API's 1024.
def anthropic_thinking(model: str, effort: Optional[str], max_tokens: int) -> Dict[str, Any]:
    """Adaptive thinking with an effort on Opus 4.6+/5.x, a token budget before that."""
    if not effort:
        return {}
    if _ADAPTIVE_RE.search(model or ""):
        return {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "low" if effort == "minimal" else effort}}
    budget = min(_THINKING_BUDGET_TOKENS[effort], math.floor(max_tokens / 2))
    return {"thinking": {"type": "enabled", "budget_tokens": budget}} if budget >= 1024 else {}


# Kimi's reasoning fields at a resolved level, merged into the Chat Completions
# body (wc_providers/openai_compat.py). Per platform.kimi.ai: kimi-k3 takes
# `reasoning_effort` low / high / max and no `thinking` field; kimi-k2.6 thinks
# by default and forgets its reasoning between turns unless `thinking.keep` is
# "all" — and the tool-calling loop needs it replayed, so it is always kept;
# kimi-k2.7-code is fixed to enabled / all and takes nothing. Every Kimi
# returns its reasoning as `reasoning_content`, which the next step's
# assistant message sends back.
def moonshot_thinking(model: str, effort: Optional[str]) -> Dict[str, Any]:
    """kimi-k3's reasoning_effort (xhigh sent as max), k2.6's thinking kept across turns."""
    name = model or ""
    if re.search(r"kimi-k3", name, re.I):
        return {"reasoning_effort": "max" if effort == "xhigh" else effort} if effort else {}
    if re.search(r"kimi-k2\.6", name, re.I):
        return {"thinking": {"type": "enabled", "keep": "all"}}
    return {}


# Gemini's thinkingConfig at a resolved level (wc_providers/gemini.py). Gemini
# 3.x and the -latest aliases take a level; 2.5 a token budget. A thinking
# model always gets includeThoughts, so its thinking streams to the chat as
# reasoning (never as document text). None for a model that does not think.
def gemini_thinking(model: str, effort: Optional[str]) -> Optional[Dict[str, Any]]:
    """A level on Gemini 3.x, a budget on 2.5, thoughts included; None when it does not think."""
    if len(supported_reasoning_efforts("gemini", model)) <= 1:
        return None
    if not effort:
        return {"includeThoughts": True}
    if re.search(r"gemini-2\.5", model or "", re.I):
        return {"thinkingBudget": _THINKING_BUDGET_TOKENS[effort], "includeThoughts": True}
    return {"thinkingLevel": effort, "includeThoughts": True}
