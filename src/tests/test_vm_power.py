import copy
import logging

from unittest.mock import patch

import proxmoxer.core

from click.testing import CliRunner

from pvecontrol import pvecontrol
from pvecontrol.models.node import NodeStatus
from pvecontrol.models.task import PVETask, TaskRunningStatus
from pvecontrol.models.vm import PVEVm
from tests.fixtures.api import fake_vm
from tests.fixtures.batch import FakeWatches, batched, interrupt
from tests.testcase import PVEControlTestcase, fake_current_lock

UPID = "UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmstart:105:root@pam:"


class VmPowerTestcase(PVEControlTestcase):
    """pve-devel-1 hosts VMs 100, 101 (running), 105 (stopped), 106 (running, locked by a backup), 107 (paused), 108
    (hibernated), 109 (running, managed by HA), 110 (stopped, in the HA error state), 111 (stopped). pve-devel-2 hosts
    VMs 102, 103 and 104 (running)"""

    def _build_fixtures(self):
        super()._build_fixtures()
        node = self.nodes[0]
        self.vms += [
            fake_vm(105, node, status="stopped"),
            fake_vm(106, node) | {"lock": "backup"},
            fake_vm(107, node, status="paused"),
            fake_vm(108, node, status="stopped") | {"lock": "suspended"},
            fake_vm(109, node, hastate="started"),
            fake_vm(110, node, status="stopped", hastate="error"),
            fake_vm(111, node, status="stopped"),
        ]

    # Set by _power(): the messages logged by the run, at INFO and above
    log = ()
    # Set by _power(): the fake TaskWatch, which records the tasks waited for
    watches = None
    # Set by _power(): the node each VM was called on, by vmid
    called_on = None

    # pylint: disable-next=too-many-arguments
    def _power(
        self, args, confirmation="yes", locks=None, errors=None, tasks=None, refresh=None, task_status="OK", sleep=None
    ):
        """Run vm start / shutdown / stop (the first of args), return its result and the calls to the VMs, by vmid:
        the keyword arguments of each call. errors are the API errors of the calls, by vmid; tasks the tasks waited
        for, one per call, a finished one with task_status by default"""
        command = args[0]
        calls = {}

        self.called_on = {}

        def call(vm, **kwargs):
            calls[vm.vmid] = kwargs
            self.called_on[vm.vmid] = vm.node
            if vm.vmid in (errors or {}):
                raise proxmoxer.core.ResourceException(500, "Internal Server Error", errors[vm.vmid])
            return UPID

        task = PVETask(None, UPID, summary={"endtime": 1, "status": task_status})
        self.watches = FakeWatches(results=tasks if tasks is not None else lambda: task)
        with (
            patch("pvecontrol.actions.vm.PVECluster.create_from_config", return_value=self.cluster),
            patch.object(self.cluster, "refresh", side_effect=refresh),
            batched(self.watches, sleep),
            patch.object(PVEVm, "current_lock", autospec=True, side_effect=fake_current_lock(locks)),
            patch.object(PVEVm, command, autospec=True, side_effect=call),
            self.assertLogs(level="DEBUG") as logs,
        ):
            result = CliRunner().invoke(pvecontrol, ["-c", "name", "vm", *args], input=f"{confirmation}\n")
        self.log = [record.getMessage() for record in logs.records if record.levelno >= logging.INFO]
        return result, calls

    def _logged(self, text):
        return any(text in message for message in self.log)


