import json

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import responses

from click.testing import CliRunner

from pvecontrol import pvecontrol
from pvecontrol.actions.vm import unlock
from pvecontrol.utils import OutputFormats
from tests.testcase import PVEControlTestcase
from tests.fixtures.api import fake_vm


class PVEVmUnlockTestcase(PVEControlTestcase):

    def _build_fixtures(self):
        super()._build_fixtures()
        # vm 100 runs on pve-devel-1 and is locked
        self.vms[0]["lock"] = "backup"

    def _invoke(self, args, confirm=None):
        with patch("pvecontrol.actions.vm.PVECluster.create_from_config", return_value=self.cluster):
            obj = {"args": SimpleNamespace(cluster="name", output=OutputFormats.TEXT)}
            return CliRunner().invoke(unlock, args, obj=obj, input=confirm)

    @responses.activate
    def test_unlock(self):
        responses.put(
            "https://host:8006/api2/json/nodes/pve-devel-1/qemu/100/config",
            body=json.dumps({"data": None}),
        )

        result = self._invoke(["100"], confirm="yes\n")

        assert result.exit_code == 0
        # lock details are displayed before asking for confirmation
        assert "Removing lock 'backup' on VM 100 (vm-100)" in result.output
        assert "Lock 'backup' removed from VM 100 (vm-100)" in result.output
        assert len(responses.calls) == 1
        body = responses.calls[0].request.body
        assert "delete=lock" in body
        assert "skiplock=1" in body

    @responses.activate
    def test_unlock_force(self):
        responses.put(
            "https://host:8006/api2/json/nodes/pve-devel-1/qemu/100/config",
            body=json.dumps({"data": None}),
        )

        # no input available, the command must not ask for confirmation
        result = self._invoke(["100", "--force"])

        assert result.exit_code == 0
        assert "Confirm" not in result.output
        assert "Lock 'backup' removed from VM 100 (vm-100)" in result.output
        assert len(responses.calls) == 1

    @responses.activate
    def test_unlock_refused(self):
        with self.assertLogs(level="ERROR") as logs:
            result = self._invoke(["100"], confirm="no\n")

        # Declining the confirmation is an abort, scripts must not take it for a success
        assert result.exit_code == 1
        assert "Removing lock 'backup' on VM 100 (vm-100)" in result.output
        assert "Aborting" in "\n".join(logs.output)
        assert "Aborting" not in result.stdout
        assert len(responses.calls) == 0

    @responses.activate
    def test_unlock_not_locked(self):
        result = self._invoke(["101"])

        assert result.exit_code == 0
        assert "VM 101 (vm-101) is not locked" in result.output
        assert len(responses.calls) == 0

    @responses.activate
    def test_unlock_unknown_vm(self):
        with self.assertLogs(level="ERROR") as logs:
            result = self._invoke(["999"])

        assert result.exit_code == 1
        assert "VM 999 to unlock not found" in "\n".join(logs.output)
        assert "not found" not in result.stdout
        assert len(responses.calls) == 0

    @responses.activate
    def test_unlock_dry_run(self):
        result = self._invoke(["100", "--dry-run"], confirm="yes\n")

        assert result.exit_code == 0
        assert "Dry run" in result.output
        assert len(responses.calls) == 0


class PVEVmActionsTestcase(PVEControlTestcase):

    def _post_setup(self):
        super()._post_setup()
        self.vm = self.cluster.vms[0]
        self.vm._api = MagicMock()  # pylint: disable=protected-access

    def test_start(self):
        self.vm.start()
        self.vm._api.nodes.assert_called_with(self.vm.node)  # pylint: disable=protected-access
        self.vm._api.nodes(self.vm.node).qemu.assert_called_with(self.vm.vmid)  # pylint: disable=protected-access
        self.vm._api.nodes(self.vm.node).qemu(  # pylint: disable=protected-access
            self.vm.vmid
        ).status.start.post.assert_called_once_with()

    def test_shutdown(self):
        self.vm.shutdown()
        self.vm._api.nodes(self.vm.node).qemu(  # pylint: disable=protected-access
            self.vm.vmid
        ).status.shutdown.post.assert_called_once_with()

    def test_shutdown_with_timeout(self):
        self.vm.shutdown(timeout=42)
        self.vm._api.nodes(self.vm.node).qemu(  # pylint: disable=protected-access
            self.vm.vmid
        ).status.shutdown.post.assert_called_once_with(timeout=42)

    def test_stop(self):
        self.vm.stop()
        self.vm._api.nodes(self.vm.node).qemu(  # pylint: disable=protected-access
            self.vm.vmid
        ).status.stop.post.assert_called_once_with()

    def test_stop_overrule_shutdown(self):
        self.vm.stop(overrule_shutdown=True)
        self.vm._api.nodes(self.vm.node).qemu(  # pylint: disable=protected-access
            self.vm.vmid
        ).status.stop.post.assert_called_once_with(**{"overrule-shutdown": 1})


