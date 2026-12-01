import logging
import shlex
import sys

import click
import proxmoxer.core

from pvecontrol.actions.ha import (
    HA_WAIT_TIMEOUT,
    check_maintenance,
    maintenance_requested,
    request_maintenance,
    wait_drained,
)
from pvecontrol.models.node import NodeHaState, NodeStatus
from pvecontrol.models.vm import VmStatus, COLUMNS as VM_COLUMNS
from pvecontrol.utils import as_row, confirm, format_row, match_filters, print_task
from pvecontrol.cli import ResourceGroup, filter_option, migration_related_command
from pvecontrol.models.node import COLUMNS
from pvecontrol.models.cluster import PVECluster


@click.group(
    cls=ResourceGroup,
    name="node",
    columns=COLUMNS,
    default_sort="node",
    list_callback=lambda proxmox: proxmox.nodes,
)
def root():
    pass


@root.command()
@click.argument("node", required=True)
@click.argument("target", nargs=-1)
@migration_related_command
@click.option("--no-skip-stopped", is_flag=True, help="Don't skip VMs that are stopped")
@filter_option(
    VM_COLUMNS,
    "--filter",
    "filters",
    help_text="Only evacuate the VMs whose column matches the regex, as vm list --filter (can be set multiple times)",
)
@filter_option(
    VM_COLUMNS,
    "--exclude",
    "excludes",
    help_text="Leave the VMs whose column matches the regex on the node (can be set multiple times)",
)
@click.option(
    "--ha-maintenance",
    is_flag=True,
    help="Put the node in HA maintenance mode first, wait for the HA manager to move the HA resources away, then "
    "evacuate the VMs not managed by HA",
)
@click.option(
    "--timeout",
    type=click.IntRange(min=1),
    default=HA_WAIT_TIMEOUT,
    show_default=True,
    metavar="SECONDS",
    help="Maximum time to wait for the HA resources to leave the node with --ha-maintenance",
)
@click.pass_context
def evacuate(
    ctx, node, target, dry_run, online, follow, wait, no_skip_stopped, filters, excludes, ha_maintenance, timeout
):
    """Evacuate a node by migrating all it's VM out to one or multiple target nodes"""
    proxmox = PVECluster.create_from_config(ctx.obj["args"].cluster)
    srcnode = _source_node(proxmox, node)
    if not ha_maintenance:
        _evacuate_vms(proxmox, srcnode, target, dry_run, online, follow, wait, no_skip_stopped, filters, excludes)
        return
    check_maintenance(proxmox, srcnode, "enable")
    if dry_run:
        print(
            f"Dry run, no HA maintenance request for node {node} (HA state {srcnode.ha_state}), "
            f"HA VM(s): {_ha_vmids(srcnode)}"
        )
        logging.warning("Dry run, the plan doesn't account for the HA VMs the HA manager would move to the targets")
        _evacuate_vms(proxmox, srcnode, target, dry_run, online, follow, wait, no_skip_stopped, filters, excludes, True)
        return
    _request_ha_maintenance(proxmox, srcnode)
    drained = False
    try:
        # The HA manager places the HA resources with the CRS and the HA rules, evacuate knows neither: the VMs not
        # managed by HA are only placed once it is done, on the allocations the HA resources left
        wait_drained(proxmox, node, timeout)
        drained = True
        proxmox.refresh()
        srcnode = _source_node(proxmox, node)
        _evacuate_vms(proxmox, srcnode, target, dry_run, online, follow, wait, no_skip_stopped, filters, excludes, True)
    finally:
        # Whatever happens to the VMs not managed by HA, leaving the maintenance mode is up to the operator
        _log_maintenance_left(ctx.obj["args"], node, drained)


# Each option of evacuate is an argument, they are most of the locals
# pylint: disable-next=too-many-locals
def _evacuate_vms(
    proxmox, srcnode, target, dry_run, online, follow, wait, no_skip_stopped, filters, excludes, ha_maintenance=False
):
    targets = _find_targets(proxmox, srcnode, target)
    vms, left = _select_vms(srcnode, filters, excludes, no_skip_stopped, online, ha_maintenance)
    plan, left["unplaced"] = _place(proxmox, vms, targets)

    logging.debug(plan)
    if len(plan) == 0:
        if _log_vms_left(srcnode, left):
            sys.exit(1)
        logging.info("No VM to migrate")
        return
    for vm, dest in plan:
        print(f"Migrating VM {vm.vmid} ({vm.name}) from {srcnode.node} to {dest.node}")
    if not confirm():
        sys.exit(1)

    failed = _migrate_plan(proxmox, srcnode, plan, left, dry_run, online, follow, wait)
    if failed:
        logging.error("Migration failed for VM(s): %s", _vmids(failed))
    if _log_vms_left(srcnode, left) or failed:
        sys.exit(1)


