#!/usr/bin/env python3
"""PineComm — tailnet-only walkie-talkie for your AI assistant.

Hold-to-talk page (served over `tailscale serve`) -> audio -> local Whisper
-> Hermes api_server (OpenAI-compatible, same brain as Telegram Hermie)
-> text reply shown on the page. Hermes may also push a Telegram voice
bubble itself when the chair decides the reply is worth hearing elsewhere.
"""
import asyncio
import base64
import errno
import getpass
import hashlib
import hmac
import html
import http.client
import importlib
import importlib.util
import json
import os
import queue
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(APP_DIR, "token.txt")
HTML_FILE = os.path.join(APP_DIR, "index.html")
LOCK_HTML_FILE = os.path.join(APP_DIR, "lock.html")
MEDIA_DIR = os.path.join(APP_DIR, "media")


def _load_config():
    """config.env (private, not in git): KEY=VALUE lines. Real environment variables win."""
    try:
        with open(os.path.join(APP_DIR, "config.env")) as f:
            for line in f:
                key, eq, value = line.strip().partition("=")
                if eq and not key.startswith("#"):
                    os.environ.setdefault(key.strip(), value.strip().strip('"'))
    except FileNotFoundError:
        pass


_load_config()
USER_NAME = os.environ.get("PINECOMM_USER_NAME", "User")  # what the brain calls the speaker
CHANNEL_NAME = os.environ.get("PINECOMM_CHANNEL_NAME") or "Hermie"  # this assistant's name on another PineComm
BOX_NAME = os.environ.get("PINECOMM_BOX_NAME") or socket.gethostname()
MAX_MEDIA_BYTES = 500 * 1024 * 1024  # 500 MB ceiling for photos/videos


def _prune_media():
    """Delete uploads older than 30 days at startup (vision sidecars prune too)."""
    os.makedirs(MEDIA_DIR, exist_ok=True)
    now = time.time()
    for name in os.listdir(MEDIA_DIR):
        path = os.path.join(MEDIA_DIR, name)
        try:
            if os.path.isfile(path) and (now - os.path.getmtime(path)) > 30 * 86400:
                os.unlink(path)
        except OSError:
            pass


# Content-Type -> (extension, kind); kind drives how the page renders it.
MEDIA_TYPES = {
    "image/jpeg": (".jpg", "image"),
    "image/png": (".png", "image"),
    "image/gif": (".gif", "image"),
    "image/webp": (".webp", "image"),
    "image/heic": (".heic", "image"),
    "image/heif": (".heic", "image"),
    "video/mp4": (".mp4", "video"),
    "video/quicktime": (".mov", "video"),
    "video/webm": (".webm", "video"),
    "video/x-m4v": (".m4v", "video"),
}
EXT_CONTENT_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".heic": "image/heic",
    ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
    ".m4v": "video/x-m4v",
}

BIND_HOST = "127.0.0.1"
try:
    BIND_PORT = int(os.environ.get("PINECOMM_PORT") or 8790)
except ValueError:
    sys.exit("PINECOMM_PORT must be a number, not %r. Fix it in config.env." % os.environ["PINECOMM_PORT"])

# Play-to-speak: the edge-tts voices the page offers (v2.26), first one is the default
# (same as the gateway's tts config). The page gets this list as __VOICES__.
VOICES = (
    ("aria", "Aria", "Positive, confident", "en-US-AriaNeural"),
    ("ava", "Ava", "Expressive, caring", "en-US-AvaNeural"),
    ("emma", "Emma", "Cheerful, clear", "en-US-EmmaNeural"),
    ("andrew", "Andrew", "Warm, confident", "en-US-AndrewNeural"),
    ("brian", "Brian", "Casual, sincere", "en-US-BrianNeural"),
    ("oliver", "Oliver", "British, friendly", "en-GB-OliverNeural"),
)
TTS_VOICES = {v[0]: v[3] for v in VOICES}
TTS_VOICE = VOICES[0][3]
TTS_MAX_CHARS = 2000

async def _tts_synthesize(text: str, out_path: str, voice: str) -> None:
    import edge_tts
    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(out_path)

API_BASE = os.environ.get("PINECOMM_API_BASE", "http://127.0.0.1:8642")
API_MODEL = os.environ.get("PINECOMM_MODEL", "hermes-agent")
API_KEY = os.environ.get("PINECOMM_API_KEY", "")
# No key set: use the local Hermes one.
for _path in () if API_KEY else (os.path.expanduser("~/.hermes/.env"),):
    try:
        with open(_path) as f:
            for line in f:
                if line.startswith("API_SERVER_KEY="):
                    API_KEY = line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass

# Local brain (v2.27): an optional chat-only fallback model served by Ollama on
# this box (OpenAI-compatible endpoint, /v1). Chosen per transmission with the
# X-Pinecomm-Brain: local header (the page's Hermie/Local toggle). No tools, no
# long-term memory, no vision.
LOCAL_BASE = os.environ.get("PINECOMM_LOCAL_BASE", "http://127.0.0.1:11434")
# The models the page offers (v2.28), default first. PINECOMM_LOCAL_MODEL replaces the
# list: one model, or several separated by commas. Only installed ones are shown.
_KNOWN_LOCAL = {
    "gemma4:e2b": ("Gemma E2B", "Best all-round"),
    "qwen3.5:4b": ("Qwen 3.5 4B", "Sharpest answers, same speed"),
    "phi4-mini:latest": ("Phi Mini", "Fastest. Can sound like it did something it can't"),
    "gemma4:e4b": ("Gemma E4B", "Bigger and slower"),
}
LOCAL_MODELS = [
    {"key": k, "name": _KNOWN_LOCAL.get(k, (k,))[0], "about": _KNOWN_LOCAL.get(k, ("", ""))[1]}
    for k in dict.fromkeys(
        m.strip() for m in (os.environ.get("PINECOMM_LOCAL_MODEL") or ",".join(_KNOWN_LOCAL)).split(",") if m.strip())]
LOCAL_HISTORY = 12  # messages it gets: a long conversation takes a CPU too long to read

CHAT_TIMEOUT_S = 110
CHECK_TIMEOUT_S = 5


def check_assistant():
    """Test the assistant's address, key and model name. Returns (code, message), code being
    ok | unreachable | bad_key | no_model | not_openai. Lists the models and nothing more:
    a chat completion would run a real turn, and Hermes would open a session for it."""
    try:
        req = urllib.request.Request(API_BASE + "/v1/models", headers={"Authorization": "Bearer " + API_KEY})
        with urllib.request.urlopen(req, timeout=CHECK_TIMEOUT_S) as resp:
            models = [str(m["id"]) for m in json.load(resp)["data"]]
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return "bad_key", ("the assistant at %s rejected the API key" % API_BASE if API_KEY
                               else "the assistant at %s wants an API key and none is set" % API_BASE)
        return "not_openai", "%s/v1/models answered HTTP %d, so it doesn't look like an OpenAI-compatible API" % (
            API_BASE, e.code)
    except (ValueError, KeyError, TypeError) as e:  # bad address, or an answer that isn't a model list
        if isinstance(e, ValueError) and not isinstance(e, json.JSONDecodeError):
            return "unreachable", "%s isn't a usable address (%s)" % (API_BASE, e)
        return "not_openai", "%s/v1/models didn't return a model list, so it doesn't look like an OpenAI-compatible API" % API_BASE
    except Exception as e:  # noqa: BLE001 - refused, timed out, unknown host, hung up...
        reason = getattr(e, "reason", e)
        if isinstance(reason, ConnectionRefusedError):
            return "unreachable", "nothing listening at %s" % API_BASE
        return "unreachable", "can't reach %s (%s)" % (API_BASE, reason)
    if API_MODEL not in models:
        return "no_model", 'the assistant answered, but model "%s" is not in its list (%s)' % (
            API_MODEL, ", ".join(models[:10]) or "empty")
    return "ok", "the assistant at %s answered and knows the model %s" % (API_BASE, API_MODEL)


def local_models():
    """Which of LOCAL_MODELS are installed? Returns (models, message). Lists only, never loads one."""
    try:
        with urllib.request.urlopen(LOCAL_BASE + "/v1/models", timeout=CHECK_TIMEOUT_S) as resp:
            models = [str(m["id"]) for m in json.load(resp)["data"] or ()]
    except Exception as e:  # noqa: BLE001 - it's optional, so every reason is the same to us
        return [], "no local model at %s (%s)" % (LOCAL_BASE, getattr(e, "reason", e))
    found = [m for m in LOCAL_MODELS if m["key"] in models]
    if not found:
        return [], "no local model installed at %s (looked for %s)" % (
            LOCAL_BASE, ", ".join(m["key"] for m in LOCAL_MODELS))
    return found, "local models ready: %s" % ", ".join(m["key"] for m in found)


def pick_local(wanted):
    """The model to use: the one asked for if it's on the list and installed, else the first that is."""
    keys = [m["key"] for m in local_models()[0]] or [m["key"] for m in LOCAL_MODELS]
    return wanted if wanted in keys else keys[0]


def _plain_error(e, local=""):
    """A failed turn's reason, in words for the page. local: the local model's name, if it was one."""
    if local:
        if isinstance(e, urllib.error.HTTPError):
            return "the local model %s gave an error (HTTP %d)" % (local, e.code)
        if isinstance(e, urllib.error.URLError):
            return "can't reach the local model at %s. Is Ollama running?" % LOCAL_BASE
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (401, 403):
            return "your assistant rejected the API key"
    elif isinstance(e, urllib.error.URLError):  # never connected
        return "can't reach your assistant at %s. Is it running?" % API_BASE
    return str(e) or type(e).__name__

# Quick "on it" (v2.8): shown when Hermie starts using a tool (those turns run
# ~30s, plain answers ~5s) or has said nothing for ACK_AFTER_S. Never recorded.
ACK_AFTER_S = 6.0
ACK_TEXT = "On it — give me a moment."
PING_EVERY_S = 10.0  # SSE keepalive; the page gives up after 40s of silence

DEFAULT_PROMPT = """You are Hermie, a helpful assistant receiving a message via PineComm, a hold-to-talk walkie-talkie web app. The text is a Whisper transcript of the user's voice, so it may have small transcription errors; infer intent generously.

- Reply in <=3 short conversational sentences, spoken style. No markdown, no links, no code blocks, no tables: this may be read aloud.
- The user is waiting on the line, so aim to answer within about 20 seconds. If you use tools, stop at the first reliable source, then say what you found and how sure you are.
- If you can't tell what the user wants, or a wrong guess would cost something (sending, spending, deleting), ask one short question and stop there. Do nothing else until they answer. Make the question the last sentence, with nothing after it. Otherwise make your best guess and say what you assumed. A short reply like "yes" or "the second one" is the answer to your last question.
- Attachments: photos are included in the message itself. Videos and files are saved at the path given in the message; use your tools on them if you have any.
"""


def _load_prompt():
    """prompt.txt (private, not in git) replaces the default prompt."""
    try:
        with open(os.path.join(APP_DIR, "prompt.txt")) as f:
            return f.read()
    except FileNotFoundError:
        return DEFAULT_PROMPT


SYSTEM_PROMPT = _load_prompt()

# The local fallback model (v2.27) gets its own prompt: the radio voice, none of
# Hermie's powers — a local model that promises tools it doesn't have would
# promise actions it can't take.
LOCAL_SYSTEM = (
    "You are the local fallback voice on the user's walkie-talkie radio, "
    "running directly on the radio box. You can only talk: you have no tools, "
    "cannot act on anything, and remember only this conversation. Reply in at "
    "most 3 short conversational sentences, spoken style. No markdown, no "
    "emoji, and don't end with an offer or a question. The text may be a voice "
    "transcript with small errors; infer intent generously. "
    "Hermie is the full assistant but may be unreachable right now, and earlier "
    "replies may be Hermie's. So answer every question yourself, from what you "
    "know, with specific steps and numbers. For anything about safety, give the "
    "standard official advice, and say so if you aren't sure. Only when asked to "
    "do something (send, call, remind) or for live information (weather, news, "
    "where a storm is), say you can't from here and that it needs Hermie. Never "
    "say you did it or will do it, and never guess live information.\n"
    # Small models get these wrong from memory ("keep the garage door closed"), and
    # an outage is when they'd be asked (v2.28). Standard US advice: CDC, FEMA, EPA, USDA.
    "Safety facts. Use these when they apply, and never contradict them:\n"
    "- Danger to life: call 911. If a call fails, try a text to 911.\n"
    "- Generators, grills and camp stoves: outdoors only, at least 20 feet from doors and "
    "windows. Never in a house, garage or carport, even with the door open: carbon monoxide kills.\n"
    "- Tornado: basement, or a small inside room on the lowest floor, away from windows. Get low "
    "and cover your head. Leave a mobile home for a sturdy building.\n"
    "- Flood: go to higher ground. Never walk or drive through flood water.\n"
    "- Power line down: stay at least 35 feet away. If it's on your car, stay inside and call 911. "
    "Only if the car is on fire, jump clear without touching car and ground together, and shuffle away.\n"
    "- Power out: food in a closed fridge is safe for 4 hours. A closed freezer lasts 48 hours if full, 24 if half full.\n"
    "- Unsafe water: boil it hard for 1 minute (3 minutes above 6,500 feet). Can't boil: 8 drops of "
    "plain unscented 6% bleach per gallon, or 6 drops of 8.25%, then wait 30 minutes."
)
_MEDIA_NOTE = re.compile(r"\n\[[^\n]* attached a [^\n]*\]$")  # what _media_headers adds

WHISPER_MODEL = os.environ.get("PINECOMM_WHISPER_MODEL") or "base"
WHISPER_WARM = os.environ.get("PINECOMM_WHISPER_WARM", "1") != "0"
whisper_model = None
_model_lock = threading.Lock()  # a message during the warm-up waits for that load

# --- finished-turn store (background-survivable replies, v1.5) ---
# Every completed brain answer is recorded here regardless of whether the
# phone stayed connected, so a page that was suspended by iOS can collect
# the full reply when it comes back.
REPLIES_FILE = os.path.join(APP_DIR, "replies.json")
REPLIES_MAX = 200


