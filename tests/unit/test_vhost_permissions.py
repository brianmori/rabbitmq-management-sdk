"""Verify the public offline inventory and its capture boundary."""

import pickle
from dataclasses import FrozenInstanceError, asdict, replace

import pytest

from rabbitmq_management_sdk import ClusterAuditor, TopologyAnalysisError
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import (
    CapturedPermissionId,
    ClusterTopology,
    NodeId,
    NodeKind,
    PermissionGrantConflict,
    PermissionWildcardField,
    PrincipalPermissionExposure,
    PrincipalPermissionsInventory,
    QueueNode,
    VhostLimit,
    VhostLimitStatus,
    VhostPermission,
    VhostPermissions,
    VhostPermissionsInventory,
    VhostTopicPermission,
    VirtualHostMetadata,
)

pytestmark = pytest.mark.unit


def test_vhost_permissions_inventory_survives_graph_transfer_without_user_or_parameter_payloads() -> None:
    password_hash = "SYNTHETIC_PASSWORD_HASH_MUST_NOT_BE_RETAINED"
    payload_secret = "SYNTHETIC_UNRELATED_PARAMETER_MUST_NOT_BE_RETAINED"
    grant = {"user": "payments-api", "configure": "^$", "write": r"^payments\.in$", "read": ""}
    topic = {"user": "payments-api", "exchange": "events", "write": r"^paid\.", "read": r"^refund\."}
    definitions = ClusterDefinitionsResponse.model_validate(
        {
            "rabbitmq_version": "4.3.8",
            "vhosts": [{"name": "/payments"}, {"name": "/other"}, {"name": "/empty"}],
            "permissions": [
                {**grant, "vhost": "/payments"},
                {**grant, "vhost": "/other", "write": ".*"},
                {**grant, "vhost": "/payments", "user": "admin", "configure": "("},
            ],
            "topic_permissions": [
                {**topic, "vhost": "/payments"},
                {**topic, "vhost": "/other", "exchange": ""},
                {**topic, "vhost": "/payments", "exchange": "archived"},
            ],
            "users": [
                {
                    "name": "payments-api",
                    "password_hash": password_hash,
                    "hashing_algorithm": "rabbit_password_hashing_sha256",
                    "tags": ["administrator"],
                    "limits": {"max-connections": 1},
                },
            ],
            "parameters": [
                {
                    "component": "vhost-limits",
                    "name": "limits",
                    "vhost": "/payments",
                    "value": {"max-queues": 200, "max-connections": 80, "other-key": payload_secret},
                },
                {"component": "plugin", "name": "anything", "vhost": "/unrelated", "value": [payload_secret]},
            ],
        }
    )
    auditor = ClusterAuditor(definitions)
    inventory = auditor.vhost_permissions_inventory()
    empty, other, payments = inventory.vhosts

    assert (empty.vhost, other.vhost, payments.vhost) == ("/empty", "/other", "/payments")
    assert empty.permissions == ()
    assert empty.topic_permissions == ()
    assert empty.max_queues == empty.max_connections == VhostLimit(VhostLimitStatus.UNSET)
    assert other.permissions == (VhostPermission("payments-api", "^$", ".*", ""),)
    assert other.topic_permissions == (VhostTopicPermission("payments-api", "", topic["write"], topic["read"]),)
    assert payments.permissions == (
        VhostPermission("admin", "(", grant["write"], ""),
        VhostPermission("payments-api", "^$", grant["write"], ""),
    )
    assert payments.topic_permissions == (
        VhostTopicPermission("payments-api", "archived", topic["write"], topic["read"]),
        VhostTopicPermission("payments-api", "events", topic["write"], topic["read"]),
    )
    assert payments.max_queues == VhostLimit(VhostLimitStatus.CAPPED, 200)
    assert payments.max_connections == VhostLimit(VhostLimitStatus.CAPPED, 80)
    assert not auditor.topology.nodes
    assert not auditor.topology.edges

    serialized = pickle.dumps(auditor.topology)
    restored = ClusterAuditor.from_topology(pickle.loads(serialized))
    report = restored.audit()
    assert report.vhost_permissions_inventory == restored.vhost_permissions_inventory() == inventory
    with pytest.raises(TopologyAnalysisError, match="Definitions are unavailable"):
        _ = restored.definitions
    for secret in (password_hash, payload_secret):
        assert secret.encode() not in serialized
        assert secret not in repr(auditor.topology)
        assert secret not in repr(asdict(inventory))
        assert secret not in repr(report)


