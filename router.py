import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from config import SettingsStore
from providers import (
    GitHubModelsProvider,
    NvidiaNimProvider,
    OllamaProvider,
    OpenRouterProvider,
    ProviderError,
)

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]
logger = logging.getLogger("bluey.router")

_VISION_PATTERNS = re.compile(
    r"\b(screen|screenshot|look at|what'?s on|what is on|see my|read the|visible|"
    r"window|tab|monitor|display|inspect|where is|find the button|on my pc|on my laptop)\b",
    re.IGNORECASE,
)
_TOOL_PATTERNS = re.compile(
    r"\b(click|double[- ]?click|right[- ]?click|tap|type|enter text|scroll|point to|"
    r"point at|highlight|hover|press|hotkey|shortcut|ctrl\+|alt\+|win\+|close|open|"
    r"launch|switch to|select|submit|search bar|focus|hide pointer)\b",
    re.IGNORECASE,
)
_REASONING_PATTERNS = re.compile(
    r"\b(why|analyze|analyse|debug|compare|architect|design|refactor|plan|prove|"
    r"solve|algorithm|step[- ]by[- ]step|explain in detail|stack ?trace|exception|"
    r"optimize|calculate|derive|trade[- ]?offs?|code review)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TaskClassification:
    lane: str  # vision | tool_calling | reasoning | simple
    use_tools: bool
    reason: str


@dataclass(frozen=True)
class AttemptRecord:
    provider: str
    model: str
    status: str  # won | failed | cancelled
    latency_ms: int
    reason: str = ""
    error: str = ""


@dataclass(frozen=True)
class RaceResult:
    provider: str
    model: str
    lane: str
    latency_ms: int
    message: dict[str, Any]
    attempts: list[AttemptRecord] = field(default_factory=list)


def classify_task(
    prompt: str,
    *,
    has_image: bool = False,
    force_lane: str | None = None,
) -> TaskClassification:
    """Route prompts to the most token-efficient capability lane."""
    if force_lane in ("vision", "tool_calling", "reasoning", "simple"):
        return TaskClassification(
            lane=force_lane,
            use_tools=force_lane in ("vision", "tool_calling"),
            reason=f"explicit lane override ({force_lane})",
        )

    if has_image:
        return TaskClassification(
            lane="vision",
            use_tools=True,
            reason="image attached in conversation",
        )

    has_vision_intent = bool(_VISION_PATTERNS.search(prompt))
    has_tool_intent = bool(_TOOL_PATTERNS.search(prompt))
    has_reasoning_intent = bool(_REASONING_PATTERNS.search(prompt))

    if has_vision_intent:
        return TaskClassification(
            lane="vision",
            use_tools=True,
            reason="visual screen inspection requested",
        )
    if has_tool_intent:
        return TaskClassification(
            lane="tool_calling",
            use_tools=True,
            reason="desktop interaction requested",
        )
    if has_reasoning_intent or len(prompt) > 220:
        return TaskClassification(
            lane="reasoning",
            use_tools=False,
            reason="analytical or complex prompt (tools omitted to save tokens)",
        )
    return TaskClassification(
        lane="simple",
        use_tools=False,
        reason="lightweight text task (small model, tools omitted to save tokens)",
    )


class ModelRacer:
    """
    Races up to `race_width` models in parallel from the selected lane's queue.
    Takes the fastest valid response, cancels losing HTTP requests immediately,
    and automatically pulls backup models from the lane + global fallback on failure.
    """

    def __init__(
        self,
        settings: SettingsStore,
        nvidia: NvidiaNimProvider,
        openrouter: OpenRouterProvider,
        ollama: OllamaProvider,
        github_models: GitHubModelsProvider,
    ):
        self.settings = settings
        self.nvidia = nvidia
        self.openrouter = openrouter
        self.ollama = ollama
        self.github_models = github_models

    def _is_provider_ready(self, provider: str) -> bool:
        if provider == "ollama":
            return True
        if provider == "nvidia":
            return bool(self.settings.get_secret("nvidia"))
        if provider == "openrouter":
            return bool(self.settings.get_secret("openrouter"))
        if provider == "github_models":
            return bool(self.settings.get_secret("github_models"))
        return False

    def _build_candidate_queue(self, lane: str) -> tuple[list[dict[str, str]], int]:
        snap = self.settings.snapshot()
        if snap["routing_mode"] == "manual":
            primary = [{"provider": snap["manual_provider"], "model": snap["manual_model"]}]
            backups = snap["lanes"].get("global_fallback", [])
            raw_queue = primary + backups
            race_width = 1
        else:
            primary = snap["lanes"].get(lane, [])
            backups = snap["lanes"].get("global_fallback", [])
            raw_queue = primary + backups
            race_width = int(snap["race_width"])

        deduped: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for item in raw_queue:
            provider = item["provider"]
            model = item["model"]
            if not self._is_provider_ready(provider):
                continue
            key = (provider, model)
            if key not in seen:
                seen.add(key)
                deduped.append({"provider": provider, "model": model})

        primary_provider = (
            snap["manual_provider"]
            if snap["routing_mode"] == "manual"
            else snap["primary_provider"]
        )
        provider_rank = {
            primary_provider: 0,
            "openrouter" if primary_provider == "nvidia" else "nvidia": 1,
            "ollama": 2,
            "github_models": 3,
        }
        deduped.sort(key=lambda item: provider_rank.get(item["provider"], 4))
        return deduped, max(1, min(4, race_width))

    async def _invoke_single(
        self,
        provider: str,
        model: str,
        lane: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> tuple[dict[str, Any], int]:
        snap = self.settings.snapshot()
        started = time.perf_counter()
        if provider == "nvidia":
            message = await self.nvidia.complete(
                model=model,
                messages=messages,
                tools=tools,
                api_key=self.settings.get_secret("nvidia"),
                lane=lane,
            )
        elif provider == "openrouter":
            message = await self.openrouter.complete(
                model=model,
                messages=messages,
                tools=tools,
                api_key=self.settings.get_secret("openrouter"),
                lane=lane,
            )
        elif provider == "ollama":
            message = await self.ollama.complete(
                model=model,
                messages=messages,
                tools=tools,
                base_url=snap["ollama_base_url"],
            )
        elif provider == "github_models":
            message = await self.github_models.complete(
                model=model,
                messages=messages,
                tools=tools,
                api_key=self.settings.get_secret("github_models"),
                base_url=snap["github_models_base_url"],
            )
        else:
            raise ProviderError(
                f"Unknown provider: {provider}",
                provider=provider,
                model=model,
            )
        latency_ms = int((time.perf_counter() - started) * 1000)
        return message, latency_ms

    async def race(
        self,
        lane: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        on_progress: ProgressCallback | None = None,
    ) -> RaceResult:
        candidates, race_width = self._build_candidate_queue(lane)
        if any(candidate["provider"] == "ollama" for candidate in candidates):
            ollama_url = self.settings.snapshot()["ollama_base_url"]
            if not await self.ollama.is_available(ollama_url):
                candidates = [
                    candidate for candidate in candidates
                    if candidate["provider"] != "ollama"
                ]
        if not candidates:
            raise ProviderError(
                f"No configured models available for lane '{lane}'. "
                "Configure an NVIDIA/OpenRouter API key or a reachable Ollama model.",
                provider="router",
                model="",
                reason="no_candidates",
            )

        queue_index = 0
        active_tasks: dict[asyncio.Task[tuple[dict[str, Any], int]], tuple[str, str, float]] = {}
        attempts: list[AttemptRecord] = []
        last_error: ProviderError | None = None
        blocked_providers: set[str] = set()

        async def emit(payload: dict[str, Any]) -> None:
            if on_progress is not None:
                await on_progress({"type": "agent_update", **payload})

        def launch_next() -> bool:
            nonlocal queue_index
            while (
                queue_index < len(candidates)
                and candidates[queue_index]["provider"] in blocked_providers
            ):
                queue_index += 1
            if queue_index >= len(candidates):
                return False
            target = candidates[queue_index]
            active_providers = {active[0] for active in active_tasks.values()}
            if active_providers and target["provider"] not in active_providers:
                return False
            queue_index += 1
            provider = target["provider"]
            model = target["model"]
            task = asyncio.create_task(
                self._invoke_single(provider, model, lane, messages, tools),
                name=f"race:{provider}:{model}",
            )
            active_tasks[task] = (provider, model, time.perf_counter())
            return True

        while len(active_tasks) < race_width and launch_next():
            pass

        await emit(
            {
                "stage": "model_race",
                "lane": lane,
                "racers": [f"{p}/{m}" for p, m, _ in active_tasks.values()],
                "race_width": len(active_tasks),
                "backups_remaining": len(candidates) - queue_index,
            }
        )

        try:
            while active_tasks:
                done, _ = await asyncio.wait(
                    active_tasks.keys(),
                    return_when=asyncio.FIRST_COMPLETED,
                )

                for task in done:
                    if task not in active_tasks:
                        continue
                    provider, model, started = active_tasks.pop(task)
                    elapsed_ms = int((time.perf_counter() - started) * 1000)

                    try:
                        message, latency_ms = task.result()
                    except ProviderError as exc:
                        last_error = exc
                        attempts.append(
                            AttemptRecord(
                                provider=provider,
                                model=model,
                                status="failed",
                                latency_ms=elapsed_ms,
                                reason=exc.reason,
                                error=str(exc),
                            )
                        )
                        if exc.http_status in (401, 402, 403):
                            blocked_providers.add(provider)
                            next_provider = next(
                                (
                                    candidate["provider"]
                                    for candidate in candidates[queue_index:]
                                    if candidate["provider"] != provider
                                    and candidate["provider"] not in blocked_providers
                                ),
                                None,
                            )
                            logger.warning(
                                "[Router] Shifting from %s to %s after HTTP %s.",
                                provider,
                                next_provider or "remaining candidates",
                                exc.http_status,
                            )
                            cancelled: list[asyncio.Task[tuple[dict[str, Any], int]]] = []
                            for active_task, (active_provider, active_model, active_started) in list(
                                active_tasks.items()
                            ):
                                if active_provider == provider:
                                    active_task.cancel()
                                    cancelled.append(active_task)
                                    active_tasks.pop(active_task)
                                    attempts.append(
                                        AttemptRecord(
                                            provider=active_provider,
                                            model=active_model,
                                            status="cancelled",
                                            latency_ms=int(
                                                (time.perf_counter() - active_started) * 1000
                                            ),
                                            reason="provider_auth_or_billing_failure",
                                        )
                                    )
                            if cancelled:
                                await asyncio.gather(*cancelled, return_exceptions=True)
                            while len(active_tasks) < race_width and launch_next():
                                pass
                            continue
                        next_target = (
                            candidates[queue_index]
                            if queue_index < len(candidates)
                            else None
                        )
                        await emit(
                            {
                                "stage": "model_fallback",
                                "lane": lane,
                                "from_model": f"{provider}/{model}",
                                "to_model": (
                                    f"{next_target['provider']}/{next_target['model']}"
                                    if next_target
                                    else "remaining racers"
                                ),
                                "reason": exc.reason,
                                "error": str(exc),
                            }
                        )
                        if launch_next():
                            pass
                        continue
                    except Exception as exc:
                        last_error = ProviderError(
                            str(exc),
                            provider=provider,
                            model=model,
                            reason="unexpected_error",
                        )
                        attempts.append(
                            AttemptRecord(
                                provider=provider,
                                model=model,
                                status="failed",
                                latency_ms=elapsed_ms,
                                reason="unexpected_error",
                                error=str(exc),
                            )
                        )
                        launch_next()
                        continue

                    # Winner found! Cancel all slower in-flight tasks immediately.
                    attempts.append(
                        AttemptRecord(
                            provider=provider,
                            model=model,
                            status="won",
                            latency_ms=latency_ms,
                        )
                    )
                    for loser_task, (lp, lm, lstart) in list(active_tasks.items()):
                        loser_task.cancel()
                        attempts.append(
                            AttemptRecord(
                                provider=lp,
                                model=lm,
                                status="cancelled",
                                latency_ms=int((time.perf_counter() - lstart) * 1000),
                            )
                        )
                    if active_tasks:
                        await asyncio.gather(*active_tasks.keys(), return_exceptions=True)
                        active_tasks.clear()

                    await emit(
                        {
                            "stage": "model_won",
                            "lane": lane,
                            "provider": provider,
                            "model": model,
                            "latency_ms": latency_ms,
                        }
                    )
                    return RaceResult(
                        provider=provider,
                        model=model,
                        lane=lane,
                        latency_ms=latency_ms,
                        message=message,
                        attempts=attempts,
                    )
                while len(active_tasks) < race_width and launch_next():
                    pass
        finally:
            if active_tasks:
                for t in active_tasks:
                    t.cancel()
                await asyncio.gather(*active_tasks.keys(), return_exceptions=True)
                active_tasks.clear()

        summary = "; ".join(
            f"{a.provider}/{a.model} ({a.reason}: {a.error})"
            for a in attempts
            if a.status == "failed"
        )
        raise ProviderError(
            f"All {len(attempts)} model(s) failed for lane '{lane}': {summary or last_error}",
            provider="router",
            model="",
            reason="all_failed",
        )