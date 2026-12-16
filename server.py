import asyncio
from contextlib import asynccontextmanager
import hmac
import io
import json
import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import os

import httpx
import qrcode
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from agent_runner import AgentRunner
from config import CONFIG, SETTINGS, get_lan_ipv4
from cursor_engine import SmoothCursorEngine
from providers import (
    GitHubModelsProvider,
    NvidiaNimProvider,
    OllamaProvider,
    OpenRouterProvider,
    ProviderError,
)
from router import ModelRacer, classify_task
from smart_supervisor import SupervisedSessionState, run_supervised_task
from screen_and_input import (
    ActionExecutor,
    HostSafetyState,
    MouseStreamTracker,
    ScreenCaptureService,
    UiGroundingService,
    get_active_window_title,
)

WEB_INDEX_PATH = Path(__file__).resolve().parent / "web" / "index.html"
WEB_DIST_PATH = Path(__file__).resolve().parent / "web" / "dist"
PENDING_ACTION_TTL_SECONDS = 60.0
LOCALHOST_CLIENTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})
logger = logging.getLogger("bluey.host")


class LockedWebSocket:
    """Serializes ASGI sends from command handlers and background broadcasters."""

    def __init__(self, websocket: WebSocket) -> None:
        self._ws = websocket
        self._send_lock = asyncio.Lock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ws, name)

    def __hash__(self) -> int:
        return hash(self._ws)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, LockedWebSocket):
            return self._ws == other._ws
        return self._ws == other

    async def send_json(self, data: Any, mode: str = "text") -> None:
        async with self._send_lock:
            await self._ws.send_json(data, mode=mode)

    async def send_text(self, data: str) -> None:
        async with self._send_lock:
            await self._ws.send_text(data)

    async def send_bytes(self, data: bytes) -> None:
        async with self._send_lock:
            await self._ws.send_bytes(data)


def _extract_command_text(data: dict[str, Any]) -> str:
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
    raw = (
        data.get("text")
        or data.get("command")
        or data.get("prompt")
        or payload.get("text")
        or payload.get("command")
        or payload.get("prompt")
        or ""
    )
    return str(raw).strip()


@dataclass
class PendingApproval:
    pending_id: str
    action_payload: dict[str, Any]
    window_title: str
    expires_at: float


class SecretPayload(BaseModel):
    provider: str
    api_key: str


class ClearSecretPayload(BaseModel):
    provider: str


class ProviderSettingsPayload(BaseModel):
    nvidia_api_key: str = ""
    openrouter_api_key: str = ""
    primary_provider: str


class FreezePayload(BaseModel):
    frozen: bool


class TestPromptPayload(BaseModel):
    prompt: str
    lane: str | None = None


def _is_localhost(host: str | None) -> bool:
    return (host or "").strip().lower() in LOCALHOST_CLIENTS


def require_localhost(request: Request) -> None:
    client_host = request.client.host if request.client else None
    if not _is_localhost(client_host):
        raise HTTPException(
            status_code=403,
            detail="Host Web UI and configuration endpoints are restricted to localhost.",
        )


