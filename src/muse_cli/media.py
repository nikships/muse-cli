"""WebRTC audio for a voice call: the microphone goes up, Muse's voice comes down.

The peer connection itself is aiortc's; this module only owns the two ends that
touch the machine -- the recorder feeding Opus and the speaker playing what
arrives. Everything above it (ICE candidates, DTLS, SRTP) is stock WebRTC.

`aiortc` is an optional dependency, so nothing here is imported at module load.
"""

import asyncio
import concurrent.futures
import fractions
import queue
import secrets
import shutil
import subprocess
import threading
import time

from .audio import RATE, SAMPLE_BYTES, start_recorder, terminate

try:
    from aiortc.mediastreams import AudioStreamTrack, MediaStreamError
except ImportError:  # pragma: no cover - exercised by load() failing
    AudioStreamTrack = object

    class MediaStreamError(Exception):
        pass


class MediaUnavailable(RuntimeError):
    """The optional WebRTC stack isn't installed."""


class MediaError(RuntimeError):
    """The local audio path couldn't be brought up."""


def load():
    """Import the WebRTC stack, or say how to install it."""
    try:
        import aiortc
        import av
    except ImportError:
        raise MediaUnavailable(
            "Voice calls need Python 3.11+ and the voice extra: pip install 'muse-cli[voice]'."
        ) from None
    return aiortc, av


class MicTrack(AudioStreamTrack):
    """16 kHz mono PCM from the recorder, as 20 ms frames."""

    kind = "audio"

    def __init__(self, av, proc=None):
        super().__init__()
        self._av = av
        self._proc = proc
        self._pts = 0
        self._start = None
        self._sent = 0
        self.stopped = False
        self.samples = RATE // 50
        self.bytes = self.samples * SAMPLE_BYTES

    def _read(self):
        proc = self._proc
        data = b"" if proc is None else proc.stdout.read(self.bytes)
        if len(data) < self.bytes:
            self.stopped = True
        return data

    async def recv(self):
        # Pace against a fixed schedule: the sender does its encoding between
        # calls, so a plain sleep would drift and send slower than real time.
        loop = asyncio.get_event_loop()
        now = loop.time()
        if self._start is None:
            self._start = now
        self._sent += 1
        delay = self._start + self._sent * 0.02 - now
        if delay > 0:
            await asyncio.sleep(delay)
        data = await asyncio.to_thread(self._read)
        if len(data) < self.bytes:
            # The recorder died: end the track the way aiortc expects, and reap
            # the process off the event loop so RTP keeps flowing meanwhile.
            await asyncio.to_thread(self.stop)
            raise MediaStreamError("the recorder stopped")
        frame = self._av.AudioFrame(format="s16", layout="mono", samples=self.samples)
        frame.planes[0].update(data)
        frame.sample_rate = RATE
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, RATE)
        self._pts += self.samples
        return frame

    def stop(self):
        self.stopped = True
        super().stop()
        if self._proc is not None:
            terminate(self._proc)
            self._proc = None


def mic_track():
    """A track over the default microphone; raises AudioError if there is none."""
    _, av = load()
    return MicTrack(av, start_recorder())


def server_identity():
    """The passive side's DTLS identity, which ULLC expects the caller to make.

    The relay is handed a certificate and its private key, so it never has to
    issue one; the answer we verify carries the matching fingerprint.
    """
    _, _ = load()
    import base64 as b64
    from cryptography.hazmat.primitives import serialization
    from aiortc.rtcdtlstransport import RTCCertificate

    cert = RTCCertificate.generateCertificate()
    sha = next(f for f in cert.getFingerprints() if f.algorithm == "sha-256")
    private = cert._key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = cert._key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return {
        "fingerprint": sha.value,
        "private_key": private,
        "public_key": b64.b64encode(public).decode(),
    }


def player_command():
    """A command that plays 48 kHz mono PCM from stdin, or None."""
    if shutil.which("aplay"):
        return ["aplay", "-q", "-f", "S16_LE", "-r", "48000", "-c", "1"]
    if shutil.which("ffplay"):
        return ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet",
                "-f", "s16le", "-ar", "48000", "-ac", "1", "-"]
    return None


