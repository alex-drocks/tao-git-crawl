from __future__ import annotations

import json
from pathlib import Path

import pytest

from tao_git_crawl.activity_filter import is_credited_change
from tao_git_crawl.attribution import TURBOVISION_TRANSFER
from tao_git_crawl.models import CreditExclusion, SubnetIdentityRecord
from tao_git_crawl.overrides import ResolverConfig, SubnetOverride, TargetOverride
from tao_git_crawl.registry import (
    DEFAULT_REGISTRY_REPO_PATH,
    DEFAULT_REGISTRY_SCHEMA_VERSION,
    RegistryError,
    load_built_in_registry,
    load_registry,
    load_registry_from_path,
    load_registry_from_remote,
    merge_registries,
    parse_registry_json,
    resolver_config_from_registry,
)
from tao_git_crawl.resolver import resolve_subnets

GOOD_REGISTRY = {
    "schema_version": DEFAULT_REGISTRY_SCHEMA_VERSION,
    "updated_at": "2026-07-29T00:00:00Z",
    "overrides": {
        "64": {
            "replace": True,
            "targets": [{"kind": "owner", "url": "https://github.com/chutesai"}],
            "note": "Chutes",
        },
        "1": {
            "replace": False,
            "targets": [{"kind": "repository", "url": "https://github.com/alice/api"}],
        },
    },
}


def test_parse_registry_json_valid():
    registry = parse_registry_json(json.dumps(GOOD_REGISTRY))
    assert set(registry.overrides) == {1, 64}
    assert registry.overrides[64].replace is True
    assert registry.overrides[64].targets == (
        TargetOverride(kind="owner", url="https://github.com/chutesai"),
    )
    assert registry.overrides[1].replace is False


@pytest.mark.parametrize(
    "source",
    [
        {"overrides": {}},
        {"schema_version": "tao-git-crawl-registry-v1", "overrides": {}},
        {"schema_version": "tao-git-crawl-registry-v3", "overrides": {}},
        {"schema_version": DEFAULT_REGISTRY_SCHEMA_VERSION, "overrides": []},
    ],
)
def test_parse_registry_json_rejects_invalid_source_document(source):
    with pytest.raises(RegistryError):
        parse_registry_json(json.dumps(source))


def test_parse_registry_json_rejects_registered_at_override_field():
    source = json.loads(json.dumps(GOOD_REGISTRY))
    source["overrides"]["64"]["registered_at"] = 4531295
    with pytest.raises(RegistryError, match="registered_at.*not supported"):
        parse_registry_json(json.dumps(source))


def test_parse_registry_json_invalid_json():
    with pytest.raises(RegistryError, match="invalid JSON"):
        parse_registry_json("not json")


def test_parse_registry_json_bad_netuid_key():
    source = {
        "schema_version": DEFAULT_REGISTRY_SCHEMA_VERSION,
        "overrides": {"abc": {"targets": []}},
    }
    with pytest.raises(RegistryError, match="invalid registry netuid key"):
        parse_registry_json(json.dumps(source))


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"targets": [{"kind": "other", "url": "https://github.com/x"}]}, "target 0"),
        ({"targets": [{"kind": "owner"}]}, "target 0"),
        (
            {"targets": [{"kind": "owner", "url": "https://github.com/x", "confidence": "mega"}]},
            "confidence",
        ),
        ({"replace": "false", "targets": []}, "replace"),
    ],
)
def test_parse_registry_json_rejects_invalid_override_definition(override, message):
    source = {
        "schema_version": DEFAULT_REGISTRY_SCHEMA_VERSION,
        "overrides": {"64": override},
    }
    with pytest.raises(RegistryError, match=message):
        parse_registry_json(json.dumps(source))


def test_load_registry_from_path(tmp_path):
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(GOOD_REGISTRY), encoding="utf-8")
    assert set(load_registry_from_path(path).overrides) == {1, 64}


def test_load_registry_from_path_missing():
    with pytest.raises(RegistryError, match="does not exist"):
        load_registry_from_path("/nonexistent/registry.json")


