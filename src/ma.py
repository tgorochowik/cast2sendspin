"""Small MA RPC client. Credentials never appear in logs or command arguments."""
from pathlib import Path
import asyncio
import os
import ssl

import aiohttp
from music_assistant_client import MusicAssistantClient
from music_assistant_client.exceptions import (
    CannotConnect, ConnectionClosed, ConnectionFailed, InvalidState, NotConnected,
)
from app_config import verify_ssl as config_verify_ssl


class MAError(RuntimeError):
    pass


class MA:
    def __init__(self, session: aiohttp.ClientSession, base: str, *, verify_ssl: bool = True):
        if type(verify_ssl) is not bool:
            raise ValueError("verify_ssl must be a boolean")
        self.session = session
        self.base = base.rstrip("/")
        self._token = Path(os.environ.get("MA_TOKEN_FILE", ".ma_token")).read_text().strip()
        ssl_context = None
        if not verify_ssl:
            ssl_context = ssl.create_default_context()
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE
        self.client = MusicAssistantClient(
            self.base, session, token=self._token, ssl_context=ssl_context
        )
        self.lock = asyncio.Lock()

    @classmethod
    def from_config(cls, session: aiohttp.ClientSession, config: dict):
        return cls(session, config["ma_url"], verify_ssl=config_verify_ssl(config))

    async def call(self, command, **args):
        # Setup flows are bound to the connection: use a persistent authenticated
        # WebSocket rather than separate short-lived HTTP requests.
        async with self.lock:
            try:
                async with asyncio.timeout(40):
                    if not self.client.connection.connected:
                        # The upstream client retains a closed WebSocket until
                        # disconnect() is called, otherwise connect() rejects it.
                        await self.client.disconnect()
                    await self.client.connect()
                    return await self.client.send_command(command, **args)
            except (
                CannotConnect, ConnectionClosed, ConnectionFailed, InvalidState,
                NotConnected, OSError, TimeoutError, asyncio.CancelledError,
            ):
                # A timed-out/cancelled request may leave an unread response.
                # Reset for the next call, but never replay a command: it may
                # already have changed playback on the server.
                await self.client.disconnect()
                raise

    async def player(self, player_id):
        return await self.call("players/get", player_id=player_id)
