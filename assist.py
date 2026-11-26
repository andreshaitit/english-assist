#!/usr/bin/env python3
"""Live English subtitles + auto reply-suggestion for voice calls and meetings.

Captures what others say (system audio monitor: Google Meet, Zoom, Discord, etc.)
and transcribes it live. Also watches your own mic just to know when you're talking,
so it doesn't suggest a reply while you're already mid-sentence. When the other side goes
quiet and you don't pick up within SUGGEST_AFTER_SILENCE_MS, it asks a local
Ollama model for natural English lines you could say, using PROFILE_PATH
as personal context.
"""
import asyncio
import collections
import ctypes
import glob
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.request

import numpy as np
import websockets
from faster_whisper import WhisperModel
from vosk import KaldiRecognizer, Model, SetLogLevel


def preload_cuda_libs():
    """Preload NVIDIA CUDA/cuDNN dynamic libraries from virtualenv if present."""
    site_packages = [p for p in sys.path if "site-packages" in p]
    for sp in site_packages:
        nvidia_dir = os.path.join(sp, "nvidia")
        if os.path.isdir(nvidia_dir):
            for so in sorted(glob.glob(f"{nvidia_dir}/*/lib/*.so*")):
                try:
                    ctypes.CDLL(so, mode=ctypes.RTLD_GLOBAL)
                except Exception:
                    pass


preload_cuda_libs()

WS_HOST = ["127.0.0.1", "::1"]
WS_PORT = 8765


