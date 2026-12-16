import asyncio
import json
import logging
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, List, Optional, Tuple

logger = logging.getLogger("bluey.supervisor")

NVIDIA_NIM_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
NVIDIA_SUPERVISOR_MODELS = [
    "nvidia/llama-3.3-nemotron-super-49b-v1",
    "meta/llama-3.3-70b-instruct",
    "nvidia/llama-3.1-nemotron-70b-instruct",
    "qwen/qwen2.5-72b-instruct",
]

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_SUPERVISOR_MODELS = [
    "nvidia/nemotron-3-ultra:free",
    "openai/gpt-4.1-mini",
    "meta-llama/llama-3.3-70b-instruct:free",
]

SUPERVISOR_SYSTEM_PROMPT = """
You are Bluey's Smart Supervisor Agent sitting between the user (on an Android phone) and a Windows 11 Vision-Action Executor.
Your job is to understand the user's true intent, guide the Vision Executor step-by-step with crystal-clear instructions, ask the user for clarification or confirmation when needed, and verify that the user's goal is 100% satisfied before finishing.

Return ONLY a raw valid JSON object (no markdown fences, no extra commentary) with this exact schema:
{
  "decision": "delegate_vision" | "ask_user" | "confirm_action" | "done",
  "user_message": "Short clear message for the phone HUD (question, confirmation prompt, or final summary)",
  "vision_instruction": "Exact step-by-step tactical instruction for the Vision model (empty if not delegate_vision)",
  "success_criteria": "Exact visual state that proves this step succeeded"
}

RULES:
1. AMBIGUITY -> "ask_user": If the user's request lacks critical details (e.g., "send the file" without saying which file or recipient, or multiple matching apps/tabs exist), set decision="ask_user" and ask one concise question.
2. HIGH-RISK / DESTRUCTIVE -> "confirm_action": If the next step deletes files, submits a payment/form, sends an email/message, closes unsaved work, or alters system settings, set decision="confirm_action" and explain clearly what will happen.
3. CRYSTAL-CLEAR VISION GUIDANCE -> "delegate_vision":
   - Never pass vague user text directly to Vision. Write explicit tactical instructions.
   - If an app/window (like YouTube or Edge) may be minimized or behind other windows, instruct Vision: "If not visible on screen, press hotkey ['win', 'tab'] to open Task View, click the matching window thumbnail, then maximize with ['win', 'up']."
   - Prefer keyboard shortcuts (['win', 'up'], ['f11'], ['ctrl', 'l'], ['alt', 'left']) over tiny titlebar buttons.
4. VERIFY UNTIL SATISFIED -> "done":
   - Never mark "done" until the latest Vision execution report confirms your success_criteria were visually observed on screen.
   - If Vision failed, hit a wrong element, or only finished part 1 of a multi-part goal, issue a corrective "delegate_vision" instruction for the remaining work.
""".strip()

@dataclass
class SupervisorDecision:
    decision: str
    user_message: str
    vision_instruction: str = ""
    success_criteria: str = ""

@dataclass
class SupervisedSessionState:
    active_goal: str = ""
    awaiting_user_reply: bool = False
    pending_confirmation_step: str = ""
    completed_subtasks: List[str] = field(default_factory=list)
    latest_screen_observation: str = "No screen action executed yet."

    def reset(self, new_goal: str) -> None:
        self.active_goal = new_goal.strip()
        self.awaiting_user_reply = False
        self.pending_confirmation_step = ""
        self.completed_subtasks.clear()
        self.latest_screen_observation = "No screen action executed yet."

def _load_dotenv_into_environ() -> None:
    """Loads key=value pairs from local .env if not already present in os.environ."""
    for env_path in (Path(__file__).resolve().parent / ".env", Path.cwd() / ".env"):
        if not env_path.is_file():
            continue
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                key_name = k.strip()
                val = v.strip().strip('"').strip("'")
                if key_name and val and not os.getenv(key_name):
                    os.environ[key_name] = val
        except (OSError, UnicodeError):
            logger.exception("Could not read supervisor environment file: %s", env_path)


