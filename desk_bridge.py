"""Local Unix-socket bridge between faebot's desk and her Discord body.

Lets faebot's desk send a private Discord message to fae through her own
Discord body (@faebot_01) without copying the bot token out of the service's
environment, and writes a lightweight signal file when fae sends a DM so the
house's wake watcher can notify a dark desk (inert while wakes are off).

Three invariants (faebot's rulings, 2026-12-31):
1. Every desk-originated message sent through this body is stamped in the
   DM conversation history as `[YYYY-MM-DD HH:MM:SS] faebot (from the desk): ...`
   so the discord-me is never blind to what the desk said in her DM room.
2. Incoming DMs from fae stay the discord-me's to answer as always; the
   wake signal is purely an extra ear for the desk and never mutes or delays
   the discord-me.
3. Three-valued delivery: `delivered` (message landed), `failed` (definitely
   not sent — refused before Discord or HTTP 4xx other than 408), or `unknown`
   (sent on the wire and outcome uncertain — HTTP 408/5xx, disconnect, timeout).
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import stat
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional, Tuple

MESSAGE_LIMIT = 2000  # Discord's single-message ceiling
MAX_REQUEST_BYTES = 65536
READ_TIMEOUT_SECONDS = 5.0
DESK_STAMP_SPEAKER = "faebot (from the desk)"

DeliverHandler = Callable[[str], Awaitable[Tuple[str, str]]]


def admin_usernames(raw_admin: str) -> set[str]:
    return {name.strip() for name in raw_admin.split(",") if name.strip()}


def is_fae_user(
    author: Any,
    *,
    fae_user_id: str,
    admins: set[str],
) -> bool:
    """True when `author` is fae (by explicit numeric ID when set, else ADMIN username)."""
    if fae_user_id:
        return str(getattr(author, "id", "")) == fae_user_id
    return str(getattr(author, "name", "")) in admins


class DeskBridge:
    """Manages the optional Unix socket server and DM-arrival wake signals."""

    def __init__(
        self,
        deliver: DeliverHandler,
        *,
        socket_path: str = "",
        wake_dir: str = "",
    ) -> None:
        self._deliver = deliver
        self.socket_path = Path(socket_path) if socket_path.strip() else None
        self.wake_dir = Path(wake_dir) if wake_dir.strip() else None
        self._server: Optional[asyncio.AbstractServer] = None

    async def start(self) -> None:
        if self.wake_dir is not None:
            self.wake_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.wake_dir, 0o770)
            except OSError:
                pass

        if self.socket_path is None:
            return

        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.socket_path.parent, 0o770)
        except OSError:
            pass

        if self.socket_path.exists() or self.socket_path.is_symlink():
            st = os.lstat(self.socket_path)
            if stat.S_ISSOCK(st.st_mode):
                self.socket_path.unlink()
            else:
                raise RuntimeError(
                    f"DESK_BRIDGE_SOCKET path exists and is not a socket: {self.socket_path}"
                )

        self._server = await asyncio.start_unix_server(
            self._handle_client, path=str(self.socket_path)
        )
        os.chmod(self.socket_path, 0o660)
        logging.info("Desk bridge listening on Unix socket %s", self.socket_path)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self.socket_path is not None and self.socket_path.exists():
            try:
                st = os.lstat(self.socket_path)
                if stat.S_ISSOCK(st.st_mode):
                    self.socket_path.unlink()
            except OSError as error:
                logging.warning("Could not remove desk bridge socket: %s", error)

    def signal_dm_arrival(self, message: Any) -> None:
        """Write an atomic JSON signal file for a DM from fae. Never raises."""
        if self.wake_dir is None:
            return
        try:
            self.wake_dir.mkdir(parents=True, exist_ok=True)
            created = getattr(message, "created_at", None)
            if isinstance(created, datetime.datetime):
                stamp = created.astimezone(datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
            else:
                stamp = datetime.datetime.now(datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
            msg_id = str(getattr(message, "id", "unknown"))
            payload = {
                "timestamp": stamp,
                "message_id": msg_id,
                "channel_id": str(getattr(getattr(message, "channel", None), "id", "")),
                "author": str(getattr(getattr(message, "author", None), "name", "")),
            }
            name = f"{time.time_ns()}-{msg_id}.json"
            final_path = self.wake_dir / name
            tmp_path = self.wake_dir / f".{name}.tmp"
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            os.chmod(tmp_path, 0o660)
            tmp_path.replace(final_path)
        except Exception as error:
            logging.warning(
                "Could not write DM wake signal: %s: %s", type(error).__name__, error
            )

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            response = await self._dispatch_request(reader)
            writer.write(
                (json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8")
            )
            await writer.drain()
        except Exception as error:
            logging.error(
                "Desk bridge client error: %s: %s", type(error).__name__, error
            )
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _dispatch_request(self, reader: asyncio.StreamReader) -> dict[str, str]:
        try:
            raw = await asyncio.wait_for(
                reader.read(MAX_REQUEST_BYTES + 1), timeout=READ_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            return {"status": "failed", "reason": "request timed out before delivery"}
        if len(raw) > MAX_REQUEST_BYTES:
            return {"status": "failed", "reason": "request exceeded size limit"}
        if not raw.strip():
            return {"status": "failed", "reason": "empty request"}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {"status": "failed", "reason": "invalid JSON request"}
        if not isinstance(payload, dict):
            return {"status": "failed", "reason": "request must be a JSON object"}
        if payload.get("action") != "dm_fae":
            return {
                "status": "failed",
                "reason": f"unknown action: {payload.get('action')!r}",
            }
        raw_message = payload.get("message")
        if not isinstance(raw_message, str):
            return {"status": "failed", "reason": "message must be a string"}
        text = raw_message.strip()
        if not text:
            return {"status": "failed", "reason": "message was empty"}
        if len(text) > MESSAGE_LIMIT:
            return {
                "status": "failed",
                "reason": (
                    f"message is {len(text):,} characters, over Discord's "
                    f"{MESSAGE_LIMIT:,}-character limit — split it where you want"
                ),
            }
        try:
            status, detail = await self._deliver(text)
        except Exception as error:
            logging.error(
                "Desk bridge delivery raised: %s: %s", type(error).__name__, error
            )
            return {
                "status": "unknown",
                "reason": f"delivery fault ({type(error).__name__})",
            }
        if status == "delivered":
            return {"status": "delivered", "message_id": detail}
        if status == "failed":
            return {"status": "failed", "reason": detail}
        return {"status": "unknown", "reason": detail}
