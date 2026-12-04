import importlib.util
import os
from pathlib import Path
from unittest.mock import patch
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/gpu_backend.py"
spec = importlib.util.spec_from_file_location("gpu_backend", SCRIPT)
backend = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(SCRIPT.parent))
spec.loader.exec_module(backend)


class GpuBackendTests(unittest.TestCase):
    def test_missing_selection_is_nvidia_and_keeps_service_env(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env_file = root / "config/video-queue/service.env"
            env_file.parent.mkdir(parents=True)
            env_file.write_text('PATH="leave-this"\nCOMFY_ROOT="/srv/comfy"\n')
            env = dict(os.environ, XDG_CONFIG_HOME=str(root / "config"), XDG_STATE_HOME=str(root / "state"))
            url = subprocess.run([sys.executable, str(SCRIPT), "url"], env=env,
                                 check=True, capture_output=True, text=True)
            self.assertEqual(url.stdout.strip(), "http://127.0.0.1:8188")
            args = subprocess.run([sys.executable, str(SCRIPT), "comfy-args", "--repo", str(root / "repo")],
                                  env=env, check=True, capture_output=True, text=True)
            self.assertEqual(args.stdout.splitlines()[:2], ["--port", "8188"])
            self.assertIn("/srv/comfy/output", args.stdout.splitlines())
            self.assertEqual(env_file.read_text(), 'PATH="leave-this"\nCOMFY_ROOT="/srv/comfy"\n')

    def test_intel_uses_shared_queue_input_and_output_with_private_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config"
            config.mkdir()
            (config / "gpu-backend").write_text("intel\n")
            env_file = config / "video-queue/service.env"
            env_file.parent.mkdir(parents=True)
            env_file.write_text('PATH="leave-this"\nCOMFY_ROOT="/srv/comfy"\n')
            env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_STATE_HOME=str(root / "state"))
            result = subprocess.run([sys.executable, str(SCRIPT), "comfy-args", "--repo", str(root / "repo")],
                                    env=env, check=True, capture_output=True, text=True)
            args = result.stdout.splitlines()
            self.assertEqual(args[args.index("--input-directory") + 1], "/srv/comfy/input")
            self.assertEqual(args[args.index("--output-directory") + 1],
                             "/srv/comfy/output")
            self.assertNotIn(str(root / "state/comfyui/8189/input"), args)
            self.assertIn("sqlite:///" + str(root / "state/comfyui/8189/user/comfyui.db"), args)

    def test_atomic_environment_endpoint_supersedes_legacy_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            selector = root / "gpu-backend"
            selector.write_text("intel\n")
            env_file = root / "service.env"
            with (patch.object(backend, "selection_path", return_value=selector),
                  patch.object(backend, "service_env_path", return_value=env_file)):
                self.assertEqual(backend.selected(), "intel")
                backend.set_env_value(env_file, "COMFY_BASE_URL", "http://127.0.0.1:8188")
                self.assertEqual(backend.selected(), "nvidia")
                self.assertEqual(selector.read_text(), "intel\n")

    def test_env_writer_replaces_only_the_comfy_url(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "service.env"
            path.write_text('PATH="leave-this"\nCOMFY_BASE_URL="http://127.0.0.1:8188"\n')
            backend.set_env_value(path, "COMFY_BASE_URL", "http://127.0.0.1:8189")
            self.assertEqual(path.read_text(),
                             'PATH="leave-this"\nCOMFY_BASE_URL="http://127.0.0.1:8189"\n')
            values = backend.env_values(path)
            self.assertEqual(values["PATH"], "leave-this")
            self.assertEqual(values["COMFY_BASE_URL"], "http://127.0.0.1:8189")

    def test_bind_defaults_and_explicit_nvidia_override(self):
        self.assertEqual(backend.bind_host("intel", "0.0.0.0"), "127.0.0.1")
        self.assertEqual(backend.bind_host("nvidia", None), "127.0.0.1")
        self.assertEqual(backend.bind_host("nvidia", "0.0.0.0"), "0.0.0.0")

    def test_device_stats_reject_wrong_primary_device_and_missing_stats(self):
        for stats, verified in ((None, False), ({"devices": [{"type": "cuda"}, {"type": "xpu"}]}, False),
                                ({"devices": [{"type": "xpu"}]}, True)):
            with self.subTest(stats=stats), patch.object(backend, "native_omni", return_value=False), patch.object(backend, "local_json", return_value=stats):
                self.assertEqual(backend.device_verified({"name": "intel", "port": 8189}), verified)

    def test_omni_requires_its_own_renderer_receipt(self):
        for dynamic in (True, False):
            with (self.subTest(dynamic=dynamic), patch.object(backend, "native_omni", return_value=True),
                  patch.object(backend, "local_json", side_effect=[
                      {"devices": [{"type": "xpu"}]}, {"windows": True, "omni": True, "dynamic": dynamic}])):
                self.assertEqual(backend.device_verified({"name": "intel", "port": 8189}), dynamic)

    def test_restart_restarts_only_selected_unit_at_idle_boundary(self):
        with (patch.object(backend, "switch_lock"), patch.object(backend, "unit_matches", return_value=True),
              patch.object(backend, "env_values", return_value={"COMFY_BASE_URL": "http://127.0.0.1:8189"}),
              patch.object(backend, "listening", return_value=False), patch.object(backend, "active", return_value=True),
              patch.object(backend, "queue_boundary") as boundary, patch.object(backend, "idle", return_value=True),
              patch.object(backend, "device_verified", return_value=True), patch.object(backend, "wait_device", return_value=True),
              patch.object(backend, "systemctl", return_value=True) as service):
            backend.use("intel", Path("/fixture"), "127.0.0.1", restart=True)
            boundary.assert_called_once()
            service.assert_called_once_with("restart", "comfyui-8189.service")

    def test_boundary_requires_held_admission_with_no_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text('{"operator_key":"fixture-token"}')
            path.chmod(0o600)
            routes = {
                "/api/diagnostics/summary": {"queue_paused": True, "jobs": {"running": 0}, "prompts": {"running": 0}},
                "/api/health": {"paused_until": None},
                "/api/queue/gaming-hold": {"available": True, "hold": None},
                "/api/admission/v1/operator/status": {"paused": True, "ownership": "idle"},
            }
            def response(port, route, token=None):
                self.assertEqual(port, 8585)
                if "operator" in route:
                    self.assertEqual(token, "fixture-token")
                return routes[route]

            with (patch.object(backend, "env_values", return_value={"VQ_ADMISSION_CONFIG_FILE": str(path)}),
                  patch.object(backend, "systemctl", return_value=True),
                  patch.object(backend, "listening", return_value=False) as listener,
                  patch.object(backend, "local_json", side_effect=response)):
                backend.queue_boundary()
                routes["/api/admission/v1/operator/status"]["ownership"] = "recovery_required"
                with self.assertRaisesRegex(backend.SwitchError, "still owns"):
                    backend.queue_boundary()
                routes["/api/admission/v1/operator/status"].update(ownership="idle", paused=False)
                with self.assertRaisesRegex(backend.SwitchError, "Pause global"):
                    backend.queue_boundary()
                listener.return_value = True
                with self.assertRaisesRegex(backend.SwitchError, "secondary Video Queue"):
                    backend.queue_boundary()

    def test_healthy_selected_service_is_not_restarted(self):
        with (patch.object(backend, "switch_lock"),
              patch.object(backend, "env_values", return_value={"COMFY_BASE_URL": "http://127.0.0.1:8189"}),
              patch.object(backend, "unit_matches", return_value=True),
              patch.object(backend, "active", return_value=True),
              patch.object(backend, "device_verified", return_value=True),
              patch.object(backend, "listening", return_value=False),
              patch.object(backend, "quiet") as commands):
            backend.use("intel", Path("/fixture"), "127.0.0.1")
            commands.assert_not_called()

    def test_existing_restart_is_observed_even_if_vq_owns_gpu(self):
        for already_active, becomes_ready in ((True, True), (False, True), (True, False)):
            with (self.subTest(active=already_active, ready=becomes_ready),
                  patch.object(backend, "switch_lock"),
                  patch.object(backend, "env_values", return_value={"COMFY_BASE_URL": "http://127.0.0.1:8189"}),
                  patch.object(backend, "unit_matches", return_value=True),
                  patch.object(backend, "listening", return_value=False),
                  patch.object(backend, "active", return_value=already_active),
                  patch.object(backend, "unit_in_transition", return_value=True),
                  patch.object(backend, "device_verified", return_value=False),
                  patch.object(backend, "wait_device", return_value=becomes_ready) as wait,
                  patch.object(backend, "queue_boundary", side_effect=AssertionError("switch attempted")),
                  patch.object(backend, "systemctl", side_effect=AssertionError("service changed"))):
                if becomes_ready:
                    backend.use("intel", Path("/fixture"), "127.0.0.1")
                else:
                    with self.assertRaisesRegex(backend.SwitchError, "did not become ready"):
                        backend.use("intel", Path("/fixture"), "127.0.0.1")
                self.assertEqual(wait.call_args.kwargs, {"require_idle": False})

    def test_readiness_during_existing_restart_accepts_busy_renderer(self):
        with (patch.object(backend, "active", return_value=True),
              patch.object(backend, "device_verified", return_value=True),
              patch.object(backend, "idle", return_value=False) as idle):
            self.assertTrue(backend.wait_device({"port": 8189}, require_idle=False))
            idle.assert_not_called()

    def test_logs_select_native_worker_without_reading_content(self):
        with (patch.object(sys, "argv", [str(SCRIPT), "logs"]),
              patch.object(backend, "selected", return_value="intel"),
              patch.object(backend, "native_omni", return_value=True),
              patch.object(subprocess, "check_output", side_effect=[r"C:\AppData", "/fixture/AppData"]),
              patch.object(subprocess, "call", return_value=0) as tail):
            self.assertEqual(backend.main(), 0)
            tail.assert_called_once_with(["tail", "-n", "80", "--", "/fixture/AppData/VQ/Comfy-Omni/worker.log"])

    def test_failed_attestation_rolls_back_without_config_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".venv-xpu/bin").mkdir(parents=True)
            (root / ".venv-xpu/bin/python").touch()
            previous = 'COMFY_BASE_URL="http://127.0.0.1:8188"\n'
            env_file = root / "service.env"
            env_file.write_text(previous)
            listeners = {8585, 8188}
            commands = []

            def systemctl(action, *args):
                commands.append((action, *args))
                if action in {"start", "stop"}:
                    port = {backend.QUEUE: 8585, "comfyui-8188.service": 8188,
                            "comfyui-8189.service": 8189}[args[0]]
                    (listeners.add if action == "start" else listeners.discard)(port)
                return True

            with (patch.object(backend, "switch_lock"), patch.object(backend, "probe", return_value=True),
                  patch.object(backend, "queue_boundary"), patch.object(backend, "service_env_path", return_value=env_file),
                  patch.object(backend, "unit_path", side_effect=lambda item: root / backend.unit(item)),
                  patch.object(backend, "systemctl", side_effect=systemctl), patch.object(backend, "quiet", return_value=True),
                  patch.object(backend, "listening", side_effect=lambda port: port in listeners),
                  patch.object(backend, "active", side_effect=lambda item: item["port"] in listeners),
                  patch.object(backend, "ensure_private_dirs"), patch.object(backend, "idle", return_value=True),
                  patch.object(backend, "device_verified", return_value=True),
                  patch.object(backend, "wait_device", side_effect=[False, True])):
                with self.assertRaisesRegex(backend.SwitchError, "Previous service configuration restored"):
                    backend.use("intel", root, "127.0.0.1")
            self.assertEqual(listeners, {8585, 8188})
            self.assertEqual(env_file.read_text(), previous)
            self.assertLess(commands.index(("stop", "comfyui-8188.service")),
                            commands.index(("start", "comfyui-8189.service")))
            self.assertLess(commands.index(("stop", "comfyui-8189.service")),
                            commands.index(("start", "comfyui-8188.service")))


if __name__ == "__main__":
    unittest.main()
