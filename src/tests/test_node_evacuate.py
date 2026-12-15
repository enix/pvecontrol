import copy
import re

from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

import proxmoxer.core
import responses

from click.testing import CliRunner

from pvecontrol.actions.node import evacuate
from pvecontrol.models.node import NodeStatus
from pvecontrol.models.task import PVETask
from pvecontrol.models.vm import PVEVm
from tests.fixtures.api import fake_ha_manager_status, fake_vm
from tests.fixtures.batch import FakeWatches, batched
from tests.testcase import PVEMigrationTestcase, after_the_first_refresh, fake_current_lock

MAINTENANCE_URL = re.compile(r"https://host:8006/api2/json/nodes/[^/]+/maintenance")
UPID = "UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmigrate:100:root@pam:"


def fake_migrate(errors=None):
    """PVEVm.migrate() raising the API error of each VM in errors, by vmid"""

    def migrate(vm, *_args, dry_run=False, cancelled=None):
        if vm.vmid in (errors or {}):
            raise proxmoxer.core.ResourceException(500, "Internal Server Error", errors[vm.vmid])
        return (
            None
            if dry_run or (cancelled and cancelled())
            else f"UPID:{vm.node}:00001234:00005678:6AE38CD2:qmigrate:{vm.vmid}:root@pam:"
        )

    return migrate


class EvacuateBaseTestcase(PVEMigrationTestcase):
    """pve-devel-1 hosts VM 100 (running) and VM 101 (stopped)"""

    def _build_fixtures(self):
        super()._build_fixtures()
        self.vms[1] = fake_vm(101, self.nodes[0], status="stopped")

    def _cluster_config(self):
        config = super()._cluster_config()
        config["node"]["memoryminimum"] = 1073741824
        return config

    def _post_setup(self):
        super()._post_setup()
        # The HA state of the targets is read lazily, while the api is mocked
        _ = self.cluster.node_ha_states

    # Set by _evacuate(): the node each VM was migrated from, by vmid
    sources = None

    # pylint: disable-next=too-many-arguments
    def _evacuate(
        self,
        args,
        confirmation="yes",
        task_exitstatus="OK",
        locks=None,
        migrate_errors=None,
        refresh=None,
        waited=None,
        watches=None,
    ):
        """Run evacuate, locks are the locks read right before each migration, migrate_errors the API errors of the
        migrations, both by vmid, refresh what the cluster refresh after each migration does, waited what the wait for
        each migration does and returns (a finished task with task_exitstatus by default), watches the fake
        TaskWatch"""
        # cluster/tasks lists a finished task with its exit status and endtime
        task = PVETask(None, UPID, summary={"endtime": 1, "status": task_exitstatus})
        with (
            patch("pvecontrol.actions.node.PVECluster.create_from_config", return_value=self.cluster),
            patch.object(self.cluster, "refresh", side_effect=refresh),
            batched(watches or FakeWatches(results=waited or (lambda: task))),
            patch.object(PVEVm, "current_lock", autospec=True, side_effect=fake_current_lock(locks)),
            patch.object(PVEVm, "migrate", autospec=True, side_effect=fake_migrate(migrate_errors)) as migrate,
        ):
            result = CliRunner().invoke(
                evacuate, args, obj={"args": SimpleNamespace(cluster="test")}, input=f"{confirmation}\n"
            )
        # The node each VM was migrated from, by vmid
        self.sources = {call.args[0].vmid: call.args[0].node for call in migrate.call_args_list}
        # The target, online and dry run of each migration, by vmid
        calls = {
            call.args[0].vmid: (*call.args[1:], call.kwargs.get("dry_run", False)) for call in migrate.call_args_list
        }
        return result, calls


