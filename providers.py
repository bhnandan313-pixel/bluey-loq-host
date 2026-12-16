import json
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from agent_pipeline import openrouter_payload_defaults

_CONTEXT_MARKERS = (
    "context length",
    "context_length",
    "context window",
    "maximum context",
    "too many tokens",
    "token limit",
    "prompt is too long",
    "input is too long",
)
_QUOTA_MARKERS = (
    "insufficient_quota",
    "insufficient credits",
    "out of credits",
    "credit balance",
    "quota exceeded",
    "usage limit",
    "billing",
    "payment required",
)
_VISION_NAME_HINTS = ("-vl", "vl:", "vision", "llava", "minicpm-v", "pixtral", "moondream", "bakllava")
_REASONING_NAME_HINTS = ("r1", "qwq", "reasoning", "o1", "o3", "o4", "thinking", "qwen3")


@dataclass(frozen=True)
class ModelCatalogEntry:
    provider: str
    id: str
    name: str
    context_length: int | None = None
    supports_vision: bool = False
    supports_tools: bool = False
    supports_reasoning: bool = False
    is_free: bool = False
    pricing_label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ProviderError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        provider: str,
        model: str,
        http_status: int | None = None,
        reason: str = "provider_error",
    ):
        super().__init__(message)
        self.provider = provider
        self.model = model
        self.http_status = http_status
        self.reason = reason


def _classify_http_failure(status: int | None, body_text: str) -> str:
    lowered = body_text.casefold()
    if status == 402 or any(m in lowered for m in _QUOTA_MARKERS):
        return "out_of_tokens"
    if status == 429:
        return "rate_limited"
    if status in (401, 403):
        return "auth_error"
    if status == 413 or any(m in lowered for m in _CONTEXT_MARKERS):
        return "context_limit"
    if status is not None and status >= 500:
        return "upstream_5xx"
    return "provider_error"


def _extract_error_message(body_text: str) -> str:
    try:
        parsed = json.loads(body_text)
    except json.JSONDecodeError:
        return body_text.strip()[:400]
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()[:400]
        if isinstance(err, str) and err.strip():
            return err.strip()[:400]
        msg = parsed.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()[:400]
    return body_text.strip()[:400]


def _format_price_per_million(prompt_raw: Any, completion_raw: Any) -> tuple[bool, str]:
    try:
        p = float(prompt_raw)
        c = float(completion_raw)
    except (TypeError, ValueError):
        return False, ""
    if p == 0.0 and c == 0.0:
        return True, "Free"
    return False, f"${p * 1_000_000:.2f}/${c * 1_000_000:.2f} /1M"


