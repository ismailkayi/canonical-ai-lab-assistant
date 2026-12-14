import pytest

from lab_ai_assistant.planning import (
    ApprovalManager,
    CapacitySnapshot,
    EnvironmentSnapshot,
    ExecutionPlan,
    PlanValidator,
    TopologySpec,
    classify_confirmation,
    classify_pending_plan_input,
)


def deployment_plan(cpu_available: int = 16) -> ExecutionPlan:
    return ExecutionPlan(
        action="deploy_microcloud",
        parameters={"nodes": 3},
        summary="Create a storage demo",
        topology=TopologySpec(
            nodes=3,
            node_cpu=4,
            node_memory_mb=8192,
            root_disk_gib=40,
            ceph_disk_gib=50,
            ceph_disks_per_node=2,
            local_disk_gib=0,
        ),
        capacity=CapacitySnapshot(
            cpu_available=cpu_available,
            ram_available_mb=32 * 1024,
            storage_available_gib=600,
        ),
    )


def test_plan_validation_accounts_for_complete_capacity() -> None:
    validator = PlanValidator()

    assert validator.validate(deployment_plan()).valid
    rejected = validator.validate(deployment_plan(cpu_available=8))

    assert not rejected.valid
    assert any("CPU" in error for error in rejected.errors)


def test_topology_storage_and_rendered_totals_include_every_volume() -> None:
    topology = TopologySpec(
        nodes=3,
        node_cpu=8,
        node_memory_mb=16 * 1024,
        root_disk_gib=60,
        ceph_disk_gib=100,
        ceph_disks_per_node=2,
        local_disk_gib=50,
    )

    assert topology.total_cpu == 24
    assert topology.total_ram_mb == 48 * 1024
    assert topology.total_root_gib == 180
    assert topology.total_ceph_gib == 600
    assert topology.total_local_gib == 150
    assert topology.total_storage_gib == 930
    assert topology.estimated_ceph_usable_gib == 200
    assert topology.ceph_dataset_budget_gib == 160
    assert "Totals: 24 vCPU / 48 GiB RAM / 930 GiB storage" in topology.resource_summary()


def test_memory_capacity_error_does_not_hide_a_one_mib_shortage() -> None:
    plan = deployment_plan()
    plan = plan.model_copy(
        update={
            "topology": plan.topology.model_copy(update={"node_memory_mb": 1536}),
            "capacity": plan.capacity.model_copy(update={"ram_available_mb": 4607}),
        }
    )

    validation = PlanValidator().validate(plan)

    assert not validation.valid
    assert "requires 4608 MiB" in validation.errors[0]
    assert "4607 MiB" in validation.errors[0]


def test_approval_is_exact_and_one_shot() -> None:
    manager = ApprovalManager()
    plan = deployment_plan()
    manager.request(plan)

    with pytest.raises(PermissionError):
        manager.consume("different-digest")

    assert manager.consume(plan.digest) == plan
    with pytest.raises(PermissionError):
        manager.consume()


def test_approval_rejects_mutated_parameter_dictionary() -> None:
    manager = ApprovalManager()
    plan = deployment_plan()
    manager.request(plan)

    plan.parameters["nodes"] = 5

    with pytest.raises(PermissionError, match="mutated"):
        manager.consume()


def test_delete_plan_requires_and_hashes_exact_state_identity() -> None:
    validator = PlanValidator()
    unbound = ExecutionPlan(
        action="delete_environment",
        parameters={"workspace": "lab_microcloud"},
        summary="Delete lab",
    )
    environment = EnvironmentSnapshot(
        workspace="lab_microcloud",
        state_lineage="lineage-1",
        state_serial=7,
        current_nodes=3,
        target_nodes=0,
        storage_pool="default",
    )
    bound = unbound.model_copy(update={"environment": environment})
    changed = bound.model_copy(
        update={"environment": environment.model_copy(update={"state_serial": 8})}
    )

    assert not validator.validate(unbound).valid
    assert validator.validate(bound).valid
    assert bound.digest != changed.digest


