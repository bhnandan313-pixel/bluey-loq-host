import os
import socket
from dataclasses import dataclass


def get_lan_ipv4() -> str:
    """Detect the active local Wi-Fi/Ethernet IPv4 address for Moto G64 pairing."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(0.5)
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


@dataclass(frozen=True)
class HostConfig:
    bind_host: str = os.getenv("BLUEY_HOST", "0.0.0.0")
    port: int = int(os.getenv("BLUEY_PORT", "8765"))
    auth_token: str = os.getenv("BLUEY_AUTH_TOKEN", "bluey-loq-dev-token")
    capture_width: int = int(os.getenv("BLUEY_CAPTURE_WIDTH", "1280"))
    capture_height: int = int(os.getenv("BLUEY_CAPTURE_HEIGHT", "720"))
    jpeg_quality: int = int(os.getenv("BLUEY_JPEG_QUALITY", "75"))
    mouse_fps: int = 30
    destructive_window_keywords: tuple[str, ...] = (
        "powershell",
        "cmd.exe",
        "windows terminal",
        "command prompt",
        "bank",
        "payment",
        "checkout",
    )


CONFIG = HostConfig()