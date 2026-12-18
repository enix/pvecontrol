"""Migration of a set of VMs, shared by node evacuate and vm migrate: target selection, capacity placement, the
migrations themselves and the report of the VMs left out"""

import logging
import sys

import proxmoxer.core

from pvecontrol.models.node import NodeStatus
from pvecontrol.models.vm import VmStatus, vm_selected
from pvecontrol.batch import run_tasks, stop_requested
from pvecontrol.utils import NODE_ERRORS, confirm


def migrate_vms(proxmox, vms, targets, options, prefix, named=(), evacuated=None):
    """Select the VMs to migrate among vms, place them on the targets, print the plan, ask for confirmation and
    migrate them, then report the VMs left out, each line starting with prefix. Exit 1 when a VM is left out or a
    migration failed. options holds the values of the migration and VM selection options. evacuated is the node
    node evacuate empties: a VM that left it meanwhile is not migrated anymore"""
    selected, left = select_vms(
        proxmox, vms, options.filters, options.excludes, options.no_skip_stopped, options.online, named
    )
    # Several migrations at once: a VM may start before the one that frees its room on a node ends
    plan = place(proxmox, selected, targets, left, reuse_source=options.batch == 1)

    logging.debug(plan)
    if len(plan) == 0:
        if log_vms_left(prefix, left):
            sys.exit(1)
        logging.info("No VM to migrate")
        return
    print_plan(plan)
    if not confirm(options.force):
        sys.exit(1)

    failed = migrate_plan(proxmox, plan, left, options, evacuated)
    if failed:
        logging.error("Migration failed for VM(s): %s", vmids(failed))
    if log_vms_left(prefix, left) or failed:
        sys.exit(1)


def new_left():
    """The VMs left out, by reason, in the order they are reported"""
    return {reason: [] for reason in LEFT_REASONS}


LEFT_REASONS = {
    "source_offline": "source node not online for VM(s)",
    "storage": "storages not available on the targets for VM(s)",
    "unplaced": "no target for VM(s)",
    "locked": "locked VM(s)",
    "need_online": "running VM(s) need --online",
    "offline": "the source node went offline before VM(s)",
    "gone": "VM(s) not in the cluster anymore",
}


def find_targets(proxmox, patterns, srcnode=None):
    """The online nodes matching the glob patterns, every online node without pattern, leaving out srcnode and the
    nodes the HA manager can't place resources on"""
    targets = []
    if patterns:
        for pattern in dict.fromkeys(patterns):
            nodes = proxmox.find_nodes(pattern)
            if not nodes:
                logging.warning("No node match the pattern %s, skipping", pattern)
            for node in nodes:
                if srcnode and node.node == srcnode.node:
                    logging.warning("Target node %s is the same as source node, skipping", node.node)
                elif node.status != NodeStatus.ONLINE:
                    logging.warning("Target node %s is not online, skipping", node.node)
                elif not node.ha_state.available:
                    logging.warning("Target node %s is in HA state %s, skipping", node.node, node.ha_state)
                elif node not in targets:
                    targets.append(node)
    else:
        targets = [
            n for n in proxmox.nodes if n.status == NodeStatus.ONLINE and not (srcnode and n.node == srcnode.node)
        ]
        for unavailable in [n for n in targets if not n.ha_state.available]:
            logging.warning("Node %s is in HA state %s, it is not a target", unavailable.node, unavailable.ha_state)
        targets = [n for n in targets if n.ha_state.available]
    if len(targets) == 0:
        # Nothing to migrate needs no target: the VMs that can't be placed are reported once the plan is built
        logging.warning("No target node available")
    logging.debug("Migration targets: %s", ([t.node for t in targets]))
    return targets


def select_vms(proxmox, vms, filters, excludes, no_skip_stopped, online, named=()):
    """The VMs to migrate among vms, and the VMs left out by reason. A stopped VM in named, the VMIDs given by the
    user, is skipped with a warning rather than silently"""
    selected = []
    left = new_left()
    for vm in vms:
        # An excluded VM is left on purpose: it is not reported
        if not vm_selected(vm, filters, excludes):
            logging.debug("VM %s (%s) is excluded by --filter / --exclude, skipping", vm.vmid, vm.name)
            continue
        # The VMs of a node that is not online have an unknown status, and every call to the node fails
        if not proxmox.is_node_online(vm.node):
            logging.warning("VM %s (%s) is on node %s, which is not online, skipping", vm.vmid, vm.name, vm.node)
            left["source_offline"].append(vm)
            continue
        if vm.status != VmStatus.RUNNING and not no_skip_stopped:
            if vm.vmid in named:
                logging.warning("VM %s (%s) is not running, use --no-skip-stopped to migrate it", vm.vmid, vm.name)
            else:
                logging.debug("VM %i is not running, skipping", vm.vmid)
            continue
        # PVE refuses to migrate a locked VM (backup, snapshot...)
        if vm.lock:
            logging.warning("VM %s (%s) is locked (%s), skipping", vm.vmid, vm.name, vm.lock)
            left["locked"].append(vm)
            continue
        # PVE refuses to migrate a running VM offline
        if vm.status == VmStatus.RUNNING and not online:
            logging.warning("VM %s (%s) is running, use --online to migrate it, skipping", vm.vmid, vm.name)
            left["need_online"].append(vm)
            continue
        selected.append(vm)
    return selected, left


