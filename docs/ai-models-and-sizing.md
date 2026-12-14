# AI Models, Host Capacity Sizing, and Safety Rules

[← Back to README](../README.md)

This guide explains how the assistant discovers local Canonical Inference Snaps,
calculates host-aware lab sizing, handles CPU/RAM overcommit safely, and locks
every mutating plan to an explicit approval.

---

## Local AI Models (Canonical Inference Snaps)

All AI reasoning runs locally on your Ubuntu host through Canonical Inference
Snaps. The assistant defaults to **`qwen3-5`** for reliable OpenAI-compatible
tool calling and automatically discovers other active Canonical inference snaps
when `INFERENCE_ENGINE` is not explicitly pinned.

| Snap (`INFERENCE_ENGINE`) | Model (`--model`) | Approx. Download | Best For |
| --- | --- | ---: | --- |
| `qwen3-5` *(default)* | `qwen3.5-9b` | ~5.7 GB | Hosts with an 8 GB+ GPU or 32 GiB+ RAM (highest tool-calling accuracy) |
| `qwen3-5` | `qwen3.5-4b` | ~2.9 GB | CPU-only machines, smaller VMs, or slower links |
| `qwen3` | `qwen3-8b` | ~4.8 GB | Fast text-only alternative |
| `gemma4` | `gemma4-e2b` / `gemma4-e4b` | ~2.9–5.0 GB | Alternative local inference snap |

### Selecting or Switching Models

In chat:

```text
Install the qwen3-5 inference snap with model qwen3.5-4b.
```

Or from a terminal:

```bash
# Snap install
sudo snap install qwen3-5
sudo qwen3-5 use qwen3.5-4b     # or qwen3.5-9b

# Source checkout helper
bash scripts/install_inference_snap.sh --engine qwen3-5 --model qwen3.5-9b
```

---

## Host-Aware Sizing & Capacity Rules

The AI chooses **intent** (node count, Ceph OSD count, optional local ZFS disk,
and network mode); deterministic Python code (`SizingAdvisor` & `PlanValidator`)
computes every number against live host measurements.

### Supported Per-Node Bounds

| Resource | Supported Range | Auto-Sizing Floor |
| --- | --- | --- |
| Cluster nodes | `3–50` | `3` |
| vCPU per node | `>= 1` | `2 vCPU` |
| Memory per node | `>= 1024 MiB` | `4 GiB (4096 MiB)` |
| Root disk per node | `>= 20 GiB` | `30–60 GiB` |
| Ceph OSD size | `>= 10 GiB` | Sized to pool & dataset |
| Ceph OSDs per node | `1–8` | `1` |
| Local ZFS disk | `0` (disabled) or `>= 10 GiB` | `0` |

If you state an expected dataset size (for example, `I expect 100 GiB of data`),
Ceph disks are sized automatically for **3x replication plus 20% Ceph headroom**.

### Budget & Overcommit Policy

| Resource | Policy |
| --- | --- |
| **CPU** | Active LXD instances across all projects may allocate up to **3:1** of host logical CPUs. Plans exceeding `1:1` display an explicit contention warning before approval. |
| **RAM** | Keeps a **20% host reserve** (minimum `4 GiB`). If only RAM is short, a bounded **1.25x** lab fallback is evaluated when live `MemAvailable` has sufficient headroom. |
| **Storage** | Measured directly from the target LXD storage pool (`lxc query /1.0/storage-pools/<pool>/resources`), keeping `20 GiB` free. **Storage is never overcommitted.** |
| **Stopped VMs** | Stopped environments (`Stop demo_microcloud`) do not consume active CPU/RAM budgets, allowing multiple demo labs to coexist on one machine. |

---

## State-Locked Approvals & Conversational Plan Revision

Every mutating action (`deploy`, `add_cluster_node`, `scale`, `reconcile`,
`rebuild`, `delete`, `power`, `dr_demo`, `cluster_manager`, `cache`) follows a
strict deterministic contract:

1. **Exact plan resolution:** resolves every CPU/RAM/disk number, LXD resource
   name (`ca-<hash>-up`), and non-overlapping subnet before asking you.
2. **Inline questions & revisions:** while a plan is waiting for confirmation,
   you can ask questions (`Will this slow down my machine?`) or revise it
   naturally (`Use 4 nodes instead` / `Add a 20 GiB local ZFS disk`) without
   losing context.
3. **Explicit `yes` gate:** nothing executes until you enter `yes` (or `y` /
   `confirm` / `approve`).
4. **Lock & revalidation:** acquires an exclusive `flock` across Python and
   shell scripts, re-verifies host capacity, LXD namespace availability, and
   OpenTofu `lineage` + `serial`, executes the exact plan digest, and runs
   postcondition health checks across MicroCloud, LXD, MicroCeph, and MicroOVN.

---

## Configuration Overrides

No configuration is required for normal operation. Optional environment
variables (via shell export or `.env` in source mode):

| Variable | Default | Purpose |
| --- | --- | --- |
| `INFERENCE_ENGINE` | `qwen3-5` | Preferred Canonical inference snap |
| `INFERENCE_HOST` | `http://127.0.0.1:8352` | OpenAI-compatible endpoint (auto-discovered from local snap) |
| `INFERENCE_MODEL` | `auto` | Model identifier (resolved from active snap) |
| `INFERENCE_AUTO_DISCOVERY` | `true` | Auto-discover endpoint/model from installed Canonical inference snaps |
| `INFERENCE_TIMEOUT_SEC` | `120` | Per-request inference timeout in seconds |
| `INFERENCE_MAX_OUTPUT_TOKENS` | `512` | Max completion tokens per response |
| `OPERATION_TIMEOUT_SEC` | `3600` | Max runtime for a single infrastructure operation |

Product snap/charm channels (`MICROCLOUD_CHANNEL`, `LXD_CHANNEL`,
`MICROCEPH_CHANNEL`, `MICROOVN_CHANNEL`, `UBUNTU_IMAGE`, `CM_*`) are centrally
defined in [`versions.env`](../versions.env) (and can be overridden in
`$SNAP_USER_COMMON/versions.env` when using the snap).
