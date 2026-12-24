import asyncio
import array
import io
import math
import os
import queue
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import suppress
from fractions import Fraction
from unittest import mock

from muse_cli import audio, media, voice_call

try:
    import av
    from aiortc.mediastreams import AudioStreamTrack
except ImportError:  # the optional voice extra isn't installed
    av = None
    AudioStreamTrack = None

RATE = 48000


class Tone(AudioStreamTrack if AudioStreamTrack else object):
    """A synthetic microphone: a steady sine wave, no device involved."""

    kind = "audio"

    def __init__(self, freq=440):
        super().__init__()
        self.freq = freq
        self.played = 0
        self._start = None
        self._sent = 0

    async def recv(self):
        loop = asyncio.get_event_loop()
        now = loop.time()
        if self._start is None:
            self._start = now
        self._sent += 1
        delay = self._start + self._sent * 0.02 - now
        if delay > 0:
            await asyncio.sleep(delay)
        n = RATE // 50
        samples = bytearray()
        for i in range(n):
            v = int(8000 * math.sin(2 * math.pi * self.freq * (self.played + i) / RATE))
            samples += int(v).to_bytes(2, "little", signed=True)
        frame = av.AudioFrame(format="s16", layout="mono", samples=n)
        frame.planes[0].update(bytes(samples))
        frame.sample_rate = RATE
        frame.pts = self.played
        frame.time_base = Fraction(1, RATE)
        self.played += n
        return frame

    def stop(self):
        pass


class LoadTest(unittest.TestCase):
    def test_a_missing_stack_names_the_extra(self):
        with mock.patch.dict(sys.modules, {"aiortc": None}):
            with self.assertRaises(media.MediaUnavailable) as e:
                media.load()
        self.assertIn("muse-cli[voice]", str(e.exception))

    def test_ice_tcp_requires_an_audio_track(self):
        with self.assertRaisesRegex(media.MediaError, "require a local audio track"):
            media.Call(ice_tcp=True)


@unittest.skipIf(av is None, "the voice extra is not installed")
class MicTrackTest(unittest.TestCase):
    def test_pcm_is_cut_into_twenty_millisecond_frames(self):
        with tempfile.TemporaryFile() as stream:
            stream.write(b"\x01\x00" * 640)  # 40 ms of 16 kHz mono
            stream.seek(0)
            track = media.MicTrack(av, mock.Mock(stdout=stream))
            track._stale = False
            first = asyncio.run(track.recv())
            second = asyncio.run(track.recv())
        self.assertEqual(first.samples, 320)
        self.assertEqual(first.sample_rate, 16000)
        self.assertEqual(first.pts, 0)
        self.assertEqual(second.pts, 320)

    def test_a_finished_recorder_ends_the_track(self):
        with tempfile.TemporaryFile() as stream:
            stream.write(b"\x00\x00" * 100)
            stream.seek(0)
            proc = mock.Mock(stdout=stream)
            track = media.MicTrack(av, proc)
            with self.assertRaises(media.MediaStreamError):
                asyncio.run(track.recv())
        proc.terminate.assert_not_called()

    @unittest.skipIf(os.name == "nt", "select needs a socket on Windows")
    def test_what_was_recorded_while_connecting_is_not_sent(self):
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as stream:
            track = media.MicTrack(av, mock.Mock(stdout=stream))
            os.write(writer, b"\x01\x00" * 3200)
            speak = threading.Timer(0.2, os.write, (writer, b"\x02\x00" * 320))
            speak.start()
            try:
                frame = asyncio.run(track.recv())
            finally:
                speak.join()
                os.close(writer)
        self.assertEqual(bytes(frame.planes[0])[:640], b"\x02\x00" * 320)

    def test_a_recorder_that_stops_delivering_pcm_ends_the_track(self):
        reader, writer = os.pipe()
        try:
            with os.fdopen(reader, "rb") as stream:
                track = media.MicTrack(av, mock.Mock(stdout=stream))
                with mock.patch.object(media, "RECORDER_READ_TIMEOUT", 0.01):
                    with self.assertRaises(media.MediaStreamError):
                        asyncio.run(track.recv())
                self.assertTrue(track.stopped)
        finally:
            os.close(writer)


