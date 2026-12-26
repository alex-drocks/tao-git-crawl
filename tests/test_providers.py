import base64
import hashlib
import json
import re
import socket
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from tao_git_crawl import providers
from tao_git_crawl.attribution import TURBOVISION_TRANSFER
from tao_git_crawl.providers import (
    JsonSubnetIdentityProvider,
    SubstrateSubnetIdentityProvider,
    decode_substrate_identity,
)


class ScaleValue:
    def __init__(self, value):
        self.value = value


def test_json_provider_accepts_nested_subnet_identity_records(tmp_path):
    payload = {
        "subnets": [
            {
                "netuid": 64,
                "registered_at": 4531295,
                "subnet_identity": {"subnet_name": "Chutes", "github_repo": "chutesai/api"},
            },
            {"netuid": 3, "identity": {"description": "https://github.com/opentensor/subtensor"}},
        ]
    }
    path = tmp_path / "subnets.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    records = list(JsonSubnetIdentityProvider(path).fetch())

    assert [(record.netuid, record.registered_at, record.subnet_name, record.github_repo) for record in records] == [
        (64, 4531295, "Chutes", "chutesai/api"),
        (3, None, "", ""),
    ]
    assert records[1].description == "https://github.com/opentensor/subtensor"


def test_json_provider_reads_snapshot_genesis_for_the_reviewed_registration(tmp_path):
    approval = TURBOVISION_TRANSFER
    path = tmp_path / "subnets.json"
    path.write_text(json.dumps({"genesis": approval.chain_genesis, "subnets": [
        {"netuid": approval.netuid, "registered_at": approval.registered_at, "github_repo": approval.old_url},
        {"netuid": 45, "registered_at": approval.registered_at, "github_repo": approval.old_url},
    ]}), encoding="utf-8")

    reviewed, unrelated = list(JsonSubnetIdentityProvider(path).fetch())
    assert approval.applies_to(reviewed)
    assert unrelated.chain_genesis is None
    assert "chain_genesis" not in reviewed.to_dict()


def test_json_provider_skips_root_network_netuid_zero(tmp_path):
    payload = {
        "subnets": [
            {"netuid": 0, "subnet_identity": {"subnet_name": "Root", "github_repo": "opentensor/subtensor"}},
            {"netuid": 1, "subnet_identity": {"subnet_name": "Regular", "github_repo": "opentensor/subtensor"}},
            {"netuid": 65536, "subnet_identity": {"subnet_name": "Past u16", "github_repo": "opentensor/subtensor"}},
        ]
    }
    path = tmp_path / "subnets.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    records = list(JsonSubnetIdentityProvider(path).fetch())

    assert [(record.netuid, record.subnet_name) for record in records] == [(1, "Regular")]
    assert list(JsonSubnetIdentityProvider(path).fetch(netuids=[0])) == []
    assert list(JsonSubnetIdentityProvider(path).fetch(netuids=[65536])) == []


@pytest.mark.parametrize("netuid", [True, False, 1.5, "1.5", ""])
def test_json_provider_rejects_non_integer_netuids(tmp_path, netuid):
    path = tmp_path / "subnets.json"
    path.write_text(json.dumps({"subnets": [{"netuid": netuid}]}), encoding="utf-8")

    with pytest.raises(ValueError, match="netuid must be an integer"):
        list(JsonSubnetIdentityProvider(path).fetch())


def test_decode_substrate_identity_decodes_scale_values_and_bytes():
    raw = ScaleValue(
        {
            "subnet_name": b"Subnet \xf0\x9f\x9a\x80",
            "github_repo": b"chutesai/api",
            "description": ScaleValue(b"A subnet"),
        }
    )

    decoded = decode_substrate_identity(64, raw)

    assert decoded.netuid == 64
    assert decoded.subnet_name == "Subnet 🚀"
    assert decoded.github_repo == "chutesai/api"
    assert decoded.description == "A subnet"


def test_substrate_provider_queries_canonical_subnet_identity_storage_for_requested_netuids():
    class FakeSubstrate:
        def __init__(self):
            self.calls = []

        def query(self, module, storage_function, params):
            self.calls.append((module, storage_function, params))
            if storage_function == "NetworkRegisteredAt":
                return ScaleValue(1000 + params[0])
            return ScaleValue({"github_repo": b"opentensor/subtensor"})

    substrate = FakeSubstrate()
    provider = SubstrateSubnetIdentityProvider(endpoint="wss://example.invalid", substrate=substrate)

    records = list(provider.fetch(netuids=[1, 2]))

    assert [(record.netuid, record.registered_at, record.github_repo) for record in records] == [
        (1, 1001, "opentensor/subtensor"),
        (2, 1002, "opentensor/subtensor"),
    ]
    assert substrate.calls == [
        ("SubtensorModule", "SubnetIdentitiesV3", [1]),
        ("SubtensorModule", "NetworkRegisteredAt", [1]),
        ("SubtensorModule", "SubnetIdentitiesV3", [2]),
        ("SubtensorModule", "NetworkRegisteredAt", [2]),
    ]