@pytest.mark.parametrize("vhosts", [[], [{"name": "/payments"}]])
@pytest.mark.parametrize("section", ["permissions", "topic_permissions"])
def test_omitted_permission_sections_differ_from_explicit_empty_lists(
    vhosts: list[dict[str, str]], section: str
) -> None:
    omitted = ClusterAuditor(
        ClusterDefinitionsResponse.model_validate({"vhosts": vhosts})
    ).vhost_permissions_inventory()
    empty = ClusterAuditor(
        ClusterDefinitionsResponse.model_validate({"vhosts": vhosts, section: []})
    ).vhost_permissions_inventory()

    assert not getattr(omitted, f"{section}_captured")
    assert getattr(empty, f"{section}_captured")
    assert empty != omitted
    if vhosts:
        assert getattr(omitted.vhosts[0], section) is None
        assert getattr(empty.vhosts[0], section) == ()


def test_hand_built_graph_has_vhosts_with_unavailable_capture_evidence() -> None:
    queue = QueueNode(NodeId("/resource", "q", NodeKind.QUEUE), "classic", True)
    topology = ClusterTopology(
        frozenset(),
        frozenset({queue}),
        frozenset(),
        frozenset(),
        vhosts=frozenset({VirtualHostMetadata("/empty")}),
    )

    auditor = ClusterAuditor.from_topology(topology)
    assert auditor.vhost_permissions_inventory() == VhostPermissionsInventory(
        (VhostPermissions("/empty"), VhostPermissions("/resource"))
    )
    assert auditor.principal_permissions_inventory() == PrincipalPermissionsInventory()


def test_principal_users_section_presence_and_conflicting_tags() -> None:
    user = {"name": "app", "password_hash": "test", "hashing_algorithm": "test"}
    declared = ClusterAuditor(
        ClusterDefinitionsResponse.model_validate({"users": [{**user, "tags": []}, {**user, "tags": ["management"]}]})
    )
    principal = declared.principal_lookup("app")
    assert declared.principal_permissions_inventory().users_captured
    assert principal is not None and principal.tags is None
    row = declared.permission_exposure().by_principal["app"]
    assert row.tags is None
    assert row.captured_ordinary_grant_count is None
    assert row.captured_topic_grant_count is None

    empty = ClusterAuditor(ClusterDefinitionsResponse.model_validate({"users": []})).principal_permissions_inventory()
    assert empty == PrincipalPermissionsInventory(users_captured=True)


@pytest.mark.parametrize("users_captured", [False, True])
@pytest.mark.parametrize("permissions_captured", [False, True])
@pytest.mark.parametrize("topics_captured", [False, True])
def test_empty_permission_exposure_preserves_all_section_flags(
    users_captured: bool, permissions_captured: bool, topics_captured: bool
) -> None:
    sections: dict[str, list[object]] = {
        name: []
        for name, captured in (
            ("users", users_captured),
            ("permissions", permissions_captured),
            ("topic_permissions", topics_captured),
        )
        if captured
    }
    auditor = ClusterAuditor(ClusterDefinitionsResponse.model_validate({"vhosts": [], **sections}))
    report = auditor.permission_exposure()
    assert report == auditor.audit().permission_exposure
    assert report.principals == ()
    assert report.by_principal == {}
    assert report.users_captured is users_captured
    assert report.permissions_captured is permissions_captured
    assert report.topic_permissions_captured is topics_captured


def test_permission_exposure_grant_facts_are_independent_of_names_and_tags() -> None:
    def auditor(names: tuple[str, str], tags: tuple[tuple[str, ...], tuple[str, ...]]) -> ClusterAuditor:
        return ClusterAuditor(
            ClusterDefinitionsResponse.model_validate(
                {
                    "users": [
                        {"name": name, "tags": list(markers), "password_hash": "test", "hashing_algorithm": "test"}
                        for name, markers in zip(names, tags, strict=True)
                    ],
                    "permissions": [
                        {"user": name, "vhost": "/shared", "configure": ".*", "write": "^.*$", "read": ""}
                        for name in names
                    ],
                    "topic_permissions": [
                        {"user": name, "vhost": "/shared", "exchange": "", "write": "", "read": ".*"} for name in names
                    ],
                }
            )
        )

    def without_name_and_tags(row: PrincipalPermissionExposure) -> PrincipalPermissionExposure:
        def fields(items: tuple[PermissionWildcardField, ...]) -> tuple[PermissionWildcardField, ...]:
            return tuple(
                replace(
                    item,
                    identity=replace(item.identity, principal="matched"),
                    declaration=replace(item.declaration, principal="matched"),
                )
                for item in items
            )

        assert row.ordinary_wildcard_fields is not None and row.topic_wildcard_fields is not None
        return replace(
            row,
            principal="matched",
            tags=None,
            ordinary_wildcard_fields=fields(row.ordinary_wildcard_fields),
            topic_wildcard_fields=fields(row.topic_wildcard_fields),
        )

    names = ("application", "administrator")
    marks = (("administrator",), ())
    baseline = auditor(names, marks).permission_exposure()
    tagged, plain = [baseline.by_principal[name] for name in names]
    assert tagged.tags == ("administrator",)
    assert plain.tags == ()
    assert tagged.captured_ordinary_wildcard_count == tagged.captured_topic_wildcard_count == 1
    assert without_name_and_tags(tagged) == without_name_and_tags(plain)
    assert baseline.by_principal.get("Application") is None
    for modified in (auditor(names, (marks[1], marks[0])), auditor((names[1], names[0]), marks)):
        after = modified.permission_exposure()
        for name in names:
            assert after.by_principal[name].tags != baseline.by_principal[name].tags
            assert replace(after.by_principal[name], tags=None) == replace(baseline.by_principal[name], tags=None)
    with pytest.raises(FrozenInstanceError):
        tagged.tags = ()  # type: ignore[misc]


