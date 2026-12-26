from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple

from .models import GitHubTarget, SubnetIdentityRecord

# Every repository under these accounts is shared Bittensor infrastructure and
# is ineligible for regular-subnet attribution, regardless of repository name.
BLOCKED_GITHUB_OWNERS = frozenset({"opentensor", "raofoundation"})


class _RepositoryTransferApproval(NamedTuple):
    chain_genesis: str
    netuid: int
    registered_at: int
    old_url: str
    canonical_url: str
    repository_id: int

    def applies_to(self, record: SubnetIdentityRecord) -> bool:
        return record.chain_genesis == self.chain_genesis and self.matches_registration(record)

    def matches_registration(self, record: SubnetIdentityRecord) -> bool:
        return (
            record.netuid == self.netuid
            and record.registered_at == self.registered_at
            and self.normalize_url(record.github_repo) == self.old_url
        )

    def matches_url(self, url: str) -> bool:
        return self.normalize_url(url) in (self.old_url, self.canonical_url)

    @staticmethod
    def normalize_url(url: str) -> str:
        return url.strip().rstrip("/").lower()


# Reviewed in PR #73. Retire when the Finney identity updates its GitHub URL.
TURBOVISION_TRANSFER = _RepositoryTransferApproval(
    chain_genesis="0x2f0555cc76fc2840a25a6ea3b9637146806f1f44b090c175ffde2a7e5ab36c03",
    netuid=44,
    registered_at=3550319,
    old_url="https://github.com/score-technologies/turbovision",
    canonical_url="https://github.com/webuildautonomy/turbovision",
    repository_id=1050988187,
)


def target_attribution_rejection(target: GitHubTarget) -> str | None:
    """Return why a resolved target cannot be credited to a regular subnet."""
    if target.owner.lower() not in BLOCKED_GITHUB_OWNERS:
        return None
    return (
        f"blocked upstream GitHub owner {target.owner} cannot be attributed to "
        f"regular subnet {target.netuid}"
    )


def targets_attribution_rejection(targets: Iterable[GitHubTarget]) -> str | None:
    reasons = [reason for target in targets if (reason := target_attribution_rejection(target))]
    return "; ".join(reasons) if reasons else None


def canonical_repository_rejection(
    target: GitHubTarget, canonical_full_name: object, repository_id: object = None,
) -> str | None:
    """Reject repository transfers/redirects that escape the explicit target."""
    expected = (target.repo_full_name or "").strip()
    actual = str(canonical_full_name or "").strip()
    if not expected or not actual or expected.lower() != actual.lower():
        return (
            f"GitHub repository target {expected or target.url} resolved to "
            f"{actual or 'an unknown repository'}; update the subnet target explicitly before crediting activity"
        )
    required_id = target.expected_repository_id
    if required_id is not None and (type(repository_id) is not int or repository_id != required_id):
        return f"GitHub repository target {expected} did not return approved repository ID {required_id}"
    return None


def canonical_owner_rejection(target: GitHubTarget, canonical_full_name: object) -> str | None:
    """Reject owner discovery rows returned under a different canonical owner."""
    actual = str(canonical_full_name or "").strip()
    actual_owner = actual.partition("/")[0]
    if actual_owner and actual_owner.lower() == target.owner.lower():
        return None
    return (
        f"GitHub owner target {target.owner} returned repository "
        f"{actual or 'with an unknown owner'}; update the subnet target explicitly before crediting activity"
    )
