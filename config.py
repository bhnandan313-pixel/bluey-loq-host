import json
import os
import re
import secrets
import socket
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dotenv import load_dotenv
import keyring
from keyring.errors import KeyringError, PasswordDeleteError

PROJECT_ROOT = Path(__file__).resolve().parent
ENV_FILE = PROJECT_ROOT / ".env"
load_dotenv(ENV_FILE)

SETTINGS_FILE = PROJECT_ROOT / "bluey_settings.json"

KEYRING_SERVICE = "BlueyLoqHost"
KEYRING_NVIDIA_KEY = "nvidia-api-key"
KEYRING_OPENROUTER_KEY = "openrouter-api-key"
KEYRING_GITHUB_KEY = "github-models-api-key"
LANE_DEFAULTS_VERSION = 1
_ENV_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")

PROVIDER_NAMES = ("nvidia", "openrouter", "ollama", "github_models")
TASK_LANES = ("vision", "tool_calling", "reasoning", "simple")
ALL_QUEUES = (*TASK_LANES, "global_fallback")
PRIMARY_PROVIDER = os.getenv("PRIMARY_PROVIDER", "nvidia").strip().lower()
if PRIMARY_PROVIDER not in ("nvidia", "openrouter"):
    print(
        f"[CONFIG] Unsupported PRIMARY_PROVIDER={PRIMARY_PROVIDER!r}; using nvidia.",
        flush=True,
    )
    PRIMARY_PROVIDER = "nvidia"

_NVIDIA_VISION_MODELS = (
    "nvidia/nemotron-nano-12b-v2-vl",
    "meta/llama-3.2-90b-vision-instruct",
    "meta/llama-3.2-11b-vision-instruct",
)
_OPENROUTER_VISION_MODELS = (
    "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free",
    "nvidia/nemotron-3.5-super-vl:free",
)
_NVIDIA_TEXT_MODELS = (
    "nvidia/llama-3.3-nemotron-super-49b-v1",
    "meta/llama-3.3-70b-instruct",
    "qwen/qwen2.5-72b-instruct",
)
_OPENROUTER_TEXT_MODELS = (
    "nvidia/nemotron-3-ultra:free",
    "meta-llama/llama-3.3-70b-instruct:free",
    "openai/gpt-4.1-mini",
)


def _ordered_api_targets(
    nvidia_models: tuple[str, ...], openrouter_models: tuple[str, ...]
) -> list[dict[str, str]]:
    if PRIMARY_PROVIDER == "openrouter":
        providers = (
            ("openrouter", openrouter_models),
            ("nvidia", nvidia_models),
        )
    else:
        providers = (
            ("nvidia", nvidia_models),
            ("openrouter", openrouter_models),
        )
    return [
        {"provider": provider, "model": model}
        for provider, models in providers
        for model in models
    ]


def _merge_lane_targets(
    defaults: list[dict[str, str]], configured: list[dict[str, str]]
) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    targets = defaults + configured
    provider_rank = {
        PRIMARY_PROVIDER: 0,
        "openrouter" if PRIMARY_PROVIDER == "nvidia" else "nvidia": 1,
        "ollama": 2,
        "github_models": 3,
    }
    for target in sorted(targets, key=lambda item: provider_rank.get(item["provider"], 4)):
        key = (target["provider"], target["model"])
        if key not in seen:
            seen.add(key)
            merged.append(target)
    return merged