def ensure_hyperx_profile():
    """Ensure HyperX Quadcast uses analog duplex (analog-stereo mic, not digital S/PDIF)."""
    try:
        cards = subprocess.check_output(["pactl", "list", "cards", "short"], text=True)
        for line in cards.splitlines():
            if "HyperX_Quadcast" in line:
                card_name = line.split()[1]
                subprocess.run(
                    ["pactl", "set-card-profile", card_name, "output:analog-stereo+input:analog-stereo"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                break
    except Exception:
        pass


ensure_hyperx_profile()


def resolve_device(pattern: str, fallback: str, exclude_monitor: bool = False) -> str:
    """Finds exact PulseAudio/PipeWire source name matching pattern."""
    try:
        res = subprocess.check_output(["pactl", "list", "sources", "short"], text=True)
        for line in res.strip().splitlines():
            parts = line.split()
            if len(parts) >= 2:
                name = parts[1]
                if exclude_monitor and name.endswith(".monitor"):
                    continue
                if pattern in name:
                    return name
    except Exception:
        pass
    return fallback


def resolve_sink_monitor(fallback: str = "jamesdsp_sink.monitor") -> str:
    """Finds the active system audio monitor to capture Chrome/Meet/calls."""
    try:
        default_sink = subprocess.check_output(["pactl", "get-default-sink"], text=True).strip()
        if default_sink:
            return f"{default_sink}.monitor"
    except Exception as exc:
        print(f"[audio] Could not get default sink: {exc}", file=sys.stderr)

    try:
        res = subprocess.check_output(["pactl", "list", "sinks", "short"], text=True)
        lines = [line.split()[1] for line in res.strip().splitlines() if len(line.split()) >= 2]
        hw_sinks = [s for s in lines if "jamesdsp" not in s and "null" not in s]
        if hw_sinks:
            return f"{hw_sinks[0]}.monitor"
        if lines:
            return f"{lines[0]}.monitor"
    except Exception:
        pass
    return fallback


def resolve_source_mic(
    pattern: str = "HyperX_Quadcast",
    fallback: str = "alsa_input.usb-Kingston_HyperX_Quadcast_4110-00.analog-stereo",
) -> str:
    """Finds the active mic device (system default source or HyperX Quadcast)."""
    try:
        default_src = subprocess.check_output(["pactl", "get-default-source"], text=True).strip()
        if default_src and not default_src.endswith(".monitor"):
            return default_src
    except Exception:
        pass
    return resolve_device(pattern, fallback, exclude_monitor=True)


MONITOR_DEVICE = resolve_sink_monitor()
MIC_DEVICE = resolve_source_mic()

SAMPLE_RATE = 16000
FRAME_MS = 30
FRAME_BYTES = int(SAMPLE_RATE * FRAME_MS / 1000) * 2  # 16-bit mono PCM

# Tuned for HyperX Quadcast (ambient noise is < 1 RMS, 120 triggers on soft consonants)
RMS_THRESHOLD = 120
PRE_ROLL_FRAMES = 14  # ~420ms pre-roll to preserve start of speech
END_OF_UTTERANCE_MS = 500  # silence needed to mark "they stopped talking"
SUGGEST_AFTER_SILENCE_MS = 1200  # natural pause before suggesting a reply

OLLAMA_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen3:8b"
OLLAMA_NUM_CTX = 1024
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROFILE_PATH = os.path.join(BASE_DIR, "profile.txt")
VOSK_MODEL_PATH = os.path.join(BASE_DIR, "models/vosk-model-en-us-0.22")
WHISPER_MODEL_SIZE = "small.en"  # faster English-specific model
MIN_UTTERANCE_BYTES = int(SAMPLE_RATE * 2 * 0.25)  # skip blips shorter than 250ms

SetLogLevel(-1)  # silence Vosk's own logging

transcript_log = collections.deque(maxlen=10)
log_lock = threading.Lock()

session_context: list[str] = []
session_context_lock = threading.Lock()

ws_clients = set()
outgoing = queue.Queue()
whisper_queue = queue.Queue()


def emit(event: dict) -> None:
    outgoing.put(event)


def get_session_context_str() -> str:
    with session_context_lock:
        if not session_context:
            return "(No additional live notes provided)"
        return "\n".join(f"- {c}" for c in session_context)


def broadcast_context():
    with session_context_lock:
        items = list(session_context)
    emit({"type": "context_update", "items": items})


async def ws_handler(websocket):
    ws_clients.add(websocket)
    # Send current live context immediately upon connection
    with session_context_lock:
        current_ctx = list(session_context)
    try:
        await websocket.send(json.dumps({"type": "context_update", "items": current_ctx}))
    except Exception:
        pass

    try:
        async for message in websocket:
            try:
                data = json.loads(message)
                msg_type = data.get("type")
                if msg_type == "custom_intent":
                    query = data.get("text", "").strip()
                    if query:
                        threading.Thread(
                            target=handle_custom_intent, args=(query,), daemon=True
                        ).start()
                elif msg_type == "tts_status":
                    active = bool(data.get("active"))
                    with state.lock:
                        state.tts_active = active
                        if not active:
                            state.tts_suppress_until = time.time() + 0.45
                elif msg_type == "add_context":
                    text = data.get("text", "").strip()
                    if text:
                        with session_context_lock:
                            if text not in session_context:
                                session_context.append(text)
                        broadcast_context()
                elif msg_type == "remove_context":
                    idx = data.get("index")
                    with session_context_lock:
                        if isinstance(idx, int) and 0 <= idx < len(session_context):
                            session_context.pop(idx)
                    broadcast_context()
                elif msg_type == "clear_context":
                    with session_context_lock:
                        session_context.clear()
                    broadcast_context()
            except Exception as exc:
                print(f"[ws incoming error] {exc}", file=sys.stderr)
    finally:
        ws_clients.discard(websocket)


async def broadcaster():
    loop = asyncio.get_event_loop()
    while True:
        event = await loop.run_in_executor(None, outgoing.get)
        if ws_clients:
            websockets.broadcast(ws_clients, json.dumps(event))


async def ws_main():
    async with websockets.serve(ws_handler, WS_HOST, WS_PORT):
        print(f"WebSocket server on ws://{WS_HOST}:{WS_PORT}")
        await broadcaster()


def run_ws_server():
    asyncio.run(ws_main())


def rms(frame_bytes: bytes) -> float:
    arr = np.frombuffer(frame_bytes, dtype=np.int16).astype(np.float32)
    if arr.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(arr**2)))


def audio_frames(device: str):
    proc = subprocess.Popen(
        [
            "parec",
            f"--device={device}",
            f"--rate={SAMPLE_RATE}",
            "--channels=1",
            "--format=s16le",
            "--latency-msec=20",
            "--raw",
        ],
        stdout=subprocess.PIPE,
        bufsize=FRAME_BYTES * 4,
    )
    try:
        while True:
            data = proc.stdout.read(FRAME_BYTES)
            if not data:
                break
            yield data
    finally:
        proc.terminate()


class SharedState:
    def __init__(self):
        self.lock = threading.Lock()
        self.other_silent_since = None  # None until the other side speaks and goes quiet
        self.user_last_speech = 0.0
        self.suggestion_fired = False
        self.tts_active = False
        self.tts_suppress_until = 0.0
        self.custom_intent_active_until = 0.0


