"""WebRTC audio for a voice call: the microphone goes up, Muse's voice comes down.

The peer connection is aiortc's. This module wires in the microphone, speaker,
and the ICE-TCP transport used by Cosmos calls.

`aiortc` is an optional dependency, so nothing here is imported at module load.
"""

import asyncio
import concurrent.futures
import fractions
import logging
import os
import queue
import select
import shutil
import subprocess
import sys
import threading
from contextlib import suppress
import time
import uuid

from . import devices
from .audio import RATE, SAMPLE_BYTES, AudioError, require_recorder, start_recorder, terminate

# Dictation is narrowband on purpose; a call to Muse is not.
CALL_RATE = 48000
ICE_TCP_PROFILE = "TCP/DTLS/RTP/SAVPF"

RECORDER_READ_TIMEOUT = 2
log = logging.getLogger(__name__)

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


class CallCancelled(Exception):
    """The user stopped a call before it connected."""


def check_cancelled(stop):
    if stop is not None and stop.is_set():
        raise CallCancelled()


class FrameClock:
    """Pace audio in 20 ms frames against a fixed start time."""

    def __init__(self):
        self.start = None
        self.sent = 0

    async def wait(self):
        now = asyncio.get_running_loop().time()
        if self.start is None:
            self.start = now
        self.sent += 1
        delay = self.start + self.sent * 0.02 - now
        if delay > 0:
            await asyncio.sleep(delay)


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
    """Mono PCM from the recorder, as 20 ms frames."""

    kind = "audio"

    def __init__(self, av, proc=None, rate=RATE):
        super().__init__()
        self._av = av
        self._proc = proc
        self.rate = rate
        self._pts = 0
        self._clock = FrameClock()
        self.stopped = False
        self._stale = True
        self.samples = rate // 50
        self.bytes = self.samples * SAMPLE_BYTES

    def _read(self):
        proc = self._proc
        data = bytearray()
        if proc is not None:
            fd = proc.stdout.fileno()
            if self._stale:
                # What was recorded while connecting would delay the whole call.
                self._stale = False
                while select.select([fd], [], [], 0)[0] and os.read(fd, 65536):
                    pass
            deadline = time.monotonic() + RECORDER_READ_TIMEOUT
            while len(data) < self.bytes:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                    break
                chunk = os.read(fd, self.bytes - len(data))
                if not chunk:
                    break
                data.extend(chunk)
        if len(data) < self.bytes:
            self.stopped = True
        return data

    async def recv(self):
        await self._clock.wait()
        data = await asyncio.to_thread(self._read)
        if len(data) < self.bytes:
            # The recorder died: end the track the way aiortc expects, and reap
            # the process off the event loop so RTP keeps flowing meanwhile.
            await asyncio.to_thread(self.stop)
            raise MediaStreamError("the recorder stopped")
        frame = self._av.AudioFrame(format="s16", layout="mono", samples=self.samples)
        frame.planes[0].update(data)
        frame.sample_rate = self.rate
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, self.rate)
        self._pts += self.samples
        return frame

    def stop(self):
        self.stopped = True
        super().stop()
        if self._proc is not None:
            terminate(self._proc)
            self._proc = None


class _CardPace:
    """The sound card delivers in real time, so its microphone needs no clock."""

    async def wait(self):
        pass


class CardMic(MicTrack):
    """The sound card's microphone, as 20 ms frames."""

    def __init__(self, av, source):
        super().__init__(av, None, devices.RATE)
        self._source = source
        self._clock = _CardPace()

    def _read(self):
        source = self._source
        if self._stale and source is not None:
            self._stale = False
            source.discard()
        data = source.read(self.bytes, RECORDER_READ_TIMEOUT) if source is not None else b""
        if len(data) < self.bytes:
            self.stopped = True
        return data

    def stop(self):
        super().stop()
        source, self._source = self._source, None
        if source is not None:
            source.close()


def server_identity():
    """The passive side's DTLS identity, which ULLC expects the caller to make.

    The relay is handed a certificate and its private key, so it never has to
    issue one; the answer we verify carries the matching fingerprint.
    """
    _, _ = load()
    from cryptography.hazmat.primitives import serialization
    from aiortc.rtcdtlstransport import RTCCertificate

    cert = RTCCertificate.generateCertificate()
    sha = next(f for f in cert.getFingerprints() if f.algorithm == "sha-256")
    private = cert._key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return {
        "fingerprint": sha.value,
        "server_private_key": private,
        "server_public_key": cert._cert.public_bytes(serialization.Encoding.PEM).decode(),
    }


