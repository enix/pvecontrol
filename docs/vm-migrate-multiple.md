# Migrating several VMs: specification

Written on 2026-12-08, implemented on the `feat/vm-migrate-multiple` branch.

## Context

Goal: `vm migrate` takes several VMs as source instead of one. Today the command takes exactly one `VMID` and one
`--target NODE`, runs the Proxmox precheck, refuses a locked VM, starts the migration and follows it. It checks
neither the capacity of the target nor asks for a confirmation.

Decided on 2026-12-08: `vm migrate` and `node evacuate` must behave as much alike as possible. Hence:

- the capacity is checked for every migration, a single VM included, with no option to bypass it;
- the targets follow the `node evacuate` logic (optional, several, globs, every online node when none is given);
- the confirmation is always asked, unless `--force`;
- the stopped VMs are skipped unless `--no-skip-stopped`.

Where the two commands differ today, `node evacuate` is aligned too (see
[Aligning node evacuate](#aligning-node-evacuate)).

`node evacuate` already migrates a set of VMs: it selects them with `--filter` / `--exclude` on the `vm list`
columns, places them greedily on targets given as glob patterns against `cpufactor` / `memoryminimum`, prints the
plan, asks for a confirmation, then migrates them one at a time, checking the lock again before each one. The new
`vm migrate` should feel like it and reuse its code, the difference being that its VMs may come from any node.

## Command line

```
pvecontrol vm migrate [VMID|FIRST-LAST...] [--target NODE...]
                      [--filter COLUMN REGEXP]... [--exclude COLUMN REGEXP]... [--no-skip-stopped]
                      [--online] [--dry-run] [--force] [-f | -w]
```

### Selecting the VMs

Three ways, which combine; at least one of `VMID` or `--filter` is required.

1. **VMIDs as arguments**, `nargs=-1`, each one either:
   - a VMID: `vm migrate 100 101 102`;
   - an inclusive range `FIRST-LAST`: `vm migrate 100-110`, the VMs of the cluster whose VMID is in the range.
     The VMIDs of a range that don't exist are not an error, an explicit VMID that doesn't exist is (fatal, before any
     migration). A range with `FIRST > LAST` is a usage error.

   Both mix: `vm migrate 100 105-110 200`. Duplicates are dropped, the order of the arguments is kept, a range in
   ascending VMID order. No comma-separated form: the shell separates the arguments.
2. **`--filter COLUMN REGEXP`** (repeatable, every filter must match), the `filter_option` of `node evacuate`, on the
   `vm list` columns: `vmid`, `name`, `status`, `ha_state`, `lock`, `node`, `cpus`, `maxmem`, `maxdisk`, `tags`.
   For instance `--filter tags k8s --filter node 'pve-[12]'`. Without VMID argument the filters apply to every VM of
   the cluster; with VMID arguments they narrow them down.
3. **`--exclude COLUMN REGEXP`** (repeatable, any match excludes), same as `node evacuate`.

The selection matches on the displayed values (`vm_selected()`), so `pvecontrol vm list --filter ...` with the same
filters previews exactly the VMs the command will consider.

As in `node evacuate`, only the running VMs are migrated by default: `--no-skip-stopped` takes the stopped ones too.
A stopped VM skipped is not an error (exit 0, as in `node evacuate`), but a VM named by its VMID is skipped with a
warning that names `--no-skip-stopped`, where a VM selected by a range or a filter is only logged at debug level:
`vm migrate 100` on a stopped VM must not look like a success that did nothing.

Without any `VMID` nor `--filter`, the command fails with a usage error: no implicit "every VM of the cluster".

### Targets

The same logic as the targets of `node evacuate` (`find_targets()`), given with the same `--target` (`-t`) option:
`node evacuate` took them as arguments, `NODE [TARGET]...`; it takes `--target` too since the arguments of
`vm migrate` are the VMIDs (decided on 2026-12-08, the positional targets are dropped).

- `--target` is optional and repeatable, and takes a glob pattern: `-t pve-2`, `-t 'pve-*' -t gpu-1`. A pattern that
  matches no node is skipped with a warning.
- **No `--target`**: every online node of the cluster is a target.
- In both cases, the nodes that are not online or are in an unavailable HA state (maintenance...) are dropped with a
  warning. No target left is not fatal by itself: the VMs are then reported as having no target.
- A VM is never placed on its own node: its node is left out of the targets for that VM only. A VM whose only target
  is its own node is reported as already there, not as an error.

### Capacity

Every migration is checked against the capacity of its target, a single VM included, with the `node evacuate`
placement (`_place()`): the VM fits a node when the node's allocated memory plus the VM's `maxmem` stays under the
node's memory minus `memoryminimum`, and its allocated CPUs plus the VM's `cpus` stay under its CPUs times
`cpufactor`. The allocations count the running VMs of the node, and grow with each VM placed on it.

The VMs are placed greedily, in selection order: each one goes to the first target it fits. A VM that fits no target
is left out with a warning and makes the command exit 1. With a single target, every VM goes there as long as it
fits.

A target must also have every storage of the VM config (disks, unused disks, cloud-init drive, CD-ROM images, state
of a hibernated VM), local or shared, enabled and `available` in `cluster/resources`: the Proxmox precheck accepts a
storage that is down on the target, and the migration then fails half way (seen on enix-devel-1 on 2026-12-08, a node
whose LVM volume group was missing). Added on 2026-12-08 for `node evacuate` too, checked again before each migration.

There is no option to bypass the check, as in `node evacuate`: a deliberate overcommit goes through the `cpufactor` /
`memoryminimum` of the cluster config.

This changes `vm migrate VMID -t NODE`, which checked nothing: a migration to a node short on memory is now refused
by pvecontrol before reaching Proxmox.

### Execution

- **Plan**: one line per VM, `VMID (name) from SOURCE to TARGET`, then the VMs left out by reason (see below).
- **Confirmation**: always asked once the plan is printed, a single VM included; `--force` skips it. Declining exits
  1. This breaks the scripts calling `vm migrate VMID` today without a terminal: they need `--force`, to be stated in
  the README and the release notes.
- **Sequential migrations**, as in `node evacuate`: before each one, the source node must still be online (cluster
  read again after each migration) and the lock is read again with `current_lock()`. A refused or failed migration is
  logged and the next VM goes on.
- `--online`, `--follow`, `--wait`, `--dry-run` keep their meaning, applied to each VM. `--dry-run` runs the
  Proxmox precheck of each VM of the plan (`GET .../migrate`), so it reports a missing local storage on a target or
  a non migratable device, VM by VM.
- **HA managed VMs**: migrated through the API as today (`hamigrate`); with `--wait` / `--follow` the actual
  migration started by the HA manager is followed, as `print_task()` already does.

### VMs left out

Each one is logged with its reason, and listed again at the end, grouped by reason as `_log_vms_left()` does:

| Reason | Detected |
|---|---|
| not found (explicit VMID) | selection, fatal before any migration |
| source node not online | selection |
| already on its only target | selection, info only, not an error |
| locked | selection, then again right before its migration |
| running, `--online` missing | selection |
| no target with enough capacity | placement |
| source node went offline | during the migrations |

### Exit code

`1` if any VM explicitly or by filter selected is left out (except "already on the target") or a migration was
refused or, waited for, failed; `1` when the confirmation is declined; `0` otherwise. A filter that selects no VM
is a warning and exits `0`, as `node evacuate` on an empty node.

## Aligning node evacuate

What `node evacuate` gains so that both commands behave the same:

- **`--force`**, to skip its confirmation, which it always asks today with no way around it.
- **`--dry-run` reads the lock and runs the Proxmox precheck** of each VM of the plan
  (`PVEVm.migrate(..., dry_run=True)`), as `vm migrate --dry-run` did; `node evacuate --dry-run` only printed the plan.
- Its messages, plan lines and left-out report come from the shared code, so they read the same.

The rest of `node evacuate` is unchanged: `--ha-maintenance` has no counterpart in `vm migrate`, which migrates the HA
managed VMs through the API like the others.

## Implementation notes

- Move `_find_targets()`, `_place()`, `_migrate_plan()`, `_vmids()` and `_log_vms_left()` out of `actions/node.py`
  into a shared module (`actions/migration.py`), and make `_migrate_plan()` check the source node of each VM rather
  than a single `srcnode`; `node evacuate` keeps its behavior and its tests.
- `_find_targets()` excludes the source node: give it an optional source node, `None` for `vm migrate`, and skip,
  per VM, the targets equal to its node in `_place()`.
- `VMID` becomes `click.argument("vmids", nargs=-1)`: click's `auto_envvar_prefix` only applies to options, so no
  environment variable is lost. `--target` becomes `multiple=True` and keeps `PVECONTROL_VM_MIGRATE_TARGET`
  (click splits it on whitespace for a multiple option).
- The VMID range is parsed by a custom click `ParamType`.
- README `vm migrate` section and `--help` updated; tests in `src/tests/test_vm.py` (or a new `test_vm_migrate.py`)
  with `PVEControlTestcase`: several VMIDs, ranges, filters only, filters with VMIDs, no target, several targets,
  a single VM that doesn't fit, stopped VMs with and without `--no-skip-stopped`, a VM on an offline node, a
  locked VM, a declined confirmation, `--force`, `--dry-run`. For `node evacuate`: `--force` and the precheck under
  `--dry-run`.
- Two commits at least, in the same PR: `refactor(node)` to move the shared code out of `node.py` with no change of
  behavior, then `feat(vm)`. No `BREAKING CHANGE:` footer (decided on 2026-12-08): the release is a minor one. The
  commit body and the README still say that a script calling `vm migrate` now needs `--force`.

## Out of scope, possible follow-ups

- **Parallel migrations** (`--parallel N`). Proxmox's `POST /nodes/{node}/migrateall` takes `vms`, `target` and
  `maxworkers`, but it works per source node, to a single target, and gives one task for all: no lock check, no
  capacity placement, no per-VM report. Parallelism, if needed, would be done by pvecontrol over its own plan.
- **VMIDs from stdin** (`vm migrate - -t pve-2`, fed by `vm list -o json | jq`): the filters should cover most uses.
- **Selection by pool or HA rule**: no `pool` column in `vm list` today; adding one would make `--filter pool X`
  work here for free.
- LXC containers, as everywhere else in pvecontrol.
