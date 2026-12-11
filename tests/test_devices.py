import sys
import unittest
from unittest import mock

from muse_cli import audio, devices

try:
    import numpy
except ImportError:
    numpy = None

BLOCK = devices.BLOCK


def tone(blocks, value=1):
    return value.to_bytes(2, "little", signed=True) * (devices.BLOCK_SAMPLES * blocks)


class FakeStream:
    def __init__(self, **options):
        self.options = options
        self.started = self.aborted = self.closed = False

    def start(self):
        self.started = True

    def abort(self):
        self.aborted = True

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


class PortAudioTest(unittest.TestCase):
    def test_a_machine_without_the_binding_has_no_card(self):
        with mock.patch.dict(sys.modules, {"sounddevice": None}):
            self.assertIsNone(devices.portaudio())

    def test_a_machine_without_the_library_has_no_card(self):
        # sounddevice raises OSError on import when PortAudio itself is absent.
        real_import = __import__

        def fake_import(name, *args, **kwargs):
            if name == "sounddevice":
                raise OSError("PortAudio library not found")
            return real_import(name, *args, **kwargs)

        with mock.patch.dict(sys.modules), mock.patch("builtins.__import__", side_effect=fake_import):
            sys.modules.pop("sounddevice", None)
            self.assertIsNone(devices.portaudio())


