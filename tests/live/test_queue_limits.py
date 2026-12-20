"""Check limits and retention on the pinned disposable RabbitMQ brokers."""

from __future__ import annotations

import json
import os
import subprocess
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from tests.shared.live_broker import wait_for

from rabbitmq_management_sdk import (
    AuditCapture,
    ClusterAuditor,
    QueueRequest,
    QuorumQueueRequest,
    RabbitMQClient,
    compare_captures,
)
from rabbitmq_management_sdk.topology import (
    ConfigurationStatus,
    NodeId,
    NodeKind,
    PolicyCondition,
    PolicyContract,
    PolicyId,
    PolicyKind,
    RoutingVerdict,
)

if TYPE_CHECKING:
    from tests.conftest import RabbitSettings
    from tests.shared.live_broker import ManagementAPI

pytestmark = pytest.mark.live


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
def test_typed_quorum_limits_round_trip_through_definitions(
    rabbit_config: RabbitSettings, live_vhost: str, strict: bool
) -> None:
    with RabbitMQClient(rabbit_config.client_config(virtual_host=live_vhost, strict=strict)) as client:
        client.queues.create(
            "typed-limits",
            QueueRequest(arguments=QuorumQueueRequest(max_length_bytes=8192, message_ttl=80_000, expires=600_000)),
        )
        exported = client.admin.export_definitions()

    (queue,) = (row for row in exported.queues if (row.vhost, row.name) == (live_vhost, "typed-limits"))
    arguments = queue.arguments.root
    assert arguments["x-queue-type"] == "quorum"
    assert arguments["x-max-length-bytes"] == 8192
    assert arguments["x-message-ttl"] == 80_000
    assert arguments.get("x-expires") == 600_000