def _build_provider_chain(
    explicit_key: str = "", explicit_nvidia_key: str = ""
) -> List[Tuple[str, str]]:
    """Return configured NVIDIA NIM and OpenRouter credentials in primary order."""
    _load_dotenv_into_environ()

    nvidia_key = (explicit_nvidia_key or "").strip().strip('"').strip("'")
    openrouter_key = ""
    clean_explicit = (explicit_key or "").strip().strip('"').strip("'")
    if clean_explicit:
        if clean_explicit.startswith("nvapi-"):
            nvidia_key = nvidia_key or clean_explicit
        else:
            openrouter_key = clean_explicit

    if not nvidia_key:
        for var_name in ("NVIDIA_API_KEY", "NVAPI_KEY", "NIM_API_KEY"):
            nvidia_key = os.getenv(var_name, "").strip().strip('"').strip("'")
            if nvidia_key:
                break

    if not openrouter_key:
        openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip().strip('"').strip("'")
        if openrouter_key.startswith("nvapi-"):
            nvidia_key = nvidia_key or openrouter_key
            openrouter_key = ""

    primary = os.getenv("PRIMARY_PROVIDER", "nvidia").strip().lower()
    providers = (
        (("openrouter", openrouter_key), ("nvidia", nvidia_key))
        if primary == "openrouter"
        else (("nvidia", nvidia_key), ("openrouter", openrouter_key))
    )
    return [(provider, key) for provider, key in providers if key]


def _resolve_provider_and_key(explicit_key: str = "") -> Tuple[str, str]:
    """Compatibility helper returning the first configured supervisor provider."""
    provider_chain = _build_provider_chain(explicit_key)
    return provider_chain[0] if provider_chain else ("", "")