class EvacuateTestcase(EvacuateBaseTestcase):

    def test_unknown_node(self):
        with self.assertLogs("root", level="ERROR") as log:
            result, calls = self._evacuate(["pve-unknown"])
        assert result.exit_code == 1
        assert calls == {}
        assert any("pve-unknown does not exist" in msg for msg in log.output)
        assert "does not exist" not in result.stdout

    def test_no_target_available(self):
        with self.assertLogs("root", level="WARNING") as log:
            result, calls = self._evacuate(["pve-devel-1", "-t", "pve-devel-1", "--online"])
        assert result.exit_code == 1
        assert calls == {}
        assert any("No target node available" in msg for msg in log.output)
        assert any("not fully evacuated, no target for VM(s): 100" in msg for msg in log.output)

    def test_empty_node_without_target(self):
        # pve-devel-3 hosts no VM: there is nothing to evacuate, whatever the targets
        with self.assertLogs("root", level="INFO") as log:
            result, calls = self._evacuate(["pve-devel-3", "--target", "pve-devel-3"])
        assert result.exit_code == 0
        assert calls == {}
        assert any("No VM to migrate" in msg for msg in log.output)

    def test_migration(self):
        result, calls = self._evacuate(["pve-devel-1", "--online"])
        assert result.exit_code == 0
        assert list(calls) == [100]
        assert calls[100][1] is True

    def test_targets(self):
        # The first target given with room takes the VM, a pattern that matches no node is skipped
        with self.assertLogs("root", level="WARNING") as log:
            result, calls = self._evacuate(["pve-devel-1", "-t", "pve-devel-3", "--target", "nope", "--online"])
        assert result.exit_code == 0
        assert calls == {100: ("pve-devel-3", True, False)}
        assert any("No node match the pattern nope, skipping" in msg for msg in log.output)

    def test_target_without_the_storage_skipped(self):
        # The local storage of the VM disks is unknown on pve-devel-2: pve-devel-3 takes the VM
        next(s for s in self.cluster.storages if s.node == "pve-devel-2" and s.storage == "local").status = "unknown"
        result, calls = self._evacuate(["pve-devel-1", "--online"])
        assert result.exit_code == 0
        assert calls == {100: ("pve-devel-3", True, False)}

    def test_disk_of_unknown_kind(self):
        # A disk under a key pvecontrol doesn't know, on the s3 storage, unknown on pve-devel-2: pve-devel-3 takes it
        vm = self.cluster.get_vm(100)
        vm._config = vm.config | {"nvme0": "s3:vm-100-disk-1,size=1G"}  # pylint: disable=protected-access
        next(s for s in self.cluster.storages if s.node == "pve-devel-2" and s.storage == "s3").status = "unknown"
        with self.assertLogs("root", level="WARNING") as log:
            result, calls = self._evacuate(["pve-devel-1", "--online"])
        assert result.exit_code == 0
        assert calls == {100: ("pve-devel-3", True, False)}
        assert any("Disk nvme0 (s3:vm-100-disk-1) of VM 100 (vm-100) is of a kind" in msg for msg in log.output)

    def test_positional_target_refused(self):
        result, calls = self._evacuate(["pve-devel-1", "pve-devel-3", "--online"])
        assert result.exit_code == 2
        assert "Got unexpected extra argument (pve-devel-3)" in result.output
        assert calls == {}

    def test_running_vm_skipped_without_online(self):
        with self.assertLogs("root", level="WARNING") as log:
            result, calls = self._evacuate(["pve-devel-1"])
        assert result.exit_code == 1
        assert calls == {}
        assert any("VM 100 (vm-100) is running, use --online" in msg for msg in log.output)
        assert any("running VM(s) need --online: 100" in msg for msg in log.output)

    def test_stopped_vm_migrated_without_online(self):
        with self.assertLogs("root", level="WARNING") as log:
            result, calls = self._evacuate(["pve-devel-1", "--no-skip-stopped"])
        assert result.exit_code == 1
        assert list(calls) == [101]
        assert calls[101][1] is False
        assert any("running VM(s) need --online: 100" in msg for msg in log.output)

    def test_running_and_stopped_vms_with_online(self):
        result, calls = self._evacuate(["pve-devel-1", "--no-skip-stopped", "--online"])
        assert result.exit_code == 0
        assert list(calls) == [100, 101]
        assert calls[100][1] is True

    def test_dry_run(self):
        # The Proxmox precheck runs, the migration does not
        result, calls = self._evacuate(["pve-devel-1", "--online", "--dry-run"])
        assert result.exit_code == 0
        assert calls == {100: ("pve-devel-2", True, True)}
        assert "Dry run, skipping migration" in result.stdout

    def test_dry_run_precheck_refused(self):
        with self.assertLogs("root", level="ERROR") as log:
            result, _ = self._evacuate(
                ["pve-devel-1", "--online", "--dry-run"], migrate_errors={100: "can't migrate local device"}
            )
        assert result.exit_code == 1
        assert any("Error migrating VM 100 (vm-100)" in msg for msg in log.output)
        assert "Dry run, skipping migration" not in result.stdout

    def test_force(self):
        # No confirmation is read
        result, calls = self._evacuate(["pve-devel-1", "--online", "--force"], confirmation="no")
        assert result.exit_code == 0
        assert list(calls) == [100]

    def test_aborted(self):
        with self.assertLogs("root", level="ERROR") as log:
            result, calls = self._evacuate(["pve-devel-1", "--online"], confirmation="no")
        assert result.exit_code == 1
        assert any("Aborting" in msg for msg in log.output)
        assert "Aborting" not in result.stdout
        assert calls == {}

    def test_failed_migration(self):
        with self.assertLogs("root", level="ERROR") as log:
            result, _ = self._evacuate(["pve-devel-1", "--online"], task_exitstatus="migration aborted")
        assert result.exit_code == 1
        assert any("Migration failed for VM(s): 100" in msg for msg in log.output)

    def test_migration_with_warnings_is_not_a_failure(self):
        result, calls = self._evacuate(["pve-devel-1", "--online"], task_exitstatus="WARNINGS: 1")
        assert result.exit_code == 0
        assert list(calls) == [100]