@pytest.mark.parametrize("genesis", [TURBOVISION_TRANSFER.chain_genesis, "0x" + "a" * 64, None, "malformed"])
def test_substrate_provider_checks_genesis_only_for_the_reviewed_registration(genesis):
    approval = TURBOVISION_TRANSFER
    queries = []

    class FakeSubstrate:
        def query(self, module, storage_function, params):
            if storage_function == "NetworkRegisteredAt":
                return ScaleValue(approval.registered_at)
            return ScaleValue({"github_repo": approval.old_url})

        def get_block_hash(self, number):
            queries.append(number)
            return genesis

    provider = SubstrateSubnetIdentityProvider(substrate=FakeSubstrate())
    if genesis in (None, "malformed"):
        with pytest.raises(RuntimeError, match="Cannot establish the chain genesis"):
            list(provider.fetch(netuids=[44]))
    else:
        unrelated, reviewed = list(provider.fetch(netuids=[45, 44]))
        assert unrelated.chain_genesis is None
        assert reviewed.chain_genesis == genesis
        assert approval.applies_to(reviewed) == (genesis == approval.chain_genesis)
    assert queries == [0]


def test_substrate_provider_skips_requested_root_network_netuid_zero():
    class FakeSubstrate:
        def __init__(self):
            self.calls = []

        def query(self, module, storage_function, params):
            self.calls.append((module, storage_function, params))
            if storage_function == "NetworkRegisteredAt":
                return ScaleValue(1000 + params[0])
            return ScaleValue({"github_repo": b"opentensor/subtensor"})

    substrate = FakeSubstrate()
    provider = SubstrateSubnetIdentityProvider(endpoint="wss://example.invalid", substrate=substrate)

    records = list(provider.fetch(netuids=[0, 1, 65536]))

    assert [(record.netuid, record.github_repo) for record in records] == [(1, "opentensor/subtensor")]
    assert substrate.calls == [
        ("SubtensorModule", "SubnetIdentitiesV3", [1]),
        ("SubtensorModule", "NetworkRegisteredAt", [1]),
    ]


def test_substrate_provider_skips_root_network_from_discovered_netuids():
    class FakeSubstrate:
        def query_map(self, module, storage_function):
            if storage_function == "NetworksAdded":
                return [
                    (ScaleValue(0), ScaleValue(True)),
                    (ScaleValue(1), ScaleValue(True)),
                    (ScaleValue(2), ScaleValue(True)),
                    (ScaleValue(65536), ScaleValue(True)),
                ]
            if storage_function == "SubnetIdentitiesV3":
                return [
                    (ScaleValue(netuid), ScaleValue({"github_repo": f"owner/repo-{netuid}".encode()}))
                    for netuid in (0, 1, 2, 65536)
                ]
            if storage_function == "NetworkRegisteredAt":
                return [
                    (ScaleValue(netuid), ScaleValue(1000 + netuid))
                    for netuid in (0, 1, 2, 65536)
                ]
            raise AssertionError(f"unexpected query_map {module}.{storage_function}")

        def query(self, *args, **kwargs):
            raise AssertionError("full crawl discovery must not issue per-netuid queries")

    substrate = FakeSubstrate()
    provider = SubstrateSubnetIdentityProvider(endpoint="wss://example.invalid", substrate=substrate)

    records = list(provider.fetch())

    assert [(record.netuid, record.github_repo) for record in records] == [
        (1, "owner/repo-1"),
        (2, "owner/repo-2"),
    ]


