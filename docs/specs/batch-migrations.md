# Waited and batched migrations: specification

Written on 2026-12-14, for the `feat/batch-migrations` branch. It changes how `node evacuate` and `vm migrate`
(`docs/specs/vm-migrate-multiple.md`) and `storage evacuate` (`docs/specs/storage-evacuate.md`) run their tasks.

## Context

`node evacuate` and `vm migrate` start the migrations of their plan one after the other. Without `--wait` or
`--follow`, they don't wait for a migration to end before starting the next one: every migration of the plan starts
within a few seconds. Proxmox VE has no queue for migrations, so they all run in parallel: the network links and the
source node are saturated, the RAM of the running VMs is copied slower than it changes, the migrations time out or
fail, and the plan, computed for migrations one after the other (the room a VM leaves on its node is reused by the
next ones), may overcommit a target while several VMs land on it at once. It is the default, and too dangerous to be.

`storage evacuate` already waits for each disk move (Proxmox locks a VM during the move of one of its disks), one
move at a time, with no way to run a few at once when the storages and the network can take it.

Goal:
- the 3 commands wait for each task by default: `--wait` becomes the behavior, not an option;
- a `--batch N` option runs up to N tasks at once, never more, for the 3 commands.

Decided on 2026-12-14: no `BREAKING CHANGE`. The scripts keep working (`--wait` is still accepted), the change
ships as a `feat` (minor version).

## CLI interface

### `node evacuate` and `vm migrate`

- **Waiting is the default.** Each migration is waited for before the next one starts, as `--wait` does today:
  waiting for a VM managed by HA includes the `qmigrate` task of the HA manager and the end of its `migrate` state.
- **`-w/--wait`** is kept, hidden from `--help`, and does nothing but log the warning
  `--wait is the default, the option is deprecated and will be removed`: the existing scripts keep working.
- **No mode starts every migration without waiting anymore.** The closest is a large `--batch`.
- **`-b/--batch N`** (integer >= 1, default 1): the number of migrations running at once. When one ends, the next one
  of the plan starts (a sliding window, not batches of N waited for together). Read from
  `PVECONTROL_NODE_EVACUATE_BATCH` / `PVECONTROL_VM_MIGRATE_BATCH` like any option (`auto_envvar_prefix`).
- **`-f/--follow`** keeps printing the log of each migration as it runs. It is refused with `--batch` above 1 (Click
  usage error, exit 2): the logs of several tasks would interleave.

### `storage evacuate`

- Already waits for each move: no `--wait` option is added.
- **`-b/--batch N`** (integer >= 1, default 1): the number of disk moves running at once, with the same sliding
  window. `PVECONTROL_STORAGE_EVACUATE_BATCH`.
- `-f/--follow` is refused with `--batch` above 1, as above.

### Output

- With `--batch 1` (the default), the output is the one of today's `--wait` / `--follow`: the start message, the
  task status, the dots of the wait (or the log), the final status. Decided on 2026-12-15: a dot every 2 s, the poll
  interval, instead of every second.
- With `--batch` above 1, no dots nor log: each task prints its start message when it starts (unchanged:
  `Migrate VM: 101 / web-1 from pve-1 to pve-2`, `Move disk scsi0 of VM 101 ...`) and its status table when it ends,
  in the order they end. While tasks run, a line on stderr every 30 s lists the ones running
  (`Running: VM 101 (pve-1 -> pve-2), VM 102 (pve-1 -> pve-3)`), so that a long wait isn't silent.
- The final report (VMs left out, failed migrations, `storage evacuate` summary) and the exit codes are unchanged.
  Since every migration is now waited for, a failed migration always counts as failed and makes the command exit 1:
  without `--wait`, it went unnoticed before.

## Behavior

### Common to the 3 commands

1. The plan, the confirmation and `--dry-run` are unchanged. `--dry-run` starts no task, and shows the plan of the
   `--batch` given: with `vm migrate` above 1, it may differ from the one of `--batch 1` (see 6).
   Decided on 2026-12-14: this replaces "`--batch` doesn't change its output", found wrong in review.