def place(proxmox, vms, targets, left, reuse_source=True):
    """Greedy placement, in VM order, against the allocations of the nodes it updates. Returns the (vm, target) pairs.
    A VM goes to a target where every storage of its config is available and where it fits; the VMs without one are
    added to left. A VM whose only target is its own node is not migrated, and is not left out. With reuse_source, the
    room a running VM leaves on its node is given to the next VMs, the migrations running one after the other"""
    memoryminimum = proxmox.config["node"]["memoryminimum"]
    cpufactor = proxmox.config["node"]["cpufactor"]
    plan = []
    for vm in vms:
        logging.debug("Selecting node for VM: %i, maxmem: %i, cpus: %i", vm.vmid, vm.maxmem, vm.cpus)
        candidates = [dest for dest in targets if dest.node != vm.node]
        if targets and not candidates:
            logging.info("VM %s (%s) is already on node %s, skipping", vm.vmid, vm.name, vm.node)
            continue
        storages = _vm_storages(proxmox, vm)
        reachable = [dest for dest in candidates if not _missing_storages(proxmox, dest.node, storages)]
        if candidates and not reachable:
            logging.warning(
                "No target has the storage(s) of VM %s (%s) available (%s), skipping", vm.vmid, vm.name, storages
            )
            left["storage"].append(vm)
            continue
        dest = _first_fit(vm, reachable, memoryminimum, cpufactor)
        if not dest:
            logging.warning("No target found for VM %s (%s), skipping", vm.vmid, vm.name)
            left["unplaced"].append(vm)
            continue
        plan.append((vm, dest))
        dest.allocatedmem += vm.maxmem
        dest.allocatedcpu += vm.cpus
        logging.debug(
            "Selected target %s: new allocatedmem %i, new allocatedcpu %i",
            dest.node,
            dest.allocatedmem,
            dest.allocatedcpu,
        )
        # The migrations run in plan order: the next VMs may use the room this one leaves on its node
        source = proxmox.find_node(vm.node) if reuse_source else None
        if source and vm.status == VmStatus.RUNNING:
            source.allocatedmem -= vm.maxmem
            source.allocatedcpu -= vm.cpus
    return plan


def _vm_storages(proxmox, vm, warn=True):
    """The storages of the volumes of the VM config, None when the config can't be read: Proxmox then refuses the
    migration itself if a storage is missing on the target. The source node of the VM must be online. The disks of a
    kind pvecontrol doesn't know count too, with a warning"""
    try:
        storages = set(vm.storages)
        unknown = vm.unknown_disks({storage.storage for storage in proxmox.storages})
    except proxmoxer.core.ResourceException as e:
        if warn:
            logging.warning(
                "Cannot read the config of VM %s (%s), its storages are not checked: %s", vm.vmid, vm.name, e
            )
        return None
    for key, volid in unknown:
        storage = volid.split(":", 1)[0]
        if warn:
            logging.warning(
                "Disk %s (%s) of VM %s (%s) is of a kind pvecontrol doesn't know, its storage %s is checked on the "
                "targets too",
                key,
                volid,
                vm.vmid,
                vm.name,
                storage,
            )
        storages.add(storage)
    return sorted(storages)


def _missing_storages(proxmox, nodename, storages):
    """The storages not available on the node, among storages (not checked when None)"""
    missing = [storage for storage in storages or [] if not proxmox.is_storage_available(nodename, storage)]
    if missing:
        logging.debug("Discard target: %s, storage(s) not available: %s", nodename, missing)
    return missing


def _first_fit(vm, targets, memoryminimum, cpufactor):
    for dest in targets:
        logging.debug(
            "Test target: %s, allocatedmem: %i, allocatedcpu: %i", dest.node, dest.allocatedmem, dest.allocatedcpu
        )
        if (vm.maxmem + dest.allocatedmem) > (dest.maxmem - memoryminimum):
            logging.debug("Discard target: %s, will overcommit ram", dest.node)
        elif (vm.cpus + dest.allocatedcpu) > (dest.maxcpu * cpufactor):
            logging.debug("Discard target: %s, will overcommit cpu", dest.node)
        else:
            return dest
    return None


def print_plan(plan):
    for vm, dest in plan:
        print(f"Migrating VM {vm.vmid} ({vm.name}) from {vm.node} to {dest.node}")


