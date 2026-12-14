# AGENTS.md

Guidance for AI coding agents (Claude Code, and any tool reading `AGENTS.md`) working in this repository.

## Project Overview

`pvecontrol` is a Python CLI that manages Proxmox VE clusters through the HTTP API only, via [proxmoxer](https://pypi.org/project/proxmoxer/). It exists for teams operating several clusters with many hypervisors and covers what the web UI and `qm`/`pvesh` make tedious:

- **Inventory** across all nodes: `vm`, `node`, `storage`, `task`, `user`, `group`, `acl` each have a `list` subcommand with sorting, regex filters and 5 output formats (`text`, `json`, `csv`, `yaml`, `md`).
- **Operations**: `vm migrate` (each migration waited for, `-b/--batch N` at once, several VMs by VMID, `FIRST-LAST` range and `--filter`, from any node, placed and migrated by the same code as `node evacuate`), `vm restore`, `crs show` / `crs set` (HA Cluster Resource Scheduler settings, a read-modify-write of the `crs` property string of `cluster/options`, model in `models/crs.py`), `ha status` / `ha maintenance-enable` / `ha maintenance-disable` / `ha arm` / `ha disarm` (HA manager node states, node maintenance mode through `PUT nodes/{node}/maintenance` (pve-manager >= 9.2.33 on the node), cluster-wide HA disarm, in `actions/ha.py`), `ha resource-list|add|set|remove` / `ha rule-list|add|set|remove` (HA resources and node/resource affinity rules, models in `models/ha.py`, commands in `actions/ha_config.py`; the API refuses a conflicting rule without telling why, `models.ha.rule_conflicts()` checks the common cases first), `node evacuate` (drain a node, each migration waited for, `-b/--batch N` at once (`batch.py`, shared by the 3 evacuate / migrate commands), picking targets (`-t/--target`, repeatable globs, as `vm migrate`) that respect the `cpufactor` overcommit ratio and the `memoryminimum` host reserve; `--filter` / `--exclude` select the VMs on the `vm list` columns, `--ha-maintenance` enables the node HA maintenance mode and waits for the drain before placing the VMs not managed by HA; the target selection, capacity placement, migrations and report live in `actions/migration.py`, shared with `vm migrate`: keep both commands alike), `storage evacuate` (move the disks of the VMs off a storage with `move_disk`, each move waited for, `-b/--batch N` at once, to the `-t/--target` storages (repeatable globs, the targets of the 3 evacuate / migrate commands share `cli.target_option()`), live for running VMs, to storages of the same kind (local or shared) keeping the `diskminimum` reserve of the `storage:` config free (`--thin-ignore-reserve` drops it on thin provisioned targets, `PVEStorage.thin_provisioned()` reads the `/storage` config, `PVECluster.storage_configs`); the disks come from the VM configs, the storage content leaving out the volumes of the VMs the user lacks `VM.Config.Disk` on, which is checked first with `PVECluster.has_privilege()` (`/access/permissions`); `--ignore-kind` lifts the local / shared match, `--format` sets the format of the moved disks and keeps the targets that store it (`PVECluster.storage_formats()`, `GET /nodes/{node}/storage?format=1`), `--node` is mandatory for a local storage, `--include-unused` moves the `unusedN` disks, `--include-cloudinit` the cloud-init drives (left by default), the volumes no VM config references are only reported), `task get` with `--follow` / `--wait`.
- **Audit**: `sanitycheck` (9 checks, exit code 1 on any CRITICAL) and `report` (a Markdown cluster report that aggregates everything, including the sanity checks).

Licensed under GPL-3.0-or-later (`LICENSE`, `license_expression` in `setup.cfg`). Published on PyPI, released automatically by python-semantic-release from `main`.

### Scope and support policy

- **Qemu VMs only.** LXC containers are deliberately ignored everywhere (only `type == "qemu"` resources are read, including for capacity computations). This is a known, accepted limitation. Do not add LXC support unless asked.
- **Only Proxmox VE versions still supported upstream** are targeted (see <https://endoflife.date/proxmox-ve>). Code for EOL versions may keep working but is not maintained: do not add compatibility shims for them. Today that means 9.x is the primary target; the PVE 8 code paths (for example the pre-9.1 `cluster/ha/groups` API) are legacy.


## Development setup

The team works from a virtualenv named `.env` at the root of the main checkout:

```shell
python3 -m venv .env
source .env/bin/activate
pip install -r requirements.txt -r requirements-dev.txt -e .
```

`requirements.lock.txt` pins the runtime closure to exact versions, for a reproducible install and for GitHub's dependency graph (Dependabot, which cannot resolve transitive pip dependencies without it). Regenerate it with `pip-compile --strip-extras --output-file=requirements.lock.txt requirements.txt` after touching `requirements.txt`. Dev dependencies have no lock: they are unpinned in `requirements-dev.txt`, which is what CI installs.

Security floors (`urllib3>=`, `requests>=`) live in `requirements.txt` because `setup.cfg` reads `install_requires` from it: the lock protects nobody downstream, only the floors ship in the package metadata.

Python 3.10 to 3.15 are supported (CI matrix). In a **git worktree**, the `-e .` install still points at the main checkout's `src/`, so run tests with `PYTHONPATH=src` or reinstall in editable mode from the worktree.

```shell
pytest                 # whole suite, ~1 s, HTTP is mocked (no cluster needed)
pytest src/tests/test_cluster.py
black . --check --diff # line length 120
pylint src/            # max line length 150, see disabled checks in pyproject.toml
```

CI runs black, pylint and pytest on every PR. All three must pass. There is no Proxmox instance in CI: live tests run on a test cluster, never a production one (see the "Ready for review checklist" below).

## Architecture

Four layers, top to bottom. Each command builds a `PVECluster` from the config, then works on model objects.

**1. CLI entry point**: `src/pvecontrol/__init__.py`
- `pvecontrol` is a Click group with the custom class `IgnoreRequiredForHelp`. It walks down to the leaf command (`get_leaf_command`) so `--help` works without `--cluster` (the "help only" state lives in `ctx.meta`, never on the shared group), and flattens `node list`, `vm migrate`, etc. into a single "Commands" listing.
- Global options: `-d/--debug`, `-o/--output`, `-c/--cluster`, `--config`, `--unicode/--no-unicode`, `--color/--no-color`. `main()` sets `auto_envvar_prefix="PVECONTROL"`: every option is read from `PVECONTROL_<COMMAND>_<PARAM NAME>` (`PVECONTROL_CLUSTER`, `PVECONTROL_VM_LIST_SORT_BY`). An explicit `envvar=` is not prefixed and is read first, so the global options give their full name (`envvar="PVECONTROL_CLUSTER"`, `envvar="PVECONTROL_CONFIG"`): a short `envvar="CLUSTER"` would read the unprefixed `CLUSTER`.
- Cluster autodetection: without `-c`, exactly 1 configured cluster is picked automatically; 0 or several is a fatal error.
- Parsed globals land in `ctx.obj["args"]` (a `SimpleNamespace` with `output`, `cluster`, `unicode`, `color`, `config_file`). Subcommands read them from there.

**2. Actions**: `src/pvecontrol/actions/`, 1 module per resource, re-exported by `actions/__init__.py`.
- Read-only resources (`acl`, `group`, `user`, `storage`, `task`) are 15-line modules: a `click.group` with `cls=ResourceGroup` from `cli.py`, which auto-generates the `list` subcommand from a `COLUMNS` list, a default sort key and a callback returning the objects.
- `cli.py` also holds the shared option decorators: `with_table_options` (`--columns`, `--filter COL REGEX`, `--sort-by`), `filter_option` (a repeatable `COLUMN REGEXP` option, matched with `utils.format_row()` + `utils.match_filters()` so that every command filters on the displayed values), `task_related_command` (`-f/--follow`, `-w/--wait`), `migration_related_command` (`--online`, `--dry-run`, `--force`, `-f/--follow`, `-b/--batch` and a hidden, deprecated `-w/--wait`), `batch_option()` and `check_batch_follow()` (`--follow` refused with `--batch` above 1), shared with `storage evacuate`.
- `report.py` is the largest action: `_build_report_data()` gathers plain dicts, `_render_report()` turns them into Markdown sections. Keep that split when adding a section.

**3. Models**: `src/pvecontrol/models/`, thin wrappers over API dicts.
- `PVECluster` is the root. `__init__` calls `version`, `cluster/status`, `cluster/resources`, then builds one `PVENode` per node resource (each node fetches its own `nodes/{node}/version`) and the `PVEStorage` list. Everything else (`ha`, `tasks`, `backups`, `backup_jobs`, `users`, `groups`, `acls`) is a lazy property cached in a `_xxx = None` attribute. `refresh()` rebuilds status, tasks and HA.
- `PVECluster.create_from_config(name)` is the only place that reads config and authenticates. Actions call it once at the start.
- `PVENode` builds its `PVEVm` list from `cluster/resources` (VMs of a node that is not online get the `UNKNOWN` status) and computes `allocatedcpu` / `allocatedmem` from **running** VMs only. `actions/migration.place()` mutates these counters while planning placements, freeing those of the source node of a running VM placed.
- `PVEVm.config` lazily fetches `qemu/{vmid}/config` (1 API call per VM, cached on the object). Sanity checks rely on it heavily.
- `PVEStorage`: 1 object per (node, storage) pair as returned by `cluster/resources`. `get_grouped_list()` merges shared storages by name, represented by the entry of an online node when there is one; `get_flattened_grouped_list()` turns each group into a plain dict (public fields, `id`, `nodes` joined as a string, `usage`) for `storage list` and `report`, without touching the objects.
- `PVETask` decodes the UPID locally. Listed tasks take their status from their `cluster/tasks` entry, which holds `endtime` and the exit status (the per-node status endpoint gives no `endtime`). `PVECluster.get_task(upid)` fetches one task from its node instead, as `--follow` / `--wait` do with `refresh()`: a task whose status file vanished on the node is `VANISHED`, not an error.
- `PVEUser`, `PVEGroup`, `PVEAcl` validate in `__init__` (`ValueError`) and normalize comma-separated API fields into lists. Each model module exposes a `COLUMNS` list consumed by the `list` command.
- The `ha` property handles both APIs: `cluster/ha/rules` on PVE >= 9.1, `cluster/ha/groups` before.

**4. Config and output**
- `config.py` uses [confuse](https://confuse.readthedocs.io/): the packaged `config_default.yaml` is the base, `~/.config/pvecontrol/config.yaml` is layered on top. `configtemplate` is the schema. `list_clusters()` and `set_config(name)` (case-insensitive match, merges global `node:` / `vm:` / `storage:` defaults into the cluster) are the 2 entry points.
- `utils.py`: `render_output()` / `print_output()` build a `prettytable` and emit the requested format. Keys listed in `NATURALSIZE_KEYS` are humanized automatically. `run_auth_commands()` turns a cluster config into proxmoxer kwargs and implements the `$(command)` substitution for `user`, `password`, `token_name`, `token_value` and `proxy_certificate`. `print_task()` implements `--follow` / `--wait`.

**Sanity checks**: `src/pvecontrol/sanitycheck/`
- `checks.py`: abstract `Check` (class attributes `id`, `type`, `name`; implement `run()` and call `self.add_messages(CheckMessage(CheckCode.X, text))`). A check's status is its worst message; `CRIT` anywhere makes the command exit 1.
- `tests/`: 1 module per theme, registered by `id` in `DEFAULT_CHECKS` in `tests/__init__.py`. Adding a check means: subclass `Check`, set the 3 class attributes, add it to that dict. It then appears in `sanitycheck` argument completion and in `report`.
- `sanitychecks.py`: `SanityCheck` runs the selected checks and renders them grouped by `CheckType`.

## Tests

`src/tests/`, pytest with `unittest.TestCase` classes and the `responses` library. No network, no cluster.

- Fixtures in `src/tests/fixtures/api.py` fake the Proxmox API (`fake_node`, `fake_vm`, `fake_storage_resource`, `fake_backup_job`, `fake_ha_rule`, `fake_user`, ...) and build a route table with `generate_routes()`. They simulate PVE 9.1.4.
- `src/tests/testcase.py`: `PVEEmptyClusterTestcase` (auth mocked, base routes only) and `PVEControlTestcase` (3 nodes, 5 VMs, an `s3` storage, backups). Extend them through the hooks, never by overriding `setUp`: `_build_fixtures()` to set `self.nodes`, `self.vms`, `self.users`, ... before the route table is built; `_register_routes()` for extra routes; `_cluster_config()` for `cpufactor` / `memoryminimum` / `max_last_backup` / `diskminimum`; `_post_setup()` runs once `self.cluster` exists, with the response mock still active.
- Pure model tests (`test_user.py`, `test_group.py`, `test_acl.py`, `test_backup_job.py`) need no cluster.

## Development workflow

- **Spec first**: every new feature (`feat`), and any change of a behavior the user can see, starts with its specification. No code, test or refactoring for it is written before the spec exists in `docs/specs/`: when asked to implement such a change and it has none, write the spec first and get it approved (see "Spec approved before code" below) before any code. Read-only exploration (reading the code, the Proxmox documentation and sources, read-only API calls on a test cluster) is allowed before and while writing the spec.
- **Where specs live**: every specification, study or implementation plan goes in `docs/specs/<kebab-description>.md`, not at the root of `docs/` or anywhere else. There is one spec per feature, named after the description of its first branch (`feat/vm-migrate-multiple` → `docs/specs/vm-migrate-multiple.md`); the later phases of the same feature (one PR per phase) update it. A later feature that changes the same commands writes its own spec and refers to the older one: a spec is the record of its feature, it isn't rewritten afterwards. A new spec opens with a `# <Title>: specification` heading and a `Written on YYYY-MM-DD, ...` line, and holds at least these sections: context, CLI interface (commands, options, output), behavior and edge cases, out of scope, test plan (mocked tests and live tests). The specs written before these rules keep their own format: don't take them as a model. A spec is committed on the feature branch with the code. Update it when a decision changes during the work (`Decided on YYYY-MM-DD: ...`), and refer to another spec by its repository-relative path in backticks (`docs/specs/<other-feature>.md`), not by a Markdown link.
- **Spec approved before code**: once the spec is written, stop and ask the user to review it. The code starts only after the user explicitly approves the spec; a request to implement the feature is not an approval of a spec the user has not seen. When the user asks for changes, update the spec and ask again. A decision that changes the spec during the work goes back through the same approval before the code follows it.
- **Fixes start with a regression test**: a `fix` that restores the documented or intended behavior needs no spec, but it starts with a pytest test that reproduces the bug and fails; then the fix, which makes it pass. A fix that changes a documented behavior (new output, new exit code, new default) is a behavior change: it needs a spec, as above.
- **Tests ship with the code**: every `feat` and `fix` comes with its mocked tests (`src/tests/`) in the same PR.
- **Docs ship with the code**: the same PR updates the README for any change the user can see, and `AGENTS.md` when a command, option, architecture detail or gotcha it documents changes (the command list of the Project Overview included). Never edit `CHANGELOG.md` by hand: semantic-release generates it.
- **One subject per PR**: don't mix unrelated changes in a branch. A large refactor goes one branch and one PR per phase.
- **Draft PRs**: every PR is opened as a draft (`gh pr create --draft`), and marked ready for review (`gh pr ready`) only once every item of the checklist below holds.
- **Ready for review checklist**:
  - CI is green (black, pylint, pytest).
  - The code was reviewed by an agent other than the one that did the work: a separate agent or session that did not write the code and starts without its context (a fresh subagent, `/code-review`, another model), never the authoring agent reviewing its own changes. The findings are fixed, or answered when they are wrong; a change pushed after the review goes through a new one.
  - The change was tested for real on a Proxmox test cluster, never a production one: the mocked suite and CI don't replace it. Run the commands the PR adds or changes, including the failure paths that can be reproduced; when the agent can't reach a test cluster, it asks the user to run them. The PR description lists what was run, on which PVE version, and the result.
  - The spec in `docs/specs/` matches the final code.
  - The README and `AGENTS.md` are up to date.
- **Agent limits**: an agent never merges a PR, never pushes to `main`, and never triggers a release.

## Conventions

- **Commits** follow the Angular convention (`type(scope): subject`) because releases and the CHANGELOG are generated from them. Allowed types: `build`, `chore`, `ci`, `docs`, `feat`, `fix`, `perf`, `style`, `refactor`, `test`. `feat` bumps minor, `fix` / `perf` bump patch.
- **Branches**: `<type>/<kebab-description>` with the same types (`feat/vm-lock`, `docs/claude-md`).
- `main` is protected: every change goes through a PR with a review. Releases are triggered manually from `main` via the "Release New version" workflow.
- Code, comments, docstrings, commit messages and docs are in English.
- Formatting is black (120 columns). Pylint runs with the exceptions listed in `pyproject.toml`; do not add new `# pylint: disable` comments without a reason, and remove the `FIXME`-tagged ones when you touch that code.
- User-facing errors: `logging.error()` (goes to stderr, keeps `-o json` output clean) and a non-zero exit code, not `print()`. Catch `proxmoxer.core.ResourceException` around the API call of an action. Declining a confirmation exits 1, and so does a task that failed under `--wait` / `--follow` (`utils.exit_if_task_failed()`, based on `PVETask.failed()`).

## Gotchas

- **confuse merges lists by index.** That is why `--config` calls `config.read(user=False, defaults=True)` before `set_file()`: layering a second file on the user config would merge cluster entries positionally. Keep that behavior.
- **`node evacuate --ha-maintenance` never migrates an HA-managed VM**: the HA manager drains them first (CRS + HA rules), then the cluster is read again and only the VMs not managed by HA are planned. Running both placements at once would make them compete for the same targets. It reuses `check_maintenance()`, `request_maintenance()` and `wait_drained()` from `actions/ha.py`.
- **Locked VMs** (`lock` in `cluster/resources`: `backup`, `snapshot`, `migrate`...) can't be migrated, PVE answers a bare HTTP 500. `node evacuate` skips them at plan time, then reads `PVEVm.current_lock()` (`status/current` on the node) right before each migration, since a backup job may lock a VM in the meantime; `vm migrate` checks it too. A refused migration is logged as failed and the next VM goes on. The VMs of a source node that is not online anymore are left out (the cluster is read again after each migration), per the offline nodes rule below. `--dry-run` reads the lock too and runs the Proxmox precheck (`PVEVm.migrate(dry_run=True)`).
- **`node evacuate` and `vm migrate` only migrate running VMs by default** (`--no-skip-stopped` to include stopped ones). `--online` defaults to false: without it, running VMs are skipped with a warning (PVE refuses to migrate them offline). They ask for confirmation unless `--force` and exit 1 when any VM is left out or a migration fails. Placement is greedy, in VM order, against the mutable `allocatedmem` / `allocatedcpu` of each target, among the targets where every storage of the VM config (`PVEVm.storages`, 1 config read per VM, plus the storages of `PVEVm.unknown_disks()`, the disks of a kind `DISK_KEY` doesn't know, with a warning) is `available` (`PVECluster.is_storage_available()`): the Proxmox precheck doesn't check it, a migration to a node whose storage is down fails half way. Checked again before each migration.
- **`storage evacuate` waits for every `move_disk`**, followed or not: Proxmox locks a VM while one of its disks moves, so the next disk of the same VM would be refused. With `--batch`, `_DiskMover.ready()` keeps 2 disks of a VM from moving at once, and the room check counts the moves running to the target. It deletes the source volume by default (`--keep-source` to keep it as `unusedN`); Proxmox refuses that for a disk a snapshot uses, so the VMs with snapshots (a `parent` key in their current config) are skipped without `--keep-source`. Volumes are matched between the storage content and the VM configs on their name without the storage nor the base image (`_volume_name()`), since a linked clone is listed differently depending on the storage. Proxmox ends a move with `TASK OK` when it can't delete a qcow2 base image a linked clone uses: templates are moved last (from their config, `cluster/resources` lags behind a new template), and the source storage is listed again at the end to report the volumes still there. A volume of the storage referenced by a config key that `models.vm.DISK_KEY` doesn't match gets its own warning (`_unknown_disk_key()`, from `PVEVm.unknown_disks()`), not the one of a lost volume: a new kind of disk goes in `DISK_KEY`.
- **`node evacuate`, `vm migrate` and `storage evacuate` wait for every task, up to `--batch` of them at once** (`batch.run_tasks()`, see `docs/specs/batch-migrations.md`): Proxmox VE has no queue, the tasks started at once all run in parallel. With `--batch 1` (the default), each task goes through `print_task(wait=True)`; above 1, a sliding window polls a `batch.TaskWatch` per running task every 2 s, refreshing the cluster when one ends. With `--batch` above 1, `migration.place()` doesn't give the room a VM leaves on its source node to the next VMs (`reuse_source=False`): a VM could start before that one has left. Ctrl-C with tasks running exits 130 and lists their UPIDs: the `pvecontrol` group sets a SIGINT handler that exits 130 at once, so `run_tasks()` sets its own while it runs (`_Interruption`): the first Ctrl-C raises at once while waiting for the tasks, and is deferred while a task starts (the UPID of a task started must come back); a second one exits at once. Test it with a real `os.kill(os.getpid(), signal.SIGINT)`, not a `KeyboardInterrupt`. With `--batch`, a move of `storage evacuate` that doesn't fit while moves to its target run waits for them (`_DiskMover.ready()`): a thick target already holds their volumes in the usage read, the room check would count them twice.
- **`storage evacuate` moves the disks of a VM by kind, then index** (`_disk_order()`, `DISK_KINDS`): Proxmox names a moved volume with the first free `vm-ID-disk-N` of the target, the order keeps `scsi0` on `disk-0` when it can. A new kind in `models.vm.DISK_KEY` goes in `DISK_KINDS` too (a kind missing there is moved last, with a warning).
- **`PVECluster.tasks` is built from `cluster/tasks` alone**, in 1 call. `refresh()` only resets it. Don't fetch the status of every task from its node again: it cost 1 call per task.
- **Offline nodes**: `cluster/resources` keeps listing the VMs and storages of a node that is not online, with stale data, but every API call proxied to it fails (HTTP 595) or hangs until the timeout. Guard any `nodes/{node}/...` call (VM config, storage content, task status or log) with `PVECluster.is_node_online()`, never by catching the error. The status in `cluster/resources` lags behind a reboot: a node stays listed online for a few seconds after its API went down, and again before its API is back. `PVENode` catches that on its first call (`nodes/{node}/version`) and handles the node as `UNKNOWN`, see `utils.node_unreachable()`. `src/tests/test_offline_node.py` asserts that no call reaches the offline node.
- **Migrating a VM managed by HA** returns a `hamigrate` task, which only hands the request to the HA manager and ends in 1 to 2 s. The HA manager starts the actual `qmigrate` task on its next round, about 10 s later. With `--wait` / `--follow`, `print_task()` finds that task in `cluster/tasks` and follows it instead (`_follow_ha_migration()`; `batch.TaskWatch` does the same one poll at a time), then waits for the HA state to leave `migrate`: the HA manager records the end of a migration on its next round only, and until then drops a new request for the VM as "already on target node".
- `terminal_support_colors()` probes the terminal with `curses.initscr()` / `endwin()`, which writes control sequences to stdout. It is called for every check header, and for every message when icons are not UTF-8 (`--no-unicode` or a non UTF-8 stdout), but the probe runs once per process (`functools.cache`). One set of sequences still starts a redirected output. Don't drop the cache, and mock `curses` in tests that render checks.
- Proxmox returns kebab-case keys in places (`realm-type`, `next-run`, `prune-backups`). Map them explicitly when a model attribute uses snake_case.
- Do not read `~/.config/pvecontrol/config.yaml` or any file that may hold credentials; ask the user for its structure instead.