class PVEVmCliActionsTestcase(PVEControlTestcase):
    """Already-running / already-stopped VM should be a no-op, without calling the Proxmox API"""

    def _build_fixtures(self):
        super()._build_fixtures()
        self.vms.append(fake_vm(105, self.nodes[1], status="stopped"))

    @patch("pvecontrol.actions.vm.PVECluster.create_from_config")
    def test_start_already_running(self, mock_create):
        mock_create.return_value = self.cluster
        with self.assertLogs(level="WARNING") as logs:
            result = CliRunner().invoke(pvecontrol, ["-c", "name", "vm", "start", "100"])
        assert result.exit_code == 0
        assert "already running" in "\n".join(logs.output)

    @patch("pvecontrol.actions.vm.PVECluster.create_from_config")
    def test_shutdown_already_stopped(self, mock_create):
        mock_create.return_value = self.cluster
        with self.assertLogs(level="WARNING") as logs:
            result = CliRunner().invoke(pvecontrol, ["-c", "name", "vm", "shutdown", "105"])
        assert result.exit_code == 0
        assert "already stopped" in "\n".join(logs.output)

    @patch("pvecontrol.actions.vm.PVECluster.create_from_config")
    def test_stop_already_stopped(self, mock_create):
        mock_create.return_value = self.cluster
        with self.assertLogs(level="WARNING") as logs:
            result = CliRunner().invoke(pvecontrol, ["-c", "name", "vm", "stop", "105"])
        assert result.exit_code == 0
        assert "already stopped" in "\n".join(logs.output)


