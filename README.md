<p align="center">
  <img src="src/web/icon.svg" width="96" height="96" alt="">
</p>

# Cast2Sendspin

**YouTube Music → Music Assistant → your speakers.**

Cast from the official YouTube Music app using your own account, including
Premium-quality audio. No shared Google login or browser cookies needed.

- Give each Music Assistant speaker its own named cast receiver.
- Or use a single receiver and choose your player or group in Music Assistant.
- Control playback, volume, and seeking from YouTube Music.
- Keep YouTube's queue and autoplay.
- Reduce gaps between songs with optional next-track preparation.
- Manage receivers and playback settings in a local web UI.

## Setup

You'll need Music Assistant with its **Sendspin Source** provider available,
on the same LAN as your phone and this app.

Clone this repository, then prepare your configuration:

```sh
cp config.example.json config.json
mkdir -p .state
chmod 700 .state
touch .ma_token
chmod 600 .ma_token
```

Edit `config.json` with your Music Assistant URL, Sendspin URL, and network
interface (`ip -brief address` lists interfaces on Linux). Paste a Music Assistant
access token into `.ma_token`; it needs player-control and
provider/player-configuration permissions.

### Run locally

Install **Node.js 22+**, **Python 3.14+**, and **FFmpeg**, then run:

```sh
npm ci --ignore-scripts
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
npm start
```

### Or use Docker

On Linux, the included Compose file runs the prebuilt
`ghcr.io/tgorochowik/cast2sendspin:latest` image. No local Node.js, Python, or
FFmpeg installation is needed.

Copy `.env.example` to `.env` and set `PUID` and `PGID` to match the owner of your
configuration files. Stop any native instance before starting the container.

```sh
cp .env.example .env
# Edit .env, then:
docker compose up -d
```

To update:

```sh
docker compose pull
docker compose up -d
```

Keep `.state/`, `config.json`, and `.ma_token` when upgrading.

## Start casting

Open **http://localhost:8790** (or `http://<server-ip>:8790` from another device)
and choose a routing mode:

- **Per-speaker:** name and enable a receiver for each supported speaker.
  Chromecast-backed outputs aren't supported in this mode.
- **Single source:** enable one receiver, then select its input under
  **Browse → Sendspin Source** in Music Assistant on your chosen player or group.
  Music Assistant controls the output speakers; YouTube Music's volume adjusts
  the cast input.

In YouTube Music, tap **Cast**, select your receiver, and play.
Renaming or disabling a receiver, or changing routing mode, ends active casting.

## Playback settings

These controls are in the UI's **Playback** section. Save applies changes without
restarting casting, and your choices are remembered.

| Setting | What it does |
| --- | --- |
| **Prepare next track** | Reduces gaps when songs advance automatically. Off by default; does not speed up manual skips. |
| **Next-track buffer (seconds)** | How much of the next song to prepare: 1–60 seconds, default 60. |
| **Stop Sendspin output while seeking** | On: interrupts old audio before seeking. Off: keeps the output running, but buffered audio may delay what you hear. Per-speaker mode only. |

In per-speaker mode, pausing may show the speaker as idle in Music Assistant;
resume continues from the remembered position.

## Configuration

[`config.example.json`](config.example.json) lists the connection settings and
playback defaults. Saved UI preferences take precedence over playback defaults.

| Setting | Purpose |
| --- | --- |
| `ma_url` | Music Assistant's HTTP(S) address. |
| `sendspin_url` | Its Sendspin WebSocket address. |
| `dial_interface` | Network interface used to advertise cast receivers. |
| `management_host` / `management_port` | Web UI address; defaults to `0.0.0.0:8790`. |
| `verify_ssl` | Verify outgoing TLS certificates. Defaults to `true`; disable only if you trust endpoints with untrusted certificates. |
| `allow_anonymous_fallback` | Allow playback without sender-account authorization when account resolution fails. Off by default. |

The web UI has no authentication. Use it on a trusted LAN, or set
`management_host` to `127.0.0.1` for access from this machine only.

[Apache 2.0](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)

Not affiliated with Google, YouTube, or Music Assistant.
