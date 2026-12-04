#!/usr/bin/env python3
"""User-service launcher; content logs stay local and have bounded retention."""
import argparse
import datetime
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys


class BoundedLog:
    """Rotate bytes, including progress output with no newline."""
    def __init__(self, path, limit=5 * 1024 * 1024, backups=4):
        self.path, self.limit, self.backups = Path(path), limit, backups

    def write(self, data):
        while data:
            size = self.path.stat().st_size if self.path.exists() else 0
            if size >= self.limit:
                for index in range(self.backups, 0, -1):
                    source = self.path if index == 1 else Path(f"{self.path}.{index - 1}")
                    if source.exists():
                        source.replace(f"{self.path}.{index}")
                size = 0
            chunk, data = data[:self.limit - size], data[self.limit - size:]
            with self.path.open("ab") as stream:
                stream.write(chunk)


def state_dir(port):
    return Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "comfyui" / str(port)


def run_child(command, directory, logs):
    os.umask(0o077)
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    output = BoundedLog(logs / "output.log")
    lifecycle = logging.getLogger("comfy-lifecycle")
    lifecycle.setLevel(logging.INFO)
    handler = RotatingFileHandler(logs / "lifecycle.log", maxBytes=256 * 1024, backupCount=2)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    lifecycle.addHandler(handler)
    child = None
    stopping = False

    def stop(signum, _frame):
        nonlocal stopping
        stopping = True
        lifecycle.info("stop_requested signal=%s", signum)
        if child is not None and child.poll() is None:
            child.send_signal(signum)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    output.write(f"\n--- launch {datetime.datetime.now(datetime.timezone.utc).isoformat()} ---\n".encode())
    try:
        child = subprocess.Popen(command, cwd=directory, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    except OSError as exc:
        lifecycle.info("launch_failed errno=%s", exc.errno)
        return 1
    lifecycle.info("started pid=%s", child.pid)
    if stopping:
        child.terminate()
    while chunk := child.stdout.read(8192):
        output.write(chunk)
    code = child.wait()
    lifecycle.info("exited returncode=%s requested_stop=%s", code, stopping)
    output.write(f"\n--- exited returncode={code} ---\n".encode())
    return 0 if stopping else (code if code >= 0 else 128 - code)


def unit_quote(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'


def child_args(remainder):
    args = list(remainder or [])
    if args[:1] == ["--"]:
        return args[1:]
    return args


def service_argv(script, repo, port, host, python, main_args=()):
    command = [sys.executable, str(script), "run", "--repo", str(repo),
               "--port", str(port), "--host", host, "--python", str(python)]
    extra = child_args(main_args)
    if extra:
        command.extend(["--", *extra])
    return command


def run_argv(python, host, port, main_args=()):
    return [python, "-u", "main.py", "--listen", host, "--port", str(port), *child_args(main_args)]


def resolve_python(repo, python):
    if python:
        path = Path(python)
        if not path.is_file():
            raise SystemExit(f"Python not found: {path}")
        return path
    executable = next((repo / name / "bin/python" for name in (".venv", "venv")
                       if (repo / name / "bin/python").is_file()), None)
    if executable is None or not (repo / "main.py").is_file():
        raise SystemExit("ComfyUI checkout or Python environment missing")
    return executable


def install(repo, port, host, python=None, main_args=()):
    if not (repo / "main.py").is_file():
        raise SystemExit("ComfyUI checkout or Python environment missing")
    executable = resolve_python(repo, python)
    command = service_argv(Path(__file__).resolve(), repo, port, host, executable, main_args)
    unit = f"""[Unit]
Description=ComfyUI supervised local backend ({port})
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Type=simple
ExecStart={' '.join(map(unit_quote, command))}
Restart=always
RestartSec=15
TimeoutStopSec=45
KillMode=control-group
UMask=0077
Environment=PYTHONUNBUFFERED=1
StandardOutput=null
StandardError=null

[Install]
WantedBy=default.target
"""
    path = Path.home() / ".config/systemd/user" / f"comfyui-{port}.service"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.read_text() != unit:
        path.write_text(unit)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "start", "restart", "stop", "status", "logs", "events", "run"])
    parser.add_argument("--repo", type=Path, default=Path.home() / "projects/ComfyUI")
    parser.add_argument("--port", type=int, default=8188)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--python")
    raw = sys.argv[1:]
    extra = []
    if "--" in raw:
        index = raw.index("--")
        extra = raw[index + 1:]
        raw = raw[:index]
    args = parser.parse_args(raw)
    service = f"comfyui-{args.port}.service"
    logs = state_dir(args.port)
    if args.action == "run":
        if not args.python:
            raise SystemExit("run requires --python")
        return run_child(run_argv(args.python, args.host, args.port, extra), args.repo, logs)
    if args.action in ("install", "start", "restart"):
        install(args.repo.resolve(), args.port, args.host, args.python, extra)
        if args.action == "install":
            print("Installed " + service)
            return 0
        # A previous nohup launcher must be drained and stopped before migration.
        active = subprocess.run(["systemctl", "--user", "is-active", "--quiet", service]).returncode == 0
        if not active:
            with socket.socket() as sock:
                sock.settimeout(1)
                if sock.connect_ex(("127.0.0.1", args.port)) == 0:
                    raise SystemExit("Port already occupied by an unmanaged backend; drain and stop it before starting this service")
        if subprocess.run(["systemctl", "--user", "is-failed", "--quiet", service]).returncode == 0:
            subprocess.run(["systemctl", "--user", "reset-failed", service], check=True)
        subprocess.run(["systemctl", "--user", "enable", service], check=True)
        subprocess.run(["systemctl", "--user", args.action, service], check=True)
        print(f"ComfyUI service started; logs: {logs}; use comfy status for process state")
    elif args.action == "stop":
        subprocess.run(["systemctl", "--user", "stop", service], check=True)
    elif args.action == "status":
        return subprocess.run(["systemctl", "--user", "show", service,
                               "--property=ActiveState,SubState,Result,NRestarts,ExecMainCode,ExecMainStatus,MainPID"]).returncode
    else:
        path = logs / ("lifecycle.log" if args.action == "events" else "output.log")
        if not path.exists():
            print("No log yet")
            return 0
        return subprocess.run(["tail", "-n", "80", str(path)]).returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