def test_load_registry_from_remote(monkeypatch):
    calls: list[str] = []

    def fake_fetch(url: str) -> str:
        calls.append(url)
        return json.dumps(GOOD_REGISTRY)

    monkeypatch.setattr("tao_git_crawl.registry._fetch_url_text", fake_fetch)
    registry = load_registry_from_remote("https://registry.example/overrides.json")
    assert set(registry.overrides) == {1, 64}
    assert calls == ["https://registry.example/overrides.json"]


def test_resolver_config_from_registry():
    config = resolver_config_from_registry(parse_registry_json(json.dumps(GOOD_REGISTRY)))
    assert config.default_repository_policy == "repository"
    assert set(config.subnet_overrides) == {1, 64}
    assert resolver_config_from_registry(None).subnet_overrides == {}


def test_merge_registries_later_override_wins():
    extension = parse_registry_json(
        json.dumps(
            {
                "schema_version": DEFAULT_REGISTRY_SCHEMA_VERSION,
                "overrides": {
                    "64": {
                        "replace": False,
                        "targets": [{"kind": "owner", "url": "https://github.com/chutesai-v2"}],
                    },
                    "99": {
                        "targets": [{"kind": "owner", "url": "https://github.com/acme"}],
                    },
                },
            }
        )
    )
    merged = merge_registries(parse_registry_json(json.dumps(GOOD_REGISTRY)), extension)
    assert merged.overrides[64].targets[0].url == "https://github.com/chutesai-v2"
    assert set(merged.overrides) == {1, 64, 99}


def test_built_in_registry_is_target_only():
    assert Path("registry/overrides.json").resolve() == DEFAULT_REGISTRY_REPO_PATH
    registry = load_built_in_registry()
    assert {4, 5, 23, 64} <= registry.overrides.keys()
    for raw_override in registry.raw["overrides"].values():
        assert "registered_at" not in raw_override
        assert all("confidence" not in target for target in raw_override["targets"])


def test_load_registry_local_override(tmp_path):
    custom = tmp_path / "custom.json"
    custom.write_text(
        json.dumps(
            {
                "schema_version": DEFAULT_REGISTRY_SCHEMA_VERSION,
                "overrides": {
                    "99": {"targets": [{"kind": "owner", "url": "https://github.com/acme"}]},
                    "64": {"targets": [{"kind": "owner", "url": "https://github.com/chutesai-v2"}]},
                },
            }
        ),
        encoding="utf-8",
    )
    registry = load_registry(registry_path=custom)
    assert 99 in registry.overrides
    assert registry.overrides[64].targets[0].url == "https://github.com/chutesai-v2"


def _registry_with_override(override: dict) -> str:
    return json.dumps({"schema_version": DEFAULT_REGISTRY_SCHEMA_VERSION, "overrides": {"23": override}})


def test_parse_registry_json_reads_reviewed_credit_exclusions():
    registry = parse_registry_json(
        _registry_with_override(
            {
                "replace": False,
                "targets": [],
                "exclusions": [
                    {"repo": "acme/app", "path": "/vendor-copy/", "reason": "vendored upstream"},
                    {"repo": "acme/app", "commit": "ABC1234DEF", "path": "lib/", "reason": "import commit"},
                ],
            }
        )
    )

    assert registry.overrides[23].exclusions == (
        CreditExclusion(repo="acme/app", reason="vendored upstream", path="vendor-copy/"),
        CreditExclusion(repo="acme/app", reason="import commit", path="lib/", commit="abc1234def"),
    )


@pytest.mark.parametrize(
    ("exclusion", "message"),
    [
        ({"repo": "acme/app", "path": "x/"}, "reason"),
        ({"repo": "acme", "path": "x/", "reason": "r"}, "owner/name"),
        ({"repo": "https://github.com/acme/app", "path": "x/", "reason": "r"}, "owner/name"),
        ({"repo": "acme/app", "commit": "not-a-sha", "reason": "r"}, "hex SHA"),
        ({"repo": "acme/app", "reason": "r"}, "'path', a 'commit', or both"),
        ({"repo": "acme/app", "path": "../x", "reason": "r"}, r"'\.\.'"),
        ({"repo": "acme/app", "path": "x/", "reason": "r", "confidence": "high"}, "unsupported keys"),
        ("acme/app:x/", "must be an object"),
    ],
)
def test_parse_registry_json_rejects_invalid_credit_exclusions(exclusion, message):
    with pytest.raises(RegistryError, match=message):
        parse_registry_json(_registry_with_override({"replace": False, "targets": [], "exclusions": [exclusion]}))


