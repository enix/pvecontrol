# Proxmox VE Control

![release workflow](https://github.com/enix/pvecontrol/actions/workflows/release.yml/badge.svg?branch=main)
![PyPI release](https://img.shields.io/pypi/v/pvecontrol.svg)
![PyPI downloads](https://img.shields.io/pypi/dm/pvecontrol.svg)
![License: GPL-3.0-or-later](https://img.shields.io/badge/license-GPL--3.0--or--later-blue.svg)

`pvecontrol` (<https://pypi.org/project/pvecontrol/>) is a CLI tool to manage Proxmox VE clusters and perform intermediate and advanced tasks that aren't available (or aren't straightforward) in the Proxmox web UI or default CLI tools.

It was written by (and for) teams managing multiple Proxmox clusters, sometimes with many hypervisors. Conversely, if your Proxmox install consists of a single cluster with a single node, the features of `pvecontrol` might not be very interesting for you!

Here are a few examples of things you can do with `pvecontrol`:

- List all VMs across all hypervisors, along with their state and size; list nodes, storages, tasks, users, groups and ACLs the same way;
- Evacuate (=drain) a hypervisor, i.e. migrate all VMs that are running on that hypervisor, automatically picking nodes with enough capacity to host these VMs.
- Evacuate a storage, i.e. move the disks of the VMs it holds, live, to other storages with enough free space.
- Run sanity checks on a cluster. Sanity checks are sets of tests designed to verify the integrity of the cluster.
- Generate a Markdown report of a whole cluster, sanity checks included.

To communicate with Proxmox VE, `pvecontrol` uses [proxmoxer](https://pypi.org/project/proxmoxer/), a wonderful library that enables communication with various Proxmox APIs.

### Scope

`pvecontrol` only manages **Qemu virtual machines**. LXC containers are ignored everywhere: they don't appear in lists, they are not counted in node capacity (allocated CPU and memory), and the sanity checks and the report don't look at them.

### Supported Proxmox VE versions

`pvecontrol` targets the Proxmox VE versions that are still supported upstream (see <https://endoflife.date/proxmox-ve>), which means 9.x today. Versions that reached their end of life may keep working, but `pvecontrol` is not adjusted for them anymore.

## Installation

`pvecontrol` requires Python version 3.10 or above.

The easiest way to install it is simply using pip. New versions are automatically published to [pypi](https://pypi.org/project/pvecontrol/) repository. It is recommended to use `pipx` in order to automatically create a dedicated python virtual environment:

```shell
pipx install pvecontrol
```

## Configuration

To use `pvecontrol`, you must create a YAML configuration in `$HOME/.config/pvecontrol/config.yaml`. That file will list your clusters and how to authenticate with them.

`pvecontrol` only uses the Proxmox HTTP API, which means that you can use most Proxmox authentication mechanisms, including `@pve` realm users and tokens.

HTTPS certificate verification is disabled by default, but can be enabled using the `ssl_verify` boolean.

It is strongly recommended to create a dedicated Proxmox user for `pvecontrol` rather than using an existing admin account. This limits the blast radius in case of misconfiguration or credential leak, and makes it easy to audit or revoke access. Here's how to set up a dedicated user and role:

```shell
pveum role add custom-PVEControl --privs "Datastore.Audit,Datastore.AllocateSpace,Datastore.AllocateTemplate,Pool.Audit,SDN.Audit,Sys.Audit,VM.Audit,VM.Allocate,VM.Backup,VM.Clone,VM.Config.Disk,VM.GuestAgent.Audit,VM.Migrate,VM.PowerMgmt,VM.Replicate,VM.Snapshot,VM.Snapshot.Rollback"
pveum user add pvecontrol@pve --password my.password.is.weak
pveum acl modify / --roles custom-PVEControl --users pvecontrol@pve
```

The `custom-PVEControl` role combines:
- `PVEAuditor`: read-only access to the Proxmox API
- `PVEVMAdmin`-like privileges: VM management, including migrations, power management (`VM.PowerMgmt`, used by `vm start`, `vm shutdown` and `vm stop`) and disk moves (`VM.Config.Disk`, used by `storage evacuate`)
- `PVEDatastoreUser` extra privileges (`Datastore.AllocateSpace`, `Datastore.AllocateTemplate`): required to list backups on PBS (Proxmox Backup Server) storages

`vm unlock` is the exception: it only works when authenticated as `root@pam`, see [vm unlock](#vm-unlock).

You can then create the following configuration file in `$HOME/.config/pvecontrol/config.yaml`:

```yaml
clusters:
  - name: fr-par-1
    host: localhost
    user: pvecontrol@pve
    password: my.password.is.weak
    ssl_verify: true
```

And see `pvecontrol` in action right away:

```shell
pvecontrol -c fr-par-1 vm list
```

### API tokens

`pvecontrol` also supports authentication with API tokens. A Proxmox API token is associated to an individual user, and can be given separate permissions and expiration dates. You can learn more about Proxmox tokens in [this section of the Proxmox documentation](https://pve.proxmox.com/pve-docs/pveum-plain.html#pveum_tokens).

As an example, to create a new API token associated to the `pvecontrol@pve` user and inherit all its permissions, you can use the following command:

```shell
pveum user token add pvecontrol@pve mytoken --privsep 0
```

Then, retrieve the token value, and add it to the configuration file to use it to authenticate:

```yaml
clusters:
  - name: fr-par-1
    host: localhost
    user: pvecontrol@pve
    token_name: mytoken
    token_value: randomtokenvalue
```

`password` and `token_name` / `token_value` can't be used together, and `token_name` requires `token_value`. `user` is required in both cases.

### Reverse proxies

`pvecontrol` supports certificate-based authentication to a reverse proxy. Which makes it suitable for use with tools like [teleport](https://goteleport.com/docs/enroll-resources/application-access/guides/connecting-apps/) using teleport apps.

Give the paths of the client certificate and of its key under `proxy_certificate`:

```yaml
clusters:
  - name: fr-par-1
    host: localhost
    user: pvecontrol@pve
    password: my.password.is.weak
    proxy_certificate:
      cert: /tmp/proxmox-reverse-proxy.pem
      key: /tmp/proxmox-reverse-proxy
```

You can also use command substitution syntax and the key `proxy_certificate` to execute a command that will output a JSON document containing the certificate and key paths.

```yaml
clusters:
  - name: fr-par-1
    host: localhost
    user: pvecontrol@pve
    password: my.password.is.weak
    proxy_certificate: $(my_custom_command login proxmox-fr-par-1)
```

It should output something like this:

```json
{
  "cert": "/tmp/proxmox-reverse-proxy.pem",
  "key": "/tmp/proxmox-reverse-proxy",
  "anything_else": "it is ok to have other fields, they will be ignored. this is to support existing commands"
}
```

CAUTION: environment variable and `~` expansion are not supported in the certificate and key paths.

### Better security

Instead of specifying users, passwords, tokens and certificates paths in plain text in the configuration file, you can use the shell command substitution syntax `$(...)` inside the `user`, `password`, `token_name`, `token_value` and `proxy_certificate` fields; for instance:

```yaml
clusters:
  - name: prod-cluster-1
    host: 10.10.10.10
    user: pvecontrol@pve
    ssl_verify: true
    password: $(command to get -password)
```

The whole value must be a `$(...)` expression; the command runs in a shell, and `pvecontrol` stops with an error if it fails.

### Worse security

You _can_ use `@pam` users (and even `root@pam`) and passwords in the `pvecontrol` YAML configuration file; but you probably _should not_, as anyone with read access to the configuration file would then automatically gain shell access to your Proxmox hypervisor. _Not recommended in production!_

### Advanced configuration options

The configuration file can include a `node:` section to specify CPU and memory policies. These will be used when scheduling a VM (i.e. determine on which node it should run), specifically when draining a node for maintenance, and by the `nodes` sanity check.

There are currently two parameters: `cpufactor` and `memoryminimum`.

`cpufactor` indicates the level of overcommit allowed on a hypervisor. `1` means no overcommit at all; `5` means "a hypervisor with 8 cores can run VMs with up to 5x8 = 40 cores in total". The default is `2.5`.

`memoryminimum` is the amount of memory that should always be available on a node, in bytes. When scheduling a VM (for instance, when automatically moving VMs around), `pvecontrol` will make sure that this amount of memory remains available for the hypervisor OS itself. The default is `8589934592` (8 GiB). Caution: if that amount is set to zero, it will be possible to allocate the entire host memory to virtual machines, leaving no memory for the hypervisor operating system and management daemons!

The CPU and memory allocated on a node are the sums of the vCPUs and memory of its **running** VMs.

A `storage:` section holds the storage policies. There is currently one parameter: `diskminimum`, the amount of space that should always stay free on a storage, in bytes. When moving disks to a storage (`storage evacuate`), `pvecontrol` makes sure that this amount of space remains free on it, unless `--thin-ignore-reserve` is given and the storage is thin provisioned. The default is `10737418240` (10 GiB).

A `vm:` section holds the VM policies. There is currently one parameter: `max_last_backup`, the age in minutes after which the last backup of a VM is considered too old by the `vm_backups` sanity check. The default is `1500` (25 hours).

These options can be specified in a global `node:` / `vm:` / `storage:` section, and then overridden per cluster. A value set for a cluster always wins over the global one, even an explicit `0`. A per-cluster `vm:` section must set `max_last_backup`.

Here is a configuration file showing this in action:

```yaml
---
node:
  # Overcommit CPU factor
  # 1 = no overcommit
  cpufactor: 2.5
  # Memory to reserve for the system on a node (in bytes)
  memoryminimum: 8589934592
vm:
  # Age of the last backup of a VM, in minutes, after which it is too old
  max_last_backup: 1500
storage:
  # Space to keep free on a storage receiving disks (in bytes)
  diskminimum: 10737418240
clusters:
  - name: my-test-cluster
    host: 192.168.1.10
    user: pvecontrol@pve
    password: superpasssecret
    # Override global values for this cluster
    node:
      cpufactor: 1
    vm:
      max_last_backup: 10080
  - name: prod-cluster-1
    host: 10.10.10.10
    user: pvecontrol@pve
    password: Supers3cUre
    timeout: 120
  - name: prod-cluster-2
    host: 10.10.10.10
    user: $(command to get -user)
    password: $(command to get -password)
  - name: prod-cluster-3
    host: 10.10.10.10
    user: morticia@pve
    token_name: pvecontrol
    token_value: 12345678-abcd-abcd-abcd-1234567890ab
```

### Configuration reference

Each entry of `clusters:` accepts these keys:

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `name` | yes | | Name of the cluster for `-c` / `--cluster` (matched case-insensitively) |
| `host` | yes | | Host of the Proxmox API |
| `user` | yes | | Proxmox user, e.g. `pvecontrol@pve`; supports `$(...)` |
| `password` | | | Password of the user; supports `$(...)` |
| `token_name` | | | Name of an API token of the user, instead of a password; supports `$(...)` |
| `token_value` | | | Secret of that API token; supports `$(...)` |
| `proxy_certificate` | | | Client certificate for a reverse proxy: a `cert` / `key` mapping of paths, or a `$(...)` command printing them as JSON |
| `timeout` | | `60` | Timeout of the API requests, in seconds |
| `ssl_verify` | | `false` | Verify the HTTPS certificate of the API |
| `node` | | global `node:` | Per-cluster `cpufactor` / `memoryminimum` |
| `vm` | | global `vm:` | Per-cluster `max_last_backup` |
| `storage` | | global `storage:` | Per-cluster `diskminimum` |

At the top level, `node:` (`cpufactor`, `memoryminimum`), `vm:` (`max_last_backup`) and `storage:` (`diskminimum`) set the defaults of every cluster, as described above.

## Usage

Here is a quick overview of `pvecontrol` commands and options, it may evolve over time:

```shell
$ pvecontrol --help
Usage: pvecontrol [OPTIONS] COMMAND [ARGS]...

  Proxmox VE control CLI, version: x.y.z

Options:
  -d, --debug
  -o, --output [text|json|csv|yaml|md]
                                  [default: text]
  -c, --cluster NAME              Proxmox cluster name as defined in
                                  configuration
  --unicode / --no-unicode        Use unicode characters for output
  --color / --no-color            Use colorized output
  --config PATH                   Path to configuration file (overrides
                                  default
                                  ~/.config/pvecontrol/config.yaml)
  --help                          Show this message and exit.

Commands:
  acl list                List acls in the cluster
  crs set                 Change the HA Cluster Resource Scheduler settings
  crs show                Show the HA Cluster Resource Scheduler settings
  group list              List groups in the cluster
  ha arm                  Arm HA again after it was disarmed
  ha disarm               Disarm HA on the whole cluster
  ha maintenance-disable  Take a node out of HA maintenance mode
  ha maintenance-enable   Put a node in HA maintenance mode
  ha resource-add         Add VMs to HA, as HA resources
  ha resource-list        List HA resources in the cluster
  ha resource-remove      Remove VMs from HA
  ha resource-set         Change the HA parameters of HA resources
  ha rule-add             Create an HA rule
  ha rule-list            List HA rules in the cluster
  ha rule-remove          Delete an HA rule
  ha rule-set             Change an HA rule
  ha status               Show the state of the nodes in the HA manager
  node evacuate           Evacuate a node by migrating all it's VM out to one
                          or...
  node list               List nodes in the cluster
  report                  Generate a resource usage report for the cluster
  sanitycheck             Check status of proxmox Cluster
  status                  Show cluster status
  storage evacuate        Evacuate a storage by moving the disks of its VMs,
                          live,...
  storage list            List storages in the cluster
  task get                Get detailled information about a task
  task list               List tasks in the cluster
  user list               List users in the cluster
  vm list                 List VMs in the cluster
  vm migrate              Migrate VMs to one or multiple target nodes
  vm restore              Restore a VM from a backup archive
  vm shutdown             Cleanly shutdown VMs
  vm start                Start VMs
  vm stop                 Stop VMs
  vm unlock               Remove the lock set on a VM

  Made with love by Enix.io
```

`pvecontrol` works with subcommands for each operation. Operation related to a specific kind of object (tasks for instance) will be grouped into their own subcommand group. Each subcommand has its own help, which works without any cluster configured:

```shell
$ pvecontrol task get --help
Usage: pvecontrol task get [OPTIONS] UPID

  Get detailled information about a task

Options:
  -f, --follow  Follow task log output
  -w, --wait    Wait task end
  --help        Show this message and exit.
```

The `-c` or `--cluster` flag indicates on which cluster we want to work. It can be omitted when exactly one cluster is configured: that cluster is then used. With no cluster configured, or several clusters and no `-c`, `pvecontrol` stops with an error listing the available clusters. The cluster can also be set with the `PVECONTROL_CLUSTER` environment variable.

Logs, warnings and errors are written on stderr, so `-o json` (or `csv`, `yaml`) output on stdout can be piped as is. `-d` / `--debug` enables debug logs. Errors end with exit code `1`: a VM or node that doesn't exist, an error returned by the Proxmox API, a declined confirmation, or a task that failed while waited for (see [Tasks](#tasks)).

The simplest operation we can do to check that `pvecontrol` works correctly, and that authentication has been configured properly is `status`:

```shell
$ pvecontrol --cluster my-test-cluster status
INFO:root:Proxmox cluster: my-test-cluster

  Name: my-test-cluster
  Version: 9.1.4
  Status: healthy
  VMs: 18
  Templates: 11
  Metrics:
    CPU: 0.15/96 (0.2%), allocated: 33
    Memory: 34.23 GiB/440.51 GiB(7.8%), allocated: 58.00 GiB
    Disk: 1.61 TiB/24.00 TiB(6.7%)
  Nodes:
    Offline: 0
    Online: 3
    Unknown: 0
```

If this works, we're good to go! `Status` is `healthy` when the cluster has quorum.

### Listing resources

`vm list`, `node list`, `storage list`, `task list`, `user list`, `group list`, `acl list`, `ha resource-list` and `ha rule-list` all list resources of the whole cluster, and share the same options:

- `--columns COL1,COL2,...` to choose the columns to display (and their order);
- `--sort-by COLUMN` to sort the rows;
- `--filter COLUMN REGEXP` to keep only the rows where `COLUMN` matches the regular expression, can be given several times (all filters must match);
- the global `-o` / `--output` option to get `text`, `json`, `csv`, `yaml` or `md` (Markdown) output.

```shell
$ pvecontrol vm list --filter node 'pve-node-1$' --filter status RUNNING --columns vmid,name,maxmem
```

`vm list` also lists templates. `storage list` shows a shared storage once, with the list of its nodes.

`node list` shows the state of each node in the HA manager in its `ha_state` column: `online`, `maintenance_requested` (the maintenance mode is requested, the node has not entered it yet), `maintenance`, `unknown`, `fence` or `gone`. It is `-` when HA is not used on the cluster, or when its status can't be read (it requires `Sys.Audit` on `/`).

`vm list` shows the state of each VM in the HA manager in its `ha_state` column (`started`, `stopped`, `migrate`, `freeze`...), `-` for a VM not managed by HA. For instance, the VMs not managed by HA on a node:

```shell
$ pvecontrol vm list --filter node '^pve-node-1$' --filter ha_state '^-$'
```

### vm migrate

`vm migrate [VMID|FIRST-LAST]... [--target NODE]...` migrates one or several VMs, from any node, to other nodes. It works as [node evacuate](#node-evacuate), with the same options, placement, checks and report; only the way the VMs are selected differs.

```shell
$ pvecontrol vm migrate 100 --target pve-node-2 --online
$ pvecontrol vm migrate 100 105-110 200 --target 'pve-node-[23]' --online --batch 2
$ pvecontrol vm migrate --filter tags k8s --filter node pve-node-1 --online --force
```

- **Which VMs**: VMIDs (`100 101`), inclusive ranges of VMIDs (`105-110`, the VMs of the cluster in that range) and `--filter COLUMN REGEXP`, which all combine. At least one VMID, range or `--filter` is required. Without VMID nor range, the filters select among every VM of the cluster; with some, they narrow them down. A VMID given alone that doesn't exist is an error, before any migration; the VMIDs of a range that don't exist are not. The VMs are migrated in the order given, without duplicates, a range in VMID order, every VM of the cluster in VMID order. `--exclude COLUMN REGEXP` leaves out the VMs that match.
- **Stopped VMs**: skipped unless `--no-skip-stopped`, as in `node evacuate`. A stopped VM given by its VMID is skipped with a warning, it doesn't make the command fail.
- **Targets**: given with `--target` (`-t`, repeatable, node names or glob patterns), every online node of the cluster by default; the nodes that are not online or that the HA manager can't place resources on are skipped with a warning. A VM is never placed on its own node: a VM whose only target is its own node is skipped, as already there.
- **Capacity and storages**: every migration, a single one included, is checked against `memoryminimum` and `cpufactor`, and against the storages of the VM on the target, as in `node evacuate`. A VM that fits no target is not migrated. The room a running VM leaves on its node counts for the VMs placed after it, with `--batch 1` only: with several migrations at once, a VM could start before the one that frees its room has left.
- **Confirmation**: the planned migrations are displayed, then confirmation is always asked, unless `--force`. Scripts calling `vm migrate` need `--force`.
- **VMs on a node that is not online**: skipped. The cluster status is read again after each migration, a node that goes offline meanwhile has its VMs not migrated yet left out; the VMs of the other nodes go on.
- **VMs moved or deleted meanwhile**: the cluster status is read again once the migrations are confirmed, and each VM right before its migration. A VM the HA manager, or someone else, moved to another node is migrated from there (with a warning), or skipped when it is on its target already. A VM deleted meanwhile is reported as not migrated.
- `--online`, locked VMs, `--dry-run`, `--batch` / `--follow` and the exit code: as in [node evacuate](#node-evacuate), the VMs left out being reported as not migrated.

### vm start, vm shutdown, vm stop

`vm start`, `vm shutdown` (clean ACPI shutdown, `--timeout SECONDS` to bound it) and `vm stop` (hard stop, `--overrule-shutdown` to override a shutdown in progress) change the power state of one or several VMs.

```shell
$ pvecontrol vm start 100
$ pvecontrol vm shutdown 100-110 --exclude tags keep --timeout 120 --batch 2
$ pvecontrol vm stop --filter tags test --force
```

- **Which VMs**: as in [vm migrate](#vm-migrate): VMIDs, inclusive ranges of VMIDs `FIRST-LAST` and `--filter COLUMN REGEXP`, which all combine, at least one of them; `--exclude COLUMN REGEXP` leaves out the VMs that match. `pvecontrol vm list` with the same filters shows the VMs considered.
- **Already in the requested state**: nothing to do, not an error. A VM given by its VMID gets a warning (`VM 100 (vm-100) is already running`). `vm start` takes the stopped VMs, the hibernated ones included (it resumes them), and doesn't resume a paused VM. `vm shutdown` leaves out the paused VMs, which Proxmox can't shut down: use `vm stop`.
- **Left out**, reported at the end, exit code 1: a VM on a node that is not online (each VM is read again right before its task, on the node it is on then), a VM deleted meanwhile, a locked VM (the lock is read again right before each task), a paused VM for `vm shutdown`, and a VM in the HA `error` state, which the HA manager refuses any request for until it is set to `disabled` (`ha resource-set`).
- **Confirmation**: the planned actions are displayed, then a single confirmation is asked, unless `--force`; declining it exits with code 1. `--dry-run` only displays them.
- **Each task is waited for**, up to `--batch N` (1 by default) at once, with `--follow` to print its log (with `--batch 1` only), as in [node evacuate](#node-evacuate). `--wait` is accepted but deprecated: waiting is the default.
- **VMs managed by HA**: Proxmox hands the request to the HA manager, which starts or stops the VM in a task of its own a few seconds later, and tries again, or relocates the VM to another node, when a start fails. The command follows each of these tasks, then waits for the HA state of the VM to be `started` (or `stopped`); the `error` state makes the VM fail, and so does a request the HA manager doesn't take within 120 s (once taken, its task may wait for the tasks running on the node). `--overrule-shutdown` doesn't apply to them (Proxmox refuses it), they are stopped without it, with a warning. A VM whose HA state is `ignored` is handled as a VM without HA. Starting a VM whose HA state is `disabled` sets it to `started`, as in the web UI.
- **Exit code**: 1 when a VM is left out or its task failed, 0 otherwise, including when there was nothing to do.

```shell
$ pvecontrol vm shutdown 100 101 --timeout 120
Shutting down VM 100 (vm-100) on pve-node-1
Shutting down VM 101 (vm-101) on pve-node-2
Confirm [y/N]: y
```

### vm restore

`vm restore VMID --target NODE --archive ARCHIVE` creates a VM from a backup archive on the given node. `ARCHIVE` is a backup volume identifier (as shown by Proxmox, e.g. `pbs:backup/vm/100/2025-01-01T00:00:00Z`) or the path of a `.tar` / `.vma` file. `--storage` selects the storage for the disks (the one from the backup by default), `--force` overwrites an existing VM with the same id.

```shell
$ pvecontrol vm restore 200 --target pve-node-1 --archive 'pbs:backup/vm/100/2025-01-01T00:00:00Z' --storage local-lvm --wait
```

### vm unlock

`vm unlock` removes the lock set on a VM, it is the equivalent of `qm unlock <vmid>`. The lock is never removed
automatically: the current lock is displayed and confirmation is asked before anything is done. Declining it exits
with code 1, and so does a VM that is not found. A VM that is not locked is not an error: there is nothing to do.

```shell
$ pvecontrol --cluster my-test-cluster vm unlock 100
Removing lock 'backup' on VM 100 (vm-100)
Confirm [y/N]: yes
Lock 'backup' removed from VM 100 (vm-100)
```

Use `--dry-run` to display the lock that would be removed without removing it for real (the confirmation is still
asked), and `--force` to skip the confirmation prompt, for non interactive usage:

```shell
$ pvecontrol --cluster my-test-cluster vm unlock 100 --force
Removing lock 'backup' on VM 100 (vm-100)
Lock 'backup' removed from VM 100 (vm-100)
```

**This command only works with the `root@pam` user.** It calls `PUT /nodes/{node}/qemu/{vmid}/config` with
`delete=lock` and `skiplock=1`: `skiplock` is required to modify the configuration of a locked VM, and the Proxmox
API rejects it for any other user with `Only root may use this option`. This restriction is hardcoded in the API
source (`PVE::API2::Qemu`, `raise_param_exc` on `skiplock` when `$authuser ne 'root@pam'`), it is not tied to a
privilege or a role, so it cannot be granted to an API token or to a user with the `Administrator` role. This is
still true as of PVE 9.2.

Consequently the cluster used for `vm unlock` must be authenticated as `root@pam`, any other user or a
privilege separated token will fail whatever permissions it is granted.

### node evacuate

`node evacuate NODE [--target NODE]...` drains a node: it migrates its VMs to other nodes, for instance before a maintenance.

```shell
$ pvecontrol node evacuate pve-node-1 --target 'pve-node-*' --online --dry-run
INFO:root:Proxmox cluster: my-test-cluster
WARNING:root:Target node pve-node-1 is the same as source node, skipping
Migrating VM 1001 (vm-a) from pve-node-1 to pve-node-3
Migrating VM 1002 (vm-b) from pve-node-1 to pve-node-3
Migrating VM 1005 (vm-e) from pve-node-1 to pve-node-3
Confirm [y/N]: n
ERROR:root:Aborting
```

How it works:

- **Which VMs**: only the running VMs are migrated by default. Add `--no-skip-stopped` to migrate the stopped ones too.
- **`--filter COLUMN REGEXP` / `--exclude COLUMN REGEXP`**: select the VMs to evacuate on the columns of `vm list` (`vmid`, `name`, `status`, `tags`, ...). `--filter` keeps the VMs that match every filter, exactly as `vm list --filter` does, so `vm list --filter node NODE --filter ...` previews the selection (stopped VMs aside: they are skipped before the filters without `--no-skip-stopped`). `--exclude` leaves the VMs that match any exclusion on the node, for instance `--exclude tags noevacuate`. Both can be repeated. Values are matched as `vm list` displays them (`maxmem` is `4.0 GiB`). The VMs left out are logged at debug level (`-d`) and don't make the evacuation fail.
- **`--ha-maintenance`**: puts the node in HA maintenance mode first (see [ha](#ha), pve-manager 9.2.33 or later on the node), waits until the HA manager has moved its active HA resources away (`--timeout`, 900 s by default), reads the cluster again, then evacuates the VMs not managed by HA. The HA manager places the HA VMs with the CRS and the HA rules, `node evacuate` knows neither: placing the other VMs once it is done keeps the two from competing for the same targets, and the `memoryminimum` / `cpufactor` checks see the HA VMs that arrived. The HA manager drain is independent of `node evacuate`: it moves every active HA VM of the node, `--filter` and `--exclude` only select among the VMs not managed by HA. The HA VMs still on the node (stopped ones, for instance) are left to the HA manager with a warning. Confirmation is asked twice, unless `--force`: for the maintenance mode, then for the migration plan, computed after the drain. The node stays in maintenance whatever happens next: leave it with `ha maintenance-disable`, the command is given with the `-c` and `--config` of the run. When the drain didn't complete (timeout), the maintenance mode may not be effective yet: check it with `ha status NODE`. With `--dry-run`, the maintenance mode is not enabled and the plan, computed on the current allocations, doesn't account for the HA VMs the HA manager would move. A node already in maintenance is only waited for, unless it is leaving it (its request dropped by the HA manager): the maintenance mode is then requested again.
- **`--online`**: Proxmox refuses to migrate a running VM offline, so running VMs are only migrated with `--online` (live migration). Without it they are skipped with a warning, and the node is not fully evacuated.
- **Locked VMs**: Proxmox refuses to migrate a locked VM (a running backup, a snapshot, ...) with a bare HTTP 500. A VM locked when the cluster is read is skipped with a warning naming the lock and takes no room on the targets. The lock is read again from the node right before each migration: a backup job may start during a long evacuation, the VM it locked is then skipped too. Either way the node is not fully evacuated. Run the command again once the backup is over; `vm unlock` is not meant for a lock held by a running operation.
- **Source node going offline**: the cluster status is read again after each migration; when the source node is not online anymore, no other VM is migrated and the VMs not migrated yet are reported as left on the node.
- **VMs moved or deleted meanwhile**: the cluster status is read again once the migrations are confirmed, and each VM right before its migration. A VM the HA manager, or someone else, moved off the node, or deleted, meanwhile is skipped: it is not on the node anymore.
- **Targets**: by default, every other online node of the cluster. Targets can be given with `--target` (`-t`, repeatable, as in `vm migrate`) as node names or glob patterns (`'pve-node-*'`, quote them for your shell); the source node, nodes that are not online and nodes the HA manager can't place resources on (an `ha_state` of `maintenance_requested`, `maintenance`, `unknown`, `fence` or `gone`, see [Listing resources](#listing-resources)) are skipped with a warning.
- **Placement**: greedy, VM after VM in the order Proxmox lists them, each VM going to the first target where it fits (targets are tried in no particular order). A VM fits when, with the VMs already placed there, the target keeps `memoryminimum` of memory free and stays within `cpufactor` times its CPUs (see [Advanced configuration options](#advanced-configuration-options)). A VM that fits nowhere is skipped with a warning.
- **Storages**: a VM only goes to a target where every storage its config uses (disks, unused disks, cloud-init drive, CD-ROM images, the state of a hibernated VM), local or shared, is enabled and `available` in `cluster/resources`. The Proxmox precheck doesn't check it: a migration to a node where the storage is down fails half way, for instance on a node whose LVM volume group is missing. A disk under a config key pvecontrol doesn't know (a kind of disk newer than pvecontrol) counts too, with a warning naming it. A VM with no such target is skipped with a warning naming its storages. The config of each VM is read for it, 1 API call per VM; when it can't be read, the storages of the VM are not checked. They are checked again right before each migration, on the cluster status read again.
- **Confirmation**: the planned migrations are displayed, then confirmation is always asked, unless `--force`. Declining it exits with code 1.
- **`--dry-run`**: the plan is computed and displayed (and the confirmation asked), then for each VM the lock is read again and the Proxmox migration precheck runs (it reports a local device or a storage missing on the target, for instance), but no migration is started. A VM refused by the precheck makes the command fail.
- **One migration at a time, waited for**: Proxmox VE has no queue, the migrations started at once all run in parallel and saturate the network and the source node. Each migration is waited for before the next one starts (`--wait`, the former option, is still accepted and does nothing but warn that it is deprecated). `--follow` (`-f`) prints the log of each migration while it runs. A migration that Proxmox refuses or that fails is logged as failed, and the evacuation goes on with the next VM.
- **`--batch N`** (`-b`, 1 by default): up to N migrations at once, each one waited for: when one ends, the next one of the plan starts. The start of each migration and the status of its task when it ends are printed, and every 30 s the migrations still running are logged. `--follow` is refused with `--batch` above 1, the logs would interleave. The HA manager runs at most `max_workers` tasks at once on a node (`datacenter.cfg`, 4 by default): a migration of a VM managed by HA that it doesn't start within 120 s fails. Ctrl-C stops starting migrations within 2 s: the ones running go on in Proxmox, their UPIDs are logged (follow them with `task get UPID --follow`, for a VM managed by HA the task of the HA manager) and the command exits with code 130. A Ctrl-C while a migration is being started waits for Proxmox to answer, so that its task is listed too; a second Ctrl-C exits at once. An error of the API while a task is waited for is retried: the task is lost only once its node is not online anymore, or didn't answer for 2 minutes.
  ```shell
  $ pvecontrol node evacuate pve-node-1 --online --batch 3
  ```
- **Exit code**: `1` when the node is not fully evacuated (a VM had no target, or none with its storages, was locked, or a running VM was skipped because `--online` was missing, or the node went offline) or when a migration was refused or failed (see [Tasks](#tasks)); `0` otherwise. A node with nothing to migrate succeeds, even when no target is available.

The source node must be online.

### storage evacuate

`storage evacuate STORAGE [--target STORAGE]...` empties a storage: it moves the disks of the VMs it holds to other storages, for instance before decommissioning or rebuilding it. Each disk is moved with the Proxmox `move_disk` API (`qm disk move`): live, with a drive mirror, when the VM runs, as a copy when it is stopped. The VMs stay on their node.

```shell
$ pvecontrol storage evacuate local-lvm --node pve-node-1 --dry-run
INFO:root:Proxmox cluster: my-test-cluster
INFO:root:Disk unused0 of VM 1001 (vm-a) is unused, use --include-unused to move it
WARNING:root:Volume local-lvm:vm-1042-disk-0 belongs to no VM, it can't be moved
Moving disk scsi0 (local-lvm:vm-1001-disk-0) of VM 1001 (vm-a) on pve-node-1 from local-lvm (raw, 32.0 GiB) to local-zfs (raw, 32.0 GiB)
Moving disk efidisk0 (local-lvm:vm-1001-disk-1) of VM 1001 (vm-a) on pve-node-1 from local-lvm (raw, 4.0 MiB) to local-zfs (raw, 4.0 MiB)
The source volumes are deleted once copied
Confirm [y/N]: n
ERROR:root:Aborting
```

How it works:

- **Local and shared storages**: a shared storage (Ceph RBD, NFS, iSCSI...) is evacuated for the VMs of every node, `--node NODE` (repeatable) restricts it to the VMs of some nodes. A local storage (`local-lvm`, `local-zfs`...) is a different storage on each node under the same name: `--node` is then mandatory, so as not to empty it on every node by mistake.
- **Which disks**: the disks of the current config of the VMs that are on the storage, read from the config of every VM of the nodes in scope: hard disks, EFI disk, TPM state and cloud-init drive. ISO images and passed through devices are not volumes of the storage. The unused disks (`unusedN`) are only moved with `--include-unused`, they are left with an info message otherwise. The cloud-init drives are only moved with `--include-cloudinit`: Proxmox generates them from the VM config, they are left with an info message otherwise, without making the evacuation fail.
- **Volumes no disk references**: the volumes of the storage that are no disk of a VM config (a volume of a deleted VM, a snapshot or suspended VM state, a volume of a VM of another node on a local storage...) are reported with a warning. Proxmox can only move the disk of a VM, they are left on the storage and don't make the evacuation fail. A volume a VM config references under a key pvecontrol doesn't know as a disk (a kind of disk newer than pvecontrol) is reported with its own warning, naming that key: it is left on the storage too.
- **Source volume**: once a disk is copied, its source volume is deleted. With `--keep-source`, Proxmox keeps it as an unused disk of the VM instead. Proxmox refuses to delete the source of a disk a snapshot uses: the disks of a VM with snapshots are skipped with a warning unless `--keep-source` is given.
- **`--filter COLUMN REGEXP` / `--exclude COLUMN REGEXP`**: select the VMs whose disks are moved on the columns of `vm list`, exactly as for [node evacuate](#node-evacuate). The VMs left out are logged at debug level (`-d`) and don't make the evacuation fail.
- **Targets**: by default, every other storage of the same kind as the source, local or shared, that holds VM disks (`images` in its content), is available on an online node and has a known size. A disk of a VM goes to a target storage of the node of the VM: with `--node`, the storages of the other nodes are not considered, and not warned about. Targets can be given with `--target` (`-t`, repeatable, as in `node evacuate` and `vm migrate`) as storage names or glob patterns (`'nfs-*'`, quote them for your shell); the source storage, and the storages that don't meet these conditions, are skipped with a warning.
- **`--ignore-kind`**: lifts the local / shared condition on the targets, to move disks from a local storage to a shared one or the other way around; the other conditions still apply, and a disk still goes to a storage of the node of its VM. A VM with a disk on a local storage can't be migrated live without moving that disk along, nor recovered by HA on another node: moving a disk of a VM managed by HA from a shared storage to a local one is logged with a warning.
- **Free space**: a disk counts for its full size, the `size` of its VM config, whatever the space it uses on the source: a storage lists the space a sparse or thin volume uses, which can grow up to that size on the target, and the target must never be overcommitted. Only a disk without a size in the config (an unused disk) counts for the size the storage lists. A target always keeps `diskminimum` bytes free, the disks already placed there included (see [Advanced configuration options](#advanced-configuration-options), 10 GiB by default). With `--thin-ignore-reserve`, the thin provisioned targets don't keep it: `lvmthin` and `rbd` storages, `zfspool` storages with `sparse`, and file storages (`dir`, `nfs`, `cifs`, `glusterfs`, `btrfs`) whose `preallocation` is not `falloc` nor `full`. Telling them apart takes the storage configuration (`GET /storage`, `Datastore.Audit` on the storages): when it can't be read, the reserve is kept everywhere, with a warning, and so it is on a target missing from it.
- **Placement**: greedy, disk after disk in VM order, the templates last. The disks of a VM go by kind (`ide`, `sata`, `scsi`, `virtio`, `efidisk0`, `tpmstate0`, `unusedN`), then by index: Proxmox names a moved volume with the first free `vm-ID-disk-N` on the target, so `scsi0` gets `disk-0`, `scsi1` `disk-1`, when these names are free there and the disks of the VM go to the same target. Each disk goes to the target with the most room left on the node of its VM, the disks already placed included. A disk that fits nowhere is skipped with a warning.
- **TPM state**: Proxmox refuses to move the TPM state (`tpmstate0`) of a running VM ("cannot move TPM state while VM is running"): it is skipped with a warning, its other disks are moved. Stop the VM and run the command again to move it.
- **Locked VMs**: Proxmox refuses to move a disk of a locked VM. A VM locked when the cluster is read is skipped with a warning naming the lock; the lock is read again from the node right before each move, as for `node evacuate`.
- **`--format raw|qcow2|vmdk`**: the format of the moved disks. Only the targets that store it are used, as Proxmox tells for each storage of a node (`GET /nodes/{node}/storage?format=1`, from the storage type and its configuration): typically the 3 formats on `dir`, `nfs` or `cifs` storages, raw only on `lvmthin`, `rbd` or `zfspool` ones, qcow2 too on an `lvm` storage with `snapshot-as-volume-chain`. A target on a node where they can't be read is skipped. Without `--format`, a disk keeps its format when its target stores it, otherwise Proxmox converts it to the default format of the target, raw (a qcow2 disk moved to LVM-thin becomes raw). Proxmox does the same when asked for a format the target doesn't store, and only says so in the task log: hence the target filter of `--format`. The plan and the start of each move give the format and the size of the disk on the source and on the target, the target format as Proxmox picks it ("unknown format" when the formats of the target can't be read).
- **Privileges**: moving a disk requires `VM.Config.Disk` on the VM and `Datastore.AllocateSpace` on the target storage, both in the `custom-PVEControl` role above; `--thin-ignore-reserve` reads the storage configuration, with `Datastore.Audit`. The privileges of the user are read first (`GET /access/permissions`): the command exits with an error when `VM.Config.Disk` is missing on a VM it would move a disk of (`--exclude` it), and a storage without `Datastore.AllocateSpace` is no target. Without `VM.Config.Disk`, Proxmox also silently leaves the disks of the VM out of the storage content, which is why the disks are taken from the VM configs.
- **Moves**: one at a time by default, each one waited for before the next one. `--batch N` (`-b`) runs up to N moves at once, each one waited for, as in [node evacuate](#node-evacuate) (`--follow` refused with it, Ctrl-C, exit code 130), but never 2 disks of the same VM, since Proxmox locks a VM during the move of one of its disks: the disks of another VM take the free slot. The templates are moved once every other disk has moved. The cluster is read again once the plan is confirmed, and after each move. `--follow` prints the log of each move. A move that Proxmox refuses or that fails is logged, and the evacuation goes on with the next disk. The disks of a VM whose node is not online are skipped, and so is a VM of an offline node whose volumes the storage content hides (without `VM.Config.Disk` on it): it is reported, its volumes unknown. A node lost while one of its disks moves fails that move, the disks of the other nodes go on. Right before each move, the target is checked to still have room for the disk and its reserve, from the storage usage read after the previous move (other workloads, or another storage on the same file system, may have used it meanwhile), the moves running to the same target counting for their whole size (with `--batch`, a disk that doesn't fit while moves to its target run waits for them to end, then is checked again: a thick target may already count their volumes), and the current config of the VM is read again (without its pending changes): a VM locked since the plan, or whose disk now names another volume or grew, is skipped, and the move is refused by Proxmox if the config changes after it was read. A move whose task vanished from its node counts as failed, its result being unknown.
- **Templates and linked clones**: the disks of a template are moved like the others, after those of the other VMs. Proxmox can't delete a base image a linked clone still uses (qcow2 on a file storage), yet ends the move with `TASK OK`: moving the linked clones on the storage first frees it. On LVM-thin, the base image is deleted even with linked clones.
- **Check**: once the disks are moved, the source storage is listed again; a moved disk whose source volume is still there (a base image whose linked clones are elsewhere, for instance) is reported as an error, and so is a source that can't be listed again (its node not online anymore, an API error). Not with `--keep-source`, which keeps the source volumes on purpose.
- **Confirmation**: the planned moves are displayed, then confirmation is asked unless `--force` is given. Declining it exits with code 1. `--dry-run` computes and displays the plan, but moves nothing.
- **Summary**: once the moves are done, a summary is printed on stdout: the moved disks with their size and format on the source and on the target (the planned ones with `--dry-run`), the failed moves, and the disks left on the storage by reason. The errors are logged on stderr along the way too.
- **Exit code**: `1` when a disk to move is left on the storage (no target with enough room, locked VM, VM with snapshots without `--keep-source`, node not online, source volume still there after its move) or a move was refused or failed; `0` otherwise. A storage with nothing to move succeeds, even when no target is available.

### crs

`crs show` and `crs set` manage the HA Cluster Resource Scheduler (CRS) settings, the `crs` option of the datacenter configuration (Datacenter > Options > Cluster Resource Scheduling in the web UI). They decide where the HA manager places and moves HA resources.

```shell
$ pvecontrol crs show
+---------------------------------+------------+------------+
| option                          | value      | source     |
+---------------------------------+------------+------------+
| ha                              | static     | configured |
| ha-rebalance-on-start           | False      | default    |
| ha-auto-rebalance               | True       | configured |
| ha-auto-rebalance-threshold     | 30         | default    |
| ha-auto-rebalance-hold-duration | 3          | default    |
| ha-auto-rebalance-margin        | 10         | default    |
| ha-auto-rebalance-method        | bruteforce | default    |
| imbalance                       | 12.3%      | ha manager |
+---------------------------------+------------+------------+
$ pvecontrol crs set --mode dynamic --auto-rebalance --threshold 20 --dry-run
Current CRS settings: ha=static,ha-auto-rebalance=1
New CRS settings: ha=dynamic,ha-auto-rebalance=1,ha-auto-rebalance-threshold=20
Dry run, skipping update
```

`crs show` lists every option with its effective value, and whether it is configured or takes the Proxmox VE default. The `imbalance` row is the current imbalance of the cluster as computed by the HA manager, only shown when Proxmox VE provides it (9.2 and later). `crs show` honors `-o`.

`crs set` options, all optional, the ones left out keep their current value:

| Option | Proxmox key | Values | Default |
|--------|-------------|--------|---------|
| `--mode` | `ha` | `basic`, `static`, `dynamic` (9.2+) | `basic` |
| `--rebalance-on-start / --no-rebalance-on-start` | `ha-rebalance-on-start` | flag | off |
| `--auto-rebalance / --no-auto-rebalance` | `ha-auto-rebalance` | flag (9.2+) | off |
| `--threshold PERCENT` | `ha-auto-rebalance-threshold` | 0 to 100 | 30 |
| `--hold-duration ROUNDS` | `ha-auto-rebalance-hold-duration` | HA manager rounds (about 10 s each), 0 or more | 3 |
| `--margin PERCENT` | `ha-auto-rebalance-margin` | 0 to 100 | 10 |
| `--method` | `ha-auto-rebalance-method` | `bruteforce`, `topsis` | `bruteforce` |

How it works:

- Proxmox VE stores all the settings in a single value and replaces it as a whole: `crs set` reads it, changes the given options and writes it back. Proxmox requires `ha-auto-rebalance` whenever an `ha-auto-rebalance-*` key is set, `crs set` adds it (with its current value) when needed.
- Auto-rebalance is refused (error, exit code 1) with the `basic` mode, the default one: Proxmox VE accepts it but the HA manager silently ignores it.
- `--reset` removes the whole setting, back to the Proxmox VE defaults. It can't be combined with other options.
- The current and new settings are displayed, then confirmation is asked unless `--force` is given. Declining it exits with code 1. `--dry-run` displays the settings and stops there, without asking.
- Reading the settings requires the `Sys.Audit` privilege on `/` (without it, Proxmox VE doesn't return them and they are shown as defaults), changing them requires `Sys.Modify` on `/`.

### ha

The `ha` commands follow the nodes in the HA manager, put them in maintenance, disarm HA, and manage the HA resources and the HA rules:

```shell
$ pvecontrol ha status
$ pvecontrol ha maintenance-enable pve-node-1 --wait
$ pvecontrol node evacuate pve-node-1 --online --filter ha_state '^-$'   # the VMs not managed by HA
$ pvecontrol ha maintenance-disable pve-node-1 --wait
```

- `ha status [NODE]` shows, for each node: its HA state (as in the `ha_state` column of `node list`, see [Listing resources](#listing-resources)), the mode of its local resource manager (`lrm_mode`), whether a maintenance request is queued for the HA manager (`request_queued`, Proxmox VE 9.2.33 and later, `None` when the queue can't be read), and three counts: the HA resources on it or moving to it, whatever their state (`ha_resources`, frozen ones included while HA is disarmed), the active ones among them, which the HA manager moves away in maintenance (`ha_active`), and the VMs not managed by HA (`other_vms`). The `ha_state` column of `vm list` gives the details, see [Listing resources](#listing-resources). A warning tells when HA is disarmed. `ha status` honors `-o`. With `--wait`, it waits until the node has entered the maintenance mode with no HA resource left, or has left it; it exits with code 1 when the node is neither entering nor leaving the maintenance mode.
- `ha maintenance-enable NODE` asks the HA manager to put the node in maintenance: it migrates the HA resources away and places none on the node until `ha maintenance-disable NODE`, which moves them back. The VMs not managed by HA stay on the node, a warning counts them and gives the `vm list` command that lists them: use [node evacuate](#node-evacuate) to move them, or `node evacuate --ha-maintenance` to do both. With `--wait`, the command waits until no active HA resource is left on the node (or until it is back online for `maintenance-disable`); while it waits, it shows the state of the HA resources left and their target (the first 5, the others are counted; the error on timeout names them all). The HA manager picks the targets: when a resource doesn't move, its logs (`pve-ha-crm`, `pve-ha-lrm`) tell why. For instance, a VM that got a guest identity on a Proxmox VE 9.2.33 node can't move to an older node, and the HA manager keeps trying.
- `ha resource-list` lists the VMs managed by HA (the HA resources): their requested `state`, their current state in the HA manager (`ha_state`), `max_restart`, `max_relocate`, `failback`, `auto_rebalance`, the HA `rules` they belong to and their `comment`.
- `ha resource-add VMID...` adds VMs to HA, `ha resource-set VMID...` changes their HA parameters, `ha resource-remove VMID...` removes them from HA (the VMs keep running). The options are those of the API: `--state started|stopped|disabled|ignored` (`stopped` and `disabled` make the HA manager stop the VM), `--max-restart N` (restarts on the same node after a failed start), `--max-relocate N` (moves to another node once the restarts failed), `--failback/--no-failback` (move back to the preferred node of its node affinity rule when it comes back), `--auto-rebalance/--no-auto-rebalance` (Proxmox VE 9.2) and `--comment` (an empty one deletes it). Options not given keep the default of the API, or the current value for `resource-set`. `resource-remove` also removes the VMs from the HA rules, and deletes the rules left without resource, unless `--no-purge` is given: it lists them before asking for confirmation.
- `ha rule-list` lists the HA rules (Proxmox VE 9.0 and later, they replace the HA groups): `type`, `affinity`, `resources`, `nodes`, `strict` (`-` for a resource affinity rule, which is always strict), `state` (`enabled` or `disabled`) and the `errors` of a rule the HA manager ignores because it conflicts with others.
- `ha rule-add RULE --type node-affinity --resources VMIDS --nodes NODE[:PRIORITY],...` keeps HA resources on some nodes, the ones with the highest priority first. `--strict` restricts them to these nodes (they stop when none is available), and `--affinity negative` keeps them away from the nodes instead. `ha rule-add RULE --type resource-affinity --resources VMIDS --affinity positive|negative` keeps HA resources on the same node (`positive`) or on separate nodes (`negative`, anti-affinity). `--disable` creates the rule disabled. `ha rule-set RULE` changes a rule (`--resources` and `--nodes` replace the whole list, `--enable/--disable`), `ha rule-remove RULE` deletes it. The resources of a rule must be HA resources.

```shell
$ pvecontrol ha resource-add 101 102 --max-relocate 2
$ pvecontrol ha rule-add db-apart --type resource-affinity --resources 101,102 --affinity negative
$ pvecontrol ha rule-add db-prefer --type node-affinity --resources 101,102 --nodes pve-node-1:2,pve-node-2:2,pve-node-3
```

- `ha disarm --mode freeze|ignore` disarms HA on the whole cluster: every node releases its watchdog and no node is fenced, for instance during a network or corosync maintenance. With `freeze`, HA resources keep their state and new commands are not applied; with `ignore`, they are no longer tracked and can be managed as if HA didn't manage them. `ha arm` arms HA again. No node can enter the maintenance mode while HA is disarmed. With `--wait`, they wait until the HA manager has applied the change.

How it works:

- The maintenance mode is set through the API of the node itself, which requires the node to be online, and pve-manager 9.2.33 or later both on that node and on the node pvecontrol connects to (the `host` of the cluster configuration): a node running an older version refuses the request instead of passing it on. During an upgrade, point `host` to an upgraded node. On an older version, the error gives the `ha-manager crm-command node-maintenance enable|disable NODE` command to run on a node instead. `ha disarm` and `ha arm` require Proxmox VE 9.1 or later.
- The HA manager handles the requests on its next round (about 10 s). `--wait` polls it every 10 s, up to `--timeout` seconds (900 by default): when the timeout expires, the command exits with code 1.
- `ha maintenance-enable` refuses what the HA manager would refuse, before sending the request: a disarmed HA, a node the HA manager doesn't track, or a node in the `unknown`, `fence` or `gone` HA state. Proxmox VE only returns the first line of the error of the `ha-manager` command, which can be an unrelated warning: when a request fails anyway, run the `ha-manager` command given in the error on the node to see the whole error.
- Proxmox VE refuses a rule that conflicts with the others (a resource in two node affinity rules, a resource affinity rule with less than two resources, an anti-affinity with more resources than nodes, node priorities in a negative node affinity, ...), but its error doesn't tell why. `ha rule-add` and `ha rule-set` check the common cases first and tell which one fails; for the others, see the feasibility checks in the [HA rules documentation](https://pve.proxmox.com/pve-docs/chapter-ha-manager.html).
- Confirmation is asked before any change unless `--force` is given. Declining it exits with code 1. A command given several VMs tries them all and exits with code 1 when one failed.
- Reading the HA state, resources and rules requires the `Sys.Audit` privilege on `/`, the maintenance mode requires `Sys.Modify` on `/`, disarming and arming HA and changing the HA resources and rules require `Sys.Console` on `/`.

### Tasks

`task list` lists the tasks of the cluster, `task get UPID` shows a task, its status and its log. With `--wait` (`-w`), `task get` waits for the end of a running task; with `--follow` (`-f`), it prints its log while it runs. The same options are available on `vm restore`. `vm migrate`, `node evacuate`, `storage evacuate`, `vm start`, `vm shutdown` and `vm stop` always wait for each task, and take `--follow` and `--batch` (see [node evacuate](#node-evacuate)).

Migrating a VM managed by HA starts a `hamigrate` task, which only asks the HA manager to migrate the VM and ends right away; the HA manager runs the actual migration in a task of its own a few seconds later. `pvecontrol` finds that migration task and waits for it (or follows it) as well, then waits for the HA manager to record the end of the migration.

With `--wait` or `--follow`, and always for `vm migrate`, `node evacuate` and `storage evacuate`, the command exits with code 1 when the task failed: Proxmox ended it with any status other than `OK` or `WARNINGS: <count>`. A task that completed with warnings succeeded, its warnings are in its log. A task whose node can't be reached anymore also exits with code 1. Without `--wait` or `--follow`, the task is usually still running when the command returns, so its result is not checked.

### sanitycheck

`sanitycheck` runs a set of checks on the cluster and reports their results:

| Id | Type | What is verified |
|----|------|------------------|
| `nodes` | NODE | Every node is online (CRIT otherwise). The memory allocated to running VMs plus `memoryminimum` stays below the node memory (CRIT otherwise). The vCPUs allocated to running VMs stay below `cpufactor` times the node CPUs (WARN otherwise). |
| `ha_groups` | HIGH_AVAILABILITY | Every enabled HA group (node-affinity rule since PVE 9.1) lets its resources run on at least 2 nodes, the nodes not listed for a negative affinity (CRIT otherwise). |
| `ha_nodes` | HIGH_AVAILABILITY | Every node is available to the HA manager: a node in the `unknown` or `fence` HA state is a CRIT; a node in maintenance or with the maintenance mode requested, a node `gone` from the cluster, and a disarmed HA stack are a WARN. See [ha](#ha). |
| `ha_rules` | HIGH_AVAILABILITY | Every HA rule is enforced (Proxmox VE 9.0 and later): a rule the HA manager ignores because it conflicts with others is a CRIT (an anti-affinity, for instance, is not applied), a disabled rule is a WARN. See [ha](#ha). |
| `ha_vms` | HIGH_AVAILABILITY | VMs managed by HA have all their disks on shared storages (CRIT otherwise) and don't use the `host` CPU type (WARN otherwise). An HA resource without a matching VM is a WARN. |
| `crs` | HIGH_AVAILABILITY | The HA Cluster Resource Scheduler settings, see below. |
| `vms_start_on_boot` | VIRTUAL_MACHINE | The `onboot` option ("Start at boot") of each VM, templates excluded, matches its state, see below. |
| `vm_backups` | VIRTUAL_MACHINE | Each VM is selected by at least one enabled backup job (WARN otherwise), and its last backup is more recent than `max_last_backup` minutes (CRIT if older, WARN if it was never backed up). |
| `disk_unused` | STORAGE | No VM has `unused` disks in its configuration, and no disk image on a storage belongs to a VM that doesn't exist (on that node for a local storage, in the cluster for a shared one): CRIT otherwise. Storages of type `s3` are not checked. |

`vms_start_on_boot` is opinionated: it expects running VMs to start at boot and stopped VMs not to. A stopped VM with `onboot=1`, or a running VM without it, is reported as CRITICAL.

`crs` checks the [CRS settings](#crs) against the HA resources:

- CRIT: auto-rebalance is enabled with the `basic` mode, which ignores it.
- CRIT: the imbalance computed by the HA manager (Proxmox VE 9.2 and later) is above the auto-rebalance threshold, whether auto-rebalance is enabled or not.
- WARN: HA resources exist and the mode is `basic`, which places them by count and ignores CPU and memory: use `static` or `dynamic`.
- WARN, with auto-rebalance enabled in `static` or `dynamic` mode: threshold and margin are both 0 (the HA manager never balances), the margin is 0 (migrations that don't improve the balance, ping-pong), the hold duration is 0 (it reacts on the first imbalanced round), or no HA resource can be moved: there is none, or all of them have `auto-rebalance` disabled, directly or through a positive resource-affinity rule with one that has.
- INFO, with auto-rebalance enabled: more than half of the memory allocated to running VMs belongs to VMs not managed by HA, which the auto-rebalancer can't move.

Without the `Sys.Audit` privilege on `/`, the CRS settings are read as the Proxmox VE defaults.

Each check reports messages with one of these levels: `OK`, `INFO`, `WARN` (warning) or `CRIT` (critical). The status of a check is its worst message. Checks always run in the same order, grouped by type (NODE, HIGH_AVAILABILITY, VIRTUAL_MACHINE, STORAGE), followed by a summary. To run only some checks, give their ids:

```shell
$ pvecontrol --no-unicode sanitycheck nodes vms_start_on_boot
INFO:root:Proxmox cluster: my-test-cluster
------------------------------- NODE -------------------------------

Check Node capacity: [OK]

- Node 'pve-node-1' isn't in cpu overcommit.......................[OK]
- Node 'pve-node-2' isn't in cpu overcommit.......................[OK]
- Node 'pve-node-1' isn't in mem overcommit.......................[OK]
- Node 'pve-node-2' isn't in mem overcommit.......................[OK]

------------------------- VIRTUAL_MACHINE -------------------------

Check vms startonboot option: [CRIT]

- VM '100/vm-100' has the good 'startonboot' option...............[OK]
- VM '101/vm-101' is running but 'startonboot' is set to false....[CRIT]


----------------------------- SUMMARY -----------------------------

Total checks: 2
Critical: 1
Warning: 0
OK: 1
Info: 0
```

`sanitycheck` exits with code `1` when at least one CRIT message is found, `0` otherwise (warnings don't change the exit code), so it can be used in monitoring or CI.

A node that is not online is reported as CRIT by the `nodes` check. The VM configurations and storage contents of such a node can't be read, so the other checks report a WARN for what they couldn't verify on it, instead of failing.

### report

`report` generates a report of the whole cluster, in Markdown (`-o md`) or text (`-o text`, the default; other output formats are refused). It contains a header (cluster name, Proxmox VE version, health), a resource overview (CPU, memory and disk usage and allocation, VM and template counts), access control (users, groups, permissions), the nodes, HA groups, storages, backup jobs and VMs (with their HA group, tags and backup jobs), and the output of all the sanity checks.

```shell
$ pvecontrol -o md report > my-test-cluster.md
```

### Offline or rebooting nodes

Commands keep working when a node is down or rebooting. Proxmox still lists the VMs and storages of a node that is not online, with their last known values: `pvecontrol` shows that node as offline (or unknown) and its VMs with the `UNKNOWN` status, and doesn't send any request to it. Right after a node went down, or before its API is back, Proxmox may still list it online: `pvecontrol` then logs a warning and handles it as unknown.

Actions that need the node are refused with an error: `vm` commands on one of its VMs, `node evacuate` from it, or waiting for one of its tasks. It is skipped as a target of `node evacuate`.

## Environment variables

`pvecontrol` supports the following environment variables:
- `PVECONTROL_CLUSTER`: the default cluster to use when no `-c` or `--cluster` option is specified.
- `PVECONTROL_COLOR`: if set to `False`, it will disable all colorized output.
- `PVECONTROL_UNICODE`: if set to `False`, it will disable all unicode output.
- `PVECONTROL_CONFIG`: path to the configuration file to use instead of `~/.config/pvecontrol/config.yaml`, like `--config`.
- `PVECONTROL_OUTPUT`: the default output format, like `-o` / `--output`.
- `PVECONTROL_DEBUG`: if set to `True`, enable debug logs, like `-d` / `--debug`.

More generally, every option can be set with a `PVECONTROL_<COMMAND>_<OPTION>` variable, for instance `PVECONTROL_VM_LIST_SORT_BY=name` for `vm list --sort-by name`.

### Using another configuration file

`--config PATH` (or `PVECONTROL_CONFIG`) **replaces** `~/.config/pvecontrol/config.yaml`, it doesn't add to it: the given file is only layered on top of the default values shipped with `pvecontrol` (`cpufactor`, `memoryminimum`, `max_last_backup`, `diskminimum`), and nothing is read from your usual configuration file. The given file must therefore hold everything needed, clusters and credentials included.

This is deliberate: when two configuration files are merged, the `clusters:` lists are merged entry by entry, by position, so the first cluster of one file would be mixed with the first cluster of the other one.

## Shell completion

`pvecontrol` provides a completion helper to generate completion configuration for common shells. It currently supports `bash`, `zsh`, and `fish`.

You can adapt the following commands to your environment:

```shell
# bash
_PVECONTROL_COMPLETE=bash_source pvecontrol > "${BASH_COMPLETION_USER_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/bash-completion}/completions/pvecontrol"
# zsh
_PVECONTROL_COMPLETE=zsh_source pvecontrol > "${HOME}/.zsh/completions/_pvecontrol"
# fish
_PVECONTROL_COMPLETE=fish_source pvecontrol > {$HOME}/.config/fish/completions/pvecontrol.fish
```

## Development

If you want to tinker with the code, all the required dependencies are listed in `requirements.txt`, and you can install them e.g. with pip:

```shell
pip3 install -r requirements.txt -e .
```

`requirements.lock.txt` holds the same runtime dependencies with their transitive closure pinned to exact versions. Install from it for a reproducible environment (it also feeds GitHub's dependency graph, so Dependabot can raise actionable security alerts):

```shell
pip3 install -r requirements.lock.txt -e .
```

Then you can run the script directly like so:

```shell
pvecontrol --help
```

## Contributing

This project use _semantic versioning_ with the [python-semantic-release](https://python-semantic-release.readthedocs.io/en/latest/) toolkit to automate the release process. All commits must follow the [Angular Commit Message Conventions](https://github.com/angular/angular/blob/master/CONTRIBUTING.md#-commit-message-format). Repository `main` branch is also protected to prevent accidental releases. All updates must go through a PR with a review.

## License

Copyright (C) 2023-2026 Enix and the pvecontrol contributors.

`pvecontrol` is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.

It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the [GNU General Public License](LICENSE) for more details.

---

Made with :heart: by Enix (<http://enix.io>) :monkey: from Paris :fr:.
