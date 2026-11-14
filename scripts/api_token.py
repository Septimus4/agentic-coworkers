"""Get an access token for the integration API: ``TOKEN=$(uv run python scripts/api_token.py)``.

Uses the device flow: it prints an address, you sign in there in a browser, and the token is
written to standard output. Nothing is stored; the token is valid for a few minutes.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import sys
import time

import httpx

from coworkers.config import get_settings

CLIENT = "coworkers-cli"


def main() -> None:
    oidc = f"{get_settings().oidc_issuer}/protocol/openid-connect"
    with httpx.Client(timeout=10) as http:
        verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(verifier.encode()).digest()
        device = http.post(
            f"{oidc}/auth/device",
            data={
                "client_id": CLIENT,
                "scope": "openid",
                "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
                "code_challenge_method": "S256",
            },
        )
        device = device.raise_for_status().json()
        print(f"Sign in at: {device['verification_uri_complete']}", file=sys.stderr)
        deadline = time.monotonic() + device["expires_in"]
        while time.monotonic() < deadline:
            time.sleep(device.get("interval", 5))
            answer = http.post(
                f"{oidc}/token",
                data={
                    "client_id": CLIENT,
                    "device_code": device["device_code"],
                    "code_verifier": verifier,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
            )
            if answer.status_code == 200:
                print(answer.json()["access_token"])
                return
            if answer.json().get("error") not in ("authorization_pending", "slow_down"):
                raise SystemExit(f"sign-in failed: {answer.json().get('error_description')}")
    raise SystemExit("sign-in timed out")


if __name__ == "__main__":
    main()
