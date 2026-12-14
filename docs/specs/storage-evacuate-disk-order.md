# Disk order of storage evacuate: specification

Written on 2026-12-14, for the `fix/storage-evacuate-disk-order` branch. It changes the order of the moves of
`storage evacuate`, specified in `docs/specs/storage-evacuate.md`.

## Context

`storage evacuate` moves the disks of a VM in the order of the keys of its config, as `GET qemu/{vmid}/config`
returns them (`PVEVm.disks`). The API returns the config as a Perl hash serialized to JSON: its key order isn't the
declaration order, and nothing guarantees it (at best a lexical sort, which puts `scsi10` before `scsi2`).

`move_disk` doesn't keep the name of the volume: Proxmox allocates a new one on the target storage, with the first
free name `vm-{vmid}-disk-{N}` (`find_free_diskname`). The order of the moves therefore sets the names on the target.
Moved in a random order, `scsi0` may become `vm-100-disk-1` and `scsi1` `vm-100-disk-0`: a working VM, but confusing
names for whoever reads the storage or debugs a disk later.

Goal: move the disks of a VM in the order of their index within each bus, so that `scsi0` lands on `disk-0`,
`scsi1` on `disk-1`, and so on.

## CLI interface

No new command or option. The order changes in what the command prints: the plan, the `--dry-run` output, the
progress messages and the summary list the disks of a VM in the new order.

## Behavior

1. The disks of one VM to move are sorted by:
   1. their kind, in this fixed order: `ide`, `sata`, `scsi`, `virtio`, `efidisk0`, `tpmstate0`, `unusedN`;
   2. their numeric index within the kind: `scsi2` before `scsi10` (no lexical sort).

   When a VM mixes buses (`virtio0` and `scsi0`), which bus comes first doesn't matter (requested so): the fixed
   order above is taken to keep the output stable. Within one bus, the index order is kept.
   Decided on 2026-12-14: a kind missing from this list (a disk key `models.vm.DISK_KEY` would match after a change
   that forgot the order) doesn't stop the evacuation: its disks go after the others, by name then index, with the
   warning `Disk KEY (VOLID) is of a kind pvecontrol doesn't order, it is moved after the others`.
2. The rest of the order is unchanged: the VMs in vmid order, source entry after source entry for a local storage
   read on several `--node`, the templates last (a stable sort, which keeps the disk order inside each VM).
3. The placement stays greedy, disk after disk, in that new order: the target a disk gets may differ from before,
   since the room left on the targets depends on the disks placed before it.
4. The names on the target are not guaranteed, only made likely. Proxmox takes the first free index on the target
   storage, so `scsi0` gets `disk-0` only when:
   - no volume of the VM already holds `disk-0` there (a disk moved earlier, an orphan volume, another bus);
   - the disks of the VM go to the same target (the placement may split them when space is short);
   - with mixed buses, `virtio0` and `scsi0` can't both be `disk-0`: the bus that comes first in the order above
     takes the lowest indexes.
   - the source and the target don't share their volume names: found on 2026-12-14 on enix-devel-1, an `lvmthin`
     and an `lvm` storage on the same volume group share the LVM names. Proxmox allocates the target volume while
     the source one still exists, then deletes the source: the moved disks take the names the previous moves freed
     (`scsi0` got `disk-6`, `tpmstate0` `disk-0`).

   No check nor warning is added for these cases: the names don't matter to Proxmox.
5. The cloud-init drive (`vm-{vmid}-cloudinit`) doesn't take a `disk-N` name: its place in the order changes nothing.
   `efidisk0` and `tpmstate0` do take one; they come after the bus disks so that `scsi0` / `virtio0` keep `disk-0`.
   The unused disks come last, in index order.

## Out of scope

- Renaming the volumes after the move, or choosing the name of the target volume: `move_disk` has no parameter for it.
- Changing the order of the VMs, of the source entries, or of the templates.
- The disk order of other commands (`node evacuate` and `vm migrate` move whole VMs, Proxmox keeps the names).

## Test plan

### Mocked tests (`src/tests/`)

- A VM whose config lists, in this order, `unused0`, `scsi10`, `virtio0`, `efidisk0`, `scsi1`, `scsi2`, `scsi0`,
  `ide0`, `tpmstate0` (stopped VM, so the TPM state is moved), all on the source storage, with `--include-unused`: the
  `move_disk` calls come in the order `ide0`, `scsi0`, `scsi1`, `scsi2`, `scsi10`, `virtio0`, `efidisk0`,
  `tpmstate0`, `unused0`; the `--dry-run` output lists them in that order.
- Two VMs with shuffled disks: the VMs keep the vmid order, the disks of each one are sorted.
- A VM and a template: the template still comes last, with its disks sorted the same way.
- Every kind of disk `models.vm.DISK_KEY` matches has its place in `DISK_KINDS`.
- A kind missing from `DISK_KINDS` (`nvme2`, `nvme10`, a key without index) is sorted last, by name then index, with
  the warning, without raising.
- Decided on 2026-12-14: the tests of the order live in `src/tests/test_storage_evacuate_order.py`,
  `test_storage_evacuate.py` reaching the 1000 lines pylint allows.
- The existing `storage evacuate` tests still pass.

### Live tests (enix-devel-1)

- A test VM with `scsi0`, `scsi1`, `scsi2` and `virtio0` on one storage, created in a shuffled order:
  `storage evacuate SOURCE -t TARGET --dry-run`, then without `--dry-run` (`--force`). Expected: the plan lists
  `scsi0`, `scsi1`, `scsi2`, `virtio0`; on the target `scsi0` → `vm-ID-disk-0`, `scsi1` → `disk-1`, `scsi2` →
  `disk-2`, `virtio0` → `disk-3` (`qm config`).
- The same with a stopped VM holding `efidisk0` and `tpmstate0`: they get the indexes after the bus disks.
- Run on the PVE version of the test cluster, recorded in the PR description.