class PlayoutTest(unittest.TestCase):
    def test_it_is_silent_until_enough_has_arrived(self):
        playout = devices.Playout(prefill=devices.BLOCK_SAMPLES * 4)
        playout.push(tone(3))
        self.assertEqual(playout.pull(BLOCK), devices.SILENCE)
        playout.push(tone(1))
        self.assertEqual(playout.pull(BLOCK), tone(1))

    def test_a_reply_shorter_than_the_prefill_still_plays(self):
        now = [0.0]
        playout = devices.Playout(prefill=devices.BLOCK_SAMPLES * 4, clock=lambda: now[0])
        playout.push(tone(4))
        for _ in range(4):
            playout.pull(BLOCK)
        # A late sentence tail raises the target to 500 ms, but must still play.
        now[0] = 0.5
        playout.push(tone(1, value=7), continues=True)
        now[0] = 0.73
        self.assertEqual(playout.pull(BLOCK), devices.SILENCE)
        now[0] = 0.75
        self.assertEqual(playout.pull(BLOCK), tone(1, value=7))
        self.assertEqual(playout.pull(BLOCK), devices.SILENCE)

    def test_it_plays_everything_it_was_given_then_waits_again(self):
        playout = devices.Playout(prefill=devices.BLOCK_SAMPLES * 2)
        playout.push(tone(2) + tone(1, value=7)[:BLOCK // 2])
        self.assertEqual(playout.pull(BLOCK), tone(1))
        self.assertEqual(playout.pull(BLOCK), tone(1))
        # The last half block goes out padded with silence, not dropped.
        self.assertEqual(playout.pull(BLOCK), tone(1, value=7)[:BLOCK // 2] + bytes(BLOCK // 2))
        # Dry: one block is not enough to start again, two are.
        playout.push(tone(1, value=3))
        self.assertEqual(playout.pull(BLOCK), devices.SILENCE)
        playout.push(tone(1, value=3))
        self.assertEqual(playout.pull(BLOCK), tone(1, value=3))

    def test_a_burst_does_not_break_up_speech(self):
        # Two frames every 40 ms, the way Muse's voice arrives, against a card
        # that takes a block every 10 ms.
        playout = devices.Playout()
        played = bytearray()
        for tick in range(200):
            if tick % 4 == 0:
                playout.push(tone(4))
            played += playout.pull(BLOCK)
        speech = bytes(played).lstrip(b"\x00")
        self.assertGreater(len(speech), 150 * BLOCK)
        self.assertNotIn(devices.SILENCE, speech)

    def test_audio_that_arrives_late_mid_sentence_lengthens_the_wait(self):
        now = [0.0]
        playout = devices.Playout(prefill=devices.BLOCK_SAMPLES * 2, clock=lambda: now[0])
        playout.push(tone(2))
        playout.pull(BLOCK)
        playout.pull(BLOCK)  # dry, and the sentence is not over
        now[0] = 0.05
        playout.push(tone(2), continues=True)
        # 50 ms late: the wait grows by that and one 40 ms burst, to eleven blocks.
        self.assertEqual(playout.pull(BLOCK), devices.SILENCE)
        playout.push(tone(8), continues=True)
        self.assertEqual(playout.pull(BLOCK), devices.SILENCE)
        playout.push(tone(1), continues=True)
        self.assertEqual(playout.pull(BLOCK), tone(1))

    def test_the_wait_never_grows_past_its_ceiling(self):
        now = [0.0]
        playout = devices.Playout(prefill=devices.BLOCK_SAMPLES * 2, most=devices.BLOCK_SAMPLES * 3,
                                  clock=lambda: now[0])
        playout.push(tone(2))
        playout.pull(BLOCK)
        playout.pull(BLOCK)
        now[0] = 5.0
        playout.push(tone(3), continues=True)
        self.assertEqual(playout.pull(BLOCK), tone(1))

    def test_a_pause_by_muse_herself_eases_the_wait_back(self):
        now = [0.0]
        playout = devices.Playout(prefill=devices.BLOCK_SAMPLES * 2, clock=lambda: now[0])
        playout.push(tone(2))
        playout.pull(BLOCK)
        playout.pull(BLOCK)
        now[0] = 0.02
        playout.push(tone(8), continues=True)  # late by 20 ms: the wait is eight blocks
        for _ in range(8):
            playout.pull(BLOCK)
        # Six sentences later it is back to two blocks.
        for _ in range(6):
            playout.push(tone(8))
            for _ in range(8):
                playout.pull(BLOCK)
        playout.push(tone(2))
        self.assertEqual(playout.pull(BLOCK), tone(1))
    def test_a_stalled_card_skips_ahead_instead_of_lagging(self):
        playout = devices.Playout(prefill=devices.BLOCK_SAMPLES * 2, limit=devices.BLOCK_SAMPLES * 10)
        playout.push(tone(10, value=1))
        playout.push(tone(1, value=2))
        self.assertEqual(playout.pull(BLOCK), tone(1, value=1))
        self.assertEqual(playout.pull(BLOCK), tone(1, value=2))


class EchoCancellerTest(unittest.TestCase):
    def test_a_quiet_speaker_is_a_silent_reference(self):
        self.assertEqual(devices.EchoCanceller(None, None).reference(), devices.SILENCE)

    def test_the_reference_is_what_just_played(self):
        cancel = devices.EchoCanceller(None, None)
        for value in (1, 2, 3, 4):
            cancel.played(tone(1, value))
        # A backlog would reach the canceller after its own echo.
        self.assertEqual(cancel.reference(), tone(1, 3))
        self.assertEqual(cancel.reference(), tone(1, 4))
        self.assertEqual(cancel.reference(), devices.SILENCE)

    def test_the_microphone_is_cleaned_against_the_reference(self):
        if numpy is None:
            self.skipTest("numpy is not installed")
        processor = mock.Mock()
        processor.process.side_effect = lambda heard, reference: heard - reference
        cancel = devices.EchoCanceller(processor, numpy)
        self.assertEqual(cancel.clean(tone(1, 5), tone(1, 2)), tone(1, 3))

    def test_a_missing_canceller_is_not_an_error(self):
        with mock.patch.dict(sys.modules, {"pywebrtc_audio": None}), self.assertLogs(devices.log, "WARNING"):
            self.assertIsNone(devices.echo_canceller())


class OutputTest(unittest.TestCase):
    def test_the_card_is_opened_for_ten_millisecond_mono_blocks(self):
        card = FakeCard()
        devices.Output(card)
        self.assertTrue(card.output.started)
        self.assertEqual(card.output.options["samplerate"], 48000)
        self.assertEqual(card.output.options["channels"], 1)
        self.assertEqual(card.output.options["dtype"], "int16")
        self.assertEqual(card.output.options["blocksize"], 480)

    def test_the_card_gets_audio_and_the_canceller_hears_the_same(self):
        card = FakeCard()
        cancel = devices.EchoCanceller(None, None)
        out = devices.Output(card, cancel)
        out.write(tone(20, value=9))
        block = bytearray(BLOCK)
        card.output.options["callback"](block, devices.BLOCK_SAMPLES, None, None)
        self.assertEqual(bytes(block), tone(1, value=9))
        self.assertEqual(cancel.reference(), tone(1, value=9))

    def test_with_nothing_to_play_the_card_gets_silence(self):
        card = FakeCard()
        devices.Output(card)
        block = bytearray(b"\x55" * BLOCK)
        card.output.options["callback"](block, devices.BLOCK_SAMPLES, None, None)
        self.assertEqual(bytes(block), devices.SILENCE)

    def test_a_device_that_goes_away_is_reported(self):
        card = FakeCard()
        out = devices.Output(card)
        self.assertFalse(out.stopped)
        card.output.options["finished_callback"]()
        self.assertTrue(out.stopped)

    def test_closing_is_not_a_failure(self):
        card = FakeCard()
        out = devices.Output(card)
        out.close()
        card.output.options["finished_callback"]()
        self.assertFalse(out.stopped)
        self.assertTrue(card.output.aborted)
        self.assertTrue(card.output.closed)

    def test_a_speaker_that_cannot_open_says_so(self):
        with self.assertRaisesRegex(audio.AudioError, "Could not open the speaker: no default output device"):
            devices.Output(FakeCard(broken=("output",)))


class InputTest(unittest.TestCase):
    def test_reading_joins_blocks_into_what_was_asked_for(self):
        card = FakeCard()
        mic = devices.Input(card)
        capture = card.input.options["callback"]
        capture(tone(1, 1), devices.BLOCK_SAMPLES, None, None)
        capture(tone(1, 2), devices.BLOCK_SAMPLES, None, None)
        self.assertEqual(mic.read(2 * BLOCK, 1), tone(1, 1) + tone(1, 2))

    def test_each_block_is_cleaned_against_what_was_playing_then(self):
        cancel = devices.EchoCanceller(None, None)
        cancel.clean = lambda heard, reference: reference
        card = FakeCard()
        mic = devices.Input(card, cancel)
        capture = card.input.options["callback"]
        cancel.played(tone(1, 7))
        capture(tone(1, 1), devices.BLOCK_SAMPLES, None, None)
        # Played after the capture: it belongs to the next block.
        cancel.played(tone(1, 8))
        capture(tone(1, 1), devices.BLOCK_SAMPLES, None, None)
        self.assertEqual(mic.read(2 * BLOCK, 1), tone(1, 7) + tone(1, 8))

    def test_a_card_that_stops_delivering_reads_short(self):
        card = FakeCard()
        mic = devices.Input(card)
        card.input.options["callback"](tone(1), devices.BLOCK_SAMPLES, None, None)
        self.assertEqual(mic.read(2 * BLOCK, 0.01), tone(1))

    def test_a_microphone_that_cannot_open_says_so(self):
        with self.assertRaisesRegex(audio.AudioError, "Could not open the microphone: no default input device"):
            devices.Input(FakeCard(broken=("input",)))


if __name__ == "__main__":
    unittest.main()
