import asyncio
import os
import ssl
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from music_assistant_client.exceptions import ConnectionClosed

from ma import MA
import inventory
import worker


class MAConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_ma_uses_global_ssl_verification(self):
        with patch("ma.Path.read_text", return_value="test-token"), patch(
            "ma.MusicAssistantClient"
        ) as factory:
            MA.from_config(Mock(), {"ma_url": "https://example.test"})
            self.assertIsNone(factory.call_args.kwargs["ssl_context"])
            MA.from_config(Mock(), {"ma_url": "https://example.test", "verify_ssl": False})
            context = factory.call_args.kwargs["ssl_context"]
            self.assertEqual(context.verify_mode, ssl.CERT_NONE)
            self.assertFalse(context.check_hostname)

    async def test_ssl_verification_requires_a_boolean(self):
        for value in ("false", 0, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "verify_ssl"):
                MA.from_config(Mock(), {"ma_url": "https://example.test", "verify_ssl": value})

    async def test_inventory_passes_config_to_ma(self):
        config = {"ma_url": "https://example.test", "verify_ssl": False}
        ma = Mock()
        ma.client.connect = AsyncMock()
        ma.client.disconnect = AsyncMock()
        with patch("inventory.load_config", return_value=config), patch(
            "inventory.aiohttp.ClientSession"
        ) as sessions, patch("inventory.MA.from_config", return_value=ma) as factory, patch.object(
            sys, "argv", ["inventory.py", "--connection-only"]
        ), patch("builtins.print"):
            session = sessions.return_value.__aenter__.return_value
            await inventory.main()
            self.assertFalse(sessions.call_args.kwargs["connector"]._ssl)
        factory.assert_called_once_with(session, config)
        ma.client.connect.assert_awaited_once()
        ma.client.disconnect.assert_awaited_once()

    async def test_worker_passes_config_to_ma(self):
        config = {"ma_url": "https://example.test", "verify_ssl": False}
        reader = Mock()
        reader.readline = AsyncMock(return_value=b"")
        with patch("worker.load_config", return_value=config), patch(
            "worker.aiohttp.ClientSession"
        ) as sessions, patch("worker.MA.from_config") as factory, patch(
            "worker.Worker"
        ) as worker_factory, patch("worker.asyncio.StreamReader", return_value=reader), patch(
            "worker.asyncio.StreamReaderProtocol"
        ), patch.object(asyncio.get_running_loop(), "connect_read_pipe", new_callable=AsyncMock), patch.dict("os.environ"):
            session = sessions.return_value.__aenter__.return_value
            worker_factory.return_value.start = AsyncMock()
            worker_factory.return_value.close = AsyncMock()
            await worker.main()
            self.assertFalse(sessions.call_args.kwargs["connector"]._ssl)
            self.assertEqual(os.environ["NODE_TLS_REJECT_UNAUTHORIZED"], "0")
        factory.assert_called_once_with(session, config)
        worker_factory.assert_called_once_with(factory.return_value, config)

    def client(self, connected=True):
        with patch("ma.Path.read_text", return_value="test-token"), patch(
            "ma.MusicAssistantClient"
        ) as factory:
            client = factory.return_value
            client.connection.connected = connected
            client.connect = AsyncMock()
            client.disconnect = AsyncMock()
            client.send_command = AsyncMock(return_value={"ok": True})
            ma = MA(Mock(), "http://example.test")
        return ma, client

    async def test_connected_calls_preserve_connection_for_setup_flows(self):
        ma, client = self.client()
        self.assertEqual(await ma.call("players/all"), {"ok": True})
        client.disconnect.assert_not_awaited()

    async def test_closed_connection_is_reset_before_reconnect(self):
        ma, client = self.client(connected=False)
        calls = []
        client.disconnect.side_effect = lambda: calls.append("disconnect")
        client.connect.side_effect = lambda: calls.append("connect")
        await ma.call("players/all")
        self.assertEqual(calls, ["disconnect", "connect"])

    async def test_connection_failure_resets_without_replaying_command(self):
        ma, client = self.client()
        client.send_command.side_effect = ConnectionClosed("closed")
        with self.assertRaises(ConnectionClosed):
            await ma.call("players/cmd/play")
        client.disconnect.assert_awaited_once()
        client.send_command.assert_awaited_once()
        client.send_command.side_effect = None
        self.assertEqual(await ma.call("players/all"), {"ok": True})

    async def test_cancelled_request_resets_connection(self):
        ma, client = self.client()
        client.send_command.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await ma.call("players/all")
        client.disconnect.assert_awaited_once()

    async def test_timeout_resets_connection(self):
        ma, client = self.client()
        client.send_command.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await ma.call("players/all")
        client.disconnect.assert_awaited_once()

    async def test_application_error_does_not_interrupt_setup_flow(self):
        ma, client = self.client()
        client.send_command.side_effect = ValueError("invalid command arguments")
        with self.assertRaises(ValueError):
            await ma.call("config/flows/submit")
        client.disconnect.assert_not_awaited()
