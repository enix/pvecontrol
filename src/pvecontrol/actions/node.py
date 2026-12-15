import logging
import shlex
import sys

from types import SimpleNamespace

import click

from pvecontrol.actions import migration
from pvecontrol.actions.ha import (
    HA_WAIT_TIMEOUT,
    check_maintenance,
    maintenance_requested,
    request_maintenance,
    wait_drained,
)
from pvecontrol.models.node import NodeHaState, NodeStatus
from pvecontrol.models.vm import COLUMNS as VM_COLUMNS
from pvecontrol.cli import ResourceGroup, check_batch_follow, migration_related_command, node_target_option
from pvecontrol.cli import vm_selection_options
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
@node_target_option
@migration_related_command
@vm_selection_options(VM_COLUMNS)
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
def evacuate(ctx, node, target, ha_maintenance, timeout, **options):
    """Evacuate a node by migrating all it's VM out to one or multiple target nodes

    The VMs are placed on the targets with enough room for them, as vm migrate does.
    """
    options = SimpleNamespace(**options)
    check_batch_follow(options.batch, options.follow)
    proxmox = PVECluster.create_from_config(ctx.obj["args"].cluster)
    srcnode = _source_node(proxmox, node)
    if not ha_maintenance:
        _evacuate_vms(proxmox, srcnode, target, options)
        return
    check_maintenance(proxmox, srcnode, "enable")
    if options.dry_run:
        print(
            f"Dry run, no HA maintenance request for node {node} (HA state {srcnode.ha_state}), "
            f"HA VM(s): {_ha_vmids(srcnode)}"
        )
        logging.warning("Dry run, the plan doesn't account for the HA VMs the HA manager would move to the targets")
        _evacuate_vms(proxmox, srcnode, target, options, True)
        return
    _request_ha_maintenance(proxmox, srcnode, options.force)
    drained = False
    try:
        # The HA manager places the HA resources with the CRS and the HA rules, evacuate knows neither: the VMs not
        # managed by HA are only placed once it is done, on the allocations the HA resources left
        wait_drained(proxmox, node, timeout)
        drained = True
        proxmox.refresh()
        srcnode = _source_node(proxmox, node)
        _evacuate_vms(proxmox, srcnode, target, options, True)
    finally:
        # Whatever happens to the VMs not managed by HA, leaving the maintenance mode is up to the operator
        _log_maintenance_left(ctx.obj["args"], node, drained)


def _evacuate_vms(proxmox, srcnode, target, options, ha_maintenance=False):
    targets = migration.find_targets(proxmox, target, srcnode)
    vms = srcnode.vms
    if ha_maintenance:
        # The HA manager moves the HA resources of a node in maintenance, or leaves them there (stopped ones)
        for vm in [vm for vm in vms if _ha_managed(vm)]:
            logging.warning("VM %s (%s) is managed by HA (%s), left to the HA manager", vm.vmid, vm.name, vm.ha_state)
        vms = [vm for vm in vms if not _ha_managed(vm)]
    migration.migrate_vms(
        proxmox, vms, targets, options, f"Node {srcnode.node} not fully evacuated", evacuated=srcnode.node
    )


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
    return migration.vmids([vm for vm in node.vms if _ha_managed(vm)]) or "none"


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


def _request_ha_maintenance(proxmox, srcnode, force):
    # A node in maintenance whose request the CRM dropped is leaving the maintenance mode: request it again
    if srcnode.ha_state in (NodeHaState.MAINTENANCE_REQUESTED, NodeHaState.MAINTENANCE) and maintenance_requested(
        proxmox, srcnode.node
    ):
        logging.info("Node %s is already in HA state %s", srcnode.node, srcnode.ha_state)
        return
    print(f"The HA manager will move the HA VM(s) of node {srcnode.node} away: {_ha_vmids(srcnode)}")
    request_maintenance(proxmox, srcnode, "enable", force)