def _load_replies():
    try:
        with open(REPLIES_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _save_replies():
    try:
        tmp = REPLIES_FILE + ".part"
        with open(tmp, "w") as f:
            json.dump(replies, f)
        os.replace(tmp, REPLIES_FILE)
    except OSError:
        pass


replies = _load_replies()


def _record_reply(text, reply_text, turn_id=None, **flags):
    """Save one finished turn. flags: error="..." (no answer) or partial=True
    (answer cut off), so a phone that was asleep still learns what happened."""
    replies.append({"id": turn_id or secrets.token_hex(8), "ts": time.time(),
                    "transcript": text, "reply": reply_text, **flags})
    del replies[:-REPLIES_MAX]
    _save_replies()


# --- conversation memory (v2.13) ---
# Hermes names a session after the system prompt + FIRST user message, and its
# long-term recall (slower than a turn waits) reaches the NEXT turn of the same
# session. So both must stay fixed for a whole conversation: never trim messages
# from the front. Instead a conversation ends when the user goes quiet or it gets
# long, and the next one starts with a short, frozen recap. That bounds the
# prompt; anything older is the long-term memory's job.
CONVO_FILE = os.path.join(APP_DIR, "conversation.json")
CONVO_IDLE_S = 2 * 3600
CONVO_MAX_TURNS = 24
# Hermie asked something (v2.17): the answer must land in the same conversation,
# in quick memory too, so an open question gets more room before it ends.
ASK_IDLE_S = 24 * 3600
ASK_MAX_TURNS = 36
RECAP_TURNS = 6
RECAP_MAX_AGE_S = 48 * 3600
RECAP_CHARS = 400  # per side of a turn
_FRESH_START = {"fresh start", "start fresh", "new conversation", "start a new conversation",
                "new topic", "clear your context"}
_FRESH_ACK = "Fresh start. What's on your mind?"

# --- memory switch (v2.14) ---
# quick: only the current conversation. deep: also the recap, plus a search of
# Hermes's long-term memory (Hindsight) for this exact message (~4s).
MEMORY_FILE = os.path.join(APP_DIR, "memory_mode.txt")
MEMORY_MODES = ("quick", "deep")
RECALL_URL = os.environ.get(
    "PINECOMM_RECALL_URL", "http://127.0.0.1:9177/v1/default/banks/hermes/memories/recall")
RECALL_TIMEOUT_S = 7   # then answer without it (Hermes searches too after each turn, which slows this)
RECALL_MIN_WORDS = 4   # "yes please" is not worth a search
_MODE_PHRASES = {p: m for m in MEMORY_MODES for p in (
    m + " memory", m + " mode", m + " memory mode", "switch to " + m, "switch to " + m + " memory",
    "switch to " + m + " mode", "use " + m + " memory")}
_MODE_ACKS = {"quick": "Quick memory. Just this chat, faster answers.",
              "deep": "Deep memory. I'll look back before I answer."}


def _load_mode():
    try:
        with open(MEMORY_FILE) as f:
            mode = f.read().strip()
        return mode if mode in MEMORY_MODES else "deep"
    except OSError:
        return "deep"


memory_mode = _load_mode()


def _set_mode(mode):
    global memory_mode
    memory_mode = mode
    try:
        with open(MEMORY_FILE, "w") as f:
            f.write(mode)
    except OSError as e:
        print("memory mode not saved: %s" % e, flush=True)


def _recall(text, slot=None):
    """Long-term memories about this message, as a block for the brain ("" if none).
    The <memory-context> fence keeps Hermes from saving them again as new memories."""
    if len(text.split()) < RECALL_MIN_WORDS:
        return ""
    t0 = time.monotonic()
    try:
        # "low" is sized for PineComm in the bank config (recall_budget_fixed_low=15).
        body = json.dumps({"query": text[:800], "budget": "low", "max_tokens": 1500,
                           "types": ["observation"]}).encode()
        req = urllib.request.Request(RECALL_URL, data=body,
                                     headers={"Content-Type": "application/json"})
        with _open_stoppable(req, RECALL_TIMEOUT_S, slot) as resp:
            found = [" ".join(r["text"].split()) for r in json.load(resp)["results"]]
    except Exception as e:  # noqa: BLE001 - memory is a bonus, never a reason to fail a turn
        print("recall skipped after %.1fs: %s" % (time.monotonic() - t0, e), flush=True)
        return ""
    print("recall: %d memories in %.1fs" % (len(found), time.monotonic() - t0), flush=True)
    if not found:
        return ""
    return ("\n\n<memory-context>\nFrom your long-term memory, best match first. Some may be "
            "unrelated or out of date:\n- " + "\n- ".join(found) + "\n</memory-context>")


def _load_convo():
    try:
        with open(CONVO_FILE) as f:
            c = json.load(f)
        if isinstance(c["system"], str) and isinstance(c["messages"], list):
            return {"system": c["system"], "messages": c["messages"],
                    "last": float(c["last"]), "fresh_ts": float(c["fresh_ts"]),
                    "started": float(c.get("started", 0)), "recap": bool(c.get("recap", True)),
                    "asking": str(c.get("asking") or "")}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"system": "", "messages": [], "last": 0.0, "fresh_ts": 0.0,
            "started": 0.0, "recap": False, "asking": ""}


# Only touched by the turn holding the busy slot, so it needs no lock.
convo = _load_convo()


def _save_convo():
    try:
        tmp = CONVO_FILE + ".part"
        with open(tmp, "w") as f:
            json.dump(convo, f)
        os.replace(tmp, CONVO_FILE)
    except OSError as e:
        print("conversation not saved: %s" % e, flush=True)


def _asks(text):
    """The question this reply leaves open, or "". Looks at the last two sentences, since
    Hermie often adds one after it ("Which store? Give me a word and I'll go.")."""
    parts = re.split(r"(?<=[.!?])[\"')\]\u201d\u2019]*\s+", text.strip())
    return " ".join(p for p in parts[-2:] if re.search(r"\?[\"')\]\u201d\u2019]*$", p))


def _question_open():
    """For the page and Siri: the question Hermie is waiting on, or "". Shorter than ASK_IDLE_S,
    so yesterday's question still works but no longer lights up the pad."""
    return convo["asking"] if time.time() - convo["last"] < CONVO_IDLE_S else ""


def _clip(text):
    text = " ".join(text.split())
    return text if len(text) <= RECAP_CHARS else text[:RECAP_CHARS].rsplit(" ", 1)[0] + "..."


def _recap(now):
    """The last few answered turns, as prompt text ("" when there are none)."""
    since = max(now - RECAP_MAX_AGE_S, convo["fresh_ts"])
    canned = (_DUP_ACK, _FRESH_ACK, *_MODE_ACKS.values())
    turns = [t for t in replies if since < t["ts"] <= now and t.get("reply")
             and not t.get("error") and not t.get("stopped") and t["reply"] not in canned]
    return "\n".join("[%s] %s: %s\nYou: %s" % (
        time.strftime("%a %b %d %H:%M", time.localtime(t["ts"])), USER_NAME,
        _clip(t["transcript"]), _clip(t.get("spoken") or t["reply"]))
        for t in turns[-RECAP_TURNS:])


def _roll_convo():
    """Start a new conversation if the current one is over. Switching to deep
    mid-conversation keeps it and adds the recap (one session change, once)."""
    now = time.time()
    deep = memory_mode == "deep"
    turns = len(convo["messages"]) // 2
    max_turns, idle_s = ((ASK_MAX_TURNS, ASK_IDLE_S) if convo["asking"]
                         else (CONVO_MAX_TURNS, CONVO_IDLE_S))
    if turns and turns < max_turns and now - convo["last"] < idle_s:
        if convo["recap"] or not deep:
            return
        now, messages = convo["started"], convo["messages"]
    else:
        messages = []
    recap = _recap(now) if deep else ""
    # The start time also keeps two conversations opening with the same words apart.
    system = SYSTEM_PROMPT + "\nThis conversation started %s." % time.strftime(
        "%A %Y-%m-%d %H:%M:%S", time.localtime(now))
    if recap:
        system += ("\nEarlier radio turns, for background only. " + USER_NAME + " may be on a new topic, "
                   "and facts like weather or status may be out of date:\n" + recap)
    if not messages:
        convo["asking"] = ""
    convo.update(system=system, messages=messages, started=now, recap=deep)
    print("conversation %s, recap %d chars" % ("continued" if messages else "started", len(recap)),
          flush=True)


def _fresh_start():
    convo.update(system="", messages=[], fresh_ts=time.time(), asking="")
    _save_convo()


# --- duplicate-transmission guard (v2.2, windowed v2.7): a cap
# on answers to the same message. An identical transcript (normalized text, no
# photo) gets at most DUP_LIMIT successful brain replies per DUP_WINDOW_S; further
# repeats get a short canned ack, with no brain call. Very short phrases
# ("yes", "try again") are normal conversation and never count; neither do
# failed turns, so retrying during an outage works. ---
DUP_LIMIT = 3
DUP_WINDOW_S = 600
DUP_MIN_WORDS = 4
_DUP_ACK = ("Same transmission again — that's past three. Say it in different "
            "words or bring something new and I'm all ears.")
_dup_lock = threading.Lock()
_dup_times = {}   # normalized text -> [time of each successful answer]


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", text.lower())).strip()


def _dup_hit(text: str) -> int:
    """How many times this text was answered within the window."""
    cutoff = time.monotonic() - DUP_WINDOW_S
    with _dup_lock:
        for key in list(_dup_times):
            _dup_times[key] = [t for t in _dup_times[key] if t > cutoff]
            if not _dup_times[key]:
                del _dup_times[key]
        return len(_dup_times.get(_norm_text(text), ()))


def _dup_count_up(text: str) -> None:
    key = _norm_text(text)
    if len(key.split()) < DUP_MIN_WORDS:
        return
    with _dup_lock:
        _dup_times.setdefault(key, []).append(time.monotonic())


# Names Whisper otherwise mangles ("Remy", "Fermi", "Pinecom"). Add more in config.env.
WHISPER_HOTWORDS = os.environ.get("PINECOMM_HOTWORDS", "Hermie PineComm")


def get_model():
    global whisper_model
    with _model_lock:
        if whisper_model is None:
            t0 = time.monotonic()
            from faster_whisper import WhisperModel
            whisper_model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
            print("speech model %s loaded in %.1fs" % (WHISPER_MODEL, time.monotonic() - t0), flush=True)
        return whisper_model


_whisper_lock = threading.Lock()  # channels can send at the same time (v2.33); the CPU does one at a time
HEAR_MAX_S = 300


class Stopped(Exception):
    """The user stopped the turn while it was being transcribed."""


def transcribe(raw: bytes, suffix: str, stopped=lambda: False) -> str:
    """Speech to text. Raises Stopped soon after stopped() turns true, and TimeoutError after
    HEAR_MAX_S: whatever goes wrong in there, the turn's slot must come free."""
    out, give_up = {}, threading.Event()

    def work():
        try:
            out["text"] = _hear(raw, suffix, give_up)
        except Exception as e:  # noqa: BLE001 - raised again below
            out["error"] = e

    t = threading.Thread(target=work, daemon=True)
    t.start()
    end = time.monotonic() + HEAR_MAX_S
    while t.is_alive():
        t.join(0.1)
        if stopped():
            give_up.set()
            raise Stopped()
        if time.monotonic() > end:
            give_up.set()
            raise TimeoutError("it took more than %d minutes" % (HEAR_MAX_S // 60))
    if "error" in out:
        raise out["error"]
    return out["text"]


def _hear(raw, suffix, give_up):
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "in" + suffix)
        with open(src, "wb") as f:
            f.write(raw)
        # Decode with ffmpeg to raw PCM and hand Whisper a numpy array —
        # faster-whisper's own file decoder (PyAV) has version-matching pain.
        pcm = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-i", src,
             "-f", "s16le", "-ar", "16000", "-ac", "1", "-"],
            capture_output=True, check=True, timeout=60,
        ).stdout
        import numpy as np
        audio = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
        with _whisper_lock:
            if give_up.is_set():
                return ""
            segments, _ = get_model().transcribe(audio, vad_filter=True, hotwords=WHISPER_HOTWORDS)
            words = []
            for s in segments:  # each one is worked out as we ask for it
                if give_up.is_set():
                    break
                words.append(s.text)
            return " ".join(words).strip()


def chat_stream(text, image_b64=None, on_tool=None, local="", slot=None):
    """Yield reply deltas from the brain (OpenAI SSE streaming).
    image_b64: optional base64 JPEG — sent as a vision part so the brain sees it.
    on_tool: called with the tool name each time the brain starts a tool (hermes.tool.progress).
    local: a chat-only fallback model on this box (Ollama) to use instead of Hermie.
    slot: the turn's slot, so that stop_turn can hang up. The stream then just ends, or fails.
    The conversation keeps only a text stub so old turns don't replay megabytes of base64."""
    _roll_convo()
    # No "[PineComm]" tag on messages: Hermes searches its memory with this exact
    # text, and a tag makes every recall come back about PineComm itself.
    stored = text + (" [photo attached]" if image_b64 else "")
    system = LOCAL_SYSTEM if local else convo["system"]
    messages = ([{"role": "system", "content": system}] + convo["messages"]
                + [{"role": "user", "content": stored}])
    if local:
        # The notes about attachments promise a photo or tools this model doesn't have.
        messages = messages[:1] + [
            {**m, "content": _MEDIA_NOTE.sub("\n[sent an attachment you can't open]", m["content"])}
            for m in messages[1:][-LOCAL_HISTORY - 1:]]
        payload = {
            "model": local,
            "messages": messages,
            "stream": True,
            # Or a thinking model spends a minute on `reasoning` and `content` stays empty.
            # Ollama's own "think": false is ignored on /v1.
            "reasoning_effort": "none",
            "temperature": 0.3,  # facts over flair
        }
        req = urllib.request.Request(
            LOCAL_BASE + "/v1/chat/completions", data=json.dumps(payload).encode(),
            method="POST", headers={"Content-Type": "application/json"},
        )
    else:
        memories = _recall(text, slot) if memory_mode == "deep" else ""
        messages[-1]["content"] += memories  # this request only; never kept in the conversation
        if image_b64:
            messages[-1] = {"role": "user", "content": [
                {"type": "text", "text": text + memories},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image_b64}},
            ]}
        payload = {
            "model": API_MODEL,
            "messages": messages,
            "stream": True,
        }
        req = urllib.request.Request(
            API_BASE + "/v1/chat/completions", data=json.dumps(payload).encode(),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + API_KEY,
            },
        )
    reply = ""
    event_name = ""
    with _open_stoppable(req, CHAT_TIMEOUT_S, slot) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", "replace").strip()
            if not line:  # blank line ends an SSE frame
                event_name = ""
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
                continue
            if not line.startswith("data:"):
                continue
            if event_name == "hermes.tool.progress":
                try:
                    tool = json.loads(line[5:])
                    if on_tool and tool.get("status") == "running":
                        on_tool(str(tool.get("tool") or "tool"))
                except (ValueError, AttributeError):
                    pass
                continue
            if event_name:  # e.g. approval.request, whose "choices" are not answer text
                print("brain event: %s" % event_name, flush=True)
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                choice = json.loads(payload)["choices"][0]
                delta = choice.get("delta", {}).get("content")
            except (KeyError, IndexError, json.JSONDecodeError):
                continue
            if delta:
                reply += delta
                yield delta


def _remember_turn(text, reply, had_photo=False, asking=None):
    """Add a finished turn to the conversation. Failed turns go in too: the user's
    next words are often "try again", and the first message must never change.
    asking=None (failed turn) leaves an open question open, so it can be answered again."""
    convo["messages"] += [
        {"role": "user", "content": text + (" [photo attached]" if had_photo else "")},
        {"role": "assistant", "content": reply}]
    if asking is not None:
        convo["asking"] = asking
    convo["last"] = time.time()
    _save_convo()


# --- background turn jobs: the brain call always finishes (v1.5) ---
_DONE = object()  # queue sentinel: stream ended (check job.error for failure)

# --- server-truth busy state (v2.1): one slot for the in-flight turn.
# Survives page reloads/backgrounding — the page polls GET /status for it. ---
_active_lock = threading.Lock()
_active = None  # {"id", "started", "phase": "decoding"|"thinking"|"responding"|"updating", "stopped", "sock"}; see _claim_slot

# --- /ask registry (v2.5): async ask — POST/GET /ask returns {"id"} instantly,
# GET /reply?id=... reports pending/done. Shortcuts can't hold long connections. ---
_ask_lock = threading.Lock()
_ASK_JOBS = {}  # id -> TurnJob | CannedJob

# Radio sign-offs (v2.6): these end the Shortcut's conversation loop.
_SIGN_OFFS = {"over and out", "out", "bye", "goodbye", "good bye", "bye hermie",
              "goodbye hermie", "radio off", "stop listening", "sign off",
              "signing off"}


# GET /say (v2.9): the whole Shortcut in one call. Hold time stays under what
# iOS Shortcuts tolerates; slower answers are fetched by saying "answer".
SAY_WAIT_S = 25
_SAY_AGAIN = {"answer", "the answer", "whats the answer", "what s the answer",
              "what is the answer", "read it back"}
_last_say = None  # latest TurnJob started by /say
_say_current = None  # the turn /next reports on; None when nothing is pending

# GET /next (v2.11): the Shortcut's Repeat calls this after /say, so Hermie can
# speak updates while working. The flag file appears on the first /next call;
# until then /say keeps the old one-answer behaviour.
SAY_LOOP_FLAG = os.path.join(APP_DIR, "say_loop.flag")
# Hands-free answers (v2.21): the Shortcut's /next link carries talk=1, and an If that
# finds SAY_YOUR_TURN runs the Shortcut again to listen. Same kind of flag as above.
SAY_TALK_FLAG = os.path.join(APP_DIR, "say_talk.flag")
SAY_YOUR_TURN = "Your turn"  # the If in the guide looks for exactly this
SAY_FIRST_S = 4      # answers faster than this get no spoken update
SAY_NEXT_S = 10      # gap between updates
SAY_REPEATS = 10     # must match the Repeat count in the guide
SAY_MISSED_S = 600   # how long an undelivered answer is offered again
SAY_SILENCE = " "    # spoken as nothing; the Repeat runs on after the answer
_LOOKUP_TOOLS = re.compile(r"search|web|browser|fetch|extract|read|recall|vision", re.I)
_TASK_TOOLS = re.compile(r"write|patch|edit|send|delegate|cron|create|todo", re.I)
_FILLERS_LATER = ("Still on it.", "Still checking, one sec.", "Hang tight, still going.",
                  "Haven't forgotten you, still on it.")