class Speaker:
    """Plays what arrives, without ever stalling the call.

    Frames go through a short bounded queue and a writer thread, so a slow or
    stuck device costs dropped audio rather than a frozen peer connection.
    """

    def __init__(self, av, proc, frames=25):
        self._av = av
        self._proc = proc
        self._queue = queue.Queue(maxsize=frames)
        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=48000)
        self.dropped = 0
        self.stopped = False
        threading.Thread(target=self._run, daemon=True).start()

    def write(self, frame):
        # Resampling is CPU work; do it on the writer thread so it never
        # delays the call's own RTP loop. The frame itself is the receiver's,
        # so copy it before handing it over.
        fresh = self._av.AudioFrame(format="s16", layout=frame.layout.name, samples=frame.samples)
        fresh.sample_rate = frame.sample_rate
        fresh.pts = frame.pts
        fresh.time_base = frame.time_base
        fresh.planes[0].update(bytes(frame.planes[0])[: fresh.planes[0].buffer_size])
        try:
            self._queue.put_nowait(fresh)
        except queue.Full:
            self.dropped += 1

    def _run(self):
        while True:
            data = self._queue.get()
            if data is None:
                return
            proc = self._proc
            if proc is None:
                return
            try:
                for out in self._resampler.resample(data):
                    proc.stdin.write(bytes(out.planes[0]))
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError, AttributeError):
                self.stopped = True
                return

    def close(self):
        try:
            self._queue.put(None, timeout=1)
        except queue.Full:
            pass
        if self._proc is not None:
            terminate(self._proc)
            self._proc = None


def speaker():
    """A speaker on the default output device, or None when nothing can play."""
    cmd = player_command()
    if not cmd:
        return None
    _, av = load()
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except OSError:
        return None
    return Speaker(av, proc)


class Call:
    """One peer connection, with a microphone track in and a sink for what arrives."""

    def __init__(self, mic=None, sink=None, speaker=None):
        aiortc, av = load()
        self._aiortc = aiortc
        self._av = av
        self.pc = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
        self.mic = mic
        self.speaker = speaker
        self.sink = speaker.write if speaker is not None else (sink or (lambda frame: None))
        self.received = 0
        self.failed = False
        if mic is not None:
            self.pc.addTrack(mic)

        @self.pc.on("track")
        def _on_track(track):
            asyncio.ensure_future(self._drain(track))

    async def _drain(self, track):
        while True:
            try:
                frame = await track.recv()
                self.received += 1
                self.sink(frame)
            except Exception:
                # A dead sink must not leave the call looking healthy.
                self.failed = True
                return

    async def offer(self):
        """This side's SDP offer, for the JOIN request."""
        await self.pc.setLocalDescription(await self.pc.createOffer())
        return self.pc.localDescription.sdp

    async def answer(self):
        """This side's SDP answer, once the remote offer is applied."""
        await self.pc.setLocalDescription(await self.pc.createAnswer())
        return self.pc.localDescription.sdp

    async def accept(self, sdp, kind="answer"):
        """Apply the remote description; ICE and DTLS then run on their own."""
        await self.pc.setRemoteDescription(self._aiortc.RTCSessionDescription(sdp=sdp, type=kind))

    async def close(self):
        await self.pc.close()
        if self.mic is not None:
            self.mic.stop()
            self.mic = None
        if self.speaker is not None:
            self.speaker.close()
            self.speaker = None


class Echo(AudioStreamTrack):
    """Sends back what it receives, so a loopback call has a voice at both ends."""

    kind = "audio"

    def __init__(self, av, frames=25):
        super().__init__()
        self._av = av
        self._queue = queue.Queue(maxsize=frames)
        self._pts = 0
        self._blank = None
        self._start = None
        self._sent = 0

    def write(self, frame):
        # Echo a copy: the frame we were given is still owned by the receiver,
        # and handing it back out lets the encoder consume it twice.
        fresh = self._av.AudioFrame(format="s16", layout=frame.layout.name, samples=frame.samples)
        fresh.sample_rate = frame.sample_rate
        # Decoded frames arrive with a padded buffer; copy just the samples.
        need = fresh.planes[0].buffer_size
        fresh.planes[0].update(bytes(frame.planes[0])[:need])
        try:
            self._queue.put_nowait(fresh)
        except queue.Full:
            pass

    def _silence(self):
        if self._blank is None:
            self._blank = self._av.AudioFrame(format="s16", layout="stereo", samples=960)
            self._blank.sample_rate = 48000
            # A new AudioFrame's buffer is uninitialised, not silence.
            self._blank.planes[0].update(b"\x00" * self._blank.planes[0].buffer_size)
        return self._blank

    async def recv(self):
        # Send one frame per 20 ms of wall clock. Without this the far end's
        # jitter makes us answer early with silence, which chops the audio.
        loop = asyncio.get_event_loop()
        now = loop.time()
        if self._start is None:
            self._start = now
        self._sent += 1
        delay = self._start + self._sent * 0.02 - now
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            frame = self._queue.get_nowait()
        except queue.Empty:
            frame = self._silence()
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, 48000)
        self._pts += frame.samples
        return frame


