# Canonical AI Lab Assistant

Deploy, test, and demonstrate **MicroCloud 3 LTS**, **2-Site Disaster
Recovery**, and **MicroCloud Cluster Manager** on a single Ubuntu LXD host —
simply by chatting in plain English.

> [!IMPORTANT]
> Built for local evaluations, customer demonstrations, and proof-of-concept
> testing on a single Ubuntu machine (not a production multi-host installer).
> Zero prior MicroCloud, LXD, Ceph, or OVN knowledge is required.

```text
You:        I want to evaluate MicroCloud on this machine.
Assistant:  Checks host capacity and presents an exact 3-node plan for approval.
You:        yes
Assistant:  Creates VMs, configures MicroCloud 3 LTS + Ceph + OVN NAT, and verifies health.
```

---

## Quick Start

### Option A — Single-Package Snap Install (Recommended)

Download the latest `.snap` from
[**GitHub Releases**](https://github.com/ismailkayi/canonical-ai-lab-assistant/releases/latest)
and install as your regular `sudo` user (not `root`):

```bash
curl -fLO https://github.com/ismailkayi/canonical-ai-lab-assistant/releases/latest/download/lab-ai_1.1.0_amd64.snap
sudo snap install --classic --dangerous ./lab-ai_1.1.0_amd64.snap

lab-ai bootstrap --host-setup   # Prepares LXD, SSH keypair & local qwen3-5 AI snap
lab-ai doctor                   # Read-only check of LXD, tools & AI service
lab-ai chat                     # Start the interactive AI assistant
```

> [!TIP]
> If `lab-ai bootstrap --host-setup` adds your user to the `lxd` group for the
> first time, log out and log back in (or run `newgrp lxd`) before starting
> `lab-ai chat`. Python, OpenTofu, offline Terraform providers, and Ansible are
> already bundled inside the `lab-ai` snap.

### Option B — Run from a Git Checkout

```bash
git clone https://github.com/ismailkayi/canonical-ai-lab-assistant.git
cd canonical-ai-lab-assistant
./dev.sh --bootstrap
./dev.sh --chat
```

---

## What You Can Build & Test Through Chat

| Capability | Example Chat Request | What Happens |
| --- | --- | --- |
| **Turnkey MicroCloud 3 LTS** | `Create a 3-node MicroCloud lab called demo.` | Provisions 3–50 Ubuntu VMs, MicroCeph (`1–8` OSDs, optional local ZFS), MicroOVN with host NAT + `.224/27` LB routes, and LXD Web UI (`:8443`) |
| **4-NIC Traffic Segregation** | `Deploy a 3-node lab called netdemo with 4-NIC networking.` | Separates `mgmt0`, IP-free `ovn-uplink`, static `ovn-underlay`, and static `ceph-general` planes |
| **2-Site DR Demo** | `Deploy a 2-site MicroCloud DR demo with Cluster Manager.` | Builds `sitea` (`leader`) ↔ `siteb` (`standby`), bidirectional `dr-link`, replicated Ceph volume + container + nested VM, and failover `reset` |
| **Cluster Manager Demo** | `Deploy Cluster Manager and enroll all clusters.` | Launches `lab-cluster-manager` with Keycloak OIDC + Cluster Manager UI and enrolls local MicroCloud clusters automatically |
| **Day-2 Operations** | `List my environments.` · `Stop demo_microcloud.` · `Add 1 node to demo_microcloud.` · `Reconcile demo_microcloud.` · `Rebuild demo_microcloud with 3 nodes.` | Inspects node IPs/logins/OVN ranges, pauses VMs to free RAM, scales out, repairs interrupted runs in place, or rebuilds cleanly |

---

## Unified `lab-ai` CLI

```bash
lab-ai chat                     # Open the interactive MicroCloud AI assistant
lab-ai doctor                   # Read-only check of LXD, bundled tools & AI model
lab-ai check                    # Quick health check of the local AI endpoint
lab-ai bootstrap --host-setup   # Prepare LXD, SSH key & local inference snap
lab-ai version --full           # Show assistant version and MicroCloud 3 LTS tracks
lab-ai --help                   # Show all CLI commands and options
```

---

## Safety by Design

- **AI decides intent; Python enforces the math:** the local LLM translates your
  goal into a structured tool call, while deterministic Python code calculates
  exact CPU/RAM/disk totals, checks LXD name/subnet collisions, and locks every
  change to an explicit `yes` confirmation.
- **Centralized product tracks ([`versions.env`](versions.env)):** every snap
  channel (`microcloud=3/stable`, `lxd=6/stable`, `microceph=tentacle/stable`,
  `microovn=26.03/stable`), charm track, and VM image lives in one file.
- **Zero-downtime updates:** `lifecycle { ignore_changes = [image] }` protects
  existing lab VMs across base image updates, and snap refreshes preserve all
  workspaces under `~/snap/lab-ai/common/`.

---

## Host Requirements

- **OS:** Ubuntu Server / Desktop LTS (`24.04` recommended)
- **Virtualization:** `/dev/kvm` available (enable nested KVM if running inside a VM)
- **User:** regular user with `sudo` access (do not run `lab-ai` as `root`)
- **Resources:** minimum ~`32 GiB RAM` and `150+ GiB` free disk for a 3-node lab
  plus the local AI model (`>= 2 vCPU` and `>= 4 GiB RAM` per MicroCloud node;
  use `qwen3.5-4b` on smaller CPU-only machines)

<details>
<summary><b>Project Layout & Contributor Quick Reference</b></summary>

| Path | Purpose |
| --- | --- |
| `src/lab_ai_assistant/` | Python CLI, AI engine, deterministic planner, sizing advisor, verifier & doctor |
| `snap/` | Classic `core24` Snapcraft recipe, launcher & pinned runtime requirements |
| `terraform/main.tf` | OpenTofu LXD VMs, block volumes & 2-NIC / 4-NIC network definitions |
| `playbooks/microcloud.yml` | Idempotent MicroCloud 3 LTS bootstrap & scale-out playbook |
| `scripts/` | Non-interactive handlers (`deploy`, `reconcile`, `rebuild`, `dr_demo`, `cluster_manager`, `pkg_cache`, `power_management`, `preflight`) |
| `versions.env` & `VERSION` | Single source of truth for product channels and release SemVer |
| `tests/` | Automated unit, runtime-contract & snap isolation test suites |

</details>

---

## Documentation

- [**MicroCloud Topologies, Networking & Showcase Demos**](docs/scenarios-and-demos.md) — 2-NIC vs. 4-NIC layouts, OVN NAT/LB routes, scale/reconcile/rebuild, 2-Site DR Demo, and Cluster Manager
- [**AI Models, Host Capacity Sizing & Safety Rules**](docs/ai-models-and-sizing.md) — Canonical Inference Snaps (`qwen3-5`, `qwen3`, `gemma4`), sizing math, overcommit policy, and state-locked approvals
- [**Operations, Snap Runtime & Troubleshooting**](docs/operations-and-troubleshooting.md) — CLI/chat commands, `$SNAP_USER_COMMON` state locations, download cache (`lab-pkg-cache`), snap builds, and troubleshooting
- [**Changelog**](CHANGELOG.md) — Release history (`v1.0.0` → `v1.1.0`)

## License

GPL-3.0-or-later
