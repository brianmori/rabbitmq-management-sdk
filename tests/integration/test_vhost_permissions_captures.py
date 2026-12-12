"""Replay projected definitions for the vhost permission and limit inventory."""

from pathlib import Path

import pytest

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.topology import (
    ComparisonGap,
    PrincipalPermissions,
    VhostLimit,
    VhostLimitStatus,
    VhostPermission,
    VhostTopicPermission,
)

pytestmark = pytest.mark.integration
_CAPTURES = Path(__file__).parent / "vhost-permissions"


def test_vhost_permissions_and_runtime_limits_from_rabbitmq_42_capture() -> None:
    auditor = ClusterAuditor.from_files(_CAPTURES / "rmq-4.2.8.json")

    inventory = auditor.vhost_permissions_inventory()
    limited, no_cap, topic = inventory.vhosts
    assert inventory.permissions_captured
    assert inventory.topic_permissions_captured
    assert (limited.vhost, no_cap.vhost, topic.vhost) == ("/limited", "/no-cap", "/topic")
    assert limited.permissions == no_cap.permissions == (VhostPermission("application", ".*", ".*", ".*"),)
    assert limited.max_queues == limited.max_connections == VhostLimit(VhostLimitStatus.CAPPED, 3)
    assert no_cap.max_queues == no_cap.max_connections == VhostLimit(VhostLimitStatus.UNSET)
    assert limited.topic_permissions == no_cap.topic_permissions == ()
    assert topic.topic_permissions == (
        VhostTopicPermission("application", "amq.fanout", ".*", ".*"),
        VhostTopicPermission("observer", "", ".*", ".*"),
    )
    assert topic.max_queues == VhostLimit(VhostLimitStatus.UNSET)
    assert topic.max_connections == VhostLimit(VhostLimitStatus.CAPPED, 60)
    assert auditor.audit().vhost_permissions_inventory == inventory
    principals = auditor.principal_permissions_inventory()
    assert not principals.users_captured
    assert principals.permissions_captured and principals.topic_permissions_captured
    assert auditor.principal_lookup("application") == PrincipalPermissions(
        "application",
        permissions=(
            ("/limited", VhostPermission("application", ".*", ".*", ".*")),
            ("/no-cap", VhostPermission("application", ".*", ".*", ".*")),
            ("/topic", VhostPermission("application", ".*", ".*", ".*")),
        ),
        topic_permissions=(("/topic", VhostTopicPermission("application", "amq.fanout", ".*", ".*")),),
    )


def test_vhost_permissions_and_empty_limit_mirror_from_rabbitmq_43_capture() -> None:
    auditor = ClusterAuditor.from_files(_CAPTURES / "rmq-4.3.6.json")

    inventory = auditor.vhost_permissions_inventory()
    (row,) = inventory.vhosts
    assert row.vhost == "/control"
    assert row.permissions == (VhostPermission("operator", ".*", ".*", ".*"),)
    assert row.topic_permissions == ()
    assert row.max_queues == row.max_connections == VhostLimit(VhostLimitStatus.UNSET)
    assert auditor.principal_lookup("operator") == PrincipalPermissions(
        "operator", permissions=(("/control", VhostPermission("operator", ".*", ".*", ".*")),), topic_permissions=()
    )


def test_compare_vhost_limits_when_queue_declarations_were_not_projected() -> None:
    auditor = ClusterAuditor.from_files(_CAPTURES / "rmq-4.2.8.json")

    report = auditor.compare(auditor, cluster_id="rabbitmq-42-fixture").vhost_capacity

    assert report.evidence.before == report.evidence.after == (ComparisonGap.QUEUES_NOT_CAPTURED,)
    limited, no_cap, topic = report.vhosts
    assert (limited.vhost, no_cap.vhost, topic.vhost) == ("/limited", "/no-cap", "/topic")
    assert limited.before is not None and limited.before == limited.after
    assert limited.before.max_queues == VhostLimit(VhostLimitStatus.CAPPED, 3)
    assert limited.before.captured_queue_count is limited.before.queue_limit_minus_captured_count is None
    assert limited.changed_fields == ()
    assert limited.indeterminate_fields == ("captured_queue_count",)


def test_observer_exposure_preserves_the_empty_exchange_in_the_rabbitmq_42_capture() -> None:
    auditor = ClusterAuditor.from_files(_CAPTURES / "rmq-4.2.8.json")
    report = auditor.permission_exposure()
    observer = report.by_principal["observer"]

    assert report == auditor.audit().permission_exposure
    assert report.cluster_id is None
    assert not report.users_captured
    assert report.permissions_captured and report.topic_permissions_captured
    assert observer.tags is None
    assert observer.ordinary_vhosts == ("/topic",)
    assert observer.topic_exchanges == (("/topic", ""),)
    assert observer.captured_ordinary_grant_count == observer.captured_topic_grant_count == 1
    assert observer.captured_ordinary_wildcard_count == 3
    assert observer.captured_topic_wildcard_count == 2
    assert observer.conflicts == ()
    assert observer.ordinary_wildcard_fields is not None and observer.topic_wildcard_fields is not None
    assert [field.field for field in observer.ordinary_wildcard_fields] == ["configure", "write", "read"]
    assert [field.field for field in observer.topic_wildcard_fields] == ["write", "read"]
    for field in observer.ordinary_wildcard_fields:
        assert field.identity.exchange is None
        assert field.identity.kind == "ordinary"
        assert field.declaration == VhostPermission("observer", ".*", ".*", ".*")
    for field in observer.topic_wildcard_fields:
        assert field.identity.exchange == ""
        assert field.identity.kind == "topic"
        assert field.declaration == VhostTopicPermission("observer", "", ".*", ".*")
    for field in (*observer.ordinary_wildcard_fields, *observer.topic_wildcard_fields):
        assert field.identity.cluster_id is None
        assert field.identity.vhost == "/topic"
        assert field.identity.principal == "observer"