class Session:
    """A Call on its own event loop, with the blocking hooks a call worker expects."""

    def __init__(self, build):
        self.call = None
        self._error = None
        self._ready = threading.Event()
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._run, args=(build,), daemon=True).start()
        if not self._ready.wait(10):
            raise MediaError("The media loop did not start.")
        if self._error is not None:
            raise self._error

    def _run(self, build):
        asyncio.set_event_loop(self._loop)
        try:
            self.call = build()
        except Exception as e:
            self._error = e
            self._ready.set()
            return
        self._ready.set()
        self._loop.run_forever()

    def run(self, coro, timeout=15):
        try:
            return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)
        except concurrent.futures.TimeoutError:
            coro.close()
            raise MediaError("The media loop stopped responding.") from None

    def close(self):
        call, self.call = self.call, None
        if call is not None:
            try:
                self.run(call.close())
            except Exception:
                pass
        self._loop.call_soon_threadsafe(self._loop.stop)


class Loopback:
    """A local call: the microphone and speaker are real, the far end is an echo."""

    def __init__(self, caller, peer):
        self.caller = caller
        self.peer = peer

    def wait(self, stop):
        while not stop.is_set():
            for side, what in ((self.caller, "the audio connection"), (self.peer, "the far end")):
                call = side.call
                if call is None or call.pc.connectionState in ("failed", "closed"):
                    return f"{what} dropped"
                if call.mic is not None and getattr(call.mic, "stopped", False):
                    return "the microphone stopped"
                if call.speaker is not None and call.speaker.stopped:
                    return "the speaker stopped"
                if call.failed:
                    return "the audio output stopped"
            time.sleep(0.2)
        return "hung up"

    def close(self):
        self.caller.close()
        self.peer.close()


_UNSET = object()


def _devices(av):
    """A microphone track and an audio player, or an error naming what's missing."""
    out = speaker()
    if out is None:
        if player_command() is None:
            raise MediaError("No audio player found. Install aplay (alsa-utils) or ffmpeg.")
        raise MediaError("The audio player could not start.")
    return MicTrack(av, start_recorder()), out


def cosmos_call(gw, stop=None, timeout=20):
    """A call to Muse: our offer, one JOIN, then the server's answer."""
    from . import voice_call

    _, av = load()
    mic, out = _devices(av)
    caller = None
    try:
        caller = Session(lambda: Call(mic=mic, speaker=out))
        offer = caller.run(caller.call.offer())
        endpoint = voice_call.media_endpoint_of(gw)
        server = server_identity()
        server["server_ufrag"] = secrets.token_hex(4)
        server["server_ice_pwd"] = secrets.token_hex(8)
        join = voice_call.join_fields(voice_call.client_params(offer), endpoint, server)
        _, reply = voice_call.send_join(gw, str(uuid.uuid4()), 1, join)
        caller.run(caller.call.accept(voice_call.remote_sdp(endpoint, reply, server["fingerprint"])))
        deadline = time.monotonic() + timeout
        while caller.call.pc.connectionState != "connected":
            if stop is not None and stop.is_set():
                raise MediaError("The call was cancelled.")
            if time.monotonic() > deadline:
                raise MediaError("The call did not connect.")
            time.sleep(0.05)
    except Exception:
        _release(mic, out)
        if caller is not None:
            caller.close()
        raise
    return caller


def local_call(mic=None, out=_UNSET, stop=None, timeout=15):
    """A loopback call: what you say comes back to you. Nothing leaves this machine."""
    _, av = load()
    owned_mic = out_owned = None
    if mic is None:
        mic = owned_mic = MicTrack(av, start_recorder())
    if out is _UNSET:
        out = out_owned = speaker()
        if out is None:
            _release(owned_mic, None)
            if player_command() is None:
                raise MediaError("No audio player found. Install aplay (alsa-utils) or ffmpeg.")
            raise MediaError("The audio player could not start.")

    echo = Echo(av)
    caller = peer = None
    try:
        caller = Session(lambda: Call(mic=mic, speaker=out))
        peer = Session(lambda: Call(mic=echo, sink=echo.write))
        offer = caller.run(caller.call.offer())
        peer.run(peer.call.accept(offer, kind="offer"))
        caller.run(caller.call.accept(peer.run(peer.call.answer())))
        deadline = time.monotonic() + timeout
        while caller.call.pc.connectionState != "connected":
            if stop is not None and stop.is_set():
                raise MediaError("The call was cancelled.")
            if time.monotonic() > deadline:
                raise MediaError("The local audio path did not connect.")
            time.sleep(0.05)
    except Exception:
        _release(owned_mic, out_owned)
        for session in (caller, peer):
            if session is not None:
                session.close()
        raise
    return Loopback(caller, peer)


def _release(mic, out):
    if mic is not None:
        mic.stop()
    if out is not None:
        out.close()
