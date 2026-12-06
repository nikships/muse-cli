"""Microphone capture for voice calls.

Dictation records the same raw stream and will import these entry points when
the two features meet; keeping them here means only one module knows how to
start, describe and reap a recorder.
"""
import shutil
import subprocess
import sys
from contextlib import suppress

RATE = 16000
SAMPLE_BYTES = 2


class AudioError(RuntimeError):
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


def microphone_error(message):
    if sys.platform == "darwin":
        return (f"{message} Check the input device and allow microphone access for your terminal "
                "in System Settings → Privacy & Security → Microphone.")
    return message


def require_recorder():
    """The recorder command, or an error naming what to install."""
    cmd = recorder_command()
    if not cmd:
        if sys.platform == "darwin":
            raise AudioError("No microphone recorder found. Install ffmpeg with AVFoundation support.")
        if sys.platform == "linux":
            raise AudioError("No microphone recorder found. Install arecord (alsa-utils) or ffmpeg with ALSA support.")
        raise AudioError("Microphone recording is supported on macOS and Linux.")
    return cmd


def start_recorder(command=None):
    try:
        return subprocess.Popen(command if command is not None else require_recorder(),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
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
        proc.wait()