class FakeStream:
    def __init__(self, **options):
        self.options = options
        self.closed = False

    def start(self):
        pass

    def abort(self):
        pass

    def close(self):
        self.closed = True


class FakeCard:
    """Stands in for the sounddevice module."""

    def __init__(self, broken=()):
        self.broken = broken
        self.output = self.input = None

    def RawOutputStream(self, **options):
        if "output" in self.broken:
            raise RuntimeError("no default output device")
        self.output = FakeStream(**options)
        return self.output

    def RawInputStream(self, **options):
        if "input" in self.broken:
            raise RuntimeError("no default input device")
        self.input = FakeStream(**options)
        return self.input


@unittest.skipIf(av is None, "the voice extra is not installed")
class SoundCardTest(unittest.TestCase):
    def open(self, card, cancel=None):
        return (mock.patch.object(media, "_alsa_tools", return_value=False),
                mock.patch.object(media.devices, "portaudio", return_value=card),
                mock.patch.object(media.devices, "echo_canceller", return_value=cancel))

    def test_a_call_without_the_alsa_tools_opens_the_sound_card(self):
        card = FakeCard()
        cancel = media.devices.EchoCanceller(None, None)
        tools, portaudio, canceller = self.open(card, cancel)
        with tools, portaudio, canceller:
            mic, out = media.open_devices(av)
        try:
            self.assertIsInstance(mic, media.CardMic)
            self.assertIsInstance(out, media.CardSpeaker)
            # One canceller hears the speaker and cleans the microphone.
            self.assertIs(out._output._canceller, cancel)
            self.assertIs(mic._source._canceller, cancel)
        finally:
            media._release(mic, out)
        self.assertTrue(card.output.closed)
        self.assertTrue(card.input.closed)

    def test_the_speaker_is_closed_if_the_microphone_cannot_open(self):
        card = FakeCard(broken=("input",))
        tools, portaudio, canceller = self.open(card)
        with tools, portaudio, canceller:
            with self.assertRaisesRegex(audio.AudioError, "Could not open the microphone"):
                media.open_devices(av)
        self.assertTrue(card.output.closed)

    def test_a_speaker_that_cannot_open_is_not_blamed_on_the_microphone(self):
        tools, portaudio, canceller = self.open(FakeCard(broken=("output",)))
        with tools, portaudio, canceller:
            with self.assertRaisesRegex(media.MediaError, "Could not open the speaker"):
                media.open_devices(av)

    def test_a_missing_sound_card_library_says_what_to_install(self):
        with (mock.patch.object(media, "_alsa_tools", return_value=False),
              mock.patch.object(media.devices, "portaudio", return_value=None)):
            with mock.patch.object(media.sys, "platform", "win32"):
                with self.assertRaisesRegex(media.MediaError, r"muse-cli\[voice\]"):
                    media.open_devices(av)
            with mock.patch.object(media.sys, "platform", "linux"):
                with self.assertRaisesRegex(media.MediaError, "alsa-utils"):
                    media.open_devices(av)

    def test_a_local_call_opens_the_sound_card_too(self):
        card = FakeCard(broken=("input",))
        tools, portaudio, canceller = self.open(card)
        with tools, portaudio, canceller:
            with self.assertRaises(audio.AudioError):
                media.local_call()
        self.assertTrue(card.output.closed)

    def test_the_card_microphone_makes_twenty_millisecond_frames(self):
        card = FakeCard()
        track = media.CardMic(av, media.devices.Input(card))
        track._stale = False
        capture = card.input.options["callback"]
        for _ in range(4):
            capture(b"\x01\x00" * 480, 480, None, None)
        first = asyncio.run(track.recv())
        second = asyncio.run(track.recv())
        self.assertEqual((first.samples, first.sample_rate, first.pts), (960, 48000, 0))
        self.assertEqual(second.pts, 960)
        track.stop()
        self.assertTrue(card.input.closed)

    def test_what_the_card_captured_while_connecting_is_not_sent(self):
        card = FakeCard()
        track = media.CardMic(av, media.devices.Input(card))
        capture = card.input.options["callback"]
        for _ in range(50):
            capture(b"\x01\x00" * 480, 480, None, None)
        speak = threading.Timer(0.2, lambda: [capture(b"\x02\x00" * 480, 480, None, None) for _ in range(2)])
        speak.start()
        frame = asyncio.run(track.recv())
        speak.join()
        self.assertEqual(bytes(frame.planes[0])[:1920], b"\x02\x00" * 960)
        track.stop()

    def test_a_silent_card_ends_the_microphone_track(self):
        track = media.CardMic(av, media.devices.Input(FakeCard()))
        with mock.patch.object(media, "RECORDER_READ_TIMEOUT", 0.01):
            with self.assertRaises(media.MediaStreamError):
                asyncio.run(track.recv())
        self.assertTrue(track.stopped)

    def test_the_card_speaker_plays_mono_and_reports_a_lost_device(self):
        card = FakeCard()
        out = media.CardSpeaker(av, media.devices.Output(card))
        frame = av.AudioFrame(format="s16", layout="stereo", samples=960)
        frame.sample_rate = 48000
        frame.pts = 0
        frame.time_base = Fraction(1, 48000)
        frame.planes[0].update(b"\x02\x00" * 1920)
        for _ in range(10):
            out.write(frame)
        block = bytearray(960)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            card.output.options["callback"](block, 480, None, None)
            if bytes(block) == b"\x02\x00" * 480:
                break
            time.sleep(0.01)
        self.assertEqual(bytes(block), b"\x02\x00" * 480)
        self.assertFalse(out.stopped)
        card.output.options["finished_callback"]()
        self.assertTrue(out.stopped)
        out.close()


