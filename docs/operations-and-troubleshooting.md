# Operations, Snap Runtime, and Troubleshooting

[← Back to README](../README.md)

This guide covers day-to-day CLI and chat operations, how the `lab-ai` snap
isolates writable state, download caching, development checks, and solutions to
common host issues.

---

## CLI & Chat Reference

### `lab-ai` CLI Commands

When installed via the snap, run `lab-ai <command>` directly (or
`./dev.sh --<flag>` in a Git checkout):

| Snap Command | Source (`./dev.sh`) Equivalent | Purpose |
| --- | --- | --- |
| `lab-ai chat` | `./dev.sh --chat` | Start the interactive MicroCloud AI assistant |
| `lab-ai doctor` | `.venv/bin/lab-ai doctor` | Read-only check of OpenTofu, Ansible, LXD, SSH key, and AI service |
| `lab-ai bootstrap --host-setup` | `./dev.sh --bootstrap` | Prepare LXD, SSH keypair, and local inference snap on the host |
| `lab-ai check` | `./dev.sh --check` | Verify local AI inference endpoint connectivity |
| `lab-ai version --full` | `.venv/bin/lab-ai version --full` | Show assistant version and bundled MicroCloud 3 LTS product tracks |
| `lab-ai setup` | `.venv/bin/lab-ai setup` | Display resolved script paths and active configuration |

### Built-In Chat Shortcuts

| Input | Purpose |
| --- | --- |
| `help` | Show example prompts and available capabilities |
| `sizing` | Compute a live 3-node sizing recommendation for this host |
| `sizing tiers` | Show reference sizing profiles |
| `yes` / `no` | Approve or cancel the pending execution plan |
| `quit` | Exit chat (running lab VMs stay up until stopped or deleted) |

---

## State & File Locations (Snap vs. Source Checkout)

The `lab-ai` snap mounts its code, playbooks, scripts, OpenTofu binary, offline
providers, and Ansible collections read-only under `/snap/lab-ai/current`
(`$SNAP`), while keeping all mutable infrastructure state under
`$SNAP_USER_COMMON` (`~/snap/lab-ai/common/`):

| Artifact | Snap Install (`lab-ai`) | Source Checkout (`./dev.sh`) |
| --- | --- | --- |
| OpenTofu workspaces & `.tfstate` | `~/snap/lab-ai/common/terraform/` | `./terraform/` |
| Generated Ansible inventories | `~/snap/lab-ai/common/inventory_<ws>.yaml` | `./inventory_<ws>.yaml` |
| Deployment history & doc cache | `~/snap/lab-ai/common/` | `~/.canonical-ai-lab-assistant/` |
| DR walkthrough & Cluster Manager state | `~/snap/lab-ai/common/{dr-demo,cluster-manager}/` | `~/.local/state/canonical-ai-lab-assistant/` |
| Lab VM SSH keypair | `~/.ssh/id_rsa_lab` | `~/.ssh/id_rsa_lab` |

> [!WARNING]
> Do not run `snap remove --purge lab-ai` (or manually delete `terraform/`)
> while MicroCloud environments exist—that removes OpenTofu state without
> deleting live LXD VMs, volumes, and bridges. Always delete environments via
> chat (`Delete all MicroCloud environments.`) first.

---

## Host Download Cache (`lab-pkg-cache`)

To accelerate repeat deployments and multi-cluster demos (such as the 6-VM
2-Site DR Demo):

- **Base images:** warms `ubuntu:24.04` VM and container images in local LXD.
- **APT proxy:** runs `apt-cacher-ng` inside `lab-pkg-cache` with a `0.3s` TCP
  probe inside guest VMs so guests automatically fall back to `DIRECT` internet
  if the cache is stopped or removed.
- **Snap blobs:** caches `snapd`, `core24`, `core26`, `lxd`, `microceph`,
  `microovn`, and `microcloud` `.snap` + `.assert` files on the host.

Manage it in chat:

- `Warm the download cache.`
- `Show the download cache status.`
- `Disable the download cache.` (removes container, keeps cached snaps)
- `Purge the download cache.` (removes container and deletes cached snap blobs)

---

## Troubleshooting

### `lxc` asks for `sudo` or permission is denied

Your current shell session has not picked up `lxd` group membership yet. Log out
and log back in (or run `newgrp lxd`), then verify with `lxc info`.

### Virtual machines fail to start (`/dev/kvm` missing)

MicroCloud nodes run as LXD virtual machines and require hardware virtualization
(`ls -l /dev/kvm`). Enable Intel VT-x / AMD-V in BIOS, or enable nested
virtualization if your Ubuntu host is itself a VM. Run `Run a preflight check.`
in chat to verify KVM, nested virtualization, and LXD defaults.

### Containers inside MicroCloud have no outbound internet

Docker or UFW on the Ubuntu host may set the `iptables` `FORWARD` policy to
`DROP`, blocking traffic on `lxdbr0` and `172.30.0.0/16` OVN uplink bridges.
Ask `Run a preflight check.` in chat to detect Docker/UFW bridge-forwarding
conflicts.

### Local AI service is unavailable or slow on first reply

- Check snap status: `snap services qwen3-5` (or `gemma4` / `qwen3`) and
  `lab-ai doctor` (or `./dev.sh --diagnose`).
- Inference snaps unload weights after idle periods; the first reply after a
  pause automatically waits for the model to reload.
- On hosts without a discrete GPU, switch to the lighter `qwen3.5-4b` model.

### Interrupted deployment

If a deployment was interrupted by a transient network issue, do not delete
state files manually:

- Ask `Reconcile <workspace>.` to resume and repair the cluster in place, or
- Ask `Delete <workspace>.` (which also cleans up owner-tagged orphan LXD
  resources) and deploy fresh.

---

## Building the Snap & Running Contributor Checks

```bash
# Lint, typecheck, OpenTofu validation, and unit tests
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
bash scripts/release_version.sh --check
bash -n dev.sh scripts/*.sh && sh -n snap/local/lab-ai-launcher
.venv/bin/ruff check src tests
.venv/bin/mypy src
(cd terraform && tofu init -backend=false -input=false && tofu fmt -check && tofu validate)
.venv/bin/pytest -q

# Build the standalone classic snap
snapcraft pack
sudo snap install --classic --dangerous ./lab-ai_*.snap
```
