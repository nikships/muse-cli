"""Push-to-talk dictation: the microphone in, Voyager ASR out.

The web app's protocol was captured from its bundle. The bridge owns the
authenticated HTTPS session, so it fetches the short-lived token, opens the
duplex WebSocket and runs the recorder. The TUI only sends start/stop.
"""
import json
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import suppress

from curl_cffi import CurlWsFlag
from curl_cffi.requests.websockets import WebSocketTimeout

from .gateway import AuthError, connect_websocket

VOYAGER_URL = "wss://shortwave.meta.ai/voyager/v1/asr/duplex"
# The web client's VOYAGER_TARGET_SAMPLE_RATE is 16000; a live test sent two
# seconds of this format and the server reported audioProcessedMs: 2000.
RATE = 16000
CHANNELS = 1
SAMPLE_BYTES = 2
FRAME_MS = 80
FRAME_BYTES = RATE * CHANNELS * SAMPLE_BYTES * FRAME_MS // 1000  # 2560
CAPTURE_TIMEOUT = 15
FINAL_TIMEOUT = 20


class DictationError(RuntimeError):
    pass


def recorder_command():
    """A raw 16 kHz mono s16le recorder, using what the machine already has."""
    if sys.platform == "linux" and shutil.which("arecord"):
        return ["arecord", "-q", "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw"]
    if sys.platform in ("darwin", "linux") and shutil.which("ffmpeg"):
        backend, device = ("avfoundation", "none:default") if sys.platform == "darwin" else ("alsa", "default")
        return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", backend, "-i", device,
                "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]
    return None


def transcript_of(msg):
    """(text, final) from a server message, or None for progress messages."""
    t = msg.get("transcript") if isinstance(msg, dict) else None
    if not isinstance(t, dict):
        return None
    text = t.get("transcript")
    return (text.strip() if isinstance(text, str) else ""), bool(t.get("final"))


def check_server_error(msg, summary):
    error = msg.get("error") if isinstance(msg, dict) else None
    if not isinstance(error, dict):
        return
    message = error.get("message")
    reason = " ".join(message.split())[:200] if isinstance(message, str) else ""
    raise DictationError(f"{summary}: {reason}" if reason else f"{summary}.")


def frame_chunks(buf, final=False):
    """Split PCM into 80 ms frames; return (frames, leftover)."""
    frames = []
    while len(buf) >= FRAME_BYTES:
        frames.append(buf[:FRAME_BYTES])
        buf = buf[FRAME_BYTES:]
    if final and buf:
        # The server steps in 80 ms frames, so pad the last frame to the boundary.
        frames.append(buf.ljust(FRAME_BYTES, b"\x00"))
        buf = b""
    return frames, buf


def hello(token):
    return json.dumps({"mode": "DEFAULT", "authorization": {"accessToken": token},
                       "audioEncoding": "PCM_16KHZ", "model": "prod"})


def open_websocket():
    return connect_websocket(f"{VOYAGER_URL}?sessionId={uuid.uuid4()}", 20)


def start_recorder():
    cmd = recorder_command()
    if not cmd:
        if sys.platform == "darwin":
            raise DictationError("No microphone recorder found. Install ffmpeg with AVFoundation support.")
        if sys.platform == "linux":
            raise DictationError("No microphone recorder found. Install arecord (alsa-utils) or ffmpeg with ALSA support.")
        raise DictationError("Microphone recording is supported on macOS and Linux.")
    try:
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    except OSError as e:
        raise DictationError(f"Could not start the microphone: {e}") from None


def microphone_error(message):
    if sys.platform == "darwin":
        return (f"{message} Check the input device and allow microphone access for your terminal "
                "in System Settings → Privacy & Security → Microphone.")
    return message


