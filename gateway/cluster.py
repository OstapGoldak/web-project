import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent

BASE_WORKERS = [
    u.strip()
    for u in os.getenv("WORKER_URLS", "http://localhost:8001,http://localhost:8002").split(",")
    if u.strip()
]
AUTOSCALE = os.getenv("AUTOSCALE", "1") == "1"
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "4"))
SCALE_DOWN_IDLE = float(os.getenv("SCALE_DOWN_IDLE", "30"))
CHECK_INTERVAL = float(os.getenv("SCALE_CHECK_INTERVAL", "2"))
FIRST_DYNAMIC_PORT = int(os.getenv("FIRST_DYNAMIC_PORT", "8010"))

WORKER_MODE = os.getenv("WORKER_MODE", "docker")
WORKER_IMAGE = os.getenv("WORKER_IMAGE", "webproject-worker")
CONTAINER_PREFIX = "webproject-worker-"
CONTAINER_MEMORY = os.getenv("CONTAINER_MEMORY", "512m")
CONTAINER_CPUS = os.getenv("CONTAINER_CPUS", "1")
CONTAINER_DATABASE_URL = os.getenv(
    "CONTAINER_DATABASE_URL",
    "postgresql+psycopg2://postgres:postgres@host.docker.internal:5433/webproject",
)
WORKER_MAX_ACTIVE = os.getenv("MAX_ACTIVE", "2")
READY_TIMEOUT = float(os.getenv("WORKER_READY_TIMEOUT", "30"))
SPAWN_RETRY_PAUSE = float(os.getenv("SPAWN_RETRY_PAUSE", "30"))


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def docker(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout
    )