_COMMON_WORDS = set("a an the is are was be to of in on at it its i you he she him her we they "
                    "my your me what whats when where who how do does did can could would will "
                    "please hey hermie just and or for s t m re that this ask tell look up".split())


def _same_question(a, b):
    """Is this a retry of the question whose answer never got through?"""
    wa, wb = (set(x.split()) - _COMMON_WORDS for x in (a, b))
    if a == b:
        return True
    small = min(len(wa), len(wb))
    return small >= 3 and len(wa & wb) / small >= 0.75


def _wait_job(job, seconds, or_tool=False):
    end = time.monotonic() + seconds
    while not job.done and time.monotonic() < end:
        if or_tool and job.tool:
            return
        time.sleep(0.1)


def _filler(job):
    n = job.fillers
    job.fillers += 1
    if n:
        return _FILLERS_LATER[(n - 1) % len(_FILLERS_LATER)]
    if not job.tool:
        return "Hold on, let me think."
    if _TASK_TOOLS.search(job.tool):
        return "On it, working on that now."
    if _LOOKUP_TOOLS.search(job.tool):
        return "Hold on, looking that up."
    return "Hold on, checking on that."


class CannedJob:
    """An /ask result that needs no brain call: already done, just speakable."""
    error = None
    done = True

    def __init__(self, reply, bye=False):
        self.reply = reply
        self.bye = bye


def _register_ask(job):
    jid = secrets.token_hex(8)
    with _ask_lock:
        _ASK_JOBS[jid] = job
        while len(_ASK_JOBS) > 50:  # drop oldest; recent ids stay pollable
            _ASK_JOBS.pop(next(iter(_ASK_JOBS)), None)
    return jid


def _busy_snapshot():
    with _active_lock:
        if not _active:
            return {"busy": False}
        return {
            "busy": True,
            "id": _active["id"],
            "started": _active["started"],
            "elapsed": round(time.time() - _active["started"], 1),
            "phase": _active["phase"],
        }


def _claim_slot(phase, turn_id=""):
    """Atomically take the one turn slot. Returns its state, or None if busy.
    turn_id: the id the page chose, so it can stop the turn before it has heard back.
    Whoever claims it must hand it to a TurnJob or call _release_slot."""
    global _active
    with _active_lock:
        if _active is not None:
            return None
        _active = {"id": turn_id or secrets.token_hex(8), "started": time.time(), "phase": phase,
                   "stopped": False, "sock": None}
        return _active


def _release_slot(state):
    global _active
    with _active_lock:
        if _active is state:
            _active = None


# --- stop button (v2.36): hang up on the model. Ollama and Hermes both drop the work when
# their client goes away. The turn's own thread then ends it as usual and frees the slot. ---
STOPPED = "⌁ stopped"
STOPPED_EARLY = b'{"transcript":"","reply":"Stopped","stopped":true}'  # before there was a transcript


def stop_turn(turn_id=""):
    """Stop the running turn, only if it's the one named (when one is). False if there's nothing to stop."""
    with _active_lock:
        if _active is None or _active["phase"] == "updating" or (turn_id and _active["id"] != turn_id):
            return False
        _active["stopped"] = True
        if _active["sock"] is not None:
            try:  # shutdown, not close: it wakes the thread that is reading. Called on the plain socket for TLS too
                socket.socket.shutdown(_active["sock"], socket.SHUT_RDWR)
            except OSError:
                pass  # already closed
        return True


def _open_stoppable(req, timeout, slot):
    """urlopen, but stop_turn can cut it off at any point, even before the first byte of the answer."""
    if slot is None:
        return urllib.request.urlopen(req, timeout=timeout)

    def noting(base):
        class Connection(base):
            def connect(self):
                super().connect()
                with _active_lock:
                    slot["sock"] = self.sock
                    if slot["stopped"]:
                        raise OSError("stopped")
        return Connection

    class Http(urllib.request.HTTPHandler):
        def http_open(self, r):
            return self.do_open(noting(http.client.HTTPConnection), r)

    class Https(urllib.request.HTTPSHandler):
        def https_open(self, r):
            return self.do_open(noting(http.client.HTTPSConnection), r)

    return urllib.request.build_opener(Http, Https).open(req, timeout=timeout)


class TurnJob:
    """Consumes chat_stream in its own thread, always to completion.
    The HTTP handler relays deltas live while the client is attached; if the
    client vanishes (iOS backgrounding), the job still records the final
    answer for the page to sync later. Takes over a slot from _claim_slot
    and always releases it."""

    def __init__(self, state, text, image_b64=None, bye=False, local=""):
        self.id = state["id"]
        self.text = text
        self.bye = bye  # tells the Shortcut loop to end after this reply
        self.image_b64 = image_b64
        self.local = local  # v2.27: the chat-only local model to use instead of Hermie
        self.reply = ""
        self.error = None
        self.stopped = ""  # what the log says, once it has been stopped
        self.asking = ""  # the question the reply ends with, if any
        self.done = False
        self.deltas = queue.Queue()
        self._ack_lock = threading.Lock()
        self._acked = False
        self.started = time.time()
        self.tool = ""          # latest tool the brain started
        self.delivered = False  # /say and /next: did the phone get the answer?
        self.turn_offered = False  # "Your turn" said for this question
        self.fillers = self.nexts = 0
        self._tool_marks = []  # len(self.reply) each time a tool started
        self._state = state
        state["phase"] = "thinking"
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            self._answer()
        except Exception as e:  # noqa: BLE001
            self.error = self.error or str(e) or type(e).__name__
            traceback.print_exc()
        finally:
            # Always free the channel and wake the relay, whatever happened.
            _release_slot(self._state)
            self.done = True  # /reply polls this
            self.deltas.put(_DONE)

    def _on_tool(self, name):
        self.tool = name
        self._tool_marks.append(len(self.reply))
        self._ack()

    def spoken(self):
        """The reply without work notes: the last non-empty text between tool
        calls ("Using weather-forecast..." comes before a tool, the answer after)."""
        cuts = [0] + self._tool_marks + [len(self.reply)]
        parts = [self.reply[a:b].strip() for a, b in zip(cuts, cuts[1:])]
        return next((p for p in reversed(parts) if p), "")

    def aloud(self):
        """What Siri says. A question needs a way to answer: "Your turn" on the next
        /next call, or running the Shortcut again when there won't be one."""
        if self.stopped:
            return "Stopped."
        text = self.spoken() or "Hermie didn't answer. Try again."
        hands_free = os.path.exists(SAY_TALK_FLAG) and self.nexts < SAY_REPEATS
        return text + (" Run me again to answer." if self.asking and not hands_free else "")

    def _ack(self):
        """Tell the page "on it", once, and only while there is no answer yet."""
        with self._ack_lock:
            if self._acked or self.reply or self.done:
                return
            self._acked = True
            self.deltas.put(("ack", ACK_TEXT))

    def _stop(self, **flags):
        """End a stopped turn: keep what was said so far. It isn't an error."""
        self.stopped = (self.reply + " ⌁ (stopped)") if self.reply else STOPPED
        print("turn %s stopped" % self.id, flush=True)
        _record_reply(self.text, self.stopped, self.id, stopped=True, **flags)

    def _answer(self):
        brain = {"brain": "local"} if self.local else {}
        if self._state["stopped"]:  # while it was being transcribed: the brain never saw it
            self._stop(**brain)
            return
        # v2.2: identical repeat past DUP_LIMIT gets the canned ack, not a
        # brain call (conversation untouched — the brain never sees the spam).
        if not self.image_b64 and _dup_hit(self.text) >= DUP_LIMIT:
            self._state["phase"] = "responding"
            self.reply = _DUP_ACK
            self.deltas.put(self.reply)
            _record_reply(self.text, self.reply, self.id)
            return
        norm = _norm_text(self.text)
        if not self.image_b64 and (norm in _FRESH_START or norm in _MODE_PHRASES):
            if norm in _FRESH_START:
                _fresh_start()
                self.reply = _FRESH_ACK
            else:
                _set_mode(_MODE_PHRASES[norm])
                self.reply = _MODE_ACKS[memory_mode]
            self._state["phase"] = "responding"
            self.deltas.put(self.reply)
            _record_reply(self.text, self.reply, self.id)
            return
        if self.local:
            self.local = pick_local(self.local)
        ack_timer = threading.Timer(ACK_AFTER_S, self._ack)
        ack_timer.daemon = True
        ack_timer.start()
        try:
            for delta in chat_stream(self.text, image_b64=self.image_b64,
                                     on_tool=self._on_tool, local=self.local, slot=self._state):
                if not self.reply:  # first token: brain started answering
                    self._state["phase"] = "responding"
                with self._ack_lock:  # an ack can never land after the answer starts
                    self.reply += delta
                    self.deltas.put(delta)
            if self._state["stopped"]:
                raise OSError("stopped")  # the stream just ended early
            if not self.reply:
                raise RuntimeError("empty reply")
        except Exception as e:  # noqa: BLE001
            if self._state["stopped"]:
                _remember_turn(self.text, (self.reply + " [stopped by the user]").strip(), bool(self.image_b64))
                self._stop(**brain)
                return
            self.error = _plain_error(e, self.local)
            print("turn %s failed:" % self.id, flush=True)
            traceback.print_exc()
            _remember_turn(self.text, (self.reply + " [cut off]") if self.reply
                           else "[no answer got through]", bool(self.image_b64))
            if self.reply:
                _record_reply(self.text, self.reply + " ⌁ (cut off)", self.id,
                              error=self.error, partial=True, **brain)
            else:
                _record_reply(self.text, "⌁ brain didn't answer: %s" % self.error,
                              self.id, error=self.error, **brain)
            return
        finally:
            ack_timer.cancel()
        spoken = self.spoken()  # without work notes, for the next recap
        # The local model asks to be chatty: that must not flash the page or replace Hermie's open question.
        self.asking = "" if self.local else _asks(spoken)
        _remember_turn(self.text, self.reply, bool(self.image_b64), None if self.local else self.asking)
        _record_reply(self.text, self.reply, self.id,
                      **brain, **({"spoken": spoken} if spoken != self.reply.strip() else {}))
        _dup_count_up(self.text)


def load_token() -> str:
    if not os.path.exists(TOKEN_FILE):
        with open(os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            f.write(secrets.token_hex(16))
    with open(TOKEN_FILE) as f:
        return f.read().strip()


TOKEN = ""  # set by serve(), like PAGE: importing this file or running a subcommand creates nothing
PAGE = b""
LOCK_PAGE = b""

with open(HTML_FILE) as f:
    HTML_TEMPLATE = f.read()


def page_version(page):
    """The version stamp in a PineComm page, or ""."""
    found = re.search(r'id="ver">([^<]+)<', page)
    return found.group(1) if found else ""


VERSION = page_version(HTML_TEMPLATE)


# --- PIN lock (v2.31): with pin.json present, a device gets the real page (and the token in it) only after
# entering the PIN once. It guards the pages alone: the token still guards everything else, so the Siri
# Shortcut never sees it. Both files are read on each use, so set-pin and clear-pin need no restart. ---
PIN_FILE = os.path.join(APP_DIR, "pin.json")            # {"salt", "hash", "rounds"}
SESSIONS_FILE = os.path.join(APP_DIR, "sessions.json")  # {"pin": the PIN's salt, "sessions": {sha256(cookie): expiry}}
PIN_ROUNDS = 200_000
PIN_TRIES = 5
PIN_WAIT_S = 300           # after 5 wrong PINs, doubling each time
PIN_WAIT_MAX_S = 24 * 3600
SESSION_COOKIE = "pc_s"
SESSION_S = 365 * 24 * 3600   # counted from the last time the page was opened
SESSION_SAVE_S = 24 * 3600    # don't rewrite the file for less than this
SESSIONS_MAX = 100
_pin_lock = threading.Lock()  # sessions.json and the counters below; also makes guesses take turns
_pin_guesses = {"salt": "", "wrong": 0, "lockouts": 0, "until": 0.0}  # one for everybody: all requests come from 127.0.0.1


def _write_private(path, data):
    tmp = "%s.%s.part" % (path, secrets.token_hex(4))
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _pin_hash(pin, salt, rounds):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), rounds).hex()


def _load_pin():
    """The stored PIN, None if there is none, or {} if the file is damaged: that stays locked, and no PIN fits."""
    try:
        with open(PIN_FILE) as f:
            pin = json.load(f)
        bytes.fromhex(pin["salt"]), bytes.fromhex(pin["hash"])
        if not pin["salt"] or not pin["hash"] or int(pin["rounds"]) < 1:
            raise ValueError("empty value")
        return pin
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        print("pin.json can't be read (%s: %s): run server.py set-pin again" % (type(e).__name__, e),
              file=sys.stderr, flush=True)  # stdout may be doctor --json
        return {}


def _load_sessions(pin):
    """Devices that are unlocked. Those from an earlier PIN don't count."""
    try:
        with open(SESSIONS_FILE) as f:
            saved = json.load(f)
        if saved["pin"] == pin["salt"]:
            now = time.time()
            return {k: float(v) for k, v in saved["sessions"].items() if float(v) > now}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {}


def _save_sessions(pin, sessions):
    newest = sorted(sessions.items(), key=lambda s: s[1])[-SESSIONS_MAX:]
    _write_private(SESSIONS_FILE, {"pin": pin["salt"], "sessions": dict(newest)})


def _session_ok(pin, cookie):
    """Is this device unlocked? If so its year starts again."""
    if not pin or not cookie:
        return False
    key = hashlib.sha256(cookie.encode()).hexdigest()
    with _pin_lock:
        sessions = _load_sessions(pin)
        if key not in sessions:
            return False
        expiry = time.time() + SESSION_S
        if expiry - sessions[key] > SESSION_SAVE_S:
            sessions[key] = expiry
            try:
                _save_sessions(pin, sessions)
            except OSError as e:  # disk full: still unlocked, only not renewed
                print("sessions.json not saved: %s" % e, flush=True)
        return True


def _save_pin(pin):
    """Set the PIN. Every device has to enter it, since sessions belong to the old one's salt."""
    salt = secrets.token_hex(16)
    _write_private(PIN_FILE, {"salt": salt, "hash": _pin_hash(pin, salt, PIN_ROUNDS), "rounds": PIN_ROUNDS})