class Dictation:
    """One recording with an ASR worker and independently stoppable capture."""

    def __init__(self, recording_id, emit, token_fetch, ws_factory=open_websocket, recorder=start_recorder):
        self.recording_id = recording_id
        self.emit = emit
        self.token_fetch = token_fetch
        self.ws_factory = ws_factory
        self.recorder = recorder
        self.ws = None
        self.proc = None
        self.capture_lock = threading.Lock()
        self.running = False
        self.stop_requested = threading.Event()
        self.cancelled = threading.Event()

    def say(self, state, **data):
        try:
            self.emit("dictation", {"recording_id": self.recording_id, "state": state, **data})
        except Exception:
            pass

    def start(self):
        self.running = True
        threading.Thread(target=self.run, daemon=True).start()

    def connect(self):
        if self.cancelled.is_set():
            return
        token = self.token_fetch()
        if self.cancelled.is_set():
            return
        self.ws = self.ws_factory()
        if self.cancelled.is_set():
            return
        self.ws.send(hello(token), flags=CurlWsFlag.TEXT, timeout=10)
        try:
            raw, _ = self.ws.recv(timeout=15)
        except WebSocketTimeout:
            raise DictationError("The dictation service did not answer. Try again.") from None
        ack = json.loads(raw)
        check_server_error(ack, "The dictation service refused the session")
        if not isinstance(ack, dict) or not ack.get("sessionId"):
            raise DictationError("The dictation service did not start a session.")

    def stop(self):
        self.stop_requested.set()
        self.stop_recorder()

    def run(self):
        state, data = "error", {}
        try:
            with self.capture_lock:
                if self.cancelled.is_set():
                    return
                proc = self.proc = self.recorder()
            capture_ready_by = time.monotonic() + CAPTURE_TIMEOUT
            chunks = queue.Queue()
            # Buffer speech while the token fetch and handshake are in progress.
            threading.Thread(target=self.pump, args=(proc, chunks), daemon=True).start()
            self.connect()
            text = self.transcribe(chunks, capture_ready_by)
            state, data = "done", {"text": text}
        except AuthError as e:
            data = {"kind": "auth", "message": str(e)}
        except DictationError as e:
            data = {"kind": "dictation", "message": str(e)}
        except Exception:
            data = {"kind": "dictation", "message": "The dictation service was interrupted. Try again."}
        finally:
            self.stop_recorder()
            self.running = False
            if not self.cancelled.is_set():
                self.say(state, **data)
            if self.ws is not None:
                try:
                    self.ws.close()
                except Exception:
                    pass

    def transcribe(self, chunks, capture_ready_by):
        buf = b""
        deadline = 0.0
        partial = ""
        while not self.cancelled.is_set():
            if not deadline:
                try:
                    chunk = chunks.get(timeout=0.08)
                except queue.Empty:
                    chunk = b""
                    if capture_ready_by and time.monotonic() >= capture_ready_by:
                        raise DictationError(microphone_error("No audio from the default microphone."))
                if chunk is None:
                    if not self.stop_requested.is_set():
                        message = ("No audio from the default microphone." if capture_ready_by
                                   else "The microphone stopped recording.")
                        raise DictationError(microphone_error(message))
                    deadline = self.finish_audio(buf)
                elif chunk:
                    if capture_ready_by:
                        capture_ready_by = 0.0
                        self.say("recording")
                    frames, buf = frame_chunks(buf + chunk)
                    self.send_frames(frames)
                if self.stop_requested.is_set() and not deadline:
                    continue

            try:
                raw, _ = self.ws.recv(timeout=0.05 if deadline else 0)
            except WebSocketTimeout:
                pass
            else:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    msg = None
                check_server_error(msg, "The dictation service reported an error")
                t = transcript_of(msg)
                if t:
                    text, final = t
                    if final:
                        return text
                    if text and text != partial:
                        partial = text
                        self.say("partial", text=text)

            if deadline and time.monotonic() >= deadline:
                raise DictationError("No transcript came back. Try again.")

    def pump(self, proc, chunks):
        try:
            with proc.stdout:
                for chunk in iter(lambda: proc.stdout.read(FRAME_BYTES), b""):
                    chunks.put(chunk)
        finally:
            chunks.put(None)

    def send_frames(self, frames):
        for frame in frames:
            self.ws.send(frame, timeout=10)

    def end_stream(self):
        self.ws.send(json.dumps({"endStream": {}}), flags=CurlWsFlag.TEXT, timeout=10)

    def finish_audio(self, buf):
        frames, _ = frame_chunks(buf, final=True)
        self.send_frames(frames)
        self.end_stream()
        return time.monotonic() + FINAL_TIMEOUT

    def stop_recorder(self):
        with self.capture_lock:
            terminate(self.proc)
            self.proc = None

    def close(self):
        self.cancelled.set()
        self.stop_recorder()


def terminate(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        with suppress(ProcessLookupError):
            proc.terminate()
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            proc.kill()
        proc.wait()