def test_substrate_provider_fetches_populated_identity_map_without_per_netuid_queries():
    class FakeSubstrate:
        def query_map(self, module, storage_function):
            assert (module, storage_function) == ("SubtensorModule", "SubnetIdentitiesV3")
            return [
                (ScaleValue(2), ScaleValue({"github_repo": b"owner/repo-2"})),
                (ScaleValue(0), ScaleValue({"github_repo": b"root/repo"})),
                (ScaleValue(1), ScaleValue({"github_repo": b"owner/repo-1"})),
                (ScaleValue(65536), ScaleValue({"github_repo": b"past/repo"})),
            ]

        def query(self, *args, **kwargs):
            raise AssertionError("identity-map polling must not issue per-netuid queries")

    provider = SubstrateSubnetIdentityProvider(
        endpoint="wss://example.invalid",
        substrate=FakeSubstrate(),
    )

    records = list(provider.fetch_populated())

    assert [(record.netuid, record.github_repo) for record in records] == [
        (1, "owner/repo-1"),
        (2, "owner/repo-2"),
    ]


def test_substrate_provider_fetches_active_subnets_with_registration_epochs_without_per_netuid_queries():
    class FakeSubstrate:
        def get_chain_head(self):
            return "0xatomic-snapshot"

        def query_map(self, module, storage_function, block_hash=None):
            assert module == "SubtensorModule"
            assert block_hash == "0xatomic-snapshot"
            if storage_function == "NetworksAdded":
                return [
                    (ScaleValue(0), ScaleValue(True)),
                    (ScaleValue(1), ScaleValue(True)),
                    (ScaleValue(2), ScaleValue(True)),
                ]
            if storage_function == "SubnetIdentitiesV3":
                return [(ScaleValue(1), ScaleValue({"github_repo": b"owner/repo-1"}))]
            if storage_function == "NetworkRegisteredAt":
                return [
                    (ScaleValue(1), ScaleValue(5001)),
                    (ScaleValue(2), ScaleValue(5002)),
                ]
            raise AssertionError(f"unexpected query_map {module}.{storage_function}")

        def query(self, *args, **kwargs):
            raise AssertionError("active identity polling must not issue per-netuid queries")

    provider = SubstrateSubnetIdentityProvider(
        endpoint="wss://example.invalid",
        substrate=FakeSubstrate(),
    )

    records = list(provider.fetch_active())

    assert [(record.netuid, record.registered_at, record.github_repo) for record in records] == [
        (1, 5001, "owner/repo-1"),
        (2, 5002, ""),
    ]


def test_substrate_provider_rejects_active_snapshot_with_missing_registration_epoch():
    class FakeSubstrate:
        def query_map(self, module, storage_function):
            assert module == "SubtensorModule"
            if storage_function == "NetworksAdded":
                return [(ScaleValue(1), ScaleValue(True)), (ScaleValue(2), ScaleValue(True))]
            if storage_function == "SubnetIdentitiesV3":
                return []
            if storage_function == "NetworkRegisteredAt":
                return [(ScaleValue(1), ScaleValue(5001))]
            raise AssertionError(f"unexpected query_map {module}.{storage_function}")

    provider = SubstrateSubnetIdentityProvider(
        endpoint="wss://example.invalid",
        substrate=FakeSubstrate(),
    )

    with pytest.raises(RuntimeError, match=r"NetworkRegisteredAt.*subnet\(s\) 2"):
        list(provider.fetch_active())


def test_substrate_provider_does_not_turn_network_discovery_failure_into_empty_snapshot():
    class FakeSubstrate:
        def query_map(self, module, storage_function):
            raise ConnectionError("RPC disconnected")

    provider = SubstrateSubnetIdentityProvider(
        endpoint="wss://example.invalid",
        substrate=FakeSubstrate(),
    )

    with pytest.raises(ConnectionError, match="RPC disconnected"):
        list(provider.fetch_active())


def test_substrate_provider_rejects_requested_subnet_without_registration_epoch():
    class FakeSubstrate:
        def query(self, module, storage_function, params):
            if storage_function == "NetworkRegisteredAt":
                return ScaleValue(None)
            return ScaleValue({"github_repo": b"owner/repo-1"})

    provider = SubstrateSubnetIdentityProvider(
        endpoint="wss://example.invalid",
        substrate=FakeSubstrate(),
    )

    with pytest.raises(RuntimeError, match="active subnet 1"):
        list(provider.fetch(netuids=[1]))


