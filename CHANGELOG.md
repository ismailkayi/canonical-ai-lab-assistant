# Changelog

All notable changes to Canonical AI Lab Assistant are documented in this file.

## [1.1.0] - 2026-12-14

### Added

- **First-Class Classic Snap Packaging (`lab-ai`)**
  - Added [`snap/snapcraft.yaml`](snap/snapcraft.yaml) (`base: core24`, `grade: stable`, `confinement: classic`) bundling Python 3.12, `ansible-core`, `community.general`, OpenTofu, and an offline provider mirror (`terraform-lxd/lxd` + `hashicorp/local`) into a single self-contained `.snap` package.
  - Automatic runtime separation between read-only `$SNAP` assets and writable `$SNAP_USER_COMMON` OpenTofu/inventory state (`LAB_AI_TERRAFORM_DIR`, `LAB_AI_VERSIONS_FILE`), while keeping Git-checkout (`./dev.sh`) runs untouched and immune to unrelated editor snap variables.
  - Added `lab-ai doctor` for read-only diagnostics and `--host-setup` protection on `lab-ai bootstrap` in snap mode.
- **In-Place Reconcile & Rebuild Workflows (`reconcile_environment` & `rebuild_environment`)**
  - Added `reconcile_environment` (`scripts/reconcile_microcloud.sh`) to resume interrupted deployments or repair cluster/OVN state in place without deleting VMs.
  - Added `rebuild_environment` (`scripts/rebuild_microcloud.sh`) to shrink node counts (downscale), switch between `standard-2nic` and `fully-segregated-4nic`, or recreate a cluster cleanly under one state-locked approval while crediting reclaimed capacity back to the budget.
- **Pre-Ansible Network Plane Verification (`scripts/verify_network_planes.sh`)**
  - Validates `cloud-init` completion, MAC-matched NICs, `UP` IP-free OVN uplinks, management default routes, and `4-NIC` static plane connectivity before running Ansible on deploy, scale-out, and reconcile.
- **Rich Live Environment Overview & Safe Bulk Teardown**
  - Upgraded `list_environments` to display per-node states/IPs/LXD UIs, OVN NAT gateway & `.224/27` load-balancer ranges, live cluster health, workload counts, DR site roles (`leader`/`standby`), and Cluster Manager Web UI credentials + `enrolled` status.
  - Added `lifecycle { ignore_changes = [image] }` on MicroCloud VMs, owner-tagged orphan LXD cleanup on teardown, `delete_environment(workspace="all")`, automatic APT/snap caching for DR/multi-cluster runs, and `manage_package_cache(action="purge")`.
- **Streamlined Documentation**
  - Rewrote `README.md` into a concise quick-start guide and split detailed references into `docs/`.

## [1.0.0] - 2026-12-03

### Added

- **MicroCloud 3 LTS Architecture & Showcase Demos**
  - Centralized product tracks in `versions.env` (`microcloud=3/stable`, `lxd=6/stable`, `microceph=tentacle/stable`, `microovn=26.03/stable`).
  - Automatic per-lab `172.30.X.0/24` OVN NAT gateway and `.224/27` forward/load-balancer routes, deterministic MAC-bound 2-NIC and 4-NIC `cloud-init` networking, multi-OSD Ceph (`1..8`), and optional local ZFS disks.
  - Turnkey **2-Site MicroCloud DR Demo** (`sitea_microcloud` ↔ `siteb_microcloud` with replicated container, Ceph volume, nested VM, and non-destructive failover `reset`) and **MicroCloud Cluster Manager** demo with Keycloak OIDC and automated cluster enrollment.
  - Host preflight checks (`run_preflight_check`), non-destructive start/stop power controls (`manage_environment_power`), and local image/APT/snap download caching (`manage_package_cache`).
- **Conversational AI UX & Governance**
  - Switched default Canonical Inference Snap to `qwen3-5` (`qwen3.5-9b` / `qwen3.5-4b`) with multi-snap v1/v2 auto-discovery, English Use-Case-to-Topology Playbook, inline plan questions & conversational plan revisions, and single-source `VERSION` + GitHub Actions CI.
