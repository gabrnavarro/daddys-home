# daddy's home

Iron Man-style wake sequence for macOS. Clap once → Spotify unpauses, apps open in fullscreen Mission Control spaces, JARVIS greets you with a live stock briefing via ElevenLabs + Claude.

## What it does

1. Listens on the microphone for a sharp transient (clap/snap)
2. Unpauses a pre-staged Spotify track
3. Opens Chrome, VS Code, iTerm, and Claude — each fullscreened into their own Mission Control space
4. Plays a TTS greeting ("Good morning, sir.") via ElevenLabs
5. Follows up with a live market briefing (S&P, Dow, NASDAQ, AAPL, NVDA, BTC) written by Claude Haiku

Audio is decoded to PCM at startup so playback is instant on trigger. The stock briefing refreshes in the background every 5 minutes.

## Requirements

- macOS (uses AppleScript, CoreAudio, Spotify desktop)
- [yabai](https://github.com/koekeishiya/yabai) — window manager (for fullscreen toggling)
- [cliclick](https://github.com/BlueM/cliclick) — mouse positioning for multi-monitor setups
- ffmpeg — MP3 → PCM decoding
- Spotify desktop app
- Python 3.10+
- [Poetry](https://python-poetry.org/)

```
brew install yabai cliclick ffmpeg
```

## Setup

```bash
git clone https://github.com/gabrnavarro/daddys-home
cd daddys-home

cp .env.example .env
# fill in your API keys

poetry install
```

### API keys needed

- **ElevenLabs** — TTS. Get one at [elevenlabs.io](https://elevenlabs.io). Set your preferred voice ID in `ELEVENLABS_VOICE_ID` (defaults to a JARVIS-ish voice).
- **Anthropic** — stock briefing text generation. Get one at [console.anthropic.com](https://console.anthropic.com).

### Spotify track

Set `SPOTIFY_TRACK_URI` in `.env` to whatever track you want staged. The default in code is "Should I Stay or Should I Go" by The Clash.

## First run

```bash
# Pre-cache TTS audio + stage Spotify, then start listening
poetry run python main.py --setup
```

Subsequent runs (caches already exist):

```bash
poetry run python main.py
```

Or run as a background daemon:

```bash
nohup poetry run python main.py >> daemon.log 2>&1 &
echo "PID: $!"
```

## Configuration

Edit the constants at the top of `main.py`:

| Variable | Default | Description |
|---|---|---|
| `CLAP_RATIO` | `10.0` | How much louder than baseline triggers a clap |
| `MIN_ENERGY` | `0.05` | Minimum absolute energy to avoid hair-trigger |
| `DEBOUNCE` | `3.0` | Seconds between allowed triggers |
| `TICKERS` | S&P, Dow, NASDAQ, AAPL, NVDA, BTC | Stocks in the briefing |
| `FULLSCREEN_APPS` | Chrome, VS Code, iTerm, Claude | Apps opened fullscreen in order |
| `DESKTOP_TABS` | Gmail, Instagram, Facebook, Google, Finviz | Tabs opened in the desktop Chrome window |
| `STARTUP_KILL_DELAY` | `120` | Hard exit N seconds after process start |
| `CLAP_KILL_DELAY` | `60` | Hard exit N seconds after clap trigger |

The kill timers are intentional — this is designed to be launched at login, do its thing, and exit cleanly.

## Multi-monitor

Detects a second display via yabai. If found, opens Calendar tiled left and an iTerm window tiled right on screen 2.
