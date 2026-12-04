import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/comfy_service.py"
spec = importlib.util.spec_from_file_location("comfy_service", SCRIPT)
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)


class ComfyServiceTests(unittest.TestCase):
    def test_large_unbroken_output_is_bounded_and_keeps_latest_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output.log"
            log = service.BoundedLog(path, limit=10, backups=2)
            log.write(b"0123456789" * 10 + b"latest")
            self.assertEqual(path.read_bytes(), b"latest")
            self.assertLessEqual(sum(p.stat().st_size for p in Path(directory).iterdir()), 30)
            # Recreating a writer (service restart) appends instead of truncating.
            service.BoundedLog(path, limit=10, backups=2).write(b"!")
            self.assertEqual(path.read_bytes(), b"latest!")

    def launch(self, directory, source):
        root = Path(directory)
        (root / "main.py").write_text(source)
        import os
        env = dict(os.environ, XDG_STATE_HOME=str(root / "state"))
        return subprocess.Popen([sys.executable, str(SCRIPT), "run", "--repo", str(root),
                                 "--python", sys.executable, "--port", "19999"], env=env)

    def test_crash_status_and_separate_content_log(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self.launch(directory, "print('SYNTHETIC_PRIVATE_CONTENT')\nraise SystemExit(7)\n")
            self.assertEqual(process.wait(timeout=5), 7)
            logs = Path(directory) / "state/comfyui/19999"
            self.assertIn("SYNTHETIC_PRIVATE_CONTENT", (logs / "output.log").read_text())
            events = (logs / "lifecycle.log").read_text()
            self.assertIn("returncode=7", events)
            self.assertNotIn("SYNTHETIC_PRIVATE_CONTENT", events)
            self.assertEqual((logs.stat().st_mode & 0o777), 0o700)

    def test_signal_is_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self.launch(directory, "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n")
            self.assertEqual(process.wait(timeout=5), 137)
            events = (Path(directory) / "state/comfyui/19999/lifecycle.log").read_text()
            self.assertIn("returncode=-9", events)

    def test_stop_forwards_to_child(self):
        with tempfile.TemporaryDirectory() as directory:
            process = self.launch(directory, "import time\nprint('ready', flush=True)\ntime.sleep(60)\n")
            path = Path(directory) / "state/comfyui/19999/output.log"
            try:
                for _ in range(100):
                    if path.exists() and b"ready" in path.read_bytes():
                        break
                    time.sleep(.02)
                else:
                    self.fail("child never became ready")
                process.send_signal(signal.SIGTERM)
                self.assertEqual(process.wait(timeout=5), 0)
                self.assertIn("requested_stop=True", path.with_name("lifecycle.log").read_text())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


    def test_nvidia_service_argv_matches_the_installed_unit_tail(self):
        repo = Path.home() / "projects/ComfyUI"
        python = repo / ".venv/bin/python"
        argv = service.service_argv(SCRIPT, repo, 8188, "0.0.0.0", python)
        self.assertNotIn("--", argv)
        unit = (Path.home() / ".config/systemd/user/comfyui-8188.service").read_text()
        line = next(item for item in unit.splitlines() if item.startswith("ExecStart="))
        tail = " ".join(map(service.unit_quote, argv[2:]))
        self.assertTrue(line.endswith(tail), line)

    def test_main_args_reach_the_child_after_the_option_separator(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out = root / "argv.txt"
            (root / "main.py").write_text(
                "import os, sys\nfrom pathlib import Path\n"
                "Path(os.environ['ARGV_OUT']).write_text('\\n'.join(sys.argv))\n")
            env = dict(os.environ, XDG_STATE_HOME=str(root / "state"), ARGV_OUT=str(out))
            completed = subprocess.run(
                [sys.executable, str(SCRIPT), "run", "--repo", str(root), "--python", sys.executable,
                 "--port", "19998", "--", "--output-directory", str(root / "out")],
                env=env, check=False)
            self.assertEqual(completed.returncode, 0)
            text = out.read_text().splitlines()
            self.assertEqual(text[0], "main.py")
            self.assertEqual(text[text.index("--output-directory") + 1], str(root / "out"))
            self.assertLess(text.index("--port"), text.index("--output-directory"))


if __name__ == "__main__":
    unittest.main()
