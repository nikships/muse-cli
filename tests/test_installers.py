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


if __name__ == "__main__":
    unittest.main()