class VmPowerSelectionTestcase(VmPowerTestcase):

    def test_vmids(self):
        result, calls = self._power(["stop", "100", "102"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [100, 102]

    def test_range_and_order(self):
        # A range in ascending VMID order, the order of the arguments kept, the duplicates dropped
        result, calls = self._power(["stop", "103", "100-102", "102"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [103, 100, 101, 102]

    def test_unknown_vmid(self):
        result, calls = self._power(["start", "105", "999"])
        assert result.exit_code == 1
        assert not calls
        assert self._logged("VM 999 not found")

    def test_no_vm_given(self):
        result, calls = self._power(["start"])
        assert result.exit_code == 2
        assert "Give the VMs to start: VMIDs, ranges of VMIDs or --filter" in result.output
        assert not calls

    def test_filter_only(self):
        result, calls = self._power(["stop", "--filter", "node", "pve-devel-2"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [102, 103, 104]

    def test_filter_narrows_vmids(self):
        result, calls = self._power(["stop", "100-104", "--filter", "name", "vm-10[34]"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [103, 104]

    def test_exclude(self):
        result, calls = self._power(["stop", "100-104", "--exclude", "node", "pve-devel-2", "--exclude", "vmid", "101"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [100]


class VmPowerStateTestcase(VmPowerTestcase):

    def test_already_running_named(self):
        result, calls = self._power(["start", "100", "105"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [105]
        assert self._logged("VM 100 (vm-100) is already running")

    def test_already_running_in_a_range(self):
        # Only a debug message for a VM not named
        result, calls = self._power(["start", "100-105"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [105]
        assert not self._logged("already running")

    def test_already_stopped(self):
        for command in ["shutdown", "stop"]:
            result, calls = self._power([command, "105"])
            assert result.exit_code == 0, command
            assert not calls
            assert self._logged("VM 105 (vm-105) is already stopped")
            assert self._logged(f"No VM to {command.replace('shutdown', 'shut down')}")

    def test_paused_vm(self):
        # Proxmox refuses to shut down a paused VM, it stops it, start doesn't resume it
        result, calls = self._power(["shutdown", "107"])
        assert result.exit_code == 1
        assert not calls
        assert self._logged("VM 107 (vm-107) is paused, use vm stop to stop it, skipping")
        assert self._logged("VM(s) not shut down, paused VM(s), use vm stop: 107")
        result, calls = self._power(["stop", "107"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [107]
        result, calls = self._power(["start", "107"])
        assert result.exit_code == 0, result.output
        assert not calls
        assert self._logged("VM 107 (vm-107) is already paused, not resumed")

    def test_hibernated_vm_started(self):
        # Stopped, with the suspended lock: starting it resumes it
        result, calls = self._power(["start", "108"], locks={108: "suspended"})
        assert result.exit_code == 0, result.output
        assert list(calls) == [108]

    def test_locked_vm(self):
        result, calls = self._power(["stop", "100", "106"])
        assert result.exit_code == 1
        assert list(calls) == [100]
        assert self._logged("VM 106 (vm-106) is locked (backup), skipping")
        assert self._logged("VM(s) not stopped, locked VM(s): 106")

    def test_vm_locked_since_the_plan(self):
        result, calls = self._power(["stop", "100", "101"], locks={100: "snapshot"})
        assert result.exit_code == 1
        assert list(calls) == [101]
        assert self._logged("VM 100 (vm-100) is now locked (snapshot), skipping")
        assert self._logged("VM(s) not stopped, locked VM(s): 100")

    def test_suspended_lock_only_for_start(self):
        result, calls = self._power(["stop", "100"], locks={100: "suspended"})
        assert result.exit_code == 1
        assert not calls

    def test_ha_error_state(self):
        result, calls = self._power(["start", "105", "110"])
        assert result.exit_code == 1
        assert list(calls) == [105]
        assert self._logged("VM 110 (vm-110) is in the HA error state, set it to disabled first (ha resource-set)")
        assert self._logged("VM(s) not started, VM(s) in the HA error state, set them to disabled first: 110")


class VmPowerExecutionTestcase(VmPowerTestcase):

    def test_plan_and_a_single_confirmation(self):
        result, calls = self._power(["start", "105", "111"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [105, 111]
        assert "Starting VM 105 (vm-105) on pve-devel-1\nStarting VM 111 (vm-111) on pve-devel-1\n" in result.stdout
        assert result.stdout.count("Confirm") == 1

    def test_confirmation_declined(self):
        result, calls = self._power(["shutdown", "100", "101"], confirmation="no")
        assert result.exit_code == 1
        assert not calls
        assert self._logged("Aborting")

    def test_force(self):
        result, calls = self._power(["shutdown", "100", "--force"], confirmation="no")
        assert result.exit_code == 0, result.output
        assert list(calls) == [100]
        assert "Confirm" not in result.stdout

    def test_dry_run(self):
        result, calls = self._power(["stop", "100", "101", "--dry-run"], confirmation="no")
        assert result.exit_code == 0, result.output
        assert not calls
        assert "Stopping VM 100 (vm-100) on pve-devel-1" in result.stdout
        assert "Dry run, nothing done" in result.stdout
        assert "Confirm" not in result.stdout

    def test_dry_run_with_vms_left_out(self):
        result, calls = self._power(["stop", "100", "106", "--dry-run"])
        assert result.exit_code == 1
        assert not calls

    def test_options_passed(self):
        _, calls = self._power(["shutdown", "100", "101", "--timeout", "30"])
        assert calls == {100: {"timeout": 30}, 101: {"timeout": 30}}
        _, calls = self._power(["shutdown", "100"])
        assert calls == {100: {"timeout": None}}
        _, calls = self._power(["stop", "100"])
        assert calls == {100: {"overrule_shutdown": False}}

    def test_overrule_shutdown_not_for_ha(self):
        # Proxmox refuses it for a VM managed by HA
        result, calls = self._power(["stop", "100", "109", "--overrule-shutdown"])
        assert result.exit_code == 0, result.output
        assert calls == {100: {"overrule_shutdown": True}, 109: {"overrule_shutdown": False}}
        assert self._logged("VM 109 (vm-109) is managed by HA, it is stopped without --overrule-shutdown")

    def test_ha_ignored_keeps_overrule_shutdown(self):
        self.cluster.get_vm(109).hastate = "ignored"
        _, calls = self._power(["stop", "109", "--overrule-shutdown"])
        assert calls == {109: {"overrule_shutdown": True}}

    def test_api_error_does_not_stop_the_others(self):
        result, calls = self._power(["stop", "100", "101"], errors={100: "boom"})
        assert result.exit_code == 1
        assert list(calls) == [100, 101]
        assert self._logged("Error stopping VM 100 (vm-100): 500 Internal Server Error: boom")
        assert self._logged("Stop failed for VM(s): 100")

    def test_failed_task(self):
        result, _ = self._power(["start", "105"], task_status="start failed: QEMU exited with code 1")
        assert result.exit_code == 1
        assert self._logged("Start failed for VM(s): 105")

    def test_ha_request_not_carried_out(self):
        # No task tells the result when the HA manager didn't do what was asked, or put the VM in the error state
        done = PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})
        result, calls = self._power(["stop", "109", "100"], tasks=[None, done])
        assert result.exit_code == 1
        assert list(calls) == [109, 100]
        assert self._logged("Stop failed for VM(s): 109")

    def test_vanished_task(self):
        vanished = PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})
        vanished.runningstatus = TaskRunningStatus.VANISHED
        result, _ = self._power(["shutdown", "100"], tasks=[vanished])
        assert result.exit_code == 1
        assert self._logged(f"The result of the shutdown of VM 100 is unknown, task {UPID} vanished")

    def test_node_goes_offline(self):
        def node_goes_offline():
            self.cluster.find_node("pve-devel-1").status = NodeStatus.OFFLINE

        # The VMs of the other nodes go on
        result, calls = self._power(["stop", "100", "101", "102"], refresh=node_goes_offline)
        assert result.exit_code == 1
        assert list(calls) == [100, 102]
        assert self._logged("Node pve-devel-1 is not online anymore, its VMs left are not stopped")
        assert self._logged("VM(s) not stopped, the node went offline before VM(s): 101")

    def test_batch(self):
        result, calls = self._power(["stop", "100-104", "--batch", "2"])
        assert result.exit_code == 0, result.output
        assert len(calls) == 5
        assert self.watches.max_running() == 2

    def test_follow_with_batch(self):
        result, calls = self._power(["start", "105", "111", "--batch", "2", "--follow"])
        assert result.exit_code == 2
        assert "--follow can't be used with --batch above 1" in result.output
        assert not calls

    def test_wait_deprecated(self):
        result, calls = self._power(["start", "105", "--wait"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [105]
        assert self._logged("--wait is the default, the option is deprecated and will be removed")

    def test_interrupted(self):
        # A real Ctrl-C while the tasks run: no new task, exit 130 listing the tasks still running
        result, calls = self._power(["stop", "100-104", "--batch", "2"], sleep=interrupt)
        assert result.exit_code == 130
        assert list(calls) == [100, 101]
        assert self._logged(
            f"these tasks still run in Proxmox (follow them with task get UPID --follow): {UPID}, {UPID}"
        )

    def _move(self, vmid, nodename):
        """Move a VM to another node, as a refresh of the cluster sees it: a new object"""
        old = self.cluster.get_vm(vmid)
        new = copy.copy(old)
        new.node = nodename
        self.cluster.find_node(old.node).vms.remove(old)
        self.cluster.find_node(nodename).vms.append(new)

    def test_vm_moved_while_waiting(self):
        # VM 101 moved to pve-devel-2 while VM 100 was stopped, then pve-devel-1 went offline: it is stopped there
        def refresh():
            if self.cluster.get_vm(101).node == "pve-devel-1":
                self._move(101, "pve-devel-2")
                self.cluster.find_node("pve-devel-1").status = NodeStatus.OFFLINE

        result, calls = self._power(["stop", "100", "101"], refresh=refresh)
        assert result.exit_code == 0, self.log
        assert list(calls) == [100, 101]
        assert self.called_on == {100: "pve-devel-1", 101: "pve-devel-2"}
        assert "Stop VM: 101 / vm-101 on pve-devel-2" in result.stdout

    def test_vm_gone_while_waiting(self):
        def refresh():
            vm = self.cluster.get_vm(101)
            if vm:
                self.cluster.find_node(vm.node).vms.remove(vm)

        result, calls = self._power(["stop", "100", "101"], refresh=refresh)
        assert result.exit_code == 1
        assert list(calls) == [100]
        assert self._logged("VM 101 (vm-101) is not in the cluster anymore, skipping")
        assert self._logged("VM(s) not stopped, VM(s) not in the cluster anymore: 101")