class EvacuateLockedVmTestcase(EvacuateBaseTestcase):
    """pve-devel-1 also hosts VM 105 (running) and VM 106 (running, locked by a backup in cluster/resources)"""

    def _build_fixtures(self):
        super()._build_fixtures()
        self.vms.append(fake_vm(105, self.nodes[0]))
        self.vms.append(fake_vm(106, self.nodes[0]) | {"lock": "backup"})

    def test_locked_vm_skipped(self):
        with self.assertLogs("root", level="WARNING") as log:
            result, calls = self._evacuate(["pve-devel-1", "--online"])
        assert result.exit_code == 1
        assert list(calls) == [100, 105]
        assert any("VM 106 (vm-106) is locked (backup), skipping" in msg for msg in log.output)
        assert any("not fully evacuated, locked VM(s): 106" in msg for msg in log.output)

    def test_locked_vm_is_not_placed(self):
        # The locked VM stays on the node: it takes no room on the targets, even without --online
        with self.assertLogs("root", level="WARNING") as log:
            result, calls = self._evacuate(["pve-devel-1"])
        assert result.exit_code == 1
        assert calls == {}
        assert any("locked VM(s): 106" in msg for msg in log.output)
        assert any("running VM(s) need --online: 100, 105" in msg for msg in log.output)

    def test_excluded_locked_vm_is_not_left_behind(self):
        result, calls = self._evacuate(["pve-devel-1", "--online", "--exclude", "vmid", "^106$"])
        assert result.exit_code == 0
        assert list(calls) == [100, 105]

    def test_vm_locked_since_the_plan(self):
        # A backup job locked VM 100 after cluster/resources was read: it is not migrated, the others are
        with self.assertLogs("root", level="WARNING") as log:
            result, calls = self._evacuate(
                ["pve-devel-1", "--online", "--exclude", "vmid", "^106$"], locks={100: "backup"}
            )
        assert result.exit_code == 1
        assert list(calls) == [105]
        assert any("VM 100 (vm-100) is now locked (backup), skipping" in msg for msg in log.output)
        assert any("not fully evacuated, locked VM(s): 100" in msg for msg in log.output)
        assert not any("Migration failed" in msg for msg in log.output)

    def test_lock_read_in_dry_run(self):
        # A dry run tells the real migration would be refused
        with self.assertLogs("root", level="WARNING") as log:
            result, calls = self._evacuate(["pve-devel-1", "--online", "--dry-run"], locks={100: "backup"})
        assert result.exit_code == 1
        assert list(calls) == [105]
        assert result.stdout.count("Dry run, skipping migration") == 1
        assert any("VM 100 (vm-100) is now locked (backup), skipping" in msg for msg in log.output)
        assert any("locked VM(s): 106, 100" in msg for msg in log.output)

    def test_migration_error_does_not_stop_the_evacuation(self):
        with self.assertLogs("root", level="ERROR") as log:
            result, calls = self._evacuate(
                ["pve-devel-1", "--online", "--exclude", "vmid", "^106$"], migrate_errors={100: "VM is locked (backup)"}
            )
        assert result.exit_code == 1
        assert list(calls) == [100, 105]
        assert any("Error migrating VM 100 (vm-100)" in msg and "VM is locked" in msg for msg in log.output)
        assert any("Migration failed for VM(s): 100" in msg for msg in log.output)

    def test_source_node_goes_offline(self):
        def node_goes_offline():
            self.cluster.find_node("pve-devel-1").status = NodeStatus.OFFLINE

        # No call reaches the node once it is not online: the VMs left are reported, not tried one after another
        with self.assertLogs("root", level="ERROR") as log:
            result, calls = self._evacuate(
                ["pve-devel-1", "--online", "--exclude", "vmid", "^106$"],
                refresh=after_the_first_refresh(node_goes_offline),
            )
        assert result.exit_code == 1
        assert list(calls) == [100]
        assert any("Node pve-devel-1 is not online anymore, its VMs left are not migrated" in msg for msg in log.output)
        assert any("not fully evacuated, the source node went offline before VM(s): 105" in msg for msg in log.output)
        assert not any("Migration failed" in msg for msg in log.output)

    def test_vm_moved_while_waiting(self):
        # The HA manager, or someone else, moved VM 105 to pve-devel-2 while VM 100 was migrated
        def refresh():
            old = self.cluster.get_vm(105)
            if old.node == "pve-devel-1":
                new = copy.copy(old)
                new.node = "pve-devel-2"
                self.cluster.find_node("pve-devel-1").vms.remove(old)
                self.cluster.find_node("pve-devel-2").vms.append(new)

        with self.assertLogs(level="INFO") as logs:
            result, calls = self._evacuate(
                ["pve-devel-1", "--online", "--exclude", "vmid", "^106$", "-t", "pve-devel-3"],
                refresh=after_the_first_refresh(refresh),
            )
        # It left the node: the goal is reached, it is not migrated again, nor an error
        assert result.exit_code == 0, result.output
        assert list(calls) == [100]
        assert "VM 105 (vm-105) left node pve-devel-1 meanwhile, it is on pve-devel-2, skipping" in "\n".join(
            logs.output
        )

    def test_vm_deleted_while_waiting(self):
        # A VM deleted meanwhile doesn't occupy the node anymore: not an error
        def refresh():
            vm = self.cluster.get_vm(105)
            if vm:
                self.cluster.find_node(vm.node).vms.remove(vm)

        with self.assertLogs(level="INFO") as logs:
            result, calls = self._evacuate(
                ["pve-devel-1", "--online", "--exclude", "vmid", "^106$", "-t", "pve-devel-3"],
                refresh=after_the_first_refresh(refresh),
            )
        assert result.exit_code == 0, result.output
        assert list(calls) == [100]
        assert "VM 105 (vm-105) is not in the cluster anymore, skipping" in "\n".join(logs.output)

    def test_refresh_error_after_the_confirmation(self):
        # The cluster read last is used, the migrations go on
        calls_made = []

        def refresh():
            calls_made.append(True)
            if len(calls_made) == 1:
                raise proxmoxer.core.ResourceException(500, "Internal Server Error", "cluster/resources")

        with self.assertLogs(level="WARNING") as logs:
            result, calls = self._evacuate(
                ["pve-devel-1", "--online", "--exclude", "vmid", "^106$", "-t", "pve-devel-3"], refresh=refresh
            )
        assert result.exit_code == 0, result.output
        assert list(calls) == [100, 105]
        assert "Can't read the cluster again, its state read last is used" in "\n".join(logs.output)

    def test_source_node_goes_offline_during_a_migration(self):
        srcnode = self.cluster.find_node("pve-devel-1")
        # What the cluster status says, refresh() reads it
        status = {"pve-devel-1": NodeStatus.ONLINE}

        def node_goes_offline(*_args, **_kwargs):
            status["pve-devel-1"] = NodeStatus.OFFLINE
            return PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})

        def refresh():
            srcnode.status = status["pve-devel-1"]

        with self.assertLogs("root", level="ERROR") as log:
            result, calls = self._evacuate(
                ["pve-devel-1", "--online", "--exclude", "vmid", "^106$"],
                refresh=refresh,
                waited=node_goes_offline,
            )
        assert result.exit_code == 1
        assert list(calls) == [100]
        # The lock of VM 105 is not read from the node: it went offline while the migration of VM 100 was waited for
        assert any("not fully evacuated, the source node went offline before VM(s): 105" in msg for msg in log.output)
        assert not any("Migration failed" in msg for msg in log.output)


