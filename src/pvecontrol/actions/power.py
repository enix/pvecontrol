"""Start, shut down or stop a set of VMs, shared by vm start, vm shutdown and vm stop: the VMs to act on, the plan,
the confirmation, the tasks, each one waited for, and the report of the VMs left out"""

import logging
import sys
from dataclasses import dataclass

import proxmoxer.core

from pvecontrol.actions.migration import log_vms_left, vmids
from pvecontrol.batch import run_tasks, stop_requested
from pvecontrol.models.vm import VmStatus, vm_selected
from pvecontrol.utils import confirm

LEFT_REASONS = {
    "offline": "node not online for VM(s)",
    "locked": "locked VM(s)",
    "paused": "paused VM(s), use vm stop",
    "ha_error": "VM(s) in the HA error state, set them to disabled first",
    "went_offline": "the node went offline before VM(s)",
    "gone": "VM(s) not in the cluster anymore",
}

# A hibernated VM is stopped with this lock: starting it resumes it
HIBERNATED_LOCK = "suspended"

# The HA states of a VM the HA manager handles a request for: ignored leaves it to the API, as a VM without HA
NOT_HA_STATES = {"", "ignored"}


@dataclass(frozen=True)
class Action:
    """What one of the 3 commands does: its name, as in "VM(s) not <name>ed", and the words of its messages"""

    name: str
    # Starting, Shutting down, Stopping
    doing: str
    # started, shut down, stopped
    done: str
    # The state of a VM it has nothing to do for
    already: str


START = Action("start", "Starting", "started", "running")
SHUTDOWN = Action("shutdown", "Shutting down", "shut down", "stopped")
STOP = Action("stop", "Stopping", "stopped", "stopped")


def is_ha_managed(vm):
    """Tell whether the API hands the start and stop requests of the VM to the HA manager"""
    return vm.hastate not in NOT_HA_STATES


def power_vms(proxmox, vms, action, options, named=()):
    """Select the VMs to act on among vms, print the plan, ask for confirmation and act on them, options.batch at once,
    then report the VMs left out. Exit 1 when a VM is left out or failed. named are the VMIDs given by the user, a VM
    already in the requested state among them gets a warning. options holds the values of the command options, the
    timeout of shutdown and the overrule_shutdown of stop included"""
    left = {reason: [] for reason in LEFT_REASONS}
    plan = select_vms(proxmox, vms, action, options, left, named)
    prefix = f"VM(s) not {action.done}"

    if not plan:
        if log_vms_left(prefix, left, LEFT_REASONS):
            sys.exit(1)
        logging.info("No VM to %s", action.name.replace("shutdown", "shut down"))
        return
    for vm in plan:
        print(f"{action.doing} VM {vm.vmid} ({vm.name}) on {vm.node}")
    if options.dry_run:
        print("Dry run, nothing done")
        if log_vms_left(prefix, left, LEFT_REASONS):
            sys.exit(1)
        return
    if not confirm(options.force):
        sys.exit(1)

    failed = _run(proxmox, plan, action, options, left)
    if failed:
        logging.error("%s failed for VM(s): %s", action.name.capitalize(), vmids(failed))
    if log_vms_left(prefix, left, LEFT_REASONS) or failed:
        sys.exit(1)


