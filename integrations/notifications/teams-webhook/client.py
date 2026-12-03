#!/usr/bin/env python3
"""Post one message to a Microsoft Teams Workflows webhook, for a notifications channel.

    python3 <skill>/client.py <channel> <message file>       # agents
    from_config(cfg, channel).post(text)                     # scripts

The target is a Power Automate flow triggered by "When a Teams webhook request is received", which
takes an Adaptive Card message: {"type": "message", "attachments": [{"contentType":
"application/vnd.microsoft.card.adaptive", "content": {...}}]}. Legacy Office 365 connector
webhooks (being retired) accept the same shape.

The webhook URL is a credential: it lives only in the environment variable named by
integrations.notifications.<channel>.webhookEnv and is never printed. Every outcome is a one-line
status (`<channel>: OK|SKIPPED|FAILED (...)`) and the exit code is always 0, so a notification never
fails the run that produced it. HTTP 2xx means the flow accepted the request, not that Teams posted.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MAX_BYTES = 28 * 1024        # Teams message limit, about 28 KB including markup
MAX_RETRIES = 3
MAX_WAIT = 30.0              # cap on one backoff sleep, seconds
_RETRY_CODES = {429, 502, 503, 504}
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_sleep = time.sleep          # replaced in tests


def build_payload(text: str) -> dict:
    """One TextBlock per non-empty line. Teams renders **bold**, "- " lists and [t](url) links in a
    TextBlock itself, so the factory's Markdown subset passes through unchanged."""
    body = [{"type": "TextBlock", "text": line, "wrap": True} for line in text.split("\n") if line.strip()]
    card = {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
            "version": "1.2", "body": body}
    return {"type": "message", "attachments": [
        {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}]}


def encode(text: str) -> bytes:
    """The request body, with the text cut (ending in an ellipsis) until it fits MAX_BYTES."""
    data = json.dumps(build_payload(text), ensure_ascii=False).encode("utf-8")
    if len(data) <= MAX_BYTES:
        return data
    lo, hi = 0, len(text)
    while lo < hi:  # longest prefix that fits
        mid = (lo + hi + 1) // 2
        size = len(json.dumps(build_payload(text[:mid] + "…"), ensure_ascii=False).encode("utf-8"))
        lo, hi = (mid, hi) if size <= MAX_BYTES else (lo, mid - 1)
    return json.dumps(build_payload(text[:lo] + "…"), ensure_ascii=False).encode("utf-8")


def _wait(exc: urllib.error.HTTPError, attempt: int) -> float:
    try:
        return max(0.0, min(float(exc.headers.get("Retry-After", "")), MAX_WAIT))
    except (TypeError, ValueError):
        return min(2.0 ** attempt, MAX_WAIT)


class TeamsWebhook:
    def __init__(self, channel: str, webhook_env: str):
        self.channel = channel
        self.webhook_env = webhook_env or ""

    def post(self, text: str, markdown: bool = False) -> str:
        # Teams renders the Markdown subset natively, so `markdown` needs no conversion.
        tag = self.channel
        if not self.webhook_env:
            return f"{tag}: SKIPPED (webhookEnv is empty)"
        if not text or not text.strip():
            return f"{tag}: SKIPPED (no message given)"
        url = os.environ.get(self.webhook_env, "").strip()
        if not url:
            return f"{tag}: SKIPPED (environment variable {self.webhook_env} is unset or empty)"
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in _LOOPBACK):
            return f"{tag}: SKIPPED (webhook URL is not https)"
        body = encode(text)
        for attempt in range(MAX_RETRIES + 1):
            req = urllib.request.Request(url, data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return f"{tag}: OK (http {resp.status})"
            except urllib.error.HTTPError as exc:
                if exc.code in _RETRY_CODES and attempt < MAX_RETRIES:
                    _sleep(_wait(exc, attempt))
                    continue
                return f"{tag}: FAILED (http {exc.code})"
            except (urllib.error.URLError, OSError) as exc:
                return f"{tag}: FAILED (no response: {type(exc).__name__})"
        return f"{tag}: FAILED (retries exhausted)"


def from_config(cfg: dict, channel: str = "feed") -> TeamsWebhook:
    c = ((cfg.get("integrations") or {}).get("notifications") or {}).get(channel) or {}
    return TeamsWebhook(channel, c.get("webhookEnv", ""))


def _config() -> dict:
    path = os.environ.get("FACTORY_CONFIG") or str(Path(os.environ.get("FACTORY_BUNDLE", ".")) / "factory-config.json")
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: client.py <channel> <message file>")
        return 0
    try:
        text = Path(argv[1]).read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        print(f"{argv[0]}: FAILED (cannot read the message file: {type(exc).__name__})")
        return 0
    print(from_config(_config(), argv[0]).post(text, markdown=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
