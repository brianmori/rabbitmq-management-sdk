"""Exercise cluster capture through the public HTTP and file boundaries."""

from __future__ import annotations

import json
import pickle
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx2
import pytest
from pydantic import SecretStr
from tests.shared.parser_fixtures import _binding, _exchange, _observed_queue, _policy, _queue, _vhost

from rabbitmq_management_sdk import (
    AuditCapture,
    AuditCaptureError,
    ClusterAuditor,
    Config,
    RabbitMQClient,
    RabbitMQVersion,
    TopologyAnalysisError,
    compare_captures,
)
from rabbitmq_management_sdk.http_adapter import factory
from rabbitmq_management_sdk.http_adapter.httpx2 import Httpx2Adapter
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import (
    BindingComparison,
    CapturedUser,
    ComparisonEvidence,
    ComparisonGap,
    ConfigurationEvidence,
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    EdgeKind,
    NodeId,
    NodeKind,
    PermissionOperationBatch,
    PermissionOperationGap,
    PermissionOperationQuestion,
    PermissionOperationStatus,
    PolicyCondition,
    PolicyContract,
    PolicyExchangeReferenceStatus,
    PrincipalPermissions,
    PublicationQueueStatus,
    QuorumFailureScenario,
    QuorumResilienceComparisonRequest,
    RoutingCondition,
    RoutingContract,
    RoutingUncertainty,
    RoutingVerdict,
    TopologyEdge,
    VhostLimit,
    VhostLimitStatus,
    VhostPermission,
    VhostTopicPermission,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from ssl import SSLContext

    from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse

pytestmark = pytest.mark.integration
_FIXTURES = Path(__file__).parent / "topology_profiles/replay/4.2.9"
# Saved directly by the 48986b9 collector against synthetic Management API responses.
_LEGACY_CAPTURES = Path(__file__).parent / "audit-capture"


def _client(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx2.Request], httpx2.Response],
    *,
    detect_version: bool = False,
) -> RabbitMQClient:
    def adapter(
        host: str, *, port: int, default_headers: dict[str, str], ssl_context: SSLContext | None
    ) -> Httpx2Adapter:
        return Httpx2Adapter(
            host,
            port=port,
            default_headers=default_headers,
            ssl_context=ssl_context,
            transport=httpx2.MockTransport(handler),
        )

    monkeypatch.setattr(factory, "create_adapter", adapter)
    return RabbitMQClient(
        Config(
            host="management.internal",
            username="audit-login",
            password=SecretStr("client-credential-value"),
            virtual_host="configured/vhost",
            version_override=None if detect_version else RabbitMQVersion.parse("4.3.8"),
        )
    )


def _page(request: httpx2.Request, rows: list[dict[str, Any]]) -> dict[str, Any]:
    number = int(request.url.params["page"])
    size = int(request.url.params["page_size"])
    offset = (number - 1) * size
    items = rows[offset : offset + size]
    return {
        "page": number,
        "page_size": size,
        "page_count": (len(rows) + size - 1) // size,
        "item_count": len(items),
        "filtered_count": len(rows),
        "total_count": len(rows),
        "items": items,
    }


def test_supplement_recovers_placement_from_442_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = Path(__file__).parent / "quorum-configuration/4.4.2/placement-tags.json"
    replay = json.loads(fixture.read_bytes())
    fields = ("policy", "operator_policy", "effective_policy_definition")
    (full,) = replay["queues"]
    cluster_row = {key: value for key, value in full.items() if key not in fields}
    calls = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(str(request.url.path))
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=replay["definitions"])
        rows = {"/api/queues": [cluster_row], "/api/exchanges": replay["exchanges"], "/api/queues/captured": [full]}
        if request.url.path == "/api/queues/captured":
            assert dict(request.url.params) == {"page": "1", "page_size": "100", "disable_stats": "true"}
        return httpx2.Response(200, json=_page(request, rows[request.url.path]))

    with _client(monkeypatch, handler) as client:
        basic = client.collect_audit_capture()
        assert calls == ["/api/definitions", "/api/queues", "/api/exchanges"]
        (before,) = basic.to_auditor().topology.queues
        assert before.quorum_member_placement_tag is not None
        assert before.quorum_member_placement_tag.status is ConfigurationStatus.UNKNOWN
        enriched = client.collect_audit_capture(supplement_queue_policies=True)

    assert calls[3:] == [*calls[:3], "/api/queues/captured"]
    basic.save(tmp_path / "basic.json")
    assert "queue_policy_reads" not in json.loads((tmp_path / "basic.json").read_bytes())["manifest"]
    path = tmp_path / "enriched.json"
    enriched.save(path)
    assert json.loads(path.read_bytes())["queues"] == [full]
    saved = AuditCapture.load(path)
    assert saved.manifest == enriched.manifest
    assert saved.manifest.schema_version == 2
    assert saved.manifest.queue_policy_reads is not None
    (read,) = saved.manifest.queue_policy_reads
    assert read.vhost == "captured" and read.disable_stats
    assert read.listing.path == "/api/queues/{vhost}"
    assert read.listing.started_at <= read.listing.finished_at
    (source,) = read.supplemented
    assert source.name == "configured" and source.fields == fields
    for capture in (enriched, saved):
        auditor = capture.to_auditor()
        (queue,) = auditor.topology.queues
        assert queue.quorum_member_placement_tag is not None
        assert queue.quorum_member_placement_tag.value == "rack"
        assert {item.policy_name for item in auditor.policy_inventory().selections if item.resource == queue.id} == {
            "placement-regular",
            "placement-operator",
        }


def _queue_row(name: str, vhost: str = "/", **fields: object) -> dict[str, Any]:
    return _observed_queue(name, vhost, **fields).model_dump(mode="json", by_alias=True, exclude_unset=True)


def test_supplement_pages_only_incomplete_vhosts_and_preserves_observations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    vhost = "sales/%2F +λ?#"
    complete = _queue_row("same", "skip", policy=None, operator_policy=None, effective_policy_definition={})
    first = _queue_row("same", vhost, policy="", operator_policy=None, members=["a", "b"], leader="a")
    second = _queue_row("second", vhost, policy=None, effective_policy_definition={"a": 1, "b": None})
    root = _queue_row("same")
    original = [first, complete, root, second]
    secondary = {
        "/api/queues/%2F": [_queue_row("same", policy=None, operator_policy="", effective_policy_definition=None)],
        f"/api/queues/{quote(vhost, safe='')}": [
            _queue_row("second", vhost, operator_policy="op", effective_policy_definition={"b": None, "a": 1}),
            _queue_row(
                "same",
                vhost,
                policy="winner",
                effective_policy_definition={"custom": {"password": "never-save"}, "max_length": None},
                node="other",
                messages=8,
            ),
        ],
    }
    requests = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.raw_path.partition(b"?")[0].decode()
        if path == "/api/definitions":
            return httpx2.Response(200, json={"vhosts": []})
        if path in {"/api/queues", "/api/exchanges"}:
            assert "disable_stats" not in request.url.params
            return httpx2.Response(200, json=_page(request, original if path == "/api/queues" else []))
        requests.append((path, request.url.params["page"]))
        assert request.url.params["disable_stats"] == "true" and request.url.params["page_size"] == "1"
        return httpx2.Response(200, json=_page(request, secondary[path]))

    with _client(monkeypatch, handler) as client:
        capture = client.collect_audit_capture(page_size=1, supplement_queue_policies=True)
    root_path, team_path = secondary
    assert requests == [(root_path, "1"), (team_path, "1"), (team_path, "2")]
    assert capture.manifest.queue_policy_reads is not None
    root_read, team_read = capture.manifest.queue_policy_reads
    assert [root_read.vhost, team_read.vhost] == ["/", vhost]
    assert [page.page for page in team_read.listing.pages] == [1, 2]
    assert {row.name: row.fields for row in team_read.supplemented} == {
        "same": ("policy", "effective_policy_definition"),
        "second": ("operator_policy",),
    }
    assert root_read.supplemented[0].fields == ("policy", "effective_policy_definition")
    path = tmp_path / "supplemented.json"
    capture.save(path)
    assert "never-save" not in path.read_text()
    merged, unchanged, default, other = json.loads(path.read_bytes())["queues"]
    assert merged == {
        **first,
        "policy": "winner",
        "effective_policy_definition": {"custom": {"password": "[redacted 1]"}, "max_length": None},
    }
    assert unchanged == complete
    assert default == {**root, "policy": None, "effective_policy_definition": None}
    assert other == {**second, "operator_policy": "op"}
    copy = tmp_path / "copy.json"
    AuditCapture.load(path).save(copy)
    assert json.loads(copy.read_bytes()) == json.loads(path.read_bytes())


@pytest.mark.parametrize("complete", [True, False])
def test_supplement_without_new_evidence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, complete: bool) -> None:
    fields: dict[str, Any] = (
        {"policy": None, "operator_policy": None, "effective_policy_definition": {}} if complete else {}
    )
    rows = [_queue_row("work", **fields)]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json={"vhosts": []})
        if request.url.path not in {"/api/queues", "/api/exchanges"}:
            assert not complete
        return httpx2.Response(200, json=_page(request, [] if request.url.path == "/api/exchanges" else rows))

    path = tmp_path / "capture.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture(supplement_queue_policies=True).save(path)
    assert json.loads(path.read_bytes())["queues"] == rows
    reads = AuditCapture.load(path).manifest.queue_policy_reads
    assert reads is not None and len(reads) == (0 if complete else 1)
    assert all(not read.supplemented for read in reads)


@pytest.mark.parametrize(
    ("primary", "secondary"),
    [
        ({"policy": None}, {"policy": "sensitive-value"}),
        ({"operator_policy": "sensitive-value"}, {"operator_policy": None}),
        ({"effective_policy_definition": None}, {"effective_policy_definition": {}}),
        ({"effective_policy_definition": {}}, {"effective_policy_definition": {"max-length": 1}}),
        ({"effective_policy_definition": {"custom": True}}, {"effective_policy_definition": {"custom": 1}}),
        (
            {"arguments": {"x-queue-type": "quorum", "x-delivery-limit": 1}},
            {"arguments": {"x-queue-type": "quorum", "x-delivery-limit": 100}, "policy": "cap"},
        ),
        ({"arguments": {"x-queue-type": "quorum", "x-delivery-limit": 1}}, {"policy": "cap"}),
        ({}, {"arguments": {"x-queue-type": "quorum", "x-consumer-timeout": None}}),
        (
            {"type": "stream", "arguments": {"x-queue-type": "stream", "x-stream-initial-offset": 1}},
            {"type": "stream", "arguments": {"x-queue-type": "stream", "x-stream-initial-offset": True}},
        ),
        ({}, {"type": "classic", "arguments": {"x-queue-type": "classic"}}),
        ({}, {"durable": False}),
        ({}, {"exclusive": True}),
        ({}, {"name": "different"}),
        ({}, {"vhost": "other"}),
    ],
)
def test_supplement_rejects_conflicts(
    monkeypatch: pytest.MonkeyPatch, primary: dict[str, object], secondary: dict[str, object]
) -> None:
    row = _queue_row("sensitive-queue")

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json={"vhosts": []})
        fields = primary if request.url.path == "/api/queues" else secondary
        rows = [] if request.url.path == "/api/exchanges" else [row | fields]
        return httpx2.Response(200, json=_page(request, rows))

    with (
        _client(monkeypatch, handler) as client,
        pytest.raises(AuditCaptureError, match=r"Conflicting|Inconsistent") as err,
    ):
        client.collect_audit_capture(supplement_queue_policies=True)
    assert "sensitive" not in "".join(traceback.format_exception(err.value))


