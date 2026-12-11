"""Minimal Telegram sender (Bot API sendMessage)."""

from __future__ import annotations

import os

import requests


class Telegram:
    def __init__(self, token: str | None = None, chat_id: str | None = None, dry_run: bool = False):
        self.token = token or os.environ.get("TELEGRAM_BOT_TOKEN")
        # one id, or several separated by commas: "123456789,-1001234567890"
        raw = chat_id or os.environ.get("TELEGRAM_CHAT_ID") or ""
        self.chat_ids = [c.strip() for c in raw.split(",") if c.strip()]
        self.chat_id = self.chat_ids[0] if self.chat_ids else None
        self.dry_run = dry_run
        if not dry_run and not (self.token and self.chat_id):
            raise RuntimeError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (or use --dry-run)")

    def send(self, text: str) -> None:
        if self.dry_run:
            print("----- telegram -----")
            print(text)
            print("--------------------")
            return
        for cid in self.chat_ids:
            try:
                r = requests.post(
                    f"https://api.telegram.org/bot{self.token}/sendMessage",
                    json={"chat_id": cid, "text": text, "parse_mode": "HTML",
                          "disable_web_page_preview": True},
                    timeout=20,
                )
                if r.status_code != 200:
                    print(f"Telegram error for chat {cid}: {r.status_code} {r.text}")
            except requests.RequestException as e:
                print(f"Telegram error for chat {cid}: {e}")
