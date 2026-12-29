"""Static fixture declarations, compatibility, and fail-closed execution."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import tempfile
import tomllib

import pytest

from codegrinder.config import ConfigurationError, load_config
from codegrinder.engine import DefaultOrchestrator, StopWorkflow, validate_roadmap
from codegrinder.fixture_provider import FixtureConnection, FixtureHandle, FixtureOwnership, FixtureStatus
from codegrinder.fixture_spec import FixtureSpecError, parse_fixture_specs
from codegrinder.interfaces import WorkflowContext
from codegrinder.roadmap import RoadmapFormatError, parse_roadmap, roadmap_definition_sha256

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "examples" / "roadmap.v2.md"
ARCHITECTURE = ROOT / "docs" / "FIXTURE_ARCHITECTURE.md"


def examples():
    return [tomllib.loads(block.split("\n```", 1)[0])["fixtures"]
            for block in ARCHITECTURE.read_text().split("```toml\n")[1:]]


def test_documented_definitions_are_strict_and_immutable(tmp_path):
    compose, external = examples()
    for definition, provider in ((compose, "podman-compose"), (external, "external")):
        spec = parse_fixture_specs(definition)["rustfs"]
        assert spec.provider == provider
        assert spec.startup_timeout_seconds == 120
        assert spec.fixture_id == "rustfs"
        assert len(spec.exports) == 5
        with pytest.raises(TypeError):
            spec.settings["invalid"] = True
        if provider == "podman-compose":
            assert spec.exports["QUERVANT_RUSTFS_ENDPOINT"] == "${endpoint.RUSTFS_PORT}"
            with pytest.raises(TypeError):
                spec.settings["ports"]["RUSTFS_PORT"] = 42
        else:
            assert spec.exports["QUERVANT_RUSTFS_SECRET_KEY"] == "${env.QUERVANT_RUSTFS_SECRET_KEY}"
            assert spec.exports["QUERVANT_RUSTFS_BUCKET"] == "${env.QUERVANT_RUSTFS_BUCKET}"
            assert "isolation" not in spec.settings
    doc = ARCHITECTURE.read_text().split("```toml\n")[1].split("\n```", 1)[0]
    path = tmp_path / "grind.toml"
    path.write_text(doc)
    assert load_config(path).fixtures["rustfs"].provider == "podman-compose"
    path.write_text(doc.replace('startup_timeout_seconds = 120', 'startup_timeout_seconds = true'))
    with pytest.raises(ConfigurationError, match="FIXTURE_CONFIG_INVALID"):
        load_config(path)


def test_invalid_fixture_declarations():
    compose, external = examples()
    invalid = [None, [], {"RustFS": compose["rustfs"]}, {"none": compose["rustfs"]},
               {"../bad": compose["rustfs"]}, {"rustfs": 7}]
    for field, value in (
        ("provider", "process"), ("provider", []), ("startup_timeout_seconds", 0),
        ("startup_timeout_seconds", 3601), ("startup_timeout_seconds", True),
        ("unexpected", "field"), ("settings", []), ("readiness", "s3"),
        ("exports", {}), ("exports", []),
    ):
        item = deepcopy(compose)
        item["rustfs"][field] = value
        invalid.append(item)
    for field, value in (
        ("compose_file", "../compose.yml"), ("compose_file", "/tmp/x"),
        ("compose_file", "a\\b"), ("compose_file", ""),
        ("service", "-bad"), ("ports", []), ("ports", {}),
        ("ports", {"bad-name": 9000}), ("ports", {"PORT": 65536}),
        ("generated_env", []), ("generated_env", {"RUSTFS_PORT": "random-secret"}),
        ("generated_env", {"X": "unknown"}),
    ):
        item = deepcopy(compose)
        item["rustfs"]["settings"][field] = value
        invalid.append(item)
    for field, value in (
        ("type", "shell"), ("endpoint", "${undefined}"), ("region", "$HOME"),
        ("access_key", "literal-credential"), ("secret_key", "${namespace}"),
        ("health_path", "//other"), ("health_path", "no-slash"),
    ):
        item = deepcopy(compose)
        item["rustfs"]["readiness"][field] = value
        invalid.append(item)
    for env in ([], "NAME", ["A", "A"], ["bad-name"], [7]):
        item = deepcopy(external)
        item["rustfs"]["settings"]["environment"] = env
        invalid.append(item)
    for key, value in (("bad-name", "x"), ("VALID", "${generated.MISSING}"),
                       ("VALID", "prefix-${namespace}"), ("VALID", "\n"), ("VALID", 1)):
        item = deepcopy(compose)
        item["rustfs"]["exports"][key] = value
        invalid.append(item)
    missing = deepcopy(compose)
    del missing["rustfs"]["settings"]
    invalid.append(missing)
    for candidate in invalid:
        with pytest.raises(FixtureSpecError, match="FIXTURE_CONFIG_INVALID"):
            parse_fixture_specs(candidate)


def test_http_readiness_and_external_explicit_exports():
    spec = parse_fixture_specs({"test": {
        "provider": "external",
        "settings": {"environment": ["URL"]},
        "readiness": {"type": "http", "endpoint": "${env.URL}"},
        "exports": {"TEST_URL": "${env.URL}"},
    }})["test"]
    assert spec.readiness["type"] == "http"
    assert dict(spec.exports) == {"TEST_URL": "${env.URL}"}


def test_roadmap_fixture_requirements_and_legacy_fingerprint():
    raw = SAMPLE.read_text()
    old = parse_roadmap(raw)
    assert "fixtures" not in old["prs"][0]
    text = raw.replace("### Checks", "### Fixtures\n- rustfs\n- etcd\n\n### Checks", 1)
    new = parse_roadmap(text)
    validate_roadmap(new)
    assert new["prs"][0]["fixtures"] == ["rustfs", "etcd"]
    assert "fixtures" not in new["prs"][1]
    assert roadmap_definition_sha256(old) != roadmap_definition_sha256(new)
    del new["prs"][0]["fixtures"]
    assert roadmap_definition_sha256(old) == roadmap_definition_sha256(new)
    for section in ("", "- RustFS", "- none", "- rustfs\n- rustfs", "- ../bad"):
        with pytest.raises(RoadmapFormatError):
            parse_roadmap(raw.replace("### Checks", f"### Fixtures\n{section}\n\n### Checks", 1))
    for value in ([], "rustfs", ["RustFS"], ["rustfs", "rustfs"]):
        new["prs"][0]["fixtures"] = value
        with pytest.raises(StopWorkflow, match="ROADMAP_INVALID"):
            validate_roadmap(new)


def test_execution_refused_before_state_creation():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        repo = root / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        guide = root / "guide.md"
        guide.write_text("# Guide\nPlan the work.")
        roadmap = root / "roadmap.md"
        state = root / "state"
        roadmap.write_text(SAMPLE.read_text().replace("### Checks", "### Fixtures\n- rustfs\n\n### Checks", 1))
        context = WorkflowContext(repo, roadmap, state, guide=guide)
        with pytest.raises(StopWorkflow, match="FIXTURE_EXECUTION_UNAVAILABLE"):
            DefaultOrchestrator(context)
        assert not state.exists()
        roadmap.write_text(SAMPLE.read_text())
        context = WorkflowContext(repo, roadmap, state, guide=guide,
                                  fixture_specs=parse_fixture_specs(examples()[0]))
        with pytest.raises(StopWorkflow, match="FIXTURE_EXECUTION_UNAVAILABLE"):
            DefaultOrchestrator(context)
        assert not state.exists()


def test_provider_contract_separates_resource_and_connection():
    handle = FixtureHandle("rustfs", "podman-compose", "owned-id",
                           FixtureOwnership.ATTEMPT, ("resource-id",))
    assert handle.ownership == FixtureOwnership.ATTEMPT
    assert FixtureStatus.READY == "READY"
    connection = FixtureConnection({"TEST_SECRET": "test-only-value"})
    assert "test-only-value" not in repr(connection)
    assert not hasattr(handle, "environment")


def test_repository_self_hosting_configuration():
    config = load_config(ROOT / "grind.toml", cwd=ROOT)
    assert config.roadmap_path == ROOT / "docs/roadmap/fixtures/ROADMAP.md"
    assert config.guide_path is None
    assert config.merge_mode == "auto"
    assert config.attempt_limits == dict.fromkeys(("plan", "code", "review", "blocker"), 15)
    assert config.attempt_routes["code"]["overrides"][0]["from_attempt"] == 6
    assert not config.fixtures
    roadmap = parse_roadmap(config.roadmap_path.read_text())
    validate_roadmap(roadmap)
    assert roadmap["merge_mode"] == "auto"
    assert roadmap["required_checks"] == ["quality"]
    assert [pr["id"] for pr in roadmap["prs"]] == [
        "FIXTURE-01", "FIXTURE-02", "FIXTURE-03", "FIXTURE-03-B", "FIXTURE-03-C",
        "FIXTURE-03-D", "FIXTURE-03-E", "FIXTURE-04", "FIXTURE-04-B", "FIXTURE-04-C",
        "FIXTURE-05", "FIXTURE-05-B", "FIXTURE-06", "FIXTURE-06-B", "FIXTURE-06-C",
        "FIXTURE-07", "FIXTURE-07-B", "FIXTURE-07-C", "FIXTURE-07-D",
        "FIXTURE-08", "FIXTURE-08-B", "FIXTURE-08-C",
    ]
    assert [pr["status"] for pr in roadmap["prs"][:2]] == ["DONE", "DONE"]
    assert all(pr["status"] in ("PENDING", "IN_PROGRESS", "DONE", "BLOCKED", "FAILED", "STOPPED")
               for pr in roadmap["prs"][2:])
    assert all(pr["depends_on"] == [roadmap["prs"][i - 1]["id"]]
               for i, pr in enumerate(roadmap["prs"]) if i)