class PVEVmConfirmationTestcase(PVEControlTestcase):
    """vm start/shutdown/stop must not act without --force or explicit user confirmation"""

    def _build_fixtures(self):
        super()._build_fixtures()
        self.vms.append(fake_vm(105, self.nodes[1], status="stopped"))

    def _post_setup(self):
        super()._post_setup()
        self.cluster.refresh = MagicMock()

    def _run(self, args, **kwargs):
        with patch("pvecontrol.actions.vm.PVECluster.create_from_config", return_value=self.cluster), patch(
            "pvecontrol.actions.vm.print_task"
        ) as mock_print_task:
            result = CliRunner().invoke(pvecontrol, ["-c", "name", *args], **kwargs)
        return result, mock_print_task

    def test_start_dry_run_does_not_execute(self):
        vm = self.cluster.get_vm(105)
        vm._api = MagicMock()  # pylint: disable=protected-access

        result, mock_print_task = self._run(["vm", "start", "105", "--dry-run"])

        assert result.exit_code == 0
        assert "Dry run" in result.output
        vm._api.nodes.assert_not_called()  # pylint: disable=protected-access
        mock_print_task.assert_not_called()

    def test_start_force_executes_without_prompting(self):
        vm = self.cluster.get_vm(105)
        vm._api = MagicMock()  # pylint: disable=protected-access

        result, mock_print_task = self._run(["vm", "start", "105", "--force"])

        assert result.exit_code == 0
        assert "Confirm" not in result.output
        vm._api.nodes(vm.node).qemu(  # pylint: disable=protected-access
            vm.vmid
        ).status.start.post.assert_called_once_with()
        mock_print_task.assert_called_once()

    def test_start_confirmed_executes(self):
        vm = self.cluster.get_vm(105)
        vm._api = MagicMock()  # pylint: disable=protected-access

        result, mock_print_task = self._run(["vm", "start", "105"], input="yes\n")

        assert result.exit_code == 0
        vm._api.nodes(vm.node).qemu(  # pylint: disable=protected-access
            vm.vmid
        ).status.start.post.assert_called_once_with()
        mock_print_task.assert_called_once()

    def test_start_declined_does_not_execute(self):
        vm = self.cluster.get_vm(105)
        vm._api = MagicMock()  # pylint: disable=protected-access

        with self.assertLogs(level="ERROR") as logs:
            result, mock_print_task = self._run(["vm", "start", "105"], input="no\n")

        assert result.exit_code == 1
        assert "Aborting" in "\n".join(logs.output)
        vm._api.nodes.assert_not_called()  # pylint: disable=protected-access
        mock_print_task.assert_not_called()

    def test_shutdown_dry_run_does_not_execute(self):
        vm = self.cluster.get_vm(100)
        vm._api = MagicMock()  # pylint: disable=protected-access

        result, mock_print_task = self._run(["vm", "shutdown", "100", "--dry-run"])

        assert result.exit_code == 0
        assert "Dry run" in result.output
        vm._api.nodes.assert_not_called()  # pylint: disable=protected-access
        mock_print_task.assert_not_called()

    def test_shutdown_force_executes_without_prompting(self):
        vm = self.cluster.get_vm(100)
        vm._api = MagicMock()  # pylint: disable=protected-access

        result, mock_print_task = self._run(["vm", "shutdown", "100", "--force"])

        assert result.exit_code == 0
        vm._api.nodes(vm.node).qemu(  # pylint: disable=protected-access
            vm.vmid
        ).status.shutdown.post.assert_called_once_with()
        mock_print_task.assert_called_once()

    def test_stop_dry_run_does_not_execute(self):
        vm = self.cluster.get_vm(100)
        vm._api = MagicMock()  # pylint: disable=protected-access

        result, mock_print_task = self._run(["vm", "stop", "100", "--dry-run"])

        assert result.exit_code == 0
        assert "Dry run" in result.output
        vm._api.nodes.assert_not_called()  # pylint: disable=protected-access
        mock_print_task.assert_not_called()

    def test_stop_force_executes_without_prompting(self):
        vm = self.cluster.get_vm(100)
        vm._api = MagicMock()  # pylint: disable=protected-access

        result, mock_print_task = self._run(["vm", "stop", "100", "--force"])

        assert result.exit_code == 0
        vm._api.nodes(vm.node).qemu(  # pylint: disable=protected-access
            vm.vmid
        ).status.stop.post.assert_called_once_with()
        mock_print_task.assert_called_once()

    def test_stop_overrule_shutdown_executes(self):
        vm = self.cluster.get_vm(100)
        vm._api = MagicMock()  # pylint: disable=protected-access

        result, mock_print_task = self._run(["vm", "stop", "100", "--force", "--overrule-shutdown"])

        assert result.exit_code == 0
        vm._api.nodes(vm.node).qemu(  # pylint: disable=protected-access
            vm.vmid
        ).status.stop.post.assert_called_once_with(**{"overrule-shutdown": 1})
        mock_print_task.assert_called_once()


class PVEVmHaStateTestcase(PVEControlTestcase):
    """VM 100 is managed by HA and migrating, VM 102 is frozen, the others are not managed by HA"""

    def _build_fixtures(self):
        super()._build_fixtures()
        self.vms[0]["hastate"] = "migrate"
        self.vms[2]["hastate"] = "freeze"

    def test_ha_state(self):
        assert {vm.vmid: vm.ha_state for vm in self.cluster.vms} == {
            100: "migrate",
            101: "-",
            102: "freeze",
            103: "-",
            104: "-",
        }

    def test_vm_list_filter(self):
        # The VMs not managed by HA on a node, as the warning of ha maintenance-enable tells
        args = ["-c", "name", "-o", "json", "vm", "list", "--filter", "node", "^pve-devel-1$"]
        with patch("pvecontrol.cli.PVECluster.create_from_config", return_value=self.cluster):
            result = CliRunner().invoke(pvecontrol, [*args, "--filter", "ha_state", "^-$"])
        assert result.exit_code == 0, result.output
        assert [(row["vmid"], row["ha_state"]) for row in json.loads(result.output)] == [(101, "-")]