def _remove_pin():
    for path in (PIN_FILE, SESSIONS_FILE):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def _try_pin(guess):
    """(new cookie, "", 0) if the PIN is right, else (None, what to say, seconds to wait)."""
    with _pin_lock:
        pin = _load_pin()
        if pin is None:
            return "", "", 0  # no lock any more: the reload gets the page
        if not pin:
            return None, "The PIN file is damaged. Run server.py set-pin on PineComm's computer.", 0
        g = _pin_guesses
        if g["salt"] != pin["salt"]:  # a new PIN starts over
            g.update(salt=pin["salt"], wrong=0, lockouts=0, until=0.0)
        wait = g["until"] - time.monotonic()
        if wait > 0:
            return None, "Too many wrong PINs.", int(wait) + 1
        if hmac.compare_digest(_pin_hash(guess, pin["salt"], int(pin["rounds"])), pin["hash"]):
            g.update(wrong=0, lockouts=0)
            cookie = secrets.token_urlsafe(32)
            sessions = _load_sessions(pin)
            sessions[hashlib.sha256(cookie.encode()).hexdigest()] = time.time() + SESSION_S
            _save_sessions(pin, sessions)
            print("PIN accepted, device unlocked", flush=True)
            return cookie, "", 0
        g["wrong"] += 1
        if g["wrong"] < PIN_TRIES:
            return None, "Wrong PIN. Try again.", 0
        wait = min(PIN_WAIT_S * 2 ** min(g["lockouts"], 20), PIN_WAIT_MAX_S)
        g.update(wrong=0, lockouts=g["lockouts"] + 1, until=time.monotonic() + wait)
        print("%d wrong PINs: unlocking is off for %d minutes" % (PIN_TRIES, wait // 60), flush=True)
        return None, "Too many wrong PINs.", wait


# --- member of a hub (v2.32): another PineComm (the hub) can use this one with its own key instead of the
# token. `server.py pair` makes a one-time code, the hub trades it for a key at POST /hub/pair, and only the
# key's hash is kept. The files are read on each request, so pair and unpair need no restart. ---
HUB_KEYS_FILE = os.path.join(APP_DIR, "hub_keys.json")    # [{"hash", "label", "added"}]
PAIR_CODE_FILE = os.path.join(APP_DIR, "pair_code.json")  # {"hash", "expires", "tries"}
PAIR_LETTERS = "ABCDEFGHJKMNPQRTUVWXYZ2346789"  # nothing that looks like something else
PAIR_CODE_S = 600
PAIR_TRIES = 5
# All a hub key opens. Never a page with the token in it, /ask, /reply or /update.
HUB_PATHS = {("GET", "/status"), ("GET", "/replies"), ("GET", "/say"), ("GET", "/next"), ("GET", "/hub/whoami"), ("GET", "/local"),
             ("POST", "/memory"), ("POST", "/stop"), ("POST", "/text"), ("POST", "/media"), ("POST", "/hub/unpair")}
_hub_lock = threading.Lock()


def _sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _clean_name(text, fallback):
    """A name that came from another computer, safe to print and show."""
    return "".join(c for c in str(text or "") if c.isprintable()).strip()[:40] or fallback


def _load_hub_keys():
    try:
        with open(HUB_KEYS_FILE) as f:
            return [k for k in json.load(f) if isinstance(k["hash"], str) and k["hash"].isascii()]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _hub_key_ok(key):
    if not key:
        return False
    digest = _sha256(key)
    return any([hmac.compare_digest(digest, k["hash"]) for k in _load_hub_keys()])


def _trade_code(code, label):
    """A new hub key for the right pairing code, else None. The code works once."""
    code = re.sub(r"[^A-Z0-9]", "", code.upper())
    with _hub_lock:
        try:
            with open(PAIR_CODE_FILE) as f:
                saved = json.load(f)
            good = hmac.compare_digest(_sha256(code), saved["hash"])
            tries, live = int(saved["tries"]) + 1, time.time() < float(saved["expires"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if live and not good and tries < PAIR_TRIES:
            _write_private(PAIR_CODE_FILE, {**saved, "tries": tries})
            return None
        os.unlink(PAIR_CODE_FILE)
        if not (live and good):
            return None
        key = secrets.token_urlsafe(32)
        _write_private(HUB_KEYS_FILE, _load_hub_keys() + [
            {"hash": _sha256(key), "label": label, "added": time.strftime("%Y-%m-%d %H:%M")}])
        print("paired with %s" % label, flush=True)
        return key


def _forget_hub_key(digest):
    with _hub_lock:
        _write_private(HUB_KEYS_FILE, [k for k in _load_hub_keys() if k["hash"] != digest])


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        line = re.sub(r"token=[^&\s\"]+", "token=***", fmt % args)
        print("[%s] %s" % (time.strftime("%H:%M:%S"), line), flush=True)

    def _send(self, code, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path):
        try:
            size = os.path.getsize(path)
            ext = os.path.splitext(path)[1].lower()
            self.send_response(200)
            self.send_header("Content-Type", EXT_CONTENT_TYPES.get(ext, "application/octet-stream"))
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "max-age=604800")
            self.end_headers()
            with open(path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, 64 * 1024)
        except OSError:
            self._send(404, b"not found", "text/plain")

    def _unlocked(self):
        """May this device have a page with the token in it? Sets self._cookie to the cookie to renew."""
        self._cookie = ""
        pin = _load_pin()
        if pin is None:
            return True
        # By hand: other apps on this computer share its cookies whatever their port, and
        # http.cookies drops them all when one is malformed.
        for part in "; ".join(self.headers.get_all("Cookie") or []).split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE and _session_ok(pin, value):
                self._cookie = value
                return True
        return False

    def _send_cookie(self, value):
        # Lax, not Strict: Strict would ask again when PineComm is opened from a link.
        local = (self.headers.get("Host") or "").startswith(("127.0.0.1", "localhost"))  # plain http
        self.send_header("Set-Cookie", "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s" % (
            SESSION_COOKIE, value, SESSION_S, "" if local else "; Secure"))

    def _send_page(self, body):
        """A page that contains the token, or the PIN keypad in its place."""
        if not self._unlocked():
            body = LOCK_PAGE
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        if self._cookie:
            self._send_cookie(self._cookie)
        self.end_headers()
        self.wfile.write(body)

    def _small_json(self):
        """The body of a POST that needs no token, so it reads little. {} if it isn't a JSON object,
        None if it was refused."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 <= length <= 1024:
            self.close_connection = True  # the body is left unread
            self._send(400, b'{"error":"bad request"}', "application/json")
            return None
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            body = None
        return body if isinstance(body, dict) else {}

    def _from_hub(self):
        """Is this a hub with a valid key, on one of the paths a hub may use?"""
        return ((self.command, urllib.parse.urlparse(self.path).path) in HUB_PATHS
                and _hub_key_ok(self.headers.get("X-Pinecomm-Hub")))

    def _allowed(self):
        """The page's token, or a hub's key where that's enough."""
        return self.headers.get("X-Pinecomm-Token") == TOKEN or self._from_hub()

    def _hub_pair(self):
        """POST /hub/pair {"code", "hub"}: no token, the code is the secret."""
        body = self._small_json()
        if body is None:
            return
        try:
            key = _trade_code(str(body.get("code") or ""), _clean_name(body.get("hub"), "another PineComm"))
        except OSError as e:
            print("pairing failed: %s" % e, flush=True)
            self._send(500, b'{"error":"PineComm couldn\'t save this there. Is its disk full?"}', "application/json")
            return
        if key is None:
            self._send(403, b'{"error":"That code is wrong, used or older than 10 minutes. Get a new one"}',
                       "application/json")
            return
        self._send(200, json.dumps({"key": key, "name": CHANNEL_NAME, "box": BOX_NAME, "version": VERSION}).encode(),
                   "application/json")

    # --- /ch/<id>/... (v2.33): the same calls the page makes here, answered by another PineComm ---
    def _ch_find(self):
        """(id, member, path, query) from /ch/<id>/<path>, or None after a 404."""
        url = urllib.parse.urlparse(self.path)
        m = re.fullmatch(r"/ch/([0-9]{1,4})(/.+)", url.path)
        member = _members_or_none().get(m.group(1)) if m else None
        if member is None:
            self._send(404, b'{"error":"no such channel"}', "application/json")
            return None
        return m.group(1), member, m.group(2), url.query

    def _ch_down(self, member, e=None):
        """502, with a sentence the page shows as it is."""
        if e is not None:
            print("channel %s: %s" % (member["name"], e), flush=True)
        error = "%s is offline" if e is not None else "%s doesn't accept this PineComm any more. Pair it again"
        self._send(502, json.dumps({"error": error % member["name"]}).encode(), "application/json")

    def _ch_answer(self, member, status, body):
        if status == 403:  # our key was removed there; a 403 here would mean the page's token is bad
            self._ch_down(member)
        else:
            self._send(status, body, "application/json")

    def _ch_get(self):
        found = self._ch_find()
        if found is None:
            return
        cid, member, path, query = found
        if path.startswith("/media/"):  # no token, like /media/: <img> can't send one
            self._ch_file(member, os.path.basename(urllib.parse.unquote(path)))
            return
        if self.headers.get("X-Pinecomm-Token") != TOKEN:
            self._send(403, b'{"error":"bad token"}', "application/json")
            return
        if path not in ("/status", "/replies", "/local"):
            self._send(404, b"not found", "text/plain")
            return
        try:
            # /local waits up to CHECK_TIMEOUT_S for Ollama over there
            status, body = _box_raw(member, "GET", path + ("?" + query if query else ""), wait=CHECK_TIMEOUT_S + 3)
            if path == "/local" and status == 403:  # older than v2.38: no button, not "pair it again"
                status, body = 200, b'{"models": []}'
            if path == "/status" and status == 200:
                body = json.dumps(_with_sending(cid, json.loads(body))).encode()
        except (*BOX_ERRORS, ValueError) as e:
            self._ch_down(member, e)
            return
        self._ch_answer(member, status, body)

    def _ch_file(self, member, name):
        try:
            conn = _open_box(member, 30)
        except BOX_ERRORS as e:
            self._ch_down(member, e)
            return
        try:
            conn.request("GET", "/media/" + urllib.parse.quote(name))
            resp = conn.getresponse()
            length = resp.getheader("Content-Length")
            if resp.status != 200 or length is None:
                self._send(404, b"not found", "text/plain")
                return
            self.send_response(200)
            self.send_header("Content-Type", resp.getheader("Content-Type", "application/octet-stream"))
            self.send_header("Content-Length", length)
            self.send_header("Cache-Control", "max-age=604800")
            self.end_headers()
            self.close_connection = True  # unless all of it gets through
            shutil.copyfileobj(resp, self.wfile, 64 * 1024)
            self.close_connection = bool(resp.length)  # cut short: hang up, or the phone waits for the rest
        except BOX_ERRORS as e:
            self.close_connection = True
            print("channel %s: file not passed on: %s" % (member["name"], e), flush=True)
        finally:
            conn.close()

    def _ch_post(self):
        found = None
        if self.headers.get("X-Pinecomm-Token") == TOKEN:
            found = self._ch_find()
        else:
            self._send(403, b'{"error":"bad token"}', "application/json")
        if found is None:
            self.close_connection = True  # the body is left unread
            return
        cid, member, path, _ = found
        if path == "/media":
            self._ch_upload(cid, member)
            return
        raw = self._check_token()
        if raw is None:
            return
        if path == "/memory":
            try:
                status, body = _box_raw(member, "POST", "/memory", raw)
            except BOX_ERRORS as e:
                self._ch_down(member, e)
                return
            self._ch_answer(member, status, body)
        elif path == "/stop":
            self._ch_stop(cid, member, raw)
        elif path in ("/text", "/push"):
            if not _start_sending(cid, self._turn_id()):
                self._ch_busy(member)
                return
            conn = resp = None
            try:
                found = self._ch_send(cid, member, raw, path == "/push")
                if found:
                    conn, resp = found
            finally:
                _stop_sending(cid)  # from here on the member's own busy slot counts
            if resp is not None:
                self._ch_pipe(member, conn, resp)
        else:
            self._send(404, b"not found", "text/plain")

    def _ch_stop(self, cid, member, raw):
        """Still being transcribed here: it never leaves. Otherwise the member stops it."""
        if _stop_before_handoff(cid, self._stop_id(raw)):
            self._send(200, b'{"stopped":true}', "application/json")
            return
        try:
            status, body = _box_raw(member, "POST", "/stop", raw)
        except BOX_ERRORS as e:
            self._ch_down(member, e)
            return
        if status == 404:  # older than v2.36
            status, body = 502, json.dumps({"error": "Update PineComm on %s to stop it from here" % member["name"]}).encode()
        self._ch_answer(member, status, body)

    def _ch_busy(self, member):
        self._send(409, json.dumps({"busy": True, "error": "%s is already answering" % member["name"]}).encode(),
                   "application/json")

    def _ch_send(self, cid, member, raw, is_audio):
        """Hand a message to the member, even if the phone has gone by now. Returns the open answer
        stream as (connection, response), or None if this has replied already."""
        media = self.headers.get("X-Media-Url", "")
        media = media.removeprefix("/ch/" + cid)
        if is_audio:
            try:  # before the slow part: no point transcribing for a box that's off or busy
                code, status = _box_request(member, "GET", "/status")
            except BOX_ERRORS as e:
                self._ch_down(member, e)
                return None
            if code != 200:
                self._ch_down(member, None if code == 403 else OSError("status answered %d" % code))
                return None
            if status.get("busy"):
                self._ch_busy(member)
                return None
            ctype = self.headers.get("Content-Type", "")
            suffix = next(("." + t for t in ("mp4", "ogg", "webm") if t in ctype), ".bin")
            try:
                text = transcribe(raw, suffix, lambda: _sending[cid]["stopped"])
            except Stopped:
                self._send(200, STOPPED_EARLY, "application/json")
                return None
            except Exception as e:  # noqa: BLE001 - it failed here, so it goes in neither log
                traceback.print_exc()
                self._send(500, json.dumps({"error": "transcribe failed: %s" % e}).encode(), "application/json")
                return None
            if not text and not media:
                self._send(200, json.dumps({"transcript": "", "reply": "Didn't catch that — try again."}).encode(), "application/json")
                return None
            raw = text.encode() or b" "  # a photo without words; an empty body is refused
        headers = {"X-Pinecomm-Hub": member["key"], "Content-Type": "text/plain"}
        if media:
            headers.update({"X-Media-Url": media, "X-Media-Kind": self.headers.get("X-Media-Kind", "file")})
        if self._turn_id():
            headers["X-Pinecomm-Turn"] = self._turn_id()
        local = self._wants_local()
        if local:  # that computer's own local model (v2.38)
            headers.update({"X-Pinecomm-Brain": "local", "X-Pinecomm-Local-Model": local})
        if not _handoff(cid):
            self._send(200, STOPPED_EARLY, "application/json")
            return None
        conn = None
        try:
            conn = _open_box(member, 90)  # it may shrink a photo before it answers; then it pings every 10s
            conn.request("POST", "/text", raw, headers)
            resp = conn.getresponse()
            if resp.status == 200 and "event-stream" in resp.getheader("Content-Type", ""):
                return conn, resp
            status, body = resp.status, resp.read()
        except BOX_ERRORS as e:
            if conn is not None:
                conn.close()
            self._ch_down(member, e)
            return None
        conn.close()
        self._ch_answer(member, status, body)
        return None

    def _ch_pipe(self, member, conn, resp):
        """Pass the answer stream on as it comes. If the phone leaves, stop: the member finishes and
        records the turn, and the page gets it from /ch/<id>/replies. Never send a turn again."""
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                line = resp.readline()
                if not line:
                    break
                self.wfile.write(line)
                if line == b"\n":  # end of an event
                    self.wfile.flush()
        except BOX_ERRORS as e:  # either side; the page notices the missing "done"
            print("channel %s: stream ended early: %s" % (member["name"], e), flush=True)
        finally:
            conn.close()

    def _ch_upload(self, cid, member):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        self.close_connection = True  # until the whole body has been read
        if not 0 < length <= MAX_MEDIA_BYTES:
            self._send(413 if length > 0 else 400, b'{"error":"too big"}' if length > 0 else b'{"error":"empty body"}', "application/json")
            return
        try:
            conn = _open_box(member, 90)  # iPhone photos are converted there before it answers
        except BOX_ERRORS as e:
            self._ch_down(member, e)
            return
        body = _BodyReader(self.rfile, length)
        try:
            conn.request("POST", "/media", body, {
                "X-Pinecomm-Hub": member["key"], "Content-Length": str(length),
                "Content-Type": self.headers.get("Content-Type", "application/octet-stream")})
            resp = conn.getresponse()
            status, answer = resp.status, json.loads(resp.read())
            if status == 200:
                answer["url"] = "/ch/%s%s" % (cid, answer["url"])
        except (*BOX_ERRORS, ValueError, KeyError, TypeError) as e:
            self._ch_down(member, e)
            return
        finally:
            conn.close()
        self.close_connection = bool(body.left)
        self._ch_answer(member, status, json.dumps(answer).encode())

    # --- settings on the page (v2.35) ---
    def _owner(self):
        """May this device change the setup? The token alone isn't enough once there's a PIN: a device
        that had the page open before the PIN was set still has the token."""
        if self.headers.get("X-Pinecomm-Token") == TOKEN and self._unlocked():
            return True
        self._send(403, b'{"error":"Reload the page and enter your PIN first"}', "application/json")
        return False

    def _setup_post(self):
        body = self._small_json()
        if body is None or not self._owner():
            return
        try:
            if self.path == "/setup/pin":
                self._setup_pin(body)
            elif self.path == "/setup/code":
                self._send(200, json.dumps({"code": make_pair_code(), "seconds": PAIR_CODE_S, "address": phone_link()}).encode(),
                           "application/json")
            elif self.path == "/setup/forget":  # a hub that may use this PineComm
                wanted = str(body.get("id") or "")
                gone = [k["hash"] for k in _load_hub_keys() if wanted and k["hash"][:16] == wanted]
                for digest in gone:
                    _forget_hub_key(digest)
                self._send(200 if gone else 404, json.dumps({"ok": bool(gone)}).encode(), "application/json")
            elif self.path == "/hub/members":
                self._hub_members(body)
            elif self.path == "/hub/members/remove":
                member, told = remove_member(str(body.get("id") or ""))
                self._send(200 if member else 404, json.dumps({"ok": bool(member), "told": told}).encode(), "application/json")
            else:
                self._send(404, b"not found", "text/plain")
        except (OSError, ValueError) as e:
            print("setup not saved: %s" % e, flush=True)
            self._send(500, b'{"error":"PineComm couldn\'t save this. Is its disk full?"}', "application/json")

    def _setup_pin(self, body):
        """{"pin", "current"}: set or change the PIN, or remove it with an empty one. Changing it takes the current one."""
        new = body.get("pin")
        if not isinstance(new, str) or (new and not re.fullmatch(r"[0-9]{4,8}", new)):
            self._send(400, b'{"error":"A PIN is 4 to 8 digits"}', "application/json")
            return
        if _load_pin() is not None:
            current = body.get("current")
            cookie, error, wait = _try_pin(current if isinstance(current, str) else "")
            if cookie is None:
                if wait:
                    error = "Too many wrong PINs. Try again in %d minutes" % ((wait + 59) // 60)
                elif error.startswith("Wrong"):
                    error = "That's not your current PIN"
                self._send(403, json.dumps({"error": error}).encode(), "application/json")
                return
        cookie = ""
        if new:
            _save_pin(new)
            cookie = _try_pin(new)[0]  # this device has just shown it knows the PIN
        else:
            _remove_pin()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "11")
        if cookie:
            self._send_cookie(cookie)
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def _hub_members(self, body):
        """POST /hub/members {"address", "code", "name"}: pair another PineComm from the page."""
        address, code, name = (str(body.get(k) or "").strip() for k in ("address", "code", "name"))
        if not address or not code:
            self._send(400, b'{"error":"Fill in the address and the code"}', "application/json")
            return
        cid, member, err = add_member(address, code, name)
        if err:
            self._send(400, json.dumps({"error": err[:1].upper() + err[1:]}).encode(), "application/json")
            return
        self._send(200, json.dumps({"id": cid, "name": member["name"], "box": member["box"]}).encode(), "application/json")

    def _unlock(self):
        """POST /unlock {"pin"}."""
        body = self._small_json()
        if body is None:
            return
        guess = body.get("pin")
        if not isinstance(guess, str) or not re.fullmatch(r"[0-9]{4,8}", guess):
            self._send(400, b'{"error":"A PIN is 4 to 8 digits."}', "application/json")
            return
        try:
            cookie, error, wait = _try_pin(guess)
        except OSError as e:
            print("unlock failed: %s" % e, flush=True)
            self._send(500, b'{"error":"PineComm couldn\'t save this. Is its disk full?"}', "application/json")
            return
        if cookie is None:
            self._send(429 if wait else 403, json.dumps({"error": error, "wait": wait}).encode(), "application/json")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "11")
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self._send_cookie(cookie)
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def _turn_id(self):
        """The id the page chose for this turn (v2.36), "" if none or not one of ours."""
        turn_id = self.headers.get("X-Pinecomm-Turn", "")
        return turn_id if re.fullmatch(r"[0-9a-f]{16}", turn_id) else ""

    def _stop_id(self, raw):
        """The turn a /stop body names: {"id": "..."}. "" means whatever is running."""
        try:
            return str(json.loads(raw).get("id") or "")
        except (ValueError, AttributeError):
            return ""

    def _wants_local(self):
        """v2.27: X-Pinecomm-Brain: local (the page's Hermie/Local toggle)
        routes this transmission to the chat-only local model, and X-Pinecomm-Local-Model
        (v2.28) says which. Returns "" for Hermie."""
        if self.headers.get("X-Pinecomm-Brain", "").strip().lower() != "local":
            return ""
        return self.headers.get("X-Pinecomm-Local-Model", "").strip() or "default"

    def _ask_start(self, text, local=""):
        """Shared by GET/POST /ask: validate, start a TurnJob, return {"id"}
        immediately. The job runs to completion in its own thread; GET
        /reply?id=... reports pending/done. A failed brain call still ends
        as status done with a short spoken error as the reply."""
        text = (text or "").strip()
        norm = _norm_text(text)
        # Busy/empty keep their error codes but also carry an id whose reply is
        # speakable, so the Shortcut always has something to say (v2.6).
        if not text:
            jid = _register_ask(CannedJob("I didn't hear anything. Radio off.", bye=True))
            self._send(400, json.dumps({"error": "empty text", "id": jid}).encode(), "application/json")
            return
        if norm in _SIGN_OFFS:
            jid = _register_ask(CannedJob("Over and out.", bye=True))
            self._send(200, json.dumps({"id": jid}).encode(), "application/json")
            return
        slot = _claim_slot("thinking")
        if slot is None:
            self._busy_reject(_register_ask(CannedJob(
                "Channel's busy, I'm still on the last one. Give me a moment and try again.")))
            return
        try:
            job = TurnJob(slot, text, bye=norm.endswith("over and out"), local=local)
        except Exception:
            _release_slot(slot)
            raise
        jid = _register_ask(job)
        self._send(200, json.dumps({"id": jid}).encode(), "application/json")

    def _say(self, text, loop=False):
        """One Shortcut turn. Returns (plain speakable text, job answered or None).
        loop: the caller is a hub whose Shortcut polls /next."""
        global _last_say, _say_current
        text = (text or "").strip()
        norm = _norm_text(text)
        _say_current = None  # /next only ever talks about this run's turn
        prev = _last_say
        missed = (prev is not None and not prev.delivered and not prev.stopped
                  and time.time() - prev.started < SAY_MISSED_S)
        prefix = ""
        if norm in _SIGN_OFFS:
            return "Over and out.", None
        if norm in _SAY_AGAIN:
            if prev is None:
                return "I don't have an answer waiting.", None
            job = prev
        elif missed and (not norm or _same_question(norm, _norm_text(prev.text))):
            job, prefix = prev, "We got cut off. "
        elif not norm:
            return "I didn't hear anything. Try again.", None
        elif len(text.split()) == 1 and not (_question_open() and _last_say):
            # iOS cuts an unencoded URL at the first space, so a lone word is
            # probably a chopped sentence. Never let the brain act on it, unless it
            # answers a question and longer messages have come through whole.
            return ("I only got one word: %s. If you said more, the shortcut is missing "
                    "its URL Encode step. Check step 5 in the guide." % text), None
        else:
            slot = _claim_slot("thinking")
            if slot is None:
                return "I'm still on the last one. Give me a minute, then try again.", None
            try:
                job = TurnJob(slot, text)
            except Exception:
                _release_slot(slot)
                raise
            _last_say = job
        job.nexts = 0
        job.delivered = job.turn_offered = False  # "answer" replays the question, then listens
        _say_current = job
        if loop or os.path.exists(SAY_LOOP_FLAG):
            # The Shortcut polls /next: answer fast or say what's happening.
            _wait_job(job, SAY_FIRST_S, or_tool=True)
            if not job.done:
                return _filler(job), None
        else:
            _wait_job(job, SAY_WAIT_S)
            if not job.done:
                return "On it. This one needs more time. Run me again in a minute and say: answer.", None
        return prefix + job.aloud(), job

    def _next(self, talk=False):
        """Follow-up inside the Shortcut's Repeat: the answer, a spoken update,
        "Your turn" once after a question (talk=1 only), or silence once there
        is nothing left to say."""
        job = _say_current
        if job is None:
            return SAY_SILENCE, None
        if job.delivered:
            # Only while it's still the open question: the page may have answered it.
            if talk and job.asking and not job.turn_offered and _question_open() == job.asking:
                job.turn_offered = True
                return SAY_YOUR_TURN, None
            return SAY_SILENCE, None
        job.nexts += 1
        # The last repeat holds on longer: it is the final chance to speak the answer.
        _wait_job(job, SAY_WAIT_S if job.nexts >= SAY_REPEATS else SAY_NEXT_S)
        if job.done:
            return job.aloud(), job
        if job.nexts >= SAY_REPEATS:
            return "This one's taking a while. Run me again later and say: answer.", None
        return _filler(job), None

    def _send_spoken(self, text, job):
        """Mark an answer delivered only if the phone was still there to get it."""
        try:
            self._send(200, text.encode(), "text/plain; charset=utf-8")
        except OSError:
            self.close_connection = True
            print("phone hung up early%s" % (", answer kept for the next run" if job else ""), flush=True)
            return
        if job is not None:
            job.delivered = True

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send_page(PAGE)
        elif self.path in ("/shortcut-guide.html", "/guide"):
            # Static serve of the Shortcuts build guide (read per-request so
            # edits go live without a restart). Tailnet-only, like the app.
            try:
                with open(os.path.join(APP_DIR, "shortcut-guide.html"), "rb") as f:
                    guide = f.read().replace(b"__TOKEN__", TOKEN.encode())
                # Links use the address this page was opened at.
                host = html.escape(self.headers.get("Host") or "", quote=True)
                scheme = "http" if host.startswith(("127.0.0.1", "localhost")) else "https"
                guide = guide.replace(b"__BASE_URL__", ("%s://%s" % (scheme, host)).encode())
            except OSError:
                self._send(404, b'{"error":"guide missing"}', "application/json")
                return
            self._send_page(guide)
        elif self.path == "/health":
            self._send(200, b'{"ok":true}', "application/json")
        elif urllib.parse.urlparse(self.path).path == "/say":
            # GET /say?token=...&text=... (v2.9): text comes LAST so the
            # Shortcut is "paste this link, add the pill at the end".
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            hub = self._from_hub()
            if not hub and qs.get("token", [""])[0] != TOKEN:
                self._send(403, b"The link is wrong. Copy it again from the guide.", "text/plain; charset=utf-8")
                return
            loop = hub and self.headers.get("X-Pinecomm-Loop") == "1"
            self._send_spoken(*self._say(qs.get("text", [""])[0], loop))
        elif urllib.parse.urlparse(self.path).path == "/next":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            hub = self._from_hub()
            if not hub and qs.get("token", [""])[0] != TOKEN:
                self._send(403, b"The second link is wrong. Copy it again from the guide.", "text/plain; charset=utf-8")
                return
            # The flags are about this computer's own Shortcut, so a hub's call never sets them.
            if not hub and not os.path.exists(SAY_LOOP_FLAG):
                open(SAY_LOOP_FLAG, "w").close()
            talk = qs.get("talk", [""])[0] == "1"
            if talk and not hub and not os.path.exists(SAY_TALK_FLAG):
                open(SAY_TALK_FLAG, "w").close()
            self._send_spoken(*self._next(talk))
        elif self.path.startswith("/ask"):
            # GET /ask?text=...&token=... (v2.5): Shortcuts kept flipping the
            # Method to GET, so accept a GET variant too — same async {"id"}.
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            token = qs.get("token", [self.headers.get("X-Pinecomm-Token", "")])[0]
            if token != TOKEN:
                self._send(403, b'{"error":"bad token"}', "application/json")
                return
            self._ask_start(qs.get("text", [""])[0],
                            local=(qs.get("model", [""])[0].strip() or "default")
                            if qs.get("brain", [""])[0].strip().lower() == "local" else "")
        elif self.path.startswith("/reply"):
            # GET /reply?id=...&token=... (v2.5): poll an /ask job.
            # -> {"status":"pending"} or {"status":"done","reply": "..."}
            # A failed brain call arrives as done with a short spoken error.
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            token = qs.get("token", [self.headers.get("X-Pinecomm-Token", "")])[0]
            if token != TOKEN:
                self._send(403, b'{"error":"bad token"}', "application/json")
                return
            jid = qs.get("id", [""])[0]
            with _ask_lock:
                job = _ASK_JOBS.get(jid)
            if job is None:
                self._send(404, json.dumps({
                    "error": "unknown id", "bye": "yes",
                    "reply": "Your message didn't reach me. Check the URL Encode step in the shortcut.",
                }).encode(), "application/json")
                return
            # Long-poll: wait=NN (max 30s) holds the connection until done or
            # timeout — lets a flat 7-action Shortcut skip loops and Ifs.
            try:
                wait_s = min(30.0, max(0.0, float(qs.get("wait", ["0"])[0])))
            except ValueError:
                wait_s = 0.0
            deadline = time.time() + wait_s
            while not job.done and time.time() < deadline:
                time.sleep(0.5)
            if not job.done:
                self._send(200, json.dumps({
                    "status": "pending",
                    "reply": "Still working on it. The answer will be in the PineComm app.",
                }).encode(), "application/json")
                return
            reply = "Stopped." if getattr(job, "stopped", "") else job.reply if job.reply else "brain didn't answer — try again"
            out = {"status": "done", "reply": reply}
            if job.bye:  # key only present when the loop should end
                out["bye"] = "yes"
            self._send(200, json.dumps(out).encode(), "application/json")
        elif self.path == "/manifest.json":
            # Web app manifest (v2.3): gives iOS a real identity for the web
            # app — name, unique id, icons — so Siri/Spotlight can find it and
            # sibling Pine web apps on this host stay distinguishable.
            manifest = {
                "id": "/pinecomm/",
                "name": "PineComm",
                "short_name": "PineComm",
                "start_url": "/",
                "scope": "/",
                "display": "standalone",
                "background_color": "#12251a",
                "theme_color": "#12251a",
                "icons": [
                    {"src": "/icon.png", "sizes": "180x180", "type": "image/png"},
                    {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                    {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                ],
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json")
            self.send_header("Content-Length", str(len(json.dumps(manifest))))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(json.dumps(manifest).encode())
        elif self.path == "/icon-192.png":
            self._send_file(os.path.join(APP_DIR, "icon-192.png"))
        elif self.path == "/icon-512.png":
            self._send_file(os.path.join(APP_DIR, "icon-512.png"))
        elif self.path == "/icon.png":
            # PWA home-screen icon (iOS apple-touch-icon); lives in APP_DIR,
            # NOT media/ — the 30-day prune would delete it there.
            self._send_file(os.path.join(APP_DIR, "icon-180.png"))
        elif self.path == "/favicon.png":
            self._send_file(os.path.join(APP_DIR, "favicon-64.png"))
        elif self.path.startswith("/media/"):
            # basename() blocks any traversal attempt via ../
            name = os.path.basename(urllib.parse.unquote(self.path[len("/media/"):]))
            fp = os.path.join(MEDIA_DIR, name)
            if name and os.path.isfile(fp):
                self._send_file(fp)
            else:
                self._send(404, b"not found", "text/plain")
        elif self.path == "/local":  # v2.27: which local models are there? (none hides the page's button)
            if not self._allowed():
                self._send(403, b'{"error":"bad token"}', "application/json")
                return
            self._send(200, json.dumps({"models": local_models()[0]}).encode(), "application/json")
        elif self.path in ("/update", "/update?force=1"):
            if self.headers.get("X-Pinecomm-Token") != TOKEN:
                self._send(403, b'{"error":"bad token"}', "application/json")
                return
            self._send(200, json.dumps(update_status(self.path.endswith("force=1"))).encode(), "application/json")
        elif self.path == "/setup":
            if not self._owner():
                return
            self._send(200, json.dumps({
                "pin": _load_pin() is not None,
                "hubs": [{"id": k["hash"][:16], "name": k.get("label", "?"), "added": k.get("added", "")} for k in _load_hub_keys()],
                "boxes": [{"id": i, "name": m["name"], "box": m["box"]} for i, m in _members_or_none().items()],
            }).encode(), "application/json")
        elif self.path == "/channels":
            if self.headers.get("X-Pinecomm-Token") != TOKEN:
                self._send(403, b'{"error":"bad token"}', "application/json")
                return
            self._send(200, json.dumps({"channels": list_channels(), "pin": _load_pin() is not None}).encode(), "application/json")
        elif self.path.startswith("/ch/"):
            self._ch_get()
        elif self.path == "/hub/whoami":
            if not self._from_hub():
                self._send(403, b'{"error":"bad key"}', "application/json")
                return
            self._send(200, json.dumps({"name": CHANNEL_NAME, "box": BOX_NAME, "version": VERSION}).encode(), "application/json")
        elif self.path == "/status":
            # Server-truth busy indicator (v2.1): is a turn in flight right now?
            if not self._allowed():
                self._send(403, b'{"error":"bad token"}', "application/json")
                return
            self._send(200, json.dumps({
                **_busy_snapshot(), "memory": memory_mode, "asking": _question_open()}).encode(), "application/json")
        elif self.path.startswith("/replies"):
            # Finished-turn sync for pages that were suspended mid-answer (v1.5).
            if not self._allowed():
                self._send(403, b'{"error":"bad token"}', "application/json")
                return
            try:
                since = float(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("since", ["0"])[0])
            except ValueError:
                since = 0.0
            items = [r for r in replies if r["ts"] > since]
            self._send(200, json.dumps({"items": items}).encode(), "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def _check_token(self):
        """Drain the body (keep-alive safety), then verify the token (or a hub's key)."""
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        if not self._allowed():
            self._send(403, b'{"error":"bad token"}', "application/json")
            return None
        if not raw:
            self._send(400, b'{"error":"empty body"}', "application/json")
            return None
        return raw

    def _busy_reject(self, ask_id=None):
        """409 when _claim_slot said busy (before transcription, so a
        rejected press costs nothing). Body carries the busy snapshot."""
        snap = _busy_snapshot()
        if ask_id:
            snap["id"] = ask_id
        snap["error"] = "channel busy — hermie is already answering"
        self._send(409, json.dumps(snap).encode(), "application/json")

    def do_POST(self):
        if self.path == "/unlock":
            self._unlock()
        elif self.path.startswith("/ch/"):
            self._ch_post()
        elif self.path.startswith(("/setup/", "/hub/members")):
            self._setup_post()
        elif self.path == "/hub/pair":
            self._hub_pair()
        elif self.path == "/hub/unpair":
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            if not self._from_hub():
                self._send(403, b'{"error":"bad key"}', "application/json")
                return
            _forget_hub_key(_sha256(self.headers["X-Pinecomm-Hub"]))
            self._send(200, b'{"ok":true}', "application/json")
        elif self.path == "/push":
            ctype = self.headers.get("Content-Type", "")
            suffix = ".mp4" if "mp4" in ctype else (".ogg" if "ogg" in ctype else (".webm" if "webm" in ctype else ".bin"))
            raw = self._check_token()
            if raw is None:
                return
            # Claim before transcribing (v2.7): a second press during the
            # decode gets its 409 instead of starting a second turn.
            slot = _claim_slot("decoding", self._turn_id())
            if slot is None:
                self._busy_reject()
                return
            job = None
            try:
                try:
                    text = transcribe(raw, suffix, lambda: slot["stopped"])
                except Stopped:
                    self._send(200, STOPPED_EARLY, "application/json")
                    return
                except Exception as e:  # noqa: BLE001
                    print("transcribe failed:", flush=True)
                    traceback.print_exc()
                    _record_reply("(voice message)", "⌁ couldn't make out that recording — send it again",
                                  error="transcribe failed: %s" % e)
                    self._send(500, json.dumps({"error": "transcribe failed: %s" % e}).encode(), "application/json")
                    return
                media_note, image_b64 = self._media_headers()
                text = (text + media_note).strip()
                if not text:
                    self._send(200, json.dumps({"transcript": "", "reply": "Didn't catch that — try again."}).encode(), "application/json")
                    return
                job = TurnJob(slot, text, image_b64=image_b64, local=self._wants_local())
            finally:
                if job is None:
                    _release_slot(slot)
            self._relay(job)
        elif self.path == "/text":
            # Plain-text push (used after media uploads so Hermie knows a
            # photo/video arrived). Same streamed-reply flow, no transcription.
            raw = self._check_token()
            if raw is None:
                return
            slot = _claim_slot("thinking", self._turn_id())
            if slot is None:
                self._busy_reject()
                return
            job = None
            try:
                note = raw.decode("utf-8", "replace").strip()
                media_note, image_b64 = self._media_headers()
                text = (note + media_note).strip()
                if not text:
                    self._send(200, b'{"reply":"empty note"}', "application/json")
                    return
                job = TurnJob(slot, text, image_b64=image_b64, local=self._wants_local())
            finally:
                if job is None:
                    _release_slot(slot)
            self._relay(job)
        elif self.path == "/ask":
            # POST /ask (v2.5): accepts {"text": ...}, returns {"id"} instantly —
            # the turn runs in a TurnJob in the background; poll GET /reply?id=.
            raw = self._check_token()
            if raw is None:
                return
            try:
                payload = json.loads(raw.decode("utf-8", "replace"))
                text = (payload.get("text") if isinstance(payload, dict) else str(payload)).strip()
            except json.JSONDecodeError:
                text = raw.decode("utf-8", "replace").strip()
            self._ask_start(text, local=self._wants_local())
        elif self.path == "/memory":
            raw = self._check_token()
            if raw is None:
                return
            mode = raw.decode("utf-8", "replace").strip()
            if mode not in MEMORY_MODES:
                self._send(400, b'{"error":"use quick or deep"}', "application/json")
                return
            _set_mode(mode)
            self._send(200, json.dumps({"memory": mode}).encode(), "application/json")
        elif self.path == "/stop":
            raw = self._check_token()
            if raw is None:
                return
            self._send(200, json.dumps({"stopped": stop_turn(self._stop_id(raw))}).encode(), "application/json")
        elif self.path == "/update":
            if self._check_token() is None:
                return
            offer = update_status()
            if offer["running"] or not offer["latest"] or offer["blocked"]:
                self._send(409, json.dumps({"error": "An update is already running." if offer["running"] else
                                            offer["blocked"] or "PineComm is already up to date."}).encode(), "application/json")
                return
            slot = _claim_slot("updating")
            if slot is None:
                self._send(409, b'{"error":"Still answering. Try again in a moment."}', "application/json")
                return
            try:
                os.unlink(UPDATE_LOG)  # its last line must be about this update
            except OSError:
                pass
            threading.Thread(target=start_update, args=(slot,), daemon=True).start()
            self._send(200, b'{"ok":true}', "application/json")
        elif self.path == "/media":
            self._handle_media_upload()
        elif self.path == "/speak":
            self._handle_speak()
        else:
            self._send(404, b"not found", "text/plain")

    def _handle_media_upload(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not self._allowed():
            self.close_connection = True
            self._send(403, b'{"error":"bad token"}', "application/json")
            return
        if not length:
            self._send(400, b'{"error":"empty body"}', "application/json")
            return
        if length > MAX_MEDIA_BYTES:
            self.close_connection = True  # don't drain 500 MB just to keep alive
            self._send(413, b'{"error":"too big"}', "application/json")
            return
        ctype = (self.headers.get("Content-Type", "") or "").split(";")[0].strip().lower()
        ext, kind = MEDIA_TYPES.get(ctype, (".bin", "file"))
        tmp = os.path.join(MEDIA_DIR, ".upload-%s.tmp" % secrets.token_hex(4))  # a hub may be uploading too
        try:
            remaining = length
            with open(tmp, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(64 * 1024, remaining))
                    if not chunk:
                        raise OSError("client disconnected mid-upload")
                    f.write(chunk)
                    remaining -= len(chunk)
            # iPhone photo-library HEICs: convert to JPEG so every viewer
            # (and Hermie's vision tooling) can read them; keep raw if it fails.
            if ext == ".heic":
                jpg = tmp + ".jpg"
                try:
                    subprocess.run(
                        ["ffmpeg", "-loglevel", "error", "-y", "-i", tmp,
                         "-frames:v", "1", "-q:v", "2", jpg],
                        capture_output=True, check=True, timeout=60,
                    )
                    if os.path.getsize(jpg) > 0:
                        os.remove(tmp)
                        tmp, ext, kind = jpg, ".jpg", "image"
                except Exception:  # noqa: BLE001
                    pass
            name = "m" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3) + ext
            final = os.path.join(MEDIA_DIR, name)
            os.replace(tmp, final)
        except Exception as e:  # noqa: BLE001
            try:
                os.remove(tmp)
            except OSError:
                pass
            self._send(500, json.dumps({"error": "upload failed: %s" % e}).encode(), "application/json")
            return
        self._send(200, json.dumps({"url": "/media/" + name, "path": final, "kind": kind}).encode(), "application/json")

    def _handle_speak(self):
        """POST /speak {"text": ..., "voice": "aria"} -> mp3 bytes (audio/mpeg), cached in media/."""
        raw = self._check_token()
        if raw is None:
            return
        try:
            req = json.loads(raw.decode("utf-8"))
            text = req.get("text", "").strip()
            voice = TTS_VOICES.get(str(req.get("voice")), TTS_VOICE)   # only ever a listed voice
        except Exception:  # noqa: BLE001
            self._send(400, b'{"error":"bad json"}', "application/json")
            return
        if not text:
            self._send(400, b'{"error":"empty text"}', "application/json")
            return
        text = text[:TTS_MAX_CHARS]
        key = hashlib.sha256((voice + "|" + text).encode("utf-8")).hexdigest()[:24]
        final = os.path.join(MEDIA_DIR, "tts_%s.mp3" % key)
        if not os.path.isfile(final) or os.path.getsize(final) == 0:
            # Unique name: two requests for the same text must not share a file.
            tmp = "%s.%s.part" % (final, secrets.token_hex(4))
            try:
                asyncio.run(_tts_synthesize(text, tmp, voice))
                if os.path.getsize(tmp) == 0:
                    raise RuntimeError("edge-tts produced an empty file")
                os.replace(tmp, final)
            except Exception as e:  # noqa: BLE001
                print("tts failed:", flush=True)
                traceback.print_exc()
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                self._send(500, json.dumps({"error": "tts failed: %s" % e}).encode(), "application/json")
                return
        with open(final, "rb") as f:
            data = f.read()
        self._send(200, data, "audio/mpeg")

    def _media_headers(self):
        """Resolve X-Media-Url/X-Media-Kind headers (set after /media upload).
        Returns (media_text, image_b64). Images also become vision parts."""
        url = self.headers.get("X-Media-Url", "")
        kind = self.headers.get("X-Media-Kind", "file")
        if not url:
            return "", None
        name = os.path.basename(urllib.parse.unquote(url[len("/media/"):]))
        path = os.path.join(MEDIA_DIR, name)
        if not name or not os.path.isfile(path):
            return "\n[an attachment was referenced but is missing on disk]", None
        size_mb = os.path.getsize(path) / (1024 * 1024)
        if kind == "image":
            # Downscale for vision + store a stable base64 part
            small = path + ".vision.jpg"
            try:
                subprocess.run(
                    ["ffmpeg", "-loglevel", "error", "-y", "-i", path,
                     "-vf", "scale='min(1280,iw)':-2", "-q:v", "5", small],
                    capture_output=True, check=True, timeout=60,
                )
                vision_src = small
            except Exception:  # noqa: BLE001
                vision_src = path
            try:
                with open(vision_src, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode()
            except OSError:
                return "\n[photo attachment failed to load]", None
            note = "\n[%s attached a photo: %s on disk, %s — it is included in this message]" % (USER_NAME, path, name)
            return note, b64
        label = "video" if kind == "video" else "file"
        note = ("\n[%s attached a %s: %s — saved on disk at %s "
                "(%.1f MB, served at http://127.0.0.1:%d%s). "
                "You can act on it directly with your tools (ffprobe, read, move, etc.).]" % (
                    USER_NAME, label, name, path, size_mb, BIND_PORT, url))
        return note, None

    def _relay(self, job):
        """Stream the brain's answer as SSE: transcript-less for /text, else
        transcript event first, then live deltas. The brain call runs in a
        TurnJob that always completes — if the client disconnects mid-stream
        (iOS backgrounding), the job keeps going and records the reply for
        the page's /replies sync."""
        # Connection: close lets the client read until EOF (no Content-Length).
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            def event(obj):
                self.wfile.write(("data: %s\n\n" % json.dumps(obj)).encode())
                self.wfile.flush()

            event({"type": "transcript", "transcript": job.text, "id": job.id})
            client_gone = False
            last_sent = time.monotonic()
            while True:
                try:
                    item = job.deltas.get(timeout=1.0)
                except queue.Empty:
                    # Brain still thinking (first token can take many seconds) —
                    # keep the SSE stream open; do NOT let Empty kill the relay.
                    if not client_gone and time.monotonic() - last_sent >= PING_EVERY_S:
                        try:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                            last_sent = time.monotonic()
                        except OSError:
                            client_gone = True
                    continue
                if item is _DONE:
                    break
                if client_gone:
                    continue
                try:
                    if isinstance(item, tuple):
                        event({"type": item[0], "text": item[1]})
                    else:
                        event({"type": "delta", "text": item})
                    last_sent = time.monotonic()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    client_gone = True
            if not client_gone:
                if job.stopped:
                    event({"type": "stopped", "text": job.stopped})
                elif job.error:
                    event({"type": "error", "error": "brain didn't answer: %s" % job.error})
                else:
                    event({"type": "done", "spoken": job.spoken(), "asking": job.asking})
            self.close_connection = True
        except (BrokenPipeError, ConnectionResetError):
            pass
        # job thread finishes the brain call and records the reply either way


# --- doctor (v2.23): `server.py doctor` checks the whole setup and says how to fix it.
# Each check returns (status, message, fix), status being ok | warn | fail | skip. To add
# one, write the function and list it in CHECKS. Checks only read: they create nothing. ---
TESTED_PYTHONS = ((3, 12), (3, 13))
SERVICE = "pinecomm"
_START_HINT = "systemctl --user restart %s, or run it by hand: .venv/bin/python server.py" % SERVICE


def _run(*cmd):
    """(exit code, stdout, stderr). A missing or stuck program is a failure, not a crash."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return p.returncode, p.stdout, p.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def _mode_check(path, name):
    mode = os.stat(path).st_mode & 0o777
    if mode & 0o077:
        return "warn", "%s can be read by other users of this computer (mode %o)" % (name, mode), "chmod 600 " + name
    return "ok", "%s is there and private" % name, ""


def _check_python(quick):
    v = sys.version_info[:2]
    name = "Python %d.%d" % v
    if v < (3, 10):
        return "warn", name + " is older than PineComm supports", "Install Python 3.10 or newer, then run ./install.sh"
    if v > TESTED_PYTHONS[-1]:
        return "warn", name + " is newer than the versions PineComm was tested with", ""
    return "ok", name, ""


def _check_packages(quick):
    fix = "./install.sh"
    if sys.prefix == sys.base_prefix:
        return "fail", "not running from PineComm's own Python (.venv)", "Run it as: .venv/bin/python server.py doctor"
    if os.environ.get("PYTHONPATH"):
        fix = "PYTHONPATH is set in this terminal and may be the cause: run `unset PYTHONPATH` and try again"
    for name in ("faster_whisper", "edge_tts", "numpy"):
        try:
            if not quick:
                importlib.import_module(name)
            elif importlib.util.find_spec(name) is None:
                raise ImportError("not installed")
        except Exception as e:  # noqa: BLE001 - a broken package can raise anything
            reason = (str(e).strip().splitlines() or [type(e).__name__])[0]
            return "fail", "Python package %s doesn't load (%s)" % (name, reason), fix
    return "ok", "Python packages are installed", ""


def _check_ffmpeg(quick):
    code, _, err = _run("ffmpeg", "-version")
    if code:
        return "fail", "ffmpeg doesn't run (%s)" % err[:200], "Install it, for example: sudo apt install ffmpeg"
    return "ok", "ffmpeg runs", ""


def _check_config(quick):
    path = os.path.join(APP_DIR, "config.env")
    if not os.path.exists(path):
        return "warn", "no config.env, so the defaults are in use", "cp config.env.example config.env && chmod 600 config.env"
    return _mode_check(path, "config.env")


def _check_assistant(quick):
    code, message = check_assistant()
    fix = {
        "ok": "",
        "unreachable": "Start your assistant (for Hermes, its API server), or correct PINECOMM_API_BASE in config.env",
        "bad_key": "Set PINECOMM_API_KEY in config.env to your assistant's key (for Hermes, API_SERVER_KEY in ~/.hermes/.env)",
        "no_model": "Set PINECOMM_MODEL in config.env to a model from the list",
        "not_openai": "Correct PINECOMM_API_BASE in config.env. Leave off any /v1 at the end: PineComm adds it",
    }[code]
    return "ok" if code == "ok" else "fail", message, fix


def _check_whisper(quick):
    if quick:
        return "skip", "speech model not checked (--quick)", ""
    missing = ("warn", "speech model %s isn't downloaded yet, so the first start or voice message will be slow" % WHISPER_MODEL,
               "It downloads by itself when PineComm starts")
    try:
        from faster_whisper.utils import download_model
        path = WHISPER_MODEL if os.path.isdir(WHISPER_MODEL) else download_model(WHISPER_MODEL, local_files_only=True)
    except ImportError:
        return "skip", "speech model not checked: the Python packages don't load", ""
    except ValueError as e:
        return "fail", "PINECOMM_WHISPER_MODEL: %s" % e, "Use tiny, base, small or medium in config.env"
    except Exception:  # noqa: BLE001 - not in the cache
        return missing
    if not os.path.exists(os.path.join(path, "model.bin")):
        return missing
    return "ok", "speech model %s is downloaded" % WHISPER_MODEL, ""


def _check_token(quick):
    if not os.path.exists(TOKEN_FILE):
        return "warn", "no token.txt yet", "It's made the first time PineComm starts"
    return _mode_check(TOKEN_FILE, "token.txt")


def _check_pin(quick):
    pin = _load_pin()
    if pin is None:
        return "ok", "no PIN: anyone on your tailnet who opens the page can use it (server.py set-pin adds one)", ""
    if not pin:
        return "fail", "pin.json is damaged, so no PIN unlocks the page", ".venv/bin/python server.py set-pin"
    status, message, fix = _mode_check(PIN_FILE, "pin.json")
    return status, "the page asks for a PIN" if status == "ok" else message, fix


def _check_running(quick):
    base = "http://%s:%d" % (BIND_HOST, BIND_PORT)
    try:
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            page = resp.read(1 << 20).decode("utf-8", "replace")
        with urllib.request.urlopen(base + "/health", timeout=5) as resp:
            healthy = json.load(resp).get("ok") is True
    except urllib.error.URLError as e:
        if not isinstance(e, urllib.error.HTTPError):
            return "fail", "PineComm isn't running on port %d" % BIND_PORT, _START_HINT
        page, healthy = "", False
    except Exception:  # noqa: BLE001 - whatever is there doesn't speak like PineComm
        page, healthy = "", False
    version = page_version(page)
    if not (healthy and version):
        return "fail", "something other than PineComm is using port %d" % BIND_PORT, "Stop it, or set another PINECOMM_PORT in config.env"
    if version != VERSION:
        return "warn", "PineComm %s is running but the files here are %s" % (version, VERSION), "systemctl --user restart " + SERVICE
    return "ok", "PineComm %s is running on port %d" % (version, BIND_PORT), ""


def service_info():
    """What systemd knows about the PineComm unit, or None without a systemd user session."""
    code, out, _ = _run("systemctl", "--user", "show", SERVICE,
                        "-p", "LoadState,ActiveState,UnitFileState,WorkingDirectory,FragmentPath")
    info = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if code or "LoadState" not in info:
        return None
    # systemd writes "!/dir" for "-/dir" (missing folder allowed)
    folder = info.get("WorkingDirectory", "").lstrip("!")
    info["here"] = bool(folder) and os.path.realpath(folder) == os.path.realpath(APP_DIR)
    return info


def _check_service(quick):
    if not sys.platform.startswith("linux") or not shutil.which("systemctl"):
        return "skip", "no systemd here, so no background service to check", ""
    info = service_info()
    if info is None:
        return "warn", "can't reach your systemd user session", "Log in to this computer directly (not with su or sudo) and try again"
    if info["LoadState"] == "not-found":
        return "warn", "no background service, so PineComm stops when you close its terminal", "./install.sh"
    if not info["here"]:
        return "fail", "the background service runs another folder: %s" % (info.get("WorkingDirectory") or "none set"), "Run ./install.sh here to point it at this folder"
    if info["ActiveState"] != "active":
        return "fail", "the background service is %s" % info["ActiveState"], "journalctl --user -u %s -n 20 shows why. Then: systemctl --user restart %s" % (SERVICE, SERVICE)
    if info.get("UnitFileState") != "enabled":
        return "warn", "the background service won't start by itself after a reboot", "systemctl --user enable " + SERVICE
    return "ok", "background service is running and starts by itself", ""


def _check_linger(quick):
    if not shutil.which("loginctl") or not service_info():
        return "skip", "logout behaviour not checked: no systemd user session", ""
    code, out, _ = _run("loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value")
    if code or out.strip() != "yes":
        return "warn", "PineComm stops when you log out of this computer", "loginctl enable-linger"
    return "ok", "PineComm keeps running after you log out", ""


def _tailscale_json(*args):
    """(parsed output, "") or (None, why not)."""
    code, out, err = _run("tailscale", *args, "--json")
    if code:
        return None, err or "tailscale failed"
    try:
        found = json.loads(out or "{}")
        return (found, "") if isinstance(found, dict) else (None, "unexpected output from tailscale")
    except ValueError:
        return None, "unexpected output from tailscale"


def _is_us(target):
    """Does this proxy target ("http://127.0.0.1:8790", "127.0.0.1:8790") point at PineComm?"""
    try:
        url = urllib.parse.urlsplit(target if "://" in target else "//" + target)
        return url.hostname in ("127.0.0.1", "localhost", "::1") and url.port == BIND_PORT
    except ValueError:
        return False


def tailscale_shares():
    """({https port: "ours" | "public" | "other"}, "") or (None, why not). "public" is PineComm
    behind Funnel. Any port the serve config uses for something else is "other"."""
    config, err = _tailscale_json("serve", "status")
    if config is None:
        return None, err
    shares = {}
    try:
        # A `tailscale serve` left running in a terminal is listed under Foreground.
        for part in [config, *(config.get("Foreground") or {}).values()]:
            funnel = {int(k.rsplit(":", 1)[1]) for k, on in (part.get("AllowFunnel") or {}).items() if on}
            for port, tcp in (part.get("TCP") or {}).items():
                port, ours = int(port), _is_us(tcp.get("TCPForward") or "")
                shares[port] = "public" if ours and port in funnel else "other"
            for key, web in (part.get("Web") or {}).items():
                port = int(key.rsplit(":", 1)[1])
                paths = {path: _is_us(h.get("Proxy") or "") for path, h in (web.get("Handlers") or {}).items()}
                https = ((part.get("TCP") or {}).get(str(port)) or {}).get("HTTPS")
                if any(paths.values()) and port in funnel:
                    shares[port] = "public"
                elif paths.get("/") and https:
                    shares[port] = "ours"
    except (AttributeError, IndexError, TypeError, ValueError):
        return None, "unexpected output from tailscale"
    return shares, ""


def phone_link():
    """https address of this PineComm on the tailnet, or ""."""
    status, _ = _tailscale_json("status")
    shares, _ = tailscale_shares()
    ports = sorted(p for p, kind in (shares or {}).items() if kind == "ours")
    try:
        name = status["Self"]["DNSName"].rstrip(".")
    except (AttributeError, KeyError, TypeError):
        name = ""
    if not (name and ports):
        return ""
    return "https://%s%s" % (name, "" if ports[0] == 443 else ":%d" % ports[0])


def _check_tailscale(quick):
    if not shutil.which("tailscale"):
        return "fail", "Tailscale isn't installed, so your phone can't reach PineComm", "https://tailscale.com/download"
    status, err = _tailscale_json("status")
    if status is None:
        return "warn", "can't read Tailscale's status (%s)" % err, "tailscale status"
    if status.get("BackendState") != "Running":
        return "fail", "Tailscale isn't connected (%s)" % status.get("BackendState"), "sudo tailscale up"
    shares, err = tailscale_shares()
    if shares is None:
        return "warn", "can't read what Tailscale is sharing (%s)" % err, "sudo tailscale set --operator=$USER, then run doctor again"
    public = [p for p, kind in shares.items() if kind == "public"]
    if public:
        return "fail", "PINECOMM IS ON THE PUBLIC INTERNET: Tailscale Funnel is on for port %d. PineComm must never be public" % public[0], "tailscale funnel --https=%d off" % public[0]
    if "ours" not in shares.values():
        return "fail", "PineComm isn't shared with your Tailscale devices", "tailscale serve --bg --https=8447 http://127.0.0.1:%d" % BIND_PORT
    return "ok", "shared with your Tailscale devices only", ""


def _check_recall(quick):
    url = urllib.parse.urlsplit(RECALL_URL)
    try:
        port = url.port or (443 if url.scheme == "https" else 80)
        with socket.create_connection((url.hostname, port), timeout=3):
            return "ok", "long-term memory search is reachable", ""
    except (OSError, ValueError, TypeError):
        return "warn", "long-term memory search (Hindsight) isn't running. It's optional: deep memory works without it", ""


def _check_local(quick):
    models, message = local_models()
    if models:
        return "ok", message, ""
    return "skip", message + ". It's optional: the page hides its Hermie/Local button without one", ""


CHECKS = (
    ("python", _check_python), ("packages", _check_packages), ("ffmpeg", _check_ffmpeg),
    ("config", _check_config), ("assistant", _check_assistant), ("whisper", _check_whisper),
    ("token", _check_token), ("pin", _check_pin), ("running", _check_running), ("service", _check_service),
    ("linger", _check_linger), ("tailscale", _check_tailscale), ("recall", _check_recall),
    ("local", _check_local),
)


def doctor(args):
    """Run every check. Exit code 1 if any failed. PINECOMM_DOCTOR_SKIP=id,id leaves some out."""
    unknown = set(args) - {"--json", "--quick"}
    if unknown:
        print("doctor takes --json and --quick, not %s" % " ".join(sorted(unknown)), file=sys.stderr)
        return 2
    as_json, quick = "--json" in args, "--quick" in args
    skip = {s.strip() for s in os.environ.get("PINECOMM_DOCTOR_SKIP", "").split(",")}
    results = []
    if not as_json:
        print("PineComm %s in %s\n" % (VERSION, APP_DIR))
    for check_id, check in CHECKS:
        if check_id in skip:
            status, message, fix = "skip", "%s not checked" % check_id, ""
        else:
            try:
                status, message, fix = check(quick)
            except Exception as e:  # noqa: BLE001 - doctor reports problems, it never becomes one
                status, message, fix = "warn", "%s check didn't work (%s: %s)" % (check_id, type(e).__name__, e), ""
        results.append({"id": check_id, "status": status, "message": message, "fix": fix})
        if not as_json:
            print("%-5s %s" % ("FAIL" if status == "fail" else status, message), flush=True)
            if fix:
                print("      fix: %s" % fix, flush=True)
    failed = sum(r["status"] == "fail" for r in results)
    if as_json:
        print(json.dumps(results, indent=1))
        return 1 if failed else 0
    link = "" if skip & {"tailscale", "link"} else phone_link()
    print("\n%s" % ("%d thing%s to fix." % (failed, "" if failed == 1 else "s") if failed else "Nothing is broken."))
    if link:
        print("On your phone: %s\nSiri guide:    %s/guide" % (link, link))
    return 1 if failed else 0


# --- updates from the page (v2.30): GET /update says whether a newer version is out, POST /update
# gets it by running `install.sh --update` as its own systemd job, since that restarts this service
# and would otherwise be killed with it. install.sh goes back to the old version if the new one fails. ---
UPDATE_AUTO = os.environ.get("PINECOMM_UPDATE_CHECK", "1") != "0"
UPDATE_LOG = os.path.join(APP_DIR, "update.log")
UPDATE_UNIT = SERVICE + "-update"
UPDATE_EVERY_S = 6 * 3600
UPDATE_RETRY_S = 600   # after a check that failed (offline)
UPDATE_FORCE_S = 15    # the refresh button can't ask more often than this
_update_lock = threading.Lock()
_update_found = {"latest": "", "notes": [], "blocked": ""}  # latest "" = nothing newer
_update_next = 0.0     # time.monotonic() of the next automatic check
_update_checked = -1e9


def _git(*args, timeout=10):
    """git's output, or None if it failed. Never asks for a password."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    env.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes -oConnectTimeout=10")
    try:
        p = subprocess.run(["git", "-C", APP_DIR, *args], capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def _look_for_update():
    """What /update offers, or None if the check itself failed."""
    nothing = {"latest": "", "notes": [], "blocked": ""}
    top = _git("rev-parse", "--show-toplevel")
    if not top or os.path.realpath(top) != os.path.realpath(APP_DIR) or not _git("rev-parse", "@{upstream}"):
        return nothing  # not a clone that follows a remote branch
    if _git("fetch", "--quiet", timeout=25) is None:
        return None
    titles = _git("log", "--format=%s", "HEAD..@{upstream}")
    if titles is None:
        return None
    if not titles:
        return nothing
    page = _git("show", "@{upstream}:index.html") or ""
    blocked = ""
    if _git("status", "--porcelain", "--untracked-files=no") != "" or _git("rev-list", "@{upstream}..HEAD") != "":
        blocked = "PineComm's files were changed on that computer, so update it there."
    elif not (service_info() or {}).get("here") or not shutil.which("systemd-run"):
        blocked = "PineComm isn't running as a background service. On that computer, run: ./install.sh --update"
    return {"latest": page_version(page) or "a newer version",
            "notes": [t[9:] if t.startswith("PineComm ") else t for t in titles.splitlines()[:8]],
            "blocked": blocked}


def _update_running():
    if _busy_snapshot().get("phase") == "updating":  # just asked for; systemd may not list it yet
        return True
    code, out, _ = _run("systemctl", "--user", "show", UPDATE_UNIT, "-p", "ActiveState", "--value")
    return code == 0 and out.strip() in ("active", "activating", "deactivating")


def _update_error():
    """Why the last update failed, or "". install.sh ends with its message as the last paragraph."""
    try:
        with open(UPDATE_LOG, encoding="utf-8", errors="replace") as f:
            last = f.read().strip().split("\n\n")[-1]
    except OSError:
        return ""
    return "" if last.startswith(("Updated PineComm", "PineComm is up to date")) else last[:400]


def update_status(force=False):
    global _update_found, _update_next, _update_checked
    running = _update_running()
    if not running:
        with _update_lock:  # a second page waits for the first one's check and shares it
            now = time.monotonic()
            if now - _update_checked > UPDATE_FORCE_S if force else UPDATE_AUTO and now >= _update_next:
                found = _look_for_update()
                _update_checked = time.monotonic()
                _update_next = _update_checked + (UPDATE_RETRY_S if found is None else UPDATE_EVERY_S)
                _update_found = found or _update_found
    return {"current": VERSION, "running": running, "error": "" if running else _update_error(), **_update_found}


def start_update(slot):
    """Run the update, holding the turn slot so no answer is cut off by the restart. Normally the
    restart ends this process first; still being here afterwards means it failed or had nothing to do."""
    try:
        code, _, err = 1, "", ""
        p = subprocess.run(
            ["systemd-run", "--user", "--wait", "--collect", "--quiet", "--unit=" + UPDATE_UNIT,
             "--working-directory=" + APP_DIR, "--setenv=GIT_TERMINAL_PROMPT=0",
             "--setenv=GIT_SSH_COMMAND=ssh -oBatchMode=yes -oConnectTimeout=10",
             "bash", "-c", 'exec "$0" --update >"$1" 2>&1 </dev/null',
             os.path.join(APP_DIR, "install.sh"), UPDATE_LOG],
            capture_output=True, text=True)
        code, err = p.returncode, p.stderr.strip()
        if code and err:  # never started
            with open(UPDATE_LOG, "w") as f:
                f.write("The update didn't start: %s\n" % err)
        print("update finished without a restart (exit %d)" % code, flush=True)
    except Exception as e:  # noqa: BLE001
        print("update not started: %s" % e, flush=True)
    finally:
        _release_slot(slot)


def _log_assistant():
    code, message = check_assistant()
    print("assistant check: %s: %s" % ("OK" if code == "ok" else "PROBLEM", message), flush=True)


def _warm_whisper():
    try:
        get_model()
    except Exception as e:  # noqa: BLE001 - the first voice message tries again
        print("speech model not loaded: %s" % e, flush=True)


def _lock_page():
    """lock.html with the version and index.html's own fonts, so they're stored once."""
    fonts = "\n".join(line for line in HTML_TEMPLATE.splitlines() if line.lstrip().startswith("@font-face"))
    with open(LOCK_HTML_FILE) as f:
        return f.read().replace("__FONTS__", fonts).replace("__VERSION__", VERSION).encode()


def serve():
    global TOKEN, PAGE, LOCK_PAGE
    try:
        server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), Handler)
    except (OSError, OverflowError) as e:
        if getattr(e, "errno", None) == errno.EADDRINUSE:
            print("Port %d is already in use. Is PineComm already running? (systemctl --user status pinecomm) "
                  "Or set PINECOMM_PORT in config.env." % BIND_PORT, file=sys.stderr, flush=True)
        else:
            print("Can't listen on port %d (%s). Set another PINECOMM_PORT in config.env." % (BIND_PORT, e),
                  file=sys.stderr, flush=True)
        sys.exit(2)
    _prune_media()
    TOKEN = load_token()
    voices = json.dumps([dict(zip(("key", "name", "about"), v)) for v in VOICES])
    PAGE = HTML_TEMPLATE.replace("__TOKEN__", TOKEN).replace("__VOICES__", voices).encode()
    LOCK_PAGE = _lock_page()
    print("PineComm %s listening on %s:%d (tailnet-only via tailscale serve), assistant %s, model %s, %s" % (
        VERSION, BIND_HOST, BIND_PORT, API_BASE, API_MODEL, "key set" if API_KEY else "no key"), flush=True)
    # Neither may hold up the page: the assistant can start after PineComm does.
    threading.Thread(target=_log_assistant, daemon=True).start()
    if WHISPER_WARM:
        threading.Thread(target=_warm_whisper, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def set_pin(args):
    if args == ["--stdin"]:  # for install.sh, which has asked already
        pin = sys.stdin.readline().strip()
        if not re.fullmatch(r"[0-9]{4,8}", pin):
            return 1
        _save_pin(pin)
        return 0
    try:
        pin = getpass.getpass("New PIN, 4 to 8 digits (nothing shows as you type): ").strip()
        if not re.fullmatch(r"[0-9]{4,8}", pin):
            print("A PIN is 4 to 8 digits. Nothing changed.", file=sys.stderr)
            return 1
        if getpass.getpass("The same PIN again: ").strip() != pin:
            print("Those two don't match. Nothing changed.", file=sys.stderr)
            return 1
    except (EOFError, KeyboardInterrupt):
        print("\nNothing changed.", file=sys.stderr)
        return 1
    _save_pin(pin)
    print("PIN set. Each device is asked for it once, the next time it opens the page. The Siri Shortcut isn't affected.\n"
          "Devices that opened the page before now may still have its token. To shut those out too: server.py new-token")
    return 0


def clear_pin(args):
    had = os.path.exists(PIN_FILE)
    _remove_pin()
    print("PIN removed. The page opens without one." if had else "There was no PIN.")
    return 0


def new_token(args):
    tmp = "%s.%s.part" % (TOKEN_FILE, secrets.token_hex(4))
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(secrets.token_hex(16))
    os.replace(tmp, TOKEN_FILE)
    print("New token saved. To finish:\n"
          "  1. Restart PineComm: systemctl --user restart %s\n"
          "  2. Reload the page on each device.\n"
          "  3. Copy the links in your Siri Shortcut again from the /guide page. The old ones stop working." % SERVICE)
    return 0


def make_pair_code():
    code = "".join(secrets.choice(PAIR_LETTERS) for _ in range(8))
    with _hub_lock:
        _write_private(PAIR_CODE_FILE, {"hash": _sha256(code), "expires": time.time() + PAIR_CODE_S, "tries": 0})
    return code[:4] + "-" + code[4:]


def pair(args):
    shown, link = make_pair_code(), phone_link()
    print("Pairing code: %s   (works once, for 10 minutes)" % shown)
    if link:
        print("\nOn the computer whose page you use, in its PineComm folder, run:\n"
              "  .venv/bin/python server.py add-box %s %s" % (link, shown))
    else:
        print("\nThis computer isn't shared on your tailnet yet, so the other one can't reach it. Run ./install.sh first.")
    return 0 if link else 1


def unpair(args):
    keys = _load_hub_keys()
    if not keys:
        print("No other PineComm can use this one.")
        return 0
    if not args:
        print("These can use this PineComm:")
        for n, k in enumerate(keys, 1):
            print("  %d  %s, since %s" % (n, k.get("label", "?"), k.get("added", "?")))
        print("To remove one: server.py unpair NUMBER")
        return 0
    if not (args[0].isdecimal() and 1 <= int(args[0]) <= len(keys)):
        print("Pick a number from the list: server.py unpair", file=sys.stderr)
        return 2
    gone = keys[int(args[0]) - 1]
    _forget_hub_key(gone["hash"])
    print("%s can't use this PineComm any more." % gone.get("label", "It"))
    return 0


# --- hub (v2.32): the other PineComms this one can use. Everything about a conversation stays on its own computer. ---
MEMBERS_FILE = os.path.join(APP_DIR, "members.json")  # {"2": {"name", "box", "base", "ip", "key", "added"}}; 1 is this one


def _load_members():
    try:
        with open(MEMBERS_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


class _BoxConnection(http.client.HTTPSConnection):
    """HTTPS to a tailnet IP, with the certificate checked against the ts.net name. Many Linux
    computers can't look up ts.net names, and none needs to: `tailscale status` has the IP."""

    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


BOX_ERRORS = (OSError, http.client.HTTPException)  # what talking to another PineComm can raise


def _open_box(member, wait=5, connect=5):
    """A connection to another PineComm. wait: seconds of silence allowed once connected."""
    url = urllib.parse.urlsplit(member["base"])
    if url.scheme == "https":
        conn = _BoxConnection(url.hostname, url.port or 443, member["ip"], connect)
    else:  # find_box only allows this for 127.0.0.1
        conn = http.client.HTTPConnection(url.hostname, url.port or 80, timeout=connect)
    conn.connect()
    conn.sock.settimeout(wait)
    return conn


def _box_raw(member, method, path, body=None, wait=5, connect=5):
    """(status, body) from another PineComm, for short calls."""
    conn = _open_box(member, wait, connect)
    try:
        conn.request(method, path, body, {"X-Pinecomm-Hub": member["key"]} if member.get("key") else {})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _box_request(member, method, path, body=None, timeout=5, connect=5):
    """(status, parsed answer) from another PineComm. Raises one of BOX_ERRORS if it can't be reached."""
    status, raw = _box_raw(member, method, path, json.dumps(body or {}) if method == "POST" else None, timeout, connect)
    try:
        answer = json.loads(raw)
    except ValueError:
        answer = None
    return status, answer if isinstance(answer, dict) else {}


# --- channels (v2.33): the page reaches a member at /ch/<id>/..., and GET /channels says how they all are ---
CHANNELS_FRESH_S = 3
CHANNEL_WAIT_S = 2.5
_channels_lock = threading.Lock()
_channels_seen = {"at": -1e9, "members": None, "states": {}}
_sending = {}   # channel id -> {"id", "started", "stopped", "sent"}, from when a message came in until the member has it
_sending_lock = threading.Lock()


def _members_or_none():
    """For the running server: a damaged members.json means no other channels, not an error on every request."""
    try:
        return _load_members()
    except (OSError, ValueError) as e:
        print("members.json can't be read: %s" % e, flush=True)
        return {}


def _start_sending(cid, turn_id=""):
    """Take the channel until the member has the message. False if another message is on its way."""
    with _sending_lock:
        if cid in _sending:
            return False
        _sending[cid] = {"id": turn_id, "started": time.time(), "stopped": False, "sent": False}
        return True


def _handoff(cid):
    """About to give the message to the member. False if it was stopped first."""
    with _sending_lock:
        _sending[cid]["sent"] = True
        return not _sending[cid]["stopped"]


def _stop_before_handoff(cid, turn_id):
    """Stop a message that hasn't left yet. False if there is none, or the member has it by now."""
    with _sending_lock:
        s = _sending.get(cid)
        if s is None or s["sent"] or (turn_id and turn_id != s["id"]):
            return False
        s["stopped"] = True
        return True


def _stop_sending(cid):
    with _sending_lock:
        _sending.pop(cid, None)
    _channels_seen["at"] = -1e9  # that list was made before the member got the message


def _with_sending(cid, status):
    """A member's /status, busy too while a message for it is still being transcribed here."""
    sending = _sending.get(cid)
    if sending is None or status.get("busy"):
        return status
    started = sending["started"]
    return {**status, "busy": True, "id": sending["id"], "started": started, "elapsed": round(time.time() - started, 1), "phase": "decoding"}


def _member_state(member):
    try:
        code, status = _box_request(member, "GET", "/status", timeout=CHANNEL_WAIT_S, connect=CHANNEL_WAIT_S)
    except BOX_ERRORS:
        return None
    return status if code == 200 else None


def list_channels():
    """Every channel and how it is doing. Channel 1 is this computer."""
    members = _members_or_none()
    with _channels_lock:  # pages asking at the same time share one round of calls
        seen = _channels_seen
        if seen["members"] != members or time.monotonic() - seen["at"] > CHANNELS_FRESH_S:
            states = {}
            if members:
                with ThreadPoolExecutor(min(16, len(members))) as pool:
                    states = dict(zip(members, pool.map(_member_state, members.values())))
            seen.update(at=time.monotonic(), members=members, states=states)
        states = seen["states"]

    def item(cid, name, box, base, status):
        status = _with_sending(cid, status) if status else {}
        return {"id": cid, "name": name, "box": box, "local": cid == "1", "online": bool(status),
                # The page keeps each log under this, so a new box that gets an old number starts clean.
                "uid": _sha256(base)[:8] if base else "",
                "busy": bool(status.get("busy")), "phase": status.get("phase", ""),
                "asking": status.get("asking") or "", "memory": status.get("memory") or ""}
    return [item("1", CHANNEL_NAME, BOX_NAME, "", {**_busy_snapshot(), "memory": memory_mode, "asking": _question_open()})] + [
        item(cid, m["name"], m["box"], m["base"], states.get(cid)) for cid, m in sorted(members.items(), key=lambda x: int(x[0]))]


class _BodyReader:
    """The rest of a request's body as a file, for passing an upload on without holding it in memory."""

    def __init__(self, f, length):
        self.f, self.left = f, length

    def read(self, n=65536):
        chunk = self.f.read(min(n, self.left)) if self.left else b""
        if self.left and not chunk:
            raise ConnectionAbortedError("the phone stopped uploading")
        self.left -= len(chunk)
        return chunk


def find_box(address):
    """({"base", "ip"}, "") for an address like https://name.tailnet.ts.net:8447, name or name:8447,
    or (None, why not). Only computers on this tailnet."""
    try:
        url = urllib.parse.urlsplit(address if "://" in address else "https://" + address)
        host, port = (url.hostname or "").rstrip("."), url.port
    except ValueError:
        return None, "%s isn't an address" % address
    if url.scheme == "http" and host == "127.0.0.1":
        return {"base": "http://127.0.0.1:%d" % (port or 80), "ip": host}, ""
    if url.scheme != "https" or not host:
        return None, "the address has to start with https://"
    port = port or (443 if "://" in address else 8447)
    status, err = _tailscale_json("status")
    if status is None:
        return None, err
    for peer in (status.get("Peer") or {}).values():
        name = (peer.get("DNSName") or "").rstrip(".").lower()
        if name and host in (name, name.split(".")[0]) and peer.get("TailscaleIPs"):
            return {"base": "https://%s:%d" % (name, port), "ip": peer["TailscaleIPs"][0]}, ""
    return None, "there's no other computer called %s on your tailnet" % host


def _drop_key(member):
    """Tell a box to forget our key. True if it did."""
    try:
        return _box_request(member, "POST", "/hub/unpair")[0] == 200
    except BOX_ERRORS:
        return False


_members_lock = threading.Lock()


def _keep_member(box, member):
    members = _load_members()
    old = next((i for i, m in members.items() if m["base"] == box["base"]), None)
    if old:  # paired again: same channel, new key
        _drop_key(members[old])
    new_id = old or str(next(n for n in range(2, 1000) if str(n) not in members))
    _write_private(MEMBERS_FILE, {**members, new_id: member})
    return new_id


def add_member(address, code, name=""):
    """Trade a pairing code for a key and remember the box. (id, member, "") or (None, None, why not)."""
    box, err = find_box(address)
    if box is None:
        return None, None, err
    try:
        status, got = _box_request(box, "POST", "/hub/pair", {"code": code, "hub": BOX_NAME}, timeout=15)
    except BOX_ERRORS as e:
        return None, None, "can't reach PineComm at %s (%s)" % (box["base"], e)
    if status == 404:
        return None, None, "the PineComm there is too old to be paired. Update it first"
    if status != 200 or not got.get("key"):
        return None, None, got.get("error") or "PineComm there answered with error %d" % status
    member = {"name": _clean_name(name or got.get("name"), "Hermie"), "box": _clean_name(got.get("box"), "?"),
              **box, "key": got["key"], "added": time.strftime("%Y-%m-%d %H:%M")}
    try:
        with _members_lock:
            new_id = _keep_member(box, member)
    except (OSError, ValueError) as e:
        _drop_key(member)
        return None, None, "can't save members.json (%s)" % e
    return new_id, member, ""


def add_box(args):
    if len(args) < 2:
        print("Usage: server.py add-box ADDRESS CODE [NAME]\nRun `server.py pair` on the other computer to get the first two.",
              file=sys.stderr)
        return 2
    new_id, member, err = add_member(args[0], args[1], " ".join(args[2:]))
    if err:
        print("Not paired: %s." % err.rstrip("."), file=sys.stderr)
        return 1
    print("Paired. Channel %s is %s on %s." % (new_id, member["name"], member["box"]))
    return 0


def boxes(args):
    members = _load_members()
    print("1  %s on %s: this computer, %s" % (CHANNEL_NAME, BOX_NAME, VERSION))
    down = 0
    for i, m in sorted(members.items(), key=lambda x: int(x[0])):
        try:
            code, who = _box_request(m, "GET", "/hub/whoami")
            state = {200: "online, %s" % who.get("version"),
                     403: "refused our key. Pair it again"}.get(code, "answered with error %d" % code)
        except BOX_ERRORS as e:
            code, state = 0, "offline (%s)" % e
        down += code != 200
        print("%s  %s on %s: %s" % (i, m["name"], m["box"], state))
    if not members:
        print("No other computers. Run `server.py pair` on one to add it.")
    return 1 if down else 0


def remove_member(cid):
    """(member, did it forget our key) or (None, False) if there's no such channel."""
    with _members_lock:
        members = _load_members()
        member = members.pop(cid, None)
        if member is None:
            return None, False
        _write_private(MEMBERS_FILE, members)
    return member, _drop_key(member)


def remove_box(args):
    member, told = remove_member(args[0]) if len(args) == 1 else (None, False)
    if member is None:
        print("Usage: server.py remove-box NUMBER, with a number from `server.py boxes` (not 1)", file=sys.stderr)
        return 2
    print("Removed %s on %s." % (member["name"], member["box"]))
    if not told:
        print("It couldn't be reached, so it still accepts the old key. On that computer, run: server.py unpair")
    return 0


# server.py <name> [args]: each returns an exit code
COMMANDS = {"doctor": doctor, "set-pin": set_pin, "clear-pin": clear_pin, "new-token": new_token,
            "pair": pair, "unpair": unpair, "add-box": add_box, "boxes": boxes, "remove-box": remove_box}


def main(argv):
    if not argv:
        return serve()
    if argv[0] in COMMANDS:
        return COMMANDS[argv[0]](argv[1:])
    wants_help = argv[0] in ("-h", "--help", "help")
    print("Usage: server.py                             start PineComm\n"
          "       server.py doctor [--json] [--quick]   check the setup and say how to fix it\n"
          "       server.py set-pin                     ask for a PIN before showing the page (once per device)\n"
          "       server.py clear-pin                   stop asking\n"
          "       server.py new-token                   replace the access token\n"
          "\n"
          "Several computers:\n"
          "       server.py pair                        let another PineComm use this one: shows a one-time code\n"
          "       server.py unpair [NUMBER]             list who can use this one, or remove one\n"
          "       server.py add-box ADDRESS CODE [NAME] use another PineComm from this one\n"
          "       server.py boxes                       list them and check they answer\n"
          "       server.py remove-box NUMBER           stop using one",
          file=sys.stdout if wants_help else sys.stderr)
    return 0 if wants_help else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
