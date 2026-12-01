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


class PVEVmMigrateTestcase(PVEControlTestcase):
    """vm migrate runs the migration precheck, then starts the migration unless in dry run"""

    MIGRATE_URL = "https://host:8006/api2/json/nodes/pve-devel-1/qemu/100/migrate"
    STATUS_URL = "https://host:8006/api2/json/nodes/pve-devel-1/qemu/100/status/current"
    UPID = "UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmigrate:100:root@pam:"

    def _post_setup(self):
        super()._post_setup()
        self.cluster.refresh = MagicMock()

    def _run(self, args, local_disks=None, lock=None):
        status = {"status": "running", "vmid": 100} | ({"lock": lock} if lock else {})
        responses.get(self.STATUS_URL, body=json.dumps({"data": status}))
        responses.get(self.MIGRATE_URL, body=json.dumps({"data": {"local_disks": local_disks or []}}))
        responses.post(self.MIGRATE_URL, body=json.dumps({"data": self.UPID}))
        with patch("pvecontrol.actions.vm.PVECluster.create_from_config", return_value=self.cluster), patch(
            "pvecontrol.actions.vm.print_task"
        ) as mock_print_task:
            result = CliRunner().invoke(pvecontrol, ["-c", "name", "vm", "migrate", *args])
        return result, mock_print_task

    def _calls(self, method):
        """The calls to the migrate endpoint"""
        return [
            call.request
            for call in responses.calls
            if call.request.method == method and call.request.url.startswith(self.MIGRATE_URL)
        ]

    @responses.activate
    def test_migrate(self):
        result, mock_print_task = self._run(["100", "--target", "pve-devel-2"])

        assert result.exit_code == 0
        [check] = self._calls("GET")
        assert check.params == {"node": "pve-devel-1", "target": "pve-devel-2"}
        [migration] = self._calls("POST")
        assert "target=pve-devel-2" in migration.body
        assert "online=0" in migration.body
        assert "with-local-disks" not in migration.body
        mock_print_task.assert_called_once_with(self.cluster, self.UPID, False, False)

    @responses.activate
    def test_migrate_online_with_local_disks(self):
        result, _ = self._run(["100", "--target", "pve-devel-2", "--online"], local_disks=[{"volid": "local:100/disk"}])

        assert result.exit_code == 0
        [migration] = self._calls("POST")
        assert "online=1" in migration.body
        assert "with-local-disks=1" in migration.body

    @responses.activate
    def test_migrate_dry_run(self):
        result, mock_print_task = self._run(["100", "--target", "pve-devel-2", "--dry-run"])

        assert result.exit_code == 0
        assert "Dry run, skipping migration" in result.output
        # The precheck still runs in dry run, the migration does not
        assert len(self._calls("GET")) == 1
        assert not self._calls("POST")
        mock_print_task.assert_not_called()

    @responses.activate
    def test_migrate_locked(self):
        # The lock is read from the node right before the migration, cluster/resources may be older
        with self.assertLogs("root", level="ERROR") as log:
            result, mock_print_task = self._run(["100", "--target", "pve-devel-2"], lock="backup")

        assert result.exit_code == 1
        assert any("VM 100 (vm-100) is locked (backup), it can't be migrated" in msg for msg in log.output)
        assert not self._calls("GET")
        assert not self._calls("POST")
        mock_print_task.assert_not_called()

    @responses.activate
    def test_migrate_locked_dry_run(self):
        # A dry run tells the real migration would be refused
        with self.assertLogs("root", level="ERROR") as log:
            result, _ = self._run(["100", "--target", "pve-devel-2", "--dry-run"], lock="backup")

        assert result.exit_code == 1
        assert any("VM 100 (vm-100) is locked (backup)" in msg for msg in log.output)
        assert not self._calls("POST")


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