class EvacuateHaMaintenanceTestcase(EvacuateBaseTestcase):
    """pve-devel-2 is in HA maintenance, pve-devel-3 has its maintenance mode requested"""

    def _build_fixtures(self):
        super()._build_fixtures()
        self.ha_manager_status = fake_ha_manager_status(
            node_status={"pve-devel-1": "online", "pve-devel-2": "maintenance", "pve-devel-3": "online"},
            node_request=["pve-devel-2", "pve-devel-3"],
        )

    def test_maintenance_nodes_are_not_targets(self):
        with self.assertLogs("root", level="WARNING") as log:
            result, calls = self._evacuate(["pve-devel-1", "--online"])
        assert result.exit_code == 1
        assert calls == {}
        assert any("pve-devel-2 is in HA state maintenance, it is not a target" in msg for msg in log.output)
        assert any("pve-devel-3 is in HA state maintenance_requested, it is not a target" in msg for msg in log.output)
        assert any("no target for VM(s): 100" in msg for msg in log.output)

    def test_explicit_maintenance_target_skipped(self):
        with self.assertLogs("root", level="WARNING") as log:
            result, calls = self._evacuate(["pve-devel-1", "-t", "pve-devel-*", "--online"])
        assert result.exit_code == 1
        assert calls == {}
        assert any("Target node pve-devel-2 is in HA state maintenance, skipping" in msg for msg in log.output)
        assert any("Target node pve-devel-3 is in HA state maintenance_requested" in msg for msg in log.output)