2. A task starts when fewer than N tasks run. Right before it starts, the checks done today before each task run
   against the cluster read again when the last task ended (source node online, storages of the VM available on the
   target, current lock, `storage evacuate` room on the target and current VM config). A task left out by a check
   frees its slot for the next one at once.
3. While tasks run, their status is polled every 2 s (one `status` call per running task, on its node). When a task
   ends, the cluster is read again (`refresh()`, as after each task today), then the next tasks start.
   Decided on 2026-12-15: `--batch 1` and above go through the same code (the `--batch 1` output above is printed
   by the same poll), the waits of `print_task()` are not used anymore by these 3 commands.
4. A failure (refused by Proxmox, task failed, lost because its node went offline, vanished) fails that task only:
   the others go on, as today. A vanished migration task counted as a success before: it now fails the VM, as it
   already failed the disk in `storage evacuate`. A task lost frees its slot, though it may still run in Proxmox (a
   node that stopped answering): N may then be exceeded, as 1 could be before.
   An error of the API while a running task is polled (reading `cluster/tasks` or the HA status, for instance) is
   logged as a warning and the task is polled again, the HA timeouts still apply.
   Decided on 2026-12-15, found in review: this holds for every `--batch`, and for the status and the log of the
   task too, which a timeout or an HTTP error made lost or vanished at once before. On an error reading the task
   from its node, the cluster is read again: a node not online anymore loses the task at once (no call to it); a node
   still online is asked again on the next poll, and the task is lost once its node didn't answer for 120 s; a node
   that answers an error all along lost its status: the task vanished. An error reading the log of a followed task
   stops following its log only. An error reading the cluster again after a task ended leaves the state read last.
5. Ctrl-C stops starting tasks. The ones running go on in Proxmox: pvecontrol doesn't stop them, logs
   `Interrupted, these tasks still run in Proxmox: UPID...` (follow them with `task get UPID --follow`) and exits 130.
   Without a running task, it exits 130 as any other command.
   Decided on 2026-12-14: pvecontrol handles SIGINT itself (`sys.exit(130)`, set by the `pvecontrol` group), so the
   tasks running take their own handler. A first Ctrl-C while waiting for the tasks stops at once; while a task is
   being started (between the API call and its UPID), it stops right after, the task listed with the others. A
   second Ctrl-C exits 130 at once, for an API call that hangs. For a VM managed by HA, the UPID listed is the one of
   the `qmigrate` task of the HA manager once it started, the `hamigrate` request before.
   Decided on 2026-12-15, found in review: the handler only records the first Ctrl-C, checked before each start and
   after each poll (within 2 s): raised anywhere, it could land in a `logging` call, which swallows it. A task whose
   wait is over (an HA migration waiting for the HA manager to record its end) is not listed. A Ctrl-C during the
   checks before a task starts (its lock, its config) doesn't start it: they check it right before the API call.

### `node evacuate` and `vm migrate`

6. **Placement with `--batch` above 1.** Today, the room a running VM leaves on its source node is reused by the next
   VMs of the plan, since the migrations run one after the other. With several migrations at once, a VM may start
   before the one that frees its room ends: with `--batch` above 1, the room freed on a source node is not reused by
   the plan (the source keeps the allocations of the VMs that leave it). A plan may then leave out a VM that
   `--batch 1` would have placed. For `node evacuate`, the source node is never a target: nothing changes.
7. **VMs managed by HA.** A slot is held from the `hamigrate` request until the HA manager has recorded the end of
   the migration, as `--wait` does today (start of the `qmigrate` task within 120 s, end of the `migrate` state
   within 60 s). The HA manager runs at most `max_workers` (the `datacenter.cfg` setting, 4 by default) tasks per
   node: with a larger `--batch`, its own queue delays the start of the `qmigrate` tasks, and one that doesn't start
   within the 120 s counts as failed, as today. The `--batch` help says so.