def test_parse_registry_json_rejects_exclusion_only_override_that_would_replace_targets():
    exclusion = {"repo": "acme/app", "path": "x/", "reason": "vendored"}
    with pytest.raises(RegistryError, match="replace to false"):
        parse_registry_json(_registry_with_override({"targets": [], "exclusions": [exclusion]}))


@pytest.mark.parametrize("code_link", [
    "https://github.com/404-Repo/404-gen-subnet",
    "https://github.com/404-Repo/future-protocol",
    "https://github.com/404-Repo/404-base-miner-gpt",
])
def test_built_in_sn17_preserves_chain_target_and_adds_exact_async_miner(code_link):
    registry = load_built_in_registry()
    document = resolve_subnets(
        [SubnetIdentityRecord(netuid=17, subnet_name="404-GEN", github_repo=code_link)],
        target_label="bittensor-subnets",
        config=resolver_config_from_registry(registry),
    )

    expected = {code_link, "https://github.com/404-Repo/404-base-miner-gpt"}
    assert {target.url for target in document.targets} == expected
    assert len(document.targets) == len(expected)
    assert all(target.kind == "repository" and target.netuid == 17 for target in document.targets)
    assert document.fallback_targets == []
    assert document.unresolved == []
    assert registry.overrides[17].replace is False


@pytest.mark.parametrize(("netuid", "primary", "existing", "added"), [
    (81, "reliquadotai/reliquary", "reliquadotai/reliquary-fleet", "reliquadotai/reliquary-mcp"),
    (111, "DeSciClaims/Claims", "DeSciClaims/claims-reference-miner", "DeSciClaims/claims-miner-package"),
])
@pytest.mark.parametrize("chain_link", ["primary", "future", "added"])
def test_built_in_companions_preserve_chain_and_existing_targets(netuid, primary, existing, added, chain_link):
    links = {
        "primary": f"https://github.com/{primary}",
        "future": f"https://github.com/{primary.split('/')[0]}/future-protocol",
        "added": f"https://github.com/{added}",
    }
    registry = load_built_in_registry()
    document = resolve_subnets(
        [SubnetIdentityRecord(netuid=netuid, github_repo=links[chain_link])],
        target_label="bittensor-subnets",
        config=resolver_config_from_registry(registry),
    )

    expected = {links[chain_link], f"https://github.com/{existing}", f"https://github.com/{added}"}
    assert {target.url for target in document.targets} == expected
    assert len(document.targets) == len(expected)
    assert all(target.kind == "repository" and target.netuid == netuid for target in document.targets)
    assert document.fallback_targets == []
    assert document.unresolved == []
    assert registry.overrides[netuid].replace is False


@pytest.mark.parametrize("code_link", [
    "https://github.com/BitMind-AI/yugos",
    "https://github.com/BitMind-AI/future-protocol",
])
def test_built_in_sn34_follows_identity_without_legacy_gasbench(code_link):
    document = resolve_subnets(
        [SubnetIdentityRecord(
            netuid=34, registered_at=3493948, subnet_name="Yugos", github_repo=code_link,
        )],
        target_label="bittensor-subnets",
        config=resolver_config_from_registry(load_built_in_registry()),
    )

    assert [(target.netuid, target.url, target.source_field) for target in document.targets] == [
        (34, code_link, "github_repo"),
    ]
    assert document.fallback_targets == []
    assert document.unresolved == []


