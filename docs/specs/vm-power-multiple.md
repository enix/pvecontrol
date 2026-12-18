# Start, shut down and stop several VMs: specification

Written on 2026-12-15, for the `feat/vm-power-multiple` branch. It extends `vm start`, `vm shutdown` and `vm stop`
with the VM selection of `vm migrate` (`docs/specs/vm-migrate-multiple.md`) and the waited, batched tasks of
`docs/specs/batch-migrations.md`, on which it builds.

## Context

`vm start`, `vm shutdown` and `vm stop` take a single VMID. Starting the VMs of a tenant after a maintenance, or
shutting down a set of VMs before one, means a shell loop, one confirmation per VM and no control on how many tasks
run at once.

Besides, for a VM managed by HA, these commands don't change the power state themselves. The API answers with a
`hastart` or `hastop` task that only hands the request to the HA manager (source checked on 2026-12-15,
`qemu-server` `src/PVE/API2/Qemu.pm` and `pve-ha-manager` `src/PVE/HA/Resources/PVEVM.pm`):

| Command | API task | HA request | Task the LRM runs afterwards |
|---|---|---|---|
| `vm start` | `hastart` | `ha-manager set vm:ID --state started` | `qmstart` |
| `vm shutdown [--timeout T]` | `hastop` | `ha-manager crm-command stop vm:ID T` (T defaults to 60) | `qmshutdown` with `forceStop` |
| `vm stop` | `hastop` | `ha-manager crm-command stop vm:ID 0` | `qmstop` |

The `hastart` / `hastop` task ends within a second or two. The local resource manager (LRM) of the node of the VM runs
the actual task on its next round, about 10 s later. So `vm start --wait` reports a success today while the VM has
not started yet, and the outcome of the real task is never checked. Proxmox refuses `--overrule-shutdown` on a VM
managed by HA (`Not applicable for HA resources.`).

Goal:
- the 3 commands take several VMs, by VMID, `FIRST-LAST` range and `--filter` / `--exclude`, as `vm migrate`;
- they print the plan and ask for a single confirmation, as `vm migrate`;
- they wait for each task, up to `--batch N` at once, as `vm migrate`;
- for a VM managed by HA, they wait for the task the HA manager runs, and report its result.

## CLI interface

```
pvecontrol vm start    [VMID|FIRST-LAST]... [--filter COLUMN REGEXP]... [--exclude COLUMN REGEXP]...
                       [-b N] [--dry-run] [--force] [-f]
pvecontrol vm shutdown [VMID|FIRST-LAST]... [--filter ...]... [--exclude ...]... [--timeout SECONDS]
                       [-b N] [--dry-run] [--force] [-f]
pvecontrol vm stop     [VMID|FIRST-LAST]... [--filter ...]... [--exclude ...]... [--overrule-shutdown]
                       [-b N] [--dry-run] [--force] [-f]
```

### Selecting the VMs

The same selection as `vm migrate`, with the same code (`VmidRangeType`, `_vms_given()`, `vm_selected()`):

- **The arguments define the scope**: VMIDs and inclusive `FIRST-LAST` ranges, mixed, duplicates dropped, order kept.
  An explicit VMID that doesn't exist is fatal before anything starts, a VMID of a range that doesn't exist is not.
- **`--filter COLUMN REGEXP`** (repeatable, every filter must match) and **`--exclude COLUMN REGEXP`** (repeatable,
  any match excludes) always narrow the scope down, on the `vm list` columns and displayed values: `vm list` with
  the same filters previews the VMs considered. Without argument, the scope is every VM of the cluster.
- **Neither VMID nor `--filter`** is a usage error (exit 2): no implicit "every VM of the cluster", even less for
  `stop`.

`vm_selection_options()` is split: `--filter` / `--exclude` on one side, `--no-skip-stopped` on the other (used by
`vm migrate` and `node evacuate` only). It has no meaning here: the requested state decides which VMs are skipped.

### Options

- `--dry-run`, `--force`, `-f/--follow`: as in `vm migrate`. `--follow` is refused with `--batch` above 1 (usage
  error, exit 2).