@pytest.mark.parametrize("fault", ["missing", "extra", "duplicate", "denied", "invalid", "counts"])
def test_supplement_fails_closed_on_incomplete_listings(monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    rows = [_queue_row("one"), _queue_row("two")]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json={"vhosts": []})
        if request.url.path in {"/api/queues", "/api/exchanges"}:
            return httpx2.Response(200, json=_page(request, rows if request.url.path == "/api/queues" else []))
        if fault == "missing":
            return httpx2.Response(200, json=_page(request, rows[:1]))
        if fault == "extra":
            return httpx2.Response(200, json=_page(request, [*rows, _queue_row("other")]))
        page = _page(request, rows)
        if page["page"] == 2:
            if fault == "denied":
                return httpx2.Response(403, json={"reason": "sensitive-body"})
            if fault == "duplicate":
                page["items"] = rows[:1]
            if fault == "invalid":
                page["items"] = [{"secret": "sensitive-body"}]
            if fault == "counts":
                page["total_count"] += 1
        return httpx2.Response(200, json=page)

    with _client(monkeypatch, handler) as client, pytest.raises(AuditCaptureError, match=r"identities|page 2") as err:
        client.collect_audit_capture(page_size=1, supplement_queue_policies=True)
    assert err.value.__context__ is None
    assert "sensitive-body" not in "".join(traceback.format_exception(err.value))
    if fault not in {"missing", "extra"}:
        assert "/api/queues/{vhost} page 2" in str(err.value)


@pytest.mark.parametrize("invalid", [1, "false", None])
def test_supplement_requires_explicit_boolean(monkeypatch: pytest.MonkeyPatch, invalid: object) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        pytest.fail(f"Unexpected request to {request.url.path}")

    with _client(monkeypatch, handler) as client, pytest.raises(AuditCaptureError, match="boolean"):
        client.collect_audit_capture(supplement_queue_policies=invalid)  # type: ignore[arg-type]


def test_replay_validates_queue_policy_provenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json={"vhosts": []})
        if request.url.path == "/api/exchanges":
            return httpx2.Response(200, json=_page(request, []))
        row = _queue_row("work") if request.url.path == "/api/queues" else _queue_row("work", policy=None)
        return httpx2.Response(200, json=_page(request, [row]))

    path = tmp_path / "valid.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture(supplement_queue_policies=True).save(path)
    bundle = json.loads(path.read_bytes())
    manifest = bundle["manifest"]
    (read,) = manifest["queue_policy_reads"]
    (source,) = read["supplemented"]
    changed = tmp_path / "changed.json"

    def reject(**changes: object) -> None:
        altered = {**bundle, "manifest": manifest | changes}
        changed.write_text(json.dumps(altered), encoding="utf-8")
        with pytest.raises(AuditCaptureError) as error:
            AuditCapture.load(changed)
        assert error.value.__context__ is None
        assert "sensitive-value" not in "".join(traceback.format_exception(error.value))

    reject(schema_version=1)
    reject(schema_version=3)
    reject(queue_policy_reads=None)
    reject(queue_policy_reads=[])
    reject(queue_policy_reads=[read, read])
    listing = read["listing"]
    (page,) = listing["pages"]
    for edit in (
        {"vhost": "sensitive-value"},
        {"disable_stats": False},
        {"listing": {**listing, "path": "/api/queues"}},
        {"listing": {**listing, "finished_at": "2000-01-01T00:00:00Z"}},
        {"listing": {**listing, "started_at": "2000-01-01T00:00:00Z", "finished_at": "2000-01-01T00:01:00Z"}},
        {"listing": {**listing, "pages": [{**page, "item_count": 0}]}},
        {"supplemented": [source, source]},
        {"supplemented": [{**source, "name": "sensitive-value"}]},
        {"supplemented": [{**source, "fields": ["arguments"]}]},
        {"supplemented": [{**source, "fields": ["policy", "policy"]}]},
        {"supplemented": [{**source, "fields": ["operator_policy"]}]},
    ):
        reject(queue_policy_reads=[read | edit])


def test_version_two_requires_sequential_read_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_queue_row("work", vhost) for vhost in ("a", "b")]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json={"vhosts": []})
        pages = {"/api/queues": rows, "/api/exchanges": [], "/api/queues/a": rows[:1], "/api/queues/b": rows[1:]}
        return httpx2.Response(200, json=_page(request, pages[request.url.path]))

    path = tmp_path / "reads.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture(supplement_queue_policies=True).save(path)
    bundle = json.loads(path.read_bytes())
    manifest = bundle["manifest"]
    endpoints = [manifest[key] for key in ("definitions", "queues", "exchanges")]
    endpoints.extend(read["listing"] for read in manifest["queue_policy_reads"])
    for i, endpoint in enumerate(endpoints):
        endpoint.update(started_at=f"2026-01-01T00:00:0{i}Z", finished_at=f"2026-01-01T00:00:0{i + 1}Z")
    path.write_text(json.dumps(bundle), encoding="utf-8")
    assert AuditCapture.load(path).manifest.schema_version == 2
    for endpoint in endpoints[1:]:
        previous = endpoint["started_at"]
        endpoint["started_at"] = endpoints[0]["started_at"]
        path.write_text(json.dumps(bundle), encoding="utf-8")
        with pytest.raises(AuditCaptureError, match="window"):
            AuditCapture.load(path)
        endpoint["started_at"] = previous


def test_version_two_cannot_claim_a_branded_product_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(
                200, json={"vhosts": [], "product_name": "Example Platform", "product_version": "4.4.2"}
            )
        return httpx2.Response(200, json=_page(request, []))

    path = tmp_path / "branded.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture(supplement_queue_policies=True).save(path)
    assert AuditCapture.load(path).manifest.broker_version is None
    bundle = json.loads(path.read_bytes())
    bundle["manifest"].update(broker_version_source="definitions", broker_version="4.4.2")
    path.write_text(json.dumps(bundle), encoding="utf-8")
    with pytest.raises(AuditCaptureError, match="broker version"):
        AuditCapture.load(path)


def test_capture_and_replay_strip_quorum_stats_but_preserve_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stats = {
        "messages": 3,
        "messages_by_priority": {"5": 2},
        "messages_active_priorities": 1,
        "messages_delayed": 1,
        "next_delayed_at": 1000,
        "last_delayed_at": 1000,
        "delayed_retry": "all (min: 1000ms, max: 1000ms)",
    }
    queue = _queue("work", "v", **{"x-queue-type": "quorum", "x-delayed-retry-min": 1000})
    observation = {
        **queue,
        "type": "quorum",
        "node": "rabbit@a",
        "state": "running",
        "members": ["rabbit@a"],
        "effective_policy_definition": {"delayed-retry-min": 1000},
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json={"rabbitmq_version": "4.4.2", "queues": [queue]})
        rows = [{**observation, **stats}] if request.url.path == "/api/queues" else []
        return httpx2.Response(200, json=_page(request, rows))

    path = tmp_path / "capture.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(path)
    bundle = json.loads(path.read_bytes())
    assert bundle["queues"] == [observation]

    # Older bundles can still contain the runtime fields.
    bundle["queues"][0].update(stats)
    path.write_text(json.dumps(bundle), encoding="utf-8")
    replay = tmp_path / "replay.json"
    AuditCapture.load(path).save(replay)
    assert json.loads(replay.read_bytes())["queues"] == [observation]


@pytest.mark.parametrize(
    ("version", "offsets", "typed_offset"),
    [
        pytest.param("4.4.2", {"x-stream-initial-offset": 42}, 42, id="configured"),
        pytest.param("4.4.2", {"x-stream-initial-offset": 0}, 0, id="zero"),
        pytest.param("4.3.9", {"x-stream-initial-offset": {"arbitrary": [True, "42"]}}, None, id="legacy-echo"),
        pytest.param("4.3.9", {"x-stream-initial-offset": None}, None, id="captured-null"),
        pytest.param("4.2.9", {}, None, id="absent"),
    ],
)
def test_stream_initial_offset_round_trips_sanitized_captures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, offsets: dict[str, Any], typed_offset: int | None
) -> None:
    vhost = "/streams"
    password_hash = "synthetic-stream-capture-hash"
    segment_key = "x-stream-max-segment-size-bytes"
    observed_arguments = {"x-queue-type": "stream", "x-max-age": "1D", segment_key: 100_000_000, **offsets}
    exported_arguments = {**observed_arguments, "initial_offset": {"literal": [None]}, "plugin-null": None}

    def save(name: str, declaration: dict[str, Any], observation: dict[str, Any]) -> AuditCapture:
        definitions = {
            "rabbitmq_version": version,
            "global_parameters": [{"name": "internal_cluster_id", "value": "broker"}],
            "vhosts": [_vhost(vhost)],
            "queues": [_queue("archive", vhost, **declaration)],
            "users": [{"name": "tester", "tags": [], "password_hash": password_hash, "hashing_algorithm": "sha256"}],
        }
        row = {**_queue("archive", vhost, **observation), "type": "stream", "node": "rabbit@a", "state": "running"}

        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/api/definitions":
                return httpx2.Response(200, json=definitions)
            assert request.url.path in {"/api/queues", "/api/exchanges"}
            return httpx2.Response(200, json=_page(request, [row] if request.url.path == "/api/queues" else []))

        path = tmp_path / f"{name}.json"
        with _client(monkeypatch, handler) as client:
            capture = client.collect_audit_capture()
        capture.save(path)
        saved = path.read_text(encoding="utf-8")
        assert password_hash not in saved
        data = json.loads(saved)
        assert data["definitions"]["queues"][0]["arguments"] == declaration
        assert data["queues"][0]["arguments"] == observation
        loaded = AuditCapture.load(path)
        assert loaded.manifest.broker_version == version
        replayed = compare_captures(capture, loaded)
        assert replayed.queues.attributes == ()
        assert replayed.stream_configuration_evidence.changed == ()
        replay_path = tmp_path / f"{name}-replay.json"
        loaded.save(replay_path)
        assert json.loads(replay_path.read_text(encoding="utf-8")) == data
        return loaded

    before = save("before", exported_arguments, observed_arguments)
    (queue,) = before.to_auditor().definitions.queues
    assert queue.arguments.initial_offset == typed_offset
    assert queue.arguments.root == exported_arguments

    after = save(
        "after",
        {**exported_arguments, "x-stream-initial-offset": 43},
        {**observed_arguments, "x-stream-initial-offset": 43, segment_key: 50_000_000},
    )
    _assert_stream_evidence_replay(before, after, typed_offset, invalid_offset=bool(offsets) and typed_offset is None)


def _assert_stream_evidence_replay(
    before: AuditCapture, after: AuditCapture, typed_offset: int | None, *, invalid_offset: bool
) -> None:
    comparison = compare_captures(before, after)
    (change,) = comparison.queues.attributes
    assert change.identity == NodeId("/streams", "archive", NodeKind.QUEUE, "broker")
    assert change.changed_fields == ("arguments",)
    assert change.indeterminate_fields == ()
    inputs = comparison.stream_configuration_evidence
    initial, segment = inputs.changed
    assert initial.setting == "stream_initial_offset"
    assert initial.before.declared_argument.value == typed_offset
    assert initial.after.declared_argument.value == initial.after.observed_argument.value == 43
    assert initial.after.status is (
        ConfigurationStatus.UNKNOWN if after.manifest.broker_version == "4.4.2" else ConfigurationStatus.NOT_APPLICABLE
    )
    assert segment.setting == "stream_max_segment_size_bytes"
    assert segment.after.declared_argument.value == 100_000_000
    assert segment.after.observed_argument.value == 50_000_000
    assert inputs.conflicts == (segment,)
    assert ConfigurationUncertainty.POLICY_DEFINITIONS_NOT_CAPTURED in segment.after.uncertainties
    assert inputs.unavailable == ((initial, segment) if invalid_offset else (segment,))
    assert not comparison.effective_queue_settings.changed

    left, right = (
        ClusterAuditor.from_topology(pickle.loads(pickle.dumps(bundle.to_auditor().topology)))
        for bundle in (before, after)
    )
    transferred = left.compare(right).stream_configuration_evidence
    assert transferred.changed == inputs.changed
    assert transferred.conflicts == inputs.conflicts
    assert transferred.unavailable == inputs.unavailable
    gap = (ComparisonGap.DEFINITIONS_NOT_CAPTURED,)
    assert transferred.evidence == ComparisonEvidence(gap, gap)


