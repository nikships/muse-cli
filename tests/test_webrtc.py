import asyncio
import array
import io
import math
import sys
import time
import unittest
from fractions import Fraction
from unittest import mock

from muse_cli import media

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


@unittest.skipIf(av is None, "the voice extra is not installed")
class MicTrackTest(unittest.TestCase):
    def test_pcm_is_cut_into_twenty_millisecond_frames(self):
        proc = mock.Mock()
        proc.stdout = io.BytesIO(b"\x01\x00" * 640)  # 40 ms of 16 kHz mono
        track = media.MicTrack(av, proc)
        first = asyncio.run(track.recv())
        second = asyncio.run(track.recv())
        self.assertEqual(first.samples, 320)
        self.assertEqual(first.sample_rate, 16000)
        self.assertEqual(first.pts, 0)
        self.assertEqual(second.pts, 320)

    def test_a_finished_recorder_ends_the_track(self):
        proc = mock.Mock()
        proc.stdout = io.BytesIO(b"\x00\x00" * 100)
        track = media.MicTrack(av, proc)
        with self.assertRaises(media.MediaStreamError):
            asyncio.run(track.recv())
        proc.terminate.assert_not_called()


@unittest.skipIf(av is None, "the voice extra is not installed")
class SpeakerTest(unittest.TestCase):
    def test_the_player_prefers_aplay_then_ffplay(self):
        only = lambda name: (lambda n: f"/usr/bin/{n}" if n == name else None)
        with mock.patch("muse_cli.media.shutil.which", side_effect=only("aplay")):
            self.assertEqual(media.player_command()[0], "aplay")
        with mock.patch("muse_cli.media.shutil.which", side_effect=only("ffplay")):
            self.assertEqual(media.player_command()[0], "ffplay")
        with mock.patch("muse_cli.media.shutil.which", return_value=None):
            self.assertIsNone(media.player_command())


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
        finally:
            await caller.close()
            await muse.close()
        self.assertGreater(len(proc.stdin.getvalue()), 0)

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
        call.close()
        out.close()
        samples = array.array("h")
        samples.frombytes(sink.getvalue()[48000 * 2:])  # skip the first second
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


class ServerIdentityTest(unittest.TestCase):
    def test_the_passive_identity_is_usable(self):
        ident = media.server_identity()
        self.assertRegex(ident["fingerprint"], r"^([0-9A-F]{2}:){31}[0-9A-F]{2}$")
        self.assertIn("PRIVATE KEY", ident["private_key"])
        self.assertTrue(ident["public_key"])


if __name__ == "__main__":
    unittest.main()