def test_captured_effective_limits_and_retention(
    live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI, tmp_path: Path
) -> None:
    vhost = quote(live_vhost, safe="")
    for name, scope, regular, operator in (
        (
            "orders",
            "classic_queues",
            {"max-length": 3, "overflow": "reject-publish", "message-ttl": 60_000},
            {"max-length": 2, "max-length-bytes": 2048},
        ),
        (
            "work",
            "quorum_queues",
            {"max-length": 5, "overflow": "reject-publish-dlx", "dead-letter-exchange": "errors"},
            {"message-ttl": 50_000},
        ),
        (
            "history",
            "streams",
            {"max-age": "2h", "max-length-bytes": 4_000_000},
            {"max-length-bytes": 2_000_000},
        ),
    ):
        for endpoint, definition in (("policies", regular), ("operator-policies", operator)):
            management_api.request(
                "PUT",
                f"{endpoint}/{vhost}/{name}-{endpoint}",
                {"pattern": f"^{name}$", "apply-to": scope, "priority": 1, "definition": definition},
            )
    management_api.request("PUT", f"exchanges/{vhost}/errors", {"type": "fanout", "durable": True})
    for name, arguments in (
        (
            "orders",
            {
                "x-queue-type": "classic",
                "x-max-length": 10,
                "x-max-length-bytes": 4096,
                "x-overflow": "drop-head",
                "x-message-ttl": 90_000,
            },
        ),
        (
            "work",
            {
                "x-queue-type": "quorum",
                "x-max-length": 10,
                "x-max-length-bytes": 8192,
                "x-overflow": "reject-publish",
                "x-message-ttl": 80_000,
                "x-expires": 600_000,
            },
        ),
        ("history", {"x-queue-type": "stream", "x-max-age": "30m", "x-max-length-bytes": 1_000_000}),
    ):
        management_api.request("PUT", f"queues/{vhost}/{name}", {"durable": True, "arguments": arguments})

    wait_for(
        lambda: live_client.queues.get("history").operator_policy == "history-operator-policies",
        "stream operator policy selection",
    )
    auditor = ClusterAuditor(
        live_client.admin.export_definitions(),
        queues=live_client.queues.list_all(disable_stats=True),
        exchanges=live_client.exchanges.list_all(disable_stats=True),
    )
    results = {row.queue.name: row for row in auditor.queue_limits() if row.queue.vhost == live_vhost}
    orders = results["orders"].configuration
    assert orders.max_length.value == 2
    assert orders.max_length_bytes.value == 2048
    assert orders.overflow.value == "drop-head"
    assert orders.message_ttl_ms.value == 60_000
    assert orders.queue_expiry_ms.status == ConfigurationStatus.UNSET
    for payload in ("one", "two", "three"):
        assert management_api.publish(live_vhost, "amq.default", "orders", payload)
    assert [message["payload"] for message in management_api.messages(live_vhost, "orders")] == ["two", "three"]

    work = results["work"]
    assert work.configuration.max_length.value == 5
    assert work.configuration.max_length_bytes.value == 8192
    assert work.configuration.message_ttl_ms.value == 50_000
    assert work.configuration.queue_expiry_ms.value == 600_000
    quorum = next(item.configuration for item in auditor.quorum_delivery_configuration() if item.queue == work.queue)
    assert work.configuration.overflow is quorum.overflow
    assert quorum.overflow.value == "drop-head"
    assert quorum.delivery_limit.value == 20
    assert work.dead_letter_coverage.dead_letter_exchange is not None
    assert work.dead_letter_coverage.dead_letter_exchange.name == "errors"

    history = results["history"].configuration
    assert history.stream_max_age_ms.value == 7_200_000
    assert history.stream_max_length_bytes.value == 2_000_000
    assert history.overflow.status == ConfigurationStatus.NOT_APPLICABLE
    _check_broker_configuration(live_vhost)
    _capture_limits(management_api, live_vhost)

    path = tmp_path / "queue-limits.json"
    live_client.collect_audit_capture().save(path)
    replay = AuditCapture.load(path).to_auditor()
    cluster_id = replay.cluster_id
    contracts = (
        PolicyContract(
            "order byte cap",
            results["orders"].queue,
            (
                PolicyCondition.selects_policy(
                    PolicyId(live_vhost, "orders-operator-policies", PolicyKind.OPERATOR, cluster_id)
                ),
                PolicyCondition.byte_limit_at_most(2_048),
            ),
        ),
        PolicyContract(
            "work parking",
            results["work"].queue,
            (PolicyCondition.dead_letter_exchange_is(NodeId(live_vhost, "errors", NodeKind.EXCHANGE, cluster_id)),),
        ),
        PolicyContract(
            "stream byte retention", results["history"].queue, (PolicyCondition.byte_limit_at_most(2_000_000),)
        ),
    )
    assert [row.verdict for row in replay.evaluate_policy_contracts(contracts)] == [RoutingVerdict.SATISFIED] * 3


def test_effective_policy_changes_survive_two_capture_replays(
    live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI, tmp_path: Path
) -> None:
    vhost = quote(live_vhost, safe="")
    for exchange in ("parking-before", "parking-after"):
        management_api.request("PUT", f"exchanges/{vhost}/{exchange}", {"type": "fanout", "durable": True})
    management_api.request("PUT", f"queues/{vhost}/orders", {"durable": True, "arguments": {"x-queue-type": "classic"}})
    management_api.request(
        "PUT",
        f"operator-policies/{vhost}/cap",
        {"pattern": "^orders$", "apply-to": "queues", "priority": 1, "definition": {"max-length": 5}},
    )

    def observed_ttl_matches(expected_ttl: int) -> bool:
        queue = live_client.queues.get("orders")
        effective = queue.effective_policy_definition
        return (
            queue.policy == "retention"
            and queue.operator_policy == "cap"
            and effective is not None
            and effective.root.get("message-ttl") == expected_ttl
        )

    captures = []
    for ttl, length, exchange in ((3_600_000, 10, "parking-before"), (60_000, 20, "parking-after")):
        management_api.request(
            "PUT",
            f"policies/{vhost}/retention",
            {
                "pattern": "^orders$",
                "apply-to": "queues",
                "priority": 1,
                "definition": {"message-ttl": ttl, "max-length": length, "dead-letter-exchange": exchange},
            },
        )
        wait_for(partial(observed_ttl_matches, ttl), f"effective message TTL {ttl}")
        path = tmp_path / f"{exchange}.json"
        live_client.collect_audit_capture().save(path)
        captures.append(AuditCapture.load(path))

    before, after = captures
    cluster_id = before.manifest.cluster_id or after.manifest.cluster_id or f"disposable-{live_vhost}"
    comparison = compare_captures(
        before, after, cluster_id=cluster_id, before_vhosts=[live_vhost], after_vhosts=[live_vhost]
    )
    assert comparison.policy_selections.changed == ()
    effective = comparison.effective_queue_settings
    assert not effective.indeterminate
    assert [(row.queue.name, row.setting, row.before.value, row.after.value) for row in effective.changed] == [
        ("orders", "dead_letter_exchange", "parking-before", "parking-after"),
        ("orders", "message_ttl_ms", 3_600_000, 60_000),
    ]