_PROVENANCE_CLUSTER = "synthetic-definitions-cluster"
_OTHER_CLUSTER = "synthetic-other-cluster"
_OTHER_VERSION = "synthetic-other-version"


@pytest.mark.parametrize("tag_fields", [{}, {"member-placement-tag": None}, {"member-placement-tag": " AZ-é "}])
def test_placement_tag_sanitization_preserves_presence_and_literal_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag_fields: dict[str, object]
) -> None:
    arguments = {"x-queue-type": "quorum", **{f"x-{name}": value for name, value in tag_fields.items()}}
    policy = {**tag_fields, "member_placement_tag": {"literal": [None]}, "plugin-null": None}
    worker = _queue("worker", "v", **arguments)
    exported_worker = _queue("worker", "v", **arguments, member_placement_tag={"literal": None})
    policy_row = {"name": "placement", "vhost": "v", "pattern": "^worker$", "apply-to": "queues", "priority": 1}
    definitions = {
        "rabbitmq_version": "4.4.2",
        "vhosts": [_vhost("v")],
        "queues": [exported_worker],
        "policies": [{**policy_row, "definition": policy}],
        "parameters": [
            {
                "component": "operator_policy",
                "name": "operator",
                "vhost": "v",
                "value": {
                    "pattern": "^worker$",
                    "apply-to": "queues",
                    "priority": 1,
                    "definition": policy,
                },
            }
        ],
    }
    observation = {
        **worker,
        "node": "rabbit@a",
        "state": "running",
        "type": "quorum",
        "policy": "placement",
        "operator_policy": "operator",
        "effective_policy_definition": policy,
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        assert request.url.path in {"/api/queues", "/api/exchanges"}
        return httpx2.Response(200, json=_page(request, [observation] if request.url.path == "/api/queues" else []))

    path = tmp_path / "placement.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(path)
    loaded = AuditCapture.load(path)
    replay_path = tmp_path / "replay.json"
    loaded.save(replay_path)
    saved = json.loads(replay_path.read_text(encoding="utf-8"))
    (row,) = saved["queues"]
    assert row["arguments"] == arguments
    assert row["effective_policy_definition"] == policy
    assert saved["definitions"]["queues"] == [exported_worker]
    replay = loaded.to_auditor().definitions
    assert replay.queues[0].arguments.member_placement_tag == tag_fields.get("member-placement-tag")
    assert replay.policies[0].definition.model_dump() == policy
    operator = replay.parameters[0].as_operator_policy()
    assert operator is not None and operator.definition.model_dump() == policy


def _collect_with_identity(monkeypatch: pytest.MonkeyPatch, *ids: str | None) -> AuditCapture:
    definitions = {
        "vhosts": [],
        "product_version": "4.3.8",
        "global_parameters": [{"name": "internal_cluster_id", "value": value} for value in ids],
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        return httpx2.Response(200, json=_page(request, []))

    with _client(monkeypatch, handler) as client:
        return client.collect_audit_capture()


def _assert_safe_provenance_error(error: AuditCaptureError) -> None:
    assert error.__cause__ is None
    assert error.__context__ is None
    diagnostic = "".join(traceback.format_exception(error))
    assert not any(value in diagnostic for value in (_PROVENANCE_CLUSTER, _OTHER_CLUSTER, _OTHER_VERSION))


@pytest.mark.parametrize(
    ("field", "value", "diagnostic"),
    [
        pytest.param("cluster_id", _OTHER_CLUSTER, "cluster ID", id="conflicting-id"),
        pytest.param("broker_version", _OTHER_VERSION, "broker version", id="conflicting-version"),
        pytest.param("broker_version", None, "broker version", id="missing-version-claim"),
        pytest.param("schema_version", True, "version 1", id="boolean-schema"),
        pytest.param("schema_version", 1.0, "version 1", id="float-schema"),
    ],
)
def test_load_rejects_inconsistent_manifest_before_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object, diagnostic: str
) -> None:
    path = tmp_path / "capture.json"
    _collect_with_identity(monkeypatch, _PROVENANCE_CLUSTER).save(path)
    valid = AuditCapture.load(path)
    assert valid.manifest.broker_version == "4.3.8"
    assert valid.manifest.broker_version_source == "definitions"
    replay = valid.to_auditor()
    assert compare_captures(valid, valid) == compare_captures(replay, replay)

    data = json.loads(path.read_text(encoding="utf-8"))
    data["manifest"][field] = value
    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AuditCaptureError, match=diagnostic) as caught:
        AuditCapture.load(tampered_path)
    _assert_safe_provenance_error(caught.value)


@pytest.mark.parametrize("reverse", [False, True], ids=["first-id-first", "other-id-first"])
def test_collect_and_load_reject_conflicting_definition_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool
) -> None:
    ids = (_PROVENANCE_CLUSTER, _OTHER_CLUSTER)
    if reverse:
        ids = ids[::-1]
    message = "Capture definitions contain conflicting cluster IDs"

    with pytest.raises(AuditCaptureError, match=message) as collection:
        _collect_with_identity(monkeypatch, *ids)
    _assert_safe_provenance_error(collection.value)

    path = tmp_path / "capture.json"
    _collect_with_identity(monkeypatch, ids[0]).save(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["definitions"]["global_parameters"].append({"name": "internal_cluster_id", "value": ids[1]})
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AuditCaptureError, match=message) as loading:
        AuditCapture.load(path)
    _assert_safe_provenance_error(loading.value)
    assert str(collection.value) == str(loading.value)


def test_capture_comparison_and_replay_use_the_same_definition_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "capture.json"
    capture = _collect_with_identity(monkeypatch, "", None, _PROVENANCE_CLUSTER, _PROVENANCE_CLUSTER)
    capture.save(path)
    loaded = AuditCapture.load(path)
    assert loaded.manifest.cluster_id == _PROVENANCE_CLUSTER
    replay = loaded.to_auditor()
    assert replay.cluster_id == _PROVENANCE_CLUSTER

    other = _collect_with_identity(monkeypatch, _OTHER_CLUSTER)
    with pytest.raises(TopologyAnalysisError, match="conflicting cluster IDs"):
        compare_captures(loaded, other, cluster_id=_PROVENANCE_CLUSTER)
    with pytest.raises(TopologyAnalysisError, match="conflicting cluster IDs"):
        compare_captures(replay, other.to_auditor(), cluster_id=_PROVENANCE_CLUSTER)

    data = json.loads(path.read_text(encoding="utf-8"))
    data["manifest"]["cluster_id"] = None
    path.write_text(json.dumps(data), encoding="utf-8")
    assert compare_captures(loaded, AuditCapture.load(path)).cluster_id == _PROVENANCE_CLUSTER


def test_load_rejects_manifest_only_identity_and_allows_explicit_mapping_for_missing_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "capture.json"
    _collect_with_identity(monkeypatch, "", None).save(path)
    valid = AuditCapture.load(path)
    replay = valid.to_auditor()
    assert not valid.manifest.cluster_id and not replay.cluster_id
    for capture in (valid, replay):
        with pytest.raises(TopologyAnalysisError, match="mapping is required"):
            compare_captures(capture, capture)
        assert compare_captures(capture, capture, cluster_id="mapped-cluster").cluster_id == "mapped-cluster"

    data = json.loads(path.read_text(encoding="utf-8"))
    data["manifest"]["cluster_id"] = _OTHER_CLUSTER
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AuditCaptureError, match="cluster ID") as caught:
        AuditCapture.load(path)
    _assert_safe_provenance_error(caught.value)


@pytest.mark.parametrize("ttl, expiry", [(0, 600_000), (None, None)], ids=["ints", "nulls"])
def test_quorum_duration_evidence_survives_sanitized_capture_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ttl: int | None, expiry: int | None
) -> None:
    worker = _queue("worker", "v")
    del worker["arguments"]
    definitions = {
        "rabbitmq_version": "4.3.8",
        "vhosts": [_vhost("v", "quorum")],
        "queues": [worker],
        "policies": [],
        "parameters": [],
    }
    arguments = {"x-queue-type": "quorum", "x-message-ttl": ttl, "x-expires": expiry}
    observation = {
        **worker,
        "node": "rabbit@a",
        "state": "running",
        "type": "quorum",
        "policy": None,
        "operator_policy": None,
        "arguments": arguments,
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        rows = [observation] if request.url.path == "/api/queues" else []
        return httpx2.Response(200, json=_page(request, rows))

    saved_path = tmp_path / "quorum.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(saved_path)

    bundle = json.loads(saved_path.read_text(encoding="utf-8"))
    assert bundle["queues"][0]["arguments"] == arguments
    saved = AuditCapture.load(saved_path)
    (row,) = saved.to_auditor().queue_limits()
    for setting, key, value in (
        (row.configuration.message_ttl_ms, "x-message-ttl", ttl),
        (row.configuration.queue_expiry_ms, "x-expires", expiry),
    ):
        assert setting.value == value
        assert setting.status is (ConfigurationStatus.UNKNOWN if value is None else ConfigurationStatus.KNOWN)
        assert setting.uncertainties == ((ConfigurationUncertainty.CAPTURED_NULL,) if value is None else ())
        assert setting.evidence == (ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, key, value),)

    # Mimic a bundle saved before these keys were retained.
    bundle["queues"][0]["arguments"] = {"x-queue-type": "quorum"}
    legacy_path = tmp_path / "legacy.json"
    legacy_path.write_text(json.dumps(bundle), encoding="utf-8")
    legacy = AuditCapture.load(legacy_path)
    (legacy_row,) = legacy.to_auditor().queue_limits()
    for setting in (legacy_row.configuration.message_ttl_ms, legacy_row.configuration.queue_expiry_ms):
        assert setting.status is ConfigurationStatus.UNKNOWN
        assert setting.uncertainties == (ConfigurationUncertainty.ARGUMENTS_NOT_CAPTURED,)
        assert setting.evidence == ()
    comparison = compare_captures(legacy, saved, cluster_id="test-cluster").effective_queue_settings
    assert comparison.changed == ()
    assert {item.setting for item in comparison.unavailable} >= {"message_ttl_ms", "queue_expiry_ms"}


def test_collect_multiple_pages_and_replay_existing_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    definitions_path = _FIXTURES / "full-export-definitions.json"
    queues_path = _FIXTURES / "queues-get-all-no-stats.json"
    exchanges_path = _FIXTURES / "exchanges-get-all-no-stats.json"
    definitions = json.loads(definitions_path.read_text())
    listings = {
        "/api/queues": json.loads(queues_path.read_text()),
        "/api/exchanges": json.loads(exchanges_path.read_text()),
    }
    requested: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        path = request.url.path
        requested.append((path, dict(request.url.params)))
        if path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        return httpx2.Response(200, json=_page(request, listings[path]))

    with _client(monkeypatch, handler) as client:
        capture = client.collect_audit_capture(page_size=10)

    expected: list[tuple[str, dict[str, str]]] = [("/api/definitions", {})]
    for endpoint, page_count in (("/api/queues", 2), ("/api/exchanges", 8)):
        expected.extend((endpoint, {"page": str(page), "page_size": "10"}) for page in range(1, page_count + 1))
    assert requested == expected
    manifest = capture.manifest
    assert manifest.schema_version == 1
    assert manifest.scope == "cluster"
    assert manifest.cluster_name == "my-lab-rabbit"
    assert manifest.cluster_id is None
    assert manifest.broker_version == definitions["rabbitmq_version"]
    assert manifest.broker_version_source == "definitions"
    assert manifest.queues.pages[-1].item_count == 3
    assert manifest.exchanges.pages[-1].page == 8
    assert manifest.exchanges.pages[-1].total_count == 76
    times = [
        time
        for endpoint in (manifest.definitions, manifest.queues, manifest.exchanges)
        for time in (endpoint.started_at, endpoint.finished_at)
    ]
    assert times == sorted(times)
    assert all(time.tzinfo is not None for time in times)

    path = tmp_path / "capture.json"
    capture.save(path)
    loaded = AuditCapture.load(path)
    assert loaded.manifest == manifest
    hosts = {"localhost"}
    reference = ClusterAuditor.from_files(
        definitions_path,
        queues_path=queues_path,
        exchanges_path=exchanges_path,
        in_cluster_amqp_hosts=hosts,
    )
    replay = loaded.to_auditor(in_cluster_amqp_hosts=hosts)
    assert replay.topology == reference.topology
    assert replay.audit() == capture.to_auditor(in_cluster_amqp_hosts=hosts).audit() == reference.audit()
    assert replay.message_loop_candidates().cycles
    assert replay.quorum_delivery_configuration()
    catch_all = next(row for row in replay.catch_all_policy_scopes() if row.declaration.id.name == "all-queues")
    assert tuple(resource.name for resource in catch_all.selected_resources) == ("orders.q",)
    assert [(tie.first.id.name, tie.second.id.name) for tie in replay.potential_policy_priority_ties()] == [
        ("tie-ae-a", "tie-ae-b"),
        ("tie-dlx-a", "tie-dlx-b"),
    ]
    _assert_tie_consequences(replay)
    comparison = compare_captures(capture, loaded, cluster_id="rabbitmq-4.2.9-fixture")
    assert comparison.cluster_id == "rabbitmq-4.2.9-fixture"
    assert comparison.bindings.added == comparison.bindings.removed == ()
    assert comparison.queues.added == comparison.queues.removed == ()
    assert comparison.policy_selections.changed == ()


