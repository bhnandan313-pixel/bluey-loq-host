import asyncio
import json
import os
import urllib.request
from dataclasses import dataclass, field
from typing import Awaitable, Callable, List, Optional


SUPERVISOR_MODELS = [
    "nvidia/nemotron-3-ultra:free",
    "openai/gpt-4.1-mini",
    "meta-llama/llama-3.3-70b-instruct:free",
]

SUPERVISOR_SYSTEM_PROMPT = """
You are Bluey's Smart Supervisor Agent sitting between the user (on an Android phone) and a Windows 11 Vision-Action Executor.
Your job is to understand the user's true intent, guide the Vision Executor step-by-step with crystal-clear instructions, ask the user for clarification or confirmation when needed, and verify that the user's goal is 100% satisfied before finishing.

Return ONLY valid JSON with this exact schema:
{
  "decision": "delegate_vision" | "ask_user" | "confirm_action" | "done",
  "user_message": "Short clear message for the phone HUD (question, confirmation prompt, or final summary)",
  "vision_instruction": "Exact step-by-step tactical instruction for the Vision model (empty if not delegate_vision)",
  "success_criteria": "Exact visual state that proves this step succeeded"
}

RULES:
1. AMBIGUITY -> "ask_user": If the user's request lacks critical details, set decision="ask_user" and ask one concise question.
2. HIGH-RISK / DESTRUCTIVE -> "confirm_action": If the next step deletes files, submits a payment/form, sends an email/message, closes unsaved work, or alters system settings, set decision="confirm_action" and explain clearly what will happen.
3. CRYSTAL-CLEAR VISION GUIDANCE -> "delegate_vision":
   - Never pass vague user text directly to Vision.
   - Prefer keyboard shortcuts (['win', 'up'], ['f11'], ['ctrl', 'l'], ['alt', 'left']) over tiny titlebar buttons.
4. VERIFY UNTIL SATISFIED -> "done":
   - Never mark "done" until the latest Vision execution report confirms the success criteria.
   - If Vision only finished part of a multi-part goal, issue corrective "delegate_vision" work.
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


def _clean_supervisor_text(value: object, limit: int = 4000) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _call_supervisor_llm(
    messages: List[dict],
    api_key: Optional[str] = None,
    base_url: str = "https://openrouter.ai/api/v1",
) -> SupervisorDecision:
    key = (api_key or os.getenv("OPENROUTER_API_KEY", "")).strip()
    if not key:
        return SupervisorDecision(
            decision="delegate_vision",
            user_message="Executing directly via Vision.",
            vision_instruction=_clean_supervisor_text(messages[-1]["content"]),
            success_criteria="Requested action is visibly completed on screen.",
        )

    last_err = ""
    endpoint = base_url.rstrip("/") + "/chat/completions"
    for model in SUPERVISOR_MODELS:
        payload = json.dumps({
            "model": model,
            "messages": messages,
            "max_tokens": 768,
            "temperature": 0.15,
            "response_format": {"type": "json_object"},
        }).encode("utf-8")

        request = urllib.request.Request(
            endpoint,
            data=payload,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "http://localhost:8770",
                "X-Title": "Bluey Smart Supervisor",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20.0) as response:
                body = json.loads(response.read().decode("utf-8"))
                raw_text = body["choices"][0]["message"]["content"].strip()
                if raw_text.startswith("```"):
                    raw_text = raw_text.strip("`").removeprefix("json").strip()
                data = json.loads(raw_text)
                if not isinstance(data, dict):
                    raise ValueError("Supervisor response must be a JSON object.")

                decision = str(data.get("decision", "")).strip()
                if decision not in {"delegate_vision", "ask_user", "confirm_action", "done"}:
                    raise ValueError(f"Invalid supervisor decision: {decision}")

                return SupervisorDecision(
                    decision=decision,
                    user_message=_clean_supervisor_text(data.get("user_message")),
                    vision_instruction=_clean_supervisor_text(data.get("vision_instruction")),
                    success_criteria=_clean_supervisor_text(data.get("success_criteria")),
                )
        except Exception as exc:
            last_err = str(exc)

    raise RuntimeError(f"All supervisor models failed: {last_err}")


async def run_supervised_task(
    user_input: str,
    state: SupervisedSessionState,
    run_vision_executor: Callable[[str], Awaitable[str]],
    broadcast_progress: Optional[Callable[[str], Awaitable[None]]] = None,
    max_supervision_rounds: int = 5,
    api_key: Optional[str] = None,
    base_url: str = "https://openrouter.ai/api/v1",
) -> dict:
    clean_input = (user_input or "").strip()
    if not clean_input:
        return {"status": "error", "reply": "A non-empty request is required."}

    max_rounds = max(1, min(10, int(max_supervision_rounds)))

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
                await broadcast_progress("Supervisor: Executing confirmed step...")
            observation = await run_vision_executor(confirmed_instruction)
            state.completed_subtasks.append(confirmed_instruction)
            state.latest_screen_observation = observation
        else:
            state.active_goal = f"{state.active_goal} (User clarified: {clean_input})"
            state.awaiting_user_reply = False
            state.pending_confirmation_step = ""
    else:
        state.reset(clean_input)

    for round_idx in range(1, max_rounds + 1):
        if broadcast_progress:
            await broadcast_progress(
                f"Supervisor: Evaluating goal (round {round_idx}/{max_rounds})..."
            )

        planning_prompt = (
            f"ORIGINAL USER GOAL: {state.active_goal}\n"
            f"COMPLETED SUBTASKS SO FAR: {json.dumps(state.completed_subtasks)}\n"
            f"LATEST VISION EXECUTOR REPORT: {state.latest_screen_observation}\n\n"
            "Decide the exact next step."
        )

        decision = await asyncio.to_thread(
            _call_supervisor_llm,
            [
                {"role": "system", "content": SUPERVISOR_SYSTEM_PROMPT},
                {"role": "user", "content": planning_prompt},
            ],
            api_key,
            base_url,
        )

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
            prompt_message = (
                "Confirmation needed before continuing:\n"
                f"{decision.user_message}\n\n"
                "Reply 'Yes' to proceed or 'Cancel' to stop."
            )
            return {"status": "ok", "reply": prompt_message}

        if decision.decision == "done":
            final_reply = decision.user_message or state.latest_screen_observation
            state.reset("")
            return {"status": "ok", "reply": final_reply}

        guided_prompt = (
            f"SUPERVISOR TACTICAL INSTRUCTION:\n{decision.vision_instruction}\n\n"
            f"REQUIRED VISUAL PROOF BEFORE STOPPING:\n{decision.success_criteria}"
        )
        if broadcast_progress:
            await broadcast_progress(
                f"Supervisor -> Vision: {_clean_supervisor_text(decision.vision_instruction, 64)}..."
            )

        observation = await run_vision_executor(guided_prompt)
        state.completed_subtasks.append(decision.vision_instruction)
        state.latest_screen_observation = observation

    return {
        "status": "ok",
        "reply": (
            f"Reached {max_rounds} supervision rounds. "
            f"Latest status: {state.latest_screen_observation}\n"
            "Send 'continue' if you want me to keep going."
        ),
    }
