from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path

from .atomic_io import write_json_atomic
from .attribution import TURBOVISION_TRANSFER
from .github_links import _parse_repository_candidate, extract_github_targets, manual_github_target_from_url
from .identity_epochs import identity_epoch
from .models import (
    GITHUB_DISCOVERY_FIELDS,
    CreditExclusion,
    GitHubTarget,
    SubnetIdentityRecord,
    UnresolvedSubnetRecord,
)
from .overrides import EMPTY_RESOLVER_CONFIG, ResolverConfig

RESOLUTION_SCHEMA_VERSION = "tao-git-crawl-resolution-v3"


@dataclass(frozen=True)
class ResolutionDocument:
    target_label: str
    targets: list[GitHubTarget]
    unresolved: list[UnresolvedSubnetRecord]
    schema_version: str = RESOLUTION_SCHEMA_VERSION
    fallback_targets: list[GitHubTarget] = field(default_factory=list)
    identity_epochs: dict[int, str] = field(default_factory=dict)
    credit_exclusions: dict[int, tuple[CreditExclusion, ...]] = field(default_factory=dict)

    @property
    def repository_targets(self) -> list[GitHubTarget]:
        return [target for target in self.targets if target.kind == "repository"]

    @property
    def owner_targets(self) -> list[GitHubTarget]:
        return [target for target in self.targets if target.kind == "owner"]

    @property
    def netuids(self) -> list[int]:
        return sorted({target.netuid for target in self.targets} | {item.netuid for item in self.unresolved})

    @property
    def git_crawl_repository_manifest(self) -> dict[str, object]:
        return self.git_crawl_repository_manifest_for_target(self.target_label)

    def git_crawl_repository_manifest_for_target(self, target_label: str) -> dict[str, object]:
        grouped: dict[str, dict[str, object]] = {}
        for target in self.repository_targets:
            entry = grouped.setdefault(
                target.url,
                {"url": target.url, "netuids": [], "sources": set()},
            )
            entry["netuids"].append(target.netuid)  # type: ignore[union-attr]
            entry["sources"].add(_source_label(target))  # type: ignore[union-attr]

        repositories: list[dict[str, object]] = []
        for url in sorted(grouped):
            entry = grouped[url]
            sources = sorted(entry.pop("sources"))  # type: ignore[arg-type]
            netuids = sorted(set(entry["netuids"]))  # type: ignore[arg-type]
            source = sources[0] if len(sources) == 1 else "mixed"
            repositories.append({"url": url, "netuids": netuids, "source": source})
        return {"target": target_label, "repositories": repositories}

    def for_netuid(self, netuid: int) -> ResolutionDocument:
        return ResolutionDocument(
            target_label=f"bittensor-subnet-{netuid}",
            targets=[target for target in self.targets if target.netuid == netuid],
            unresolved=[item for item in self.unresolved if item.netuid == netuid],
            schema_version=self.schema_version,
            fallback_targets=[target for target in self.fallback_targets if target.netuid == netuid],
            identity_epochs=(
                {netuid: self.identity_epochs[netuid]} if netuid in self.identity_epochs else {}
            ),
            credit_exclusions=(
                {netuid: self.credit_exclusions[netuid]} if netuid in self.credit_exclusions else {}
            ),
        )

    def identity_epoch_for_netuid(self, netuid: int) -> str | None:
        return self.identity_epochs.get(netuid)

    def credit_exclusions_for_netuid(self, netuid: int) -> tuple[CreditExclusion, ...]:
        return self.credit_exclusions.get(netuid, ())

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "target": self.target_label,
            "targets": [target.to_dict() for target in self.targets],
            "fallback_targets": [target.to_dict() for target in self.fallback_targets],
            "identity_epochs": {
                str(netuid): epoch_id for netuid, epoch_id in sorted(self.identity_epochs.items())
            },
            "unresolved": [item.to_dict() for item in self.unresolved],
            "git_crawl_repository_manifest": self.git_crawl_repository_manifest,
            "credit_exclusions": [
                {"netuid": netuid, **exclusion.to_dict()}
                for netuid, exclusions in sorted(self.credit_exclusions.items())
                for exclusion in exclusions
            ],
        }


def resolve_subnets(
    records: list[SubnetIdentityRecord] | tuple[SubnetIdentityRecord, ...],
    *,
    target_label: str,
    config: ResolverConfig | None = None,
) -> ResolutionDocument:
    resolver_config = config or EMPTY_RESOLVER_CONFIG
    targets: list[GitHubTarget] = []
    fallback_targets: list[GitHubTarget] = []
    unresolved: list[UnresolvedSubnetRecord] = []
    identity_epochs: dict[int, str] = {}
    credit_exclusions: dict[int, tuple[CreditExclusion, ...]] = {}
    for record in records:
        if record.netuid in identity_epochs:
            raise ValueError(f"Duplicate subnet netuid {record.netuid}")
        identity_epochs[record.netuid] = identity_epoch(record).epoch_id
        override = resolver_config.subnet_overrides.get(record.netuid)
        if override is not None and override.exclusions:
            credit_exclusions[record.netuid] = override.exclusions
        identity_targets = extract_github_targets(record)
        identity_targets = _apply_repository_policy(identity_targets, resolver_config.default_repository_policy)
        identity_targets = _dedupe_targets(identity_targets)
        record_targets, record_fallback_targets = _apply_manual_override(
            record,
            identity_targets,
            resolver_config,
        )
        record_targets = _dedupe_targets(record_targets)
        record_fallback_targets = _dedupe_targets(record_fallback_targets)
        if record_targets:
            targets.extend(record_targets)
            fallback_targets.extend(record_fallback_targets)
            continue
        unresolved.append(
            UnresolvedSubnetRecord(
                netuid=record.netuid,
                subnet_name=record.subnet_name,
                reason=_unresolved_reason(record),
                fields_checked=list(GITHUB_DISCOVERY_FIELDS),
            )
        )
    targets.sort(key=_target_sort_key)
    fallback_targets.sort(key=_target_sort_key)
    unresolved.sort(key=lambda item: item.netuid)
    return ResolutionDocument(
        target_label=target_label,
        targets=targets,
        unresolved=unresolved,
        fallback_targets=fallback_targets,
        identity_epochs=identity_epochs,
        credit_exclusions=credit_exclusions,
    )


