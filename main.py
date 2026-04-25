#!/usr/bin/env python3
"""Daddy's Home — Iron Man wake sequence.

Usage:
  python main.py          # run clap listener (assumes setup already done)
  python main.py --setup  # pre-cache audio + stage Spotify, then start listener
"""

import os
import sys
import json
import math
import time
import random
import threading
import subprocess
import tempfile
from pathlib import Path
from datetime import datetime

import numpy as np
import sounddevice as sd
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

ELEVENLABS_API_KEY = os.environ["ELEVENLABS_API_KEY"]
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "wDsJlOXPqcvIUKdLXjDs")
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]

CACHE_DIR = Path(__file__).parent / "cache"
MORNING_SIR_CACHE = CACHE_DIR / "morning_sir.mp3"
PERSONAL_CACHE_PREFIX = "personal_"
NUM_PERSONAL_LINES = 10

SAMPLE_RATE = 44100
BLOCK_SIZE = 512
CLAP_RATIO = 10.0
MIN_ENERGY = 0.05
DEBOUNCE = 3.0

SPOTIFY_TRACK_URL = "https://open.spotify.com/track/39shmbIHICJ2Wxnk1fPSdz"

# Opened fullscreen in order, each in their own Mission Control space
FULLSCREEN_APPS = [
    "Google Chrome",
    "Visual Studio Code",
    "iTerm",
    "Claude",
]

STARTUP_KILL_DELAY = 120  # seconds after process start before hard exit
CLAP_KILL_DELAY = 60      # seconds after clap trigger before hard exit

TICKERS = ["^GSPC", "^DJI", "^IXIC", "AAPL", "NVDA", "BTC-USD"]

_last_trigger = 0.0
_wake_active = False
_morning_audio: np.ndarray | None = None
_personal_audio: list[np.ndarray] = []
_briefing_audio: np.ndarray | None = None
_briefing_lock = threading.Lock()
BRIEFING_REFRESH_SECS = 300  # refresh every 5 minutes


# ── Audio / TTS ───────────────────────────────────────────────────────────────