def _assert_tie_consequences(replay: ClusterAuditor) -> None:
    alternate, dlx = replay.policy_priority_tie_consequences()
    assert [(row.key, row.first_value, row.second_value, row.resource_types) for row in alternate.differences] == [
        ("alternate-exchange", "ae.a", "ae.b", ("exchange",))
    ]
    assert [(row.key, row.first_value, row.second_value, row.resource_types) for row in dlx.differences] == [
        ("dead-letter-exchange", "dlx.a", "dlx.b", ("classic", "quorum"))
    ]
    assert not dlx.first_selected_resources
    assert [resource.name for resource in dlx.second_selected_resources] == ["orders.q"]
    assert replay.audit().policy_priority_tie_consequences == (alternate, dlx)


@pytest.mark.parametrize(
    ("filtered_endpoint", "absent_status"),
    [
        ("/api/exchanges", PolicyExchangeReferenceStatus.UNDETERMINED),
        ("/api/queues", PolicyExchangeReferenceStatus.MISSING),
        (None, PolicyExchangeReferenceStatus.MISSING),
    ],
)
def test_policy_exchange_references_replay_listing_completeness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filtered_endpoint: str | None,
    absent_status: PolicyExchangeReferenceStatus,
) -> None:
    vhost = "policy"
    definitions = {
        "vhosts": [_vhost(vhost)],
        "policies": [
            _policy(
                "future",
                "^future$",
                "all",
                10,
                vhost=vhost,
                definition={"alternate-exchange": "visible", "dead-letter-exchange": "absent"},
            ),
        ],
    }
    observations = {"/api/queues": [], "/api/exchanges": [_exchange("visible", vhost)]}

    def handler(request: httpx2.Request) -> httpx2.Response:
        endpoint = request.url.path
        if endpoint == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        page = _page(request, observations[endpoint])
        if endpoint == filtered_endpoint:
            page["total_count"] += 1
        return httpx2.Response(200, json=page)

    path = tmp_path / "policy-references.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(path)
    auditor = AuditCapture.load(path).to_auditor()
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    references = auditor.policy_exchange_references()
    assert [(row.target.name, row.status) for row in references] == [
        ("visible", PolicyExchangeReferenceStatus.PRESENT),
        ("absent", absent_status),
    ]
    assert references == transferred.audit().policy_exchange_references
    assert not auditor.topology.nodes


def test_topic_binding_redundancy_survives_capture_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vhost = "/"
    exchange = _exchange("events", vhost, type_="topic")
    queue = _queue("worker", vhost)
    omitted = _binding("events", "worker", "orders.cancelled", vhost=vhost)
    del omitted["arguments"]
    definitions = {
        "global_parameters": [{"name": "internal_cluster_id", "value": "cluster"}],
        "vhosts": [_vhost(vhost)],
        "queues": [queue],
        "exchanges": [exchange],
        "bindings": [
            _binding("events", "worker", "orders.#", vhost=vhost),
            _binding("events", "worker", "orders.created", vhost=vhost),
            _binding("events", "worker", "orders.updated", vhost=vhost, arguments={"custom": None}),
            omitted,
        ],
    }
    observations = {
        "/api/queues": [
            _observed_queue("worker", vhost, type="classic", arguments={"x-queue-type": "classic"}).model_dump(
                mode="json", by_alias=True, exclude_unset=True
            )
        ],
        "/api/exchanges": [dict(exchange, policy=None, operator_policy=None)],
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        return httpx2.Response(200, json=_page(request, observations[path]))

    with _client(monkeypatch, handler) as client:
        capture = client.collect_audit_capture()
    path = tmp_path / "capture.json"
    capture.save(path)
    loaded = AuditCapture.load(path)
    replay = loaded.to_auditor()

    (finding,) = replay.redundant_topic_bindings()
    assert (finding.literal_binding.routing_key, finding.wildcard_binding.routing_key) == ("orders.created", "orders.#")
    assert replay.audit().redundant_topic_bindings == capture.to_auditor().redundant_topic_bindings() == (finding,)
    comparison = compare_captures(capture, loaded).bindings
    assert comparison.added == comparison.removed == ()
    gap = (ComparisonGap.BINDING_ARGUMENTS_UNAVAILABLE,)
    assert comparison.evidence == ComparisonEvidence(before=gap, after=gap)


def test_principal_lookup_orders_grants_and_survives_replay_and_graph_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    password_hash = "synthetic-user-hash"
    hashing_algorithm = "synthetic-user-algorithm"
    password = "synthetic-user-password"
    limit_key = "synthetic-user-limit"
    definitions = {
        "users": [
            {
                "name": "writer",
                "tags": ["monitoring", "management"],
                "password_hash": password_hash,
                "hashing_algorithm": hashing_algorithm,
                "password": password,
                "limits": {limit_key: 2},
            },
            {"name": "idle", "tags": [], "password_hash": password_hash, "hashing_algorithm": hashing_algorithm},
        ],
        "vhosts": [{"name": "/west"}, {"name": "/east"}],
        "permissions": [
            {"user": "writer", "vhost": "/west", "configure": "(", "write": ".*", "read": "^(.*)$"},
            {"user": "writer", "vhost": "/east", "configure": ".*", "write": r"^orders\.in$", "read": ".*"},
        ],
        "topic_permissions": [
            {"user": "writer", "vhost": "/east", "exchange": "events", "write": ".*", "read": ""},
            {"user": "topic-only", "vhost": "/unlisted", "exchange": "events", "write": "^$", "read": "^$"},
            {"user": "writer", "vhost": "/west", "exchange": "events", "write": "^$", "read": "^$"},
            {"user": "writer", "vhost": "/east", "exchange": "archive", "write": "^.*$", "read": ".*"},
        ],
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        assert request.url.path in {"/api/queues", "/api/exchanges"}
        return httpx2.Response(200, json=_page(request, []))

    path = tmp_path / "principal-permissions.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(path)
    assert password_hash not in path.read_text()
    assert password not in path.read_text()

    direct = ClusterAuditor(ClusterDefinitionsResponse.model_validate(definitions))
    inventory = direct.principal_permissions_inventory()
    assert inventory.users_captured and inventory.permissions_captured and inventory.topic_permissions_captured
    idle, topic_only, writer = inventory.principals
    assert idle == PrincipalPermissions("idle", (), (), ())
    assert topic_only == PrincipalPermissions(
        "topic-only", None, (), (("/unlisted", VhostTopicPermission("topic-only", "events", "^$", "^$")),)
    )
    assert writer == PrincipalPermissions(
        "writer",
        ("management", "monitoring"),
        (
            ("/east", VhostPermission("writer", ".*", r"^orders\.in$", ".*")),
            ("/west", VhostPermission("writer", "(", ".*", "^(.*)$")),
        ),
        (
            ("/east", VhostTopicPermission("writer", "archive", "^.*$", ".*")),
            ("/east", VhostTopicPermission("writer", "events", ".*", "")),
            ("/west", VhostTopicPermission("writer", "events", "^$", "^$")),
        ),
    )
    assert writer.permissions is not None and writer.topic_permissions is not None
    (_, east), (_, west) = writer.permissions
    assert east.configure_is_wildcard and east.read_is_wildcard and not east.write_is_wildcard
    assert west.write_is_wildcard and not west.configure_is_wildcard and not west.read_is_wildcard
    (_, archive), (_, events), _ = writer.topic_permissions
    assert archive.read_is_wildcard and not archive.write_is_wildcard
    assert events.write_is_wildcard and not events.read_is_wildcard
    assert direct.topology.captured_users == (CapturedUser("idle", ()), CapturedUser("writer", writer.tags or ()))
    assert not direct.topology.nodes and not direct.topology.edges

    serialized = pickle.dumps(direct.topology)
    restored = ClusterAuditor.from_topology(pickle.loads(serialized))
    replay = AuditCapture.load(path).to_auditor()
    exposure = direct.permission_exposure()
    for auditor in (direct, replay, restored):
        report = auditor.audit()
        assert auditor.topology == direct.topology
        assert auditor.principal_permissions_inventory() == report.principal_permissions_inventory == inventory
        assert auditor.permission_exposure() == report.permission_exposure == exposure
        assert auditor.principal_lookup("writer") == writer
        assert auditor.principal_lookup("topic-only") == topic_only
        assert auditor.principal_lookup("idle") == idle
        assert auditor.principal_lookup("Writer") is None
        assert tuple(report.principal_permissions_inventory.by_principal) == ("idle", "topic-only", "writer")
        graph_text = repr(auditor.topology)
        report_text = repr(asdict(report))
        for secret in (password_hash, password, hashing_algorithm, limit_key):
            assert secret.encode() not in serialized
            assert secret not in graph_text
            assert secret not in report_text


@pytest.mark.parametrize("permissions_captured", [False, True])
@pytest.mark.parametrize("topic_permissions_captured", [False, True])
def test_principal_empty_and_omitted_grant_sections_survive_replay_and_graph_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, permissions_captured: bool, topic_permissions_captured: bool
) -> None:
    definitions: dict[str, object] = {
        "users": [{"name": "idle", "tags": [], "password_hash": "test", "hashing_algorithm": "test"}]
    }
    if permissions_captured:
        definitions["permissions"] = []
    if topic_permissions_captured:
        definitions["topic_permissions"] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        payload = definitions if request.url.path == "/api/definitions" else _page(request, [])
        return httpx2.Response(200, json=payload)

    path = tmp_path / "principal-sections.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(path)

    direct = ClusterAuditor(ClusterDefinitionsResponse.model_validate(definitions))
    replay = AuditCapture.load(path).to_auditor()
    restored = ClusterAuditor.from_topology(direct.topology)
    expected = PrincipalPermissions(
        "idle", (), () if permissions_captured else None, () if topic_permissions_captured else None
    )
    for auditor in (direct, replay, restored):
        inventory = auditor.principal_permissions_inventory()
        assert inventory.users_captured
        assert inventory.permissions_captured == permissions_captured
        assert inventory.topic_permissions_captured == topic_permissions_captured
        assert inventory.principals == (expected,)
        assert auditor.audit().principal_permissions_inventory == inventory
        assert auditor.principal_lookup("idle") == expected
        exposure = auditor.permission_exposure()
        assert exposure == auditor.audit().permission_exposure
        assert exposure.users_captured
        assert exposure.permissions_captured == permissions_captured
        assert exposure.topic_permissions_captured == topic_permissions_captured
        row = exposure.by_principal["idle"]
        assert row.tags == ()
        assert (
            row.captured_ordinary_grant_count
            == row.captured_ordinary_wildcard_count
            == (0 if permissions_captured else None)
        )
        assert (
            row.captured_topic_grant_count
            == row.captured_topic_wildcard_count
            == (0 if topic_permissions_captured else None)
        )


@pytest.mark.parametrize("later", ["failed-page", "omitted-bindings", "empty-bindings"])
def test_compare_saved_captures_after_binding_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    cluster_id = "rabbitmq-cluster-id-comparison"
    vhost = "orders"
    origin = NodeId(vhost, "events", NodeKind.EXCHANGE, cluster_id)
    worker = NodeId(vhost, "worker", NodeKind.QUEUE, cluster_id)
    contract = RoutingContract("Empty key reaches worker", origin, "", (RoutingCondition.reaches_all({worker}),))
    exchanges = [_exchange(origin.name, vhost), _exchange("spare", vhost)]
    definitions = {
        "global_parameters": [{"name": "internal_cluster_id", "value": cluster_id}],
        "vhosts": [_vhost(vhost)],
        "queues": [_queue(worker.name, vhost)],
        "exchanges": exchanges,
        "policies": [],
        "parameters": [],
        "bindings": [_binding(origin.name, worker.name, vhost=vhost)],
    }
    observations = {
        "/api/queues": [
            _observed_queue(
                worker.name,
                vhost,
                type="classic",
                arguments={"x-queue-type": "classic"},
                policy=None,
                operator_policy=None,
            ).model_dump(mode="json", by_alias=True, exclude_unset=True)
        ],
        "/api/exchanges": [dict(exchange, policy=None, operator_policy=None) for exchange in exchanges],
    }
    fail_second_page = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        if fail_second_page and path == "/api/exchanges" and request.url.params["page"] == "2":
            return httpx2.Response(403)
        return httpx2.Response(200, json=_page(request, observations[path]))

    before_path, after_path = tmp_path / "before.json", tmp_path / "after.json"
    with _client(monkeypatch, handler) as client:
        original = client.collect_audit_capture(page_size=1)
        original.save(before_path)
        baseline_bytes = before_path.read_bytes()
        if later == "failed-page":
            fail_second_page = True
            with pytest.raises(AuditCaptureError, match=r"/api/exchanges page 2 \(HTTP 403\)"):
                client.collect_audit_capture(page_size=1).save(after_path)
        else:
            if later == "omitted-bindings":
                del definitions["bindings"]
            else:
                definitions["bindings"] = []
            client.collect_audit_capture(page_size=1).save(after_path)

    baseline = AuditCapture.load(before_path)
    assert before_path.read_bytes() == baseline_bytes
    if later == "failed-page":
        assert not after_path.exists()
        replay = compare_captures(baseline, original, routing_contracts=[contract])
        assert replay.bindings == BindingComparison()
        (routing,) = replay.routing_contracts
        assert routing.before == routing.after
        assert routing.before.verdict is RoutingVerdict.SATISFIED
        return

    after = AuditCapture.load(after_path)
    comparison = compare_captures(baseline, after, routing_contracts=[contract])
    for category in (comparison.vhosts, comparison.queues, comparison.exchanges):
        assert not (category.indeterminate or category.added or category.removed or category.attributes)
    assert not (comparison.policy_selections.indeterminate or comparison.policy_selections.changed)

    gaps = (ComparisonGap.BINDINGS_NOT_CAPTURED,) if later == "omitted-bindings" else ()
    removed = () if gaps else (TopologyEdge(origin, worker, EdgeKind.BINDING, ""),)
    assert comparison.bindings == BindingComparison(removed=removed, evidence=ComparisonEvidence(after=gaps))
    assert comparison.bindings.indeterminate == bool(gaps)

    (routing,) = comparison.routing_contracts
    after_verdict = RoutingVerdict.UNDETERMINED if gaps else RoutingVerdict.VIOLATED
    assert (routing.before.verdict, routing.after.verdict) == (RoutingVerdict.SATISFIED, after_verdict)
    assert (routing.before.gaps, routing.after.gaps) == ((), gaps)

    assert after.to_auditor().evaluate_routing_contracts([contract])[0].verdict == after_verdict


def test_compare_policy_contract_between_a_saved_bundle_and_an_auditor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster_id = "broker"
    vhost = "orders"
    queue = _observed_queue(
        "worker", vhost, type="classic", arguments={"x-queue-type": "classic"}, policy="budget", operator_policy=None
    )

    def definitions(cap: int) -> dict[str, object]:
        return {
            "rabbitmq_version": "4.3.8",
            "global_parameters": [{"name": "internal_cluster_id", "value": cluster_id}],
            "vhosts": [_vhost(vhost)],
            "queues": [_queue("worker", vhost)],
            "policies": [
                _policy("budget", "^worker$", "queues", 10, vhost=vhost, definition={"max-length-bytes": cap})
            ],
            "parameters": [],
        }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=definitions(2_048))
        if request.url.path == "/api/queues":
            observed = queue.model_dump(mode="json", by_alias=True, exclude_unset=True)
            return httpx2.Response(200, json=_page(request, [observed]))
        assert request.url.path == "/api/exchanges"
        return httpx2.Response(200, json=_page(request, []))

    path = tmp_path / "before.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(path)
    saved = AuditCapture.load(path)
    later = ClusterAuditor(ClusterDefinitionsResponse.model_validate(definitions(8_192)), queues=[queue], exchanges=[])
    contract = PolicyContract(
        "Byte ceiling", NodeId(vhost, "worker", NodeKind.QUEUE), (PolicyCondition.byte_limit_at_most(4_096),)
    )
    (change,) = compare_captures(saved, later, policy_contracts=[contract]).policy_contracts
    (reverse,) = later.compare(saved, policy_contracts=[contract]).policy_contracts
    assert change.before.verdict is RoutingVerdict.SATISFIED
    assert change.after.verdict is RoutingVerdict.VIOLATED
    assert change.before == reverse.after
    assert change.after == reverse.before


