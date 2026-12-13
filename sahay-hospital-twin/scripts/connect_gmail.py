#!/usr/bin/env python3
"""Authorize Sahay's Gmail sender using a downloaded Google Desktop OAuth client."""

import argparse
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
import webbrowser


SENDER = "sahaycoord@gmail.com"
SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
OUTPUT = Path.home() / ".config" / "sahay" / "gmail-oauth.json"


def browser_authorization(client_id: str) -> tuple[str, str, str]:
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    answer: dict[str, str] = {}

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            if url.path != "/oauth2callback" or not secrets.compare_digest(params.get("state", [""])[0], state):
                self.send_error(404)
                return
            answer["code"] = params.get("code", [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b"Return to Terminal to finish Sahay's Gmail connection.")

        def log_message(self, *_args):
            pass  # The loopback URL contains the authorization code.

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect = f"http://127.0.0.1:{server.server_port}/oauth2callback"
        parameters = urlencode({
            "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
            "scope": f"openid email {SEND_SCOPE}", "access_type": "offline", "prompt": "consent",
            "login_hint": SENDER, "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        })
        if not webbrowser.open(f"https://accounts.google.com/o/oauth2/v2/auth?{parameters}"):
            raise RuntimeError("Could not open Google sign-in in your browser.")
        print(f"Sign in as {SENDER} in the browser and approve sending permission.", flush=True)
        cutoff = time.monotonic() + 180
        server.timeout = 1
        while not answer and time.monotonic() < cutoff:
            server.handle_request()
    if "code" not in answer:
        raise RuntimeError("Google sign-in timed out. Run the helper again.")
    if not answer["code"]:
        raise RuntimeError("Google authorization was declined or failed.")
    return answer["code"], redirect, verifier


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("desktop_client_json", type=Path, help="Desktop OAuth client JSON downloaded from Google Cloud")
    arguments = parser.parse_args()
    try:
        data = json.loads(arguments.desktop_client_json.expanduser().read_text())
        client = data["installed"]
        client_id, client_secret = client["client_id"], client["client_secret"]
        if not isinstance(client_id, str) or not client_id.endswith(".apps.googleusercontent.com") or not client_secret:
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError):
        parser.exit(1, "Use the JSON downloaded from a Google Cloud Desktop app OAuth client.\n")
    try:
        code, redirect, verifier = browser_authorization(client_id)
        request = Request("https://oauth2.googleapis.com/token", data=urlencode({
            "client_id": client_id, "client_secret": client_secret, "code": code, "redirect_uri": redirect,
            "grant_type": "authorization_code", "code_verifier": verifier,
        }).encode())
        with urlopen(request, timeout=15) as response:
            tokens = json.load(response)
        if not tokens.get("refresh_token") or SEND_SCOPE not in tokens.get("scope", "").split():
            raise RuntimeError("Google did not grant offline sending permission. Run the helper again and allow sending.")
        profile_request = Request("https://openidconnect.googleapis.com/v1/userinfo",
                                  headers={"Authorization": f"Bearer {tokens['access_token']}"})
        with urlopen(profile_request, timeout=15) as response:
            profile = json.load(response)
        if profile.get("email_verified") is not True or profile.get("email", "").lower() != SENDER:
            raise RuntimeError(f"Google signed in to a different mailbox. Run again and select {SENDER}.")
        OUTPUT.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(mode="w", dir=OUTPUT.parent, delete=False) as temp:
            secret_path = Path(temp.name)
            try:
                json.dump({"client_id": client_id, "client_secret": client_secret,
                           "refresh_token": tokens["refresh_token"]}, temp, separators=(",", ":"))
                temp.flush()
                os.replace(secret_path, OUTPUT)
            finally:
                secret_path.unlink(missing_ok=True)
    except (URLError, TimeoutError, OSError, KeyError, ValueError):
        parser.exit(1, "Could not complete the Google connection. Check the OAuth client and test-user settings.\n")
    except RuntimeError as exc:
        parser.exit(1, f"{exc}\n")
    print(f"Authorized {SENDER}. A private secret file was saved at {OUTPUT}.")
    print("Copy that file's contents into the Supabase Edge Function secret SAHAY_GMAIL_OAUTH.")


if __name__ == "__main__":
    main()
