"""scripts/deploy_cerbo.sh: syntax, and a --dry-run (no network) shows the
deploy uses only local files with this vessel's settings."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy_cerbo.sh"


class TestDeployScript(unittest.TestCase):
    def test_bash_syntax(self):
        subprocess.run(["bash", "-n", str(SCRIPT)], check=True)

    def test_dry_run_plan(self):
        out = subprocess.run(
            [str(SCRIPT), "--dry-run", "--skip-tests", "--yes", "--pass-file", ""],
            check=True, capture_output=True, text=True, cwd=ROOT,
        ).stdout
        self.assertIn("bridge.py hash matches", out)
        self.assertIn("[dry-run] ssh root@venus.local", out)
        # The installer must not fall back to GitHub for a missing file.
        self.assertIn("RAW_BASE='file:///nonexistent-local-deploy-only'", out)
        self.assertIn("CAN_USB_SERIAL='0025003C5457530220383638'", out)
        self.assertIn("SWITCH_BILGE_AUTO_RESTORE='1'", out)
        self.assertIn("/data/scheiber-gx-backups", out)
        self.assertNotIn("__pycache__/", out)

    def test_refuses_while_victron_generator_run_is_active(self):
        """The installer restarts the bridge: refuse while Victron has a run."""
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "ssh"
            # Master/control connections succeed; the generator check reports
            # an active run (exit 3); the backup, the next step, fails so the
            # override case ends there.
            fake.write_text(
                "#!/bin/bash\n"
                "for a in \"$@\"; do case \"$a\" in -fN|-O) exit 0 ;; esac; done\n"
                "case \"${@: -1}\" in\n"
                "  *ManualStart*) echo 'generator: bridge state OFF_IDLE, genset /Start=1'; exit 3 ;;\n"
                "  *backup-*) echo 'BACKUP STEP'; exit 2 ;;\n"
                "esac\n"
                "exit 0\n"
            )
            fake.chmod(0o755)
            env = dict(os.environ, PATH="{}:{}".format(tmp, os.environ["PATH"]))
            for extra, refused in (([], True), (["--allow-generator-run"], False)):
                res = subprocess.run(
                    [str(SCRIPT), "--skip-tests", "--yes", "--pass-file", ""] + extra,
                    capture_output=True, text=True, cwd=ROOT, env=env, timeout=120,
                )
                out = res.stdout + res.stderr
                if refused:
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn("generator run active", out)
                    self.assertIn("press Stop on the Victron Generator page", out)
                    self.assertNotIn("BACKUP STEP", out)
                else:
                    self.assertIn("continuing (--allow-generator-run)", out)
                    self.assertIn("BACKUP STEP", out)

    def test_password_file_stays_out_of_git(self):
        self.assertIn("ssh.pass", (ROOT / ".gitignore").read_text(encoding="utf-8").split())
        script = SCRIPT.read_text(encoding="utf-8")
        # Only an askpass helper reads it; never sshpass or a command-line password.
        self.assertIn("SSH_ASKPASS", script)
        self.assertNotIn("sshpass", script)


if __name__ == "__main__":
    unittest.main()