class EvacuateHaOnlineTargetTestcase(EvacuateBaseTestcase):
    """Only pve-devel-2 is in HA maintenance: pve-devel-3 takes the VM"""

    def _build_fixtures(self):
        super()._build_fixtures()
        self.ha_manager_status = fake_ha_manager_status(
            node_status={"pve-devel-1": "online", "pve-devel-2": "maintenance", "pve-devel-3": "online"}
        )

    def test_migration(self):
        result, calls = self._evacuate(["pve-devel-1", "--online"])
        assert result.exit_code == 0
        assert list(calls) == [100]
        assert calls[100][0] == "pve-devel-3"


class EvacuateFilterTestcase(EvacuateBaseTestcase):
    """pve-devel-1 also hosts VM 105 (running, tagged noevacuate), HA doesn't manage VM 101"""

    def _build_fixtures(self):
        super()._build_fixtures()
        self.vms[0]["hastate"] = "started"
        self.vms.append(fake_vm(105, self.nodes[0], hastate="started") | {"tags": "prod;noevacuate"})

    def _evacuate_all(self, *args):
        return self._evacuate(["pve-devel-1", "--online", "--no-skip-stopped", *args])

    def test_no_filter(self):
        result, calls = self._evacuate_all()
        assert result.exit_code == 0
        assert list(calls) == [100, 101, 105]

    def test_exclude(self):
        with self.assertLogs("root", level="DEBUG") as log:
            result, calls = self._evacuate_all("--exclude", "name", "^vm-100$")
        assert result.exit_code == 0
        assert list(calls) == [101, 105]
        assert any("VM 100 (vm-100) is excluded" in msg for msg in log.output)

    def test_exclude_tag(self):
        result, calls = self._evacuate_all("--exclude", "tags", "noevacuate")
        assert result.exit_code == 0
        assert list(calls) == [100, 101]

    def test_excludes_any(self):
        result, calls = self._evacuate_all("--exclude", "tags", "noevacuate", "--exclude", "vmid", "^100$")
        assert result.exit_code == 0
        assert list(calls) == [101]

    def test_filter(self):
        result, calls = self._evacuate_all("--filter", "vmid", "^10[15]$")
        assert result.exit_code == 0
        assert list(calls) == [101, 105]

    def test_filters_all(self):
        result, calls = self._evacuate_all("--filter", "vmid", "^10[15]$", "--filter", "status", "^running$")
        assert result.exit_code == 0
        assert list(calls) == [105]

    def test_filter_and_exclude(self):
        result, calls = self._evacuate_all("--filter", "status", "running", "--exclude", "tags", "noevacuate")
        assert result.exit_code == 0
        assert list(calls) == [100]

    def test_exclude_ha_managed(self):
        result, calls = self._evacuate_all("--filter", "ha_state", "^-$")
        assert result.exit_code == 0
        assert list(calls) == [101]

    def test_filter_on_displayed_value(self):
        # Sizes are matched as vm list displays them
        result, calls = self._evacuate_all("--filter", "maxmem", "^1.0 GiB$", "--exclude", "vmid", "^10[01]$")
        assert result.exit_code == 0
        assert list(calls) == [105]

    def test_excluded_vms_are_not_left_behind(self):
        # A running VM left on purpose needs no --online and doesn't fail the evacuation
        with self.assertLogs("root", level="INFO") as log:
            result, calls = self._evacuate(["pve-devel-1", "--exclude", "status", "running"])
        assert result.exit_code == 0
        assert calls == {}
        assert any("No VM to migrate" in msg for msg in log.output)
        assert not any("not fully evacuated" in msg for msg in log.output)

    def test_unknown_column(self):
        result, calls = self._evacuate_all("--exclude", "unknown", "x")
        assert result.exit_code == 2
        assert calls == {}
        assert "'unknown' is not one of" in result.output

    def test_invalid_regexp(self):
        result, calls = self._evacuate_all("--filter", "name", "(")
        assert result.exit_code == 2
        assert calls == {}
        assert "invalid regular expression: '('" in result.output