@pytest.mark.parametrize("queues_captured", [True, False])
def test_compare_vhost_capacity_after_saved_bundle_and_trusted_graph_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queues_captured: bool
) -> None:
    vhost = "/pay"

    def definitions(cap: int, *, include_queues: bool) -> dict[str, object]:
        payload: dict[str, object] = {
            "vhosts": [_vhost(vhost)],
            "global_parameters": [{"name": "internal_cluster_id", "value": "broker"}],
            "parameters": [
                {"component": "vhost-limits", "name": "limits", "vhost": vhost, "value": {"max-queues": cap}}
            ],
        }
        if include_queues:
            payload["queues"] = [_queue("declared", vhost)]
        return payload

    baseline = definitions(2, include_queues=queues_captured)

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=baseline)
        if request.url.path == "/api/queues":
            observation = _observed_queue("observation-only", vhost).model_dump(mode="json", by_alias=True)
            return httpx2.Response(200, json=_page(request, [observation]))
        assert request.url.path == "/api/exchanges"
        return httpx2.Response(200, json=_page(request, []))

    path = tmp_path / "before.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(path)
    saved = AuditCapture.load(path)
    direct = ClusterAuditor(ClusterDefinitionsResponse.model_validate(baseline))
    later = ClusterAuditor(ClusterDefinitionsResponse.model_validate(definitions(1, include_queues=True)))

    report = compare_captures(saved, later).vhost_capacity
    assert report == direct.compare(later).vhost_capacity
    (forward,) = report.vhosts
    (reverse,) = later.compare(saved).vhost_capacity.vhosts
    assert (forward.before, forward.after) == (reverse.after, reverse.before)
    assert forward.changed_fields == ("max_queues",)
    assert forward.before is not None and forward.after is not None
    assert forward.before.captured_queue_count == (1 if queues_captured else None)
    assert forward.before.queue_limit_minus_captured_count == (1 if queues_captured else None)
    assert forward.after.captured_queue_count == 1
    assert forward.after.queue_limit_minus_captured_count == 0
    assert report.evidence.before == (() if queues_captured else (ComparisonGap.QUEUES_NOT_CAPTURED,))
    assert pickle.loads(pickle.dumps(report)) == report

    transferred_before, transferred_after = (
        ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
        for auditor in (saved.to_auditor(), later)
    )
    topology_only = transferred_before.compare(transferred_after).vhost_capacity
    (row,) = topology_only.vhosts
    gap = (ComparisonGap.DEFINITIONS_NOT_CAPTURED,)
    assert topology_only.evidence == ComparisonEvidence(gap, gap)
    assert row.before is not None and row.after is not None
    assert row.before.max_queues == VhostLimit(VhostLimitStatus.CAPPED, 2)
    assert row.after.max_queues == VhostLimit(VhostLimitStatus.CAPPED, 1)
    assert row.changed_fields == ("max_queues",)
    assert row.indeterminate_fields == ("captured_queue_count",)
    for side in (row.before, row.after):
        assert side.captured_queue_count is side.queue_limit_minus_captured_count is None


@pytest.mark.parametrize("version", ["4.3.8", "4.4.2"])
def test_compare_quorum_delivery_after_saved_bundle_and_trusted_graph_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    def saved(filename: str) -> AuditCapture:
        fixture = Path(__file__).parent / "quorum-configuration" / version / filename
        replay = json.loads(fixture.read_bytes())

        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/api/definitions":
                return httpx2.Response(200, json=replay["definitions"])
            rows = {"/api/queues": replay["queues"], "/api/exchanges": replay["exchanges"]}
            return httpx2.Response(200, json=_page(request, rows[request.url.path]))

        path = tmp_path / filename
        with _client(monkeypatch, handler) as client:
            client.collect_audit_capture().save(path)
        return AuditCapture.load(path)

    before, after = saved("configuration.json"), saved("operator-configuration.json")
    contract = PolicyContract(
        "delivery requirements",
        NodeId("captured", "configured", NodeKind.QUEUE),
        (
            PolicyCondition.delivery_limit_at_most(20),
            PolicyCondition.delayed_retry_type_is("all"),
            PolicyCondition.consumer_timeout_at_most(120_000),
            PolicyCondition.dead_letter_strategy_is("disabled"),
        ),
    )
    comparison = compare_captures(before, after, cluster_id="broker", policy_contracts=[contract])
    settings = comparison.effective_queue_settings
    assert [(row.setting, row.before.value, row.after.value) for row in settings.changed] == [
        ("delayed_retry_max", 30_000, 8_000),
        ("delayed_retry_type", "all", "returned"),
        ("delivery_limit", 20, 25),
    ]
    limit = settings.changed[-1]
    assert limit.queue == NodeId("captured", "configured", NodeKind.QUEUE, "broker")
    assert limit.before.evidence == (ConfigurationEvidence(ConfigurationSource.BROKER_DEFAULT, "delivery-limit", 20),)
    assert (
        ConfigurationEvidence(ConfigurationSource.OPERATOR_POLICY, "delivery-limit", 25, "operator")
        in limit.after.evidence
    )
    (timeout,) = settings.unavailable
    assert timeout.setting == "consumer_disconnected_timeout"
    assert timeout.before.value == 60_000
    assert timeout.after.uncertainties == (ConfigurationUncertainty.BROKER_DEFAULT_NOT_CAPTURED,)

    (outcome,) = comparison.policy_contracts
    assert outcome.contract.queue == limit.queue
    assert outcome.before.verdict is RoutingVerdict.SATISFIED
    assert outcome.after.verdict is RoutingVerdict.VIOLATED
    assert outcome.after.result is not None
    cap, retry, consumer_timeout, strategy = outcome.after.result.conditions
    assert cap.verdict is retry.verdict is RoutingVerdict.VIOLATED
    assert cap.evidence == limit.after
    assert retry.evidence == settings.changed[1].after
    assert consumer_timeout.verdict is strategy.verdict is RoutingVerdict.SATISFIED

    left, right = (
        ClusterAuditor.from_topology(pickle.loads(pickle.dumps(bundle.to_auditor().topology)))
        for bundle in (before, after)
    )
    replayed = left.compare(right, cluster_id="broker", policy_contracts=[contract])
    assert replayed.policy_contracts == comparison.policy_contracts
    transferred = replayed.effective_queue_settings
    assert transferred.changed == settings.changed
    assert transferred.unavailable == settings.unavailable
    gap = (ComparisonGap.DEFINITIONS_NOT_CAPTURED,)
    assert transferred.evidence == ComparisonEvidence(gap, gap)