def test_substrate_provider_keeps_active_subnets_past_netuid_128():
    active = [1, 128, 129, 139]

    class FakeSubstrate:
        def get_chain_head(self):
            return "0xhead"

        def query_map(self, module, storage_function, block_hash=None):
            if storage_function == "NetworksAdded":
                return [(ScaleValue(netuid), ScaleValue(True)) for netuid in [0, *active]]
            if storage_function == "SubnetIdentitiesV3":
                return [(ScaleValue(139), ScaleValue({"github_repo": b"owner/repo-139"}))]
            if storage_function == "NetworkRegisteredAt":
                return [(ScaleValue(netuid), ScaleValue(9_000 + netuid)) for netuid in active]
            raise AssertionError(f"unexpected query_map {module}.{storage_function}")

    provider = SubstrateSubnetIdentityProvider(endpoint="wss://example.invalid", substrate=FakeSubstrate())

    records = list(provider.fetch_active())

    assert [(record.netuid, record.registered_at, record.github_repo) for record in records] == [
        (1, 9_001, ""),
        (128, 9_128, ""),
        (129, 9_129, ""),
        (139, 9_139, "owner/repo-139"),
    ]


def test_json_provider_keeps_netuids_past_128(tmp_path):
    path = tmp_path / "subnets.json"
    path.write_text(json.dumps({"subnets": [{"netuid": 129}, {"netuid": 139}]}), encoding="utf-8")

    records = list(JsonSubnetIdentityProvider(path).fetch())

    assert [record.netuid for record in records] == [129, 139]


@pytest.mark.parametrize("field", ["identity", "subnet_identity"])
def test_json_registration_comes_only_from_top_level(tmp_path, field):
    path = tmp_path / "identities.json"
    nested = {"registered_at": 11, "registration_block": 12, "github_repo": "team/example"}
    rows = [{"netuid": 1, field: nested}, {"netuid": 2, field: nested, "registration_block": "22"}]
    path.write_text(json.dumps(rows))
    records = list(JsonSubnetIdentityProvider(path).fetch())
    assert [(r.netuid, r.registered_at, r.github_repo) for r in records] == [
        (1, None, "team/example"), (2, 22, "team/example")
    ]


@pytest.mark.parametrize("payload", [
    '[{"netuid":142,"registered_at":11},{"net_uid":"142","registered_at":22}]',
    '[{"netuid":1,"registered_at":11},{"netuid":1,"registered_at":11}]',
    '{"netuid":1,"net_uid":2,"registered_at":11}',
    '{"netuid":1,"registration_block":11,"registered_at":22}',
    '{"netuid":1,"registered_at":11,"registered_at":22}',
    '{"subnets":[],"records":[{"netuid":1}]}',
])
def test_json_rejects_ambiguous_snapshot_before_scope_filter(tmp_path, payload):
    path = tmp_path / "identities.json"
    path.write_text(payload)
    with pytest.raises(ValueError):
        list(JsonSubnetIdentityProvider(path).fetch([2]))


def test_substrate_provider_connects_with_a_timeout(monkeypatch):
    # Also runs where the optional chain extra is not installed.
    calls = []
    fake = SimpleNamespace(SubstrateInterface=lambda **kwargs: calls.append(kwargs))
    monkeypatch.setitem(sys.modules, "substrateinterface", fake)
    SubstrateSubnetIdentityProvider(endpoint="ws://chain")._connect()
    assert calls[0]["url"] == "ws://chain"
    assert calls[0]["ws_options"]["timeout"] > 0


@pytest.mark.parametrize("handshake", [False, True], ids=["silent_on_connect", "silent_after_handshake"])
def test_substrate_provider_gives_up_on_a_silent_endpoint(monkeypatch, handshake):
    pytest.importorskip("substrateinterface")
    monkeypatch.setattr(providers, "CHAIN_READ_TIMEOUT_SECONDS", 0.3)
    outcome, clients = [], []

    def serve(server):
        client, _ = server.accept()
        clients.append(client)
        if handshake:
            key = re.search(r"Sec-WebSocket-Key: (\S+)", client.recv(4096).decode(), re.IGNORECASE)[1]
            digest = hashlib.sha1(f"{key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11".encode()).digest()
            client.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                b"Sec-WebSocket-Accept: " + base64.b64encode(digest) + b"\r\n\r\n"
            )

    def read(url):
        try:
            outcome.append(list(SubstrateSubnetIdentityProvider(endpoint=url).fetch_active()))
        except Exception as exc:  # noqa: BLE001 - any error is fine, hanging is not
            outcome.append(exc)

    with socket.create_server(("127.0.0.1", 0)) as server:
        threading.Thread(target=serve, args=(server,), daemon=True).start()
        reader = threading.Thread(target=read, args=(f"ws://127.0.0.1:{server.getsockname()[1]}",), daemon=True)
        started = time.monotonic()
        reader.start()
        reader.join(10)
        elapsed = time.monotonic() - started
        for client in clients:
            client.close()
    assert elapsed < 10, "the chain read never gave up"
    assert "timed out" in str(outcome[0])
