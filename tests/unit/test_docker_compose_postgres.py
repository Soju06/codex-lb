from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml


def _compose() -> dict[str, Any]:
    repo_root = Path(__file__).resolve().parents[2]
    return yaml.safe_load((repo_root / "docker-compose.yml").read_text(encoding="utf-8"))


def test_postgres_compose_service_sizes_dev_shm_for_parallel_query() -> None:
    postgres = _compose()["services"]["postgres"]

    # Docker's default 64MB /dev/shm makes PostgreSQL parallel hash joins fail
    # with "could not resize shared memory segment ... No space left on
    # device" once they spill past the segment. Keep an explicit >= 1GB size.
    assert postgres["shm_size"] == "1gb"


def test_postgres18_compose_upgrade_helper_is_digest_pinned() -> None:
    services = _compose()["services"]
    postgres = services["postgres"]
    upgrade = services["postgres-upgrade"]

    assert postgres["image"] == "postgres:18-alpine"
    assert postgres["volumes"] == ["codex-lb-postgres-data:/var/lib/postgresql"]

    entrypoint = postgres["entrypoint"]
    assert entrypoint[:2] == ["sh", "-ceu"]
    guard = entrypoint[2]
    assert "/var/lib/postgresql/PG_VERSION" in guard
    assert "/var/lib/postgresql/data/PG_VERSION" in guard
    assert "docker-entrypoint.sh" in guard

    image = upgrade["image"]
    assert image.startswith("pgautoupgrade/pgautoupgrade:18-alpine@sha256:")
    assert len(image.rsplit("@sha256:", 1)[1]) == 64
    assert upgrade["profiles"] == ["postgres-upgrade"]
    assert upgrade["environment"]["PGAUTO_ONESHOT"] == "yes"
    assert upgrade["volumes"] == ["codex-lb-postgres-data:/var/lib/postgresql"]
    assert upgrade["restart"] == "no"


@pytest.mark.parametrize(
    ("markers", "expected_error"),
    [
        ({}, None),
        ({"18/docker": "18"}, None),
        ({"19/docker": "19"}, "docs/database.md#postgresql-19-compose-volume-recovery"),
        ({"18/docker": "18", "19/docker": "19"}, "docs/database.md#postgresql-19-compose-volume-recovery"),
        ({".": "16"}, "pre-Postgres-18"),
        ({"data": "17"}, "nested Postgres 17"),
    ],
)
def test_postgres_compose_entrypoint_checks_volume_before_launch(
    tmp_path: Path, markers: dict[str, str], expected_error: str | None
) -> None:
    volume = tmp_path / "volume"
    for relative_dir, major in markers.items():
        cluster = volume / relative_dir
        cluster.mkdir(parents=True)
        (cluster / "PG_VERSION").write_text(f"{major}\n", encoding="utf-8")

    upstream_entrypoint = tmp_path / "docker-entrypoint.sh"
    upstream_entrypoint.write_text('#!/bin/sh\nprintf "started %s\\n" "$@"\n', encoding="utf-8")
    upstream_entrypoint.chmod(0o700)

    shell, flags, guard, arg0 = _compose()["services"]["postgres"]["entrypoint"]
    guard = guard.replace("$$", "$").replace("/var/lib/postgresql", str(volume))
    result = subprocess.run(
        [shell, flags, guard, arg0],
        capture_output=True,
        text=True,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        check=False,
        timeout=5,
    )

    if expected_error is None:
        assert result.returncode == 0
        assert result.stdout == "started postgres\n"
        assert result.stderr == ""
    else:
        assert result.returncode == 1
        assert result.stdout == ""
        assert expected_error in result.stderr