def test_compare_quorum_resilience_after_saved_bundle_and_trusted_graph_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vhost, name = "/pay", "ledger"
    definitions = {
        "global_parameters": [{"name": "internal_cluster_id", "value": "broker"}],
        "vhosts": [_vhost(vhost)],
        "queues": [_queue(name, vhost, **{"x-queue-type": "quorum"})],
    }

    def observed(last: str) -> QueueResponse:
        members = ("a", "b", last)
        return _observed_queue(name, vhost, members=members, leader="a", online=members)

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        if request.url.path == "/api/queues":
            return httpx2.Response(200, json=_page(request, [observed("c").model_dump(mode="json", by_alias=True)]))
        assert request.url.path == "/api/exchanges"
        return httpx2.Response(200, json=_page(request, []))

    path = tmp_path / "before.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(path)
    saved = AuditCapture.load(path)
    parsed = ClusterDefinitionsResponse.model_validate(definitions)
    direct = ClusterAuditor(parsed, queues=[observed("c")], exchanges=[])
    later = ClusterAuditor(parsed, queues=[observed("d")], exchanges=[])
    domains = {"a": "zone-1", "b": "zone-2", "c": "zone-3", "d": "zone-1"}
    request = QuorumResilienceComparisonRequest(
        scenarios=[QuorumFailureScenario(failed_domains=("zone-1",))],
        before_failure_domains=domains,
        after_failure_domains=domains,
    )

    report = compare_captures(saved, later, quorum_resilience=request).quorum_resilience
    assert report is not None and report == direct.compare(later, quorum_resilience=request).quorum_resilience
    assert pickle.loads(pickle.dumps(report)) == report
    assert report.queues[0].members_left == ("c",)
    assert report.queues[0].members_joined == ("d",)
    assert report.scenarios[0].queues[0].member_majority_lost
    reverse = later.compare(saved, quorum_resilience=request).quorum_resilience
    assert reverse is not None
    assert reverse.queues[0].members_left == ("d",)
    assert reverse.scenarios[0].queues[0].after == report.scenarios[0].queues[0].before

    transferred_before, transferred_after = (
        ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
        for auditor in (saved.to_auditor(), later)
    )
    topology_only = transferred_before.compare(transferred_after, quorum_resilience=request).quorum_resilience
    assert topology_only is not None
    gap = (ComparisonGap.DEFINITIONS_NOT_CAPTURED,)
    assert topology_only.evidence == ComparisonEvidence(gap, gap)
    assert topology_only.queues == report.queues
    assert topology_only.scenarios == report.scenarios


def test_compare_captured_grants_after_sanitized_replay_and_trusted_graph_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    password_hash = "synthetic-grant-comparison-hash"

    def definitions(write: str, *, include_topic: bool) -> dict[str, object]:
        return {
            "global_parameters": [{"name": "internal_cluster_id", "value": "broker"}],
            "users": [
                {
                    "name": "writer",
                    "tags": [] if include_topic else ["administrator"],
                    "password_hash": password_hash,
                    "hashing_algorithm": "sha256",
                }
            ],
            "vhosts": [_vhost("/orders"), _vhost("/staging")],
            "permissions": [{"vhost": "/orders", "user": "writer", "configure": "^$", "write": write, "read": ""}],
            "topic_permissions": [
                {"vhost": "/staging", "user": "writer", "exchange": "events", "write": r"^order\.", "read": ""}
            ]
            if include_topic
            else [],
        }

    def save(name: str, payload: dict[str, object]) -> AuditCapture:
        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/api/definitions":
                return httpx2.Response(200, json=payload)
            assert request.url.path in {"/api/queues", "/api/exchanges"}
            return httpx2.Response(200, json=_page(request, []))

        path = tmp_path / f"{name}.json"
        with _client(monkeypatch, handler) as client:
            client.collect_audit_capture().save(path)
        assert password_hash not in path.read_text()
        return AuditCapture.load(path)

    baseline = definitions(r"^orders\.in$", include_topic=True)
    later = definitions(r"^orders\.out$", include_topic=False)
    before, after = save("before", baseline), save("after", later)
    comparison = compare_captures(before, after)
    (change,) = comparison.permissions.changed
    (removed,) = comparison.topic_permissions.removed
    assert change.identity.vhost == "/orders"
    assert change.identity.principal == removed.identity.principal == "writer"
    assert change.before == (VhostPermission("writer", "^$", r"^orders\.in$", ""),)
    assert change.after == (VhostPermission("writer", "^$", r"^orders\.out$", ""),)
    assert removed.identity.vhost == "/staging"
    assert removed.identity.exchange == "events"
    assert removed.before == (VhostTopicPermission("writer", "events", r"^order\.", ""),)
    assert removed.after == ()
    exposure = comparison.permission_exposure
    (writer,) = exposure.principals
    assert writer.topic_exchanges_removed == (("/staging", "events"),)
    assert writer.management_tags is not None and writer.management_tags.added == ("administrator",)

    direct_before, direct_after = (
        ClusterAuditor(ClusterDefinitionsResponse.model_validate(payload)) for payload in (baseline, later)
    )
    transferred_before, transferred_after = (
        ClusterAuditor.from_topology(pickle.loads(pickle.dumps(capture.to_auditor().topology)))
        for capture in (before, after)
    )
    for result in (
        direct_before.compare(direct_after),
        transferred_before.compare(transferred_after),
        compare_captures(before, direct_after),
        direct_before.compare(after),
    ):
        assert result.permissions == comparison.permissions
        assert result.topic_permissions == comparison.topic_permissions
        assert result.permission_exposure == exposure
        serialized = pickle.dumps(result)
        assert password_hash.encode() not in serialized
        assert pickle.loads(serialized) == result


@pytest.mark.parametrize("reject", ["status", "schema", "changed_counts", "repeated_page", "duplicate"])
def test_reject_later_page_without_publishing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reject: str) -> None:
    requested: list[tuple[str, str | None]] = []
    rows = [
        {"name": name, "vhost": "/", "type": "direct", "durable": True, "auto_delete": False, "internal": False}
        for name in ("first", "second", "third")
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        path, number = request.url.path, request.url.params.get("page")
        requested.append((path, number))
        if path == "/api/definitions":
            return httpx2.Response(200, json={"vhosts": []})
        if path == "/api/queues":
            return httpx2.Response(200, json=_page(request, []))
        envelope = _page(request, rows)
        if number == "2":
            if reject == "status":
                return httpx2.Response(403, json={"reason": "broker-credential-in-error"})
            if reject == "schema":
                envelope["items"] = [{"secret": "broker-credential-in-error"}]
            if reject == "changed_counts":
                envelope["total_count"] += 1
            if reject in {"repeated_page", "duplicate"}:
                envelope["items"] = rows[:1]
            if reject == "repeated_page":
                envelope["page"] = 1
        return httpx2.Response(200, json=envelope)

    with _client(monkeypatch, handler) as client, pytest.raises(AuditCaptureError) as caught:
        client.collect_audit_capture(page_size=1).save(tmp_path / "capture.json")

    assert requested == [
        ("/api/definitions", None),
        ("/api/queues", "1"),
        ("/api/exchanges", "1"),
        ("/api/exchanges", "2"),
    ]
    assert "/api/exchanges page 2" in str(caught.value)
    assert "broker-credential-in-error" not in "".join(traceback.format_exception(caught.value))
    assert caught.value.__context__ is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("vhost_suffix", "hostname_suffix", "second_header"),
    [
        pytest.param("", "", "second-header-secret", id="unicode"),
        pytest.param("&#65;", "%26%2338%3B%2365%3B", "second-header-secret", id="literal-decimal-reference"),
        pytest.param("", "", "[redacted 1]", id="existing-redaction"),
    ],
)
def test_sanitization_keeps_presence_and_raw_join_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vhost_suffix: str, hostname_suffix: str, second_header: str
) -> None:
    vhost = f"v/h%🦊{vhost_suffix}"
    queue = "q/%2f🔥"
    exchange = "amq://route-segment"
    hostname = quote("vhost:v/h%🦊".encode().decode("latin-1"), safe=":") + hostname_suffix
    definitions: dict[str, Any] = {
        "vhosts": [{"name": vhost, "metadata": {"default_queue_type": "quorum"}, "description": "vhost-secret"}],
        "queues": [{"name": queue, "vhost": vhost, "durable": True, "auto_delete": False}],
        "exchanges": [
            {"name": exchange, "vhost": vhost, "type": "headers", "durable": True, "auto_delete": False},
        ],
        "bindings": [
            {
                "vhost": vhost,
                "source": exchange,
                "destination": queue,
                "destination_type": "queue",
                "routing_key": "",
                "arguments": {"x-match": "all", "authorization": token},
            }
            for token in ("first-header-secret", second_header)
        ],
        "rabbitmq_version": "4.3.8",
        "users": [
            {"name": "account", "password_hash": "password-hash-secret", "hashing_algorithm": "sha256", "tags": []}
        ],
        "permissions": [],
        "policies": [],
        "parameters": [
            {
                "component": "shovel",
                "name": "forward",
                "vhost": vhost,
                "value": {
                    "src-uri": [
                        f"amqp://user:uri-userinfo-secret@local/{quote(vhost, safe='')}?token=query-secret",
                        "amqp://malformed-secret@@",
                    ],
                    "src-queue": queue,
                    "dest-protocol": "amqp10",
                    "dest-uri": f"amqps://user:uri-userinfo-secret@local?hostname={hostname}&key=query-secret",
                    "dest-address": f"/queues/{quote(queue, safe='')}",
                    "ack-mode": None,
                    "password": "shovel-option-secret",
                },
            },
            {"component": "vhost-limits", "name": "limits", "vhost": vhost, "value": []},
            {
                "component": "federation-upstream",
                "name": "upstream",
                "vhost": vhost,
                "value": {"uri": "amqp://user:federation-secret@upstream"},
            },
        ],
    }
    queues = [
        {
            "name": queue,
            "vhost": vhost,
            "type": "quorum",
            "arguments": {"x-queue-type": "quorum", "x-delayed-retry-min": None, "x-dead-letter-exchange": exchange},
            "policy": None,
            "effective_policy_definition": {},
            "durable": True,
            "auto_delete": False,
            "node": "rabbit@local",
            "state": "running",
            "members": ["rabbit@local"],
            "leader": None,
            "online": [],
        }
    ]
    exchanges = [{**definitions["exchanges"][0], "arguments": {}, "internal": False}]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        return httpx2.Response(200, json=_page(request, queues if request.url.path == "/api/queues" else exchanges))

    path = tmp_path / "capture.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(path)

    saved = path.read_text()
    assert "-secret" not in saved
    assert "management.internal" not in saved
    assert "client-credential-value" not in saved
    data = json.loads(saved)
    assert data["definitions"]["permissions"] == data["definitions"]["policies"] == []
    assert "topic_permissions" not in data["definitions"]
    assert "arguments" not in data["definitions"]["queues"][0]
    assert "arguments" not in data["definitions"]["exchanges"][0]
    assert data["definitions"]["parameters"][-1]["value"] == []
    assert data["queues"][0]["arguments"]["x-delayed-retry-min"] is None
    assert data["queues"][0]["policy"] is None
    assert "operator_policy" not in data["queues"][0]
    assert data["queues"][0]["effective_policy_definition"] == {}
    assert data["queues"][0]["online"] == []
    assert data["queues"][0]["leader"] is None
    assert data["exchanges"][0]["arguments"] == {}

    loaded = AuditCapture.load(path)
    replay = loaded.to_auditor(in_cluster_amqp_hosts={"local"})
    original_paths = [tmp_path / f"original-{kind}.json" for kind in ("definitions", "queues", "exchanges")]
    for source_path, source_data in zip(original_paths, (definitions, queues, exchanges), strict=True):
        source_path.write_text(json.dumps(source_data))
    original = ClusterAuditor.from_files(
        original_paths[0],
        queues_path=original_paths[1],
        exchanges_path=original_paths[2],
        in_cluster_amqp_hosts={"local"},
    )
    assert {node.id for node in replay.topology.nodes} == {node.id for node in original.topology.nodes}
    assert next(iter(replay.topology.shovels)).destination.vhost == vhost
    assert replay.shovel_safety() == original.shovel_safety()
    assert replay.quorum_delivery_configuration() == original.quorum_delivery_configuration()
    assert sum(edge.kind == EdgeKind.BINDING for edge in replay.topology.edges) == 2
    assert any(edge.kind == EdgeKind.DEAD_LETTER and edge.target.name == exchange for edge in replay.topology.edges)
    copy = tmp_path / "copy.json"
    loaded.save(copy)
    assert copy.read_bytes() == path.read_bytes()