class EvacuateHaMaintenanceBaseTestcase(EvacuateBaseTestcase):
    """pve-devel-1 also hosts VM 105 (running) and VM 106 (stopped), HA manages VMs 100 and 106, the nodes run
    pve-manager 9.2.33"""

    node_status = "online"
    node_request = False
    # Set by _evacuate_ha(): the wait_drained() and refresh() mocks, and the logs of the run
    wait = refresh = None
    log = ()

    def _build_fixtures(self):
        super()._build_fixtures()
        self.vms[0]["hastate"] = "started"
        self.vms.append(fake_vm(105, self.nodes[0]))
        self.vms.append(fake_vm(106, self.nodes[0], status="stopped", hastate="stopped"))
        self.ha_manager_status = fake_ha_manager_status(
            node_status={"pve-devel-1": self.node_status, "pve-devel-2": "online", "pve-devel-3": "online"},
            node_request=["pve-devel-1"] if self.node_request else None,
            service_status={"vm:100": "pve-devel-1", "vm:106": "pve-devel-1"},
        )

    def _post_setup(self):
        super()._post_setup()
        self.cluster.version = {"version": "9.2.33", "release": "9.2"}
        self.cluster.find_node("pve-devel-1").version = {"version": "9.2.33", "release": "9.2"}

    def _drain(self):
        """What refresh() reads once the HA manager has moved VM 100 to pve-devel-2"""
        srcnode = self.cluster.find_node("pve-devel-1")
        # refresh() also runs after each migration
        for vm in [vm for vm in srcnode.vms if vm.vmid == 100]:
            srcnode.vms.remove(vm)
            self.cluster.find_node("pve-devel-2").allocatedmem += vm.maxmem

    # pylint: disable=too-many-arguments
    def _evacuate_ha(self, args, answers="y\ny\n", drain=True, wait_drained=None, put_status=200, config_file=None):
        task = PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})
        with (
            responses.RequestsMock(assert_all_requests_are_fired=False) as api,
            patch("pvecontrol.actions.node.PVECluster.create_from_config", return_value=self.cluster),
            patch.object(self.cluster, "refresh", side_effect=self._drain if drain else None) as refresh,
            patch("pvecontrol.actions.node.wait_drained", side_effect=wait_drained) as wait,
            batched(FakeWatches(results=lambda: task)),
            patch.object(PVEVm, "current_lock", autospec=True, side_effect=fake_current_lock()),
            patch.object(PVEVm, "migrate", autospec=True, return_value="UPID") as migrate,
            self.assertLogs("root", level="DEBUG") as log,
        ):
            api.put(MAINTENANCE_URL, status=put_status, json={"data": None})
            result = CliRunner().invoke(
                evacuate,
                ["pve-devel-1", "--ha-maintenance", *args],
                obj={"args": SimpleNamespace(cluster="test", config_file=config_file)},
                input=answers,
            )
            puts = [(call.request.url, parse_qs(call.request.body)) for call in api.calls]
        self.wait, self.refresh, self.log = wait, refresh, log.output
        return result, puts, [call.args[0].vmid for call in migrate.call_args_list]

    def _logged(self, text):
        return any(text in msg for msg in self.log)