class BlueyHostRuntime:
    def __init__(
        self,
        overlay: Any,
        safety_state: HostSafetyState,
        cursor: SmoothCursorEngine | None = None,
    ):
        self.overlay = overlay
        self.safety_state = safety_state
        self.cursor = cursor if cursor is not None else SmoothCursorEngine(overlay=overlay)
        self.http_client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16)
        )
        self.nvidia = NvidiaNimProvider(self.http_client)
        self.openrouter = OpenRouterProvider(self.http_client, CONFIG.openrouter_base_url)
        self.ollama = OllamaProvider(self.http_client)
        self.github_models = GitHubModelsProvider(self.http_client)
        self.racer = ModelRacer(
            settings=SETTINGS,
            nvidia=self.nvidia,
            openrouter=self.openrouter,
            ollama=self.ollama,
            github_models=self.github_models,
        )
        self.screen_service = ScreenCaptureService(
            CONFIG.capture_width, CONFIG.capture_height, CONFIG.jpeg_quality
        )
        self.ui_grounding = UiGroundingService()
        self.action_executor = ActionExecutor(safety_state=safety_state)
        self.agent_runner = AgentRunner(
            racer=self.racer,
            screen_service=self.screen_service,
            ui_grounding=self.ui_grounding,
            overlay=overlay,
            action_executor=self.action_executor,
            cursor=self.cursor,
            safety_state=safety_state,
            broadcast_fn=self.broadcast_phones,
        )
        self.mouse_tracker = MouseStreamTracker(CONFIG.mouse_fps)

        self.phone_clients: set[LockedWebSocket] = set()
        self.dashboard_clients: set[LockedWebSocket] = set()
        self.pending_approvals: dict[str, PendingApproval] = {}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.cursor_telemetry_task: asyncio.Task[None] | None = None
        self.recent_events: list[dict[str, Any]] = []
        self._agent_lock = asyncio.Lock()
        self.supervisor_state = SupervisedSessionState()
        self.agent_status: dict[str, Any] = {
            "working": False,
            "label": "Ready",
            "started_at": None,
        }

    def pairing_url(self) -> str:
        scheme = "wss" if (CONFIG.tls_certfile and CONFIG.tls_keyfile) else "ws"
        lan_ip = get_lan_ipv4()
        return f"{scheme}://{lan_ip}:{CONFIG.port}/ws?token={CONFIG.auth_token}"

    def public_status(self) -> dict[str, Any]:
        snap = SETTINGS.snapshot()
        return {
            "pairing_url": self.pairing_url(),
            "lan_ip": get_lan_ipv4(),
            "port": CONFIG.port,
            "tls_enabled": bool(CONFIG.tls_certfile and CONFIG.tls_keyfile),
            "phones_connected": len(self.phone_clients),
            "frozen": self.safety_state.frozen,
            "routing_mode": snap["routing_mode"],
            "race_width": snap["race_width"],
            "manual_provider": snap["manual_provider"],
            "manual_model": snap["manual_model"],
            "recent_events": self.recent_events[-25:],
            "agent_status": dict(self.agent_status),
        }

    def record_event(self, kind: str, message: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        entry = {
            "ts": time.strftime("%H:%M:%S"),
            "kind": kind,
            "message": message,
            "meta": meta or {},
        }
        self.recent_events.append(entry)
        if len(self.recent_events) > 80:
            self.recent_events = self.recent_events[-80:]
        return entry

    async def broadcast_phones(self, payload: dict[str, Any]) -> None:
        if not self.phone_clients:
            return
        text = json.dumps(payload)
        dead: list[LockedWebSocket] = []
        for ws in list(self.phone_clients):
            try:
                await ws.send_text(text)
            except Exception:
                logger.exception("Phone WebSocket broadcast failed; removing closed connection.")
                dead.append(ws)
        for ws in dead:
            self.phone_clients.discard(ws)

    async def broadcast_dashboard(self, payload: dict[str, Any]) -> None:
        if not self.dashboard_clients:
            return
        text = json.dumps(payload)
        dead: list[LockedWebSocket] = []
        for ws in list(self.dashboard_clients):
            try:
                await ws.send_text(text)
            except Exception:
                logger.exception("Dashboard WebSocket broadcast failed; removing closed connection.")
                dead.append(ws)
        for ws in dead:
            self.dashboard_clients.discard(ws)

    async def push_dashboard_event(
        self, kind: str, message: str, meta: dict[str, Any] | None = None
    ) -> None:
        entry = self.record_event(kind, message, meta)
        await self.broadcast_dashboard({"type": "activity", "entry": entry})

    async def set_frozen(self, frozen: bool, source: str = "host") -> None:
        self.safety_state.set_frozen(frozen)
        if frozen:
            self.hide_pointer()
        await self._broadcast_frozen_state(source)

    async def _broadcast_frozen_state(self, source: str) -> None:
        state = self.safety_state.frozen
        await self.broadcast_phones({"type": "freeze_status", "frozen": state})
        await self.broadcast_dashboard({"type": "status", "status": self.public_status()})
        await self.push_dashboard_event(
            "safety",
            f"Input {'FROZEN' if state else 'RESUMED'} ({source}).",
        )

    def set_frozen_threadsafe(self, frozen: bool, source: str = "hotkey") -> None:
        self.safety_state.set_frozen(frozen)
        if frozen:
            self.hide_pointer()
        if self.loop and self.loop.is_running() and not self.loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self._broadcast_frozen_state(source), self.loop
            )

    def hide_pointer(self) -> None:
        if hasattr(self.overlay, "hide_pointer"):
            self.overlay.hide_pointer()
        elif hasattr(self.overlay, "set_hint"):
            self.overlay.set_hint("")
            if not self._agent_lock.locked() and hasattr(self.overlay, "hide"):
                self.overlay.hide()
        elif hasattr(self.overlay, "hide"):
            self.overlay.hide()

    def _prune_expired_approvals(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self.pending_approvals.items() if v.expires_at <= now]
        for key in expired:
            self.pending_approvals.pop(key, None)

    def create_pending_approval(
        self, action_payload: dict[str, Any], window_title: str
    ) -> str:
        self._prune_expired_approvals()
        pending_id = uuid.uuid4().hex
        self.pending_approvals[pending_id] = PendingApproval(
            pending_id=pending_id,
            action_payload=dict(action_payload),
            window_title=window_title,
            expires_at=time.monotonic() + PENDING_ACTION_TTL_SECONDS,
        )
        return pending_id

    async def confirm_pending_action(self, pending_id: str) -> dict[str, Any]:
        self._prune_expired_approvals()
        record = self.pending_approvals.pop(pending_id, None)
        if record is None:
            return {
                "type": "confirmation_result",
                "pending_id": pending_id,
                "status": "expired",
                "error": "Approval expired or not found.",
            }
        current_title = get_active_window_title().lower()
        if record.window_title and current_title != record.window_title.lower():
            return {
                "type": "confirmation_result",
                "pending_id": pending_id,
                "status": "context_changed",
                "error": "Active window changed before confirmation.",
            }
        approved_payload = dict(record.action_payload)
        approved_payload["confirmed"] = True
        result = await self.agent_runner.execute_action_payload(approved_payload)
        await self.push_dashboard_event(
            "action",
            f"Confirmed {approved_payload.get('action')} -> {result.get('status')}",
        )
        return {
            "type": "confirmation_result",
            "pending_id": pending_id,
            "status": result.get("status", "ok"),
            "result": result,
        }

    async def run_agent_turn_locked(
        self,
        prompt: str,
        image_b64: str | None = None,
        lane: str | None = None,
        phone_ws: WebSocket | None = None,
    ) -> dict[str, Any]:
        if self._agent_lock.locked():
            return {
                "type": "agent_result",
                "status": "error",
                "error": "Another agent turn is already running. Wait for it to finish.",
            }

        async with self._agent_lock:
            self.cursor.set_active_goal(prompt)
            self.cursor.set_working(True, "Bluey: Thinking…")
            self.agent_status = {
                "working": True,
                "label": "Preparing request",
                "started_at": time.time(),
            }
            await self.broadcast_dashboard(
                {"type": "agent_status", **self.agent_status}
            )

            try:
                async def on_progress(update: dict[str, Any]) -> None:
                    if phone_ws is not None:
                        try:
                            await phone_ws.send_text(json.dumps(update))
                        except Exception:
                            pass
                    stage = update.get("stage", "")
                    status_labels = {
                        "routed": f"Routing to {update.get('lane', 'model')} models",
                        "model_race": f"Comparing {update.get('lane', 'model')} models",
                        "model_fallback": "Switching to a backup model",
                        "tool_call": f"Using {update.get('tool', 'desktop')} tool",
                        "supervisor": str(update.get("message") or "Planning next step"),
                    }
                    if stage in status_labels:
                        self.agent_status["label"] = status_labels[stage]
                        await self.broadcast_dashboard(
                            {"type": "agent_status", **self.agent_status}
                        )
                    if stage == "routed":
                        await self.push_dashboard_event(
                            "route",
                            f"Lane: {update.get('lane')} ({update.get('reason')})",
                            update,
                        )
                    elif stage == "model_race":
                        racers = ", ".join(update.get("racers") or [])
                        await self.push_dashboard_event(
                            "race",
                            f"Racing [{racers}] on {update.get('lane')}",
                            update,
                        )
                    elif stage == "model_fallback":
                        await self.push_dashboard_event(
                            "fallback",
                            f"Failover: {update.get('from_model')} ({update.get('reason')}) -> {update.get('to_model')}",
                            update,
                        )
                    elif stage == "model_won":
                        await self.push_dashboard_event(
                            "winner",
                            f"Winner: {update.get('provider')}/{update.get('model')} in {update.get('latency_ms')} ms",
                            update,
                        )
                    elif stage == "tool_call":
                        await self.push_dashboard_event(
                            "tool",
                            f"Tool step {update.get('step')}: {update.get('tool')}",
                            update,
                        )

                try:
                    classification = classify_task(
                        prompt,
                        has_image=image_b64 is not None,
                        force_lane=lane,
                    )
                    use_supervisor = (
                        classification.use_tools
                        or self.supervisor_state.awaiting_user_reply
                    )

                    if use_supervisor:
                        last_outcome: dict[str, Any] | None = None
                        supervisor_pending: dict[str, Any] | None = None
                        first_image = image_b64

                        async def run_vision_executor(guided_prompt: str) -> str:
                            nonlocal last_outcome, supervisor_pending, first_image
                            outcome = await self.agent_runner.run_turn(
                                prompt=guided_prompt,
                                image_b64=first_image,
                                force_lane="vision",
                                on_update=on_progress,
                            )
                            first_image = None
                            last_outcome = {
                                "status": outcome.status,
                                "reply": outcome.reply,
                                "lane": outcome.lane,
                                "provider": outcome.winner_provider,
                                "model": outcome.winner_model,
                                "latency_ms": outcome.latency_ms,
                                "tool_calls": outcome.tool_calls,
                                "attempts": outcome.attempts,
                            }
                            if outcome.status == "needs_confirmation" and outcome.pending_action:
                                supervisor_pending = {
                                    "pending_action": outcome.pending_action,
                                    "action_result": outcome.action_result,
                                }
                                win_title = str((outcome.action_result or {}).get("window_title", ""))
                                return (
                                    f"Execution paused for confirmation. "
                                    f"Window: {win_title or 'unknown'}."
                                )
                            if outcome.status == "frozen":
                                return "Execution stopped because desktop input is frozen."
                            if outcome.status == "max_steps":
                                return outcome.reply
                            return outcome.reply or "The executor completed without additional text."

                        async def supervisor_progress(message: str) -> None:
                            await on_progress({
                                "stage": "supervisor",
                                "message": message,
                            })

                        supervised = await run_supervised_task(
                            user_input=prompt,
                            state=self.supervisor_state,
                            run_vision_executor=run_vision_executor,
                            broadcast_progress=supervisor_progress,
                            max_supervision_rounds=5,
                            api_key=SETTINGS.get_secret("openrouter"),
                            nvidia_api_key=SETTINGS.get_secret("nvidia"),
                        )

                        if supervisor_pending:
                            pending_action = supervisor_pending["pending_action"]
                            action_result = supervisor_pending["action_result"]
                            win_title = str((action_result or {}).get("window_title", ""))
                            pending_id = self.create_pending_approval(pending_action, win_title)
                            payload = {
                                "type": "agent_result",
                                "status": "needs_confirmation",
                                "reply": supervised["reply"],
                                "lane": "vision",
                                "pending_id": pending_id,
                                "pending_action": pending_action,
                                "action_result": action_result,
                            }
                            if last_outcome:
                                payload.update({
                                    "provider": last_outcome["provider"],
                                    "model": last_outcome["model"],
                                    "latency_ms": last_outcome["latency_ms"],
                                    "tool_calls": last_outcome["tool_calls"],
                                    "attempts": last_outcome["attempts"],
                                })
                            await self.push_dashboard_event(
                                "approval",
                                f"Paused for phone approval: {pending_action.get('action')} on {win_title}",
                            )
                            return payload

                        payload = {
                            "type": "agent_result",
                            "status": supervised["status"],
                            "reply": supervised["reply"],
                            "lane": "vision",
                        }
                        if last_outcome:
                            payload.update({
                                "provider": last_outcome["provider"],
                                "model": last_outcome["model"],
                                "latency_ms": last_outcome["latency_ms"],
                                "tool_calls": last_outcome["tool_calls"],
                                "attempts": last_outcome["attempts"],
                            })
                        return payload

                    outcome = await self.agent_runner.run_turn(
                        prompt=prompt,
                        image_b64=image_b64,
                        force_lane=lane,
                        on_update=on_progress,
                    )
                except (ProviderError, ValueError) as exc:
                    await self.push_dashboard_event("error", str(exc))
                    return {
                        "type": "agent_result",
                        "status": "error",
                        "error": str(exc),
                    }

                payload: dict[str, Any] = {
                    "type": "agent_result",
                    "status": outcome.status,
                    "reply": outcome.reply,
                    "lane": outcome.lane,
                    "provider": outcome.winner_provider,
                    "model": outcome.winner_model,
                    "latency_ms": outcome.latency_ms,
                    "tool_calls": outcome.tool_calls,
                    "attempts": outcome.attempts,
                }
                if outcome.status == "needs_confirmation" and outcome.pending_action:
                    win_title = str((outcome.action_result or {}).get("window_title", ""))
                    pending_id = self.create_pending_approval(outcome.pending_action, win_title)
                    payload["pending_id"] = pending_id
                    payload["pending_action"] = outcome.pending_action
                    payload["action_result"] = outcome.action_result
                    await self.push_dashboard_event(
                        "approval",
                        f"Paused for phone approval: {outcome.pending_action.get('action')} on {win_title}",
                    )
                elif outcome.action_result:
                    payload["action_result"] = outcome.action_result
                return payload
            finally:
                self.cursor.set_working(False)
                self.agent_status = {
                    "working": False,
                    "label": "Ready",
                    "started_at": None,
                }
                await self.broadcast_dashboard(
                    {"type": "agent_status", **self.agent_status}
                )

    async def handle_phone_command(self, ws: WebSocket, msg: dict[str, Any]) -> None:
        cmd = msg.get("cmd")

        if cmd == "ping":
            await ws.send_text(json.dumps({"type": "ack", "cmd": "ping", "status": "ok"}))
            return

        if cmd == "point_to":
            try:
                x = float(msg["x"])
                y = float(msg["y"])
            except (KeyError, TypeError, ValueError):
                await ws.send_text(json.dumps({"type": "error", "error": "Invalid point_to coordinates."}))
                return
            hint = str(msg.get("hint", "") or "")
            if self.safety_state.frozen:
                await ws.send_text(
                    json.dumps({"type": "pointer_result", "cmd": "point_to", "status": "frozen"})
                )
                return
            moved_x, moved_y = await self.cursor.smooth_move_norm(
                x,
                y,
                hint=hint,
                broadcast_fn=self.broadcast_phones,
            )
            if self.safety_state.frozen:
                await ws.send_text(
                    json.dumps({"type": "pointer_result", "cmd": "point_to", "status": "frozen"})
                )
                return
            await ws.send_text(
                json.dumps(
                    {
                        "type": "ack",
                        "cmd": "point_to",
                        "status": "ok",
                        "x": moved_x,
                        "y": moved_y,
                    }
                )
            )
            return

        if cmd == "hide_pointer":
            self.hide_pointer()
            await ws.send_text(json.dumps({"type": "ack", "cmd": "hide_pointer", "status": "ok"}))
            return

        if cmd == "capture_screen":
            frame = await asyncio.to_thread(self.screen_service.capture_jpeg_base64)
            await ws.send_text(json.dumps(frame))
            return

        if cmd == "set_frozen":
            await self.set_frozen(bool(msg.get("frozen")), source="phone")
            return

        if cmd == "set_provider":
            provider = str(msg.get("provider", "")).strip()
            model = msg.get("model")
            try:
                active = SETTINGS.set_manual_override(
                    provider, str(model) if isinstance(model, str) else None
                )
            except ValueError as exc:
                await ws.send_text(
                    json.dumps({"type": "provider_status", "status": "error", "error": str(exc)})
                )
                return
            resp = {"type": "provider_status", "status": "ok", **active}
            await self.broadcast_phones(resp)
            await self.broadcast_dashboard({"type": "status", "status": self.public_status()})
            await self.push_dashboard_event(
                "config", f"Phone switched provider -> {active['provider']} / {active['model']}"
            )
            return

        if cmd == "agent_turn":
            prompt = msg.get("prompt")
            image_b64 = msg.get("image_b64")
            lane = msg.get("lane")
            if not isinstance(prompt, str) or not prompt.strip():
                await ws.send_text(json.dumps({"type": "error", "error": "prompt is required."}))
                return
            result = await self.run_agent_turn_locked(
                prompt=prompt,
                image_b64=image_b64 if isinstance(image_b64, str) else None,
                lane=lane if isinstance(lane, str) else None,
                phone_ws=ws,
            )
            await ws.send_text(json.dumps(result))
            return

        if cmd == "confirm_action":
            pending_id = str(msg.get("pending_id", "")).strip()
            if not pending_id:
                await ws.send_text(json.dumps({"type": "error", "error": "pending_id is required."}))
                return
            result = await self.confirm_pending_action(pending_id)
            await ws.send_text(json.dumps(result))
            return

        if cmd == "action":
            payload = dict(msg)
            payload["confirmed"] = False
            result = await asyncio.to_thread(self.action_executor.execute_action, payload)
            await ws.send_text(json.dumps(result))
            return

        await ws.send_text(json.dumps({"type": "error", "error": f"Unknown cmd: {cmd}"}))

    async def shutdown(self) -> None:
        if self.cursor_telemetry_task is not None:
            self.cursor_telemetry_task.cancel()
            await asyncio.gather(self.cursor_telemetry_task, return_exceptions=True)
            self.cursor_telemetry_task = None
        self.mouse_tracker.stop()
        await self.http_client.aclose()