def _migrate_plan(proxmox, srcnode, plan, left, dry_run, online, follow, wait):
    """Migrate the VMs of the plan, return the failed ones: one failure doesn't stop the others, a source node that is
    not online anymore does"""
    failed = []
    for index, (vm, dest) in enumerate(plan):
        # The cluster status is read again after each migration. Every API call proxied to a node that is not online
        # fails or hangs until the timeout
        if not dry_run and not proxmox.is_node_online(srcnode.node):
            logging.error("Node %s is not online anymore, stopping the evacuation", srcnode.node)
            left["offline"] = [vm for vm, _ in plan[index:]]
            break
        print(f"Migrate VM: {vm.vmid} / {vm.name} from {srcnode.node} to {dest.node}")
        if dry_run:
            print("Dry run, skipping migration")
            continue
        try:
            # A backup job may have locked the VM since the plan was made, PVE would refuse it with a bare HTTP 500
            if vm.current_lock():
                logging.warning("VM %s (%s) is now locked (%s), skipping", vm.vmid, vm.name, vm.lock)
                left["locked"].append(vm)
                continue
            upid = vm.migrate(dest.node, online)
        except proxmoxer.core.ResourceException as e:
            logging.error("Error migrating VM %s (%s): %s", vm.vmid, vm.name, e)
            failed.append(vm)
            continue
        logging.debug("Migration UPID: %s", upid)
        proxmox.refresh()
        task = print_task(proxmox, upid, follow, wait)
        # Without --follow or --wait the task is usually still running and its result is unknown
        if task.failed():
            failed.append(vm)
    return failed


def _source_node(proxmox, nodename):
    srcnode = proxmox.find_node(nodename)
    logging.debug(srcnode)
    if not srcnode:
        logging.error("Node %s does not exist", nodename)
        sys.exit(1)
    if srcnode.status != NodeStatus.ONLINE:
        logging.error("Node %s is not online", nodename)
        sys.exit(1)
    return srcnode


def _ha_managed(vm):
    return vm.ha_state != "-"


def _ha_vmids(node):
    return _vmids([vm for vm in node.vms if _ha_managed(vm)]) or "none"


def _pvecontrol_command(args, *command):
    """A pvecontrol command line on the cluster, and with the configuration file, of this run"""
    options = ["-c", args.cluster]
    if getattr(args, "config_file", None):
        options += ["--config", args.config_file]
    return shlex.join(["pvecontrol", *options, *command])


def _log_maintenance_left(args, nodename, drained):
    disable = _pvecontrol_command(args, "ha", "maintenance-disable", nodename)
    if drained:
        logging.info("Node %s stays in HA maintenance mode, leave it with: %s", nodename, disable)
        return
    # The request may still be queued, or dropped
    logging.warning(
        "The HA maintenance mode of node %s is requested, it may not be effective yet: check it with %s, "
        "cancel it with: %s",
        nodename,
        _pvecontrol_command(args, "ha", "status", nodename),
        disable,
    )


def _request_ha_maintenance(proxmox, srcnode):
    # A node in maintenance whose request the CRM dropped is leaving the maintenance mode: request it again
    if srcnode.ha_state in (NodeHaState.MAINTENANCE_REQUESTED, NodeHaState.MAINTENANCE) and maintenance_requested(
        proxmox, srcnode.node
    ):
        logging.info("Node %s is already in HA state %s", srcnode.node, srcnode.ha_state)
        return
    print(f"The HA manager will move the HA VM(s) of node {srcnode.node} away: {_ha_vmids(srcnode)}")
    request_maintenance(proxmox, srcnode, "enable")