class EvacuateHaMaintenanceModeTestcase(EvacuateHaMaintenanceBaseTestcase):

    def test_ha_maintenance(self):
        result, puts, migrated = self._evacuate_ha(["--online"])
        assert result.exit_code == 0, result.output
        assert puts == [("https://host:8006/api2/json/nodes/pve-devel-1/maintenance", {"maintenance-mode": ["enable"]})]
        assert "The HA manager will move the HA VM(s) of node pve-devel-1 away: 100" in result.stdout
        self.wait.assert_called_once_with(self.cluster, "pve-devel-1", 900)
        # The drained node is read again before the plan, VM 100 is gone: only VM 105 is migrated
        assert migrated == [105]
        assert "Migrating VM 105" in result.stdout
        # A stopped HA VM is left to the HA manager, even without --no-skip-stopped
        assert self._logged("VM 106 (vm-106) is managed by HA (stopped), left to the HA manager")
        assert self._logged(
            "Node pve-devel-1 stays in HA maintenance mode, leave it with: "
            "pvecontrol -c test ha maintenance-disable pve-devel-1"
        )

    def test_filters_do_not_hold_back_the_drain(self):
        # By design the HA manager drains every active HA VM: --filter selects among the VMs not managed by HA only
        result, puts, migrated = self._evacuate_ha(["--online", "--filter", "vmid", "^100$"], answers="y\n")
        assert result.exit_code == 0, result.output
        assert len(puts) == 1
        self.wait.assert_called_once()
        assert migrated == []
        assert self._logged("VM 105 (vm-105) is excluded by --filter / --exclude, skipping")
        assert self._logged("No VM to migrate")

    def test_commands_use_the_config_file(self):
        result, _, _ = self._evacuate_ha(["--online"], config_file="/home/me/my config.yaml")
        assert result.exit_code == 0, result.output
        assert self._logged(
            "leave it with: pvecontrol -c test --config '/home/me/my config.yaml' ha maintenance-disable pve-devel-1"
        )

    def test_timeout(self):
        result, _, migrated = self._evacuate_ha(["--online", "--timeout", "60"])
        assert result.exit_code == 0, result.output
        self.wait.assert_called_once_with(self.cluster, "pve-devel-1", 60)
        assert migrated == [105]

    def test_ha_vm_left_on_node(self):
        # A stopped HA resource doesn't count as active: the node is drained with it
        result, _, migrated = self._evacuate_ha(["--online", "--no-skip-stopped"], drain=False)
        assert result.exit_code == 0, result.output
        assert migrated == [101, 105]
        assert self._logged("VM 100 (vm-100) is managed by HA (started), left to the HA manager")

    def test_maintenance_declined(self):
        result, puts, migrated = self._evacuate_ha(["--online"], answers="n\n")
        assert result.exit_code == 1
        assert puts == []
        self.wait.assert_not_called()
        assert migrated == []
        assert not self._logged("stays in HA maintenance mode")

    def test_plan_declined(self):
        result, puts, migrated = self._evacuate_ha(["--online"], answers="y\nn\n")
        assert result.exit_code == 1
        assert len(puts) == 1
        assert migrated == []
        assert self._logged("Node pve-devel-1 stays in HA maintenance mode")

    def test_drain_timeout(self):
        result, puts, migrated = self._evacuate_ha(["--online"], wait_drained=SystemExit(1))
        assert result.exit_code == 1
        assert len(puts) == 1
        self.refresh.assert_not_called()
        assert migrated == []
        # The request may still be queued: the node is not said to be in maintenance
        assert not self._logged("stays in HA maintenance mode")
        assert self._logged(
            "The HA maintenance mode of node pve-devel-1 is requested, it may not be effective yet: "
            "check it with pvecontrol -c test ha status pve-devel-1, "
            "cancel it with: pvecontrol -c test ha maintenance-disable pve-devel-1"
        )

    def test_maintenance_refused(self):
        result, _, migrated = self._evacuate_ha(["--online"], put_status=500)
        assert result.exit_code == 1
        self.wait.assert_not_called()
        assert migrated == []
        assert not self._logged("stays in HA maintenance mode")

    def test_dry_run(self):
        result, puts, migrated = self._evacuate_ha(["--online", "--dry-run"], answers="y\n")
        assert result.exit_code == 0, result.output
        assert puts == []
        self.wait.assert_not_called()
        assert "no HA maintenance request for node pve-devel-1 (HA state online), HA VM(s): 100, 106" in result.stdout
        assert self._logged("the plan doesn't account for the HA VMs")
        assert self._logged("VM 100 (vm-100) is managed by HA (started), left to the HA manager")
        assert "Migrating VM 105" in result.stdout
        # Only the Proxmox precheck of VM 105 runs
        assert migrated == [105]
        assert "Dry run, skipping migration" in result.stdout
        assert not self._logged("stays in HA maintenance mode")

    def test_force(self):
        # Neither the maintenance request nor the plan is confirmed
        result, puts, migrated = self._evacuate_ha(["--online", "--force"], answers="n\nn\n")
        assert result.exit_code == 0, result.output
        assert len(puts) == 1
        assert migrated == [105]

    def test_old_pve_manager(self):
        self.cluster.find_node("pve-devel-1").version = {"version": "9.1.4", "release": "9.1"}
        result, puts, migrated = self._evacuate_ha(["--online"])
        assert result.exit_code == 1
        assert puts == []
        assert migrated == []
        assert self._logged("The maintenance API requires pve-manager 9.2.33 or later, node pve-devel-1 runs 9.1.4")


