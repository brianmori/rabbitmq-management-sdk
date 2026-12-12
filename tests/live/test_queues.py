from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from tests.shared.live_broker import wait_for

from rabbitmq_management_sdk import (
    Amqp091ShovelDestination,
    Amqp091ShovelSource,
    BadRequestError,
    BindingRequest,
    ExchangeRequest,
    NotFoundError,
    QueueDeleteOptions,
    RabbitMQClient,
    ShovelRequest,
    UnsupportedBrokerFeatureError,
    VhostRequest,
)
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_request import (
    ClassicQueueRequest,
    QueueRequest,
    QuorumQueueRequest,
    StreamQueueRequest,
)
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import ClassicQueueResponse, QuorumQueueResponse

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Literal

    from tests.conftest import RabbitSettings
    from tests.shared.live_broker import ManagementAPI

    from rabbitmq_management_sdk import QueueResponse


@pytest.mark.live
@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize("default_queue_type", ["classic", "quorum"])
@pytest.mark.parametrize(
    "arguments",
    [ClassicQueueRequest(), QuorumQueueRequest(), StreamQueueRequest()],
    ids=["classic", "quorum", "stream"],
)
def test_queue_type_survives_vhost_defaults(
    rabbitmq_client_compatibility: RabbitMQClient,
    rabbit_config: RabbitSettings,
    vhost_factory: Callable[[VhostRequest | None], str],
    strict: bool,
    default_queue_type: Literal["classic", "quorum"],
    arguments: ClassicQueueRequest | QuorumQueueRequest | StreamQueueRequest,
) -> None:
    vhost = vhost_factory(VhostRequest(default_queue_type=default_queue_type))
    admin = rabbitmq_client_compatibility.admin
    with RabbitMQClient(rabbit_config.client_config(virtual_host=vhost, strict=strict)) as client:
        queue_name = "typed-queue"
        client.queues.create(queue_name, QueueRequest(arguments=arguments))
        queue = client.queues.get(queue_name)

        assert queue.type == arguments.queue_type
        assert queue.arguments.queue_type == arguments.queue_type
        assert queue.state == "running"
        assert admin.get_vhost(vhost).default_queue_type == default_queue_type


@pytest.mark.live
def test_quorum_consumer_timeout_round_trips_on_both_broker_versions(live_client: RabbitMQClient) -> None:
    timeout = 120_000
    live_client.queues.create("with-timeout", QueueRequest(arguments=QuorumQueueRequest(consumer_timeout=timeout)))

    arguments = live_client.queues.get("with-timeout").arguments
    assert isinstance(arguments, QuorumQueueResponse)
    assert arguments.consumer_timeout == timeout


@pytest.mark.live
@pytest.mark.parametrize(
    "arguments",
    [ClassicQueueRequest(consumer_timeout=120_000), StreamQueueRequest(consumer_timeout=120_000)],
    ids=["classic", "stream"],
)
def test_legacy_queue_timeout_is_applied_only_on_42(
    live_client: RabbitMQClient, arguments: ClassicQueueRequest | StreamQueueRequest
) -> None:
    request = QueueRequest(arguments=arguments)
    if live_client.version.minor >= 3:
        with pytest.raises(UnsupportedBrokerFeatureError, match="x-consumer-timeout") as raised:
            live_client.queues.create("legacy-timeout", request)
        assert raised.value.removed_in == "4.3.0"
        return

    live_client.queues.create("legacy-timeout", request)
    observed = live_client.queues.get("legacy-timeout").arguments
    assert observed.queue_type == arguments.queue_type
    assert observed.consumer_timeout == 120_000


@pytest.mark.live
def test_user_queue_listing_spans_vhosts(
    live_client: RabbitMQClient,
    live_vhost: str,
    rabbit_config: RabbitSettings,
    vhost_factory: Callable[[VhostRequest | None], str],
) -> None:
    queues = live_client.queues
    if live_client.version.minor < 3:
        with pytest.raises(UnsupportedBrokerFeatureError, match=r"4\.3\.0"):
            queues.list_by_user(rabbit_config.username)
        return

    other_vhost = vhost_factory(None)
    name = "declaring-user-round-trip"
    request = QueueRequest(arguments=ClassicQueueRequest())
    queues.create(name, request)
    with RabbitMQClient(rabbit_config.client_config(virtual_host=other_vhost)) as other:
        other.queues.create(name, request)

    rows = queues.list_by_user(
        rabbit_config.username, name=f"^{name}$", use_regex=True, page_size=1, disable_stats=True
    )
    assert [(row.vhost, row.name) for row in rows] == [(vhost, name) for vhost in sorted((live_vhost, other_vhost))]