state = SharedState()


def load_profile() -> str:
    try:
        with open(PROFILE_PATH, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return "(no profile written yet)"


def parse_ollama_response(raw: str) -> list[str]:
    """Robust parser that handles clean JSON arrays, object maps, or truncated stream responses."""
    raw = raw.strip()
    if "{" in raw and not raw.endswith("}"):
        try:
            patched = raw + "}"
            parsed = json.loads(patched)
            if isinstance(parsed, dict):
                for val in parsed.values():
                    if isinstance(val, list):
                        return [str(o).strip().strip('"') for o in val if str(o).strip()][:3]
        except Exception:
            pass
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            for val in parsed.values():
                if isinstance(val, list):
                    parsed = val
                    break
            else:
                parsed = list(parsed.values())
        options = [str(o).strip().strip('"') for o in parsed if str(o).strip()]
        if options:
            return options[:3]
    except Exception:
        pass

    # Regex extraction of JSON strings if truncated
    strings = re.findall(r'"([^"\\]*(?:\\.[^"\\]*)*)"', raw)
    filtered = [
        s.strip()
        for s in strings
        if s.lower()
        not in ("replies", "options", "suggestions", "response", "translation", "phrases")
        and len(s) > 3
    ]
    if filtered:
        return filtered[:3]

    lines = [l.strip(" -0123456789.\"") for l in raw.splitlines() if l.strip()]
    return lines[:3] or ([raw] if raw else [])


def ask_ollama_suggestions() -> list[str]:
    profile = load_profile()
    live_context = get_session_context_str()
    with log_lock:
        convo = "\n".join(list(transcript_log)[-5:]) or "(nothing transcribed yet)"
    prompt = f"""You are a live conversation helper for an English voice call or meeting (Meet, Zoom, Discord, etc.).
The user (labeled "You" in the transcript) is an A2/B1 English learner aiming for fluent conversation. He understands \
English, he just paused for a second and hasn't replied yet.

LIVE CALL NOTES & ACTIVE TOPIC CONTEXT (Provided in real-time by user):
{live_context}

About him:
{profile}

Recent conversation:
{convo}

Suggest THREE different short, natural, casual English replies he could say right \
now to keep the conversation flowing naturally, taking into account the active call notes — simple, everyday spoken English matching his level, \
no stiff or overly academic vocabulary. Make the three options meaningfully different from each other.

Output ONLY valid JSON with this exact structure:
{{"options": ["reply 1", "reply 2", "reply 3"]}}"""

    payload = json.dumps(
        {
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "format": "json",
            "keep_alive": "30m",
            "options": {
                "num_predict": 120,
                "temperature": 0.7,
                "num_ctx": OLLAMA_NUM_CTX,
                "stop": ["}\n", "}\r\n", "}\n\n", "\n\n\n"],
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read())

    raw = data.get("response", "").strip()
    return parse_ollama_response(raw)


def handle_custom_intent(query: str) -> None:
    """Translates and adapts the user's custom thought into 3 natural spoken English phrases."""
    with state.lock:
        state.custom_intent_active_until = time.time() + 25.0

    profile = load_profile()
    live_context = get_session_context_str()
    with log_lock:
        convo = "\n".join(list(transcript_log)[-5:]) or "(no speech yet)"

    prompt = f"""You are an English conversation helper for a live voice call.
The user (Andres, Argentine software developer, A2/B1 English) wants to express the following thought in the call, but wrote it in Spanish or rough English:
"{query}"

LIVE CALL NOTES & ACTIVE TOPIC CONTEXT (Provided in real-time by user):
{live_context}

Recent conversation context:
{convo}

About the user:
{profile}

Provide THREE different short, natural, casual spoken English options for how he can say this right now in the call, adapted to the live call context:
- Option 1: The most direct, natural everyday phrasing.
- Option 2: A slightly more casual or friendly phrasing.
- Option 3: A conversational follow-up or question style.

Keep vocabulary simple and conversational (A2/B1 level, natural spoken English, no stiff textbook language).
Output ONLY valid JSON with this exact structure:
{{"options": ["phrase 1", "phrase 2", "phrase 3"]}}"""

    payload = json.dumps(
        {
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "format": "json",
            "keep_alive": "30m",
            "options": {
                "num_predict": 120,
                "temperature": 0.7,
                "num_ctx": OLLAMA_NUM_CTX,
                "stop": ["}\n", "}\r\n", "}\n\n", "\n\n\n", "}"],
            },
        }
    ).encode("utf-8")
    try:
        req = urllib.request.Request(
            OLLAMA_URL, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())

        raw = data.get("response", "").strip()
        options = parse_ollama_response(raw)
        if options:
            opts = options[:3]
            emit(
                {
                    "type": "suggestions",
                    "options": [{"en": o, "es": ""} for o in opts],
                    "query": query,
                }
            )
            with state.lock:
                state.custom_intent_active_until = 0.0
            threading.Thread(
                target=async_translate_suggestions, args=(opts,), daemon=True
            ).start()
        else:
            with state.lock:
                state.custom_intent_active_until = 0.0
            emit(
                {
                    "type": "suggestions_error",
                    "error": "No se pudieron obtener opciones claras. Intenta de nuevo.",
                    "query": query,
                }
            )
    except Exception as exc:
        with state.lock:
            state.custom_intent_active_until = 0.0
        print(f"[custom intent error] {exc}", file=sys.stderr)
        err_msg = str(exc)
        if "Connection refused" in err_msg or "111" in err_msg:
            err_msg = "No se pudo conectar a Ollama. Asegúrate de que el servicio de Ollama esté iniciado."
        elif "timed out" in err_msg.lower():
            err_msg = "timed out"
        emit(
            {
                "type": "suggestions_error",
                "error": f"Error al generar la traducción ({err_msg})",
                "query": query,
            }
        )


def translate_to_spanish(english_phrases: list[str]) -> list[str]:
    """Translates a list of English phrases to natural conversational Spanish via Ollama."""
    if not english_phrases:
        return []
    numbered = "\n".join(f"{i+1}. {phrase}" for i, phrase in enumerate(english_phrases))
    prompt = f"""Translate these English phrases to natural, casual Spanish.
Phrases:
{numbered}

Output ONLY valid JSON with key "translations" containing a list of strings:
{{"translations": ["traducción 1", "traducción 2", "traducción 3"]}}"""

    payload = json.dumps(
        {
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "format": "json",
            "keep_alive": "30m",
            "options": {
                "num_predict": 120,
                "temperature": 0.3,
                "num_ctx": OLLAMA_NUM_CTX,
                "stop": ["}\n", "\n\n\n"],
            },
        }
    ).encode("utf-8")
    try:
        req = urllib.request.Request(
            OLLAMA_URL, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
        raw = data.get("response", "").strip()
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            for v in parsed.values():
                if isinstance(v, list):
                    return [str(x).strip() for x in v]
        elif isinstance(parsed, list):
            return [str(x).strip() for x in parsed]
    except Exception as exc:
        print(f"[translation error] {exc}", file=sys.stderr)
    return []


def async_translate_suggestions(english_options: list[str]) -> None:
    """Translates the English suggestions to Spanish in the background and pushes to clients."""
    try:
        translations = translate_to_spanish(english_options)
        if translations:
            emit(
                {
                    "type": "suggestions_translations",
                    "translations": translations[: len(english_options)],
                    "english_options": english_options,
                }
            )
    except Exception as exc:
        print(f"[async translation error] {exc}", file=sys.stderr)


message_id_counter = 0
message_id_lock = threading.Lock()


def next_message_id() -> int:
    global message_id_counter
    with message_id_lock:
        message_id_counter += 1
        return message_id_counter


def translate_sentence_to_spanish(text: str) -> str:
    """Translates a single English conversational sentence to natural Spanish via Ollama."""
    text = text.strip()
    if not text:
        return ""
    prompt = f"""Translate this English conversational sentence into natural casual Spanish.
English: "{text}"

Output ONLY valid JSON with key "translation":
{{"translation": "..."}}"""

    payload = json.dumps(
        {
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "format": "json",
            "keep_alive": "30m",
            "options": {
                "num_predict": 120,
                "temperature": 0.3,
                "num_ctx": OLLAMA_NUM_CTX,
                "stop": ["}\n", "\n\n\n"],
            },
        }
    ).encode("utf-8")
    try:
        req = urllib.request.Request(
            OLLAMA_URL, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
        raw = data.get("response", "").strip()
        clean = raw
        if clean.startswith("```"):
            clean = re.sub(r"^```(?:json)?\s*", "", clean, flags=re.IGNORECASE)
            clean = re.sub(r"\s*```$", "", clean).strip()
        try:
            parsed = json.loads(clean)
            if isinstance(parsed, dict):
                if "translation" in parsed and isinstance(parsed["translation"], str):
                    return parsed["translation"].strip()
                for val in parsed.values():
                    if isinstance(val, str) and val.strip():
                        return val.strip()
            elif isinstance(parsed, str):
                return parsed.strip()
        except Exception:
            pass

        m = re.search(r'"translation"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', raw)
        if m:
            return m.group(1).replace('\\"', '"').strip()

        line = clean.strip('"{}\n\r ')
        if line and not line.startswith("{"):
            return line
    except Exception as exc:
        print(f"[sentence translation error] {exc}", file=sys.stderr)
    return ""


message_trans_queue = queue.Queue()


def message_translation_worker():
    """Translates incoming messages from 'them' to Spanish asynchronously."""
    while True:
        msg_id, text = message_trans_queue.get()
        try:
            # Yield to custom intent queries so user never waits behind subtitles
            while time.time() < state.custom_intent_active_until:
                time.sleep(0.2)

            translation = translate_sentence_to_spanish(text)
            if translation:
                emit(
                    {
                        "type": "message_translation",
                        "id": msg_id,
                        "translation": translation,
                        "text": text,
                    }
                )
            else:
                emit(
                    {
                        "type": "message_translation",
                        "id": msg_id,
                        "translation": "",
                        "error": True,
                        "text": text,
                    }
                )
        except Exception as exc:
            print(f"[message translation error] {exc}", file=sys.stderr)
            emit(
                {
                    "type": "message_translation",
                    "id": msg_id,
                    "translation": "",
                    "error": True,
                    "text": text,
                }
            )
        finally:
            message_trans_queue.task_done()


def whisper_worker(whisper_model: WhisperModel):
    """Background worker that transcribes on GPU without blocking audio capture."""
    while True:
        speaker, pcm = whisper_queue.get()
        try:
            arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
            segments, _ = whisper_model.transcribe(
                arr, language="en", beam_size=1, vad_filter=False
            )
            text = "".join(s.text for s in segments).strip()
            if text:
                msg_id = next_message_id()
                emit({"type": "final", "id": msg_id, "speaker": speaker, "text": text})
                with log_lock:
                    transcript_log.append(f"{'You' if speaker == 'you' else 'Them'}: {text}")
                if speaker == "them":
                    # Discard stale items if backlog builds up to avoid saturating Ollama
                    while message_trans_queue.qsize() > 2:
                        try:
                            message_trans_queue.get_nowait()
                            message_trans_queue.task_done()
                        except queue.Empty:
                            break
                    message_trans_queue.put((msg_id, text))
        except Exception as exc:
            print(f"[whisper error] {exc}", file=sys.stderr)
        finally:
            whisper_queue.task_done()


def transcribe_worker(device: str, speaker: str, vosk_model: Model):
    """Live speech-to-text for one audio device (either side of the call).

    Vosk streams word-by-word partials while someone's talking (fast, so you
    can read along). Once the utterance ends, the buffered clip is handed off
    to the Whisper GPU worker queue for high accuracy without blocking audio.
    """
    rec = KaldiRecognizer(vosk_model, SAMPLE_RATE)
    rec.SetWords(False)

    pre_roll = collections.deque(maxlen=PRE_ROLL_FRAMES)
    feeding = False
    last_voice_time = time.time()
    last_partial = ""
    pcm_buffer = bytearray()
    frame_count = 0

    print(f"[{speaker}] Audio stream started on device: {device}")

    for frame in audio_frames(device):
        now = time.time()

        # Suppress system audio monitor while the app is speaking pronunciation to user
        if speaker == "them":
            with state.lock:
                suppressed = state.tts_active or (now < state.tts_suppress_until)
            if suppressed:
                if feeding:
                    feeding = False
                    rec.Reset()
                    last_partial = ""
                    pcm_buffer.clear()
                    emit({"type": "vad", "speaker": "them", "active": False})
                    emit({"type": "partial", "speaker": "them", "text": ""})
                pre_roll.clear()
                continue

        level = rms(frame)
        is_voice = level > RMS_THRESHOLD

        if is_voice:
            last_voice_time = now
            if not feeding:
                feeding = True
                emit({"type": "vad", "speaker": speaker, "active": True})
                for buffered in pre_roll:
                    rec.AcceptWaveform(buffered)
                    pcm_buffer.extend(buffered)
                pre_roll.clear()
            if speaker == "them":
                with state.lock:
                    if state.other_silent_since is not None:
                        state.other_silent_since = None
                        state.suggestion_fired = False
            else:  # speaker == "you"
                with state.lock:
                    state.user_last_speech = now
                    state.suggestion_fired = True  # he's handling it himself

        if not feeding:
            pre_roll.append(frame)
            continue

        rec.AcceptWaveform(frame)
        pcm_buffer.extend(frame)

        # Throttle PartialResult every 3 frames (~90ms) to avoid Kaldi CPU lattice saturation
        frame_count += 1
        if frame_count % 3 == 0:
            partial = json.loads(rec.PartialResult()).get("partial", "").strip()
            if partial and partial != last_partial:
                emit({"type": "partial", "speaker": speaker, "text": partial})
                last_partial = partial

        if not is_voice and (now - last_voice_time) * 1000 >= END_OF_UTTERANCE_MS:
            feeding = False
            rec.Reset()
            last_partial = ""
            emit({"type": "vad", "speaker": speaker, "active": False})

            pcm = bytes(pcm_buffer)
            pcm_buffer = bytearray()
            if len(pcm) >= MIN_UTTERANCE_BYTES:
                whisper_queue.put((speaker, pcm))

            if speaker == "them":
                with state.lock:
                    state.other_silent_since = last_voice_time


def trigger_loop():
    while True:
        time.sleep(0.15)
        now = time.time()
        with state.lock:
            silent_since = state.other_silent_since
            fired = state.suggestion_fired
            user_last = state.user_last_speech
            custom_until = state.custom_intent_active_until

        if now < custom_until:
            continue
        if silent_since is None or fired:
            continue
        if now - user_last < SUGGEST_AFTER_SILENCE_MS / 1000:
            continue
        if (now - silent_since) * 1000 < SUGGEST_AFTER_SILENCE_MS:
            continue

        with state.lock:
            state.suggestion_fired = True
        try:
            options = ask_ollama_suggestions()
        except Exception as exc:  # noqa: BLE001
            print(f"[suggestion error] {exc}", file=sys.stderr)
            with state.lock:
                state.suggestion_fired = False
            time.sleep(1.0)
            continue
        if options:
            opts = options[:3]
            emit({"type": "suggestions", "options": [{"en": o, "es": ""} for o in opts]})
            threading.Thread(
                target=async_translate_suggestions, args=(opts,), daemon=True
            ).start()
        else:
            with state.lock:
                state.suggestion_fired = False


def main():
    print("Loading Vosk model...")
    vosk_model = Model(VOSK_MODEL_PATH)

    # Load Whisper with CUDA acceleration on RTX 3070
    try:
        print(f"Loading Whisper ({WHISPER_MODEL_SIZE}) on CUDA (float16)...")
        whisper_model = WhisperModel(WHISPER_MODEL_SIZE, device="cuda", compute_type="float16")
        print("Whisper CUDA acceleration ready!")
    except Exception as exc:
        print(f"CUDA init failed ({exc}), falling back to CPU...", file=sys.stderr)
        whisper_model = WhisperModel(
            WHISPER_MODEL_SIZE, device="cpu", compute_type="int8", cpu_threads=6
        )

    print(f"[audio] Monitor sink (call/others): {MONITOR_DEVICE}")
    print(f"[audio] Mic source (you): {MIC_DEVICE}")

    threading.Thread(target=run_ws_server, daemon=True).start()
    threading.Thread(target=whisper_worker, args=(whisper_model,), daemon=True).start()
    threading.Thread(target=message_translation_worker, daemon=True).start()
    threading.Thread(
        target=transcribe_worker,
        args=(MIC_DEVICE, "you", vosk_model),
        daemon=True,
    ).start()
    threading.Thread(target=trigger_loop, daemon=True).start()

    print("Ready. Listening to live conversation (Meet, Chrome, Discord, calls)... open the frontend in your browser. (Ctrl+C to stop)\n")
    transcribe_worker(MONITOR_DEVICE, "them", vosk_model)  # main thread


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nBye.")
