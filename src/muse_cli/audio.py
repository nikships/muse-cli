"""Microphone capture for voice calls.

Dictation records the same raw stream and will import these entry points when
the two features meet; keeping them here means only one module knows how to
start, describe and reap a recorder.
"""
import logging
import shutil
import subprocess
import sys
from contextlib import suppress

RATE = 16000
SAMPLE_BYTES = 2
log = logging.getLogger(__name__)


class AudioError(RuntimeError):
    pass


def recorder_command(rate=RATE):
    """A raw mono s16le recorder at `rate`, using what the machine already has."""
    if sys.platform == "linux" and shutil.which("arecord"):
        # ALSA's defaults buffer half a second; a call needs its audio sooner.
        return ["arecord", "-q", "-f", "S16_LE", "-r", str(rate), "-c", "1", "-t", "raw",
                "--period-time=20000", "--buffer-time=100000"]
    if sys.platform in ("darwin", "linux") and shutil.which("ffmpeg"):
        backend, device = ("avfoundation", "none:default") if sys.platform == "darwin" else ("alsa", "default")
        return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", backend, "-i", device,
                "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"]
    return None


def microphone_error(message):
    if sys.platform == "darwin":
        return (f"{message} Check the input device and allow microphone access for your terminal "
                "in System Settings → Privacy & Security → Microphone.")
    return message


def require_recorder(rate=RATE):
    """The recorder command, or an error naming what to install."""
    cmd = recorder_command(rate)
    if not cmd:
        if sys.platform == "darwin":
            raise AudioError("No microphone recorder found. Install ffmpeg with AVFoundation support.")
        if sys.platform == "linux":
            raise AudioError("No microphone recorder found. Install arecord (alsa-utils) or ffmpeg with ALSA support.")
        raise AudioError("Microphone recording is supported on macOS and Linux.")
    return cmd


def start_recorder(command=None):
    try:
        # Silence the recorder's own chatter: a device interrupted on hang-up
        # prints ALSA warnings straight into the bridge's log.
        return subprocess.Popen(command if command is not None else require_recorder(),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
    except OSError as e:
        raise AudioError(f"Could not start the microphone: {e}") from None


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
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            log.warning("The audio process did not exit after it was killed.")