def player_command():
    """The ALSA command that plays 48 kHz mono PCM from stdin, or None."""
    if shutil.which("aplay"):
        # aplay's default half-second buffer turns into half a second of lag;
        # a call wants the audio out as soon as it is decoded.
        return ["aplay", "-q", "-f", "S16_LE", "-r", "48000", "-c", "1",
                "--period-time=20000", "--buffer-time=100000"]
    return None


def _copy_pcm(av, frame):
    fresh = av.AudioFrame(format="s16", layout=frame.layout.name, samples=frame.samples)
    fresh.sample_rate = frame.sample_rate
    plane = fresh.planes[0]
    plane.update(memoryview(frame.planes[0])[:plane.buffer_size])
    return fresh


def _pactl(*args):
    return subprocess.check_output(["pactl", *args], text=True, timeout=3,
                                   stderr=subprocess.DEVNULL).strip()


class _PulseEchoCancellation:
    """Temporary capture and playback devices for a single call."""

    def __init__(self, module, capture, playback):
        self.module = module
        self.capture = capture
        self.playback = playback

    @staticmethod
    def _sweep():
        """Unload echo-cancel modules a killed process left behind."""
        try:
            listing = _pactl("list", "short", "modules")
        except (OSError, subprocess.SubprocessError):
            return
        for line in listing.splitlines():
            fields = line.split("\t")
            if len(fields) < 2:
                continue
            names = [part.split("=", 1)[1]
                     for part in " ".join(fields[2:]).split() if "=" in part]
            owners = [name.split("_")[3] for name in names if name.startswith(("muse_aec_capture_", "muse_aec_playback_"))]
            # Another muse-cli may be on a call of its own right now.
            if owners and not any(pid != str(os.getpid()) and pid.isdigit() and os.path.exists(f"/proc/{pid}")
                                  for pid in owners):
                try:
                    _pactl("unload-module", fields[0])
                except (OSError, subprocess.SubprocessError):
                    pass

    @classmethod
    def start(cls):
        if os.environ.get("ALSA_CONFIG_PATH") or not shutil.which("pactl"):
            return None
        try:
            devices = subprocess.check_output(["aplay", "-L"], text=True, timeout=3,
                                              stderr=subprocess.DEVNULL)
            if "pulse" not in devices.splitlines():
                return None
            cls._sweep()
            suffix = f"{os.getpid()}_{uuid.uuid4().hex}"
            capture = f"muse_aec_capture_{suffix}"
            playback = f"muse_aec_playback_{suffix}"
            module = _pactl("load-module", "module-echo-cancel",
                            f"source_master={_pactl('get-default-source')}",
                            f"sink_master={_pactl('get-default-sink')}",
                            f"source_name={capture}", f"sink_name={playback}", "aec_method=webrtc")
            return cls(module, capture, playback)
        except (OSError, subprocess.SubprocessError):
            log.warning("Could not enable echo cancellation on the default audio devices.")
            return None

    def close(self):
        try:
            _pactl("unload-module", self.module)
        except (OSError, subprocess.SubprocessError):
            log.warning("Could not remove the temporary echo cancellation devices.")


class Speaker:
    """Plays what arrives, without ever stalling the call.

    Frames go through a short bounded queue and a writer thread, so a slow or
    stuck device costs dropped audio rather than a frozen peer connection.
    """

    def __init__(self, av, proc, frames=25, *, buffered=False):
        self._av = av
        self._proc = proc
        self._echo_cancel = None
        self._queue = queue.Queue(maxsize=frames)
        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=48000)
        self._playout = devices.Playout() if buffered else None
        self.stopped = False
        threading.Thread(target=self._run, daemon=True).start()

    def write(self, frame):
        # Resampling is CPU work; do it on the writer thread so it never
        # delays the call's own RTP loop. The frame itself is the receiver's,
        # so copy it before handing it over.
        fresh = _copy_pcm(self._av, frame)
        fresh.pts = frame.pts
        fresh.time_base = frame.time_base
        try:
            self._queue.put_nowait(fresh)
        except queue.Full:
            pass

    def _run(self):
        playout = self._playout
        block_duration = devices.BLOCK_SAMPLES / devices.RATE
        next_write = time.monotonic()
        next_pts = None
        try:
            while (proc := self._proc) is not None:
                timeout = max(0, next_write - time.monotonic()) if playout is not None else None
                try:
                    frame = self._queue.get(timeout=timeout)
                except queue.Empty:
                    pass
                else:
                    if frame is None:
                        return
                    continues = frame.pts is not None and frame.pts == next_pts
                    next_pts = None if frame.pts is None else frame.pts + frame.samples
                    for out in self._resampler.resample(frame):
                        # The audio plane can include alignment padding past the PCM.
                        pcm = memoryview(out.planes[0])[:out.samples * SAMPLE_BYTES]
                        if playout is None:
                            proc.stdin.write(pcm)
                        else:
                            playout.push(pcm, continues)
                            continues = True
                    if playout is None:
                        proc.stdin.flush()
                now = time.monotonic()
                if playout is not None and now >= next_write:
                    # Keep the ALSA stream running through both pauses and late packets.
                    proc.stdin.write(playout.pull(devices.BLOCK))
                    proc.stdin.flush()
                    next_write = max(next_write + block_duration, now)
        except (OSError, ValueError, AttributeError):
            self.stopped = True

    def close(self):
        try:
            try:
                self._queue.put(None, timeout=1)
            except queue.Full:
                pass
            if self._proc is not None:
                terminate(self._proc)
                # The writer thread may already be gone; whoever closes the
                # pipe last must not let the buffer flush into a dead process.
                with suppress(OSError, ValueError):
                    self._proc.stdin.close()
                self._proc = None
        finally:
            echo_cancel, self._echo_cancel = self._echo_cancel, None
            if echo_cancel is not None:
                echo_cancel.close()


