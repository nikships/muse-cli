"""Add the voice extra to this install the first time a call needs it.

The base install leaves the WebRTC stack out: its compiled packages are large
and not built for every platform. A call that finds them missing installs them
next to the running package and carries on.
"""
import importlib.util
import logging
import shutil
import subprocess
import sys
import tempfile
import time

from . import __version__

INSTALL_TIMEOUT = 600
MANUAL = "Install it yourself: pip install 'muse-cli[voice]'."
log = logging.getLogger(__name__)


class InstallError(RuntimeError):
    pass


def install_argv():
    """The command that adds the voice packages to this environment, or None."""
    # Pinned to the running version, so the package in use is left alone and
    # only what it is missing gets installed.
    spec = f"muse-cli[voice]=={__version__}"
    if importlib.util.find_spec("pip") is not None:
        return [sys.executable, "-m", "pip", "install", "--quiet", spec]
    if shutil.which("uv"):
        # A uv tool environment has no pip of its own.
        return ["uv", "pip", "install", "--quiet", "--python", sys.executable, spec]
    return None


def install_voice(stop=None):
    """Install the voice packages. Returns early, unfinished, once `stop` is set."""
    if sys.version_info < (3, 11):
        raise InstallError("Voice calls need Python 3.11 or newer, and this install runs on "
                           f"{sys.version_info.major}.{sys.version_info.minor}.")
    argv = install_argv()
    if argv is None:
        raise InstallError(f"Voice call support is not installed, and neither pip nor uv was found. {MANUAL}")
    log.info("Installing voice call support: %s", " ".join(argv))
    with tempfile.TemporaryFile(mode="w+") as errors:
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors)
        except OSError as e:
            raise InstallError(f"Could not install voice call support: {e}. {MANUAL}") from None
        deadline = time.monotonic() + INSTALL_TIMEOUT
        while proc.poll() is None:
            stopped = stop is not None and stop.is_set()
            if stopped or time.monotonic() > deadline:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                if stopped:
                    return
                raise InstallError(f"Installing voice call support took too long. {MANUAL}")
            time.sleep(0.1)
        if proc.returncode != 0:
            errors.seek(0)
            lines = [line.strip() for line in errors.read().splitlines() if line.strip()]
            log.warning("Installing voice call support failed: %s", " | ".join(lines[-5:]))
            reason = lines[-1][:200] if lines else f"exit code {proc.returncode}"
            raise InstallError(f"Could not install voice call support: {reason}. {MANUAL}")
