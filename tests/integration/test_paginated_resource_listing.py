"""Integration tests for paginated queue and exchange listing."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import httpx2
import pytest

from rabbitmq_management_sdk import ClusterAuditor, MalformedResponseError
from rabbitmq_management_sdk.client.policy_selection import build_user_policy_selections
from rabbitmq_management_sdk.exceptions import TopologyValidationError
from rabbitmq_management_sdk.http_adapter.httpx2 import Httpx2Adapter
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
from rabbitmq_management_sdk.resources.v4.exchanges.services import ExchangeManager
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse, QuorumQueueResponse
from rabbitmq_management_sdk.resources.v4.queues.services import QueueManager
from rabbitmq_management_sdk.topology.models import EdgeKind, NodeId, NodeKind

_FIXTURE_DIRECTORY = Path(__file__).parent / "topology_profiles/replay/4.2.9"
_SCOPED_VHOST = "team/eu"
_LISTINGS = [
    pytest.param(QueueManager, "list_all", b"/api/queues", id="all-queues"),
    pytest.param(ExchangeManager, "list_all", b"/api/exchanges", id="all-exchanges"),
    pytest.param(QueueManager, "list_by_vhost", b"/api/queues/team%2Feu", id="vhost-queues"),
    pytest.param(ExchangeManager, "list_by_vhost", b"/api/exchanges/team%2Feu", id="vhost-exchanges"),
    pytest.param(QueueManager, "list_streams", b"/api/queues/team%2Feu", id="vhost-streams"),
]


def _assert_captured_full_export_audit(auditor: ClusterAuditor) -> None:
    """Assert the stable topology facts captured from the RabbitMQ 4.2 lab."""
    report = auditor.audit()
    topology = auditor.topology

    assert auditor.cluster_id is None
    assert auditor.cluster_name == "my-lab-rabbit"
    assert auditor.cluster_label == "my-lab-rabbit"
    assert len(auditor.definitions.exchanges) == 19
    assert len(auditor.definitions.queues) == 13

    assert len(topology.exchanges) == 19
    assert len(topology.queues) == 13
    assert len(topology.shovels) == 4
    assert len(topology.edges) == 18
    assert Counter(edge.kind for edge in topology.edges) == {
        EdgeKind.BINDING: 5,
        EdgeKind.DEAD_LETTER: 3,
        EdgeKind.ALTERNATE_EXCHANGE: 2,
        EdgeKind.SHOVEL: 8,
    }

    (cycle,) = report.structural_cycles.cycles
    assert report.structural_cycles.truncated is False
    assert report.message_loop_candidates.cycles == (cycle,)
    assert report.message_loop_candidates.truncated is False
    assert [(node.kind, node.vhost, node.name) for node in cycle.nodes] == [
        (NodeKind.QUEUE, "src", "fan.q"),
        (NodeKind.EXCHANGE, "src", "my-fan.dlx"),
    ]
    assert [edge.kind for edge in cycle.edges] == [EdgeKind.DEAD_LETTER, EdgeKind.BINDING]

    orders_dlx = next(
        edge
        for edge in topology.edges
        if edge.kind == EdgeKind.DEAD_LETTER and edge.source.vhost == "policy" and edge.source.name == "orders.q"
    )
    events_ae = next(
        edge
        for edge in topology.edges
        if edge.kind == EdgeKind.ALTERNATE_EXCHANGE and edge.source.vhost == "policy" and edge.source.name == "events"
    )
    assert orders_dlx.target.name == "dlx.b"
    assert events_ae.target.name == "ae.b"

    assert len(report.black_hole_exchanges) == 13
    assert report.unreachable_internal_exchanges == ()
    internal = NodeId("src", "int-transient-auto-del", NodeKind.EXCHANGE, auditor.cluster_id)
    assert (internal, "direct", True) in topology.observed_exchange_attributes
    assert internal not in topology.all_node_ids
    assert len(report.queues_without_declared_ingress) == 8
    assert [shovel.id.name for shovel in report.cross_vhost_shovels] == [
        "test-shovel",
        "test-shovel-local",
        "test-shovel-local-multiple",
        "test-shovel-10",
    ]
    assert report.shovels_with_unconfirmed_endpoints == ()
    assert report.shovels_with_unresolved_vhost == ()
    assert report.dangling_edges == ()
    (competition,) = report.competing_shovel_consumers
    assert competition.queue == NodeId(cluster_id=auditor.cluster_id, vhost="src", name="src.q", kind=NodeKind.QUEUE)
    assert [shovel.id.name for shovel in competition.shovels] == [
        "test-shovel",
        "test-shovel-local",
        "test-shovel-local-multiple",
    ]


def _queue(name: str) -> dict[str, object]:
    return {
        "arguments": {"x-queue-type": "classic"},
        "auto_delete": False,
        "durable": True,
        "exclusive": False,
        "name": name,
        "node": "rabbit@node",
        "state": "running",
        "type": "classic",
        "vhost": "/",
    }


def _exchange(name: str) -> dict[str, object]:
    return {
        "arguments": {},
        "auto_delete": False,
        "durable": True,
        "internal": False,
        "name": name,
        "type": "direct",
        "vhost": "/",
    }


def _page(
    items: list[dict[str, object]], *, page: int, page_count: int, page_size: int, total: int = 2, filtered: int = 2
) -> dict[str, object]:
    return {
        "filtered_count": filtered,
        "item_count": len(items),
        "items": items,
        "page": page,
        "page_count": page_count,
        "page_size": page_size,
        "total_count": total,
    }


def _whole_listing(
    manager: QueueManager | ExchangeManager, operation: str, *, name: str | None = None
) -> list[QueueResponse] | list[ExchangeResponse]:
    if operation == "list_streams":
        assert isinstance(manager, QueueManager)
        return manager.list_streams(page_size=1, disable_stats=True)
    listing = manager.list_all if operation == "list_all" else manager.list_by_vhost
    return listing(page_size=1, name=name, use_regex=True, disable_stats=True)


@pytest.mark.integration
@pytest.mark.parametrize(("manager_type", "operation", "path"), _LISTINGS)
@pytest.mark.parametrize(
    ("patch", "repeat_item", "diagnostic"),
    [
        pytest.param({"page": 1}, True, "page number", id="repeated-page"),
        pytest.param({}, True, "Duplicate resource identities", id="duplicate-on-correct-page"),
        pytest.param({"page": 3}, False, "page number", id="skipped-page"),
        pytest.param({"items": []}, False, "item count", id="truncated-items"),
        pytest.param({"items": [], "item_count": 0}, False, "item count", id="truncated-listing"),
        pytest.param({"total_count": 3}, False, "pagination metadata", id="changed-total"),
        pytest.param({"filtered_count": 1}, False, "pagination metadata", id="changed-filtered"),
        pytest.param({"page_count": 1}, False, "pagination metadata", id="changed-page-count"),
        pytest.param({"page_size": 2}, False, "pagination metadata", id="changed-page-size"),
    ],
)
def test_whole_listing_rejects_inconsistent_second_page(
    manager_type: type[QueueManager] | type[ExchangeManager],
    operation: str,
    path: bytes,
    patch: dict[str, object],
    repeat_item: bool,
    diagnostic: str,
) -> None:
    make_item = _queue if manager_type is QueueManager else _exchange
    first = {**make_item("first"), "vhost": _SCOPED_VHOST}
    second = first if repeat_item else {**make_item("synthetic-second-name"), "vhost": _SCOPED_VHOST}
    requests: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        page = request.url.params["page"]
        requests.append(page)
        assert request.url.raw_path.partition(b"?")[0] == path
        if page == "1":
            return httpx2.Response(200, json=_page([first], page=1, page_count=2, page_size=1))
        return httpx2.Response(200, json=_page([second], page=2, page_count=2, page_size=1) | patch)

    with (
        Httpx2Adapter("localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter,
        pytest.raises(MalformedResponseError, match=diagnostic) as error,
    ):
        _whole_listing(manager_type(adapter, "team%2Feu", False), operation)

    assert requests == ["1", "2"]
    assert f"{path.decode()} page 2" in str(error.value)
    assert "synthetic-second-name" not in str(error.value)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("patch", "diagnostic"),
    [
        pytest.param({"page": 2}, "page number", id="wrong-first-page-number"),
        pytest.param({"page_count": 1}, "pagination metadata", id="too-few-pages"),
        pytest.param({"total_count": 1}, "pagination metadata", id="filtered-exceeds-total"),
    ],
)
def test_whole_listing_validates_first_page_before_requesting_more(patch: dict[str, object], diagnostic: str) -> None:
    requests: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request.url.params["page"])
        return httpx2.Response(200, json=_page([_queue("first")], page=1, page_count=2, page_size=1) | patch)

    with (
        Httpx2Adapter("localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter,
        pytest.raises(MalformedResponseError, match=diagnostic) as error,
    ):
        QueueManager(adapter, "%2F", False).list_all(page_size=1)

    assert requests == ["1"]
    assert "/api/queues page 1" in str(error.value)


@pytest.mark.integration
@pytest.mark.parametrize(("manager_type", "operation", "path"), _LISTINGS)
@pytest.mark.parametrize("empty", [False, True], ids=["filtered", "empty"])
def test_whole_listing_preserves_filtered_counts_and_order(
    manager_type: type[QueueManager] | type[ExchangeManager], operation: str, path: bytes, empty: bool
) -> None:
    make_item = _queue if manager_type is QueueManager else _exchange
    first_name = "orders/eu?#% café"
    second_name = first_name if operation == "list_all" else "orders/b"
    second_vhost = "other" if operation == "list_all" else _SCOPED_VHOST
    expected = [(_SCOPED_VHOST, first_name), (second_vhost, second_name)]
    name_filter = None if operation == "list_streams" else r"^orders/(eu\?#% café|b)$"
    requests: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        number = request.url.params["page"]
        requests.append(number)
        assert request.method == "GET"
        assert request.url.raw_path.partition(b"?")[0] == path
        params = {"page": number, "page_size": "1", "disable_stats": "true"}
        if name_filter is not None:
            params |= {"name": name_filter, "use_regex": "true"}
        assert dict(request.url.params) == params
        if empty:
            return httpx2.Response(200, json=_page([], page=1, page_count=0, page_size=1, total=5, filtered=0))
        vhost, name = expected[int(number) - 1]
        row = make_item(name) | {"vhost": vhost}
        if operation == "list_streams":
            row |= {"type": "stream", "arguments": {"x-queue-type": "stream"}}
        return httpx2.Response(200, json=_page([row], page=int(number), page_count=2, page_size=1, total=5))

    with Httpx2Adapter("localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        rows = _whole_listing(manager_type(adapter, "team%2Feu", False), operation, name=name_filter)

    assert [(row.vhost, row.name) for row in rows] == ([] if empty else expected)
    assert requests == (["1"] if empty else ["1", "2"])


@pytest.mark.integration
def test_queue_list_page_sends_pagination_filter_and_disable_stats() -> None:
    seen: list[httpx2.QueryParams] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.params)
        return httpx2.Response(200, json=_page([_queue("orders.q")], page=2, page_count=2, page_size=50))

    manager = QueueManager(
        http_client=Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)),
        vhost="%2F",
        strict=False,
    )

    result = manager.list_page(
        page=2,
        page_size=50,
        name="^orders",
        use_regex=True,
        disable_stats=True,
    )

    assert result.page == 2
    assert result.page_count == 2
    assert [queue.name for queue in result.items] == ["orders.q"]
    assert dict(seen[0]) == {
        "disable_stats": "true",
        "name": "^orders",
        "page": "2",
        "page_size": "50",
        "use_regex": "true",
    }


@pytest.mark.integration
def test_exchange_list_all_fetches_every_page() -> None:
    seen_pages: list[str | None] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        page = request.url.params.get("page")
        seen_pages.append(page)
        if page == "1":
            return httpx2.Response(200, json=_page([_exchange("first")], page=1, page_count=2, page_size=1))
        return httpx2.Response(200, json=_page([_exchange("second")], page=2, page_count=2, page_size=1))

    manager = ExchangeManager(
        http_client=Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)),
        vhost="%2F",
        strict=False,
    )

    exchanges = manager.list_all(page_size=1, disable_stats=True)

    assert [exchange.name for exchange in exchanges] == ["first", "second"]
    assert seen_pages == ["1", "2"]


@pytest.mark.integration
def test_get_with_disable_stats_sends_the_flag() -> None:
    seen: list[httpx2.QueryParams] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.params)
        return httpx2.Response(200, json=_exchange("events"))

    manager = ExchangeManager(
        http_client=Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)),
        vhost="policy",
        strict=False,
    )

    assert manager.get("events", disable_stats=True).name == "events"
    assert dict(seen[0]) == {"disable_stats": "true"}


@pytest.mark.integration
def test_no_stats_list_fixtures_accept_missing_policy() -> None:
    queues = json.loads((_FIXTURE_DIRECTORY / "queues-get-all-no-stats.json").read_text())
    exchanges = json.loads((_FIXTURE_DIRECTORY / "exchanges-get-all-no-stats.json").read_text())

    parsed_queues = [QueueResponse.model_validate(queue) for queue in queues]
    parsed_exchanges = [ExchangeResponse.model_validate(exchange) for exchange in exchanges]

    assert len(parsed_queues) == 13
    assert len(parsed_exchanges) == 76
    quorum_queue = next(queue for queue in parsed_queues if queue.name == "fan.q")
    assert isinstance(quorum_queue.arguments, QuorumQueueResponse)
    assert quorum_queue.arguments.initial_cluster_size == 54
    assert next(queue for queue in parsed_queues if queue.name == "orders.q").policy == "tie-dlx-b"
    assert next(exchange for exchange in parsed_exchanges if exchange.name == "events").policy == "tie-ae-b"
    assert next(exchange for exchange in parsed_exchanges if exchange.name == "ae.a").policy is None


@pytest.mark.integration
def test_policy_selections_normalize_response_models() -> None:
    queues = [
        QueueResponse.model_validate(
            {
                **_queue("orders.q"),
                "policy": "tie-dlx-b",
            }
        )
    ]
    exchanges = [ExchangeResponse.model_validate({**_exchange("events"), "policy": "tie-ae-b"})]

    selections = build_user_policy_selections(
        queues=queues,
        exchanges=exchanges,
        cluster_id="cluster-a",
    )

    queue_id = NodeId(cluster_id="cluster-a", vhost="/", name="orders.q", kind=NodeKind.QUEUE)
    exchange_id = NodeId(cluster_id="cluster-a", vhost="/", name="events", kind=NodeKind.EXCHANGE)

    assert selections[queue_id] == "tie-dlx-b"
    assert selections[exchange_id] == "tie-ae-b"
    with pytest.raises(TypeError):
        selections[queue_id] = "replacement"  # type: ignore[index]


@pytest.mark.integration
def test_policy_selections_reject_duplicate_resource_observations() -> None:
    queue = QueueResponse.model_validate({**_queue("orders.q"), "policy": "orders-policy"})

    with pytest.raises(TopologyValidationError, match="Duplicate user policy selections"):
        build_user_policy_selections(
            queues=[queue, queue],
            exchanges=[],
            cluster_id="cluster-a",
        )


@pytest.mark.integration
def test_policy_selections_normalize_empty_policy_names_for_route_resolution() -> None:
    queue = QueueResponse.model_validate({**_queue("orders.q"), "policy": ""})
    selections = build_user_policy_selections(queues=[queue], exchanges=[], cluster_id="cluster-a")
    assert selections == {NodeId("/", "orders.q", NodeKind.QUEUE, "cluster-a"): None}


@pytest.mark.integration
def test_captured_resource_snapshot_resolves_policy_ties_in_definitions_export() -> None:
    definitions = ClusterDefinitionsResponse.model_validate_json(
        (_FIXTURE_DIRECTORY / "full-export-definitions.json").read_text()
    )
    queues = [
        QueueResponse.model_validate(queue)
        for queue in json.loads((_FIXTURE_DIRECTORY / "queues-get-all-no-stats.json").read_text())
    ]
    exchanges = [
        ExchangeResponse.model_validate(exchange)
        for exchange in json.loads((_FIXTURE_DIRECTORY / "exchanges-get-all-no-stats.json").read_text())
    ]

    auditor = ClusterAuditor(
        definitions,
        queues=queues,
        exchanges=exchanges,
        in_cluster_amqp_hosts={"localhost"},
    )

    _assert_captured_full_export_audit(auditor)


@pytest.mark.integration
def test_from_files_uses_the_same_normalized_resource_inputs() -> None:
    auditor = ClusterAuditor.from_files(
        _FIXTURE_DIRECTORY / "full-export-definitions.json",
        queues_path=_FIXTURE_DIRECTORY / "queues-get-all-no-stats.json",
        exchanges_path=_FIXTURE_DIRECTORY / "exchanges-get-all-no-stats.json",
        in_cluster_amqp_hosts={"localhost"},
    )

    _assert_captured_full_export_audit(auditor)
