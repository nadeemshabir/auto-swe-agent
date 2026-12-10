"""
tests/test_api_image_pins.py
docker/api.Dockerfile installs the versions requirements.txt pins.

The api and migrate images (both built from docker/api.Dockerfile) install a
trimmed package set rather than all of requirements.txt. That set used to be
unpinned (`sqlalchemy>=2.0`, ...), so every rebuild took the newest releases:
SQLAlchemy 2.1 made psycopg 3 the default driver for postgresql:// URLs, the
image had only psycopg2, and on the next deploy the migrate container failed
and the api never started. The image now takes those packages' lines from
requirements.txt, and these tests hold it to that.

Pinning the top-level packages was not enough: kombu, which Celery pulls in,
is not pinned, and kombu 5.7 stopped declaring `packaging` while its Redis
transport still imports it. The api image had no `packaging`, so every
enqueue (POST /runs and each webhook) failed with a 500. requirements.txt now
pins `packaging` itself, and the image's build imports the Redis transport and
the PostgreSQL driver, so such a release fails the build instead of the deploy.

No Docker and no network: the Dockerfile's install step runs under /bin/sh
against the real requirements.txt with a stub pip.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API_DOCKERFILE = ROOT / "docker" / "api.Dockerfile"
REQUIREMENTS = ROOT / "requirements.txt"


def _logical_lines(text: str) -> list[str]:
    """Dockerfile lines with backslash continuations joined."""
    out, cur = [], ""
    for line in text.splitlines():
        if line.rstrip().endswith("\\"):
            cur += line.rstrip()[:-1] + " "
        else:
            out.append(cur + line)
            cur = ""
    return out


def _api_packages_and_install_step() -> tuple[str, str]:
    lines = _logical_lines(API_DOCKERFILE.read_text())
    for i, line in enumerate(lines):
        m = re.match(r'ARG API_PACKAGES="([^"]+)"', line.strip())
        if m:
            run = lines[i + 1].strip()
            assert run.startswith("RUN "), "the install step must follow the ARG"
            return m.group(1), run[len("RUN "):]
    raise AssertionError("docker/api.Dockerfile has no ARG API_PACKAGES")


def test_every_pip_install_in_the_api_image_is_pinned():
    """No version range and no bare package name reaches pip."""
    text = API_DOCKERFILE.read_text()
    installs = [l for l in _logical_lines(text) if "pip install" in l]
    assert installs, "docker/api.Dockerfile installs nothing"
    for line in installs:
        assert "-r /tmp/api-requirements.txt" in line, line
        assert not re.search(r"[<>~!]=|>\s*\d", line), line


def test_each_api_package_has_exactly_one_pinned_line():
    packages, _ = _api_packages_and_install_step()
    reqs = REQUIREMENTS.read_text().splitlines()
    for pkg in packages.split():
        hits = [l for l in reqs if re.match(rf"(?i)^{pkg}==\S+", l)]
        assert len(hits) == 1, f"{pkg}: {hits or 'no pinned line'} in requirements.txt"


def test_install_step_installs_the_pinned_lines(tmp_path):
    """Run the RUN step as the build would, with pip replaced by a stub."""
    packages, step = _api_packages_and_install_step()
    work = tmp_path / "app"
    work.mkdir()
    (work / "requirements.txt").write_text(REQUIREMENTS.read_text())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    got = tmp_path / "installed.txt"
    pip = bin_dir / "pip"
    pip.write_text(f'#!/bin/sh\n[ "$3" = "-r" ] && cp "$4" "{got}"\n')
    pip.chmod(pip.stat().st_mode | stat.S_IEXEC)

    script = step.replace("/tmp/", f"{tmp_path}/")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "API_PACKAGES": packages}
    subprocess.run(["/bin/sh", "-c", script], cwd=work, env=env, check=True)

    installed = got.read_text().splitlines()
    assert len(installed) == len(packages.split())
    assert all("==" in l for l in installed)
    assert any(l.startswith("sqlalchemy==2.0.") for l in installed), installed
    assert any(l.startswith("psycopg2-binary==") for l in installed), installed
    assert any(l.startswith("packaging==") for l in installed), installed


def test_install_step_fails_when_a_package_loses_its_pin(tmp_path):
    packages, step = _api_packages_and_install_step()
    work = tmp_path / "app"
    work.mkdir()
    reqs = REQUIREMENTS.read_text().replace("sqlalchemy==", "sqlalchemy>=")
    (work / "requirements.txt").write_text(reqs)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pip = bin_dir / "pip"
    pip.write_text("#!/bin/sh\nexit 0\n")
    pip.chmod(pip.stat().st_mode | stat.S_IEXEC)

    script = step.replace("/tmp/", f"{tmp_path}/")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "API_PACKAGES": packages}
    r = subprocess.run(["/bin/sh", "-c", script], cwd=work, env=env)
    assert r.returncode != 0


def test_build_imports_the_celery_transport_and_the_postgres_driver():
    """The import check runs in the image build, and works with the pins."""
    lines = _logical_lines(API_DOCKERFILE.read_text())
    checks = [l for l in lines if l.startswith("RUN python -c ") and "kombu.transport.redis" in l]
    assert len(checks) == 1, "docker/api.Dockerfile must import kombu's Redis transport at build time"
    code = re.match(r'RUN python -c "(.+)"$', checks[0].strip()).group(1)
    assert "create_engine('postgresql://" in code
    # Same code, against this environment's packages (installed from requirements.txt).
    subprocess.run([sys.executable, "-c", code], check=True)
