# MicroCloud Topologies, Networking, and Showcase Demos

[← Back to README](../README.md)

This guide covers MicroCloud 3 LTS cluster topologies, storage options,
2-NIC vs. 4-NIC network layouts, the turnkey **2-Site Disaster Recovery (DR)
Demo**, and **MicroCloud Cluster Manager**.

---

## MicroCloud 3 LTS Clusters

Every deployment runs OpenTofu + Ansible together to deliver a ready-to-use
MicroCloud 3 LTS cluster (`microcloud=3/stable`, `lxd=6/stable`,
`microceph=tentacle/stable`, `microovn=26.03/stable`, `--cohort=+`):

| Capability | Details |
| --- | --- |
| **Node count** | `3` to `50` Ubuntu VMs (`3` default; `4` recommended for Ceph self-healing demos) |
| **Per-node compute** | `>= 2 vCPU` and `>= 4 GiB RAM` when auto-sized to host capacity |
| **Distributed storage** | `1–8` virtual Ceph OSD block volumes per node (`>= 10 GiB` each, bound by exact LXD disk serials) |
| **Local storage (optional)** | Optional dedicated local ZFS disk per node (`local_disk_gib >= 10`) alongside Ceph |
| **Web UI** | LXD Web UI enabled out of the box at `https://<node-ip>:8443` |

### Common Chat Prompts by Use Case

- **Quick evaluation / zero MicroCloud knowledge:**
  `I want to evaluate MicroCloud on this machine.`
- **Node failure & Ceph self-healing resilience demo:**
  `Create a 4-node MicroCloud lab called ha for testing node failure.`
- **Database / local ZFS vs. distributed Ceph comparison:**
  `Deploy a 3-node lab called dbtest with a 20 GiB local ZFS disk per node.`
- **Multi-OSD Ceph architecture demo:**
  `Create a 3-node lab called storage with 2 Ceph disks per node.`

---

## Network Layouts & External Access

### 1. Standard — 2 NICs (`standard-2nic`, default)

- **Management NIC (`eth0`):** DHCP on the host LXD bridge (`lxdbr0`); carries
  SSH, MicroCloud discovery, LXD API (`:8443`), and intra-cluster traffic.
- **OVN Uplink NIC (`eth1`):** dedicated IP-free guest interface brought up
  automatically via deterministic MAC matching.

### 2. Fully Segregated — 4 NICs (`fully-segregated-4nic`)

Separates traffic across four deterministic interfaces per VM:

| Interface | Addressing | Purpose |
| --- | --- | --- |
| `mgmt0` | DHCP | Management, SSH, and LXD API (`:8443`) |
| `ovn-uplink` | IP-free (`UP`) | External MicroOVN uplink |
| `ovn-underlay` | Static `/24` | Dedicated OVN Geneve tunnel underlay |
| `ceph-general` | Static `/24` | Dedicated Ceph public & cluster replication plane |

Ask in chat:

```text
Create a 3-node MicroCloud lab called netdemo with fully segregated 4-NIC networking.
```

Non-overlapping `/24` subnets are selected and validated automatically against
all host routes and LXD networks before deployment, and verified both before and
after Ansible runs.

### Automatic OVN NAT Gateway & Load-Balancer Routes

Every MicroCloud lab automatically receives a collision-free `/24` out of
`172.30.0.0/16`:

- The host-side uplink bridge (`ca-<hash>-up`) owns `.1/24` with NAT enabled so
  containers and VMs inside MicroCloud have immediate outbound internet access.
- `.100`–`.200` is assigned to OVN virtual routers (`ipv4.ovn.ranges`).
- `.224/27` is configured on `UPLINK` (`ipv4.routes`) for OVN network forwards
  and load balancers.

---

## Expanding, Reconciling, and Rebuilding Clusters

| Goal | Chat Example | Behavior |
| --- | --- | --- |
| **Add nodes / scale out** | `Add 1 node to demo_microcloud.` or `Scale demo_microcloud to 5 nodes.` | Provisions new VMs with the exact saved CPU/RAM/disk/NIC geometry and joins them non-interactively (`lifecycle { ignore_changes = [image] }` protects existing VMs) |
| **Repair / resume in place** | `Reconcile demo_microcloud.` | Restarts stopped VMs if needed and re-runs OpenTofu, pre-Ansible network checks, and idempotent Ansible bootstrap without deleting VMs or data |
| **Shrink or switch 2-NIC ↔ 4-NIC** | `Rebuild demo_microcloud with 3 nodes and 4-NIC networking.` | Cleanly destroys the workspace, credits its reclaimed CPU/RAM/disk back into the capacity budget, and deploys the new topology in one approved plan |

---

## Turnkey 2-Site Disaster Recovery (DR) Demo

Ask in chat:

```text
Deploy a 2-site MicroCloud DR demo with Cluster Manager.
```

What the assistant sets up automatically:

1. **Two 3-node MicroCloud clusters:** `sitea_microcloud` (`leader`) and
   `siteb_microcloud` (`standby`), automatically enabling the local host
   APT/snap download cache so the second cluster reuses cached snaps.
2. **Bidirectional LXD cluster link:** mutual remotes (`site-a` ↔ `site-b`),
   `dr-link` authorization group, and replicated project `dr-demo`.
3. **Sample replicated workloads on Site A:**
   - `dr-app` container with attached custom Ceph block volume `appdata`
     (`/data/ts.log` heartbeat service)
   - `dr-vm` nested virtual machine (when `/dev/kvm` is available inside the node)
4. **Scheduled replication:** `to-site-b` replicator (`*/5 * * * *`) + initial
   sync so standby copies are immediately visible on Site B.
5. **Live walkthrough & non-destructive reset:** writes step-by-step switchover
   commands to `~/.local/state/canonical-ai-lab-assistant/dr-demo/walkthrough.txt`
   (or `$SNAP_USER_COMMON/dr-demo/walkthrough.txt`). After running a failover
   demo, ask `Reset the DR demo.` to fail back cleanly to Site A without
   rebuilding VMs.

---

## MicroCloud Cluster Manager Demo

Ask in chat:

```text
Deploy Cluster Manager.
Enroll all MicroCloud environments in Cluster Manager.
```

- Creates isolated bridge `lab-cmbr0` (`172.31.X.0/24`) and VM
  `lab-cluster-manager` (`6 vCPU, 12 GiB RAM, 80 GiB disk`).
- Deploys Canonical Kubernetes, Juju, PostgreSQL, Traefik, **Keycloak OIDC**
  (`http://172.31.X.210:8080`), and **MicroCloud Cluster Manager**
  (`https://172.31.X.220`).
- Generates join tokens via Juju (`enroll-cluster`) and enrolls one or `all`
  local MicroCloud clusters automatically.
- View the Web UI URL, demo admin login, Keycloak login, and per-cluster
  `enrolled` status anytime by asking `List my MicroCloud environments.`
