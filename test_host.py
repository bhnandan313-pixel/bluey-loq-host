import asyncio
import base64
import binascii
import json
from pathlib import Path
from typing import Any, Callable

import websockets


SERVER_URL = "ws://127.0.0.1:8765?token=bluey-loq-dev-token"
RESPONSE_TIMEOUT = 15


def report_response(label: str, raw: str) -> None:
    print(f"  Exact server response for {label}: {raw}")


async def run_step(
    websocket: Any,
    label: str,
    request: dict[str, Any],
    expected_type: str,
    validate: Callable[[dict[str, Any]], tuple[bool, str]],
) -> bool:
    print(f"[TEST] {label}")
    try:
        await websocket.send(json.dumps(request))
        while True:
            raw = await asyncio.wait_for(websocket.recv(), timeout=RESPONSE_TIMEOUT)
            try:
                response = json.loads(raw)
            except json.JSONDecodeError:
                report_response(label, raw)
                print("  FAIL: response was not valid JSON")
                return False

            if isinstance(response, dict) and response.get("type") == "mouse":
                continue

            report_response(label, raw)
            if not isinstance(response, dict):
                print("  FAIL: response was not a JSON object")
                return False
            if response.get("type") != expected_type:
                print(f"  FAIL: expected response type {expected_type!r}")
                return False

            passed, detail = validate(response)
            print(f"  {'PASS' if passed else 'FAIL'}: {detail}")
            return passed
    except Exception as exc:
        print(f"  FAIL: {type(exc).__name__}: {exc}")
        print("  Exact server response: <none received>")
        return False


def check_ack(command: str) -> Callable[[dict[str, Any]], tuple[bool, str]]:
    def validate(response: dict[str, Any]) -> tuple[bool, str]:
        passed = response.get("cmd") == command
        return passed, f"acknowledged {command}" if passed else "ack command did not match"

    return validate


def save_and_check_frame(response: dict[str, Any]) -> tuple[bool, str]:
    if response.get("mime") != "image/jpeg":
        return False, f"expected image/jpeg, got {response.get('mime')!r}"

    try:
        image_bytes = base64.b64decode(response["data_b64"], validate=True)
    except (KeyError, binascii.Error, TypeError) as exc:
        return False, f"invalid or missing base64 image data: {exc}"

    if not image_bytes.startswith(b"\xff\xd8") or not image_bytes.endswith(b"\xff\xd9"):
        return False, "decoded data does not have JPEG start/end markers"

    output_path = Path("test_frame.jpg")
    output_path.write_bytes(image_bytes)
    return True, f"valid JPEG ({len(image_bytes)} bytes) saved to {output_path.resolve()}"


def check_scroll(response: dict[str, Any]) -> tuple[bool, str]:
    passed = (
        response.get("status") == "ok"
        and response.get("action") == "scroll"
        and response.get("clicks") == -1
    )
    return passed, "scroll action succeeded" if passed else "scroll action was not successful"


async def main() -> int:
    print(f"Connecting to {SERVER_URL}")
    try:
        async with websockets.connect(
            SERVER_URL,
            open_timeout=RESPONSE_TIMEOUT,
            max_size=10 * 1024 * 1024,
        ) as websocket:
            results = []
            results.append(
                await run_step(
                    websocket,
                    "point_to",
                    {"cmd": "point_to", "x": 0.25, "y": 0.25, "hint": "Host test"},
                    "ack",
                    check_ack("point_to"),
                )
            )
            results.append(
                await run_step(
                    websocket,
                    "capture_screen",
                    {"cmd": "capture_screen"},
                    "screen_frame",
                    save_and_check_frame,
                )
            )
            results.append(
                await run_step(
                    websocket,
                    "action (scroll down one notch)",
                    {"cmd": "action", "action": "scroll", "clicks": -1},
                    "action_result",
                    check_scroll,
                )
            )
            results.append(
                await run_step(
                    websocket,
                    "hide_pointer",
                    {"cmd": "hide_pointer"},
                    "ack",
                    check_ack("hide_pointer"),
                )
            )
    except Exception as exc:
        print(f"[FAIL] Connection: {type(exc).__name__}: {exc}")
        print("  Exact server response: <none>")
        return 1

    passed = sum(results)
    print(f"\nSummary: {passed}/{len(results)} tests passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
