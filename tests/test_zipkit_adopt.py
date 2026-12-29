from __future__ import annotations

import json

from zipkit import store
from zipkit.settings import ZipkitSettings
from zipkit.supervisor import Supervisor


def _write_pkg(root, pkg_id: str, version: str, *, port: int, pid: int) -> None:
    package_dir = store.package_dir(root, pkg_id)
    package_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "package.json").write_text(
        json.dumps({"pkg_id": pkg_id, "slug": "demo", "name": "Demo", "versions": [version]}),
        encoding="utf-8",
    )
    store.write_state(
        root,
        pkg_id,
        {
            "active_version": version,
            "enabled": True,
            "status": "installed",
            "port": port,
            "pid": pid,
            "started_at": "2026-12-25T00:00:00",
        },
    )
    vdir = store.version_dir(root, pkg_id, version)
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "runner.py").write_text("", encoding="utf-8")


async def test_adopt_running_runner_from_state(tmp_path, monkeypatch) -> None:
    settings = ZipkitSettings(dir=str(tmp_path), token="t", admin_port=28020)
    _write_pkg(tmp_path, "demo", "1.0.0", port=18001, pid=4242)
    supervisor = Supervisor(settings)

    async def healthy(*_args, **_kwargs):
        return [{"name": "echo"}]

    monkeypatch.setattr(supervisor, "_await_healthy", healthy)
    monkeypatch.setattr(
        "zipkit.supervisor._runner_cmdline",
        lambda pid: [
            "/x/runner.py",
            str(store.version_dir(tmp_path, "demo", "1.0.0") / "runner.py"),
            "--pkg",
            "demo",
            "--version",
            "1.0.0",
            "--port",
            "18001",
        ],
    )
    monkeypatch.setattr("zipkit.supervisor._pid_alive", lambda pid: True)

    state = await supervisor.start("demo", "1.0.0")
    assert state["port"] == 18001
    managed = supervisor.get("demo", "1.0.0")
    assert managed is not None
    assert managed.extern_pid == 4242

    supervisor.release_runners()
    assert supervisor._procs == {}


async def test_stale_state_pid_falls_back(tmp_path, monkeypatch) -> None:
    settings = ZipkitSettings(dir=str(tmp_path), token="t", admin_port=28020)
    _write_pkg(tmp_path, "demo", "1.0.0", port=18001, pid=999999)
    supervisor = Supervisor(settings)
    monkeypatch.setattr("zipkit.supervisor._runner_cmdline", lambda pid: [])

    spawned = {}

    async def fake_spawn(pkg_id: str, version: str):
        spawned["called"] = (pkg_id, version)
        return {"pkg_id": pkg_id, "active_version": version, "port": 18123}

    monkeypatch.setattr(supervisor, "_spawn", fake_spawn)
    state = await supervisor.start("demo", "1.0.0")
    assert spawned["called"] == ("demo", "1.0.0")
    assert state["port"] == 18123
