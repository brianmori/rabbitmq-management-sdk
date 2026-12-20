"""Replay binding and declaration evidence from disposable RabbitMQ captures."""

import json
from pathlib import Path

import pytest

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.topology import (
    BindingDurabilityKind,
    EdgeKind,
    NodeKind,
    QueueDeclarationStatus,
    TopicBindingCompatibilityStatus,
)

pytestmark = pytest.mark.integration
_CAPTURES = Path(__file__).parent / "declaration-compatibility"


@pytest.mark.parametrize("target_version", ["4.3.9", "4.4.2"])
def test_429_topic_binding_replay_against_later_target(target_version: str) -> None:
    auditor = ClusterAuditor.from_files(_CAPTURES / "rmq-4.2.9-topic-bindings.json")
    assert auditor.topology.captured_broker_versions == ("4.2.9",)
    assert len([edge for edge in auditor.topology.edges if edge.kind is EdgeKind.BINDING]) == 8
    original = auditor.topic_binding_compatibility(target_version="4.2.9")
    assert len(original.bindings) == 4 and not original.incompatible_bindings and not original.indeterminate_bindings

    later = auditor.audit(topic_binding_target_version=target_version).topic_binding_compatibility
    assert auditor.topic_binding_compatibility(target_version=target_version) == later
    assert later.captured_broker_versions == ("4.2.9",) and later.limit == 2
    assert len(later.bindings) == 4 and len(later.incompatible_bindings) == 2
    assert {row.binding.target.kind for row in later.incompatible_bindings} == {NodeKind.QUEUE, NodeKind.EXCHANGE}
    assert all(row.binding.source.name == "source.topic" for row in later.bindings)
    assert {row.routing_key for row in later.incompatible_bindings} == {"a.#.b.#.#"}
    assert all(row.hash_wildcard_count == 3 for row in later.incompatible_bindings)
    assert {
        row.routing_key for row in later.bindings if row.status is TopicBindingCompatibilityStatus.WITHIN_LIMIT
    } == {"a.#.b.#"}


@pytest.mark.parametrize(("version", "shared_accepted"), [("4.2.9", True), ("4.3.8", False), ("4.4.2", False)])
def test_declaration_capture(version: str, shared_accepted: bool, tmp_path: Path) -> None:
    capture = json.loads((_CAPTURES / f"rmq-{version}.json").read_text(encoding="utf-8"))
    for section in ("definitions", "queues", "exchanges"):
        (tmp_path / f"{section}.json").write_text(json.dumps(capture[section]), encoding="utf-8")
    auditor = ClusterAuditor.from_files(
        tmp_path / "definitions.json",
        queues_path=tmp_path / "queues.json",
        exchanges_path=tmp_path / "exchanges.json",
    )

    assert auditor.definitions.rabbitmq_version == version
    observations: dict[str, str | bool] = {
        "private_declaration": "accepted",
        "private_exported": False,
        "shared_declaration": "accepted" if shared_accepted else "denied_by_transient_nonexcl_rule",
    }
    if version == "4.4.2":
        observations["private_binding_exported"] = False
    assert capture["observations"] == observations
    assert "private" not in {queue.id.name for queue in auditor.topology.queues}
    results = {(item.source.name, item.target.name): item for item in auditor.binding_durability()}
    assert len(results) == (8 if shared_accepted else 6)
    transient = results["source.transient", "target.transient"]
    assert (transient.source_durable, transient.target_durable) == (False, False)
    assert transient.classification is BindingDurabilityKind.FULLY_TRANSIENT
    mixed = results["source.transient", "work"]
    assert (mixed.source_durable, mixed.target_durable) == (False, True)
    assert mixed.classification is BindingDurabilityKind.UNCLASSIFIED

    if shared_accepted:
        semi_durable = results["source.durable", "shared"]
        assert semi_durable.classification is BindingDurabilityKind.SEMI_DURABLE
        (finding,) = auditor.queue_declaration_compatibility()
        assert finding.queue == semi_durable.target
        assert finding.exclusive is False
        assert finding.status is QueueDeclarationStatus.REJECTED_BY_DEFAULT
        (without_observations,) = ClusterAuditor.from_files(
            tmp_path / "definitions.json"
        ).queue_declaration_compatibility()
        assert without_observations.queue == finding.queue
        assert without_observations.exclusive is None
        assert without_observations.status is QueueDeclarationStatus.INDETERMINATE
    else:
        assert auditor.queue_declaration_compatibility() == ()


def test_44_does_not_drop_dangling_bindings_present_in_the_capture(tmp_path: Path) -> None:
    capture = json.loads((_CAPTURES / "rmq-4.4.2.json").read_text(encoding="utf-8"))
    path = tmp_path / "definitions.json"
    definitions = capture["definitions"]
    assert all(binding["destination"] != "private" for binding in definitions["bindings"])
    path.write_text(json.dumps(definitions), encoding="utf-8")
    assert not ClusterAuditor.from_files(path).dangling_edges()

    # An offline export can still contain a dangling binding. Model one explicitly.
    definitions["bindings"].append(
        {
            "vhost": "captured",
            "source": "source.durable",
            "destination": "missing",
            "destination_type": "queue",
            "routing_key": "route",
            "arguments": {},
        }
    )
    path.write_text(json.dumps(definitions), encoding="utf-8")
    (binding,) = ClusterAuditor.from_files(path).dangling_edges()
    assert (binding.kind, binding.source.name, binding.target.name, binding.routing_key) == (
        EdgeKind.BINDING,
        "source.durable",
        "missing",
        "route",
    )