class EvacuateAlreadyInHaMaintenanceTestcase(EvacuateHaMaintenanceBaseTestcase):
    """pve-devel-1 is already in HA maintenance, still draining"""

    node_status = "maintenance"
    node_request = True

    def test_ha_maintenance(self):
        result, puts, migrated = self._evacuate_ha(["--online"], answers="y\n")
        assert result.exit_code == 0, result.output
        assert puts == []
        assert self._logged("Node pve-devel-1 is already in HA state maintenance")
        self.wait.assert_called_once_with(self.cluster, "pve-devel-1", 900)
        assert migrated == [105]

    def test_dry_run(self):
        result, puts, _ = self._evacuate_ha(["--online", "--dry-run"], answers="y\n")
        assert result.exit_code == 0, result.output
        assert puts == []
        assert "no HA maintenance request for node pve-devel-1 (HA state maintenance)" in result.stdout


class EvacuateLeavingHaMaintenanceTestcase(EvacuateHaMaintenanceBaseTestcase):
    """pve-devel-1 is in HA maintenance, but the CRM dropped its request: it is leaving the maintenance mode"""

    node_status = "maintenance"

    def test_ha_maintenance(self):
        result, puts, migrated = self._evacuate_ha(["--online"])
        assert result.exit_code == 0, result.output
        # Waiting without requesting it again would wait for a node going back online
        assert puts == [("https://host:8006/api2/json/nodes/pve-devel-1/maintenance", {"maintenance-mode": ["enable"]})]
        assert not self._logged("already in HA state")
        assert migrated == [105]


class EvacuateNoCapacityTestcase(PVEMigrationTestcase):
    """Default test config reserves more memory than any node has"""

    def _post_setup(self):
        super()._post_setup()
        _ = self.cluster.node_ha_states

    def test_no_target_for_vms(self):
        with (
            patch("pvecontrol.actions.node.PVECluster.create_from_config", return_value=self.cluster),
            patch.object(PVEVm, "migrate", autospec=True) as migrate,
            self.assertLogs("root", level="WARNING") as log,
        ):
            result = CliRunner().invoke(
                evacuate, ["pve-devel-1", "--online"], obj={"args": SimpleNamespace(cluster="test")}
            )
        assert result.exit_code == 1
        migrate.assert_not_called()
        assert any("No target found for VM 100" in msg for msg in log.output)
        assert any("no target for VM(s): 100" in msg for msg in log.output)


class EvacuateBatchTestcase(EvacuateBaseTestcase):
    """Several migrations at once with --batch"""

    def test_batch(self):
        watches = FakeWatches(exitstatus={1: "migration aborted"})
        with self.assertLogs("root", level="ERROR") as log:
            result, calls = self._evacuate(
                ["pve-devel-1", "--online", "--no-skip-stopped", "--batch", "2"], watches=watches
            )
        assert result.exit_code == 1
        assert list(calls) == [100, 101]
        assert watches.events == [("start", 0), ("start", 1), ("end", 0), ("end", 1)]
        assert any("Migration failed for VM(s): 101" in msg for msg in log.output)

    def test_follow_refused(self):
        result, calls = self._evacuate(["pve-devel-1", "--online", "--batch", "2", "--follow"])
        assert result.exit_code == 2
        assert calls == {}