class Cluster:
    def __init__(self):
        self.lock = threading.RLock()
        self.static = list(BASE_WORKERS)
        self.dynamic = {}
        self.stop_event = threading.Event()
        self.thread = None
        self.ready = WORKER_MODE != "docker"
        self.spawn_blocked_until = 0.0

    def urls(self) -> list[str]:
        with self.lock:
            return self.static + list(self.dynamic)

    def fetch_load(self, url: str) -> dict | None:
        try:
            reply = httpx.get(f"{url}/load", timeout=1.5)
            reply.raise_for_status()
            return reply.json()
        except (httpx.HTTPError, ValueError):
            return None

    def snapshot(self) -> list[dict]:
        result = []
        for url in self.urls():
            load = self.fetch_load(url)
            entry = self.dynamic.get(url)
            result.append(
                {
                    "url": url,
                    "alive": load is not None,
                    "active": load["active"] if load else 0,
                    "queued": load["queued"] if load else 0,
                    "max_active": load["max_active"] if load else 0,
                    "dynamic": entry is not None,
                    "kind": entry["kind"] if entry else "static",
                }
            )
        return result

    def prepare_docker(self) -> bool:
        try:
            if docker("info").returncode != 0:
                print("[autoscale] Docker недоступний: запустіть Docker Desktop або WORKER_MODE=process")
                return False
            leftovers = docker("ps", "-aq", "--filter", f"name={CONTAINER_PREFIX}").stdout.split()
            if leftovers:
                docker("rm", "-f", *leftovers)
            if docker("image", "inspect", WORKER_IMAGE).returncode != 0:
                print(f"[autoscale] збираю образ {WORKER_IMAGE}")
                build = docker(
                    "build", "-f", "Dockerfile.worker", "-t", WORKER_IMAGE, str(ROOT), timeout=900
                )
                if build.returncode != 0:
                    print(f"[autoscale] не вдалося зібрати образ:\n{build.stderr[-1500:]}")
                    return False
            return True
        except (OSError, subprocess.SubprocessError) as e:
            print(f"[autoscale] Docker недоступний: {e}")
            return False

    def start_container(self, port: int) -> dict | None:
        name = f"{CONTAINER_PREFIX}{port}"
        docker("rm", "-f", name)
        run = docker(
            "run", "-d", "--rm",
            "--name", name,
            "--memory", CONTAINER_MEMORY,
            "--cpus", CONTAINER_CPUS,
            "--add-host", "host.docker.internal:host-gateway",
            "-p", f"127.0.0.1:{port}:8000",
            "-e", f"DATABASE_URL={CONTAINER_DATABASE_URL}",
            "-e", f"MAX_ACTIVE={WORKER_MAX_ACTIVE}",
            WORKER_IMAGE,
        )
        if run.returncode != 0:
            print(f"[autoscale] docker run помилка: {run.stderr.strip()}")
            return None
        return {"kind": "container", "name": name, "idle_since": None}

    def start_process(self, port: int) -> dict:
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "worker.app:app",
                "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
            ],
            cwd=ROOT,
        )
        return {"kind": "process", "proc": proc, "idle_since": None}

    def is_running(self, entry: dict) -> bool:
        if entry["kind"] == "container":
            check = docker("inspect", "-f", "{{.State.Running}}", entry["name"])
            return check.returncode == 0 and check.stdout.strip() == "true"
        return entry["proc"].poll() is None

    def stop_entry(self, entry: dict):
        if entry["kind"] == "container":
            docker("rm", "-f", entry["name"])
            return
        entry["proc"].terminate()
        try:
            entry["proc"].wait(timeout=5)
        except subprocess.TimeoutExpired:
            entry["proc"].kill()

    def spawn_worker(self) -> str | None:
        port = FIRST_DYNAMIC_PORT
        used = {int(u.rsplit(":", 1)[1]) for u in self.urls()}
        while port in used or not port_is_free(port):
            port += 1
        url = f"http://localhost:{port}"
        entry = self.start_container(port) if WORKER_MODE == "docker" else self.start_process(port)
        if entry is None:
            return None
        deadline = time.monotonic() + READY_TIMEOUT
        while time.monotonic() < deadline:
            if not self.is_running(entry):
                return None
            if self.fetch_load(url) is not None:
                with self.lock:
                    self.dynamic[url] = entry
                print(f"[autoscale] запущено воркер {url} ({entry['kind']})")
                return url
            time.sleep(0.5)
        self.stop_entry(entry)
        return None

    def remove_worker(self, url: str):
        with self.lock:
            entry = self.dynamic.pop(url, None)
        if entry:
            self.stop_entry(entry)
            print(f"[autoscale] зупинено воркер {url}")

    def autoscale_step(self):
        with self.lock:
            entries = list(self.dynamic.items())
        for url, entry in entries:
            if not self.is_running(entry):
                with self.lock:
                    self.dynamic.pop(url, None)

        stats = self.snapshot()
        alive = [w for w in stats if w["alive"]]
        saturated = not alive or all(w["active"] + w["queued"] >= w["max_active"] for w in alive)

        if saturated and len(stats) < MAX_WORKERS:
            if time.monotonic() >= self.spawn_blocked_until:
                if self.spawn_worker() is None:
                    self.spawn_blocked_until = time.monotonic() + SPAWN_RETRY_PAUSE
            return

        now = time.monotonic()
        for w in stats:
            if not w["dynamic"]:
                continue
            entry = self.dynamic.get(w["url"])
            if entry is None:
                continue
            if w["active"] + w["queued"] == 0:
                if entry["idle_since"] is None:
                    entry["idle_since"] = now
                elif now - entry["idle_since"] > SCALE_DOWN_IDLE and len(stats) > len(self.static):
                    self.remove_worker(w["url"])
                    return
            else:
                entry["idle_since"] = None

    def loop(self):
        if WORKER_MODE == "docker":
            self.ready = self.prepare_docker()
        while not self.stop_event.wait(CHECK_INTERVAL):
            if not self.ready:
                continue
            try:
                self.autoscale_step()
            except Exception as e:
                print(f"[autoscale] помилка: {e}")

    def start(self):
        if AUTOSCALE and self.thread is None:
            self.thread = threading.Thread(target=self.loop, daemon=True)
            self.thread.start()

    def stop(self):
        self.stop_event.set()
        for url in list(self.dynamic):
            self.remove_worker(url)


cluster = Cluster()