@pytest.mark.parametrize(("netuid", "registration", "chain_url", "expected"), [
    (44, 3550319, "https://github.com/score-technologies/turbovision", "approved"),
    (44, 3550319, " HTTPS://GITHUB.COM/Score-Technologies/TurboVision/ ", "approved"),
    (44, 3550319, "https://github.com/webuildautonomy/turbovision", "webuildautonomy/turbovision"),
    (44, 3550319, "https://github.com/webuildautonomy/new-project", "webuildautonomy/new-project"),
    (44, 3550319, "https://github.com/score-technologies/turbovision?tab=readme", "score-technologies/turbovision"),
    (44, 3550319, "https://github.com/score-technologies/turbovision/tree/main", "score-technologies/turbovision"),
    (44, 9806783, "https://github.com/score-technologies/turbovision", "score-technologies/turbovision"),
    (44, 9806783, "https://github.com/different-team/new-subnet", "different-team/new-subnet"),
    (44, None, "https://github.com/score-technologies/turbovision", "score-technologies/turbovision"),
    (80, 3550319, "https://github.com/score-technologies/turbovision", "score-technologies/turbovision"),
])
def test_sn44_transfer_requires_the_exact_registered_identity(netuid, registration, chain_url, expected):
    document = resolve_subnets(
        [SubnetIdentityRecord(netuid=netuid, registered_at=registration, github_repo=chain_url,
                              chain_genesis=TURBOVISION_TRANSFER.chain_genesis)],
        target_label="bittensor-subnets",
        config=resolver_config_from_registry(load_built_in_registry()),
    )

    target, = document.targets
    if expected == "approved":
        assert target.repo_full_name == "webuildautonomy/turbovision"
        assert target.source_field == "manual_override"
        assert target.expected_repository_id == 1050988187
    else:
        assert target.repo_full_name == expected
        assert target.source_field == "github_repo"
        assert target.expected_repository_id is None
    assert "expected_repository_id" not in document.to_dict()["targets"][0]
    assert document.fallback_targets == []
    assert document.unresolved == []


@pytest.mark.parametrize("snapshot_fields", [{}, {"note": "Repository ID 1", "repository_id": 1}])
@pytest.mark.parametrize("override_options", [{}, {"replace": False}])
@pytest.mark.parametrize(("registration", "chain_slug", "expected_slug", "expected_id"), [
    (3550319, "score-technologies/turbovision", "webuildautonomy/turbovision", 1050988187),
    (None, "score-technologies/turbovision", "score-technologies/turbovision", None),
    (3550319, "webuildautonomy/current-project", "webuildautonomy/current-project", None),
])
def test_sn44_legacy_registry_snapshot_cannot_change_scope_or_pin(
    snapshot_fields, override_options, registration, chain_slug, expected_slug, expected_id,
):
    registry = parse_registry_json(json.dumps({
        "schema_version": DEFAULT_REGISTRY_SCHEMA_VERSION,
        "overrides": {"44": {"targets": [
            {"kind": "repository", "url": "https://github.com/WebuildAutonomy/TurboVision/"},
            {"url": "https://github.com/webuildautonomy/turbovision"},
            {"url": "https://github.com/WebuildAutonomy/TurboVision.git/"},
            {"url": "https://github.com/webuildautonomy/turbovision/tree/main"},
        ], **snapshot_fields, **override_options}},
    }))
    document = resolve_subnets(
        [SubnetIdentityRecord(netuid=44, registered_at=registration,
                              github_repo=f"https://github.com/{chain_slug}",
                              chain_genesis=TURBOVISION_TRANSFER.chain_genesis)],
        target_label="bittensor-subnets",
        config=resolver_config_from_registry(registry),
    )

    target, = document.targets
    assert target.repo_full_name == expected_slug
    assert target.expected_repository_id == expected_id
    assert document.fallback_targets == []


def test_sn44_missing_chain_link_uses_ordinary_discovery():
    document = resolve_subnets(
        [SubnetIdentityRecord(netuid=44, registered_at=3550319, description="https://github.com/other/project",
                              chain_genesis=TURBOVISION_TRANSFER.chain_genesis)],
        target_label="test",
    )
    target, = document.targets
    assert target.repo_full_name == "other/project"
    assert target.expected_repository_id is None
    assert document.fallback_targets == []


@pytest.mark.parametrize("replace", [True, False])
def test_sn44_nonmatching_override_keeps_ordinary_precedence(replace):
    record = SubnetIdentityRecord(netuid=44, registered_at=3550319,
                                  github_repo="https://github.com/score-technologies/turbovision",
                                  chain_genesis=TURBOVISION_TRANSFER.chain_genesis)
    override = SubnetOverride(replace=replace, targets=(
        TargetOverride(kind="repository", url="https://github.com/other/project"),
    ))
    document = resolve_subnets([record], target_label="test", config=ResolverConfig(subnet_overrides={44: override}))

    assert [(target.repo_full_name, target.expected_repository_id) for target in document.targets] == (
        [("other/project", None)] if replace else [("other/project", None), ("webuildautonomy/turbovision", 1050988187)]
    )
    assert [(target.repo_full_name, target.expected_repository_id) for target in document.fallback_targets] == (
        [("webuildautonomy/turbovision", 1050988187)] if replace else []
    )