@pytest.mark.live
def test_quorum_runtime_metrics_read_back_on_43(
    live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI
) -> None:
    if live_client.version.minor < 3:
        pytest.skip("quorum priority and delayed-message metrics require RabbitMQ 4.3")

    name = "runtime-metrics"
    vhost = quote(live_vhost, safe="")
    queues = live_client.queues
    queues.create(
        name,
        QueueRequest.model_validate(
            {"arguments": {"x-queue-type": "quorum", "x-delayed-retry-type": "all", "x-delayed-retry-min": 120_000}}
        ),
    )
    for priority in (5, 31):
        published = management_api.request(
            "POST",
            f"exchanges/{vhost}/amq.default/publish",
            {
                "routing_key": name,
                "properties": {"priority": priority},
                "payload": "probe",
                "payload_encoding": "string",
            },
        )
        assert published == {"routed": True}
    returned = management_api.request(
        "POST", f"queues/{vhost}/{name}/get", {"count": 1, "ackmode": "reject_requeue_true", "encoding": "auto"}
    )
    assert isinstance(returned, list) and len(returned) == 1

    def captured_metrics() -> QueueResponse | None:
        queue = queues.get(name)
        return queue if queue.messages_delayed == 1 and queue.messages_by_priority == {5: 1} else None

    result = wait_for(captured_metrics, "quorum runtime metrics")
    assert result is not None
    assert result.messages_active_priorities == 1
    assert result.delayed_retry == "all (min: 120000ms, max: 120000ms)"
    assert result.next_delayed_at is not None
    assert result.last_delayed_at == result.next_delayed_at
    without_stats = queues.get(name, disable_stats=True)
    assert without_stats.messages_by_priority is None
    assert without_stats.messages_delayed is None


@pytest.mark.live
def test_conditional_queue_delete_preserves_messages_until_queue_is_empty(
    live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI
) -> None:
    queue_name = "orders/eu?#%"
    queues = live_client.queues
    queues.create(queue_name, QueueRequest(arguments=ClassicQueueRequest()))
    assert management_api.publish(live_vhost, "amq.default", queue_name, "keep-me")

    options = QueueDeleteOptions(if_empty=True, if_unused=True)
    with pytest.raises(BadRequestError, match="not empty"):
        queues.delete(queue_name, options=options)

    management_api.delivered(live_vhost, queue_name, "keep-me")
    queues.delete(queue_name, options=options)
    with pytest.raises(NotFoundError):
        queues.get(queue_name)


@pytest.mark.live
def test_if_unused_queue_delete_refuses_active_consumer(
    live_client: RabbitMQClient, live_vhost: str, rabbit_config: RabbitSettings
) -> None:
    queues = live_client.queues
    for name in ("source", "destination"):
        queues.create(name, QueueRequest(arguments=ClassicQueueRequest()))

    userinfo = f"{quote(rabbit_config.username, safe='')}:{quote(rabbit_config.password, safe='')}"
    uri = f"amqp://{userinfo}@/{live_vhost}"
    live_client.shovels.create(
        "consumer",
        ShovelRequest(
            src_uri=uri,
            dest_uri=uri,
            src_arguments=Amqp091ShovelSource(src_queue="source", src_predeclared=True),
            dest_arguments=Amqp091ShovelDestination(dest_queue="destination", dest_predeclared=True),
        ),
    )
    wait_for(lambda: queues.get("source").consumers == 1, "source queue consumer")

    options = QueueDeleteOptions(if_unused=True)
    with pytest.raises(BadRequestError, match="in use"):
        queues.delete("source", options=options)

    live_client.shovels.delete("consumer")
    wait_for(lambda: queues.get("source").consumers == 0, "source queue consumer to leave")
    queues.delete("source", options=options)
    with pytest.raises(NotFoundError):
        queues.get("source")


@pytest.mark.live
@pytest.mark.parametrize("queue_type", ["classic", "quorum"])
def test_sdk_dead_letter_resources_route_rejected_message(
    live_client: RabbitMQClient,
    live_vhost: str,
    management_api: ManagementAPI,
    queue_type: str,
) -> None:
    client = live_client
    client.exchanges.create("dead-letter", ExchangeRequest(type="direct"))
    client.queues.create("parking", QueueRequest(arguments=ClassicQueueRequest()))
    arguments = (ClassicQueueRequest if queue_type == "classic" else QuorumQueueRequest)(
        dead_letter_exchange="dead-letter",
        dead_letter_routing_key="poison",
    )
    client.queues.create("work", QueueRequest(arguments=arguments))
    binding = client.bindings.create_exchange_to_queue("dead-letter", "parking", BindingRequest(routing_key="poison"))
    queue = client.queues.get("work")
    assert queue.type == queue_type
    assert isinstance(queue.arguments, (ClassicQueueResponse, QuorumQueueResponse))
    assert queue.arguments.dead_letter_exchange == "dead-letter"
    assert queue.arguments.dead_letter_routing_key == "poison"
    assert client.bindings.list_exchange_to_queue("dead-letter", "parking") == [binding]
    assert management_api.publish(live_vhost, "amq.default", "work", "dead-letter-manager-proof")
    wait_for(
        lambda: management_api.messages(live_vhost, "work", ackmode="reject_requeue_false"), "work queue rejection"
    )
    parked = management_api.delivered(live_vhost, "parking", "dead-letter-manager-proof")
    death = parked["properties"]["headers"]["x-death"][0]
    assert (death["queue"], death["reason"]) == ("work", "rejected")
    client.bindings.delete_exchange_to_queue("dead-letter", "parking", binding.properties_key)
    assert client.bindings.list_exchange_to_queue("dead-letter", "parking") == []
    for name in ("work", "parking"):
        client.queues.delete(name)
        with pytest.raises(NotFoundError):
            client.queues.get(name)
    client.exchanges.delete("dead-letter")
    with pytest.raises(NotFoundError):
        client.exchanges.get("dead-letter")