class CardSpeaker:
    """Muse's voice on the sound card.

    Resampling runs on a writer thread, so it never delays the call's own RTP
    loop. Queued frames are copied because the receiver reuses its own.
    """

    def __init__(self, av, output):
        self._av = av
        self._output = output
        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=devices.RATE)
        self._queue = queue.Queue(maxsize=25)
        self._next = None
        threading.Thread(target=self._run, daemon=True).start()

    @property
    def stopped(self):
        return self._output.stopped

    def write(self, frame):
        # Muse sends nothing while she is quiet, and the timestamps skip ahead.
        continues = frame.pts is not None and frame.pts == self._next
        self._next = None if frame.pts is None else frame.pts + frame.samples
        try:
            self._queue.put_nowait((_copy_pcm(self._av, frame), continues))
        except queue.Full:
            pass

    def _run(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            frame, continues = item
            # The audio plane can include alignment padding past the PCM.
            pcm = b"".join(bytes(memoryview(out.planes[0])[:out.samples * SAMPLE_BYTES])
                           for out in self._resampler.resample(frame))
            self._output.write(pcm, continues)

    def close(self):
        try:
            self._queue.put(None, timeout=1)
        except queue.Full:
            pass
        self._output.close()


def speaker(cmd=None, *, buffered=False):
    """A speaker on the default output device, or None when nothing can play."""
    cmd = player_command() if cmd is None else cmd
    if not cmd:
        return None
    _, av = load()
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except OSError:
        return None
    return Speaker(av, proc, buffered=buffered)


class _InOrder:
    """Hands each audio packet on as a frame the moment it arrives.

    ICE-TCP delivers in order and an Opus packet is a whole frame, so there is
    nothing to wait for. aiortc's buffer only knows a frame is complete once
    the next one arrives, which holds back the end of every sentence until
    Muse speaks again.
    """

    capacity = 1

    def __init__(self, frame):
        self._frame = frame

    def add(self, packet, retransmitted=False):
        return False, [self._frame(data=packet._data, timestamp=packet.timestamp)]


def _tune_receivers(pc, ordered=False):
    """Keep enough audio for reordering and skip missing packets sooner."""
    try:
        from aiortc.jitterbuffer import JitterBuffer, JitterFrame
    except ImportError:  # Unknown aiortc layout: keep its defaults.
        return
    for receiver in pc.getReceivers():
        if getattr(receiver, "_RTCRtpReceiver__kind", None) != "audio":
            continue
        if getattr(receiver, "_muse_tuned", False):
            continue
        # The capacity bounds waiting for a missing packet, and prefetch sets
        # the initial delay. Neither is wanted on the ordered TCP path.
        receiver._RTCRtpReceiver__jitter_buffer = (
            _InOrder(JitterFrame) if ordered else JitterBuffer(capacity=8, prefetch=2))
        receiver._muse_tuned = True


class Call:
    """One peer connection, with a microphone track in and a sink for what arrives."""

    def __init__(self, mic=None, sink=None, speaker=None, *, ice_tcp=False):
        if ice_tcp and mic is None:
            raise MediaError("ICE-TCP calls require a local audio track.")
        aiortc, av = load()
        self._aiortc = aiortc
        self._av = av
        self.pc = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
        self.mic = mic
        self.speaker = speaker
        self.sink = speaker.write if speaker is not None else (sink or (lambda frame: None))
        self.received = 0
        self.failed = False
        self.ice_tcp = ice_tcp
        if mic is not None:
            self.pc.addTrack(mic)
        if ice_tcp:
            from .ice_tcp import use_tcp

            receiver, = self.pc.getReceivers()
            use_tcp(receiver.transport.transport)
        _tune_receivers(self.pc, ice_tcp)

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

    async def offer(self, *, opus_payload_type=None):
        """This side's SDP offer, for the JOIN request."""
        offer = await self.pc.createOffer()
        if opus_payload_type is not None or self.ice_tcp:
            from aiortc.sdp import SessionDescription

            description = SessionDescription.parse(offer.sdp)
            audio = next(section for section in description.media if section.kind == "audio")
            if self.ice_tcp:
                audio.profile = ICE_TCP_PROFILE
            if opus_payload_type is not None:
                opus = next(codec for codec in audio.rtp.codecs if codec.mimeType == "audio/opus")
                audio.fmt[audio.fmt.index(opus.payloadType)] = opus_payload_type
                opus.payloadType = opus_payload_type
            offer = self._aiortc.RTCSessionDescription(str(description), "offer")
        await self.pc.setLocalDescription(offer)
        return self.pc.localDescription.sdp

    async def answer(self):
        """This side's SDP answer, once the remote offer is applied."""
        await self.pc.setLocalDescription(await self.pc.createAnswer())
        return self.pc.localDescription.sdp

    async def accept(self, sdp, kind="answer"):
        """Apply the remote description; ICE and DTLS then run on their own."""
        await self.pc.setRemoteDescription(self._aiortc.RTCSessionDescription(sdp=sdp, type=kind))
        _tune_receivers(self.pc, self.ice_tcp)

    async def close(self):
        try:
            await self.pc.close()
        finally:
            _release(self.mic, self.speaker)
            self.mic = self.speaker = None


class Echo(AudioStreamTrack):
    """Sends back what it receives, so a loopback call has a voice at both ends."""

    kind = "audio"

    def __init__(self, av, frames=25):
        super().__init__()
        self._av = av
        self._queue = queue.Queue(maxsize=frames)
        self._pts = 0
        self._blank = None
        self._clock = FrameClock()

    def write(self, frame):
        # Echo a copy: the frame we were given is still owned by the receiver,
        # and handing it back out lets the encoder consume it twice.
        fresh = _copy_pcm(self._av, frame)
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
        await self._clock.wait()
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
        self._done = concurrent.futures.Future()
        self._thread = threading.Thread(target=asyncio.run, args=(self._run(build),), daemon=True)
        self._thread.start()
        if not self._ready.wait(10):
            self._done.set_result(None)
            raise MediaError("The media loop did not start.")
        if self._error is not None:
            self._thread.join()
            raise self._error

    async def _run(self, build):
        self._loop = asyncio.get_running_loop()
        try:
            self.call = build()
        except Exception as e:
            self._error = e
        finally:
            self._ready.set()
        if self.call is None:
            return
        try:
            await asyncio.wrap_future(self._done)
        finally:
            call, self.call = self.call, None
            try:
                await asyncio.wait_for(call.close(), timeout=5)
            except Exception:
                log.warning("Could not close the voice media session.")

    def run(self, coro):
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(15)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise MediaError("The media loop stopped responding.") from None

    def failure(self, what):
        call = self.call
        if call is None or call.pc.connectionState in ("failed", "closed"):
            return f"{what} dropped"
        if call.mic is not None and getattr(call.mic, "stopped", False):
            return "the microphone stopped"
        if call.speaker is not None and call.speaker.stopped:
            return "the speaker stopped"
        if call.failed:
            return "the audio output stopped"

    def wait_connected(self, stop, timeout, message):
        deadline = time.monotonic() + timeout
        while self.call.pc.connectionState != "connected":
            check_cancelled(stop)
            if self.call.pc.connectionState in ("failed", "closed"):
                raise MediaError(message)
            if time.monotonic() >= deadline:
                raise MediaError(message)
            time.sleep(0.05)
        check_cancelled(stop)

    def wait(self, stop, peer=None):
        while not stop.is_set():
            if reason := self.failure("the audio connection"):
                return reason
            if peer is not None and (reason := peer.failure("the far end")):
                return reason
            stop.wait(0.2)
        return "hung up"

    def close(self):
        if not self._done.done():
            self._done.set_result(None)
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            log.warning("The voice media thread did not stop in time.")


class Loopback:
    """A local call: the microphone and speaker are real, the far end is an echo."""

    def __init__(self, caller, peer):
        self.caller = caller
        self.peer = peer

    def wait(self, stop):
        return self.caller.wait(stop, self.peer)

    def close(self):
        self.caller.close()
        self.peer.close()


_UNSET = object()


def _require_speaker(cmd, *, buffered=False):
    if cmd is None:
        raise MediaError("No audio player found. Install aplay (alsa-utils).")
    out = speaker(cmd, buffered=buffered)
    if out is None:
        raise MediaError("The audio player could not start.")
    return out


def _alsa_tools():
    # Linux keeps the ALSA tools when it has them: PulseAudio cancels the echo there.
    return bool(sys.platform == "linux" and shutil.which("arecord") and shutil.which("aplay"))


def _portaudio():
    sd = devices.portaudio()
    if sd is None:
        if sys.platform == "linux":
            raise MediaError("No audio device support found. Install alsa-utils (arecord and aplay), "
                             "or PortAudio (libportaudio2).")
        raise MediaError("The voice extra is incomplete. Reinstall it: pip install --upgrade 'muse-cli[voice]'.")
    return sd


def _open_speaker(av, cancel=None):
    if _alsa_tools():
        return _require_speaker(player_command())
    try:
        return CardSpeaker(av, devices.Output(_portaudio(), cancel))
    except AudioError as e:
        # An AudioError is reported as a microphone problem.
        raise MediaError(str(e)) from None


def _open_mic(av, cancel=None):
    if _alsa_tools():
        return MicTrack(av, start_recorder(require_recorder(CALL_RATE)), CALL_RATE)
    return CardMic(av, devices.Input(_portaudio(), cancel))


def open_devices(av):
    """A microphone track and a speaker for a call."""
    if _alsa_tools():
        return _open_alsa(av)
    cancel = devices.echo_canceller()
    out = _open_speaker(av, cancel)
    try:
        return _open_mic(av, cancel), out
    except Exception:
        out.close()
        raise


def _open_alsa(av):
    recorder = require_recorder(CALL_RATE)
    player = player_command()
    echo_cancel = None
    if player and player[0] == "aplay" and recorder[0] == "arecord":
        echo_cancel = _PulseEchoCancellation.start()
        if echo_cancel is not None:
            recorder[1:1] = ["-D", f"pulse:DEVICE={echo_cancel.capture}"]
            player[1:1] = ["-D", f"pulse:DEVICE={echo_cancel.playback}"]

    out = None
    try:
        out = _require_speaker(player, buffered=True)
        mic = MicTrack(av, start_recorder(recorder), CALL_RATE)
    except Exception:
        try:
            if out is not None:
                out.close()
        finally:
            if echo_cancel is not None:
                echo_cancel.close()
        raise
    out._echo_cancel = echo_cancel
    return mic, out


def attach(mic, out, *, opus_payload_type=None, ice_tcp=False):
    """Start a media session on these devices and produce this side's offer."""
    session = None
    try:
        session = Session(lambda: Call(mic=mic, speaker=out, ice_tcp=ice_tcp))
        return session, session.run(session.call.offer(opus_payload_type=opus_payload_type))
    except Exception:
        if session is not None:
            session.close()
        _release(mic, out)
        raise


def local_call(mic=None, out=_UNSET, stop=None, timeout=15):
    """A loopback call: what you say comes back to you. Nothing leaves this machine."""
    check_cancelled(stop)
    _, av = load()
    # With both ends on the sound card, the echo of the loop is taken out too.
    cancel = devices.echo_canceller() if out is _UNSET and mic is None and not _alsa_tools() else None
    if out is _UNSET:
        out = _open_speaker(av, cancel)
    try:
        if mic is None:
            mic = _open_mic(av, cancel)
    except Exception:
        _release(None, out)
        raise

    echo = Echo(av)
    caller = peer = None
    try:
        caller, offer = attach(mic, out)
        peer = Session(lambda: Call(mic=echo, sink=echo.write))
        peer.run(peer.call.accept(offer, kind="offer"))
        caller.run(caller.call.accept(peer.run(peer.call.answer())))
        caller.wait_connected(stop, timeout, "The local audio path did not connect.")
    except Exception:
        for session in (caller, peer):
            if session is not None:
                session.close()
        raise
    return Loopback(caller, peer)


def _release(mic, out):
    try:
        if mic is not None:
            mic.stop()
    finally:
        if out is not None:
            out.close()