def _check_broker_configuration(vhost: str) -> None:
    container = os.getenv("RABBIT_TEST_CONTAINER")
    if container is None:
        return
    expression = (
        f"Vhost = iolist_to_binary({json.dumps(vhost)}), "
        '{ok, Stream} = rabbit_amqqueue:lookup(rabbit_misc:r(Vhost, queue, <<"history">>)), '
        "Conf = rabbit_stream_queue:update_stream_conf(Stream, #{}), "
        "[{max_age,7200000},{max_bytes,2000000}] = lists:sort(maps:get(retention, Conf)), "
        '{ok, Quorum} = rabbit_amqqueue:lookup(rabbit_misc:r(Vhost, queue, <<"work">>)), '
        "{ok, {_, Overview}, _} = ra:local_query(amqqueue:get_pid(Quorum), fun rabbit_fifo:overview/1), "
        "#{max_length := 5, max_bytes := 8192, msg_ttl := 50000, expires := 600000, "
        "overflow_strategy := drop_head, dead_lettering_enabled := true, delivery_limit := 20} = "
        "maps:get(config, Overview), "
        "true."
    )
    completed = subprocess.run(
        ["docker", "exec", container, "rabbitmqctl", "-q", "eval", expression],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0 and completed.stdout.strip().splitlines()[-1:] == ["true"], completed.stderr


def _capture_limits(api: ManagementAPI, vhost: str) -> None:
    output = os.getenv("RABBIT_QUEUE_LIMITS_EVIDENCE_DIR")
    if output is None:
        return
    definitions = api.request("GET", "definitions")
    queues = api.request("GET", "queues?disable_stats=true")
    exchanges = api.request("GET", "exchanges")
    assert isinstance(definitions, dict) and isinstance(queues, list) and isinstance(exchanges, list)
    projection = {
        key: [{**item, "vhost": "captured"} for item in definitions[key] if item.get("vhost") == vhost]
        for key in ("queues", "policies", "parameters", "exchanges", "bindings")
    }
    queue_keys = {
        "name",
        "vhost",
        "durable",
        "auto_delete",
        "exclusive",
        "type",
        "node",
        "state",
        "arguments",
        "policy",
        "operator_policy",
        "effective_policy_definition",
    }
    exchange_keys = {"name", "vhost", "type", "durable", "auto_delete", "internal", "arguments", "policy"}
    version = definitions["rabbitmq_version"]
    data = {
        "definitions": {**projection, "rabbitmq_version": version},
        "queues": [
            {**{k: row[k] for k in sorted(queue_keys & row.keys())}, "vhost": "captured", "node": "rabbit@captured"}
            for row in queues
            if row["vhost"] == vhost
        ],
        "exchanges": [
            {**{k: row[k] for k in sorted(exchange_keys & row.keys())}, "vhost": "captured"}
            for row in exchanges
            if row["vhost"] == vhost
        ],
    }
    path = Path(output)
    path.mkdir(parents=True, exist_ok=True)
    (path / f"rmq-{version}.json").write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
