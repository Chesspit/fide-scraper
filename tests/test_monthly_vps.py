"""Monatslauf auf dem VPS (Review F-21): Wrapper scripts/monthly_update_vps.sh
und die Einmal-Dienste "monthly"/"enrich" in deploy/infomaniak/docker-compose.yml.

Der Wrapper läuft mit Attrappen für docker und curl (PATH), so dass weder
Docker noch Netz nötig sind: geprüft werden HOLD, Sperre, Exit-Code und
welche Healthchecks-Pings abgehen.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "monthly_update_vps.sh"
COMPOSE = ROOT / "deploy" / "infomaniak" / "docker-compose.yml"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash fehlt")


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def env(tmp_path):
    """Isolierte Umgebung: HOME, Repo-Ordner, Attrappen für docker/curl/flock."""
    home = tmp_path / "home"
    (home / ".config" / "fide-scraper").mkdir(parents=True)
    repo = tmp_path / "repo"
    (repo / "deploy" / "infomaniak").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    pings = tmp_path / "pings.log"
    # docker: Aufruf protokollieren, Exit-Code aus DOCKER_RC
    _stub(bin_dir / "docker", f'echo "$*" >> "{calls}"; echo "container-ausgabe"; exit "${{DOCKER_RC:-0}}"\n')
    # curl: letztes Argument ist die URL
    _stub(bin_dir / "curl", f'echo "${{@: -1}}" >> "{pings}"\n')
    if shutil.which("flock") is None:   # macOS: flock fehlt → immer frei
        _stub(bin_dir / "flock", "exit 0\n")
    (home / ".config" / "fide-scraper" / "monthly_healthcheck_url").write_text(
        "https://hc.example/uuid")
    e = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(home),
        "FIDE_REPO": str(repo),
        "TMPDIR": str(tmp_path),
    }
    return {"env": e, "home": home, "calls": calls, "pings": pings, "tmp": tmp_path}


def _run(env, job, **extra):
    e = dict(env["env"], **extra)
    return subprocess.run(["bash", str(WRAPPER), job], env=e, capture_output=True, text=True)


def _lines(p: Path) -> list[str]:
    return p.read_text().splitlines() if p.exists() else []


def test_unknown_job_is_rejected(env):
    r = _run(env, "irgendwas")
    assert r.returncode == 2
    assert not env["calls"].exists()


def test_monthly_success_pings_start_and_success(env):
    r = _run(env, "monthly")
    assert r.returncode == 0
    assert _lines(env["calls"]) == ["compose --profile jobs run --rm -T monthly"]
    assert _lines(env["pings"]) == ["https://hc.example/uuid/start", "https://hc.example/uuid"]
    log = (env["home"] / "backups" / "fide-scraper" / "monthly.log").read_text()
    assert "container-ausgabe" in log and "fertig (Exit 0)" in log


def test_monthly_failure_pings_fail_and_returns_code(env):
    r = _run(env, "monthly", DOCKER_RC="137")
    assert r.returncode == 137
    assert _lines(env["pings"]) == ["https://hc.example/uuid/start", "https://hc.example/uuid/fail"]
    log = (env["home"] / "backups" / "fide-scraper" / "monthly.log").read_text()
    assert "Speicherlimit" in log


def test_enrich_success_only_logs(env):
    """Die Anreicherung trägt den täglichen Check nicht: kein Erfolgs-Ping."""
    r = _run(env, "enrich")
    assert r.returncode == 0
    assert _lines(env["calls"]) == ["compose --profile jobs run --rm -T enrich"]
    assert _lines(env["pings"]) == ["https://hc.example/uuid/log"]
    assert (env["home"] / "backups" / "fide-scraper" / "resolve" / "pending.log").exists()


def test_enrich_failure_alerts(env):
    r = _run(env, "enrich", DOCKER_RC="1")
    assert r.returncode == 1
    assert _lines(env["pings"]) == ["https://hc.example/uuid/fail"]


def test_hold_stops_both_jobs(env):
    (env["home"] / "HOLD_FIDE_MONTHLY_UPDATE").write_text("Wartung\n")
    for job in ("monthly", "enrich"):
        r = _run(env, job)
        assert r.returncode == 0
    assert not env["calls"].exists()
    # Monatslauf hält den Check grün, die Anreicherung pingt gar nicht
    assert _lines(env["pings"]) == ["https://hc.example/uuid"]
    assert "Wartung" in (env["home"] / "backups" / "fide-scraper" / "monthly.log").read_text()


def test_without_ping_url_still_runs(env):
    (env["home"] / ".config" / "fide-scraper" / "monthly_healthcheck_url").unlink()
    r = _run(env, "monthly")
    assert r.returncode == 0
    assert not env["pings"].exists()
    assert "ohne Alerting" in (env["home"] / "backups" / "fide-scraper" / "monthly.log").read_text()


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock fehlt (macOS)")
def test_lock_prevents_parallel_run(env):
    lock = Path("/tmp/fide-monthly.lock")
    with open(lock, "w") as fh:
        held = subprocess.Popen(["flock", "-n", str(lock), "sleep", "5"])
        try:
            import time
            time.sleep(0.3)
            r = _run(env, "monthly")
        finally:
            held.kill()
            held.wait()
    assert r.returncode == 0
    assert not env["calls"].exists()


# ── Compose ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def services():
    return yaml.safe_load(COMPOSE.read_text())["services"]


@pytest.mark.parametrize("name", ["monthly", "enrich"])
def test_jobs_never_start_with_up(services, name):
    svc = services[name]
    assert svc["profiles"] == ["jobs"]
    assert "restart" not in svc
    assert "ports" not in svc
    assert svc["image"] == "infomaniak-worker"
    assert "build" not in svc          # Image kommt aus "docker compose build worker"
    assert svc["user"] == "1001:1001"


def test_monthly_runs_in_container_mode_without_enrichment(services):
    env = services["monthly"]["environment"]
    assert env["FIDE_IN_CONTAINER"] == "1"
    assert env["FIDE_RESOLVE_PENDING"] == "0"
    assert services["monthly"]["mem_limit"] == "1g"


def test_only_monthly_may_write_data(services):
    assert "../../data:/app/data:ro" in services["worker"]["volumes"]
    assert "../../data:/app/data" in services["monthly"]["volumes"]


def test_enrich_has_memory_headroom(services):
    assert services["enrich"]["mem_limit"] == "2g"
    assert "--pending" in services["enrich"]["command"]
    assert "--ratings-parquet" not in services["enrich"]["command"]


def test_worker_image_contains_scripts_and_tools():
    dockerfile = (ROOT / "orchestrator" / "Dockerfile").read_text()
    assert "COPY scripts/" in dockerfile
    assert "curl" in dockerfile and "unzip" in dockerfile


def test_monthly_script_has_no_ssh_in_container_mode():
    """Im Container geht alles über orch_python; ssh nur im Mac-Zweig."""
    s = (ROOT / "scripts" / "monthly_update.sh").read_text()
    code = [l for l in s.splitlines() if not l.lstrip().startswith("#")]
    ssh_lines = [l for l in code if "ssh " in l]
    assert len(ssh_lines) == 2, ssh_lines   # orch_python (Mac-Zweig) + HOLD-Prüfung (Mac-Zweig)
    assert subprocess.run(["bash", "-n", str(ROOT / "scripts" / "monthly_update.sh")]).returncode == 0