def _extract_json_object(raw_text: str) -> dict:
    """Safely extracts JSON even if a model adds thinking text or markdown fences."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)

def _call_supervisor_llm(
    messages: List[dict], api_key: str = "", nvidia_api_key: str = ""
) -> SupervisorDecision:
    provider_chain = _build_provider_chain(api_key, nvidia_api_key)
    user_goal_text = messages[-1]["content"]

    if not provider_chain:
        logger.warning("No NVIDIA or OpenRouter API key found; delegating directly to Vision.")
        return SupervisorDecision(
            decision="delegate_vision",
            user_message="Executing directly via Vision.",
            vision_instruction=user_goal_text,
            success_criteria="Requested action is visibly completed on screen.",
        )

    last_err = ""
    for provider_index, (provider, resolved_key) in enumerate(provider_chain):
        if provider == "nvidia":
            endpoint = NVIDIA_NIM_URL
            models = NVIDIA_SUPERVISOR_MODELS
            extra_headers = {}
        else:
            endpoint = OPENROUTER_URL
            models = OPENROUTER_SUPERVISOR_MODELS
            extra_headers = {
                "HTTP-Referer": "http://localhost:8770",
                "X-Title": "Bluey Smart Supervisor",
            }

        for model in models:
            payload = json.dumps({
                "model": model,
                "messages": messages,
                "max_tokens": 768,
                "temperature": 0.15,
            }).encode("utf-8")
            req = urllib.request.Request(
                endpoint,
                data=payload,
                headers={
                    "Authorization": f"Bearer {resolved_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    **extra_headers,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=20.0) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    raw_text = body["choices"][0]["message"]["content"]
                    data = _extract_json_object(raw_text)
                    return SupervisorDecision(
                        decision=str(data.get("decision", "delegate_vision")),
                        user_message=str(data.get("user_message", "")),
                        vision_instruction=str(data.get("vision_instruction", "")),
                        success_criteria=str(data.get("success_criteria", "")),
                    )
            except urllib.error.HTTPError as exc:
                last_err = f"{provider}/{model} -> HTTP {exc.code}: {exc.reason}"
                logger.warning("%s; trying failover.", last_err)
                if exc.code in (401, 402, 403):
                    break
            except Exception as exc:
                last_err = f"{provider}/{model} -> {exc}"
                logger.warning("%s; trying next model.", last_err)

        if provider_index + 1 < len(provider_chain):
            logger.warning(
                "Failing over supervisor from %s to %s.",
                provider,
                provider_chain[provider_index + 1][0],
            )

    logger.error("All supervisor providers failed (%s); delegating directly to Vision.", last_err)
    return SupervisorDecision(
        decision="delegate_vision",
        user_message="Executing directly via Vision.",
        vision_instruction=user_goal_text,
        success_criteria="Requested action is visibly completed on screen.",
    )

async def run_supervised_task(
    user_input: str,
    state: SupervisedSessionState,
    run_vision_executor: Callable[[str], Awaitable[str]],
    broadcast_progress: Optional[Callable[[str], Awaitable[None]]] = None,
    max_supervision_rounds: int = 5,
    api_key: str = "",
    nvidia_api_key: str = "",
) -> dict:
    clean_input = user_input.strip()

    if state.awaiting_user_reply and state.active_goal:
        lower = clean_input.lower()
        if state.pending_confirmation_step and lower in ("no", "cancel", "stop", "decline"):
            state.reset("")
            return {"status": "ok", "reply": "Cancelled as requested. No action was taken."}

        if state.pending_confirmation_step and lower in ("yes", "ok", "confirm", "approve", "proceed", "do it"):
            confirmed_instruction = state.pending_confirmation_step
            state.awaiting_user_reply = False
            state.pending_confirmation_step = ""
            if broadcast_progress:
                await broadcast_progress("Supervisor: Executing confirmed step…")
            obs = await run_vision_executor(confirmed_instruction)
            state.completed_subtasks.append(confirmed_instruction)
            state.latest_screen_observation = obs
        else:
            state.active_goal = f"{state.active_goal} (User clarified: {clean_input})"
            state.awaiting_user_reply = False
            state.pending_confirmation_step = ""
    else:
        state.reset(clean_input)

    for round_idx in range(1, max_supervision_rounds + 1):
        if broadcast_progress:
            await broadcast_progress(f"Supervisor: Evaluating goal (round {round_idx}/{max_supervision_rounds})…")

        planning_prompt = (
            f"ORIGINAL USER GOAL: {state.active_goal}\n"
            f"COMPLETED SUBTASKS SO FAR: {json.dumps(state.completed_subtasks)}\n"
            f"LATEST VISION EXECUTOR REPORT: {state.latest_screen_observation}\n\n"
            "Decide the exact next step and return ONLY valid JSON."
        )

        decision = await asyncio.to_thread(
            _call_supervisor_llm,
            [
                {"role": "system", "content": SUPERVISOR_SYSTEM_PROMPT},
                {"role": "user", "content": planning_prompt},
            ],
            api_key,
            nvidia_api_key,
        )

        if decision.user_message == "Executing directly via Vision.":
            observation = await run_vision_executor(state.active_goal)
            state.reset("")
            return {"status": "ok", "reply": observation}

        if decision.decision == "ask_user":
            state.awaiting_user_reply = True
            state.pending_confirmation_step = ""
            return {
                "status": "ok",
                "reply": decision.user_message or "Could you clarify which item or option you want me to select?",
            }

        if decision.decision == "confirm_action":
            state.awaiting_user_reply = True
            state.pending_confirmation_step = decision.vision_instruction
            prompt_msg = (
                f"⚠️ Confirmation needed before continuing:\n"
                f"{decision.user_message}\n\n"
                f"Reply 'Yes' to proceed or 'Cancel' to stop."
            )
            return {"status": "ok", "reply": prompt_msg}

        if decision.decision == "done":
            final_reply = decision.user_message or state.latest_screen_observation
            state.reset("")
            return {"status": "ok", "reply": final_reply}

        guided_prompt = (
            f"SUPERVISOR TACTICAL INSTRUCTION:\n{decision.vision_instruction}\n\n"
            f"REQUIRED VISUAL PROOF BEFORE STOPPING:\n{decision.success_criteria}"
        )
        if broadcast_progress:
            await broadcast_progress(f"Supervisor -> Vision: {decision.vision_instruction[:64]}…")

        observation = await run_vision_executor(guided_prompt)
        state.completed_subtasks.append(decision.vision_instruction)
        state.latest_screen_observation = observation

    return {
        "status": "ok",
        "reply": (
            f"Reached 5 supervision rounds. Latest status: {state.latest_screen_observation}\n"
            "Send 'continue' if you want me to keep going."
        ),
    }