- **`-b/--batch N`** (integer >= 1, default 1): the number of tasks running at once, the sliding window of
  `batch.run_tasks()`. `PVECONTROL_VM_START_BATCH`, `PVECONTROL_VM_SHUTDOWN_BATCH`, `PVECONTROL_VM_STOP_BATCH`.
- **Waiting is the default**, as in `vm migrate`: `-w/--wait` is kept, hidden from `--help`, and only logs the
  deprecation warning of `vm migrate`. Without `--wait`, the 3 commands returned as soon as the task started: they
  now always wait for it, the HA task included. No `BREAKING CHANGE`, as decided for `docs/specs/batch-migrations.md`.
- `--timeout SECONDS` (`shutdown`) and `--overrule-shutdown` (`stop`) apply to every VM.
- `--overrule-shutdown` with a VM managed by HA in the selection: that VM is stopped without it, with a warning
  (Proxmox refuses the call with `Not applicable for HA resources.`, checked live). The other VMs keep it.

### Output

- **Plan**: a warning per VM left out while the VMs are selected, then one line per VM,
  `Starting VM 101 (web-1) on pve-1` (`Shutting down`, `Stopping`). The VMs left out are listed again by reason at
  the end, as `vm migrate` does.
- **Confirmation**: a single one once the plan is printed, a single VM included, skipped by `--force`; declining
  exits 1. Unchanged for a single VM: the 3 commands already asked it.
- **`--dry-run`** prints the plan and `Dry run, nothing done`, and exits without asking for confirmation, as the 3
  commands do today: there is no Proxmox precheck to run, unlike a migration.
- **Execution**: the output of `vm migrate`. With `--batch 1`, the start message, the task status, a dot per poll
  (or the log with `--follow`), the final status. With `--batch` above 1, the start message and the final status of
  each task, and the `Running: ...` line every 30 s.
- **Final report**: the VMs left out by reason and the failed ones, as `vm migrate` (`log_vms_left()`).

## Behavior

### Requested state

| Command | Selected | Skipped, already in the requested state | Left out |
|---|---|---|---|
| `start` | `stopped` (hibernated included) | `running`, `paused`, `prelaunch`, `postmigrate` | |
| `shutdown` | `running`, `prelaunch`, `postmigrate` | `stopped` | `paused`, `suspended` |
| `stop` | any status but `stopped` | `stopped` | |

The status is the one of `cluster/resources` (`PVEVm.status`).

A VM skipped because it is already in the requested state is not an error (exit 0). Named by its VMID, it gets a
warning (`VM 101 (web-1) is already running`), as today; selected by a range or a filter, a debug message only, as
the stopped VMs of `vm migrate`. `start` doesn't resume a paused VM: Proxmox answers `VM 101 already running`
(checked live), resuming is out of scope; the warning says `VM 101 (web-1) is already paused, not resumed`.

A paused VM can't be shut down: Proxmox refuses it with an HTTP 500 `VM is paused - cannot shutdown` (checked live).
`shutdown` leaves it out with a warning that names `vm stop`, and exits 1.

A hibernated VM (`suspend --todisk`) is listed `stopped` in `cluster/resources`, with the lock `suspended`, and
`qm start` resumes it from its state volume (checked live). `start` takes it as a stopped VM: the `suspended` lock
doesn't leave it out, unlike the other locks.

### VMs left out

Each one logged with its reason, and listed again at the end:

| Reason | Detected |
|---|---|
| not found (explicit VMID) | selection, fatal before anything starts |
| node not online (`UNKNOWN` status) | selection, then again before its task (cluster read again after each task) |
| locked (`backup`, `snapshot`, `migrate`..., `suspended` except for `start`) | selection, then `current_lock()` right before its task |
| paused (`shutdown` only) | selection |
| in the HA `error` state | selection |
| not in the cluster anymore (deleted meanwhile) | before its task |

Decided on 2026-12-15, after the Greptile review: right before its task, each VM is read again by its VMID from the
cluster read after the previous task, and that object is checked and called. The HA manager, or someone else, may
have moved it to another node while the VMs before it ran: the node and the lock read last are the ones of its new
node.

Proxmox refuses to start or stop a locked VM. A refused call (`ResourceException`) is logged as failed and the next
VM goes on.