def _openai_messages_to_ollama(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert canonical OpenAI-format messages (with image_url) into Ollama /api/chat format."""
    converted: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        out: dict[str, Any] = {"role": role}

        if role == "assistant":
            out["content"] = content if isinstance(content, str) else ""
            raw_calls = msg.get("tool_calls")
            if isinstance(raw_calls, list) and raw_calls:
                ollama_calls = []
                for call in raw_calls:
                    fn = call.get("function") or {}
                    args = fn.get("arguments", {})
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except json.JSONDecodeError:
                            args = {}
                    ollama_calls.append(
                        {
                            "function": {
                                "name": fn.get("name", ""),
                                "arguments": args if isinstance(args, dict) else {},
                            }
                        }
                    )
                out["tool_calls"] = ollama_calls
            converted.append(out)
            continue

        if role == "tool":
            out["content"] = content if isinstance(content, str) else json.dumps(content)
            if msg.get("name"):
                out["tool_name"] = msg["name"]
            converted.append(out)
            continue

        if isinstance(content, list):
            text_parts: list[str] = []
            images: list[str] = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    text_parts.append(part["text"])
                elif part.get("type") == "image_url":
                    url = (part.get("image_url") or {}).get("url", "")
                    if isinstance(url, str) and "," in url:
                        images.append(url.split(",", 1)[1])
                    elif isinstance(url, str) and url:
                        images.append(url)
            out["content"] = "\n".join(text_parts)
            if images:
                out["images"] = images
        else:
            out["content"] = str(content) if content is not None else ""
        converted.append(out)
    return converted


class OpenRouterProvider:
    def __init__(self, client: httpx.AsyncClient, base_url: str):
        self.client = client
        self.base_url = base_url.rstrip("/")

    async def list_models(self, api_key: str | None = None) -> list[ModelCatalogEntry]:
        headers = {"Accept": "application/json"}
        if api_key and api_key.strip():
            headers["Authorization"] = f"Bearer {api_key.strip()}"
        try:
            resp = await self.client.get(
                f"{self.base_url}/models",
                headers=headers,
                timeout=25.0,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Could not reach OpenRouter catalog: {exc}",
                provider="openrouter",
                model="",
                reason="network_error",
            ) from exc

        if resp.status_code >= 400:
            raise ProviderError(
                f"OpenRouter catalog HTTP {resp.status_code}: {_extract_error_message(resp.text)}",
                provider="openrouter",
                model="",
                http_status=resp.status_code,
                reason=_classify_http_failure(resp.status_code, resp.text),
            )

        payload = resp.json()
        raw_models = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(raw_models, list):
            raise ProviderError(
                "OpenRouter catalog returned unexpected JSON.",
                provider="openrouter",
                model="",
            )

        entries: list[ModelCatalogEntry] = []
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("id") or "").strip()
            if not model_id:
                continue
            name = str(item.get("name") or model_id).strip()
            ctx = item.get("context_length")
            context_length = ctx if isinstance(ctx, int) and not isinstance(ctx, bool) else None

            arch = item.get("architecture") if isinstance(item.get("architecture"), dict) else {}
            input_mods = [str(m).lower() for m in (arch.get("input_modalities") or [])]
            supported_params = [str(p).lower() for p in (item.get("supported_parameters") or [])]
            pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}

            supports_vision = "image" in input_mods or "vision" in model_id.lower()
            supports_tools = "tools" in supported_params
            supports_reasoning = (
                "reasoning" in supported_params
                or "include_reasoning" in supported_params
                or any(h in model_id.lower() for h in _REASONING_NAME_HINTS)
            )
            is_free, price_label = _format_price_per_million(
                pricing.get("prompt"), pricing.get("completion")
            )
            if ":free" in model_id.lower():
                is_free = True
                price_label = "Free"

            entries.append(
                ModelCatalogEntry(
                    provider="openrouter",
                    id=model_id,
                    name=name,
                    context_length=context_length,
                    supports_vision=supports_vision,
                    supports_tools=supports_tools,
                    supports_reasoning=supports_reasoning,
                    is_free=is_free,
                    pricing_label=price_label,
                )
            )

        entries.sort(key=lambda m: (not m.is_free, m.name.casefold(), m.id.casefold()))
        return entries

    async def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        api_key: str,
        lane: str = "simple",
    ) -> dict[str, Any]:
        if not api_key:
            raise ProviderError(
                "OpenRouter API key is not configured.",
                provider="openrouter",
                model=model,
                reason="auth_error",
            )
        body: dict[str, Any] = {
            "model": model.removeprefix("openrouter/"),
            "messages": messages,
            "stream": False,
        }
        body.update(openrouter_payload_defaults(lane))
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "http://127.0.0.1",
            "X-Title": "Bluey LOQ Host",
        }
        try:
            resp = await self.client.post(
                f"{self.base_url}/chat/completions",
                json=body,
                headers=headers,
                timeout=90.0,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"OpenRouter request failed: {exc}",
                provider="openrouter",
                model=model,
                reason="network_error",
            ) from exc

        if resp.status_code >= 400:
            msg = _extract_error_message(resp.text)
            raise ProviderError(
                f"OpenRouter HTTP {resp.status_code}: {msg}",
                provider="openrouter",
                model=model,
                http_status=resp.status_code,
                reason=_classify_http_failure(resp.status_code, resp.text),
            )

        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            err = data["error"]
            err_msg = str(err.get("message") or "OpenRouter error")
            code = err.get("code")
            status_code = code if isinstance(code, int) else None
            raise ProviderError(
                f"OpenRouter error: {err_msg}",
                provider="openrouter",
                model=model,
                http_status=status_code,
                reason=_classify_http_failure(status_code, err_msg),
            )

        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError(
                "OpenRouter response missing choices.",
                provider="openrouter",
                model=model,
            )
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ProviderError(
                "OpenRouter response missing assistant message.",
                provider="openrouter",
                model=model,
            )
        return message


class NvidiaNimProvider:
    """OpenAI-compatible client for NVIDIA NIM chat-completion models."""

    BASE_URL = "https://integrate.api.nvidia.com/v1"
    MODELS = (
        ("nvidia/nemotron-nano-12b-v2-vl", True, False, False),
        ("meta/llama-3.2-90b-vision-instruct", True, False, False),
        ("meta/llama-3.2-11b-vision-instruct", True, False, False),
        ("nvidia/llama-3.3-nemotron-super-49b-v1", False, True, True),
        ("meta/llama-3.3-70b-instruct", False, True, False),
        ("qwen/qwen2.5-72b-instruct", False, True, False),
    )

    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def list_models(self) -> list[ModelCatalogEntry]:
        return [
            ModelCatalogEntry(
                provider="nvidia",
                id=model,
                name=model,
                supports_vision=vision,
                supports_tools=tools,
                supports_reasoning=reasoning,
                pricing_label="NVIDIA NIM",
            )
            for model, vision, tools, reasoning in self.MODELS
        ]

    async def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        api_key: str,
        lane: str = "simple",
    ) -> dict[str, Any]:
        if not api_key.strip():
            raise ProviderError(
                "NVIDIA API key is not configured.",
                provider="nvidia",
                model=model,
                reason="auth_error",
            )

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        body.update(openrouter_payload_defaults(lane))
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        try:
            resp = await self.client.post(
                f"{self.BASE_URL}/chat/completions",
                json=body,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                timeout=90.0,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"NVIDIA NIM request failed: {exc}",
                provider="nvidia",
                model=model,
                reason="network_error",
            ) from exc

        if resp.status_code >= 400:
            message = _extract_error_message(resp.text)
            raise ProviderError(
                f"NVIDIA NIM HTTP {resp.status_code}: {message}",
                provider="nvidia",
                model=model,
                http_status=resp.status_code,
                reason=_classify_http_failure(resp.status_code, resp.text),
            )

        data = resp.json()
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError(
                "NVIDIA NIM response missing choices.",
                provider="nvidia",
                model=model,
            )
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ProviderError(
                "NVIDIA NIM response missing assistant message.",
                provider="nvidia",
                model=model,
            )
        return message


class OllamaProvider:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def is_available(self, base_url: str) -> bool:
        try:
            response = await self.client.get(
                f"{base_url.rstrip('/')}/api/tags",
                timeout=0.35,
            )
        except httpx.HTTPError:
            return False
        return response.status_code < 400

    async def list_models(self, base_url: str) -> tuple[bool, list[ModelCatalogEntry], str]:
        url = base_url.rstrip("/")
        try:
            resp = await self.client.get(f"{url}/api/tags", timeout=6.0)
        except httpx.HTTPError as exc:
            return False, [], f"Cannot reach Ollama at {url}: {exc}"

        if resp.status_code >= 400:
            return False, [], f"Ollama returned HTTP {resp.status_code}."

        try:
            data = resp.json()
        except ValueError:
            return False, [], "Ollama returned invalid JSON."

        raw_models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(raw_models, list):
            return False, [], "Ollama /api/tags missing models list."

        entries: list[ModelCatalogEntry] = []
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            lowered = name.lower()
            size_bytes = item.get("size")
            size_label = (
                f"Local · {size_bytes / (1024 ** 3):.1f} GB"
                if isinstance(size_bytes, (int, float)) and size_bytes > 0
                else "Local"
            )
            entries.append(
                ModelCatalogEntry(
                    provider="ollama",
                    id=name,
                    name=name,
                    supports_vision=any(h in lowered for h in _VISION_NAME_HINTS),
                    supports_tools=True,
                    supports_reasoning=any(h in lowered for h in _REASONING_NAME_HINTS),
                    is_free=True,
                    pricing_label=size_label,
                )
            )
        entries.sort(key=lambda m: m.id.casefold())
        return True, entries, ""

    async def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        base_url: str,
    ) -> dict[str, Any]:
        url = base_url.rstrip("/")
        body: dict[str, Any] = {
            "model": model,
            "messages": _openai_messages_to_ollama(messages),
            "stream": False,
        }
        if tools:
            body["tools"] = tools

        try:
            resp = await self.client.post(
                f"{url}/api/chat",
                json=body,
                timeout=180.0,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Ollama request failed: {exc}",
                provider="ollama",
                model=model,
                reason="network_error",
            ) from exc

        if resp.status_code >= 400:
            msg = _extract_error_message(resp.text)
            raise ProviderError(
                f"Ollama HTTP {resp.status_code}: {msg}",
                provider="ollama",
                model=model,
                http_status=resp.status_code,
                reason=_classify_http_failure(resp.status_code, resp.text),
            )

        data = resp.json()
        message = data.get("message") if isinstance(data, dict) else None
        if not isinstance(message, dict):
            raise ProviderError(
                "Ollama response missing message object.",
                provider="ollama",
                model=model,
            )
        return message


class GitHubModelsProvider:
    """OpenAI-compatible client supporting GitHub Models / Azure AI Foundry endpoints."""

    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    @staticmethod
    def _completions_url(base_url: str) -> str:
        clean = base_url.rstrip("/")
        if clean.endswith("/chat/completions"):
            return clean
        return f"{clean}/chat/completions"

    @staticmethod
    def _catalog_urls(base_url: str) -> list[str]:
        clean = base_url.rstrip("/")
        parsed = urlsplit(clean)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        candidates = [f"{clean}/models"]
        if parsed.netloc == "models.github.ai":
            candidates.insert(0, f"{origin}/catalog/models")
        return candidates

    async def list_models(
        self, api_key: str, base_url: str
    ) -> tuple[list[ModelCatalogEntry], str]:
        headers = {"Accept": "application/json"}
        if api_key.strip():
            headers["Authorization"] = f"Bearer {api_key.strip()}"

        last_err = ""
        for url in self._catalog_urls(base_url):
            try:
                resp = await self.client.get(url, headers=headers, timeout=15.0)
            except httpx.HTTPError as exc:
                last_err = str(exc)
                continue
            if resp.status_code >= 400:
                last_err = f"HTTP {resp.status_code}: {_extract_error_message(resp.text)}"
                continue
            try:
                payload = resp.json()
            except ValueError:
                last_err = "Invalid JSON from catalog"
                continue

            raw_items = (
                payload
                if isinstance(payload, list)
                else payload.get("data")
                if isinstance(payload, dict)
                else None
            )
            if not isinstance(raw_items, list):
                continue

            entries: list[ModelCatalogEntry] = []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                model_id = str(item.get("id") or item.get("name") or "").strip()
                if not model_id:
                    continue
                name = str(item.get("friendly_name") or item.get("name") or model_id).strip()
                mods = [str(m).lower() for m in (item.get("supported_input_modalities") or [])]
                caps = [str(c).lower() for c in (item.get("capabilities") or [])]
                entries.append(
                    ModelCatalogEntry(
                        provider="github_models",
                        id=model_id,
                        name=name,
                        supports_vision="image" in mods or "vision" in model_id.lower(),
                        supports_tools="tool-calling" in caps or "tools" in caps or True,
                        supports_reasoning="reasoning" in caps
                        or any(h in model_id.lower() for h in _REASONING_NAME_HINTS),
                        pricing_label="GitHub / Foundry",
                    )
                )
            entries.sort(key=lambda m: m.name.casefold())
            return entries, ""

        note = (
            f"Catalog unavailable ({last_err}). Note: GitHub Models retired July 30, 2026; "
            "you can point this URL to Azure AI Foundry or any OpenAI-compatible endpoint "
            "and type any model ID manually."
        )
        return [], note

    async def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        api_key: str,
        base_url: str,
    ) -> dict[str, Any]:
        if not api_key:
            raise ProviderError(
                "GitHub / OpenAI-compatible API token is not configured.",
                provider="github_models",
                model=model,
                reason="auth_error",
            )
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            resp = await self.client.post(
                self._completions_url(base_url),
                json=body,
                headers=headers,
                timeout=90.0,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"GitHub/OpenAI-compat request failed: {exc}",
                provider="github_models",
                model=model,
                reason="network_error",
            ) from exc

        if resp.status_code >= 400:
            msg = _extract_error_message(resp.text)
            raise ProviderError(
                f"GitHub/OpenAI-compat HTTP {resp.status_code}: {msg}",
                provider="github_models",
                model=model,
                http_status=resp.status_code,
                reason=_classify_http_failure(resp.status_code, resp.text),
            )

        data = resp.json()
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError(
                "GitHub/OpenAI-compat response missing choices.",
                provider="github_models",
                model=model,
            )
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ProviderError(
                "GitHub/OpenAI-compat response missing assistant message.",
                provider="github_models",
                model=model,
            )
        return message