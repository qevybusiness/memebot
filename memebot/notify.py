"""Telegram alerts and controls. Optional: without a bot token everything here quietly does nothing.

Messages use Telegram's HTML formatting and can carry a picture (a chart card).
Commands (only from your own chat id):  /status  /trades  /holding  /dashboard  /live  /practice  /stop  /resume  /version  /help
Trade approvals arrive with Approve / Reject buttons when manual_approval is on.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from .http import HttpClient, ProviderError

# Buttons that sit at the bottom of the chat all the time. Pressing one sends its label as a normal
# message, which is turned back into the matching command.
KEYBOARD = [["📊 Status", "🧾 Trades"], ["💼 Coins held", "🖥 Dashboard"], ["🛑 Stop buying", "▶️ Resume buying"], ["🧪 Practice", "💵 Real money"], ["🎚 Trading style", "❓ Help"]]
LABELS = {"📊 status": "/status", "🧾 trades": "/trades", "💼 coins held": "/holding", "❓ help": "/help", "🖥 dashboard": "/dashboard", "💵 real money": "/live", "🧪 practice": "/practice", "🎚 trading style": "/style",
          "🛑 stop buying": "/stop", "▶️ resume buying": "/resume"}
# Quick buttons under each message (read-only views; stopping is deliberately not one tap away here).
QUICK = [[("📊 Status", "cmd:/status"), ("🧾 Trades", "cmd:/trades")], [("💼 Coins held", "cmd:/holding"), ("🖥 Dashboard", "cmd:/dashboard")], [("❓ Help", "cmd:/help")]]
COMMANDS = [("status", "How the bot is doing right now"), ("trades", "Last finished trades and their profit"),
            ("holding", "Coins the bot holds at the moment"), ("dashboard", "Open the dashboard"), ("stop", "Stop the bot buying anything new"),
            ("resume", "Let the bot buy again"), ("version", "Which version is running"), ("style", "How picky the bot is: careful, balanced or aggressive"), ("live", "Switch to real money (asks you to confirm)"), ("practice", "Switch back to pretend money"), ("help", "Show the buttons and what I can do")]
MENU_COMMANDS = ("/start", "/help", "/menu")
PhotoSender = Callable[[str, dict[str, Any], bytes], bool]
_TAGS = re.compile(r"</?(?:b|i|u|s|code|pre|a)(?:\s[^>]*)?>")


def plain(text: str) -> str:
    """The same message without formatting tags, for the rare case Telegram rejects the HTML."""
    return _TAGS.sub("", text).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _requests_photo_sender(base_url: str) -> PhotoSender:
    def send(method: str, fields: dict[str, Any], photo: bytes) -> bool:
        import requests
        r = requests.post(f"{base_url}/{method}", data=fields, files={"photo": ("card.png", photo, "image/png")}, timeout=25)
        return r.status_code == 200
    return send


class Notifier:
    def __init__(self, token: str = "", chat_id: str = "", client: HttpClient | None = None,
                 photo_sender: PhotoSender | None = None):
        self.enabled = bool(token and chat_id)
        self.chat_id = str(chat_id)
        base = f"https://api.telegram.org/bot{token}"
        self.http = client or (HttpClient("telegram", base, rate_per_min=25, retries=1) if self.enabled else None)
        # Pictures go out as a file upload. With an injected client (tests) nothing is uploaded unless
        # a sender is injected too.
        self._photo = photo_sender or (_requests_photo_sender(base) if self.enabled and client is None else None)
        self._offset = 0

    def setup(self) -> None:
        """Fill Telegram's own "/" command menu. Harmless if it fails."""
        if not self.enabled:
            return
        try:
            self.http.post("/setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
        except ProviderError:
            pass

    def send(self, text: str, buttons: list[tuple[str, str]] | None = None, photo: bytes | None = None,
             keyboard: bool = False, link: tuple[str, str] | None = None) -> bool:
        """Never raises: a notification problem must not interrupt trading.

        A Telegram message can carry one set of buttons: `buttons` (e.g. approve/reject) wins, then
        `keyboard` (installs the always-visible buttons at the bottom of the chat), otherwise the
        quick Status / Trades / Coins held / Help buttons go under the message."""
        if not self.enabled:
            return False
        if buttons:
            markup: dict[str, Any] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}
        elif keyboard:
            markup = {"keyboard": [[{"text": t} for t in row] for row in KEYBOARD], "resize_keyboard": True, "is_persistent": True}
        else:
            markup = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in QUICK]}
            if link:            # a button that opens a web page, above the usual quick buttons
                markup["inline_keyboard"].insert(0, [{"text": link[0], "url": link[1]}])
        if photo and self._photo:
            try:
                import json
                fields: dict[str, Any] = {"chat_id": self.chat_id, "caption": text[:1000], "parse_mode": "HTML"}
                if markup:
                    fields["reply_markup"] = json.dumps(markup)
                if self._photo("sendPhoto", fields, photo):
                    return True
            except Exception:
                pass            # fall through to a text-only message
        body: dict[str, Any] = {"chat_id": self.chat_id, "text": text[:3900], "parse_mode": "HTML",
                                "disable_web_page_preview": True}
        if markup:
            body["reply_markup"] = markup
        try:
            self.http.post("/sendMessage", body)
            return True
        except ProviderError as e:
            if e.status != 400:
                return False
        try:                    # Telegram refused the formatting (or the link button): send it plain rather than not at all
            body.pop("parse_mode")
            if link and not buttons and not keyboard:
                body["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in QUICK]}
            body["text"] = plain(text)[:3900]
            self.http.post("/sendMessage", body)
            return True
        except ProviderError:
            return False

    def _reply(self, reply: Any, keyboard: bool = False) -> None:
        if isinstance(reply, dict):
            self.send(reply["text"], buttons=reply.get("buttons"), link=reply.get("link"))
        elif isinstance(reply, tuple):
            self.send(reply[0], photo=reply[1], keyboard=keyboard)
        elif reply:
            self.send(reply, keyboard=keyboard)

    @staticmethod
    def to_command(text: str) -> str:
        """What the user typed or pressed -> a command. Button labels map to their commands."""
        t = " ".join(text.strip().lower().split())
        return LABELS.get(t) or t.split("@")[0]

    def poll(self, on_command: Callable[[str], Any], on_callback: Callable[[str], Any]) -> None:
        if not self.enabled:
            return
        try:
            data = self.http.get("/getUpdates", params={"offset": self._offset, "timeout": 0})
        except ProviderError:
            return
        for u in data.get("result", []) if isinstance(data, dict) else []:
            self._offset = max(self._offset, int(u.get("update_id", 0)) + 1)
            cb, msg = u.get("callback_query"), u.get("message")
            if cb and str(((cb.get("message") or {}).get("chat") or {}).get("id")) == self.chat_id:
                data_s = str(cb.get("data") or "")
                reply = on_callback(data_s)
                # quick-view buttons just stop the button's spinner; approvals show their answer as a pop-up
                note = "" if data_s.startswith("cmd:") else plain(reply if isinstance(reply, str) else "ok")[:180]
                try:
                    self.http.post("/answerCallbackQuery", {"callback_query_id": cb.get("id"), "text": note})
                except ProviderError:
                    pass
                self._reply(reply, keyboard=data_s[4:] in MENU_COMMANDS)
            elif msg and str((msg.get("chat") or {}).get("id")) == self.chat_id:
                cmd = self.to_command(str(msg.get("text") or ""))
                self._reply(on_command(cmd), keyboard=cmd in MENU_COMMANDS)