def migrate_plan(proxmox, plan, left, options, evacuated=None):
    """Migrate the VMs of the plan, options.batch at once, waiting for each one, return the failed ones: one failure
    doesn't stop the others. The VMs of a source node that is not online anymore are left out. A dry run reads the
    lock and runs the Proxmox precheck. evacuated is the node node evacuate empties, see _current_vm()"""
    failed = []
    offline = set()
    # The node each VM is migrated from, by vmid: it may have moved since the plan was made
    sources = {}
    # The confirmation may have waited long: a VM may have moved, a node gone offline
    try:
        proxmox.refresh()
    except NODE_ERRORS as e:
        logging.warning("Can't read the cluster again, its state read last is used: %s", e)

    def start(item):
        planned, dest = item
        vm = _current_vm(proxmox, planned, dest, left, evacuated, offline)
        if vm is None:
            return None
        sources[vm.vmid] = vm.node
        # The cluster status read again may tell a storage went unavailable on the target since the plan was made
        missing = _missing_storages(proxmox, dest.node, _vm_storages(proxmox, vm, warn=False))
        if missing:
            logging.warning(
                "Storage(s) %s of VM %s (%s) not available on node %s anymore, skipping",
                missing,
                vm.vmid,
                vm.name,
                dest.node,
            )
            left["storage"].append(vm)
            return None
        print(f"Migrate VM: {vm.vmid} / {vm.name} from {vm.node} to {dest.node}")
        try:
            # A backup job may have locked the VM since the plan was made, PVE would refuse it with a bare HTTP 500
            if vm.current_lock():
                logging.warning("VM %s (%s) is now locked (%s), skipping", vm.vmid, vm.name, vm.lock)
                left["locked"].append(vm)
                return None
            # A Ctrl-C during the checks, the precheck of the migration included: no task started, run_tasks() exits
            upid = vm.migrate(dest.node, options.online, dry_run=options.dry_run, cancelled=stop_requested)
        except proxmoxer.core.ResourceException as e:
            logging.error("Error migrating VM %s (%s): %s", vm.vmid, vm.name, e)
            failed.append(vm)
            return None
        if options.dry_run:
            print("Dry run, skipping migration")
            return None
        return upid

    def end(item, task):
        # A task lost, or a migration the HA manager didn't start, fails this VM only: the next ones go on
        if task is not None and task.vanished():
            logging.error("The result of the migration of VM %s is unknown, task %s vanished", item[0].vmid, task.upid)
        if task is None or task.failed() or task.unknown() or task.vanished():
            failed.append(item[0])

    run_tasks(
        proxmox,
        plan,
        options.batch,
        start,
        end,
        follow=options.follow,
        describe=lambda item: f"VM {item[0].vmid} ({sources.get(item[0].vmid, item[0].node)} -> {item[1].node})",
    )
    return failed


def _current_vm(proxmox, planned, dest, left, evacuated, offline):
    """The VM of the plan as the cluster read after the previous migration tells it, None when it is not migrated:
    the HA manager, or someone else, may have moved it meanwhile, or deleted it. A VM that left the node evacuated,
    node evacuate only, needs no migration anymore. offline holds the nodes reported as not online already"""
    vm = proxmox.get_vm(planned.vmid)
    if vm is None:
        if evacuated:
            logging.info("VM %s (%s) is not in the cluster anymore, skipping", planned.vmid, planned.name)
        else:
            logging.warning("VM %s (%s) is not in the cluster anymore, skipping", planned.vmid, planned.name)
            left["gone"].append(planned)
        return None
    if vm.node == dest.node:
        logging.info("VM %s (%s) is already on node %s, skipping", vm.vmid, vm.name, vm.node)
        return None
    if evacuated and vm.node != evacuated:
        logging.info("VM %s (%s) left node %s meanwhile, it is on %s, skipping", vm.vmid, vm.name, evacuated, vm.node)
        return None
    # Every API call proxied to a node that is not online fails or hangs until the timeout
    if not proxmox.is_node_online(vm.node):
        if vm.node not in offline:
            logging.error("Node %s is not online anymore, its VMs left are not migrated", vm.node)
            offline.add(vm.node)
        left["offline"].append(vm)
        return None
    if vm.node != planned.node:
        logging.warning(
            "VM %s (%s) moved from %s to %s since the plan was made, it is migrated from %s",
            vm.vmid,
            vm.name,
            planned.node,
            vm.node,
            vm.node,
        )
    return vm


def vmids(vms):
    return ", ".join(str(vm.vmid) for vm in vms)


def log_vms_left(prefix, left, reasons=None):
    """Log the VMs left out, by reason (reasons, LEFT_REASONS by default), each line starting with prefix, return True
    if there are any"""
    for reason, vms in left.items():
        if vms:
            logging.error("%s, %s: %s", prefix, (reasons or LEFT_REASONS)[reason], vmids(vms))
    return any(left.values())