def test_malformed_shovel_resource_fields_are_sanitized_on_collect_and_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "synthetic-shovel-secret"
    malformed_fields = {
        "src-queue": {"password": marker},
        "src-exchange-key": [marker],
        "dest-address": {"url": marker},
    }
    value = {"src-uri": "amqp://", "dest-uri": "amqp://", "dest-queue": "amqp://literal-queue", **malformed_fields}
    definitions = {
        "vhosts": [_vhost("/")],
        "parameters": [{"component": "shovel", "vhost": "/", "name": "forward", "value": value}],
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        return httpx2.Response(200, json=_page(request, []))

    collected = tmp_path / "collected.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(collected)

    sanitized = collected.read_text()
    assert marker not in sanitized
    bundle = json.loads(sanitized)
    retained = bundle["definitions"]["parameters"][0]["value"]
    assert all(retained[key] is None for key in malformed_fields)
    assert retained["dest-queue"] == value["dest-queue"]

    # Loading an edited bundle also reapplies sanitization.
    retained.update(malformed_fields)
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps(bundle))
    replay = AuditCapture.load(previous)
    (shovel,) = replay.to_auditor().topology.shovels
    assert shovel.source.resource_name is None
    assert shovel.destination.resource_name == value["dest-queue"]
    re_saved = tmp_path / "re-saved.json"
    replay.save(re_saved)
    assert marker not in re_saved.read_text()


def test_compare_saved_shovel_settings_with_redacted_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    value = {
        "src-uri": "amqp://",
        "src-queue": "source",
        "dest-uri": "amqp://",
        "dest-queue": "target",
        "src-prefetch-count": 1000,
        "src-predeclared": False,
        "src-consumer-args": {"x-stream-offset": "first", "token": "synthetic-option-secret"},
    }
    definitions = {
        "global_parameters": [{"name": "internal_cluster_id", "value": "rabbitmq-cluster-id-shovel"}],
        "vhosts": [_vhost("/")],
        "parameters": [{"component": "shovel", "vhost": "/", "name": "forward", "value": value}],
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        return httpx2.Response(200, json=_page(request, []))

    before_path, after_path = tmp_path / "before.json", tmp_path / "after.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(before_path)
        value["src-prefetch-count"] = 50
        value["dest-queue"] = "new-target"
        client.collect_audit_capture().save(after_path)

    assert "synthetic-option-secret" not in before_path.read_text()
    before_json = json.loads(before_path.read_text())
    retained = before_json["definitions"]["parameters"][0]["value"]
    assert retained["src-prefetch-count"] == 1000
    assert retained["src-predeclared"] is False
    assert retained["src-consumer-args"]["x-stream-offset"] == "first"

    after = AuditCapture.load(after_path)
    comparison = compare_captures(AuditCapture.load(before_path), after).shovels
    (change,) = comparison.attributes
    assert change.changed_fields == ("value", "src-prefetch-count")
    assert change.indeterminate_fields == ("src-consumer-args",)


@pytest.mark.parametrize("detect_version", [True, False])
def test_empty_resources_and_version_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, detect_version: bool
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/overview":
            return httpx2.Response(200, json={"rabbitmq_version": "4.3.8", "cluster_name": "broker"})
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json={"vhosts": [], "rabbitmq_version": None})
        return httpx2.Response(200, json=_page(request, []))

    path = tmp_path / "capture.json"
    with _client(monkeypatch, handler, detect_version=detect_version) as client:
        client.collect_audit_capture().save(path)
    capture = AuditCapture.load(path)
    assert capture.manifest.broker_version == ("4.3.8" if detect_version else None)
    assert capture.manifest.broker_version_source == ("overview" if detect_version else None)
    assert capture.manifest.cluster_name == ("broker" if detect_version else None)
    (page,) = capture.manifest.queues.pages
    assert (page.page, page.page_count, page.item_count) == (1, 0, 0)
    assert not capture.to_auditor().topology.nodes
    assert capture.to_auditor().topology.captured_broker_versions == (("4.3.8",) if detect_version else ())
    data = json.loads(path.read_text())
    assert data["definitions"]["rabbitmq_version"] is None
    assert data["queues"] == data["exchanges"] == []

    data["manifest"]["broker_version_source"] = "definitions"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AuditCaptureError, match="broker version"):
        AuditCapture.load(path)


@pytest.mark.parametrize("product_version", ["10.0.0", "4.3.8"])
def test_replay_preserves_legacy_branded_version_claim_without_using_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, product_version: str
) -> None:
    fixture = _LEGACY_CAPTURES / f"48986b9-branded-{product_version}.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    legacy = AuditCapture.load(fixture)
    assert legacy.manifest.schema_version == 1
    assert (legacy.manifest.broker_version, legacy.manifest.broker_version_source) == (product_version, "definitions")

    path = tmp_path / "resaved.json"
    legacy.save(path)
    assert json.loads(path.read_text(encoding="utf-8")) == payload
    resaved = AuditCapture.load(path)
    replay = resaved.to_auditor()
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(replay.topology)))

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=payload["definitions"])
        assert request.url.path in {"/api/queues", "/api/exchanges"}
        return httpx2.Response(200, json=_page(request, payload[request.url.path.removeprefix("/api/")]))

    with _client(monkeypatch, handler) as client:
        fresh = client.collect_audit_capture()
    assert fresh.manifest.broker_version is fresh.manifest.broker_version_source is None
    assert replay.audit() == transferred.audit() == fresh.to_auditor().audit()
    (vhost,) = replay.queue_type_inventory().vhosts
    assert (vhost.vhost, vhost.queue_count) == ("/payments", 1)
    (policy,) = replay.policy_inventory().policies
    assert policy.declaration.id.name == "queue-ttl"
    (quorum,) = replay.quorum_delivery_configuration()
    assert quorum.configuration.broker_version is None

    batch = PermissionOperationBatch(
        "amqp091",
        "rabbit_auth_backend_internal",
        (PermissionOperationQuestion("writer", "/payments", "basic.publish", "", routing_key="sink"),),
    )
    (operation,) = replay.explain_permission_operations(batch)
    assert operation.broker_versions == ()
    assert operation.status == PermissionOperationStatus.UNDETERMINED
    assert operation.gaps == (PermissionOperationGap.BROKER_VERSION_NOT_CAPTURED,)
    assert transferred.explain_permission_operations(batch) == (operation,)

    supported = ClusterAuditor(
        ClusterDefinitionsResponse.model_validate({**payload["definitions"], "rabbitmq_version": "4.3.8"})
    )
    (passing,) = supported.explain_permission_operations(batch)
    assert passing.status == PermissionOperationStatus.PASS
    comparison = compare_captures(resaved, supported, permission_operations=batch)
    assert comparison == replay.compare(supported, permission_operations=batch)
    assert (
        comparison.permission_operations
        == transferred.compare(supported, permission_operations=batch).permission_operations
    )
    (change,) = comparison.permission_operations
    assert change.before == operation and change.after == passing
    assert change.changed is None


@pytest.mark.parametrize(
    ("manifest_fields", "definition_fields", "diagnostic"),
    [
        pytest.param({"broker_version": "10.0.1"}, {}, "broker version", id="mismatched-product-version"),
        pytest.param({"broker_version": None}, {}, "broker version", id="missing-legacy-claim"),
        pytest.param({"broker_version_source": None}, {}, "broker version source", id="missing-source"),
        pytest.param({"broker_version_source": "product_version"}, {}, "version 1 bundle", id="invalid-source"),
        pytest.param(
            {},
            {"rabbitmq_version": "4.2.9", "rabbit_version": "4.3.8"},
            "conflicting broker versions",
            id="conflicting-direct-fields",
        ),
        pytest.param(
            {},
            {"rabbitmq_version": "4.3.8"},
            "broker version",
            id="branding-cannot-override-direct-version",
        ),
        pytest.param(
            {"broker_version_source": "overview"},
            {"rabbitmq_version": "4.3.8"},
            "overview and definitions disagree",
            id="conflicting-overview",
        ),
    ],
)
def test_legacy_branded_bundle_still_rejects_inconsistent_version_claims(
    tmp_path: Path, manifest_fields: dict[str, object], definition_fields: dict[str, str], diagnostic: str
) -> None:
    fixture = _LEGACY_CAPTURES / "48986b9-branded-10.0.0.json"
    payload = json.loads(fixture.read_text(encoding="utf-8"))
    payload["manifest"].update(manifest_fields)
    payload["definitions"].update(definition_fields)
    path = tmp_path / "inconsistent.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(AuditCaptureError, match=diagnostic):
        AuditCapture.load(path)


@pytest.mark.parametrize(
    ("metadata", "overview", "version", "source", "gap"),
    [
        ({"product_name": "RabbitMQ", "product_version": "4.2.0"}, None, "4.2.0", "definitions", None),
        ({"product_version": "4.3.8"}, None, "4.3.8", "definitions", None),
        (
            {"product_name": "Example Platform", "product_version": "4.2.9"},
            None,
            None,
            None,
            PermissionOperationGap.BROKER_VERSION_NOT_CAPTURED,
        ),
        (
            {"product_name": "Example Platform", "product_version": "4.2.9"},
            "4.3.0",
            "4.3.0",
            "overview",
            None,
        ),
        (
            {"product_name": "Example Platform", "product_version": "10", "rabbit_version": "4.2.9"},
            None,
            "4.2.9",
            "definitions",
            None,
        ),
        (
            {
                "product_name": "Example Platform",
                "product_version": "10.0.0",
                "rabbitmq_version": "4.3.8",
                "rabbit_version": "4.3.8",
            },
            None,
            "4.3.8",
            "definitions",
            None,
        ),
        ({"product_name": "RabbitMQ", "product_version": "4.3.9"}, None, "4.3.9", "definitions", None),
        (
            {"product_name": "RabbitMQ", "product_version": "4.3.10"},
            None,
            "4.3.10",
            "definitions",
            PermissionOperationGap.UNSUPPORTED_BROKER_VERSION,
        ),
        (
            {"rabbitmq_version": "4.4.3"},
            None,
            "4.4.3",
            "definitions",
            PermissionOperationGap.UNSUPPORTED_BROKER_VERSION,
        ),
        ({}, None, None, None, PermissionOperationGap.BROKER_VERSION_NOT_CAPTURED),
    ],
)
def test_operation_version_provenance_from_definitions_or_overview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, str],
    overview: str | None,
    version: str | None,
    source: str | None,
    gap: PermissionOperationGap | None,
) -> None:
    payload: dict[str, object] = {
        **metadata,
        "vhosts": [_vhost("/payments")],
        "permissions": [{"vhost": "/payments", "user": "writer", "configure": "", "write": ".*", "read": ""}],
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/overview":
            return httpx2.Response(200, json={"rabbitmq_version": overview, "cluster_name": "broker"})
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=payload)
        return httpx2.Response(200, json=_page(request, []))

    path = tmp_path / "capture.json"
    with _client(monkeypatch, handler, detect_version=overview is not None) as client:
        client.collect_audit_capture().save(path)
    capture = AuditCapture.load(path)
    assert (capture.manifest.broker_version, capture.manifest.broker_version_source) == (version, source)
    batch = PermissionOperationBatch(
        "amqp091",
        "rabbit_auth_backend_internal",
        (PermissionOperationQuestion("writer", "/payments", "basic.publish", "", routing_key="events"),),
    )
    replay = capture.to_auditor()
    (result,) = replay.explain_permission_operations(batch)
    assert result.broker_versions == ((version,) if version else ())
    assert result.gaps == ((gap,) if gap else ())
    assert result.status == (PermissionOperationStatus.UNDETERMINED if gap else PermissionOperationStatus.PASS)
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(replay.topology)))
    assert transferred.explain_permission_operations(batch) == (result,)
    if source != "overview":
        direct = ClusterAuditor(ClusterDefinitionsResponse.model_validate(payload))
        assert direct.explain_permission_operations(batch) == (result,)
    comparison = compare_captures(capture, transferred, cluster_id="mapped", permission_operations=batch)
    assert (
        comparison.permission_operations
        == replay.compare(
            transferred,
            cluster_id="mapped",
            permission_operations=batch,
        ).permission_operations
    )
    (change,) = comparison.permission_operations
    assert change.before == change.after


