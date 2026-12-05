"""Push-to-talk dictation: the microphone in, Voyager ASR out.

The web app's protocol was captured from its bundle. The bridge owns the
authenticated HTTPS session, so it fetches the short-lived token, opens the
duplex WebSocket and runs the recorder. The TUI only sends start/stop.
"""
import json
import queue
import shutil
import subprocess
import threading
import time
import uuid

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
FINAL_TIMEOUT = 20


class DictationError(RuntimeError):
    pass


def recorder_command():
    """A raw 16 kHz mono s16le recorder, using what the machine already has."""
    if shutil.which("arecord"):
        return ["arecord", "-q", "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw"]
    if shutil.which("ffmpeg"):
        return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "alsa", "-i", "default",
                "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]
    return None


def transcript_of(msg):
    """(text, final) from a server message, or None for progress messages."""
    t = msg.get("transcript") if isinstance(msg, dict) else None
    if not isinstance(t, dict):
        return None
    text = t.get("transcript")
    return (text.strip() if isinstance(text, str) else ""), bool(t.get("final"))


def server_error(msg):
    err = msg.get("error") if isinstance(msg, dict) else None
    if isinstance(err, dict):
        return err.get("message") if isinstance(err.get("message"), str) else "unknown error"
    return None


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
        raise DictationError("No microphone recorder found. Install arecord "
                             "(alsa-utils) or ffmpeg.")
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
    except OSError as e:
        raise DictationError(f"Could not start the microphone: {e}") from None
    time.sleep(0.25)
    if proc.poll() is not None:
        raw = proc.stderr.read() if proc.stderr else b""
        message = raw.decode("utf-8", "replace").strip()
        raise DictationError(f"Microphone unavailable: {message[:240] or 'the recorder exited'}")
    # A noisy recorder must not block on a full stderr pipe while it records.
    if proc.stderr is not None:
        threading.Thread(target=_drain, args=(proc.stderr,), daemon=True).start()
    return proc


def _drain(stream):
    for _ in iter(lambda: stream.read(4096), b""):
        pass


class Dictation:
    """One recording. start() connects and records; stop() waits for the final text."""

    def __init__(self, emit, token_fetch, ws_factory=open_websocket, recorder=start_recorder):
        self.emit = emit
        self.token_fetch = token_fetch
        self.ws_factory = ws_factory
        self.recorder = recorder
        self.ws = None
        self.proc = None
        self.chunks = None
        self.thread = None
        self.stop_requested = threading.Event()

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def say(self, state, **data):
        try:
            self.emit("dictation", {"state": state, **data})
        except Exception:
            pass

    def start(self):
        try:
            # Open the mic first and keep draining it, so the first words are
            # buffered while the token and ASR handshake complete.
            self.proc = self.recorder()
            self.chunks = queue.Queue()
            if self.proc is not None:
                threading.Thread(target=self.pump, args=(self.proc, self.chunks), daemon=True).start()
            try:
                token = self.token_fetch()
            except AuthError:
                raise
            except Exception as e:
                raise DictationError(f"Could not get a dictation token: {e}") from None
            try:
                self.ws = self.ws_factory()
            except Exception as e:
                raise DictationError(f"Could not reach the dictation service: {e}") from None
            try:
                self.ws.send(hello(token), flags=CurlWsFlag.TEXT, timeout=10)
                raw, _ = self.ws.recv(timeout=15)
                ack = json.loads(raw)
                message = server_error(ack)
                if message:
                    raise DictationError(f"Dictation service refused the session: {message}")
                if not isinstance(ack, dict) or not ack.get("sessionId"):
                    raise DictationError("The dictation service did not start a session.")
            except DictationError:
                raise
            except WebSocketTimeout:
                raise DictationError("The dictation service did not answer. Try again.") from None
            except Exception as e:
                raise DictationError(f"Could not start dictation: {e}") from None
        except BaseException:
            self.cleanup()
            raise
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        return True

    def stop(self):
        if not self.running:
            return False
        self.stop_requested.set()
        return True

    def run(self):
        chunks = self.chunks
        buf = b""
        stop_at = 0.0
        deadline = 0.0
        partial = ""
        try:
            while True:
                if self.stop_requested.is_set() and not stop_at:
                    stop_at = time.monotonic()
                    terminate(self.proc)
                if not deadline:
                    try:
                        chunk = chunks.get(timeout=0.08)
                    except queue.Empty:
                        chunk = b""
                    if chunk is None:
                        if not stop_at:
                            raise DictationError("The microphone stopped recording.")
                        deadline = self.finish_audio(buf)
                    elif chunk:
                        buf += chunk
                        if not stop_at:
                            frames, buf = frame_chunks(buf)
                            self.send_frames(frames)
                    if stop_at and not deadline and time.monotonic() - stop_at > 0.5:
                        deadline = self.finish_audio(buf)

                try:
                    # While audio is flowing, read without waiting: the next
                    # 80 ms chunk must go out on time. After F9, wait for final.
                    raw, _ = self.ws.recv(timeout=0.05 if stop_at else 0)
                except WebSocketTimeout:
                    pass
                else:
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        msg = None
                    message = server_error(msg)
                    if message:
                        raise DictationError(f"Dictation service error: {message}")
                    t = transcript_of(msg)
                    if t:
                        text, final = t
                        if final:
                            self.say("done", text=text)
                            return
                        if text and text != partial:
                            partial = text
                            self.say("partial", text=text)

                if deadline and time.monotonic() >= deadline:
                    raise DictationError("No transcript came back. Try again.")
        except DictationError as e:
            self.say("error", message=str(e))
        except Exception as e:
            self.say("error", message=f"Dictation stopped: {e}")
        finally:
            self.cleanup()

    def pump(self, proc, chunks):
        try:
            while True:
                chunk = proc.stdout.read(FRAME_BYTES)
                if not chunk:
                    break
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

    def cleanup(self):
        terminate(self.proc)
        self.proc = None
        self.chunks = None
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None

    def close(self):
        self.stop_requested.set()
        if self.thread is not None:
            self.thread.join(timeout=2)


def terminate(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        proc.kill()
    except Exception:
        pass
