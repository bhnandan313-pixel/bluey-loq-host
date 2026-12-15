import os
import re
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

MAX_AGENT_STEPS = 12  # Raised from 6 so multi-step desktop tasks complete cleanly

# Action keywords that MUST use Vision / Tools rather than text-only Simple lane
DESKTOP_ACTION_PATTERN = re.compile(
    r"\b("
    r"open|close|exit|quit|maximize|minimize|restore|fullscreen|click|tap|double|right|"
    r"scroll|type|write|enter|press|hotkey|shortcut|switch|tab|window|app|screen|"
    r"youtube|edge|chrome|browser|play|pause|mute|volume|search|find|select|drag|"
    r"continue|resume|keep going|proceed|finish|next step"
    r")\b",
    re.IGNORECASE,
)


def is_ollama_alive(base_url: str = "http://127.0.0.1:11434", timeout_s: float = 0.25) -> bool:
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/api/tags", timeout=timeout_s) as resp:
            return resp.status == 200
    except Exception:
        return False


def build_default_lane_models() -> Dict[str, List[Tuple[str, str]]]:
    """Working 2026 model queues without deprecated 404 endpoints."""
    ollama_up = is_ollama_alive()
    local_vision = [("ollama", "qwen3-vl:8b")] if ollama_up else []
    local_tools = [("ollama", "qwen3.5:9b")] if ollama_up else []

    return {
        "vision": [
            ("openrouter", "nvidia/nemotron-3.5-super-vl:free"),
            ("openrouter", "qwen/qwen-2.5-vl-72b-instruct:free"),
            ("openrouter", "openai/gpt-4.1-mini"),
            *local_vision,
        ],
        "tool_calling": [
            ("openrouter", "openai/gpt-4.1-mini"),
            ("openrouter", "nvidia/nemotron-3.5-super-vl:free"),
            ("openrouter", "meta-llama/llama-3.3-70b-instruct:free"),
            *local_tools,
        ],
        "reasoning": [
            ("openrouter", "deepseek/deepseek-r1:free"),
            ("openrouter", "openai/gpt-4.1-mini"),
            *local_tools,
        ],
        "simple": [
            ("openrouter", "openai/gpt-4.1-nano"),
            ("openrouter", "meta-llama/llama-3.3-70b-instruct:free"),
        ],
    }


def openrouter_payload_defaults(lane: str) -> dict:
    """Explicit max_tokens prevents OpenRouter HTTP 402 (65536 token reservation)."""
    token_budget = {
        "simple": 768,
        "tool_calling": 1536,
        "vision": 1536,
        "reasoning": 2048,
    }.get(lane, 1536)
    return {
        "max_tokens": int(os.getenv("OPENROUTER_MAX_TOKENS", str(token_budget))),
        "temperature": 0.2,
    }


@dataclass
class SessionTaskMemory:
    last_goal: str = ""
    last_lane: str = "vision"
    completed_steps: List[str] = field(default_factory=list)
    interrupted_by_limit: bool = False
    recent_turns: List[dict] = field(default_factory=list)

    def resolve_prompt_and_lane(self, prompt: str, requested_lane: Optional[str]) -> Tuple[str, str]:
        clean = prompt.strip()
        is_continue = bool(re.fullmatch(r"(continue|resume|keep going|proceed|go on)\.?!?", clean, re.I))

        if is_continue and self.last_goal:
            history_summary = "; ".join(self.completed_steps[-6:]) or "none yet"
            expanded = (
                f"Resume the unfinished desktop task: '{self.last_goal}'. "
                f"Steps already executed: {history_summary}. "
                f"Inspect the current screen first and complete the remaining steps cleanly."
            )
            lane = requested_lane or self.last_lane or "vision"
            self.interrupted_by_limit = False
            return expanded, lane

        if requested_lane:
            lane = requested_lane
        elif DESKTOP_ACTION_PATTERN.search(clean):
            lane = "vision"
        elif len(clean.split()) <= 12 and "?" in clean:
            lane = "simple"
        else:
            lane = "simple"

        if lane in ("vision", "tool_calling"):
            self.last_goal = clean
            self.last_lane = lane
            self.completed_steps.clear()
            self.interrupted_by_limit = False

        return clean, lane

    def record_step(self, summary: str) -> None:
        self.completed_steps.append(summary)
        if len(self.completed_steps) > 20:
            self.completed_steps = self.completed_steps[-20:]

    def record_turn(self, user_prompt: str, assistant_reply: str) -> None:
        self.recent_turns.append({"user": user_prompt, "assistant": assistant_reply[:400]})
        if len(self.recent_turns) > 4:
            self.recent_turns = self.recent_turns[-4:]