def test_delete_all_and_reconcile_and_rebuild_plan_validation() -> None:
    validator = PlanValidator()

    delete_all = ExecutionPlan(
        action="delete_environment",
        parameters={"workspace": "all", "include_cluster_manager": True},
        summary="Destroy all workspaces",
    )
    assert validator.validate(delete_all).valid

    reconcile_ok = ExecutionPlan(
        action="reconcile_environment",
        parameters={"workspace": "demo_microcloud"},
        summary="Repair demo_microcloud",
        environment=EnvironmentSnapshot(
            workspace="demo_microcloud",
            state_lineage="lin-1",
            state_serial=4,
            current_nodes=3,
            target_nodes=3,
            storage_pool="default",
        ),
    )
    assert validator.validate(reconcile_ok).valid

    reconcile_mismatch = reconcile_ok.model_copy(
        update={
            "environment": reconcile_ok.environment.model_copy(update={"target_nodes": 4})  # type: ignore[union-attr]
        }
    )
    assert not validator.validate(reconcile_mismatch).valid

    rebuild_ok = ExecutionPlan(
        action="rebuild_environment",
        parameters={"workspace": "demo_microcloud", "nodes": 3},
        summary="Shrink 5-node cluster back to 3 nodes",
        topology=TopologySpec(
            nodes=3,
            node_cpu=2,
            node_memory_mb=4096,
            root_disk_gib=40,
            ceph_disk_gib=50,
            ceph_disks_per_node=1,
        ),
        capacity=CapacitySnapshot(
            cpu_available=16,
            ram_available_mb=24 * 1024,
            storage_available_gib=400,
        ),
        environment=EnvironmentSnapshot(
            workspace="demo_microcloud",
            state_lineage="lin-2",
            state_serial=9,
            current_nodes=5,
            target_nodes=3,
            storage_pool="default",
        ),
    )
    assert validator.validate(rebuild_ok).valid


@pytest.mark.parametrize("message", ["yes", "y", "confirm", "proceed", "approve"])
def test_confirmation_classification(message: str) -> None:
    assert classify_confirmation(message) == "approve"
    assert classify_confirmation("no") == "reject"
    assert classify_confirmation("change the RAM") == "other"
    # Non-English confirmation words are intentionally not accepted
    assert classify_confirmation("evet") == "other"


def test_pending_plan_input_distinguishes_revise_question_and_ambiguous() -> None:
    assert classify_pending_plan_input("yes") == "approve"
    assert classify_pending_plan_input("cancel") == "reject"
    assert classify_pending_plan_input("use 4 nodes instead") == "revise"
    assert classify_pending_plan_input("can we add a local ZFS disk?") == "revise"
    assert classify_pending_plan_input("will this slow down my laptop?") == "question"
    assert classify_pending_plan_input("maybe") == "ambiguous"


def test_fully_segregated_topology_requires_two_distinct_ipv4_planes() -> None:
    topology = TopologySpec(
        nodes=3,
        node_cpu=2,
        node_memory_mb=4096,
        root_disk_gib=30,
        ceph_disk_gib=20,
        ceph_disks_per_node=1,
        network_mode="fully-segregated-4nic",
        ovn_underlay_cidr="172.28.42.0/24",
        ceph_network_cidr="172.29.42.0/24",
    )

    assert topology.network_mode == "fully-segregated-4nic"

    with pytest.raises(ValueError, match="requires ovn_underlay_cidr"):
        TopologySpec(
            nodes=3,
            node_cpu=2,
            node_memory_mb=4096,
            root_disk_gib=30,
            ceph_disk_gib=20,
            ceph_disks_per_node=1,
            network_mode="fully-segregated-4nic",
        )

    with pytest.raises(ValueError, match="must not overlap"):
        TopologySpec(
            **{
                **topology.model_dump(),
                "ceph_network_cidr": "172.28.42.128/25",
            }
        )


def test_segregated_plane_cidrs_must_fit_every_node() -> None:
    with pytest.raises(ValueError, match="usable addresses"):
        TopologySpec(
            nodes=8,
            node_cpu=2,
            node_memory_mb=4096,
            root_disk_gib=30,
            ceph_disk_gib=20,
            ceph_disks_per_node=1,
            network_mode="fully-segregated-4nic",
            ovn_underlay_cidr="172.28.42.0/28",
            ceph_network_cidr="172.29.42.0/28",
        )


def test_standard_topology_rejects_unused_plane_cidrs() -> None:
    with pytest.raises(ValueError, match="require fully-segregated-4nic"):
        TopologySpec(
            nodes=3,
            node_cpu=2,
            node_memory_mb=4096,
            root_disk_gib=30,
            ceph_disk_gib=20,
            ceph_disks_per_node=1,
            ovn_underlay_cidr="172.28.42.0/24",
        )
