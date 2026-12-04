#!/usr/bin/env python3
"""Choose the local Comfy GPU that pq, vq, and comfy use.

`gpu intel` and `gpu nvidia` persist the choice, start that Comfy, and
point Video Queue at it. PhotoQuery never talks to the GPU itself.
"""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib import request

import comfy_service


BACKENDS = ("nvidia", "intel")
SERVICE = Path(__file__).resolve().with_name("comfy_service.py")


def config_dir():
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


def state_home():
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))


def selection_path():
    return config_dir() / "gpu-backend"


def service_env_path():
    return config_dir() / "video-queue" / "service.env"


def env_values(path):
    values = {}
    if not path.is_file():
        return values
    for line in path.read_text().splitlines():
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, raw = line.split("=", 1)
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def set_env_value(path, key, value):
    lines = path.read_text().splitlines() if path.is_file() else []
    prefix = key + "="
    written = False
    out = []
    for line in lines:
        if line.startswith(prefix):
            out.append(f'{prefix}"{value}"')
            written = True
        else:
            out.append(line)
    if not written:
        out.append(f'{prefix}"{value}"')
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, ("\n".join(out) + "\n").encode())


def selected():
    url = env_values(service_env_path()).get("COMFY_BASE_URL")
    for name, port in (("nvidia", 8188), ("intel", 8189)):
        if url and url.rstrip("/") == f"http://127.0.0.1:{port}":
            return name
    if url:
        raise SwitchError("Video Queue is configured for a noncanonical Comfy endpoint.")
    path = selection_path()
    if not path.is_file():
        return "nvidia"
    name = path.read_text().strip().lower()
    if name not in BACKENDS:
        raise SwitchError("The legacy GPU selection is invalid.")
    return name


def profile(name, repo):
    repo = Path(repo)
    root = Path(env_values(service_env_path()).get("COMFY_ROOT") or Path.home() / "ComfyUI").expanduser().resolve()
    port = 8189 if name == "intel" else 8188
    python = repo / (".venv-xpu" if name == "intel" else ".venv") / "bin" / "python"
    args = []
    if name == "intel" or root != repo.resolve():
        args = ["--output-directory", str(root / "output"), "--input-directory", str(root / "input")]
    if name == "intel":
        private = state_home() / "comfyui" / str(port)
        args.extend([
            "--cache-ram", "12",
            "--temp-directory", str(private / "temp-parent"),
            "--user-directory", str(private / "user"),
            "--database-url", "sqlite:///" + str(private / "user" / "comfyui.db"),
        ])
    return {"name": name, "port": port, "python": python, "main_args": args}


def comfy_args(name, repo):
    chosen = profile(name, repo)
    args = ["--port", str(chosen["port"]), "--python", str(chosen["python"])]
    if chosen["main_args"]:
        args.append("--")
        args.extend(chosen["main_args"])
    return args, chosen


def base_url(name, repo):
    return f"http://127.0.0.1:{profile(name, repo)['port']}"


def listening(port):
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


class SwitchError(Exception):
    pass


def atomic_write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def switch_lock():
    config_dir().mkdir(parents=True, exist_ok=True)
    fd = os.open(config_dir() / "gpu-backend.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "w") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        yield


def quiet(args, *, timeout=120):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=timeout).returncode == 0


def systemctl(*args):
    return quiet(["systemctl", "--user", *args])