def _nvidia_env_key() -> str:
    for name in ("NVIDIA_API_KEY", "NVAPI_KEY", "NIM_API_KEY"):
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def _write_env_values(path: Path, values: dict[str, str]) -> None:
    """Atomically update selected .env assignments while preserving other settings."""
    for key, value in values.items():
        if not key.isidentifier() or any(char in value for char in "\r\n\0"):
            raise ValueError("API settings contain an invalid environment value.")

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []

    updated: set[str] = set()
    output: list[str] = []
    for line in lines:
        match = _ENV_ASSIGNMENT.match(line)
        key = match.group(1) if match else ""
        if key not in values:
            output.append(line)
        elif key not in updated:
            output.append(f"{key}={json.dumps(values[key])}")
            updated.add(key)

    for key, value in values.items():
        if key not in updated:
            output.append(f"{key}={json.dumps(value)}")

    temp_path = path.with_name(path.name + ".tmp")
    try:
        temp_path.write_text("\n".join(output) + "\n", encoding="utf-8")
        temp_path.replace(path)
    except OSError as exc:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            raise OSError(
                "Could not persist API settings or remove the temporary credential file."
            ) from cleanup_error
        raise OSError("Could not persist API settings to .env.") from exc


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        print(
            f"[CONFIG] Invalid integer for {name}={raw!r}; using {default}.",
            flush=True,
        )
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _get_secret(env_name: str, keyring_key: str) -> str:
    env_val = os.getenv(env_name, "").strip()
    if env_val:
        return env_val
    try:
        return (keyring.get_password(KEYRING_SERVICE, keyring_key) or "").strip()
    except KeyringError as exc:
        print(
            f"[SECURITY] Could not read Credential Manager ({keyring_key}): {exc}",
            flush=True,
        )
        return ""


def _get_auth_token() -> str:
    token = os.getenv("BLUEY_AUTH_TOKEN", "").strip()
    if not token or token == "bluey-loq-dev-token" or len(token) < 32:
        token = secrets.token_urlsafe(32)
        print(
            "[SECURITY] Generated one-run pairing token. Scan the Web UI QR after each restart.",
            flush=True,
        )
    return token


def validate_http_url(url: str, field_name: str) -> str:
    normalized = url.strip().rstrip("/")
    parsed = urlsplit(normalized)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{field_name} must be a valid http:// or https:// URL.")
    return normalized


def get_lan_ipv4() -> str:
    """Detect active Wi-Fi, Ethernet, or USB-tether IPv4 address even without internet."""
    for probe_host, probe_port in (("8.8.8.8", 80), ("10.255.255.255", 1)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.5)
            sock.connect((probe_host, probe_port))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        except OSError:
            pass
        finally:
            sock.close()

    try:
        _, _, addresses = socket.gethostbyname_ex(socket.gethostname())
        for ip in addresses:
            if ip and not ip.startswith(("127.", "169.254.")):
                return ip
    except OSError:
        pass

    return "127.0.0.1"


