#!/usr/bin/env python3
"""Worker daemon lifecycle check against real daemons (DEP-PR-06, ADR-48).

Runs the runtime container from ``deploy/compose.yaml`` (the real file: its
hardening, socket-directory mount and network mode, with only the host paths
overridden) on an outer Docker daemon, against a rootless worker daemon you can
stop and start, and walks through:

  1. startup            the runtime becomes ready on the verified daemon;
  2. crash              worker daemon killed: /ready 503 "unavailable", /health 200,
                        the container keeps running, new tasks are refused;
  3. restart            the same daemon starts again (a new socket in the same
                        directory): ready again with no action (no stale mount);
  4. replacement        another daemon answers on the socket path: 503 "mismatch",
                        and it stays so until the original daemon is back;
  5. missing directory  "reboot" with the socket directory absent: Docker refuses
                        to start the runtime and creates nothing at that path;
  6. reboot ordering    runtime started before its daemon: unready, then ready
                        on its own once the daemon starts.

It changes nothing outside the work directory it is given, and runs no task.
Synthetic configuration only. Example (a scratch rootless daemon you control):

    tools/daemon_lifecycle_check.py --work /tmp/lc \\
        --socket-dir "$XDG_RUNTIME_DIR/crowsnest-docker" \\
        --start-cmd 'systemctl --user start docker' \\
        --stop-cmd  'systemctl --user kill -s KILL docker' \\
        --replacement-start-cmd './start-other-daemon.sh' \\
        --replacement-stop-cmd  './stop-other-daemon.sh'
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROD_VAR = "/var/lib/crowsnest/services/agent-runtime/var"
PROJECT = "dep06-lifecycle-check"


def sh(cmd: str) -> None:
    subprocess.run(cmd, shell=True, check=True)


class Check:
    def __init__(self, args: argparse.Namespace) -> None:
        self.a = args
        self.work = Path(args.work).resolve()
        self.results: list[tuple[str, bool, str]] = []

    # --- compose ---------------------------------------------------------------
    def compose(self, *argv: str, check: bool = True, env_extra: dict | None = None):
        env = {
            **os.environ,
            "RUNTIME_UID": str(os.getuid()),
            "RUNTIME_GID": str(os.getgid()),
            "RUNTIME_DOCKER_SOCKET_DIR": self.a.socket_dir,
            **(env_extra or {}),
        }
        if self.a.outer_host:
            env["DOCKER_HOST"] = self.a.outer_host
        cmd = [
            "docker",
            "compose",
            "-p",
            PROJECT,
            "-f",
            str(ROOT / "deploy" / "compose.yaml"),
            "-f",
            str(self.work / "override.yaml"),
            *argv,
        ]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, check=check)

    def prepare(self) -> None:
        var = self.work / "var"
        cfg = self.work / "config"
        for d in (var / "state", var / "workspaces", var / "results", cfg / "agents"):
            d.mkdir(parents=True, exist_ok=True)
        text = (ROOT / "deploy/production/runtime.yaml").read_text()
        text = text.replace(PROD_VAR, str(var))
        # Faster probes so the check runs in seconds; otherwise production as is.
        text = text.replace(
            "readiness: {probe_seconds: 5, max_age_seconds: 30}",
            "readiness: {probe_seconds: 1, max_age_seconds: 10}",
        )
        (cfg / "runtime.yaml").write_text(text)
        (self.work / "override.yaml").write_text(
            json.dumps(
                {
                    "services": {
                        "runtime": {
                            "image": self.a.image,
                            "build": None,
                            "volumes": [
                                f"{cfg}:/srv/agent-runtime/config:ro",
                                f"{var}:{var}:rw",
                                {
                                    "type": "bind",
                                    "source": "${RUNTIME_DOCKER_SOCKET_DIR}",
                                    "target": "/run/crowsnest-docker",
                                    "read_only": True,
                                    "bind": {"create_host_path": False},
                                },
                            ],
                        }
                    }
                }
            )
            .replace('"build": null', '"build": !reset null')
            # JSON is YAML; !override replaces the volume list rather than merging.
            .replace('"volumes": [', '"volumes": !override [')
        )

    # --- probes ----------------------------------------------------------------
    def ready(self) -> tuple[int, str] | None:
        probe = (
            "import json,urllib.request,urllib.error\n"
            "try:\n r=urllib.request.urlopen('http://127.0.0.1:8090/ready',timeout=3);"
            "c=r.status;b=r.read()\n"
            "except urllib.error.HTTPError as e:\n c=e.code;b=e.read()\n"
            "print(c, json.loads(b).get('execution',{}).get('state'))"
        )
        p = self.compose("exec", "-T", "runtime", "python", "-c", probe, check=False)
        if p.returncode != 0:
            return None
        code, state = p.stdout.split()
        return int(code), state

    def health(self) -> int | None:
        probe = (
            "import urllib.request;"
            "print(urllib.request.urlopen('http://127.0.0.1:8090/health',timeout=3).status)"
        )
        p = self.compose("exec", "-T", "runtime", "python", "-c", probe, check=False)
        return int(p.stdout) if p.returncode == 0 else None

    def running(self) -> bool:
        p = self.compose("ps", "--status", "running", "-q", "runtime", check=False)
        return bool(p.stdout.strip())

    def wait_ready(self, want: tuple[int, str], timeout: float = 60) -> tuple[int, str] | None:
        end = time.monotonic() + timeout
        got = None
        while time.monotonic() < end:
            got = self.ready()
            if got == want:
                return got
            time.sleep(0.5)
        return got

    def wait_daemon(self, up: bool, timeout: float = 60) -> None:
        sock = Path(self.a.socket_dir) / "docker.sock"
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            ok = (
                subprocess.run(
                    ["docker", "-H", f"unix://{sock}", "info"],
                    capture_output=True,
                    check=False,
                ).returncode
                == 0
            )
            if ok == up:
                return
            time.sleep(0.5)
        raise RuntimeError(f"daemon did not become {'up' if up else 'down'}")

    def record(self, name: str, ok: bool, detail: str) -> None:
        self.results.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)

    # --- scenario --------------------------------------------------------------
    def run(self) -> int:
        self.prepare()
        try:
            self.scenario()
        finally:
            self.compose("down", "--remove-orphans", "-t", "5", check=False)
        failed = [r for r in self.results if not r[1]]
        print(f"\n{len(self.results) - len(failed)}/{len(self.results)} passed")
        return 1 if failed else 0

    def scenario(self) -> None:
        a = self.a
        self.wait_daemon(True)
        self.compose("up", "-d")
        got = self.wait_ready((200, "ready"))
        self.record("startup", got == (200, "ready"), f"/ready {got}")

        sh(a.stop_cmd)
        self.wait_daemon(False)
        got = self.wait_ready((503, "unavailable"))
        sock_gone = not (Path(a.socket_dir) / "docker.sock").exists()
        self.record(
            "crash",
            got == (503, "unavailable") and self.health() == 200 and self.running(),
            f"/ready {got}, /health {self.health()}, container running {self.running()}, "
            f"socket removed {sock_gone}",
        )

        sh(a.start_cmd)
        self.wait_daemon(True)
        got = self.wait_ready((200, "ready"))
        self.record("restart", got == (200, "ready"), f"/ready {got} with no operator action")

        if a.replacement_start_cmd:
            sh(a.stop_cmd)
            self.wait_daemon(False)
            sh(a.replacement_start_cmd)
            self.wait_daemon(True)
            got = self.wait_ready((503, "mismatch"))
            self.record("replacement", got == (503, "mismatch"), f"/ready {got}")
            sh(a.replacement_stop_cmd)
            self.wait_daemon(False)
            sh(a.start_cmd)
            self.wait_daemon(True)
            got = self.wait_ready((200, "ready"))
            self.record("replacement-cleared", got == (200, "ready"), f"/ready {got}")

        # Reboot with the socket directory not yet created (the runtime user's
        # /run/user/<uid> is a tmpfs, empty after a reboot until the daemon starts).
        self.compose("down", "-t", "5")
        sh(a.stop_cmd)
        self.wait_daemon(False)
        moved = Path(a.socket_dir).with_name(Path(a.socket_dir).name + ".moved")
        os.rename(a.socket_dir, moved)
        try:
            p = self.compose("up", "-d", check=False)
            created = Path(a.socket_dir).exists()
            self.record(
                "missing-directory",
                p.returncode != 0 and not created and "does not exist" in p.stderr,
                f"compose up exit {p.returncode}, path created {created}: "
                f"{p.stderr.strip().splitlines()[-1] if p.stderr.strip() else ''}",
            )
        finally:
            if Path(a.socket_dir).is_dir() and not any(Path(a.socket_dir).iterdir()):
                Path(a.socket_dir).rmdir()
            os.rename(moved, a.socket_dir)
        self.compose("down", "-t", "5", check=False)

        # Runtime first, daemon later (no ordering between them is assumed).
        self.compose("up", "-d")
        got = self.wait_ready((503, "unavailable"))
        self.record("reboot-before-daemon", got == (503, "unavailable"), f"/ready {got}")
        sh(a.start_cmd)
        self.wait_daemon(True)
        got = self.wait_ready((200, "ready"))
        self.record("reboot-daemon-started", got == (200, "ready"), f"/ready {got}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--work", required=True, help="scratch directory (created)")
    ap.add_argument("--socket-dir", required=True, help="the worker daemon's socket directory")
    ap.add_argument("--start-cmd", required=True)
    ap.add_argument("--stop-cmd", required=True, help="should kill, to model a crash")
    ap.add_argument("--replacement-start-cmd")
    ap.add_argument("--replacement-stop-cmd")
    ap.add_argument("--image", default="crowsnest-agent-runtime:dep06-test")
    ap.add_argument("--outer-host", help="DOCKER_HOST of the daemon running the runtime")
    args = ap.parse_args()
    if bool(args.replacement_start_cmd) != bool(args.replacement_stop_cmd):
        ap.error("give both replacement commands or neither")
    if shutil.which("docker") is None:
        ap.error("docker CLI not found")
    return Check(args).run()


if __name__ == "__main__":
    sys.exit(main())