@unittest.skipIf(av is None, "the voice extra is not installed")
class ReceiveOrderTest(unittest.TestCase):
    def buffer_of(self, **options):
        async def build():
            call = media.Call(mic=Tone(), **options)
            try:
                receiver, = call.pc.getReceivers()
                return receiver._RTCRtpReceiver__jitter_buffer
            finally:
                await call.pc.close()

        with mock.patch("muse_cli.ice_tcp.use_tcp"):
            return asyncio.run(build())

    def test_an_ordered_call_plays_each_packet_as_it_arrives(self):
        # aiortc's buffer releases a frame only when the next one arrives, so
        # the end of a sentence would wait for the start of the next.
        packet = mock.Mock(_data=b"opus", timestamp=960)
        lost, frames = self.buffer_of(ice_tcp=True).add(packet)
        self.assertFalse(lost)
        self.assertEqual([(f.data, f.timestamp) for f in frames], [(b"opus", 960)])

    def test_a_datagram_call_keeps_the_reordering_buffer(self):
        self.assertEqual(self.buffer_of().capacity, 8)

@unittest.skipIf(av is None, "the voice extra is not installed")
class SpeakerTest(unittest.TestCase):
    def test_the_track_carries_the_rate_it_is_given(self):
        narrow = media.MicTrack(av)
        self.assertEqual(narrow.samples, audio.RATE // 50)
        wide = media.MicTrack(av, None, media.CALL_RATE)
        self.assertEqual(wide.samples, media.CALL_RATE // 50)
        self.assertEqual(wide.bytes, wide.samples * 2)

    def test_the_alsa_player_is_aplay(self):
        with mock.patch("muse_cli.media.shutil.which", return_value="/usr/bin/aplay"):
            self.assertEqual(media.player_command()[0], "aplay")
        with mock.patch("muse_cli.media.shutil.which", return_value=None):
            self.assertIsNone(media.player_command())

    def test_linux_with_the_alsa_tools_keeps_them(self):
        both = lambda name: f"/usr/bin/{name}" if name in ("arecord", "aplay") else None
        with mock.patch.object(media.sys, "platform", "linux"):
            with mock.patch.object(media.shutil, "which", side_effect=both):
                self.assertTrue(media._alsa_tools())
            with mock.patch.object(media.shutil, "which", return_value=None):
                self.assertFalse(media._alsa_tools())
        with (mock.patch.object(media.sys, "platform", "darwin"),
              mock.patch.object(media.shutil, "which", side_effect=both)):
            self.assertFalse(media._alsa_tools())

    def test_a_call_records_at_fullband(self):
        with (mock.patch.object(media, "_alsa_tools", return_value=True),
              mock.patch.object(media, "require_recorder", return_value=["arecord"]) as recorder,
              mock.patch.object(media, "player_command", return_value=["aplay"]),
              mock.patch.object(media._PulseEchoCancellation, "start", return_value=None),
              mock.patch.object(media, "speaker", return_value=mock.Mock()) as speaker,
              mock.patch.object(media, "start_recorder", return_value=mock.Mock())):
            media.open_devices(av)
        recorder.assert_called_once_with(media.CALL_RATE)
        speaker.assert_called_once_with(["aplay"], buffered=True)

    def test_closing_the_speaker_closes_the_pipe(self):
        proc = mock.Mock()
        media.Speaker(av, proc).close()
        proc.stdin.close.assert_called_once_with()

    def test_the_player_is_closed_if_the_recorder_cannot_start(self):
        out = mock.Mock()
        echo = mock.Mock(capture="cancelled-mic", playback="cancelled-speaker")
        with (mock.patch.object(media, "_alsa_tools", return_value=True),
              mock.patch.object(media, "require_recorder", return_value=["arecord"]),
              mock.patch.object(media, "player_command", return_value=["aplay"]),
              mock.patch.object(media._PulseEchoCancellation, "start", return_value=echo),
              mock.patch.object(media, "speaker", return_value=out),
              mock.patch.object(media, "start_recorder", side_effect=audio.AudioError("missing mic"))):
            with self.assertRaises(audio.AudioError):
                media.open_devices(av)
        out.close.assert_called_once_with()
        echo.close.assert_called_once_with()

    def test_cosmos_routes_both_devices_through_one_echo_module(self):
        commands = [mock.Mock(), mock.Mock()]
        with (mock.patch.dict(os.environ),
              mock.patch.object(media, "_alsa_tools", return_value=True),
              mock.patch.object(media, "require_recorder", return_value=["arecord"]),
              mock.patch.object(media, "player_command", return_value=["aplay"]),
              mock.patch.object(media.shutil, "which", return_value="/usr/bin/pactl"),
              mock.patch.object(media.subprocess, "check_output", return_value="pulse\n"),
              mock.patch.object(media.subprocess, "Popen", side_effect=commands) as popen,
              mock.patch.object(media, "_pactl", side_effect=["", "mic", "speakers", "37", ""]) as pactl):
            os.environ.pop("ALSA_CONFIG_PATH", None)
            mic, out = media.open_devices(av)
            try:
                module_args = pactl.call_args_list[3].args
                self.assertEqual(module_args[:4], ("load-module", "module-echo-cancel", "source_master=mic", "sink_master=speakers"))
                source, sink = (arg.split("=", 1)[1] for arg in module_args[4:6])
                self.assertEqual(popen.call_args_list[0].args[0], ["aplay", "-D", f"pulse:DEVICE={sink}"])
                self.assertEqual(popen.call_args_list[1].args[0], ["arecord", "-D", f"pulse:DEVICE={source}"])
            finally:
                media._release(mic, out)
            pactl.assert_called_with("unload-module", "37")

    def test_a_stale_echo_module_is_unloaded_first(self):
        listing = ("7\tmodule-echo-cancel\tcmodule\t"
                   "source_name=muse_aec_capture_old sink_name=muse_aec_playback_old\n"
                   "8\tmodule-echo-cancel\tcmodule\tsource_name=other\n"
                   "9\tmodule-echo-cancel\tcmodule\t"
                   "source_name=muse_aec_capture_4242_a sink_name=muse_aec_playback_4242_a\n"
                   "10\tmodule-echo-cancel\tcmodule\tsource_name=muse_aec_capture_4243_b\n")

        def fake_pactl(*args):
            if args[:2] == ("list", "short"):
                return listing
            return {"get-default-source": "mic", "get-default-sink": "speakers"}.get(args[0], "37")

        with (mock.patch.dict(os.environ),
              mock.patch.object(media.shutil, "which", return_value="/usr/bin/pactl"),
              mock.patch.object(media.subprocess, "check_output", return_value="pulse\n"),
              mock.patch.object(media.os.path, "exists", side_effect=lambda path: path == "/proc/4242"),
              mock.patch.object(media, "_pactl", side_effect=fake_pactl) as pactl):
            os.environ.pop("ALSA_CONFIG_PATH", None)
            echo = media._PulseEchoCancellation.start()
            try:
                calls = [call.args for call in pactl.call_args_list]
                self.assertIn(("unload-module", "7"), calls)
                self.assertNotIn(("unload-module", "8"), calls)
                # Process 4242 is on a call of its own; 4243 is gone.
                self.assertNotIn(("unload-module", "9"), calls)
                self.assertIn(("unload-module", "10"), calls)
                loaded = next(i for i, args in enumerate(calls)
                              if args[:2] == ("load-module", "module-echo-cancel"))
                self.assertLess(calls.index(("unload-module", "7")), loaded)
            finally:
                echo.close()

    def test_an_explicit_alsa_route_is_kept(self):
        with mock.patch.dict(os.environ, ALSA_CONFIG_PATH="/custom/alsa.conf"), \
                mock.patch.object(media, "_pactl") as pactl:
            self.assertIsNone(media._PulseEchoCancellation.start())
        pactl.assert_not_called()

    def test_a_broken_speaker_is_reported(self):
        proc = mock.Mock()
        proc.stdin.write.side_effect = BrokenPipeError
        speaker = media.Speaker(av, proc)
        frame = av.AudioFrame(format="s16", layout="stereo", samples=960)
        frame.sample_rate = 48000
        frame.pts = 0
        frame.time_base = Fraction(1, 48000)
        frame.planes[0].update(bytes(frame.planes[0].buffer_size))
        try:
            speaker.write(frame)
            deadline = time.time() + 1
            while not speaker.stopped and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(speaker.stopped)
            session = media.Session.__new__(media.Session)
            session.call = mock.Mock(mic=None, speaker=speaker, failed=False)
            session.call.pc.connectionState = "connected"
            self.assertEqual(session.failure("x"), "the speaker stopped")
        finally:
            speaker.close()

    def test_playback_writes_only_the_resampled_pcm(self):
        sink = io.BytesIO()
        flushed = threading.Event()
        proc = mock.Mock()
        proc.stdin.write.side_effect = sink.write
        proc.stdin.flush.side_effect = flushed.set
        speaker = media.Speaker(av, proc)
        frame = av.AudioFrame(format="s16", layout="stereo", samples=960)
        frame.sample_rate = 48000
        frame.pts = 0
        frame.time_base = Fraction(1, 48000)
        frame.planes[0].update(bytes(frame.planes[0].buffer_size))
        try:
            speaker.write(frame)
            self.assertTrue(flushed.wait(1))
            self.assertEqual(len(sink.getvalue()), 960 * 2)
        finally:
            speaker.close()

    def test_buffered_playback_keeps_the_device_fed_and_plays_frames_once(self):
        writes = queue.Queue()
        proc = mock.Mock()
        proc.stdin.write.side_effect = lambda pcm: writes.put(bytes(pcm))
        speaker = media.Speaker(av, proc, buffered=True)
        silence = media.devices.SILENCE
        try:
            self.assertEqual(writes.get(timeout=1), silence)
            expected = []
            for i in range(6):
                pcm = (i + 1).to_bytes(2, "little") * media.devices.BLOCK_SAMPLES
                frame = av.AudioFrame(format="s16", layout="mono", samples=960)
                frame.sample_rate = RATE
                frame.pts = i * frame.samples
                frame.time_base = Fraction(1, RATE)
                frame.planes[0].update(pcm * 2)
                speaker.write(frame)
                expected.extend((pcm, pcm))
            block = writes.get(timeout=1)
            for _ in range(30):
                if block != silence:
                    break
                block = writes.get(timeout=1)
            played = [block] + [writes.get(timeout=1) for _ in range(len(expected) - 1)]
            self.assertEqual(played, expected)
            self.assertEqual(writes.get(timeout=1), silence)
        finally:
            speaker.close()


@unittest.skipIf(av is None, "the voice extra is not installed")
class LoopbackTest(unittest.TestCase):
    """Two real peer connections on this machine: ICE, DTLS-SRTP and Opus all run."""

    def test_audio_flows_both_ways_and_closes(self):
        asyncio.run(self._loopback())

    def test_the_received_audio_reaches_the_player(self):
        asyncio.run(self._played())

    async def _played(self):
        proc = mock.Mock()
        proc.stdin = io.BytesIO()
        speaker = media.Speaker(av, proc)
        caller = media.Call(mic=Tone(440))
        muse = media.Call(mic=Tone(880), speaker=speaker)
        try:
            await caller.accept(await self._exchange(caller, muse), kind="answer")
            for _ in range(100):
                await asyncio.sleep(0.05)
                if proc.stdin.getvalue():
                    break
            data = proc.stdin.getvalue()
        finally:
            await caller.close()
            await muse.close()
        self.assertGreater(len(data), 0)

    async def _exchange(self, caller, muse):
        await muse.accept(await caller.offer(), kind="offer")
        return await muse.answer()

    async def _loopback(self):
        heard = {"caller": 0, "muse": 0}
        caller = media.Call(mic=Tone(440), sink=lambda f: heard.__setitem__("caller", heard["caller"] + 1))
        muse = media.Call(mic=Tone(880), sink=lambda f: heard.__setitem__("muse", heard["muse"] + 1))
        try:
            offer = await caller.offer()
            await muse.accept(offer, kind="offer")
            answer = await muse.answer()
            await caller.accept(answer)
            for _ in range(200):
                await asyncio.sleep(0.05)
                if heard["caller"] > 5 and heard["muse"] > 5:
                    break
            self.assertEqual(caller.pc.connectionState, "connected")
            self.assertGreater(heard["caller"], 5)
            self.assertGreater(heard["muse"], 5)
        finally:
            await caller.close()
            await muse.close()
        self.assertEqual(caller.pc.connectionState, "closed")


@unittest.skipIf(av is None, "the voice extra isn't installed")
class LocalCallTest(unittest.TestCase):
    def test_a_local_call_plays_audio_without_gaps(self):
        sink = io.BytesIO()
        out = media.Speaker(av, mock.Mock(stdin=sink))
        call = media.local_call(mic=Tone(440), out=out)
        time.sleep(1.5)
        # Closing the speaker closes the pipe it writes to.
        played = sink.getvalue()
        call.close()
        out.close()
        samples = array.array("h")
        samples.frombytes(played[48000 * 2:])  # skip the first second
        self.assertTrue(samples)
        longest = run = 0
        for v in samples:
            run = run + 1 if v == 0 else 0
            longest = max(longest, run)
        self.assertLess(longest, 2400, "audio is cut by silence gaps")

    def test_the_echo_silence_is_really_silent(self):
        # A new AudioFrame's buffer is uninitialised; a garbage gap sounds
        # like bursts of noise.
        echo = media.Echo(av)
        frame = echo._silence()
        samples = array.array("h")
        samples.frombytes(bytes(frame.planes[0])[: frame.planes[0].buffer_size])
        self.assertEqual(max(abs(v) for v in samples), 0)

    def test_the_player_is_closed_if_the_microphone_cannot_start(self):
        out = mock.Mock()
        with (mock.patch.object(media, "_alsa_tools", return_value=True),
              mock.patch.object(media, "require_recorder", return_value=["rec"]) as command,
              mock.patch.object(media, "start_recorder",
                                side_effect=audio.AudioError("no mic")) as recorder):
            with self.assertRaises(audio.AudioError):
                media.local_call(out=out)
        command.assert_called_once_with(media.CALL_RATE)
        recorder.assert_called_once_with(["rec"])
        out.close.assert_called_once_with()

    def test_a_local_call_starts_the_recorder_command(self):
        # start_recorder takes a command, not a rate.
        out = mock.Mock()
        with (mock.patch.object(media, "_alsa_tools", return_value=True),
              mock.patch.object(media, "require_recorder", return_value=["rec"]),
              mock.patch.object(audio.subprocess, "Popen", side_effect=OSError("no rec")) as popen):
            with self.assertRaises(audio.AudioError):
                media.local_call(out=out)
        self.assertEqual(popen.call_args.args[0], ["rec"])
        out.close.assert_called_once_with()

    def test_a_local_call_connects_plays_back_and_closes(self):
        call = media.local_call(mic=Tone(440), out=media.Speaker(av, mock.Mock(stdin=io.BytesIO())))
        try:
            self.assertEqual(call.caller.call.pc.connectionState, "connected")
            deadline = time.time() + 10
            while call.caller.call.received < 3 and time.time() < deadline:
                time.sleep(0.05)
            self.assertGreater(call.caller.call.received, 0)
        finally:
            call.close()
        self.assertIsNone(call.caller.call)
        self.assertIsNone(call.peer.call)
        self.assertTrue(call.caller._loop.is_closed())
        self.assertTrue(call.peer._loop.is_closed())


class SessionTest(unittest.TestCase):
    def test_a_failed_connection_reports_without_waiting(self):
        session = media.Session.__new__(media.Session)
        session.call = mock.Mock()
        session.call.pc.connectionState = "failed"
        started = time.monotonic()
        with self.assertRaises(media.MediaError):
            session.wait_connected(None, 60, "did not connect")
        self.assertLess(time.monotonic() - started, 1)

    def test_a_stopped_microphone_is_reported(self):
        session = media.Session.__new__(media.Session)
        session.call = mock.Mock(mic=mock.Mock(stopped=True), speaker=None, failed=False)
        session.call.pc.connectionState = "connected"
        self.assertEqual(session.failure("x"), "the microphone stopped")

    def test_a_failed_build_closes_its_event_loop(self):
        loops = []

        def fail():
            loops.append(asyncio.get_running_loop())
            raise ValueError("could not build the call")

        with self.assertRaisesRegex(ValueError, "could not build the call"):
            media.Session(fail)
        self.assertTrue(loops[0].is_closed())


@unittest.skipIf(av is None, "the voice extra is not installed")
class CosmosAnswerTest(unittest.TestCase):
    def test_incompatible_ice_tcp_names_the_dependency_versions(self):
        from importlib.metadata import version

        from muse_cli.ice_tcp import use_tcp

        ice = mock.Mock(spec=["iceGatherer", "_connection", "_recv"])
        ice.iceGatherer = mock.Mock(spec=["_connection"])
        with self.assertRaises(media.MediaError) as error:
            use_tcp(ice)
        self.assertIn(f"aiortc {version('aiortc')}, aioice {version('aioice')}", str(error.exception))

    def test_closing_does_not_wait_for_a_network_that_takes_nothing(self):
        from muse_cli.ice_tcp import _TcpProtocol

        async def run():
            stuck = asyncio.Event()

            async def peer(reader, writer):
                writer.transport.pause_reading()
                await stuck.wait()
                writer.transport.abort()

            server = await asyncio.start_server(peer, "127.0.0.1", 0)
            protocol = _TcpProtocol(mock.Mock(), mock.Mock())
            address = server.sockets[0].getsockname()[:2]
            await asyncio.get_running_loop().create_connection(lambda: protocol, *address)
            try:
                while not protocol.transport.get_write_buffer_size():
                    protocol.transport.write(bytes(1 << 20))
                    await asyncio.sleep(0)
                await asyncio.wait_for(protocol.close(), 5)
            finally:
                stuck.set()
                server.close()

        asyncio.run(run())

    def test_the_cosmos_answer_connects_and_carries_audio(self):
        asyncio.run(self._call_over_tcp())

    async def _call_over_tcp(self):
        from aiortc import RTCSessionDescription
        from aiortc.sdp import SessionDescription

        loop = asyncio.get_running_loop()
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind(("127.0.0.1", 0))
        udp.setblocking(False)
        relay_closed = asyncio.Event()

        async def relay(reader, writer):
            async def send_to_tcp():
                while True:
                    data = await loop.sock_recv(udp, 65535)
                    writer.write(len(data).to_bytes(2, "big") + data)
                    await writer.drain()

            sender = asyncio.create_task(send_to_tcp())
            try:
                while True:
                    header = await reader.readexactly(2)
                    data = await reader.readexactly(int.from_bytes(header, "big"))
                    await loop.sock_sendall(udp, data)
            except (asyncio.IncompleteReadError, ConnectionResetError):
                pass
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
                writer.close()
                with suppress(ConnectionResetError):
                    await writer.wait_closed()
                relay_closed.set()

        server = await asyncio.start_server(relay, "127.0.0.1", 0)
        caller = media.Call(mic=Tone(440), ice_tcp=True)
        peer = media.Call(mic=Tone(880))
        try:
            offer = await caller.offer(opus_payload_type=voice_call.COSMOS_OPUS_PT)
            offer_profile = SessionDescription.parse(offer).media[0].profile
            self.assertEqual(offer_profile, media.ICE_TCP_PROFILE)
            # The relay presents a UDP candidate to the unmodified aiortc peer.
            relay_candidate = f"a=candidate:1 1 udp 2122260224 127.0.0.1 {udp.getsockname()[1]} typ host"
            udp_offer = offer.replace(offer_profile, "UDP/TLS/RTP/SAVPF")
            udp_offer = udp_offer.replace("a=end-of-candidates", relay_candidate + "\r\na=end-of-candidates")
            await peer.accept(udp_offer, kind="offer")
            answer = (await peer.pc.createAnswer()).sdp.replace("a=setup:active", "a=setup:passive")
            with mock.patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"]):
                await peer.pc.setLocalDescription(RTCSessionDescription(answer, "answer"))
            remote = SessionDescription.parse(peer.pc.localDescription.sdp).media[0]
            candidate = remote.ice_candidates[0]
            fingerprint = next(f.value for f in remote.dtls.fingerprints if f.algorithm == "sha-256")
            udp.connect((candidate.ip, candidate.port))
            endpoint = {"ip4": "127.0.0.1", "port": server.sockets[0].getsockname()[1]}
            identity = {"server_ufrag": remote.ice.usernameFragment,
                        "server_ice_pwd": remote.ice.password, "fingerprint": fingerprint}
            sdp = voice_call.remote_sdp(endpoint, {}, identity)
            self.assertEqual(SessionDescription.parse(sdp).media[0].profile, offer_profile)
            await caller.accept(sdp)
            deadline = loop.time() + 5
            while loop.time() < deadline and not (caller.received and peer.received):
                await asyncio.sleep(0.05)
            self.assertEqual(caller.pc.connectionState, "connected")
            self.assertGreater(caller.received, 0)
            self.assertGreater(peer.received, 0)
            await caller.close()
            await asyncio.wait_for(relay_closed.wait(), 2)
        finally:
            await caller.close()
            await peer.close()
            server.close()
            await server.wait_closed()
            udp.close()


@unittest.skipIf(av is None, "the voice extra is not installed")
class JitterTest(unittest.TestCase):
    def test_audio_starts_within_two_frames_and_recovers_from_packet_loss(self):
        from aiortc.rtp import RtpPacket

        caller = media.Session(lambda: media.Call(mic=Tone(440)))
        try:
            receiver, = caller.call.pc.getReceivers()
            buffer = receiver._RTCRtpReceiver__jitter_buffer
            release_times = []
            timestamps = []
            for tick in range(40):
                if tick in (8, 20):  # 8 arrives 60 ms late, 20 never arrives.
                    continue
                for sequence in (tick, 8) if tick == 11 else (tick,):
                    packet = RtpPacket(sequence_number=sequence, timestamp=sequence * 960)
                    packet._data = b"opus"
                    _, frames = buffer.add(packet)
                    if frames:
                        release_times.append(tick * 20)
                        timestamps.extend(frame.timestamp for frame in frames)
            self.assertIn(8 * 960, timestamps)
            self.assertNotIn(20 * 960, timestamps)
            self.assertIn(30 * 960, timestamps)
            self.assertEqual(timestamps, sorted(set(timestamps)))
            self.assertLessEqual(release_times[0], 40)
            self.assertLessEqual(max(b - a for a, b in zip(release_times, release_times[1:])), 140)
        finally:
            caller.close()


class ServerIdentityTest(unittest.TestCase):
    def test_the_passive_identity_is_usable(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization

        ident = media.server_identity()
        cert = x509.load_pem_x509_certificate(ident["server_public_key"].encode())
        key = serialization.load_pem_private_key(ident["server_private_key"].encode(), password=None)
        self.assertEqual(cert.public_key().public_numbers(), key.public_key().public_numbers())
        self.assertEqual(cert.fingerprint(hashes.SHA256()).hex(":").upper(), ident["fingerprint"])


if __name__ == "__main__":
    unittest.main()
