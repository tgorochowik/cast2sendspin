"""Offline TLS checks using a temporary, untrusted local certificate."""
import asyncio
import io
import ipaddress
import os
import re
import shutil
import ssl
import tempfile
import unittest
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import aiohttp
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from music_assistant_client.exceptions import CannotConnect

from ma import MA
from media_buffer import BufferError, MediaBuffer
from worker import Worker


class SSLPathTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.old_exception_handler = self.loop.get_exception_handler()

        def handle_expected_tls_reset(loop, context):
            if (context.get("message") == "Error on transport creation for incoming connection"
                    and isinstance(context.get("exception"), ConnectionResetError)):
                return
            if self.old_exception_handler:
                self.old_exception_handler(loop, context)
            else:
                loop.default_exception_handler(context)

        self.loop.set_exception_handler(handle_expected_tls_reset)
        self.tmp = tempfile.TemporaryDirectory()
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
                .sign(key, hashes.SHA256()))
        key_path, cert_path = Path(self.tmp.name) / "key.pem", Path(self.tmp.name) / "cert.pem"
        self.cert_path = cert_path
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                              serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_path, key_path)
        output = io.BytesIO()
        with wave.open(output, "wb") as audio:
            audio.setnchannels(2)
            audio.setsampwidth(2)
            audio.setframerate(48000)
            audio.writeframes(b"\0" * 19200)
        self.audio = output.getvalue()
        app = web.Application()
        app.router.add_get("/media", self.media)
        app.router.add_get("/ws", self.websocket)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", 0, ssl_context=context).start()
        self.base = f"https://127.0.0.1:{self.runner.addresses[0][1]}"

    async def asyncTearDown(self):
        await self.runner.cleanup()
        self.tmp.cleanup()
        self.loop.set_exception_handler(self.old_exception_handler)

    async def media(self, request):
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", request.headers.get("Range", ""))
        if not match:
            return web.Response(body=self.audio, headers={"Accept-Ranges": "bytes"})
        start = int(match.group(1))
        end = min(int(match.group(2)) if match.group(2) else len(self.audio) - 1,
                  len(self.audio) - 1)
        return web.Response(status=206, body=self.audio[start:end + 1], headers={
            "Content-Range": f"bytes {start}-{end}/{len(self.audio)}",
            "Accept-Ranges": "bytes",
        })

    async def websocket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"ready": True})
        async for _ in ws:
            pass
        return ws

    async def test_ma_websocket_and_shared_sendspin_session_follow_policy(self):
        for verify in (True, False):
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=verify)) as session:
                with patch("ma.Path.read_text", return_value="synthetic-token"):
                    ma = MA.from_config(session, {"ma_url": self.base, "verify_ssl": verify})
                if verify:
                    with self.assertLogs("music_assistant_client.connection", level="ERROR"):
                        with self.assertRaises(CannotConnect):
                            await ma.client.connection.connect()
                    with self.assertRaises(aiohttp.ClientConnectorCertificateError):
                        await session.ws_connect(f"{self.base}/ws")
                else:
                    self.assertEqual(await ma.client.connection.connect(), {"ready": True})
                    async with session.ws_connect(f"{self.base}/ws") as ws:
                        self.assertEqual(await ws.receive_json(), {"ready": True})
                await ma.client.disconnect()

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    async def test_node_fetch_follows_tls_environment(self):
        script = "fetch(process.argv[1]).then(r => { if (!r.ok) process.exitCode = 1; }).catch(() => { process.exitCode = 1; });"
        for verify in (True, False):
            process = await asyncio.create_subprocess_exec(
                "node", "-e", script, f"{self.base}/media",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "NODE_TLS_REJECT_UNAUTHORIZED": "1" if verify else "0"},
            )
            await asyncio.wait_for(process.communicate(), 10)
            self.assertEqual(process.returncode == 0, not verify)

    async def test_media_buffer_follows_policy(self):
        for verify in (True, False):
            cache = MediaBuffer(f"{self.base}/media", len(self.audio), lambda *_a, **_kw: None,
                                verify_ssl=verify, prefetch_delay=3600)
            try:
                if verify:
                    with self.assertRaises(BufferError):
                        await cache.start()
                else:
                    await cache.start()
                    self.assertEqual(cache.buffered_bytes, len(self.audio))
            finally:
                await cache.close()

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required")
    async def test_ffmpeg_direct_media_follows_policy(self):
        for verify in (True, False):
            worker = Worker(Mock(), {"verify_ssl": verify})
            worker.info = {"url": f"{self.base}/media"}
            try:
                await worker.decoder_at(0)
                output = await asyncio.wait_for(worker.decoder.stdout.read(), 10)
                status = await asyncio.wait_for(worker.decoder.wait(), 10)
                if verify:
                    self.assertNotEqual(status, 0)
                    self.assertFalse(output)
                else:
                    self.assertEqual(status, 0)
                    self.assertTrue(output)
            finally:
                await worker.stop_decoder()
                await worker.resolver.close()

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required")
    async def test_ffmpeg_verified_media_uses_configured_ca_file(self):
        with patch.dict(os.environ, {"SSL_CERT_FILE": str(self.cert_path)}):
            worker = Worker(Mock(), {})
            worker.info = {"url": f"{self.base}/media"}
            try:
                await worker.decoder_at(0)
                output = await asyncio.wait_for(worker.decoder.stdout.read(), 10)
                self.assertEqual(await asyncio.wait_for(worker.decoder.wait(), 10), 0)
                self.assertTrue(output)
            finally:
                await worker.stop_decoder()
                await worker.resolver.close()