@pytest.mark.parametrize(
    "metadata",
    [
        {"rabbitmq_version": "4.2.9"},
        {"product_name": "RabbitMQ", "product_version": "4.2.9"},
    ],
)
def test_capture_rejects_conflicting_overview_and_definitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: dict[str, str]
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/overview":
            return httpx2.Response(200, json={"rabbitmq_version": "4.3.8", "cluster_name": "broker"})
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json={"vhosts": [], **metadata})
        return httpx2.Response(200, json=_page(request, []))

    with (
        _client(monkeypatch, handler, detect_version=True) as client,
        pytest.raises(AuditCaptureError, match="broker version"),
    ):
        client.collect_audit_capture()

    path = tmp_path / "capture.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(path)
    data = json.loads(path.read_text())
    data["manifest"].update(broker_version="4.3.8", broker_version_source="overview")
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AuditCaptureError, match="broker version"):
        AuditCapture.load(path)


@pytest.mark.parametrize("version", ["4.2.9", "4.4.2"])
def test_permission_operations_replay_saved_version_and_trusted_topology(
    version: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hidden_hash = "synthetic-operation-user-hash"
    exchange = _exchange("events", "/payments", "topic")
    definitions: dict[str, object] = {
        "product_name": "Branded broker",
        "product_version": "4.4.2",
        "vhosts": [_vhost("/payments")],
        "users": [{"name": "payments-api", "tags": [], "password_hash": hidden_hash, "hashing_algorithm": "sha256"}],
        "exchanges": [{key: value for key, value in exchange.items() if key != "internal"}],
        "permissions": [
            {"vhost": "/payments", "user": "payments-api", "configure": "", "write": "^events$", "read": ""}
        ],
        "topic_permissions": [
            {
                "vhost": "/payments",
                "user": "payments-api",
                "exchange": "events",
                "write": r"^payments\.created$",
                "read": "",
            }
        ],
    }

    def save(name: str, *, detect_version: bool) -> AuditCapture:
        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/api/overview":
                return httpx2.Response(200, json={"rabbitmq_version": version, "cluster_name": "broker"})
            if request.url.path == "/api/definitions":
                return httpx2.Response(200, json=definitions)
            if request.url.path == "/api/exchanges":
                return httpx2.Response(200, json=_page(request, [exchange]))
            return httpx2.Response(200, json=_page(request, []))

        path = tmp_path / f"{name}.json"
        with _client(monkeypatch, handler, detect_version=detect_version) as client:
            client.collect_audit_capture().save(path)
        assert hidden_hash not in path.read_text()
        return AuditCapture.load(path)

    batch = PermissionOperationBatch(
        "amqp091",
        "rabbit_auth_backend_internal",
        (
            PermissionOperationQuestion(
                "payments-api", "/payments", "basic.publish", "events", routing_key="payments.refunded"
            ),
        ),
    )
    before = save("before", detect_version=True)
    definitions["topic_permissions"] = []
    after = save("after", detect_version=True)
    unversioned = save("unversioned", detect_version=False)
    assert before.manifest.broker_version_source == "overview"
    assert before.manifest.broker_version == version
    assert unversioned.manifest.broker_version is None
    assert unversioned.to_auditor().definitions.product_version == "4.4.2"
    baseline = before.to_auditor()
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(baseline.topology)))
    (result,) = baseline.explain_permission_operations(batch)
    assert result.status == PermissionOperationStatus.FAIL
    assert result.broker_versions == (version,)
    assert result.resources[0].internal is False
    assert transferred.explain_permission_operations(batch) == (result,)
    assert hidden_hash.encode() not in pickle.dumps(result)
    comparison = compare_captures(before, after, cluster_id="mapped", permission_operations=batch)
    baseline_vs_after = transferred.compare(after, cluster_id="mapped", permission_operations=batch)
    assert comparison.permission_operations == baseline_vs_after.permission_operations
    (change,) = comparison.permission_operations
    assert change.after.status == PermissionOperationStatus.PASS and change.changed is True
    (unknown,) = compare_captures(
        before, unversioned, cluster_id="mapped", permission_operations=batch
    ).permission_operations
    assert unknown.after.gaps == (PermissionOperationGap.BROKER_VERSION_NOT_CAPTURED,)
    assert unknown.changed is None


@pytest.mark.parametrize("version", ["4.2.9", "4.4.2"])
def test_publication_reachability_replays_observations_and_trusted_topology(
    version: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vhost = "/orders"
    exchange = _exchange("events", vhost, "topic")
    hidden_hash = "synthetic-publication-user-hash"
    bindings = [_binding("events", "orders", "order.created", vhost=vhost)]
    definitions = {
        "rabbitmq_version": version,
        "vhosts": [_vhost(vhost)],
        "users": [{"name": "writer", "password_hash": hidden_hash, "hashing_algorithm": "sha256", "tags": []}],
        "permissions": [{"user": "writer", "vhost": vhost, "configure": "", "write": ".*", "read": ""}],
        "topic_permissions": [],
        "queues": [_queue("orders", vhost), _queue("archive", vhost)],
        "exchanges": [{key: value for key, value in exchange.items() if key != "internal"}],
        "bindings": bindings,
        "policies": [],
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        rows = [exchange] if request.url.path == "/api/exchanges" else []
        return httpx2.Response(200, json=_page(request, rows))

    before_path, after_path = tmp_path / "before.json", tmp_path / "after.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(before_path)
        bindings.append(_binding("events", "archive", "order.created", vhost=vhost))
        client.collect_audit_capture().save(after_path)
    assert hidden_hash not in before_path.read_text() and hidden_hash not in after_path.read_text()
    before, after = AuditCapture.load(before_path), AuditCapture.load(after_path)
    batch = PermissionOperationBatch(
        "amqp091",
        "rabbit_auth_backend_internal",
        (PermissionOperationQuestion("writer", vhost, "basic.publish", "events", routing_key="order.created"),),
    )
    native_before, native_after = before.to_auditor(), after.to_auditor()
    result = compare_captures(before, after, cluster_id="mapped", publication_reachability=batch)
    assert result == native_before.compare(native_after, cluster_id="mapped", publication_reachability=batch)
    (change,) = result.publication_reachability
    assert change.gained == (NodeId(vhost, "archive", NodeKind.QUEUE, "mapped"),)
    assert change.before.permission.resources[0].internal is False
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(native_after.topology)))
    assert native_after.publication_reachability(batch) == transferred.publication_reachability(batch)
    restored = native_before.compare(transferred, cluster_id="mapped", publication_reachability=batch)
    assert restored.publication_reachability == result.publication_reachability
    assert hidden_hash.encode() not in pickle.dumps(change)


def test_publication_replays_exchange_type_conflicts_and_observed_only_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vhost, key = "/orders", "order.created"
    events = _exchange("events", vhost)
    observed_relay = _exchange("relay", vhost, "direct")
    observed_topic = _exchange("amq.topic", vhost, "topic")
    bindings = [
        _binding("events", "archive", key, vhost=vhost),
        _binding("events", "relay", key, vhost=vhost, destination_type="exchange"),
        _binding("relay", "orders", "unrelated", vhost=vhost),
    ]
    definitions = {
        "rabbitmq_version": "4.2.9",
        "vhosts": [_vhost(vhost)],
        "permissions": [{"user": "writer", "vhost": vhost, "configure": "", "write": ".*", "read": ""}],
        "topic_permissions": [],
        "queues": [_queue("orders", vhost), _queue("archive", vhost)],
        "exchanges": [events, _exchange("relay", vhost, "fanout")],
        "bindings": bindings,
        "policies": [],
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/definitions":
            return httpx2.Response(200, json=definitions)
        rows = [events, observed_relay, observed_topic] if request.url.path == "/api/exchanges" else []
        return httpx2.Response(200, json=_page(request, rows))

    before_path, after_path = tmp_path / "before.json", tmp_path / "after.json"
    with _client(monkeypatch, handler) as client:
        client.collect_audit_capture().save(before_path)
        bindings.append(_binding("amq.topic", "orders", key, vhost=vhost))
        client.collect_audit_capture().save(after_path)
    before, after = AuditCapture.load(before_path), AuditCapture.load(after_path)
    batch = PermissionOperationBatch(
        "amqp091",
        "rabbit_auth_backend_internal",
        tuple(
            PermissionOperationQuestion("writer", vhost, "basic.publish", exchange, routing_key=key)
            for exchange in ("events", "amq.topic")
        ),
    )
    replay = before.to_auditor()
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(replay.topology)))
    assert transferred.publication_reachability(batch) == replay.publication_reachability(batch)
    assert NodeId(vhost, "amq.topic", NodeKind.EXCHANGE) not in transferred.topology.all_node_ids
    changes = compare_captures(before, after, cluster_id="published-capture", publication_reachability=batch)
    assert changes == replay.compare(after, cluster_id="published-capture", publication_reachability=batch)
    events_change, topic_change = changes.publication_reachability
    orders = NodeId(vhost, "orders", NodeKind.QUEUE, "published-capture")
    assert tuple(queue.name for queue in events_change.before.reachable_queues) == ("archive",)
    assert events_change.before.issues[0].resource == NodeId(vhost, "relay", NodeKind.EXCHANGE, "published-capture")
    assert events_change.before.issues[0].reason == RoutingUncertainty.CONFLICTING_EXCHANGE_TYPES
    assert events_change.before.status_for(orders) == PublicationQueueStatus.UNDETERMINED
    assert topic_change.before.status_for(orders) == PublicationQueueStatus.UNREACHABLE
    assert topic_change.gained == (orders,)


def test_interrupted_save_and_refusal_to_overwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        payload = {"vhosts": []} if request.url.path == "/api/definitions" else _page(request, [])
        return httpx2.Response(200, json=payload)

    with _client(monkeypatch, handler) as client:
        capture = client.collect_audit_capture()

    def interrupt(_fd: int) -> None:
        assert not path.exists()
        raise KeyboardInterrupt

    path = tmp_path / "capture.json"
    with monkeypatch.context() as patch:
        patch.setattr("rabbitmq_management_sdk.client.audit_capture.os.fsync", interrupt)
        with pytest.raises(KeyboardInterrupt):
            capture.save(path)
    assert list(tmp_path.iterdir()) == []
    capture.save(path)
    original = path.read_bytes()
    with pytest.raises(AuditCaptureError, match="already exists"):
        capture.save(path)
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]

    data = json.loads(original)
    data["manifest"]["schema_version"] = 2
    path.write_text(json.dumps(data))
    with pytest.raises(AuditCaptureError, match="expected a version 1 bundle"):
        AuditCapture.load(path)

    data = json.loads(original)
    data.pop("exchanges")
    path.write_text(json.dumps(data))
    with pytest.raises(AuditCaptureError, match="version 1"):
        AuditCapture.load(path)
    path.write_text(original.decode().removesuffix("}"))
    with pytest.raises(AuditCaptureError, match="version 1"):
        AuditCapture.load(path)