def probe(python, name):
    test = "torch.xpu.is_available()" if name == "intel" else "torch.cuda.is_available()"
    return quiet([str(python), "-c", f"import torch,sys; sys.exit(0 if {test} else 2)"])


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def local_json(port, route, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    req = request.Request(f"http://127.0.0.1:{port}{route}", headers=headers)
    opener = request.build_opener(request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(req, timeout=15 if route == "/api/health" else 3) as response:
            return json.loads(response.read(65537))
    except (OSError, ValueError):
        return None


def native_omni(chosen):
    return chosen["name"] == "intel" and (unit_path(chosen).parent /
        "comfyui-8189.service.d/60-native-omni.conf").is_file()


def device_verified(profile):
    stats = local_json(profile["port"], "/system_stats")
    devices = stats.get("devices") if isinstance(stats, dict) else None
    if not isinstance(devices, list) or not devices or not isinstance(devices[0], dict):
        return False
    expected = "xpu" if profile["name"] == "intel" else "cuda"
    if devices[0].get("type") != expected:
        return False
    if native_omni(profile):
        status = local_json(profile["port"], "/vq-native/status")
        return isinstance(status, dict) and all(status.get(k) is True for k in ("windows", "omni", "dynamic"))
    return True


def idle(port):
    status = local_json(port, "/prompt")
    info = status.get("exec_info") if isinstance(status, dict) else None
    count = info.get("queue_remaining") if isinstance(info, dict) else None
    return type(count) is int and count == 0


QUEUE = "video-queue.service"
QUEUE_PORT = 8585


def queue_boundary():
    if listening(8586):
        raise SwitchError("Stop the secondary Video Queue on port 8586 before switching.")
    if not systemctl("is-active", "--quiet", QUEUE):
        raise SwitchError("Start the managed Video Queue service with its current backend before switching.")
    diagnostics = local_json(QUEUE_PORT, "/api/diagnostics/summary")
    health = local_json(QUEUE_PORT, "/api/health")
    game = local_json(QUEUE_PORT, "/api/queue/gaming-hold")
    config = env_values(service_env_path()).get("VQ_ADMISSION_CONFIG_FILE")
    path = Path(config) if config else Path.home() / ".local/share/video_queue/admission/config.json"
    if not path.is_file() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise SwitchError("The Video Queue admission configuration must be owner-private.")
    config_data = json.loads(path.read_text())
    key = config_data.get("operator_key") if isinstance(config_data, dict) else None
    if not isinstance(key, str) or not key:
        raise SwitchError("Video Queue operator authentication is unavailable.")
    broker = local_json(QUEUE_PORT, "/api/admission/v1/operator/status", key)
    if not all(isinstance(value, dict) for value in (diagnostics, health, game, broker)):
        raise SwitchError("Video Queue could not attest the switch boundary.")
    if game.get("available") is not True or game.get("hold") is not None:
        raise SwitchError("Wait until the gaming hold has ended before switching.")
    if broker.get("ownership") != "idle":
        raise SwitchError("Video Queue admission still owns the GPU. Recover or finish the original ownership before switching.")
    if broker.get("paused") is not True:
        raise SwitchError("Pause global GPU admission before switching.")
    if diagnostics.get("queue_paused") is not True or "paused_until" not in health or health["paused_until"] is not None:
        raise SwitchError("Pause Video Queue without a deadline before switching.")
    for kind in ("jobs", "prompts"):
        counts = diagnostics.get(kind)
        if not isinstance(counts, dict) or type(counts.get("running")) is not int or counts["running"] != 0:
            raise SwitchError("Wait for all running Video Queue work to finish before switching.")


def unit(profile):
    return f"comfyui-{profile['port']}.service"


def active(profile):
    return systemctl("is-active", "--quiet", unit(profile))


def unit_in_transition(chosen):
    result = subprocess.run(
        ["systemctl", "--user", "show", unit(chosen), "--property=ActiveState", "--value"],
        capture_output=True, text=True, timeout=5,
    )
    return result.returncode == 0 and result.stdout.strip() in {"activating", "deactivating", "reloading"}


def unit_path(profile):
    return Path.home() / ".config/systemd/user" / unit(profile)


def unit_matches(chosen, repo, host):
    args = comfy_service.service_argv(SERVICE, repo.resolve(), chosen["port"], host,
                                      chosen["python"], chosen["main_args"])
    expected = "ExecStart=" + " ".join(map(comfy_service.unit_quote, args))
    path = unit_path(chosen)
    return path.is_file() and expected in path.read_text().splitlines()


def ensure_private_dirs(chosen):
    if chosen["name"] == "intel":
        private = state_home() / "comfyui" / "8189"
        for path in (private, private / "temp-parent", private / "user"):
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(0o700)


def wait_device(chosen, timeout=180, *, require_idle=True):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if active(chosen) and device_verified(chosen) and (not require_idle or idle(chosen["port"])):
            return True
        time.sleep(1)
    return False


def restore_file(path, contents):
    if contents is None:
        path.unlink(missing_ok=True)
    else:
        atomic_write(path, contents)


def use(name, repo, host, *, restart=False):
    if name not in BACKENDS:
        raise SwitchError("usage: gpu intel|nvidia")
    with switch_lock():
        chosen = profile(name, repo)
        url = base_url(name, repo)
        queue_values = env_values(service_env_path())
        configured = queue_values.get("COMFY_BASE_URL", "http://127.0.0.1:8188")
        old = profile("intel" if name == "nvidia" else "nvidia", repo)
        if (configured.rstrip("/") == url and unit_matches(chosen, repo, host)
                and not listening(old["port"])):
            running = active(chosen)
            if restart and running:
                queue_boundary()
                if not device_verified(chosen) or not idle(chosen["port"]):
                    raise SwitchError("Comfy is busy or its renderer could not be verified.")
                if not systemctl("restart", unit(chosen)) or not wait_device(chosen, require_idle=False):
                    raise SwitchError("Comfy restart could not be verified.")
                print(f"Restarted and verified {name} Comfy at {url}.")
                return
            if running and device_verified(chosen):
                print(f"GPU backend {name} is already running at {url}.")
                return
            # A systemctl restart continues even if the caller interrupts its wait.
            # Follow that existing job without stopping VQ or requiring an idle GPU.
            if running or unit_in_transition(chosen):
                print(f"Waiting for the selected {name} Comfy service at {url} ...", flush=True)
                if wait_device(chosen, require_idle=False):
                    print(f"GPU backend {name} is ready at {url}.")
                    return
                raise SwitchError(f"The selected {name} Comfy service did not become ready at {url}"
                                  " within 180 seconds. Check gpu status.")
            if listening(chosen["port"]):
                raise SwitchError("The selected port has an unmanaged listener.")
            if systemctl("is-failed", "--quiet", unit(chosen)):
                systemctl("reset-failed", unit(chosen))
            if not systemctl("start", unit(chosen)) or not wait_device(chosen, require_idle=False):
                raise SwitchError("Could not start the selected Comfy service.")
            print(f"Started and verified {name} Comfy at {url}.")
            return
        if configured.rstrip("/") not in {base_url(item, repo) for item in BACKENDS}:
            raise SwitchError("Video Queue is configured for a noncanonical Comfy endpoint.")
        queue_boundary()
        if not native_omni(chosen) and (not chosen["python"].is_file() or not probe(chosen["python"], name)):
            raise SwitchError(f"The {name} Python environment could not verify its GPU.")
        profiles = (old, chosen)
        serving = []
        for item in profiles:
            managed = active(item)
            if listening(item["port"]):
                if not managed or not device_verified(item) or not idle(item["port"]):
                    raise SwitchError("A Comfy listener is unmanaged, unverified, or still executing. No switch was made.")
                serving.append(item)
            elif managed:
                raise SwitchError("A managed Comfy worker has an unverified listener. No switch was made.")
        queue_env = service_env_path()
        old_env = queue_env.read_bytes() if queue_env.exists() else None
        target_unit = unit_path(chosen)
        old_unit = target_unit.read_bytes() if target_unit.exists() else None
        old_enabled = {unit(item): systemctl("is-enabled", "--quiet", unit(item)) for item in profiles}
        stopped = []
        target_attempted = False
        queue_touched = False
        env_touched = False
        try:
            queue_touched = True
            if not systemctl("stop", QUEUE) or listening(QUEUE_PORT):
                raise SwitchError("Video Queue did not stop cleanly.")
            for item in serving:
                if not idle(item["port"]):
                    raise SwitchError("Comfy received new work before cutover.")
                stopped.append(item)
                if not systemctl("stop", unit(item)) or listening(item["port"]):
                    raise SwitchError("Comfy did not stop cleanly.")
            ensure_private_dirs(chosen)
            target_attempted = True
            if not (native_omni(chosen) and target_unit.is_file()):
                if not quiet([sys.executable, str(SERVICE), "install", "--repo", str(repo),
                              "--host", host, *comfy_args(name, repo)[0]]):
                    raise SwitchError("Could not install the selected Comfy service.")
            if not systemctl("start", unit(chosen)):
                raise SwitchError("The target Comfy service could not start.")
            if not wait_device(chosen):
                raise SwitchError("The target Comfy service did not verify the requested GPU.")
            env_touched = True
            set_env_value(queue_env, "COMFY_BASE_URL", url)
            if not systemctl("start", QUEUE):
                raise SwitchError("Video Queue did not restart with the target configuration.")
            until = time.monotonic() + 30
            while time.monotonic() < until:
                health = local_json(QUEUE_PORT, "/api/health")
                if isinstance(health, dict) and health.get("comfy") is True:
                    break
                time.sleep(1)
            else:
                raise SwitchError("Video Queue did not verify the target Comfy service.")
            queue_boundary()
            if old_enabled[unit(old)] and not systemctl("disable", unit(old)):
                raise SwitchError("The previous Comfy service could not be retired from startup.")
            if not systemctl("enable", unit(chosen)):
                raise SwitchError("The target Comfy service could not be enabled for startup.")
        except (SwitchError, OSError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
            restored = True
            if env_touched:
                restored = systemctl("stop", QUEUE) and not listening(QUEUE_PORT)
            if restored and target_attempted:
                restored = systemctl("stop", unit(chosen)) and not listening(chosen["port"])
                if restored:
                    systemctl("disable", unit(chosen))
                    restore_file(target_unit, old_unit)
                    restored = systemctl("daemon-reload")
            if restored and env_touched:
                restore_file(queue_env, old_env)
            if restored:
                for item in profiles:
                    if old_enabled[unit(item)]:
                        restored = systemctl("enable", unit(item)) and restored
                for item in stopped:
                    restored = systemctl("start", unit(item)) and wait_device(item, 30) and restored
            if restored and queue_touched:
                restored = systemctl("start", QUEUE)
            if not restored:
                raise SwitchError("Cutover failed and rollback could not be verified. Check service state before resuming admissions.") from None
            detail = str(exc) if isinstance(exc, SwitchError) else "GPU backend cutover failed."
            raise SwitchError(f"{detail} Previous service configuration restored.") from None
        print(f"GPU backend {name} verified at {url}. Video Queue and admission pauses preserved.")


def status(repo):
    name = selected()
    chosen = profile(name, repo)
    url = base_url(name, repo)
    configured = env_values(service_env_path()).get("COMFY_BASE_URL")
    unit = f"comfyui-{chosen['port']}.service"
    unit_file = Path.home() / ".config/systemd/user" / unit
    if unit_file.is_file():
        state = subprocess.run(
            ["systemctl", "--user", "is-active", unit], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        state = "active" if state == 0 else "inactive"
    else:
        state = "not-installed"
    print(f"backend: {name}")
    if native_omni(chosen):
        print("renderer: native Windows Omni (DynamicVRAM on)")
    print(f"comfy: {url}")
    print(f"unit: {unit} {state}")
    print(f"device verified: {'yes' if device_verified(chosen) else 'no'}")
    print(f"vq COMFY_BASE_URL: {configured or 'unset (Video Queue defaults to http://127.0.0.1:8188)'}")
    if configured and configured.rstrip("/") != url:
        print("Video Queue is pointed at a different Comfy. Run gpu again to retarget it.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["status", "url", "name", "root", "host", "comfy-args", "use", "restart", "logs", "events"])
    parser.add_argument("backend", nargs="?")
    parser.add_argument("--repo", type=Path, default=Path.home() / "projects" / "ComfyUI")
    parser.add_argument("--host", default=os.environ.get("COMFY_HOST"))
    args = parser.parse_args()
    repo = args.repo.expanduser()
    if args.action == "status":
        status(repo)
    elif args.action in ("logs", "events"):
        chosen = profile(selected(), repo)
        if native_omni(chosen):
            if args.action == "events":
                return subprocess.call(["journalctl", "--user", "-u", unit(chosen),
                                        "_COMM=systemd", "-n", "80", "--no-pager"])
            # Resolve the Windows user of this WSL session. Never open the log on status/start.
            local_app = subprocess.check_output(
                ["/mnt/c/Windows/System32/cmd.exe", "/d", "/c", "echo %LOCALAPPDATA%"],
                cwd="/mnt/c", text=True).strip()
            local = subprocess.check_output(["wslpath", "-u", local_app], text=True).strip()
            return subprocess.call(["tail", "-n", "80", "--", str(Path(local) / "VQ/Comfy-Omni/worker.log")])
        return subprocess.call([sys.executable, str(SERVICE), args.action, "--port", str(chosen["port"])])
    elif args.action == "restart":
        name = selected()
        use(name, repo, bind_host(name, args.host), restart=True)
    elif args.action == "url":
        print(base_url(selected(), repo))
    elif args.action == "name":
        print(selected())
    elif args.action == "root":
        print(env_values(service_env_path()).get("COMFY_ROOT", ""))
    elif args.action == "host":
        print(bind_host(selected(), args.host))
    elif args.action == "comfy-args":
        print("\n".join(comfy_args(selected(), repo)[0]))
    else:
        if not args.backend:
            raise SystemExit("usage: gpu intel|nvidia")
        name = args.backend.lower()
        use(name, repo, bind_host(name, args.host))
    return 0


def bind_host(name, requested):
    if name == "intel":
        return "127.0.0.1"
    return requested or "127.0.0.1"


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SwitchError as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, subprocess.SubprocessError):
        sys.exit("GPU backend status or configuration could not be verified.")
