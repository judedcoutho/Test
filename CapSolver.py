import base64
import json
import os
from typing import Optional

import requests

CAPSOLVER_CREATE_URL = "https://api.capsolver.com/createTask"


class CaptchaSolveError(Exception):
    pass


def _mask(s: str, show: int = 4) -> str:
    if not s:
        return ""
    return ("*" * max(0, len(s) - show)) + s[-show:]


def _post_json(url: str, payload: dict, timeout: int = 30) -> requests.Response:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    return requests.post(url, json=payload, headers=headers, timeout=timeout)


def solve_captcha_capsolver_once(
    image_path: str,
    client_key: Optional[str] = None,
    app_id: Optional[str] = None,
    verbose: bool = True,
) -> str:
    """
    Solve an ImageToText captcha via CapSolver in a single createTask call.
    Assumes the API returns the solution in the createTask response.

    Returns:
        The solved captcha text/value.

    Raises:
        CaptchaSolveError on API error or if status != 'ready'.
    """
    client_key = client_key or os.getenv("CAPSOLVER_API_KEY")
    if not client_key:
        raise CaptchaSolveError("Missing client key. Set CAPSOLVER_API_KEY or pass client_key.")

    # 1) Read + base64 the image
    try:
        with open(image_path, "rb") as f:
            raw = f.read()
        b64_image = base64.b64encode(raw).decode("utf-8")
        if verbose:
            print(f"[Step 1/2] Read {image_path}: {len(raw)} bytes | base64 len={len(b64_image)}")
    except Exception as e:
        raise CaptchaSolveError(f"Failed to read image '{image_path}': {e}")

    # 2) Create task (synchronous result expected)
    payload = {
        "clientKey": client_key,
        "task": {
            "type": "ImageToTextTask",
            "body": b64_image,
        },
    }
    if app_id:
        payload["appId"] = app_id

    if verbose:
        print(f"[Step 2/2] POST {CAPSOLVER_CREATE_URL} | key={_mask(client_key)} appId={app_id or '(none)'}")

    try:
        resp = _post_json(CAPSOLVER_CREATE_URL, payload, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except requests.HTTPError as http_err:
        raise CaptchaSolveError(f"HTTP {resp.status_code} from createTask. Body: {resp.text}") from http_err
    except Exception as e:
        raise CaptchaSolveError(f"Error creating task: {e}")

    if verbose:
        print("[CreateTask Response]")
        print(json.dumps(data, indent=2))

    # Validate API-level success
    if data.get("errorId", 0) != 0:
        raise CaptchaSolveError(
            f"createTask error: {data.get('errorCode')} - {data.get('errorDescription')}"
        )

    status = data.get("status")
    if status != "ready":
        # Your account usually returns 'ready' here; if not, surface a clear error
        raise CaptchaSolveError(f"Expected synchronous 'ready' but got status='{status}'. Raw: {json.dumps(data)}")

    # Extract the value
    sol = data.get("solution") or {}
    value = sol.get("text")
    if not value:
        # Some responses include `answers: ["<text>"]`
        answers = sol.get("answers")
        if isinstance(answers, list) and answers:
            value = answers[0]

    if not value:
        raise CaptchaSolveError(f"No captcha text found in solution. Raw: {json.dumps(data)}")

    if verbose:
        conf = sol.get("confidence")
        print(f"[Done] Captcha value: {value}" + (f" (confidence={conf})" if conf is not None else ""))

    return value


# Example usage
if __name__ == "__main__":
    try:
        result = solve_captcha_capsolver_once(
            image_path="captcha/1.png",
            # Or set export CAPSOLVER_API_KEY=...
            client_key="CAP-BB72913C7741888EA0C6810BC5FA2E2DDDBAFA898763B82F53F4FA40905EB318",
            verbose=True,
        )
        print("Solved captcha:", result)
    except CaptchaSolveError as e:
        print("Failed:", e)
