"""Push-to-talk dictation: the microphone in, Voyager ASR out.

The web app's protocol was captured from its bundle. The bridge owns the
authenticated HTTPS session, so it fetches the short-lived token, opens the
duplex WebSocket and runs the recorder. The TUI only sends start/stop.

The microphone opens the way a call's does: Linux with the ALSA tools runs
`arecord`, and everything else opens the sound card through PortAudio.
"""
import fractions
import json
import queue
import threading
import time
import uuid

from curl_cffi import CurlWsFlag
from curl_cffi.requests.websockets import WebSocketTimeout

from . import devices
from .audio import RATE, SAMPLE_BYTES, AudioError, microphone_error, start_recorder, terminate
from .gateway import AuthError, connect_websocket

VOYAGER_URL = "wss://shortwave.meta.ai/voyager/v1/asr/duplex"
FRAME_MS = 80
FRAME_BYTES = RATE * SAMPLE_BYTES * FRAME_MS // 1000  # 2560
CAPTURE_TIMEOUT = 15
FINAL_TIMEOUT = 20


class ProcessRecorder:
    """PCM from a recorder process such as `arecord`."""

    def __init__(self, proc):
        self.proc = proc

    def read(self, size):
        data = self.proc.stdout.read(size)
        if not data:
            self.proc.stdout.close()
        return data

    def close(self):
        terminate(self.proc)


class CardRecorder:
    """The default microphone through PortAudio, resampled to 16 kHz.

    The card runs at the call's 48 kHz. After `close`, what the card already
    delivered is still read out, so the last word is not cut off.
    """

    def __init__(self, sd, av):
        self._av = av
        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        self._pts = 0
        self._flushed = False
        self._closed = threading.Event()
        self._input = devices.Input(sd)

    def read(self, size):
        if self._flushed:
            return b""
        want = size * (devices.RATE // RATE)
        while True:
            pcm = self._input.read(want, 0.1)
            if not pcm and (self._closed.is_set() or self._input.stopped):
                # A block can land while the empty read was waiting on the close.
                pcm = self._input.read(want, 0)
                if not pcm:
                    self._flushed = True
                    return self._resample(None)
            if pcm:
                out = self._resample(pcm)
                if out:
                    return out

    def _resample(self, pcm):
        frame = None
        if pcm is not None:
            samples = len(pcm) // SAMPLE_BYTES
            frame = self._av.AudioFrame(format="s16", layout="mono", samples=samples)
            frame.planes[0].update(pcm[:samples * SAMPLE_BYTES])
            frame.sample_rate = devices.RATE
            frame.pts = self._pts
            frame.time_base = fractions.Fraction(1, devices.RATE)
            self._pts += samples
        # The audio plane can include alignment padding past the PCM.
        return b"".join(bytes(memoryview(out.planes[0])[:out.samples * SAMPLE_BYTES])
                        for out in self._resampler.resample(frame))

    def close(self):
        self._closed.set()
        self._input.close()


def process_recorder():
    return ProcessRecorder(start_recorder())


def card_recorder():
    sd = devices.portaudio()
    if sd is None:
        raise AudioError("No audio device support found. Reinstall the voice extra: "
                         "pip install --upgrade 'muse-cli[voice]'.")
    import av

    return CardRecorder(sd, av)


class DictationError(RuntimeError):
    pass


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


class Dictation:
    """One recording with an ASR worker and independently stoppable capture."""

    def __init__(self, recording_id, emit, token_fetch, ws_factory=open_websocket, recorder=process_recorder,
                 prepare=None):
        self.recording_id = recording_id
        self.emit = emit
        self.token_fetch = token_fetch
        self.ws_factory = ws_factory
        self.recorder = recorder
        # Runs before the recorder, outside the capture lock: it may install packages.
        self.prepare = prepare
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
            if self.prepare is not None:
                self.prepare(self.cancelled, self.say)
            with self.capture_lock:
                if self.cancelled.is_set():
                    return
                proc = self.proc = self.recorder()
            # A stop that landed before the recorder existed had nothing to kill.
            if self.stop_requested.is_set():
                self.stop_recorder()
            capture_ready_by = time.monotonic() + CAPTURE_TIMEOUT
            chunks = queue.Queue()
            # Buffer speech while the token fetch and handshake are in progress.
            threading.Thread(target=self.pump, args=(proc, chunks), daemon=True).start()
            self.connect()
            text = self.transcribe(chunks, capture_ready_by)
            state, data = "done", {"text": text}
        except AuthError as e:
            data = {"kind": "auth", "message": str(e)}
        except (DictationError, AudioError) as e:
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
        heard = False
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
                    # macOS hands a terminal without microphone access pure zeros.
                    heard = heard or bool(chunk.strip(b"\x00"))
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
                        if not text and not heard:
                            raise DictationError(microphone_error("The microphone sent only silence."))
                        return text
                    if text and text != partial:
                        partial = text
                        self.say("partial", text=text)

            if deadline and time.monotonic() >= deadline:
                raise DictationError("No transcript came back. Try again.")

    def pump(self, recorder, chunks):
        try:
            for chunk in iter(lambda: recorder.read(FRAME_BYTES), b""):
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
            if self.proc is not None:
                self.proc.close()
            self.proc = None

    def close(self):
        self.cancelled.set()
        self.stop_recorder()