The HA manager refuses any request for a VM in the `error` state until it is set to `disabled`: the `hastart` /
`hastop` task fails with `command 'ha-manager set vm:ID --state started' failed: exit code 255` (checked live). The
VM is left out with `is in the HA error state, set it to disabled first (ha resource-set)`, which the task error
doesn't tell.

### VMs managed by HA

Checked live on enix-devel-1 (PVE 9.2.34) on 2026-12-15:

- The API takes the HA path for a VM listed in `cluster/ha/resources` with any state but `ignored`, and answers with a
  `hastart` / `hastop` task that ends OK in about 2 s. A VM in the `ignored` state gets a plain `qmstart` / `qmstop`
  task, waited for as for any VM. On a `disabled` VM, `hastart` sets the requested state to `started`: the VM is
  managed by HA again (Proxmox behavior, the same in the web UI).
- The LRM runs the actual task on its next round, 1 to 15 s later: `qmstart`, `qmshutdown` (with `forceStop` after the
  timeout, ending OK) or `qmstop`, user `root@pam`, same VMID.
- The HA state of the service (`cluster/ha/status/current`) reaches `started` or `stopped` on the next round of the CRM,
  5 to 10 s after the LRM task ended: `starting` before, `request_stop` while stopping.
- When the LRM task fails, it is **not** the end: the HA manager starts the VM again (`max_restart`), then relocates it
  to another node (`qmigrate`, `max_relocate`) and starts it there, then sets the `error` state. With
  `max_restart: 1`, `max_relocate: 1`, 4 `qmstart` and a `qmigrate` ran over 100 s before the `error` state.
- A request sent before the HA state settled (a `shutdown` while the state was still `starting`) is not dropped, unlike
  after a migration.

So the result of a VM managed by HA is its HA state, not the first LRM task. Once the `hastart` / `hastop` task ended
OK, `batch.TaskWatch` polls, every 2 s, the HA state of the service and the LRM tasks of the VM in `cluster/tasks`
(`qmstart`, `qmshutdown`, `qmstop`, and `qmigrate` for a relocation, starting at or after the request), and:

1. **follows each LRM task** in turn, with the dots or the log as any task, and prints its status when it ends. With
   `--batch 1`, a dot per poll is printed while waiting for the HA manager too, so that the wait isn't silent;
2. **succeeds** once the HA state is the one requested (`started` for `start`, `stopped` for `shutdown` and `stop`),
   no LRM task of the VM running. A failed LRM task before that (the HA manager tried again) is logged as a warning;
3. **fails** once the HA state is `error`: `The HA manager couldn't start vm:101, it is in the error state`
   (`stop` for `shutdown` and `stop`);
4. **fails** when, for `HA_TASK_START_TIMEOUT` (120 s), no LRM task of the VM runs and its HA state shows neither
   the result nor that the HA manager took the request: `The HA manager didn't act on the request UPID, the HA state
   of vm:101 is stopped`. Decided on 2026-12-15, after the review: while the HA state shows the request taken
   (`starting`, `request_start`, `request_start_balance`, `migrate`, `relocate`, `recovery`, `fence` for a
   start, `request_stop`, `stopping`
   for a stop), the timeout doesn't run. The LRM runs at most `max_workers` tasks at once on a node: with a large
   `--batch`, a task the HA manager took waits for the others, a shutdown up to its `--timeout`.

When the HA state is the one requested, the VM succeeds even if the last task followed failed (the HA manager tried
again, its task not listed yet): the result is the HA state.

There is no overall timeout while LRM tasks run: a shutdown lasts up to its `--timeout`, a start that the HA manager
retries and relocates several minutes. Ctrl-C is the way out, as for any task.

`HA_MIGRATION_START_TIMEOUT` becomes `HA_TASK_START_TIMEOUT`, shared with the migrations.

The LRM runs at most `max_workers` tasks at once on a node (`datacenter.cfg`, 4 by default): with a large `--batch`
on VMs managed by HA, some tasks start late, as documented for `vm migrate --batch`.

`--overrule-shutdown` applies to the VMs taking the HA path (any HA state but `ignored`) per the rule of "Options".

### Order

The VMs are handled in selection order: arguments first, in the given order, a range in ascending VMID order, every VM
of the cluster in ascending VMID order without argument. The `startup` setting of the VMs (`order=`, `up=`,
`down=`) is not used, see "Out of scope".