def tts_to_bytes(text: str, model: str = "eleven_flash_v2_5") -> bytes:
    import requests
    r = requests.post(
        f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}",
        headers={"xi-api-key": ELEVENLABS_API_KEY, "Content-Type": "application/json"},
        json={
            "text": text,
            "model_id": model,
            "voice_settings": {"stability": 0.45, "similarity_boost": 0.85, "style": 0.3},
            "output_format": "mp3_44100_128",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.content


def decode_mp3(audio: bytes) -> np.ndarray:
    # Decode MP3 → float32 PCM via ffmpeg. Run at load time so playback is instant.
    proc = subprocess.Popen(
        ["ffmpeg", "-i", "pipe:0", "-f", "f32le", "-ar", "44100", "-ac", "1",
         "pipe:1", "-loglevel", "quiet"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    pcm, _ = proc.communicate(audio)
    return np.frombuffer(pcm, dtype=np.float32).copy()


def play_pcm(samples: np.ndarray):
    # sounddevice uses PortAudio/CoreAudio directly and does NOT claim the macOS
    # media session, so Spotify keeps playing uninterrupted.
    sd.play(samples, samplerate=44100)
    sd.wait()


# ── Cache setup ───────────────────────────────────────────────────────────────

def preload_morning_sir():
    CACHE_DIR.mkdir(exist_ok=True)
    if not MORNING_SIR_CACHE.exists():
        print("[cache] generating 'Good morning, sir.' ...")
        audio = tts_to_bytes("Good morning, sir.")
        MORNING_SIR_CACHE.write_bytes(audio)
        print(f"[cache] saved {len(audio)//1024}KB")
    else:
        print("[cache] morning_sir.mp3 already cached")

    global _morning_audio
    _morning_audio = decode_mp3(MORNING_SIR_CACHE.read_bytes())


READY_LINES = [
    "Ready when you are, sir.",
    "All systems nominal. Your move.",
    "Everything's in order. Whenever you're ready.",
    "Standing by, sir.",
    "Fully operational. Take your time.",
    "Systems are green across the board. Ready on your command.",
    "I've taken care of everything. The rest is up to you.",
    "All yours, sir.",
    "Prepared and waiting. No rush.",
    "The floor is yours.",
]


def generate_personal_lines() -> list[str]:
    return READY_LINES


def cache_personal_lines():
    existing = sorted(CACHE_DIR.glob(f"{PERSONAL_CACHE_PREFIX}*.mp3"))
    if len(existing) >= NUM_PERSONAL_LINES:
        print(f"[cache] {len(existing)} personal lines already cached")
        return

    print("[cache] generating personal commentary lines...")
    lines = generate_personal_lines()
    for i, line in enumerate(lines):
        print(f"[cache] ({i+1}/{len(lines)}) {line}")
        audio = tts_to_bytes(line)
        path = CACHE_DIR / f"{PERSONAL_CACHE_PREFIX}{i:02d}.mp3"
        path.write_bytes(audio)

    print(f"[cache] {len(lines)} personal lines cached")


def load_personal_audio():
    global _personal_audio
    files = sorted(CACHE_DIR.glob(f"{PERSONAL_CACHE_PREFIX}*.mp3"))
    _personal_audio = [decode_mp3(f.read_bytes()) for f in files]
    if _personal_audio:
        print(f"[cache] loaded {len(_personal_audio)} personal lines into memory (pre-decoded)")


# ── Spotify (desktop app) ─────────────────────────────────────────────────────

SPOTIFY_TRACK_URI = "spotify:track:39shmbIHICJ2Wxnk1fPSdz"

def spotify_stage():
    """Load track in Spotify desktop, pause at 0:00, minimize."""
    # Activate and start playing, then immediately minimize the window before
    # the user can see it. Wait for the track to buffer, then pause at 0:00.
    script = f"""tell application "Spotify"
    activate
    play track "{SPOTIFY_TRACK_URI}"
    delay 1.5
    set player position to 0
    pause
end tell
tell application "System Events"
    tell process "Spotify"
        keystroke "m" using {{command down}}
    end tell
end tell"""
    subprocess.run(["osascript", "-e", script], check=False)
    print("[spotify] staged and minimized")


def spotify_play():
    subprocess.run(["osascript", "-e", 'tell application "Spotify" to play'], check=False)


# ── App launcher ─────────────────────────────────────────────────────────────

def get_displays() -> list[dict]:
    result = subprocess.run(["yabai", "-m", "query", "--displays"], capture_output=True, text=True)
    return sorted(json.loads(result.stdout), key=lambda d: d["index"])


DESKTOP_TABS = [
    "https://mail.google.com",
    "https://www.instagram.com",
    "https://www.facebook.com",
    "https://www.google.com",
    "https://finviz.com/map.ashx?t=sec",
]


def open_apps():
    displays = get_displays()
    frame = displays[0]["frame"]
    sx, sy = int(frame["x"]), int(frame["y"])
    sw, sh = int(frame["w"]), int(frame["h"])

    has_second = len(displays) >= 2
    if has_second:
        d2 = displays[1]["frame"]
        d2x, d2y = int(d2["x"]), int(d2["y"])
        d2w, d2h = int(d2["w"]), int(d2["h"])
        half2 = d2w // 2

    # ── 1. Launch everything simultaneously ───────────────────────────────────
    print("[apps] launching all...")

    # Fullscreen apps — fire and forget
    _clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC", "ELEVENLABS", "SPOTIFY"))}
    subprocess.Popen(["osascript", "-e", 'tell application "Google Chrome" to make new window'])
    subprocess.Popen(["open", "-a", "Visual Studio Code", os.path.expanduser("~/code.code-workspace")])
    subprocess.Popen(["open", "-a", "iTerm"], env=_clean_env)
    subprocess.Popen(["open", "-a", "Claude"])

    # Desktop Chrome — all tabs in one AppleScript call, no follow-up needed
    tabs_script = "\n".join(
        f'    make new tab at end of tabs of newWin with properties {{URL:"{url}"}}'
        for url in DESKTOP_TABS[1:]
    )
    subprocess.Popen(["osascript", "-e", f"""tell application "Google Chrome"
    set newWin to make new window
    set bounds of newWin to {{{sx}, {sy}, {sx + sw}, {sy + sh}}}
    set URL of active tab of newWin to "{DESKTOP_TABS[0]}"
{tabs_script}
end tell"""])

    # Second screen apps
    if has_second:
        subprocess.Popen(["open", "-a", "Calendar"])
        # cliclick so new iTerm window lands on screen 2
        subprocess.run(["cliclick", f"m:{d2x + d2w // 2},{d2y + d2h // 2}"], check=False)
        subprocess.Popen(["osascript", "-e", f"""tell application "iTerm"
    set newWin to (create window with default profile)
    tell current session of newWin
        write text "ll ~/code/ai-stuff"
    end tell
    tell newWin
        set bounds to {{{d2x + half2}, {d2y}, {d2x + d2w}, {d2y + d2h}}}
    end tell
end tell"""])

    # ── 2. One consolidated wait for all apps to finish opening ───────────────
    time.sleep(1.5)

    # ── 3. Fullscreen in order ────────────────────────────────────────────────
    print("[apps] fullscreening...")
    for app in FULLSCREEN_APPS:
        subprocess.run(["osascript", "-e", f'tell application "{app}" to activate'], check=False)
        time.sleep(0.15)
        subprocess.run(["yabai", "-m", "window", "--toggle", "native-fullscreen"], check=False)
        time.sleep(0.4)

    # Send command to iTerm after it's fullscreened
    subprocess.run(["osascript", "-e", """tell application "iTerm"
    tell current session of current window
        write text "claude --dangerously-skip-permissions"
    end tell
end tell"""], check=False)

    # ── 4. Position second screen windows ─────────────────────────────────────
    if has_second:
        subprocess.run(["osascript", "-e", f"""tell application "Calendar"
    activate
    set bounds of front window to {{{d2x}, {d2y}, {d2x + half2}, {d2y + d2h}}}
end tell"""], check=False)


# ── Stock briefing (pre-generated, refreshed in background) ──────────────────

def fetch_stocks() -> dict:
    import yfinance as yf
    data = {}
    for ticker in TICKERS:
        try:
            t = yf.Ticker(ticker)
            hist = t.history(period="2d", interval="1d")
            if len(hist) >= 2:
                prev, cur = hist["Close"].iloc[-2], hist["Close"].iloc[-1]
                pct = (cur - prev) / prev * 100
                data[ticker] = {"price": cur, "change_pct": pct}
        except Exception:
            pass
    return data


def build_briefing_audio() -> np.ndarray:
    import anthropic

    stocks = fetch_stocks()
    name_map = {
        "^GSPC": "S&P 500", "^DJI": "Dow Jones", "^IXIC": "NASDAQ",
        "AAPL": "Apple", "NVDA": "NVIDIA", "BTC-USD": "Bitcoin"
    }
    lines = []
    for ticker, info in stocks.items():
        name = name_map.get(ticker, ticker)
        sign = "+" if info["change_pct"] >= 0 else ""
        lines.append(f"{name}: ${info['price']:,.2f} ({sign}{info['change_pct']:.2f}%)")

    stock_block = "\n".join(lines) if lines else "no data available"
    today = datetime.now().strftime("%A, %B %d")

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    resp = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=200,
        messages=[{
            "role": "user",
            "content": (
                f"You are JARVIS. Today is {today}. "
                f"Give a 2–3 sentence casual market briefing — confident, dry, slightly wry. "
                f"Do NOT say 'Good morning'. No intro, just dive in.\n\nMarket data:\n{stock_block}"
            )
        }]
    )
    text = resp.content[0].text.strip()
    print(f"[briefing] {text}")
    return decode_mp3(tts_to_bytes(text))


def refresh_briefing():
    """Fetch stocks, generate briefing text, TTS it — store result in RAM."""
    global _briefing_audio
    try:
        t0 = time.time()
        audio = build_briefing_audio()
        with _briefing_lock:
            _briefing_audio = audio
        print(f"[briefing] refreshed in {time.time()-t0:.1f}s ({len(audio)//1024}KB)")
    except Exception as e:
        print(f"[briefing] refresh failed: {e}")


def start_briefing_refresher():
    """Background thread: refresh briefing immediately, then every 5 minutes."""
    def loop():
        while True:
            refresh_briefing()
            time.sleep(BRIEFING_REFRESH_SECS)
    t = threading.Thread(target=loop, daemon=True)
    t.start()


# ── Wake sequence ─────────────────────────────────────────────────────────────

def wake_sequence():
    global _wake_active
    if _wake_active:
        print("[wake] already running, ignoring trigger")
        return
    _wake_active = True

    t0 = time.time()
    print(f"\n[wake] triggered at {datetime.now().strftime('%H:%M:%S')}")
    threading.Timer(CLAP_KILL_DELAY, os._exit, args=(0,)).start()

    try:
        # 1. Unpause Spotify desktop — instant
        spotify_play()

        # 2. Kick off app launcher in background
        threading.Thread(target=open_apps, daemon=True).start()

        # 3. Speech sequence
        if _morning_audio is not None:
            time.sleep(0.5)
            play_pcm(_morning_audio)

        if _personal_audio:
            line = random.choice(_personal_audio)
            play_pcm(line)
            print(f"[wake] personal line #{_personal_audio.index(line):02d}")
            

        with _briefing_lock:
            briefing = _briefing_audio
        if briefing is not None:
            play_pcm(briefing)
        else:
            print("[wake] briefing not ready, skipping")

        print(f"[wake] speech done in {time.time()-t0:.1f}s")

    finally:
        _wake_active = False


# ── Clap detection ────────────────────────────────────────────────────────────

_baseline = 0.01

def audio_callback(indata, frames, time_info, status):
    global _baseline, _last_trigger

    energy = float(np.sqrt(np.mean(indata ** 2)))

    if energy > _baseline * CLAP_RATIO and energy > MIN_ENERGY:
        now = time.monotonic()
        if now - _last_trigger > DEBOUNCE:
            _last_trigger = now
            print(f"[clap] energy={energy:.3f} baseline={_baseline:.3f}")
            threading.Thread(target=wake_sequence, daemon=True).start()

    _baseline = 0.995 * _baseline + 0.005 * energy


def start_listener():
    print("[listener] monitoring microphone for claps... (Ctrl+C to stop)")
    with sd.InputStream(
        samplerate=SAMPLE_RATE,
        channels=1,
        blocksize=BLOCK_SIZE,
        dtype="float32",
        callback=audio_callback,
    ):
        try:
            while True:
                time.sleep(0.1)
        except KeyboardInterrupt:
            print("\n[listener] stopped")


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    setup = "--setup" in sys.argv

    if setup:
        print("=== Setup mode ===")
        preload_morning_sir()
        cache_personal_lines()
        print("[setup] done\n")

    threading.Timer(STARTUP_KILL_DELAY, os._exit, args=(0,)).start()
    print("[spotify] staging track...")
    spotify_stage()

    # Always load caches into memory before listening
    if MORNING_SIR_CACHE.exists():
        global _morning_audio
        _morning_audio = decode_mp3(MORNING_SIR_CACHE.read_bytes())
        print(f"[cache] morning audio loaded + decoded ({_morning_audio.nbytes//1024}KB PCM)")
    else:
        print("[warn] run --setup first for best latency")

    load_personal_audio()
    start_briefing_refresher()  # fetches immediately, then loops every 5min
    start_listener()


if __name__ == "__main__":
    main()