def select_vms(proxmox, vms, action, options, left, named=()):
    """The VMs to act on among vms, in order, the VMs left out added to left by reason"""
    selected = []
    for vm in vms:
        # An excluded VM is left on purpose: it is not reported
        if not vm_selected(vm, options.filters, options.excludes):
            logging.debug("VM %s (%s) is excluded by --filter / --exclude, skipping", vm.vmid, vm.name)
            continue
        # The VMs of a node that is not online have an unknown status, and every call to the node fails
        if not proxmox.is_node_online(vm.node):
            logging.warning("VM %s (%s) is on node %s, which is not online, skipping", vm.vmid, vm.name, vm.node)
            left["offline"].append(vm)
            continue
        if _in_requested_state(vm, action):
            # start doesn't resume a paused VM: Proxmox answers it is already running
            state = action.already if vm.status in (VmStatus.RUNNING, VmStatus.STOPPED) else f"{vm.status}, not resumed"
            if vm.vmid in named:
                logging.warning("VM %s (%s) is already %s", vm.vmid, vm.name, state)
            else:
                logging.debug("VM %s (%s) is already %s, skipping", vm.vmid, vm.name, state)
            continue
        # Proxmox refuses to shut down a paused VM
        if action == SHUTDOWN and vm.status in (VmStatus.PAUSED, VmStatus.SUSPENDED):
            logging.warning("VM %s (%s) is %s, use vm stop to stop it, skipping", vm.vmid, vm.name, vm.status)
            left["paused"].append(vm)
            continue
        # The HA manager refuses any request for a VM in the error state, without telling why
        if vm.hastate == "error":
            logging.warning(
                "VM %s (%s) is in the HA error state, set it to disabled first (ha resource-set), skipping",
                vm.vmid,
                vm.name,
            )
            left["ha_error"].append(vm)
            continue
        if _locked(vm.lock, action):
            logging.warning("VM %s (%s) is locked (%s), skipping", vm.vmid, vm.name, vm.lock)
            left["locked"].append(vm)
            continue
        if action == STOP and options.overrule_shutdown and is_ha_managed(vm):
            logging.warning(
                "VM %s (%s) is managed by HA, it is stopped without --overrule-shutdown, which Proxmox refuses for it",
                vm.vmid,
                vm.name,
            )
        selected.append(vm)
    return selected


def _in_requested_state(vm, action):
    if action == START:
        return vm.status != VmStatus.STOPPED
    return vm.status == VmStatus.STOPPED


def _locked(lock, action):
    """Proxmox refuses to start or stop a locked VM, but starts a hibernated one: it resumes it"""
    return bool(lock) and not (action == START and lock == HIBERNATED_LOCK)


def _run(proxmox, plan, action, options, left):
    """Start the task of each VM of the plan, options.batch at once, waiting for each one, return the failed VMs: one
    failure doesn't stop the others"""
    failed = []
    offline = set()

    def start(planned):
        # The cluster is read again after each task: the HA manager or someone else may have moved the VM meanwhile
        vm = proxmox.get_vm(planned.vmid)
        if vm is None:
            logging.warning("VM %s (%s) is not in the cluster anymore, skipping", planned.vmid, planned.name)
            left["gone"].append(planned)
            return None
        # Every API call proxied to a node that is not online fails or hangs until the timeout
        if not proxmox.is_node_online(vm.node):
            if vm.node not in offline:
                logging.error("Node %s is not online anymore, its VMs left are not %s", vm.node, action.done)
                offline.add(vm.node)
            left["went_offline"].append(vm)
            return None
        print(f"{action.name.capitalize()} VM: {vm.vmid} / {vm.name} on {vm.node}")
        try:
            # A backup job may have locked the VM since the plan was made
            if _locked(vm.current_lock(), action):
                logging.warning("VM %s (%s) is now locked (%s), skipping", vm.vmid, vm.name, vm.lock)
                left["locked"].append(vm)
                return None
            # A Ctrl-C during the checks: no task started, run_tasks() exits
            if stop_requested():
                return None
            return _call(vm, action, options)
        except proxmoxer.core.ResourceException as e:
            logging.error("Error %s VM %s (%s): %s", action.doing.lower(), vm.vmid, vm.name, e)
            failed.append(vm)
            return None

    def end(vm, task):
        # A task lost, or an HA request the HA manager didn't carry out, fails this VM only: the next ones go on
        if task is not None and task.vanished():
            logging.error("The result of the %s of VM %s is unknown, task %s vanished", action.name, vm.vmid, task.upid)
        if task is None or task.failed() or task.unknown() or task.vanished():
            failed.append(vm)

    def describe(vm):
        return f"VM {vm.vmid} ({vm.node})"

    run_tasks(proxmox, plan, options.batch, start, end, follow=options.follow, describe=describe)
    return failed


def _call(vm, action, options):
    if action == START:
        return vm.start()
    if action == SHUTDOWN:
        return vm.shutdown(timeout=options.timeout)
    return vm.stop(overrule_shutdown=options.overrule_shutdown and not is_ha_managed(vm))