### Interruption

Ctrl-C as in `vm migrate` (`batch.run_tasks()`, `docs/specs/batch-migrations.md`): the first one starts no new task
(checked by the start callback right before its API call, `stop_requested()`) and exits 130 after the current poll,
listing the UPIDs of the tasks still running; a second one exits at once, while an API call hangs. Between 2 tasks of
the HA manager, the UPID listed is the one of the hastart / hastop request, as `vm migrate` lists the hamigrate request
before the HA manager started its task.

### Exit code

`1` if a VM selected is left out (not found, node offline, locked), a call is refused, a task failed or its result is
unknown (task vanished, HA task never started), or the confirmation is declined; `2` on a usage error; `0` otherwise.
A selection with no VM to act on (all already in the requested state, or a filter matching nothing) exits `0` with
`No VM to start` (`shut down`, `stop`).

## Out of scope

- The `startup` order and delays of the VMs, and the per-node bulk endpoints `nodes/{node}/startall` / `stopall`
  that use them: they work node by node and on the `onboot` VMs only by default. A later `--startup-order` could sort
  the plan.
- `vm reboot`, `vm suspend`, `vm resume`: not existing commands today.
- LXC containers, as everywhere.
- Reading VMIDs from stdin.
- `task get --wait` / `--follow` on a `hastart` / `hastop` task: it keeps waiting for that task only, as today.
- Resuming a paused VM.

## Test plan

### Mocked tests (`src/tests/`)

With `PVEControlTestcase`, as the `vm migrate` tests:

- selection: several VMIDs, ranges, a missing explicit VMID (exit 1, no call), filters only, filters narrowing
  VMIDs, `--exclude`, neither VMID nor filter (exit 2);
- requested state: a running VM named for `start` (warning, exit 0), selected by filter (debug only), a stopped VM
  for `stop` / `shutdown`, a paused VM stopped;
- plan and confirmation: one confirmation for several VMs, declined (exit 1, no call), `--force`, `--dry-run` (no
  call, no confirmation);
- left out: VM on an offline node (no call reaches the node, as `test_offline_node.py`), locked VM at selection,
  lock appearing before the task (`current_lock()`), refused call, failed task (exit 1, next VM goes on);
- `--batch 2` with 3 VMs (never more than 2 tasks running), `--follow` with `--batch 2` (exit 2), `--wait` deprecated
  warning;
- options passed: `--timeout` to every shutdown, `--overrule-shutdown` to every stop but the HA one (warning);
- HA: `hastart` then `qmstart` then the `started` state (exit 0), `hastop` then `qmshutdown` / `qmstop` then
  `stopped`, a failed `qmstart` retried OK (warning, exit 0), retries ending in the `error` state (exit 1), no LRM
  task within the timeout (exit 1, mocked clock), the `ignored` state (plain task), a VM in the `error` state left
  out, `--overrule-shutdown` dropped for the HA VM only;
- requested state: a paused VM left out by `shutdown` (exit 1), stopped by `stop`; a hibernated VM (`stopped`, lock
  `suspended`) started, left out by nothing else;
- Ctrl-C with a real `os.kill(os.getpid(), signal.SIGINT)`: no new task, exit 130 on the second one.

### Live tests (enix-devel-1 only)

On PVE 9.x, with disposable test VMs (linked clones, one managed by HA):

- `vm start 8101-8103 --exclude name ...`, `vm shutdown --filter tags pvecontrol-test --timeout 30 -b 2`, `vm stop`
  of 3 VMs, each confirmed once, then `--dry-run` and a declined confirmation;
- the VM managed by HA: `vm start`, `vm shutdown`, `vm stop`, with `--follow` and with `-b 2`: the LRM task is
  followed and the command ends with the HA state;
- the HA VM with an unsupported CPU (`x86-64-v3` on the devel nodes): the retries, the `error` state, exit 1; then
  `vm start` on it, left out;
- the HA VM in the `ignored` and `disabled` states, with `--overrule-shutdown`;
- a hibernated VM started, a paused VM shut down (left out) and stopped;
- a VM locked by a snapshot, a non HA start that fails, Ctrl-C during `-b 2`.

The PR lists the commands run, the PVE version and the results.
