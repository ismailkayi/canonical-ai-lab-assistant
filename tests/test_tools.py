from lab_ai_assistant.tools import get_tool_by_name, validate_tool_parameters


def test_lifecycle_tools_expose_only_supported_geometry() -> None:
    scale = get_tool_by_name("scale_environment")
    add = get_tool_by_name("add_cluster_node")

    assert set(scale["parameters"]["properties"]) == {"workspace", "target_nodes"}
    assert set(add["parameters"]["properties"]) == {"workspace", "add_nodes"}


def test_tool_validation_rejects_ranges_unknown_fields_and_bad_names() -> None:
    assert not validate_tool_parameters(
        "add_cluster_node", {"workspace": "lab_microcloud", "add_nodes": 0}
    )[0]
    assert not validate_tool_parameters(
        "deploy_microcloud", {"nodes": 3, "network_interface": "eth0"}
    )[0]
    assert not validate_tool_parameters("delete_environment", {"workspace": "lab;destroy"})[0]
    assert validate_tool_parameters(
        "deploy_microcloud",
        {
            "nodes": 3,
            "node_cpu": 4,
            "node_memory_mb": 8192,
            "root_disk_gib": 40,
            "ceph_disk_gib": 50,
            "ceph_disks_per_node": 2,
            "local_disk_gib": 0,
        },
    )[0]


def test_deploy_tool_exposes_optional_fully_segregated_networking() -> None:
    deploy = get_tool_by_name("deploy_microcloud")
    properties = deploy["parameters"]["properties"]

    assert properties["network_mode"]["enum"] == [
        "standard-2nic",
        "fully-segregated-4nic",
    ]
    assert validate_tool_parameters(
        "deploy_microcloud",
        {
            "nodes": 3,
            "network_mode": "fully-segregated-4nic",
            "ovn_underlay_cidr": "172.28.42.0/24",
            "ceph_network_cidr": "172.29.42.0/24",
        },
    )[0]
    assert not validate_tool_parameters(
        "deploy_microcloud",
        {"nodes": 3, "network_mode": "four-nics"},
    )[0]


def test_custom_sizing_requires_all_explicit_resource_values() -> None:
    assert validate_tool_parameters(
        "deploy_microcloud",
        {
            "nodes": 3,
            "sizing_tier": "custom",
            "node_cpu": 2,
            "node_memory_mb": 4096,
            "root_disk_gib": 30,
            "ceph_disk_gib": 20,
        },
    )[0]
    assert not validate_tool_parameters(
        "deploy_microcloud",
        {"nodes": 3, "sizing_tier": "custom", "node_cpu": 2},
    )[0]


def test_all_sizing_tools_support_complete_disk_geometry() -> None:
    for name in ("get_sizing_recommendation", "propose_custom_topology", "deploy_microcloud"):
        properties = get_tool_by_name(name)["parameters"]["properties"]
        assert {"ceph_disks_per_node", "local_disk_gib", "dataset_size_gib"} <= set(properties)
        assert properties["ceph_disks_per_node"]["maximum"] == 8

    assert validate_tool_parameters(
        "get_sizing_recommendation",
        {
            "nodes": 3,
            "tier": "performance",
            "node_cpu": 8,
            "node_memory_mb": 16 * 1024,
            "root_disk_gib": 60,
            "ceph_disk_gib": 100,
            "ceph_disks_per_node": 2,
            "local_disk_gib": 50,
            "reasoning": "Prioritize storage learning.",
        },
    )[0]
    assert not validate_tool_parameters("get_sizing_recommendation", {"local_disk_gib": 1})[0]
    assert not validate_tool_parameters("get_sizing_recommendation", {"dataset_size_gib": 0})[0]


def test_sizing_and_deploy_share_exact_resource_schema() -> None:
    recommendation = get_tool_by_name("get_sizing_recommendation")["parameters"]["properties"]
    deployment = get_tool_by_name("deploy_microcloud")["parameters"]["properties"]
    for field in (
        "node_cpu",
        "node_memory_mb",
        "root_disk_gib",
        "ceph_disk_gib",
        "ceph_disks_per_node",
        "local_disk_gib",
        "dataset_size_gib",
    ):
        assert recommendation[field] == deployment[field]


def test_new_demo_and_ops_tools_validate_parameters_and_exclude_training_modes() -> None:
    assert validate_tool_parameters("run_preflight_check", {"skip_network": True})[0]
    assert validate_tool_parameters(
        "manage_environment_power", {"workspace": "lab_microcloud", "action": "stop"}
    )[0]
    assert not validate_tool_parameters(
        "manage_environment_power", {"workspace": "lab_microcloud", "action": "hibernate"}
    )[0]

    assert validate_tool_parameters(
        "manage_dr_demo", {"action": "deploy", "with_cluster_manager": True}
    )[0]
    assert validate_tool_parameters("manage_dr_demo", {"action": "reset"})[0]

    assert validate_tool_parameters("manage_cluster_manager", {"action": "deploy"})[0]
    assert not validate_tool_parameters("manage_cluster_manager", {"action": "enroll"})[0]
    assert validate_tool_parameters(
        "manage_cluster_manager", {"action": "enroll", "workspace": "lab_microcloud"}
    )[0]
    # Training profiles / participant counts are intentionally excluded from tool schemas
    assert not validate_tool_parameters(
        "manage_cluster_manager", {"action": "deploy", "profile": "training"}
    )[0]

    assert validate_tool_parameters("manage_package_cache", {"action": "warm"})[0]
    assert validate_tool_parameters("manage_package_cache", {"action": "purge"})[0]


def test_reconcile_rebuild_and_delete_all_tool_schemas() -> None:
    assert validate_tool_parameters("reconcile_environment", {"workspace": "demo_microcloud"})[0]
    assert not validate_tool_parameters("reconcile_environment", {})[0]

    assert validate_tool_parameters(
        "rebuild_environment",
        {
            "workspace": "demo_microcloud",
            "nodes": 3,
            "network_mode": "fully-segregated-4nic",
        },
    )[0]
    assert not validate_tool_parameters(
        "rebuild_environment",
        {"workspace": "demo_microcloud", "nodes": 2},
    )[0]
    assert not validate_tool_parameters(
        "rebuild_environment",
        {"workspace": "demo_microcloud", "nodes": 3, "sizing_tier": "custom", "node_cpu": 2},
    )[0]

    assert validate_tool_parameters(
        "delete_environment",
        {"workspace": "all", "include_cluster_manager": True},
    )[0]