def test_sn44_mixed_override_preserves_other_targets_and_pins_both_transfer_urls():
    record = SubnetIdentityRecord(netuid=44, registered_at=3550319,
                                  github_repo="https://github.com/score-technologies/turbovision",
                                  chain_genesis=TURBOVISION_TRANSFER.chain_genesis)
    override = SubnetOverride(targets=tuple(
        TargetOverride(kind="repository", url=f"https://github.com/{slug}")
        for slug in ("score-technologies/turbovision", "webuildautonomy/turbovision", "other/project")
    ))
    document = resolve_subnets([record], target_label="test", config=ResolverConfig(subnet_overrides={44: override}))

    assert [(target.repo_full_name, target.expected_repository_id) for target in document.targets] == [
        ("other/project", None), ("webuildautonomy/turbovision", 1050988187),
    ]
    assert document.fallback_targets == []


@pytest.mark.parametrize("genesis", [None, "0x" + "a" * 64])
def test_sn44_unverified_chain_does_not_activate_transfer(genesis):
    record = SubnetIdentityRecord(netuid=44, registered_at=3550319,
                                  github_repo="https://github.com/score-technologies/turbovision",
                                  chain_genesis=genesis)
    document = resolve_subnets([record], target_label="test")
    target, = document.targets
    assert target.repo_full_name == "score-technologies/turbovision"
    assert target.expected_repository_id is None


@pytest.mark.parametrize("code_link", [
    "https://github.com/nepher-ai/nepher-subnet",
    "https://github.com/nepher-ai/eval-nav",
])
def test_built_in_sn49_keeps_primary_and_adds_exact_cli_and_evaluator(code_link):
    registry = load_built_in_registry()
    document = resolve_subnets(
        [SubnetIdentityRecord(
            netuid=49, registered_at=6783158, subnet_name="Nepher Robotics", github_repo=code_link,
        )],
        target_label="bittensor-subnets",
        config=resolver_config_from_registry(registry),
    )

    expected = {code_link, "https://github.com/nepher-ai/nepher-cli", "https://github.com/nepher-ai/eval-nav"}
    assert {target.url for target in document.targets} == expected
    assert len(document.targets) == len(expected)
    assert all(target.kind == "repository" and target.netuid == 49 for target in document.targets)
    assert document.fallback_targets == []
    assert registry.overrides[49].replace is False


def test_built_in_registry_exclusions_are_reviewed_and_pinned():
    registry = load_built_in_registry()
    excluded = {netuid for netuid, override in registry.overrides.items() if override.exclusions}
    assert {2, 23, 62, 68, 91, 100, 118} <= excluded
    for override in registry.overrides.values():
        for exclusion in override.exclusions:
            assert exclusion.reason
            assert exclusion.commit is None or len(exclusion.commit) == 40
        if override.exclusions and not override.targets:
            assert override.replace is False


@pytest.mark.parametrize("code_link", [
    "https://github.com/DaniLabsAI/subnet",
    "https://github.com/DaniLabsAI/future-protocol",
])
def test_built_in_sn2_follows_identity_and_preserves_historical_exclusions(code_link):
    registry = load_built_in_registry()
    document = resolve_subnets(
        [SubnetIdentityRecord(
            netuid=2, registered_at=2734060, subnet_name="DaniLabs", github_repo=code_link,
        )],
        target_label="bittensor-subnets",
        config=resolver_config_from_registry(registry),
    )

    assert [(target.url, target.source_field) for target in document.targets] == [(code_link, "github_repo")]
    assert document.fallback_targets == []
    exclusions = document.credit_exclusions_for_netuid(2)
    assert {(item.repo, item.commit, item.path) for item in exclusions} == {
        ("inference-labs-inc/JSTprove", "5a65898a005077d5669bc6719fe3080e440c17f0", "compiler/"),
        ("inference-labs-inc/JSTprove", "5a65898a005077d5669bc6719fe3080e440c17f0", "prover/"),
    }