class PVEVmListFilterTestcase(PVEControlTestcase):

    def _list(self, *args):
        with patch("pvecontrol.cli.PVECluster.create_from_config", return_value=self.cluster):
            result = CliRunner().invoke(pvecontrol, ["-c", "name", "-o", "json", "vm", "list", *args])
        vmids = [vm["vmid"] for vm in json.loads(result.output)] if result.exit_code == 0 else None
        return result, vmids

    def test_filter(self):
        _, vmids = self._list("--filter", "node", "pve-devel-2")
        assert sorted(vmids) == [102, 103, 104]

    def test_filters_all(self):
        _, vmids = self._list("--filter", "node", "pve-devel-2", "--filter", "vmid", "^10[34]$")
        assert sorted(vmids) == [103, 104]

    def test_filter_on_displayed_value(self):
        _, vmids = self._list("--filter", "maxmem", "^1.0 GiB$", "--filter", "status", "^running$")
        assert sorted(vmids) == [100, 101, 102, 103, 104]

    def test_unknown_column(self):
        result, _ = self._list("--filter", "unknown", "x")
        assert result.exit_code == 2
        assert "'unknown' is not one of" in result.output

    def test_invalid_regexp(self):
        result, _ = self._list("--filter", "name", "(")
        assert result.exit_code == 2
        assert "invalid regular expression: '('" in result.output


class PVEVmStoragesTestcase(PVEControlTestcase):
    """The storages a VM needs on a node to run there"""

    CONFIG = {
        "scsi0": "ceph:vm-100-disk-0,size=32G",
        "virtio1": "local-lvm:vm-100-disk-1,size=8G",
        "efidisk0": "local-lvm:vm-100-disk-2,size=1M",
        "unused0": "nfs:100/vm-100-disk-3.qcow2",
        "ide2": "local:vm-100-cloudinit,media=cdrom",
        "ide0": "isos:iso/debian.iso,media=cdrom,size=600M",
        "ide1": "none,media=cdrom",
        "sata0": "cdrom,media=cdrom",
        "sata1": "/dev/disk/by-id/ata-disk,size=100G",
        "vmstate": "hibernate:vm-100-state-suspend-2026-12-08",
        "net0": "virtio=00:00:00:00:00:00,bridge=vmbr0",
    }

    def _build_fixtures(self):
        super()._build_fixtures()
        self.vms[0] = fake_vm(100, self.nodes[0], config=self.CONFIG)

    def test_storages(self):
        vm = self.cluster.get_vm(100)
        with patch.object(type(vm), "config", self.CONFIG):
            assert vm.storages == ["ceph", "hibernate", "isos", "local", "local-lvm", "nfs"]

    def test_unknown_disks(self):
        # Disk volumes under keys DISK_KEY doesn't match, on a known storage
        config = self.CONFIG | {
            "nvme0": "ceph:vm-100-disk-4,size=1G",
            "nvme1": "nfs:9000/base-9000-disk-0.qcow2/100/vm-100-disk-5.qcow2,size=1G",
            "hookscript": "local:snippets/hook.pl",
            "description": "ceph:vm-100-disk-9 was dropped",
            # Free text cut at its first comma looks like a disk: never read
            "args": "ceph:vm-100-disk-8,size=1G",
            # Under a key no list knows: an option that is no key=value tells it is no disk
            "comment": "ceph:vm-100-disk-7, removed",
            "other": "unknown:vm-100-disk-6",
        }
        vm = self.cluster.get_vm(100)
        with patch.object(type(vm), "config", config | {"description": "ceph:vm-100-disk-9, removed"}):
            assert vm.unknown_disks({"ceph"}) == [("nvme0", "ceph:vm-100-disk-4")]
        with patch.object(type(vm), "config", config):
            assert vm.unknown_disks({"ceph", "nfs", "local", "hibernate"}) == [
                ("nvme0", "ceph:vm-100-disk-4"),
                ("nvme1", "nfs:9000/base-9000-disk-0.qcow2/100/vm-100-disk-5.qcow2"),
            ]

    def test_storage_available(self):
        assert self.cluster.is_storage_available("pve-devel-1", "s3")
        assert not self.cluster.is_storage_available("pve-devel-1", "local")
        self.cluster.storages[0].status = "unknown"
        assert not self.cluster.is_storage_available(self.cluster.storages[0].node, "s3")