@dataclass(frozen=True)
class HostConfig:
    bind_host: str = os.getenv("BLUEY_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port: int = _env_int("BLUEY_PORT", 8765)
    auth_token: str = _get_auth_token()
    capture_width: int = _env_int("BLUEY_CAPTURE_WIDTH", 1280)
    capture_height: int = _env_int("BLUEY_CAPTURE_HEIGHT", 720)
    jpeg_quality: int = min(95, _env_int("BLUEY_JPEG_QUALITY", 75))
    openrouter_base_url: str = (
        os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip().rstrip("/")
        or "https://openrouter.ai/api/v1"
    )
    ollama_base_url: str = (
        os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").strip().rstrip("/")
        or "http://127.0.0.1:11434"
    )
    github_models_base_url: str = (
        os.getenv("GITHUB_MODELS_BASE_URL", "https://models.github.ai/inference").strip().rstrip("/")
        or "https://models.github.ai/inference"
    )
    tls_certfile: str = os.getenv("BLUEY_TLS_CERTFILE", "").strip()
    tls_keyfile: str = os.getenv("BLUEY_TLS_KEYFILE", "").strip()
    agent_max_steps: int = _env_int("AGENT_MAX_STEPS", 6)
    default_race_width: int = min(4, _env_int("BLUEY_RACE_WIDTH", 2))
    open_browser: bool = _env_bool("BLUEY_OPEN_BROWSER", True)
    mouse_fps: int = 30
    destructive_window_keywords: tuple[str, ...] = (
        "powershell",
        "cmd.exe",
        "windows terminal",
        "command prompt",
        "bluey loq host",
        "bank",
        "payment",
        "checkout",
    )


CONFIG = HostConfig()


def default_routing_settings() -> dict[str, Any]:
    vision_targets = _ordered_api_targets(
        _NVIDIA_VISION_MODELS, _OPENROUTER_VISION_MODELS
    )
    text_targets = _ordered_api_targets(_NVIDIA_TEXT_MODELS, _OPENROUTER_TEXT_MODELS)
    local_vision = {"provider": "ollama", "model": "qwen3-vl:8b"}
    local_tools = {"provider": "ollama", "model": "qwen3.5:9b"}
    return {
        "routing_mode": "auto",  # "auto" (lane classifier + racer) or "manual"
        "race_width": CONFIG.default_race_width,
        "manual_provider": "openrouter",
        "manual_model": "google/gemini-2.5-flash",
        "primary_provider": PRIMARY_PROVIDER,
        "ollama_base_url": CONFIG.ollama_base_url,
        "github_models_base_url": CONFIG.github_models_base_url,
        "lanes": {
            "vision": vision_targets + [local_vision],
            "tool_calling": text_targets + [local_tools],
            "reasoning": text_targets + [local_tools],
            "simple": text_targets + [local_tools],
            "global_fallback": [
                local_tools,
                local_vision,
            ],
        },
    }


def _sanitize_targets(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        provider = str(entry.get("provider", "")).strip().lower()
        model = str(entry.get("model", "")).strip()
        if provider not in PROVIDER_NAMES or not model:
            continue
        key = (provider, model)
        if key not in seen:
            seen.add(key)
            cleaned.append({"provider": provider, "model": model})
    return cleaned


class SettingsStore:
    """Thread-safe runtime settings + Credential Manager wrapper."""

    def __init__(self, path: Path = SETTINGS_FILE):
        self._path = path
        self._lock = threading.RLock()
        self._settings = default_routing_settings()
        self._secrets: dict[str, str] = {
            "nvidia": self._get_nvidia_secret(),
            "openrouter": _get_secret("OPENROUTER_API_KEY", KEYRING_OPENROUTER_KEY),
            "github_models": _get_secret("GITHUB_TOKEN", KEYRING_GITHUB_KEY),
        }
        self._load_disk()

    @staticmethod
    def _get_nvidia_secret() -> str:
        env_value = _nvidia_env_key()
        if env_value:
            return env_value
        try:
            return (keyring.get_password(KEYRING_SERVICE, KEYRING_NVIDIA_KEY) or "").strip()
        except KeyringError as exc:
            print(f"[SECURITY] Could not read NVIDIA credential: {exc}", flush=True)
            return ""

    def _load_disk(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[CONFIG] Ignoring unreadable {self._path.name}: {exc}", flush=True)
            return
        if not isinstance(data, dict):
            return
        with self._lock:
            mode = str(data.get("routing_mode", self._settings["routing_mode"])).lower()
            if mode in ("auto", "manual"):
                self._settings["routing_mode"] = mode

            try:
                rw = int(data.get("race_width", self._settings["race_width"]))
                self._settings["race_width"] = max(1, min(4, rw))
            except (TypeError, ValueError):
                pass

            mp = str(data.get("manual_provider", "")).strip().lower()
            if mp in PROVIDER_NAMES:
                self._settings["manual_provider"] = mp
            mm = str(data.get("manual_model", "")).strip()
            if mm:
                self._settings["manual_model"] = mm

            for url_key in ("ollama_base_url", "github_models_base_url"):
                raw_url = data.get(url_key)
                if isinstance(raw_url, str) and raw_url.strip():
                    try:
                        self._settings[url_key] = validate_http_url(raw_url, url_key)
                    except ValueError:
                        pass

            raw_lanes = data.get("lanes")
            if isinstance(raw_lanes, dict):
                try:
                    defaults_version = int(data.get("lane_defaults_version", 0))
                except (TypeError, ValueError):
                    defaults_version = 0
                merge_defaults = defaults_version < LANE_DEFAULTS_VERSION
                for queue_name in ALL_QUEUES:
                    if queue_name in raw_lanes:
                        configured = _sanitize_targets(raw_lanes[queue_name])
                        self._settings["lanes"][queue_name] = (
                            _merge_lane_targets(
                                self._settings["lanes"][queue_name], configured
                            )
                            if merge_defaults
                            else configured
                        )

    def _save_disk(self) -> None:
        settings_payload = dict(self._settings)
        settings_payload["lane_defaults_version"] = LANE_DEFAULTS_VERSION
        payload = json.dumps(settings_payload, indent=2)
        tmp_path = self._path.with_suffix(".tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        tmp_path.replace(self._path)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "routing_mode": self._settings["routing_mode"],
                "race_width": self._settings["race_width"],
                "manual_provider": self._settings["manual_provider"],
                "manual_model": self._settings["manual_model"],
                "primary_provider": PRIMARY_PROVIDER,
                "ollama_base_url": self._settings["ollama_base_url"],
                "github_models_base_url": self._settings["github_models_base_url"],
                "openrouter_base_url": CONFIG.openrouter_base_url,
                "lanes": {
                    k: [dict(item) for item in v]
                    for k, v in self._settings["lanes"].items()
                },
                "credentials": {
                    "nvidia_configured": bool(self._secrets["nvidia"]),
                    "nvidia_from_env": bool(_nvidia_env_key()),
                    "nvidia_key_status": (
                        "Configured (nvapi-••••)"
                        if self._secrets["nvidia"]
                        else "Not configured"
                    ),
                    "openrouter_configured": bool(self._secrets["openrouter"]),
                    "openrouter_from_env": bool(os.getenv("OPENROUTER_API_KEY", "").strip()),
                    "openrouter_key_status": (
                        "Configured (sk-or-••••)"
                        if self._secrets["openrouter"]
                        else "Not configured"
                    ),
                    "github_models_configured": bool(self._secrets["github_models"]),
                    "github_models_from_env": bool(os.getenv("GITHUB_TOKEN", "").strip()),
                },
            }

    def save_provider_settings(
        self,
        nvidia_api_key: str,
        openrouter_api_key: str,
        primary_provider: str,
    ) -> dict[str, Any]:
        global PRIMARY_PROVIDER

        provider = primary_provider.strip().lower()
        if provider not in ("nvidia", "openrouter"):
            raise ValueError("primary_provider must be 'nvidia' or 'openrouter'.")

        supplied_nvidia_key = nvidia_api_key.strip()
        supplied_openrouter_key = openrouter_api_key.strip()
        if any(
            char in value
            for value in (supplied_nvidia_key, supplied_openrouter_key)
            for char in "\r\n\0"
        ):
            raise ValueError("API keys cannot contain newlines or null characters.")

        with self._lock:
            nvidia_key = supplied_nvidia_key or self._secrets["nvidia"]
            openrouter_key = supplied_openrouter_key or self._secrets["openrouter"]
            _write_env_values(
                ENV_FILE,
                {
                    "NVIDIA_API_KEY": nvidia_key,
                    "OPENROUTER_API_KEY": openrouter_key,
                    "PRIMARY_PROVIDER": provider,
                },
            )

            os.environ["NVIDIA_API_KEY"] = nvidia_key
            os.environ["OPENROUTER_API_KEY"] = openrouter_key
            os.environ["PRIMARY_PROVIDER"] = provider
            self._secrets["nvidia"] = nvidia_key
            self._secrets["openrouter"] = openrouter_key
            self._settings["primary_provider"] = provider
            PRIMARY_PROVIDER = provider
            return self.snapshot()

    def get_secret(self, provider: str) -> str:
        with self._lock:
            return self._secrets.get(provider, "")

    def set_secret(self, provider: str, api_key: str) -> bool:
        key_map = {
            "nvidia": KEYRING_NVIDIA_KEY,
            "openrouter": KEYRING_OPENROUTER_KEY,
            "github_models": KEYRING_GITHUB_KEY,
        }
        if provider not in key_map:
            raise ValueError(f"Provider {provider!r} does not use an API key.")
        cleaned = api_key.strip()
        if not cleaned:
            raise ValueError("API key cannot be empty.")
        keyring.set_password(KEYRING_SERVICE, key_map[provider], cleaned)
        with self._lock:
            self._secrets[provider] = cleaned
        return True

    def clear_secret(self, provider: str) -> bool:
        key_map = {
            "nvidia": (
                ("NVIDIA_API_KEY", "NVAPI_KEY", "NIM_API_KEY"),
                KEYRING_NVIDIA_KEY,
            ),
            "openrouter": (("OPENROUTER_API_KEY",), KEYRING_OPENROUTER_KEY),
            "github_models": (("GITHUB_TOKEN",), KEYRING_GITHUB_KEY),
        }
        if provider not in key_map:
            raise ValueError(f"Provider {provider!r} does not use an API key.")
        env_names, keyring_key = key_map[provider]
        try:
            keyring.delete_password(KEYRING_SERVICE, keyring_key)
        except PasswordDeleteError:
            pass

        if provider == "github_models":
            env_fallback = os.getenv("GITHUB_TOKEN", "").strip()
            with self._lock:
                self._secrets[provider] = env_fallback
            return bool(env_fallback)

        with self._lock:
            _write_env_values(ENV_FILE, {name: "" for name in env_names})
            for name in env_names:
                os.environ.pop(name, None)
            self._secrets[provider] = ""
        return False

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "routing_mode" in patch:
                mode = str(patch["routing_mode"]).strip().lower()
                if mode not in ("auto", "manual"):
                    raise ValueError("routing_mode must be 'auto' or 'manual'.")
                self._settings["routing_mode"] = mode

            if "race_width" in patch:
                try:
                    rw = int(patch["race_width"])
                except (TypeError, ValueError) as exc:
                    raise ValueError("race_width must be an integer between 1 and 4.") from exc
                if not 1 <= rw <= 4:
                    raise ValueError("race_width must be between 1 and 4.")
                self._settings["race_width"] = rw

            if "manual_provider" in patch:
                mp = str(patch["manual_provider"]).strip().lower()
                if mp not in PROVIDER_NAMES:
                    raise ValueError(f"manual_provider must be one of {PROVIDER_NAMES}.")
                self._settings["manual_provider"] = mp

            if "manual_model" in patch:
                mm = str(patch["manual_model"]).strip()
                if not mm:
                    raise ValueError("manual_model cannot be empty.")
                self._settings["manual_model"] = mm

            if "ollama_base_url" in patch:
                self._settings["ollama_base_url"] = validate_http_url(
                    str(patch["ollama_base_url"]), "Ollama URL"
                )

            if "github_models_base_url" in patch:
                self._settings["github_models_base_url"] = validate_http_url(
                    str(patch["github_models_base_url"]), "GitHub Models URL"
                )

            if "lanes" in patch:
                raw_lanes = patch["lanes"]
                if not isinstance(raw_lanes, dict):
                    raise ValueError("lanes must be an object mapping lane names to model lists.")
                for queue_name in ALL_QUEUES:
                    if queue_name in raw_lanes:
                        self._settings["lanes"][queue_name] = _sanitize_targets(
                            raw_lanes[queue_name]
                        )

            self._save_disk()
            return self.snapshot()

    def set_manual_override(self, provider: str, model: str | None = None) -> dict[str, str]:
        normalized = provider.strip().lower()
        if normalized == "auto":
            with self._lock:
                self._settings["routing_mode"] = "auto"
                self._save_disk()
                return {"provider": "auto", "model": f"racer (x{self._settings['race_width']})"}
        if normalized not in PROVIDER_NAMES:
            raise ValueError(f"provider must be 'auto' or one of {', '.join(PROVIDER_NAMES)}.")
        with self._lock:
            chosen_model = (model or "").strip()
            if not chosen_model:
                for lane in ALL_QUEUES:
                    for item in self._settings["lanes"].get(lane, []):
                        if item["provider"] == normalized:
                            chosen_model = item["model"]
                            break
                    if chosen_model:
                        break
            if not chosen_model:
                chosen_model = self._settings["manual_model"]
            self._settings["routing_mode"] = "manual"
            self._settings["manual_provider"] = normalized
            self._settings["manual_model"] = chosen_model
            self._save_disk()
            return {"provider": normalized, "model": chosen_model}


SETTINGS = SettingsStore()