@pytest.mark.parametrize("code_link", [
    "https://github.com/reaxlabs/reax-subnet",
    "https://github.com/reaxlabs/auto-model-router",
])
def test_built_in_sn92_adds_exact_product_tooling_and_deduplicates_identity_link(code_link):
    registry = load_built_in_registry()
    document = resolve_subnets(
        [SubnetIdentityRecord(
            netuid=92, registered_at=9247819, subnet_name="REAX", github_repo=code_link,
        )],
        target_label="bittensor-subnets",
        config=resolver_config_from_registry(registry),
    )

    expected = {
        code_link,
        "https://github.com/reaxlabs/reax-miner-kit",
        "https://github.com/reaxlabs/auto-model-router",
    }
    assert {target.url for target in document.targets} == expected
    assert len(document.targets) == len(expected)
    assert all(target.kind == "repository" and target.netuid == 92 for target in document.targets)
    assert document.fallback_targets == []
    assert registry.overrides[92].replace is False
    assert document.credit_exclusions_for_netuid(92) == ()


def test_parse_registry_json_preserves_reviewed_exclusion_exceptions():
    registry = parse_registry_json(
        _registry_with_override({"replace": False, "exclusions": [{
            "repo": "acme/app", "path": "/lib/", "reason": "import",
            "except_paths": ["/lib/adapter.py", "lib/local/"],
        }]})
    )
    assert registry.overrides[23].exclusions[0].except_paths == ("lib/adapter.py", "lib/local/")


@pytest.mark.parametrize("except_paths", ["lib/a.py", [""], ["../a.py"], ["other/a.py"], [123]])
def test_parse_registry_json_rejects_malformed_exclusion_exceptions(except_paths):
    with pytest.raises(RegistryError, match="except_paths"):
        parse_registry_json(_registry_with_override({"replace": False, "exclusions": [{
            "repo": "acme/app", "path": "lib/", "reason": "import", "except_paths": except_paths,
        }]}))


@pytest.mark.parametrize(
    ("netuid", "repo", "commit", "path", "credited"),
    [
        (68, "metanova-labs/nova", "89db91520f8cd0bde0f67ccc783252d3c2904c22",
         "boltzgen/src/boltzgen/boltzgen_wrapper.py", True),
        (68, "metanova-labs/nova", "89db91520f8cd0bde0f67ccc783252d3c2904c22",
         "boltzgen/src/boltzgen/data/const.py", False),
        (68, "metanova-labs/nova", "73c5bd5535e341762939b9036140260e756b8bf0",
         "external_tools/boltz/boltz_wrapper.py", True),
        (68, "metanova-labs/nova", "73c5bd5535e341762939b9036140260e756b8bf0",
         "external_tools/boltzgen/src/boltzgen/boltzgen_wrapper.py", True),
        (68, "metanova-labs/nova", "73c5bd5535e341762939b9036140260e756b8bf0",
         "external_tools/boltz/src/boltz/data/const.py", False),
        (100, "BaseIntelligence/agent-challenge", "2875ca832495b187d1db6cc19e072ab0d03fc247",
         "docker/canonical/live-task-cache/sanitize-git-repo/tests/test_outputs.py", False),
        (100, "BaseIntelligence/agent-challenge", "ebf20c6ae18fd1460b9ad4fc76815a8b7e3c0224",
         "docker/canonical/live-task-cache/sanitize-git-repo/tests/test_outputs.py", True),
        (118, "ditto-assistant/ditto-subnet", "d826138230154503c2e572262c33c46c12f154e5",
         ".agents/skills/impeccable/SKILL.md", False),
        (118, "ditto-assistant/ditto-subnet", "a" * 40, ".agents/skills/impeccable/SKILL.md", True),
    ],
)
def test_built_in_exclusions_preserve_local_adapters_and_later_maintenance(netuid, repo, commit, path, credited):
    exclusions = load_built_in_registry().overrides[netuid].exclusions
    assert is_credited_change({"repo": repo, "sha": commit, "path": path}, exclusions) is credited