def write_resolution_outputs(document: ResolutionDocument, output_dir: str | Path) -> list[Path]:
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    targets_path = output_path / "subnet-targets.json"
    scores_path = output_path / "subnet-scores.json"
    if scores_path.exists():
        try:
            unchanged = json.loads(targets_path.read_text(encoding="utf-8")) == document.to_dict()
        except (FileNotFoundError, ValueError):
            unchanged = False
        if not unchanged:
            scores_path.unlink()
    files = [
        (targets_path, document.to_dict()),
        (output_path / "repository-manifest.json", document.git_crawl_repository_manifest),
        (output_path / "owner-targets.json", [target.to_dict() for target in document.owner_targets]),
        (output_path / "unresolved.json", [item.to_dict() for item in document.unresolved]),
    ]
    written: list[Path] = []

    def write(path: Path, payload: object) -> None:
        # Preserve the overview cache for an unchanged published population.
        written.append(path)
        if path.is_file():
            try:
                if json.loads(path.read_text(encoding="utf-8")) == payload:
                    return
            except ValueError:
                pass
        write_json_atomic(path, payload)

    for path, payload in files:
        write(path, payload)
    for netuid in document.netuids:
        subnet_document = document.for_netuid(netuid)
        subnet_dir = output_path / "subnets" / str(netuid)
        subnet_files = [
            (subnet_dir / "subnet-targets.json", subnet_document.to_dict()),
            (subnet_dir / "repository-manifest.json", subnet_document.git_crawl_repository_manifest),
            (subnet_dir / "owner-targets.json", [target.to_dict() for target in subnet_document.owner_targets]),
            (subnet_dir / "unresolved.json", [item.to_dict() for item in subnet_document.unresolved]),
        ]
        for path, payload in subnet_files:
            write(path, payload)
    return written


def _apply_repository_policy(targets: list[GitHubTarget], policy: str) -> list[GitHubTarget]:
    if policy == "repository":
        return targets
    if policy != "owner":
        raise ValueError("repository policy must be one of 'repository' or 'owner'")
    return [
        _promote_repository_target_to_owner(target) if target.kind == "repository" else target
        for target in targets
    ]


def _promote_repository_target_to_owner(target: GitHubTarget) -> GitHubTarget:
    return GitHubTarget(
        netuid=target.netuid,
        kind="owner",
        url=f"https://github.com/{target.owner}",
        owner=target.owner,
        repo=None,
        repo_full_name=None,
        source_field=target.source_field,
        raw_value=target.raw_value,
        subnet_name=target.subnet_name,
    )


def _apply_manual_override(
    record: SubnetIdentityRecord,
    targets: list[GitHubTarget],
    config: ResolverConfig,
) -> tuple[list[GitHubTarget], list[GitHubTarget]]:
    approval = TURBOVISION_TRANSFER
    approved_target = None
    if approval.applies_to(record):
        approved_target = replace(
            manual_github_target_from_url(record, kind="repository", url=approval.canonical_url),
            expected_repository_id=approval.repository_id,
        )
        # The entire registered GitHub field is the stale URL. Replace it without a fallback.
        targets = [approved_target]
    override = config.subnet_overrides.get(record.netuid)
    if override is None:
        return targets, []
    override_targets = [
        manual_github_target_from_url(
            record,
            kind=target.kind,
            url=target.url,
        )
        for target in override.targets
    ]
    if record.netuid == approval.netuid and override_targets:
        override_targets = _apply_transfer_to_overrides(override_targets, approved_target)
        if not override_targets:
            return targets, []
    if override.replace:
        fallback_targets = targets if targets and override_targets else []
        if approved_target is not None and approved_target in override_targets:
            fallback_targets = []
        return override_targets, fallback_targets
    return [*targets, *override_targets], []


def _apply_transfer_to_overrides(
    targets: list[GitHubTarget], approved_target: GitHubTarget | None,
) -> list[GitHubTarget]:
    approval = TURBOVISION_TRANSFER
    resolved = []
    for target in targets:
        # Inspect the original URL so registry entries inferred as owners cannot hide a stale repository override.
        repo = _parse_repository_candidate(target.raw_value)
        repo_url = repo.html_url.lower() if repo is not None else None
        if approved_target is not None and repo_url in (approval.old_url, approval.canonical_url):
            resolved.append(approved_target)
        elif repo_url != approval.canonical_url:
            resolved.append(target)
    return resolved


def _dedupe_targets(targets: list[GitHubTarget]) -> list[GitHubTarget]:
    grouped: dict[tuple[int, str, str], GitHubTarget] = {}
    for target in targets:
        grouped.setdefault((target.netuid, target.kind, target.url.lower()), target)
    return list(grouped.values())


def _target_sort_key(target: GitHubTarget) -> tuple[int, str, str]:
    return target.netuid, target.kind, target.url


def _source_label(target: GitHubTarget) -> str:
    if target.source_field == "manual_override":
        return "manual_override"
    return f"subnet_identity.{target.source_field}"


def _unresolved_reason(record: SubnetIdentityRecord) -> str:
    if record.github_repo or "github" in " ".join(record.discovery_fields().values()).lower():
        return "invalid_github_link"
    return "no_github_link"
