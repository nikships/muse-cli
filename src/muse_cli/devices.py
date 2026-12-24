"""The sound card for a voice call.

PortAudio opens the default microphone and speaker inside this process. Muse's
voice waits in a short playout buffer that the card drains at its own pace,
and WebRTC's audio processing takes that same voice back out of the
microphone, so a call works on laptop speakers.

Both libraries come with the voice extra, so nothing is imported at module load.
"""
import collections
import logging
import queue
import threading
import time
from contextlib import suppress

from .audio import SAMPLE_BYTES, AudioError

RATE = 48000
# WebRTC's audio processing works on 10 ms, so both streams run in blocks of it.
BLOCK_SAMPLES = RATE // 100
BLOCK = BLOCK_SAMPLES * SAMPLE_BYTES
SILENCE = bytes(BLOCK)
log = logging.getLogger(__name__)


def portaudio():
    """The PortAudio binding, or None when this machine has none."""
    try:
        import sounddevice
    except (ImportError, OSError):  # OSError: the binding is there, the library is not
        return None
    return sounddevice


class Playout:
    """Audio waiting for the sound card.

    Muse's voice arrives in bursts and stops between sentences, while the card
    takes 10 ms at a time without fail. After running dry the buffer holds back
    until `prefill` samples are in, so a late burst costs one short pause
    rather than a gap in every block.

    The delay follows the network. Running dry in the middle of a sentence
    means the audio was late, so the next start waits that much longer plus
    one more burst, up to `most`. Each pause that Muse makes herself eases it
    back toward `prefill`.
    """

    EASE = RATE // 100 * SAMPLE_BYTES
    # Muse's audio arrives 40 ms at a time.
    BURST = RATE * 40 // 1000 * SAMPLE_BYTES
    SHORT_REPLY_WAIT = 0.24

    def __init__(self, prefill=RATE * 120 // 1000, most=RATE // 2, limit=RATE * 2, clock=time.monotonic):
        self._least = self._prefill = prefill * SAMPLE_BYTES
        self._most = most * SAMPLE_BYTES
        self._limit = limit * SAMPLE_BYTES
        self._clock = clock
        self._lock = threading.Lock()
        self._data = bytearray()
        self._filling = True
        self._fill_started = None
        self._dry_at = None

    def push(self, pcm, continues=False):
        """Queue audio. `continues` says it follows the last without a pause at the sender."""
        with self._lock:
            if self._dry_at is not None:
                if continues:
                    late = int((self._clock() - self._dry_at) * RATE) * SAMPLE_BYTES
                    self._prefill = min(self._prefill + late + self.BURST, self._most)
                else:
                    self._prefill = max(self._prefill - self.EASE, self._least)
                self._dry_at = None
            if pcm and not self._data:
                self._fill_started = self._clock()
            self._data += pcm
            if len(self._data) > self._limit:
                # The card fell far behind: skip ahead rather than lag for good.
                del self._data[:len(self._data) - self._prefill]

    def pull(self, size):
        """Exactly `size` bytes: audio when it is ready, silence when it is not."""
        with self._lock:
            data = self._data
            if self._filling:
                if not data:
                    return bytes(size)
                # Short replies and sentence tails may never reach the prefill.
                if len(data) < self._prefill:
                    wait = min(self._prefill / (RATE * SAMPLE_BYTES), self.SHORT_REPLY_WAIT)
                    if self._clock() - self._fill_started < wait:
                        return bytes(size)
                self._filling = False
            if len(data) <= size:
                self._filling = True
                self._dry_at = self._clock()
                out = bytes(data) + bytes(size - len(data))
                data.clear()
                return out
            out = bytes(data[:size])
            del data[:size]
            return out


class EchoCanceller:
    """Takes what the speaker plays back out of what the microphone hears."""

    def __init__(self, processor, numpy):
        self._processor = processor
        self._np = numpy
        self._played = collections.deque()

    def played(self, pcm):
        """The speaker's side: each block, as the card takes it."""
        self._played.append(pcm)

    def reference(self):
        """The microphone's side: what was playing when a block was captured."""
        played = self._played
        # The canceller looks for an echo after its reference. A backlog would
        # hand it the reference late, so only the newest blocks are kept.
        while len(played) > 2:
            played.popleft()
        return played.popleft() if played else SILENCE

    def clean(self, heard, reference):
        np = self._np
        return self._processor.process(np.frombuffer(heard, np.int16),
                                       np.frombuffer(reference, np.int16)).tobytes()


def echo_canceller():
    """WebRTC's echo canceller, or None when it isn't installed."""
    try:
        import numpy
        from pywebrtc_audio import AudioProcessor

        return EchoCanceller(AudioProcessor(sample_rate=RATE, num_channels=1, echo_cancellation=True,
                                            noise_suppression=True, high_pass_filter=True), numpy)
    except Exception:
        log.warning("Echo cancellation is unavailable for this call; use headphones.")
        return None


class _Stream:
    """One direction of the card. `stopped` turns true if the device goes away."""

    def __init__(self, open_stream, what):
        self.stopped = False
        self._closed = False
        stream = None
        try:
            stream = open_stream(samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK_SAMPLES,
                                 callback=self._callback, finished_callback=self._finished)
            stream.start()
        except Exception as e:
            if stream is not None:
                with suppress(Exception):
                    stream.close()
            raise AudioError(f"Could not open the {what}: {e}") from None
        self._stream = stream

    def _finished(self):
        if not self._closed:
            self.stopped = True

    def close(self):
        if self._closed:
            return
        self._closed = True
        with suppress(Exception):
            self._stream.abort()
        with suppress(Exception):
            self._stream.close()


class Output(_Stream):
    """The default speaker."""

    def __init__(self, sd, canceller=None):
        self._playout = Playout()
        self._canceller = canceller
        super().__init__(sd.RawOutputStream, "speaker")

    def write(self, pcm, continues=False):
        self._playout.push(pcm, continues)

    def _callback(self, outdata, frames, when, status):
        data = self._playout.pull(len(outdata))
        outdata[:] = data
        if self._canceller is not None:
            self._canceller.played(data)


class Input(_Stream):
    """The default microphone, with the speaker's echo taken out."""

    def __init__(self, sd, canceller=None):
        self._canceller = canceller
        self._blocks = queue.Queue(maxsize=50)
        super().__init__(sd.RawInputStream, "microphone")

    def _callback(self, indata, frames, when, status):
        heard = bytes(indata)
        reference = self._canceller.reference() if self._canceller is not None else None
        with suppress(queue.Full):
            self._blocks.put_nowait((heard, reference))

    def discard(self):
        """Forget what was captured before anyone was listening."""
        with suppress(queue.Empty):
            while True:
                self._blocks.get_nowait()

    def read(self, size, timeout):
        """`size` bytes from the microphone, or fewer once the card stops delivering."""
        data = bytearray()
        deadline = time.monotonic() + timeout
        while len(data) < size and not self.stopped:
            try:
                heard, reference = self._blocks.get(timeout=max(deadline - time.monotonic(), 0))
            except queue.Empty:
                break
            if reference is not None:
                heard = self._canceller.clean(heard, reference)
            data += heard
        return bytes(data)