def test_permission_exposure_deduplicates_scope_and_keeps_conflicting_wildcards_separate() -> None:
    ordinary = {"user": "writer", "vhost": "/ordinary", "configure": "^.*$", "write": r"^orders\.in$", "read": ".*"}
    first = {**ordinary, "vhost": "/conflict", "configure": ".*", "write": "", "read": "^.*$"}
    second = {**first, "write": ".*"}
    topic = {"user": "writer", "vhost": "/topic", "exchange": "", "write": ".*", "read": ""}
    alternate_topic = {**topic, "write": "^.*$", "read": r"\.\*"}
    other_topic = {**topic, "vhost": "/another"}
    permissions = [ordinary, second, first, second]
    topics = [topic, alternate_topic, other_topic, other_topic, topic, {**topic, "user": "topic-only"}]
    common = {"global_parameters": [{"name": "internal_cluster_id", "value": "captured-cluster"}], "users": []}
    auditor = ClusterAuditor(
        ClusterDefinitionsResponse.model_validate({**common, "permissions": permissions, "topic_permissions": topics})
    )
    reordered = ClusterAuditor(
        ClusterDefinitionsResponse.model_validate(
            {**common, "permissions": permissions[::-1], "topic_permissions": topics[::-1]}
        )
    )
    report = auditor.permission_exposure()
    assert report == reordered.permission_exposure()
    assert report.cluster_id == "captured-cluster"
    assert tuple(report.by_principal) == ("topic-only", "writer")
    topic_only = report.by_principal["topic-only"]
    assert topic_only.tags is None
    assert topic_only.ordinary_vhosts == ()
    assert topic_only.topic_exchanges == (("/topic", ""),)
    assert topic_only.captured_topic_wildcard_count == 1
    writer = report.by_principal["writer"]
    assert writer.tags is None
    assert writer.ordinary_vhosts == ("/conflict", "/ordinary")
    assert writer.topic_exchanges == (("/another", ""), ("/topic", ""))
    assert writer.captured_ordinary_grant_count == writer.captured_topic_grant_count == 2
    assert writer.captured_ordinary_wildcard_count == writer.captured_topic_wildcard_count == 1

    ordinary_source = VhostPermission("writer", "^.*$", r"^orders\.in$", ".*")
    topic_source = VhostTopicPermission("writer", "", ".*", "")
    assert writer.ordinary_wildcard_fields == (
        PermissionWildcardField(
            CapturedPermissionId("captured-cluster", "/ordinary", "writer"), "read", ordinary_source
        ),
    )
    assert writer.topic_wildcard_fields == (
        PermissionWildcardField(
            CapturedPermissionId("captured-cluster", "/another", "writer", ""), "write", topic_source
        ),
    )
    left = VhostPermission("writer", ".*", "", "^.*$")
    right = VhostPermission("writer", ".*", ".*", "^.*$")
    ordinary_id = CapturedPermissionId("captured-cluster", "/conflict", "writer")
    topic_id = CapturedPermissionId("captured-cluster", "/topic", "writer", "")
    assert writer.conflicts == (
        PermissionGrantConflict(
            ordinary_id,
            (left, right),
            (
                PermissionWildcardField(ordinary_id, "configure", left),
                PermissionWildcardField(ordinary_id, "configure", right),
                PermissionWildcardField(ordinary_id, "write", right),
            ),
        ),
        PermissionGrantConflict(
            topic_id,
            (topic_source, VhostTopicPermission("writer", "", "^.*$", r"\.\*")),
            (PermissionWildcardField(topic_id, "write", topic_source),),
        ),
    )
    details = auditor.principal_lookup("writer")
    assert details is not None and details.permissions is not None and details.topic_permissions is not None
    assert len(details.permissions) == 4 and len(details.topic_permissions) == 5
    assert writer.ordinary_wildcard_fields[0].declaration is details.permissions[-1][1]