def create_app(runtime: BlueyHostRuntime) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        runtime.loop = asyncio.get_running_loop()
        runtime.mouse_tracker.start(runtime.loop, runtime.broadcast_phones)
        runtime.cursor_telemetry_task = asyncio.create_task(
            runtime.cursor.run_telemetry_loop(runtime.broadcast_phones),
            name="cursor-telemetry",
        )
        try:
            await runtime.push_dashboard_event(
                "system",
                f"Bluey Host online at {runtime.pairing_url().split('?')[0]}",
            )
            yield
        finally:
            await runtime.shutdown()

    app = FastAPI(title="Bluey LOQ Host", lifespan=lifespan)
    if (WEB_DIST_PATH / "assets").is_dir():
        app.mount(
            "/assets",
            StaticFiles(directory=str(WEB_DIST_PATH / "assets")),
            name="web-assets",
        )

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_localhost)])
    async def index() -> HTMLResponse:
        built_index = WEB_DIST_PATH / "index.html"
        index_path = built_index if built_index.is_file() else WEB_INDEX_PATH
        return HTMLResponse(index_path.read_text(encoding="utf-8"))

    @app.get("/api/status", dependencies=[Depends(require_localhost)])
    async def api_status() -> dict[str, Any]:
        return {
            "status": runtime.public_status(),
            "settings": SETTINGS.snapshot(),
        }

    @app.get("/api/pairing/qr", dependencies=[Depends(require_localhost)])
    async def api_pairing_qr() -> Response:
        img = qrcode.make(runtime.pairing_url())
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return Response(
            content=buf.getvalue(),
            media_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    @app.put("/api/settings", dependencies=[Depends(require_localhost)])
    async def api_update_settings(patch: dict[str, Any]) -> dict[str, Any]:
        try:
            updated = SETTINGS.update(patch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        active_provider = (
            "auto" if updated["routing_mode"] == "auto" else updated["manual_provider"]
        )
        active_model = (
            f"racer (x{updated['race_width']})"
            if updated["routing_mode"] == "auto"
            else updated["manual_model"]
        )
        await runtime.broadcast_phones(
            {
                "type": "provider_status",
                "status": "ok",
                "provider": active_provider,
                "model": active_model,
            }
        )
        await runtime.broadcast_dashboard({"type": "status", "status": runtime.public_status()})
        await runtime.push_dashboard_event(
            "config",
            f"Saved routing ({updated['routing_mode']}, race x{updated['race_width']}).",
        )
        return {"settings": updated, "status": runtime.public_status()}

    @app.put("/api/provider-settings", dependencies=[Depends(require_localhost)])
    async def api_save_provider_settings(
        payload: ProviderSettingsPayload,
    ) -> dict[str, Any]:
        try:
            updated = SETTINGS.save_provider_settings(
                nvidia_api_key=payload.nvidia_api_key,
                openrouter_api_key=payload.openrouter_api_key,
                primary_provider=payload.primary_provider,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            logger.error("Could not persist provider settings to .env: %s", exc)
            raise HTTPException(
                status_code=500,
                detail="Could not persist provider settings to .env.",
            ) from exc

        await runtime.push_dashboard_event(
            "security", "Saved API provider settings to the local environment file."
        )
        return {"settings": updated}

    @app.post("/api/secrets", dependencies=[Depends(require_localhost)])
    async def api_save_secret(payload: SecretPayload) -> dict[str, Any]:
        try:
            SETTINGS.set_secret(payload.provider, payload.api_key)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await runtime.push_dashboard_event(
            "security", f"Saved {payload.provider} API key in Windows Credential Manager."
        )
        return {"settings": SETTINGS.snapshot()}

    @app.delete("/api/secrets", dependencies=[Depends(require_localhost)])
    async def api_clear_secret(payload: ClearSecretPayload) -> dict[str, Any]:
        try:
            still_has_env = SETTINGS.clear_secret(payload.provider)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await runtime.push_dashboard_event(
            "security",
            f"Removed saved {payload.provider} key from Credential Manager"
            + (" (env key still active)." if still_has_env else "."),
        )
        return {"settings": SETTINGS.snapshot()}

    @app.post("/api/freeze", dependencies=[Depends(require_localhost)])
    async def api_freeze(payload: FreezePayload) -> dict[str, Any]:
        await runtime.set_frozen(payload.frozen, source="web_ui")
        return {"status": runtime.public_status()}

    @app.get("/api/models/openrouter", dependencies=[Depends(require_localhost)])
    async def api_openrouter_models() -> dict[str, Any]:
        try:
            models = await runtime.openrouter.list_models(SETTINGS.get_secret("openrouter"))
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"count": len(models), "models": [m.to_dict() for m in models]}

    @app.get("/api/models/nvidia", dependencies=[Depends(require_localhost)])
    async def api_nvidia_models() -> dict[str, Any]:
        models = await runtime.nvidia.list_models()
        return {"count": len(models), "models": [m.to_dict() for m in models]}

    @app.get("/api/models/ollama", dependencies=[Depends(require_localhost)])
    async def api_ollama_models(base_url: str | None = None) -> dict[str, Any]:
        url = (base_url or SETTINGS.snapshot()["ollama_base_url"]).strip()
        connected, models, error = await runtime.ollama.list_models(url)
        return {
            "connected": connected,
            "count": len(models),
            "models": [m.to_dict() for m in models],
            "error": error,
        }

    @app.get("/api/models/github", dependencies=[Depends(require_localhost)])
    async def api_github_models(base_url: str | None = None) -> dict[str, Any]:
        url = (base_url or SETTINGS.snapshot()["github_models_base_url"]).strip()
        models, note = await runtime.github_models.list_models(
            SETTINGS.get_secret("github_models"), url
        )
        return {
            "count": len(models),
            "models": [m.to_dict() for m in models],
            "note": note,
        }

    @app.post("/api/agent/test", dependencies=[Depends(require_localhost)])
    async def api_agent_test(payload: TestPromptPayload) -> dict[str, Any]:
        return await runtime.run_agent_turn_locked(
            prompt=payload.prompt,
            lane=payload.lane,
        )

    @app.websocket("/ws/dashboard")
    async def ws_dashboard(websocket: WebSocket) -> None:
        client_host = websocket.client.host if websocket.client else None
        if not _is_localhost(client_host):
            await websocket.close(code=4003)
            return
        await websocket.accept()
        ws = LockedWebSocket(websocket)
        runtime.dashboard_clients.add(ws)
        try:
            await ws.send_text(
                json.dumps({"type": "status", "status": runtime.public_status()})
            )
            await ws.send_text(
                json.dumps({"type": "agent_status", **runtime.agent_status})
            )
            while True:
                await ws.receive_text()
        except WebSocketDisconnect as exc:
            logger.info(
                "Dashboard WebSocket disconnected: client=%s code=%s reason=%r",
                client_host,
                exc.code,
                getattr(exc, "reason", ""),
            )
        finally:
            runtime.dashboard_clients.discard(ws)

    async def _phone_ws_handler(websocket: WebSocket) -> None:
        client_host = websocket.client.host if websocket.client else "unknown"
        token = websocket.query_params.get("token", "")
        if not token or not hmac.compare_digest(token, CONFIG.auth_token):
            logger.warning(
                "Phone WebSocket pairing rejected: client=%s code=4001 reason=invalid pairing token",
                client_host,
            )
            await websocket.close(code=4001)
            return

        accepted = False
        ws: LockedWebSocket | None = None
        try:
            await websocket.accept()
            accepted = True
            ws = LockedWebSocket(websocket)
            runtime.phone_clients.add(ws)
            logger.info("Phone WebSocket accepted: client=%s", client_host)

            snap = SETTINGS.snapshot()
            await ws.send_text(
                json.dumps({"type": "freeze_status", "frozen": runtime.safety_state.frozen})
            )
            await ws.send_text(
                json.dumps(
                    {
                        "type": "provider_status",
                        "status": "ok",
                        "provider": "auto"
                        if snap["routing_mode"] == "auto"
                        else snap["manual_provider"],
                        "model": f"racer (x{snap['race_width']})"
                        if snap["routing_mode"] == "auto"
                        else snap["manual_model"],
                    }
                )
            )
            await runtime.broadcast_dashboard(
                {"type": "status", "status": runtime.public_status()}
            )
            await runtime.push_dashboard_event(
                "phone",
                f"Phone connected ({client_host}).",
            )
            logger.info("Phone WebSocket handshake complete: client=%s", client_host)

            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    await ws.send_json(
                        {
                            "type": "error",
                            "error": "Malformed JSON payload.",
                            "message": "Invalid JSON payload.",
                            "recoverable": True,
                        }
                    )
                    continue
                if not isinstance(msg, dict):
                    await ws.send_json(
                        {
                            "type": "error",
                            "error": "Payload must be a JSON object.",
                            "message": "Payload must be a JSON object.",
                            "recoverable": True,
                        }
                    )
                    continue

                msg_type = str(msg.get("type", "command")).lower()
                if msg_type in ("ping", "heartbeat"):
                    await ws.send_json(
                        {"type": "pong", "ts": time.time()}
                    )
                    continue
                if msg_type in ("command", "phone_command", "chat", "prompt"):
                    command_text = _extract_command_text(msg)
                    if not command_text and not msg.get("cmd"):
                        await ws.send_json(
                            {
                                "type": "error",
                                "error": "Empty command received.",
                                "message": "Empty command received.",
                                "recoverable": True,
                            }
                        )
                        continue
                    if not msg.get("cmd"):
                        msg["cmd"] = "agent_turn"
                        msg["prompt"] = command_text
                    elif command_text:
                        msg["text"] = command_text

                try:
                    await runtime.handle_phone_command(ws, msg)
                except Exception:
                    logger.exception(
                        "Phone command failed: client=%s cmd=%r",
                        client_host,
                        msg.get("cmd", msg_type),
                    )
                    await ws.send_json(
                        {
                            "type": "error",
                            "error": "Host command failed.",
                            "message": "Host command failed unexpectedly.",
                            "recoverable": True,
                        }
                    )
        except WebSocketDisconnect as exc:
            logger.info(
                "Phone WebSocket disconnected: client=%s code=%s reason=%r",
                client_host,
                exc.code,
                getattr(exc, "reason", ""),
            )
        except Exception:
            logger.exception("Phone WebSocket failed: client=%s", client_host)
            if accepted and ws is not None:
                try:
                    await ws.send_json(
                        {
                            "type": "error",
                            "error": "Internal host error during WebSocket handling.",
                            "message": "Internal host error during WebSocket handling.",
                            "recoverable": True,
                        }
                    )
                except Exception:
                    logger.exception("Could not send phone WebSocket error frame: client=%s", client_host)
                try:
                    await websocket.close(code=1011, reason="Internal host error")
                except Exception:
                    logger.exception("Could not close failed phone WebSocket: client=%s", client_host)
        finally:
            if ws is not None:
                runtime.phone_clients.discard(ws)
            if accepted:
                try:
                    await runtime.broadcast_dashboard(
                        {"type": "status", "status": runtime.public_status()}
                    )
                    await runtime.push_dashboard_event("phone", "Phone disconnected.")
                except Exception:
                    logger.exception("Phone WebSocket cleanup failed: client=%s", client_host)

    # Expose phone WebSocket on both /ws and / for full compatibility
    app.add_api_websocket_route("/ws", _phone_ws_handler)
    app.add_api_websocket_route("/", _phone_ws_handler)

    return app