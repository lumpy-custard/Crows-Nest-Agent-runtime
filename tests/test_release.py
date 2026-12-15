"""Release integrity (docs/RELEASE.md): one version everywhere, pinned bases.

The acceptance of 8eb6183 found it shipped as package 0.8.0 under a changelog
heading of 0.8.1, with ``__version__`` 0.1.0. These tests stop that recurring.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

import crowsnest_runtime

ROOT = Path(__file__).resolve().parents[1]
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}(\s|$)")


def test_the_version_is_semantic():
    assert re.fullmatch(r"\d+\.\d+\.\d+", VERSION)


def test_every_version_declaration_agrees():
    service = yaml.safe_load((ROOT / "service.yaml").read_text())
    assert service["metadata"]["version"] == VERSION
    assert crowsnest_runtime.__version__ == VERSION
    compose = yaml.safe_load((ROOT / "deploy" / "compose.yaml").read_text())
    assert compose["services"]["runtime"]["image"] == f"crowsnest-agent-runtime:{VERSION}"
    prod = yaml.safe_load((ROOT / "deploy" / "production" / "runtime.yaml").read_text())
    assert prod["execution"]["image"] == f"crowsnest-runtime-worker:{VERSION}"


def test_the_changelog_leads_with_this_version():
    headings = [
        line
        for line in (ROOT / "docs" / "CHANGELOG.md").read_text().splitlines()
        if line.startswith("## ")
    ]
    # Nothing unreleased sits above the release being prepared.
    assert headings[0].startswith(f"## [{VERSION}]"), headings[0]


def test_production_never_names_a_mutable_worker_image():
    prod = yaml.safe_load((ROOT / "deploy" / "production" / "runtime.yaml").read_text())
    assert not prod["execution"]["image"].endswith(":latest")


def test_every_base_image_is_pinned_by_digest():
    for dockerfile in sorted((ROOT / "docker").glob("*.Dockerfile")):
        froms = [
            line.split()[1]
            for line in dockerfile.read_text().splitlines()
            if line.strip().upper().startswith("FROM ")
        ]
        assert froms, dockerfile
        for image in froms:
            assert DIGEST.search(image + " "), f"{dockerfile.name}: {image} is not pinned"
