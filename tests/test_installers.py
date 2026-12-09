import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from muse_cli import tui

ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = ROOT / "install.sh"
INSTALL_PS1 = ROOT / "install.ps1"
MIN_BUN = ".".join(str(n) for n in tui.MIN_BUN)


class InstallerTest(unittest.TestCase):
    def test_min_bun_matches_launcher(self):
        self.assertIn(f'MIN_BUN="{MIN_BUN}"', INSTALL_SH.read_text())
        self.assertIn(f"$MinBun = [version]'{MIN_BUN}'", INSTALL_PS1.read_text())

    def test_ps1_is_ascii(self):
        # Windows PowerShell 5.1 decodes BOM-less scripts with the legacy code page.
        INSTALL_PS1.read_bytes().decode("ascii")

    @unittest.skipUnless(shutil.which("bash") and os.name != "nt", "needs bash")
    def test_bun_version_check(self):
        body = re.search(r"^bun_ok\(\) \{\n.*?^\}\n", INSTALL_SH.read_text(), re.S | re.M)
        self.assertIsNotNone(body)
        cases = {
            MIN_BUN: True, "1.3.15": True, "1.4.0": True, "2.0.0": True,
            "1.10.0": True, f"{MIN_BUN}-canary.1": True,
            "1.3.13": False, "1.2.99": False, "0.9.20": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "bun"
            for version, ok in cases.items():
                fake.write_text(f"#!/bin/sh\necho {version}\n")
                fake.chmod(0o755)
                script = f'MIN_BUN="{MIN_BUN}"\n{body.group(0)}bun_ok "{fake}"\n'
                r = subprocess.run(["bash", "-c", script], capture_output=True)
                self.assertEqual(r.returncode == 0, ok, version)

    @unittest.skipUnless(shutil.which("bash") and os.name != "nt", "needs bash")
    def test_git_bash_hands_off_to_install_ps1(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            stubs = tmp / "stubs"
            stubs.mkdir()
            log = tmp / "log"
            for name, body in {
                "uname": "echo MINGW64_NT-10.0",
                "powershell.exe": f'echo "powershell $*" >> "{log}"; cat "${{@: -1}}" >> "{log}"',
                "curl": f'echo "curl $*" >> "{log}"\n'
                        'while [ $# -gt 0 ]; do [ "$1" = -o ] && echo "downloaded ps1" > "$2"; shift; done',
            }.items():
                (stubs / name).write_text(f"#!/bin/bash\n{body}\n")
                (stubs / name).chmod(0o755)
            work = tmp / "work"
            work.mkdir()
            # A piped install must not run an unrelated install.ps1 in the cwd.
            (work / "install.ps1").write_text("unrelated\n")
            env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp),
                   "MUSE_CLI_RAW": "https://example.test/raw"}
            piped = subprocess.run(["bash", "-c", f'cat "{INSTALL_SH}" | bash'],
                                   cwd=work, env=env, capture_output=True, text=True)
            self.assertEqual(piped.returncode, 0, piped.stderr)
            out = log.read_text()
            self.assertIn("curl -fsSL https://example.test/raw/install.ps1 -o ", out)
            self.assertIn("downloaded ps1", out)
            self.assertNotIn("unrelated", out)

            log.unlink()
            local = subprocess.run(["bash", str(INSTALL_SH)], cwd=work, env=env,
                                   capture_output=True, text=True)
            self.assertEqual(local.returncode, 0, local.stderr)
            out = log.read_text()
            self.assertNotIn("curl", out)
            self.assertIn(f"-File {INSTALL_PS1}", out)


if __name__ == "__main__":
    unittest.main()
