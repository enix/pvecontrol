# Storage evacuation: specification and implementation

Written on 2026-12-07, alongside the `feat/storage-evacuate` branch.

## Context

Goal: a `storage evacuate` command, the counterpart of `node evacuate` for a storage: move, live, every disk of the
VMs held by a storage, for instance before decommissioning or rebuilding it. Requested features:

- check that the destination storage has enough free space;
- one or several destinations given by hand;
- check that the destination is of the same kind as the source (local, shared);
- an option, off by default, to move the stale or orphan contents too;
- `--filter` / `--exclude` options, as in `node evacuate`.

Added while iterating on the first version:

- the free space reserve is a configuration option, like the memory reserve of a node (`--max-usage` dropped);
- an option to move a disk from a local storage to a shared one, and the other way around;
- `--force`, to skip the confirmation like the other commands;
- an option to ignore the reserve on thin provisioned destinations.

## What Proxmox exposes

### Moving a disk

- **`POST /nodes/{node}/qemu/{vmid}/move_disk`** (`qm disk move`), parameters `disk` (a config key: `scsi0`,
  `efidisk0`, `tpmstate0`, `unused0`...), `storage`, `delete` (0 by default), plus `format`, `bwlimit`, `digest`
  (unused here). Returns the UPID of a `qmmove` task.
  - VM running: drive mirror, live. VM stopped: plain copy.
  - Without `delete`, the source volume stays in the config as `unusedN`: the storage is not emptied.
  - Refused for a locked VM, for a CD-ROM (a cloud-init drive is not handled as one), for a target equal to the source
    with the same format, and with `delete` for a volume a snapshot uses ("you can't move a disk with snapshots and
    delete the source").
  - The VM is locked during the move: moving 2 disks of a VM at once is not reliable.
  - Without `format`, the format of the source is kept when the target supports it, the default format of the target
    is used otherwise (qcow2 to lvmthin becomes raw).
- Only a disk of a VM config can be moved. A volume no VM config references has no move API: the
  `POST /nodes/{node}/storage/{storage}/content/{volume}` copy endpoint is marked experimental.

### Reading the storages

- `GET /cluster/resources`, `type == storage`: 1 entry per (node, storage) pair, with `shared`, `content`, `plugintype`,
  `status`, `disk` / `maxdisk`. A shared storage has 1 entry per node it is enabled on, with the same usage. Already
  read by `PVECluster` (`PVEStorage`); `s3` storages have their sizes zeroed.
- `GET /nodes/{node}/storage/{storage}/content?content=images`: the volumes, with `volid`, `vmid`, `size`
  (the virtual size of a qcow2 image, but the file length of a sparse raw file), `used`. A linked clone volume is listed `local:9000/base-9000-disk-0.qcow2/100/vm-100-disk-0.qcow2`
  on a directory storage, the config names it the same way, an LVM storage lists `local-lvm:vm-100-disk-0`.
  Proxmox silently drops from it the volumes of the VMs the user lacks `VM.Config.Disk` on, unless it holds
  `Datastore.Allocate` on the storage (`PVE::Storage::check_volume_access()`): it is no inventory of the disks.
- `GET /nodes/{node}/qemu/{vmid}/config`: the disks of the VM. A VM with snapshots has a `parent` key.
- `GET /nodes/{node}/storage?format=1`: the storages of a node, with the formats of the VM disk images each one
  stores, computed by Proxmox from the plugin and the storage config: `"format": [{"raw": 1, "qcow2": 1}, "raw"]`
  (supported, default), and `"formats": {"default": "raw", "supported": ["raw"]}` in the newer form. Only the storages
  the user holds `Datastore.Audit` or `Datastore.AllocateSpace` on are listed.
- `GET /access/permissions`: the privileges of the user or token on the top level paths, the paths of the ACLs and
  of the pool members, those where it holds any; a privilege maps to its propagate flag. A path not listed inherits
  from its closest listed parent, the privileges that propagate only.
- `GET /storage`: the datacenter storage configuration, needs `Datastore.Audit` on the storages. Holds `sparse`
  (zfspool) and `preallocation` (file storages), not in `cluster/resources`.

### Thin provisioning

| Plugin | Thin provisioned |
|--------|------------------|
| `lvmthin`, `rbd` | always |
| `zfspool`, `zfs` | with `sparse` |
| `dir`, `nfs`, `cifs`, `glusterfs`, `btrfs` | unless `preallocation` is `falloc` or `full` (`metadata` by default) |
| `lvm`, `iscsi`, others | never |

## Decisions

| Question | Decision |
|----------|----------|
| Disk inventory | The disks come from the configs of the VMs of the nodes in scope (1 call per VM), the storage content only reports the orphan volumes and gives the size of an unused disk: a token without `VM.Config.Disk` once saw an empty content on enix-proxmox-2, and nothing to move |
| Privileges | Read once before the plan. `VM.Config.Disk` missing on a VM with a disk to move: exit 1, naming the VMs to `--exclude`. A storage without `Datastore.AllocateSpace` is no target. When the privileges can't be read, they are not checked, with a warning, and Proxmox refuses what is not allowed |
| Stale / orphan contents | `--include-unused` moves the `unusedN` disks, off by default. The volumes no VM config references are only reported with a warning, never moved, and don't fail the command |
| Cloud-init drives | Left on the storage by default, with an info message, without failing the command; `--include-cloudinit` moves them, like `--include-unused` for the unused disks: Proxmox generates them from the VM config, they hold nothing to keep (`VmDisk.cloudinit`, the `vm-<vmid>-cloudinit` name) |
| Source volume | Deleted once copied (`delete=1`); `--keep-source` keeps it as `unusedN` |
| Local storage scope | A local storage is a different storage on each node under one name: `--node` is mandatory, repeatable. On a shared storage, `--node` restricts to the VMs of those nodes |
| Space accounting | The full size of the disk, `size=` of its VM config, never the space it uses on the storage, which is not reliable to prevent overcommit (a sparse raw file is listed at its used size). The storage listing only for a disk without `size=` (an unused disk) |
| Reserve | `storage.diskminimum` in the configuration, in bytes, 10 GiB by default, global and per cluster like `node.memoryminimum`. A target keeps it free |
| Disk format | `--format` (raw, qcow2 or vmdk), passed to `move_disk`. Proxmox moves a disk to a format its target doesn't store in the default format of the target (raw), with a line in the task log only, the task ending OK: with `--format`, only the targets storing it are used, as `GET /nodes/{node}/storage?format=1` tells (`PVECluster.storage_formats()`, 1 call per node holding targets): no format table to maintain in pvecontrol, Proxmox knows the plugins and their options (`snapshot-as-volume-chain`). A target on a node where they can't be read, or missing from the list, is skipped. Without it, a disk keeps its format when its target stores it. The formats are read without `--format` too, for display only (no warning, no target skipped): the plan and the `Move disk` line give the format and the size on the source (`format` of the storage content, else the extension of the volume name) and on the target (`--format`, else the source format when the target stores it, else the default of the target, as Proxmox picks it), "unknown format" when they can't be read |
| Thin targets | `--thin-ignore-reserve` drops the reserve on thin provisioned targets. When `GET /storage` is refused, the reserve is kept everywhere, with a warning |
| Storage kind | A target is of the same kind (local / shared) as the source; `--ignore-kind` lifts it. A disk of an HA VM moved from a shared to a local storage is logged with a warning |
| VM status | Every VM, running or stopped: `move_disk` handles both, no `--online` nor `--no-skip-stopped` |
| Waiting | Every move is waited for before the next one, the VM being locked during a move: `--follow` only, no `--wait` |
| Snapshots | A VM with snapshots (`parent` in its config) is skipped without `--keep-source`, Proxmox refusing to delete the source of a disk a snapshot uses. Conservative: a disk added after the last snapshot is skipped too |
| Confirmation | Always asked after the plan, unless `--force`; `--dry-run` moves nothing |

## Command

```
pvecontrol storage evacuate STORAGE [--target STORAGE]... [--node NODE]... [--include-unused] [--include-cloudinit] [--ignore-kind]
    [--keep-source]
    [--filter COLUMN REGEXP]... [--exclude COLUMN REGEXP]... [--format raw|qcow2|vmdk] [--dry-run] [--force]
    [--thin-ignore-reserve] [-f]
```

`--target` (`-t`, repeatable) is a storage name or a glob pattern; it was a `TARGET` argument until 2026-12-08, moved
to an option as in `node evacuate` and `vm migrate`. Without one, every storage meeting the target conditions is a candidate.

## Behavior

1. **Source**: the `cluster/resources` entries of `STORAGE`. Unknown storage, unknown node, local storage without
   `--node`, local storage missing on a given node, or given node not online: error, exit 1. A shared storage is read
   through 1 online node, a local one through each `--node`.
2. **Disks**: the VMs the storage may hold disks of (on the node of the entry for a local storage, on the `--node`
   nodes or every node for a shared one) are read, in vmid order; the `images` of each source entry tell the orphan
   volumes and the VMs of an offline node with volumes there:
   - excluded by `--filter` / `--exclude` (matched on the `vm list` columns, `models.vm.vm_selected()`, shared with
     `node evacuate`): skipped, with an info message when it has volumes on the storage;
   - on a node not online, with volumes on the storage: left (its config can't be read), with a warning;
   - otherwise each disk of its current config on the storage (`PVEVm.disks`: `ide|sata|scsi|virtio N`, `efidisk0`,
     `tpmstate0`, `unusedN`; CD-ROMs other than cloud-init, empty drives and passed through devices excluded) is:
     unused without `--include-unused`: skipped (info); cloud-init drive without `--include-cloudinit`: skipped (info);
     VM locked: left; `tpmstate0` of a running VM: left; VM with snapshots without `--keep-source`: left; else to
     move.
   - The volumes matched by no disk are reported: no VM, a VM of another node (local storage), or not in the current
     config (snapshot or suspend state, lost volume). Volumes and disks are matched on their name without storage nor
     base image (`_volume_name()`).
3. **Targets**: the storages other than the source on an online node, on a `--node` node when given (no warning
   about the others), filtered by the patterns, that are of the source kind (unless `--ignore-kind`), hold `images`,
   are `available`, have a known size, hold `Datastore.AllocateSpace` and store the `--format` when given. An
   explicit target that doesn't qualify is skipped with a warning naming the reason. `VM.Config.Disk` missing on a VM
   to move a disk of: error, exit 1.
4. **Placement**: room of a target = free space - reserve (`diskminimum`, or 0 for a thin target with
   `--thin-ignore-reserve`), counted once per storage for a shared one, per (node, storage) for a local one. Greedy,
   disk after disk, templates last (`template` of their config): the target of the node of the VM with the most room
   that fits the disk, ties broken by name. A disk of unknown size or that fits nowhere is left.
5. **Execution**: the plan is printed, confirmation asked (unless `--force`). One move at a time: node of the VM not
   online anymore: left; lock read again from the node (`PVEVm.current_lock()`): left if locked; `move_disk`; the
   task waited for (`print_task(..., wait=True)`), the cluster read again after the wait. A refused or failed move is
   logged, the next disk goes on. Without `--keep-source`, the source storage is then listed again: a moved disk
   whose source volume is still there is left.
6. **Summary**: printed on stdout at the end (`_print_summary()`), after the errors logged on stderr: the moved disks
   (the planned ones with `--dry-run`) with their count, total size, and size and format on the source and on the
   target (`DiskMove.describe()`), what became of the source volumes, the failed moves, and the disks left by reason.
   Also printed when nothing could be planned but disks are left; not printed when the confirmation is declined.
7. **Exit code**: 1 when a disk to move is left (no target, locked, snapshots, node not online, source volume still
   there) or a move failed; 0 otherwise, including when there is nothing to move, even without target.

## Review of the pull request

Fixed after the Copilot review of PR #127:

- `VM.Config.Disk` (needed by `move_disk`, with `Datastore.AllocateSpace` on the target) added to the role of the
  README.
- A cloud-init drive is told from an ISO image by the `vm-<vmid>-cloudinit` pattern Proxmox uses, not by a substring.
- A target missing from `GET /storage` keeps its reserve with `--thin-ignore-reserve`.
- A shared source is read through a node where it is `available`, not only online.
- A move whose task vanished counts as failed.
- Right before each move, the config of the VM is read again (`PVEVm.read_config()`, which gives the lock too): the
  disk must still name the volume of the plan, and its `digest` is passed to `move_disk`.
- Right before each move, the target must still have room for the disk and its reserve, from the usage read after
  the previous move: this also covers 2 storages on the same file system, which pvecontrol can't tell apart.
- A source storage that can't be listed again at the end makes the command exit 1.

Fixed after a run on enix-proxmox-2, whose token lacked `VM.Config.Disk`: the storage content was empty, the command
found no disk to move and exited 0. The disks are taken from the VM configs since, and the privileges are checked
before the plan.

Fixed after the later Copilot reviews:

- The cluster is read again once the plan is confirmed, before the first move: the confirmation may have waited
  long, a node gone offline or a target filled meanwhile.
- A disk that grew since the plan (its size in the config read right before its move) is left, as `changed`.
- After a move refused by the API (an HTTP 595 when the node goes down), the cluster is read again: the other disks
  of that node are not sent to it.
- A node lost while a move is waited for (`print_task(..., exit_if_lost=False)`) counts the move as failed, the disks
  of the other nodes go on; `print_task` used to exit 1.
- A task whose status is gone from its node is `VANISHED` (`PVETask.refresh()`), it was polled forever.
- A VM of an offline node with no volume in the content is reported, `volumes unknown`, when the user holds neither
  `VM.Config.Disk` on it nor `Datastore.Allocate` on the storage: the content hides its volumes.
- The VM configs are read with `current=1` (`PVEVm.read_config(current=True)`), at plan time and before each move:
  the config `move_disk` works on, without the pending changes of a running VM.
- A cloud-init drive is told by the name of its volume only (`is_cloudinit_volume()`), not by the name of its
  storage.

Not changed:

- The size of an `unusedN` disk, which has no size in the config, comes from the storage content: the full size of a
  raw or qcow2 volume. Only a TPM state left unused is listed below its size (16.5 KiB for 4 MiB), with
  `--include-unused` only.
- `PVECluster.refresh()` reading the HA status needs `Sys.Audit` on `/`, the minimal pvecontrol privilege.

## Implementation

| File | Change |
|------|--------|
| `actions/storage.py` | The `evacuate` command and its helpers |
| `models/vm.py` | `VmDisk`, `parse_size()`, `PVEVm.disks`, `has_snapshots`, `move_disk()` (with `disk_format`), `vm_selected()` (moved from `actions/node.py`) |
| `models/storage.py` | `PVEStorage.free`, `has_content()`, `thin_provisioned()` |
| `models/cluster.py` | `storage_configs` (lazy `GET /storage`), `permissions` (lazy `GET /access/permissions`) and `has_privilege()`, `storage_formats()` (`GET /nodes/{node}/storage?format=1`), `storage` section passed to the cluster config |
| `config.py`, `config_default.yaml` | `storage.diskminimum`, global and per cluster |
| `tests/test_storage_evacuate.py` | Local, shared, full and thin targets, offline node, model tests |
| `tests/testcase.py` | `fake_current_lock()` shared with `test_node_evacuate.py`, `diskminimum` in the test config |
| `README.md`, `AGENTS.md` | `storage evacuate` section, `diskminimum` option |

## Tested on enix-devel-1

With throwaway VMs on `pve-devel-r1az2-2` (PVE 9), through `storage evacuate` itself, then destroyed:

| Case | Result |
|------|--------|
| Template without clone, `local` (dir, qcow2) to `pvelvm` (lvmthin) | Moved, source deleted, the base image becomes `pvelvm:base-9990-disk-0` |
| Template with a linked clone, `pvelvm` (lvmthin) to `local` | Moved, base image deleted: the clone, a thin snapshot, stays valid |
| Template with a qcow2 linked clone on `local`, template alone to `pvelvm` | Copied, "base volume ... is still in use by linked clones", the base image stays on `local`, no more in any config, yet **TASK OK** |
| Same, template and clone together | The clone goes first (templates last), its move frees the base image, the template move deletes it: `local` emptied |
| Running VM (OVMF) with `scsi0`, `efidisk0`, `tpmstate0` on `local` to `pvelvm` | `efidisk0` and `scsi0` moved live; `tpmstate0` accepted by the API, then the task fails: "storage migration failed: cannot move TPM state while VM is running" |
| Same VM stopped | `tpmstate0` moved, source deleted |

So templates are moved like the other VMs, last; a final listing of the source reports the volumes left behind a
`TASK OK`. Also seen:

- `cluster/resources` lags a few seconds behind a new template (`template` 0, empty name): the order is taken from the
  VM config.
- The linked clone volume `local:9992/base-9992-disk-0.qcow2/9993/vm-9993-disk-0.qcow2` is matched with its config.
- A `dir` storage is detected as thin provisioned (`--thin-ignore-reserve`). A qcow2 disk moved to lvmthin becomes
  raw, and stays raw when moved back to a `dir` storage.
- With `--node`, a target storage of another node is no more warned about.
- The TPM state, a raw file on `local`, was listed at 8.5 then 16.5 KiB, its config saying `size=4M`, and took 4 MiB
  on lvmthin: the space of a disk is taken from its config since. The TPM state of a running VM is skipped at plan
  time since.

### `--format`

On pve-devel-r1az2-2, with a throwaway running VM (9995, a 1 GiB raw disk on `pvelvm`), destroyed afterwards:

- `--format qcow2` from `pvelvm` (lvmthin) with `local` and `vgpve` as targets: `vgpve` (`lvm` without
  `snapshot-as-volume-chain`) skipped with a warning, the disk moved live to `local:9995/vm-9995-disk-0.qcow2`
  (`fmt=qcow2` in the task log). `local` being below the reserve, with `--thin-ignore-reserve`.
- `--format qcow2` from `local` to `pvelvm` and `vgpve`: both skipped, no target, exit 1.
- Without `--format`, from `local` back to `pvelvm`: the qcow2 disk became raw, live.
- `move_disk` with `format=qcow2` to `vgpve`, through the API: Proxmox logs "format 'qcow2' is not supported by the
  target storage 'vgpve' - using 'raw' instead" and ends the task OK, hence the target filter.
- `GET /nodes/pve-devel-r1az2-2/storage?format=1` gives `[{"raw": 1}, "raw"]` for `pvelvm` and `vgpve`,
  `[{"qcow2": 1, "subvol": 1, "raw": 1, "vmdk": 1}, "raw"]` for `local`, and with `storage=pvelvm` the newer
  `formats` key too: the target filter reads it since, in place of a table of the formats of each plugin.

## Still to check

- `move_disk` of a cloud-init drive.
- The `delete` refusal on a VM with snapshots, to confirm the `parent` approximation.
- `GET /storage` with a token holding only the pvecontrol minimal privileges.
- `--format vmdk` of a live disk.
- The `formats` key in the list of the storages of a node, without `storage=`: read when there, else `format`.