8. **`node evacuate --ha-maintenance`**: the drain by the HA manager is unchanged; `--batch` applies to the
   migrations of the VMs not managed by HA, planned after the drain.

### `storage evacuate`

9. **Never two moves of the same VM at once**: Proxmox locks a VM during a move. A move whose VM has a move running
   waits, and the next move of the plan for another VM takes the slot: the plan order is kept within each VM (the
   disk order of `docs/specs/storage-evacuate-disk-order.md`), not across VMs. Decided on 2026-12-15, found in
   review: a move waiting (for room, see 11) holds the next moves of its VM too, which would take its name on the
   target.
10. **Templates last**: the moves of the templates start once every other move has ended, since a linked clone moved
   after its base image would keep a reference to the old base image.
11. **Room on the targets**: the room check before each move (`_target_has_room()`) also counts the full size of the
    moves running to the same target storage: the storage usage read during a move doesn't hold the space it will
    take yet.
    Decided on 2026-12-14: on a thick or preallocated storage, the usage read again during a move already holds its
    volume, which the check would count twice. A move that doesn't fit while moves to its target run is not left
    out: it waits for them to end (the moves to other targets take the slot), then is checked on the usage alone, as
    `--batch 1` does.
12. The source volumes still there are checked once every move has ended, as today.

## Out of scope

- A limit per node or per target (at most N migrations from or to one node): one global limit only.
- Reading the `max_workers` setting of the cluster to bound `--batch`.
- Changing the other commands that start a task (`vm start`, `vm shutdown`, `vm stop`, `vm restore`, `task get`):
  they keep `--wait` / `--follow` as options.
- Bandwidth limits (`bwlimit`) of migrations and moves.
- Following the logs of several tasks at once.

## Test plan

### Mocked tests (`src/tests/`)

- `node evacuate` and `vm migrate` without option wait for each migration: the next `migrate` call happens after
  the status of the previous task reads `stopped`.
- `-w` / `--wait` still accepted, with the deprecation warning, same behavior.
- `--batch 2` with 3 VMs: 2 `migrate` calls before the first task ends, the third after; exit code 1 when one fails,
  the others still migrated.
- `--batch 2 --follow` refused (exit 2), for the 3 commands; `--batch 0` refused.
- Placement with `--batch 2` doesn't reuse the room freed on a source node, `--batch 1` does (`vm migrate` between
  nodes).
- An HA-managed VM under `--batch 2` holds its slot until its `qmigrate` task ends and its HA state leaves `migrate`.
- A source node going offline while 2 migrations run: the running ones are lost (failed), the VMs left on that node
  are reported, no call reaches the node (`test_offline_node.py` style).
- `storage evacuate --batch 2`: 2 disks of one VM never move at once, the move of another VM takes the slot; the
  templates start after every other move ended; a move left out by the room check when a running move to the same
  target holds the space.
- Ctrl-C through the `pvecontrol` group (a real SIGINT, its handler set) with tasks running: the UPIDs are logged,
  exit 130, no new task started; during the start of a task, that task listed too; a second SIGINT exits at once.
- `--dry-run --batch 3`: no task started.
- `storage evacuate --batch 2` to a thick target whose usage holds the running move: the next move waits, then
  moves, nothing left out.
- A vanished migration task fails the VM. An API error during a poll is retried.

### Live tests (enix-devel-1, PVE 9.x)

- `vm migrate` of 3 running VMs without option: one after the other, exit 0.
- `vm migrate` of 3 VMs with `--batch 2`: 2 at once in `task list`, then the third.
- `node evacuate NODE --online --batch 2`, including an HA-managed VM; then back with `vm migrate`.
- `node evacuate --batch 2 --follow`: refused.
- `storage evacuate STORAGE -t TARGET --batch 2` on a storage holding a VM with 2 disks and a template with a linked
  clone: the 2 disks of the VM one after the other, the template last.
- Ctrl-C during a `--batch 2` migration: the UPIDs are logged, the tasks end in Proxmox.