def _find_targets(proxmox, srcnode, patterns):
    targets = []
    if patterns:
        for pattern in set(patterns):
            nodes = proxmox.find_nodes(pattern)
            if not nodes:
                logging.warning("No node match the pattern %s, skipping", pattern)
            for node in nodes:
                if node.node == srcnode.node:
                    logging.warning("Target node %s is the same as source node, skipping", node.node)
                elif node.status != NodeStatus.ONLINE:
                    logging.warning("Target node %s is not online, skipping", node.node)
                elif not node.ha_state.available:
                    logging.warning("Target node %s is in HA state %s, skipping", node.node, node.ha_state)
                else:
                    targets.append(node)
    else:
        targets = [n for n in proxmox.nodes if n.status == NodeStatus.ONLINE and n.node != srcnode.node]
        for unavailable in [n for n in targets if not n.ha_state.available]:
            logging.warning("Node %s is in HA state %s, it is not a target", unavailable.node, unavailable.ha_state)
        targets = [n for n in targets if n.ha_state.available]
    if len(targets) == 0:
        # An empty node needs no target: the VMs that can't be placed are reported once the plan is built
        logging.warning("No target node available")
    # Make sure there is no duplicate in targets
    targets = list(set(targets))
    logging.debug("Migration targets: %s", ([t.node for t in targets]))
    return targets


def _select_vms(srcnode, filters, excludes, no_skip_stopped, online, ha_maintenance):
    """The VMs to migrate, and the VMs left on the node by reason: locked ones, running ones that need --online"""
    vms = []
    left = {"locked": [], "need_online": []}
    for vm in srcnode.vms:
        # The HA manager moves the HA resources of a node in maintenance, or leaves them there (stopped ones)
        if ha_maintenance and _ha_managed(vm):
            logging.warning("VM %s (%s) is managed by HA (%s), left to the HA manager", vm.vmid, vm.name, vm.ha_state)
            continue
        if vm.status != VmStatus.RUNNING and not no_skip_stopped:
            logging.debug("VM %i is not running, skipping", vm.vmid)
            continue
        # An excluded VM is left on purpose: it doesn't need --online
        if not _vm_selected(vm, filters, excludes):
            logging.info("VM %s (%s) is excluded by --filter / --exclude, skipping", vm.vmid, vm.name)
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
        vms.append(vm)
    return vms, left


def _place(proxmox, vms, targets):
    """Greedy placement, in VM order, against the allocations of the targets it updates: (vm, target) pairs and the
    VMs that fit nowhere"""
    memoryminimum = proxmox.config["node"]["memoryminimum"]
    cpufactor = proxmox.config["node"]["cpufactor"]
    plan = []
    unplaced = []
    for vm in vms:
        logging.debug("Selecting node for VM: %i, maxmem: %i, cpus: %i", vm.vmid, vm.maxmem, vm.cpus)
        for dest in targets:
            logging.debug(
                "Test target: %s, allocatedmem: %i, allocatedcpu: %i", dest.node, dest.allocatedmem, dest.allocatedcpu
            )
            if (vm.maxmem + dest.allocatedmem) > (dest.maxmem - memoryminimum):
                logging.debug("Discard target: %s, will overcommit ram", dest.node)
            elif (vm.cpus + dest.allocatedcpu) > (dest.maxcpu * cpufactor):
                logging.debug("Discard target: %s, will overcommit cpu", dest.node)
            else:
                plan.append((vm, dest))
                dest.allocatedmem += vm.maxmem
                dest.allocatedcpu += vm.cpus
                logging.debug(
                    "Selected target %s: new allocatedmem %i, new allocatedcpu %i",
                    dest.node,
                    dest.allocatedmem,
                    dest.allocatedcpu,
                )
                break
        else:
            logging.warning("No target found for VM %s (%s), skipping", vm.vmid, vm.name)
            unplaced.append(vm)
    return plan, unplaced


def _vm_selected(vm, filters, excludes):
    """Tell whether a VM matches every --filter and no --exclude, on the values vm list displays"""
    row = format_row(as_row(vm, VM_COLUMNS))
    return match_filters(row, filters) and not any(match_filters(row, [exclude]) for exclude in excludes)


def _vmids(vms):
    return ", ".join(str(vm.vmid) for vm in vms)


_LEFT_REASONS = {
    "unplaced": "no target for VM(s)",
    "locked": "locked VM(s)",
    "need_online": "running VM(s) need --online",
    "offline": "the node went offline before VM(s)",
}


def _log_vms_left(node, left):
    """Log the VMs that evacuate leaves on the node, by reason, return True if there are any"""
    for reason, vms in left.items():
        if vms:
            logging.error("Node %s not fully evacuated, %s: %s", node.node, _LEFT_REASONS[reason], _vmids(vms))
    return any(left.values())
