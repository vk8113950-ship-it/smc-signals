"""Minimal Telegram client: send messages, and read /status-type commands."""

from __future__ import annotations

import os
import time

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

    def send(self, text: str, to: list | None = None) -> None:
        """Send to every configured chat, or only to the chats in `to`."""
        targets = [str(c) for c in to] if to else self.chat_ids
        if self.dry_run:
            print(f"----- telegram -> {', '.join(targets)} -----")
            print(text)
            print("--------------------")
            return
        for cid in targets:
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

    def get_commands(self, offset: int | None, max_age_min: int = 15):
        """
        Read new messages sent to the bot since the last run. Only messages from
        the configured chats count, and only recent ones (older ones are skipped,
        e.g. if the bot was off). Returns ([(chat_id, command, argument)], new_offset).
        """
        if self.dry_run or not self.token:
            return [], offset
        params = {"timeout": 0, "allowed_updates": '["message","channel_post"]'}
        if offset is not None:
            params["offset"] = offset + 1
        try:
            r = requests.get(f"https://api.telegram.org/bot{self.token}/getUpdates", params=params, timeout=20)
            updates = r.json().get("result", [])
        except Exception as e:
            print(f"Telegram getUpdates failed: {e}")
            return [], offset
        cmds, new_offset = [], offset
        now = time.time()
        for u in updates:
            new_offset = max(new_offset or 0, u["update_id"])
            m = u.get("message") or u.get("channel_post") or {}
            chat = str(m.get("chat", {}).get("id", ""))
            text = (m.get("text") or "").strip()
            if not text or chat not in self.chat_ids or now - m.get("date", 0) > max_age_min * 60:
                continue
            parts = text.split()
            cmd = parts[0].split("@")[0].lower()
            arg = parts[1].lower() if len(parts) > 1 else ""
            cmds.append((chat, cmd, arg))
        return cmds, new_offset
