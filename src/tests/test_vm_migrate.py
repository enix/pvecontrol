import copy
import json
import logging

from unittest.mock import MagicMock, patch

import proxmoxer.core
import responses

from click.testing import CliRunner

from pvecontrol import pvecontrol
from pvecontrol.batch import Display
from pvecontrol.models.node import NodeStatus
from pvecontrol.models.task import PVETask, TaskRunningStatus
from pvecontrol.models.vm import PVEVm
from tests.fixtures.api import DEFAULT_VM_CONFIG, fake_storage_resource, fake_vm
from tests.fixtures.batch import FakeWatches, batched, interrupt
from tests.test_node_evacuate import fake_migrate
from tests.testcase import PVEMigrationTestcase, after_the_first_refresh, fake_current_lock

UPID = "UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmigrate:100:root@pam:"
GIB = 1073741824


class VmMigrateBaseTestcase(PVEMigrationTestcase):
    """pve-devel-1 hosts VMs 100, 101 (running), 105 (stopped) and 106 (running, locked by a backup), pve-devel-2
    hosts VMs 102, 103 and 104 (running), pve-devel-3 is empty. Each VM has 1 GiB and 1 CPU"""

    def _build_fixtures(self):
        super()._build_fixtures()
        self.vms.append(fake_vm(105, self.nodes[0], status="stopped"))
        self.vms.append(fake_vm(106, self.nodes[0]) | {"lock": "backup"})

    def _cluster_config(self):
        config = super()._cluster_config()
        config["node"]["memoryminimum"] = GIB
        return config

    def _post_setup(self):
        super()._post_setup()
        # The HA state of the targets is read lazily, while the api is mocked
        _ = self.cluster.node_ha_states

    # Set by _migrate(): the messages logged by the run
    log = ()

    # Set by _migrate(): the fake TaskWatch, which records the tasks waited for
    watches = None

    # Set by _migrate(): the node each VM was migrated from, by vmid
    sources = None

    def _move(self, vmid, nodename):
        """Move a VM to another node, as a refresh of the cluster sees it: a new object"""
        old = self.cluster.get_vm(vmid)
        new = copy.copy(old)
        new.node = nodename
        self.cluster.find_node(old.node).vms.remove(old)
        self.cluster.find_node(nodename).vms.append(new)

    # Each option of the run is an argument, they are most of the locals
    # pylint: disable-next=too-many-locals
    def _migrate(
        self,
        args,
        confirmation="yes",
        task_exitstatus="OK",
        locks=None,
        migrate_errors=None,
        refresh=None,
        tasks=None,
        watches=None,
        sleep=None,
    ):
        """Run vm migrate, return its result and the target, online and dry run of each migration, by vmid. tasks are
        the tasks waited for, one per migration, a finished one with task_exitstatus by default; watches the fake
        TaskWatch, sleep what the wait between 2 polls does"""
        task = PVETask(None, UPID, summary={"endtime": 1, "status": task_exitstatus})
        watches = watches or FakeWatches(results=tasks if tasks is not None else lambda: task)
        with (
            patch("pvecontrol.actions.vm.PVECluster.create_from_config", return_value=self.cluster),
            patch.object(self.cluster, "refresh", side_effect=refresh),
            batched(watches, sleep),
            patch.object(PVEVm, "current_lock", autospec=True, side_effect=fake_current_lock(locks)),
            patch.object(PVEVm, "migrate", autospec=True, side_effect=fake_migrate(migrate_errors)) as migrate,
            self.assertLogs(level="DEBUG") as logs,
        ):
            result = CliRunner().invoke(pvecontrol, ["-c", "name", "vm", "migrate", *args], input=f"{confirmation}\n")
        self.log = [record.getMessage() for record in logs.records if record.levelno >= logging.INFO]
        self.watches = watches
        # The node each VM was migrated from, by vmid
        self.sources = {call.args[0].vmid: call.args[0].node for call in migrate.call_args_list}
        calls = {
            call.args[0].vmid: (*call.args[1:], call.kwargs.get("dry_run", False)) for call in migrate.call_args_list
        }
        return result, calls

    def _logged(self, text):
        return any(text in msg for msg in self.log)

    def _storage_status(self, nodename, storage, status):
        """Set the status of a storage on a node as cluster/resources gives it, None to disable it on the node"""
        entry = next(s for s in self.cluster.storages if s.node == nodename and s.storage == storage)
        if status is None:
            self.cluster.storages.remove(entry)
        else:
            entry.status = status

    def _room(self, nodename, vms):
        """Leave room for that many VMs on the node, as far as memory goes"""
        node = self.cluster.find_node(nodename)
        node.allocatedmem = node.maxmem - GIB - vms * GIB


class VmMigrateSelectionTestcase(VmMigrateBaseTestcase):
    def test_vmids(self):
        result, calls = self._migrate(["100", "102", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 0, result.output
        assert calls == {100: ("pve-devel-3", True, False), 102: ("pve-devel-3", True, False)}
        assert "Migrating VM 100 (vm-100) from pve-devel-1 to pve-devel-3" in result.stdout
        assert "Migrating VM 102 (vm-102) from pve-devel-2 to pve-devel-3" in result.stdout

    def test_range(self):
        result, calls = self._migrate(["101-103", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [101, 102, 103]

    def test_range_with_missing_vmids(self):
        # The VMIDs of a range that don't exist are no error
        result, calls = self._migrate(["103-110", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 1
        assert list(calls) == [103, 104]
        # 106 is locked, 105 stopped: only the lock is an error
        assert self._logged("VM(s) not migrated, locked VM(s): 106")
        assert not self._logged("use --no-skip-stopped")

    def test_order_and_duplicates(self):
        result, calls = self._migrate(["102", "100-101", "100", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [102, 100, 101]

    def test_unknown_vmid(self):
        result, calls = self._migrate(["100", "999", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 1
        assert calls == {}
        assert self._logged("Source VM 999 not found")
        assert result.stdout == ""

    def test_invalid_arguments(self):
        for args in [["110-100"], ["abc"], ["100-"], []]:
            with self.subTest(args=args):
                with patch("pvecontrol.actions.vm.PVECluster.create_from_config", return_value=self.cluster) as create:
                    result = CliRunner().invoke(pvecontrol, ["-c", "name", "vm", "migrate", *args, "-t", "pve-devel-3"])
                assert result.exit_code == 2, result.output
                create.assert_not_called()

    def test_filter_only(self):
        result, calls = self._migrate(["--filter", "node", "pve-devel-2", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [102, 103, 104]

    def test_filter_narrows_vmids(self):
        result, calls = self._migrate(["100-104", "--filter", "node", "pve-devel-1", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [100, 101]

    def test_exclude(self):
        result, calls = self._migrate(["100-104", "--exclude", "vmid", "^10[13]$", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [100, 102, 104]


class VmMigrateStateTestcase(VmMigrateBaseTestcase):

    def test_stopped_vm_named_is_skipped_with_a_warning(self):
        result, calls = self._migrate(["105", "-t", "pve-devel-3"])
        assert result.exit_code == 0
        assert calls == {}
        assert self._logged("VM 105 (vm-105) is not running, use --no-skip-stopped to migrate it")
        assert self._logged("No VM to migrate")

    def test_stopped_vm_migrated_offline(self):
        result, calls = self._migrate(["105", "-t", "pve-devel-3", "--no-skip-stopped"])
        assert result.exit_code == 0, result.output
        assert calls == {105: ("pve-devel-3", False, False)}

    def test_running_vm_needs_online(self):
        result, calls = self._migrate(["100", "-t", "pve-devel-3"])
        assert result.exit_code == 1
        assert calls == {}
        assert self._logged("VM 100 (vm-100) is running, use --online to migrate it, skipping")
        assert self._logged("VM(s) not migrated, running VM(s) need --online: 100")

    def test_locked_vm(self):
        result, calls = self._migrate(["100", "106", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 1
        assert list(calls) == [100]
        assert self._logged("VM 106 (vm-106) is locked (backup), skipping")
        assert self._logged("VM(s) not migrated, locked VM(s): 106")

    def test_vm_locked_since_the_plan(self):
        result, calls = self._migrate(["100", "101", "-t", "pve-devel-3", "--online"], locks={100: "backup"})
        assert result.exit_code == 1
        assert list(calls) == [101]
        assert self._logged("VM 100 (vm-100) is now locked (backup), skipping")
        assert self._logged("VM(s) not migrated, locked VM(s): 100")


class VmMigrateTargetTestcase(VmMigrateBaseTestcase):

    def test_no_target(self):
        # Every online node is a target, but the node of the VM
        result, calls = self._migrate(["100", "102", "--online"])
        assert result.exit_code == 0, result.output
        assert calls == {100: ("pve-devel-2", True, False), 102: ("pve-devel-1", True, False)}

    def test_several_targets(self):
        self._room("pve-devel-2", 1)
        result, calls = self._migrate(["100", "101", "-t", "pve-devel-2", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 0, result.output
        assert calls == {100: ("pve-devel-2", True, False), 101: ("pve-devel-3", True, False)}

    def test_glob_target(self):
        result, calls = self._migrate(["102", "-t", "pve-devel-[13]", "--online"])
        assert result.exit_code == 0, result.output
        assert calls == {102: ("pve-devel-1", True, False)}

    def test_unknown_target(self):
        result, calls = self._migrate(["100", "-t", "pve-unknown", "--online"])
        assert result.exit_code == 1
        assert calls == {}
        assert self._logged("No node match the pattern pve-unknown, skipping")
        assert self._logged("VM(s) not migrated, no target for VM(s): 100")

    def test_already_on_its_only_target(self):
        result, calls = self._migrate(["100", "102", "-t", "pve-devel-1", "--online"])
        assert result.exit_code == 0, result.output
        assert calls == {102: ("pve-devel-1", True, False)}
        assert self._logged("VM 100 (vm-100) is already on node pve-devel-1, skipping")

    def test_single_vm_without_room(self):
        self._room("pve-devel-3", 0)
        result, calls = self._migrate(["100", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 1
        assert calls == {}
        assert self._logged("No target found for VM 100 (vm-100), skipping")
        assert self._logged("VM(s) not migrated, no target for VM(s): 100")

    def test_cpu_capacity(self):
        node = self.cluster.find_node("pve-devel-3")
        node.allocatedcpu = node.maxcpu * 2.5
        result, calls = self._migrate(["100", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 1
        assert calls == {}

    def test_room_for_some_vms_only(self):
        self._room("pve-devel-3", 1)
        result, calls = self._migrate(["100", "101", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 1
        assert list(calls) == [100]
        assert self._logged("VM(s) not migrated, no target for VM(s): 101")

    def test_room_left_by_a_vm_moved_earlier(self):
        # VM 100 leaves pve-devel-1 before VM 102 goes there
        self._room("pve-devel-1", 0)
        self._room("pve-devel-2", 1)
        result, calls = self._migrate(["100", "102", "-t", "pve-devel-[12]", "--online"])
        assert result.exit_code == 0, result.output
        assert calls == {100: ("pve-devel-2", True, False), 102: ("pve-devel-1", True, False)}


class VmMigrateExecutionTestcase(VmMigrateBaseTestcase):

    def test_confirmation_declined(self):
        result, calls = self._migrate(["100", "-t", "pve-devel-3", "--online"], confirmation="no")
        assert result.exit_code == 1
        assert calls == {}
        assert self._logged("Aborting")

    def test_force(self):
        result, calls = self._migrate(["100", "-t", "pve-devel-3", "--online", "--force"], confirmation="no")
        assert result.exit_code == 0, result.output
        assert list(calls) == [100]
        assert "Confirm" not in result.stdout

    def test_dry_run(self):
        result, calls = self._migrate(["100", "101", "-t", "pve-devel-3", "--online", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert calls == {100: ("pve-devel-3", True, True), 101: ("pve-devel-3", True, True)}
        assert result.stdout.count("Dry run, skipping migration") == 2

    def test_migration_error_does_not_stop_the_others(self):
        result, calls = self._migrate(
            ["100", "101", "-t", "pve-devel-3", "--online"], migrate_errors={100: "can't migrate local device"}
        )
        assert result.exit_code == 1
        assert list(calls) == [100, 101]
        assert self._logged("Error migrating VM 100 (vm-100)")
        assert self._logged("Migration failed for VM(s): 100")

    def test_failed_task_when_waited_for(self):
        result, _ = self._migrate(["100", "-t", "pve-devel-3", "--online"], task_exitstatus="aborted")
        assert result.exit_code == 1
        assert self._logged("Migration failed for VM(s): 100")

    def test_lost_task_does_not_stop_the_others(self):
        # The node of VM 100 can't be reached anymore while its migration is waited for: VM 102 of another node goes on
        lost = PVETask(None, UPID, summary={}, node_online=False)
        done = PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})
        result, calls = self._migrate(["100", "102", "-t", "pve-devel-3", "--online"], tasks=[lost, done])
        assert result.exit_code == 1
        assert list(calls) == [100, 102]
        assert self._logged("Migration failed for VM(s): 100")

    def test_ha_migration_not_started_does_not_stop_the_others(self):
        # No task tells the result when the HA manager didn't start the migration of VM 100
        done = PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})
        result, calls = self._migrate(["100", "102", "-t", "pve-devel-3", "--online"], tasks=[None, done])
        assert result.exit_code == 1
        assert list(calls) == [100, 102]
        assert self._logged("Migration failed for VM(s): 100")

    def test_unknown_task_is_a_failure(self):
        # Every migration is waited for: a task whose node can't be reached anymore has no known result
        lost = PVETask(None, UPID, summary={}, node_online=False)
        result, _ = self._migrate(["100", "-t", "pve-devel-3", "--online"], tasks=[lost])
        assert result.exit_code == 1, result.output

    def test_vanished_task_is_a_failure(self):
        vanished = PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})
        vanished.runningstatus = TaskRunningStatus.VANISHED
        result, _ = self._migrate(["100", "-t", "pve-devel-3", "--online"], tasks=[vanished])
        assert result.exit_code == 1
        assert self._logged(f"The result of the migration of VM 100 is unknown, task {UPID} vanished")
        assert self._logged("Migration failed for VM(s): 100")

    def test_source_node_goes_offline(self):
        def node_goes_offline():
            self.cluster.find_node("pve-devel-1").status = NodeStatus.OFFLINE

        # The VMs of the other nodes go on
        result, calls = self._migrate(
            ["100", "101", "102", "-t", "pve-devel-3", "--online"], refresh=after_the_first_refresh(node_goes_offline)
        )
        assert result.exit_code == 1
        assert list(calls) == [100, 102]
        assert self._logged("Node pve-devel-1 is not online anymore, its VMs left are not migrated")
        assert self._logged("VM(s) not migrated, the source node went offline before VM(s): 101")


class VmMigrateStorageTestcase(VmMigrateBaseTestcase):
    """The disks of the VMs are on the local storage, VM 102 also has an ISO image on the shared isos storage"""

    def _build_fixtures(self):
        super()._build_fixtures()
        self.storage_resources += [fake_storage_resource("isos", node["status"]["name"]) for node in self.nodes]
        for contents in self.storages_contents.values():
            contents["isos"] = []
        self.vms[2] = fake_vm(
            102, self.nodes[1], config=DEFAULT_VM_CONFIG | {"ide0": "isos:iso/debian.iso,media=cdrom,size=600M"}
        )

    def test_storage_unknown_on_the_target(self):
        # As on a node whose LVM volume group is missing
        self._storage_status("pve-devel-3", "local", "unknown")
        result, calls = self._migrate(["100", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 1
        assert calls == {}
        assert self._logged("No target has the storage(s) of VM 100 (vm-100) available (['local']), skipping")
        assert self._logged("VM(s) not migrated, storages not available on the targets for VM(s): 100")

    def test_storage_disabled_on_the_target(self):
        self._storage_status("pve-devel-3", "local", None)
        result, calls = self._migrate(["100", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 1
        assert calls == {}

    def test_target_without_the_storage_skipped(self):
        # pve-devel-2 comes first, pve-devel-3 takes the VM
        self._storage_status("pve-devel-2", "local", "unknown")
        result, calls = self._migrate(["100", "--online"])
        assert result.exit_code == 0, result.output
        assert calls == {100: ("pve-devel-3", True, False)}

    def test_shared_storage_unavailable(self):
        self._storage_status("pve-devel-3", "isos", "unknown")
        result, calls = self._migrate(["100", "102", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 1
        assert list(calls) == [100]
        assert self._logged("No target has the storage(s) of VM 102 (vm-102) available (['isos', 'local'])")

    def test_disk_of_unknown_kind(self):
        # A disk under a key pvecontrol doesn't know, as a new kind of Proxmox would be: its storage is checked too
        self.cluster.get_vm(100)._config = DEFAULT_VM_CONFIG | {  # pylint: disable=protected-access
            "nvme0": "isos:vm-100-disk-1,size=1G"
        }
        self._storage_status("pve-devel-3", "isos", "unknown")
        result, calls = self._migrate(["100", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 1
        assert calls == {}
        assert self._logged(
            "Disk nvme0 (isos:vm-100-disk-1) of VM 100 (vm-100) is of a kind pvecontrol doesn't know, its storage isos "
            "is checked on the targets too"
        )
        assert self._logged("No target has the storage(s) of VM 100 (vm-100) available (['isos', 'local'])")

    def test_storage_unavailable_since_the_plan(self):
        def storage_lost():
            self._storage_status("pve-devel-3", "local", "unknown")

        # The cluster status read again after the first migration tells the storage went unavailable
        result, calls = self._migrate(
            ["100", "101", "-t", "pve-devel-3", "--online"], refresh=after_the_first_refresh(storage_lost)
        )
        assert result.exit_code == 1
        assert list(calls) == [100]
        assert self._logged(
            "Storage(s) ['local'] of VM 101 (vm-101) not available on node pve-devel-3 anymore, skipping"
        )
        assert self._logged("VM(s) not migrated, storages not available on the targets for VM(s): 101")

    def test_config_unreadable(self):
        # The storages are not checked, Proxmox refuses the migration itself if needed
        vm = self.cluster.get_vm(100)
        vm._config = None  # pylint: disable=protected-access
        vm._api = MagicMock()  # pylint: disable=protected-access
        error = proxmoxer.core.ResourceException(403, "Forbidden", "Permission check failed")
        vm._api.nodes.return_value.qemu.return_value.config.get.side_effect = error  # pylint: disable=protected-access
        self._storage_status("pve-devel-3", "local", "unknown")
        result, calls = self._migrate(["100", "-t", "pve-devel-3", "--online"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [100]
        assert self._logged("Cannot read the config of VM 100 (vm-100), its storages are not checked")


class VmMigrateApiTestcase(VmMigrateBaseTestcase):
    """The calls vm migrate makes to the API: the lock, the migration precheck, then the migration unless in dry run"""

    MIGRATE_URL = "https://host:8006/api2/json/nodes/pve-devel-1/qemu/100/migrate"
    STATUS_URL = "https://host:8006/api2/json/nodes/pve-devel-1/qemu/100/status/current"

    def _run(self, args, local_disks=None, lock=None):
        status = {"status": "running", "vmid": 100} | ({"lock": lock} if lock else {})
        responses.get(self.STATUS_URL, body=json.dumps({"data": status}))
        responses.get(self.MIGRATE_URL, body=json.dumps({"data": {"local_disks": local_disks or []}}))
        responses.post(self.MIGRATE_URL, body=json.dumps({"data": UPID}))
        watches = FakeWatches()
        with (
            patch("pvecontrol.actions.vm.PVECluster.create_from_config", return_value=self.cluster),
            patch.object(self.cluster, "refresh"),
            batched(watches),
        ):
            result = CliRunner().invoke(pvecontrol, ["-c", "name", "vm", "migrate", "100", "--force", *args])
        return result, watches

    def _calls(self, method):
        """The calls to the migrate endpoint"""
        return [
            call.request
            for call in responses.calls
            if call.request.method == method and call.request.url.startswith(self.MIGRATE_URL)
        ]

    @responses.activate
    def test_migrate(self):
        result, watches = self._run(["--target", "pve-devel-2", "--online"])

        assert result.exit_code == 0, result.output
        [check] = self._calls("GET")
        assert check.params == {"node": "pve-devel-1", "target": "pve-devel-2"}
        [migration] = self._calls("POST")
        assert "target=pve-devel-2" in migration.body
        assert "online=1" in migration.body
        assert "with-local-disks" not in migration.body
        # Waited for, with the status of the task and a dot per poll
        assert watches.events == [("start", 0), ("end", 0)]
        assert watches.displays == [Display.DOTS]

    @responses.activate
    def test_cancelled_after_the_precheck(self):
        # A Ctrl-C during the precheck: the migration is not started
        responses.get(self.MIGRATE_URL, body=json.dumps({"data": {"local_disks": []}}))
        responses.post(self.MIGRATE_URL, body=json.dumps({"data": UPID}))
        vm = self.cluster.get_vm(100)
        assert vm.migrate("pve-devel-2", True, cancelled=lambda: True) is None
        assert len(self._calls("GET")) == 1
        assert not self._calls("POST")
        assert vm.migrate("pve-devel-2", True, cancelled=lambda: False) == UPID
        assert len(self._calls("POST")) == 1

    @responses.activate
    def test_migrate_with_local_disks(self):
        result, _ = self._run(["--target", "pve-devel-2", "--online"], local_disks=[{"volid": "local:100/disk"}])

        assert result.exit_code == 0, result.output
        [migration] = self._calls("POST")
        assert "with-local-disks=1" in migration.body

    @responses.activate
    def test_migrate_dry_run(self):
        result, watches = self._run(["--target", "pve-devel-2", "--online", "--dry-run"])

        assert result.exit_code == 0, result.output
        assert "Dry run, skipping migration" in result.stdout
        # The precheck still runs in dry run, the migration does not
        assert len(self._calls("GET")) == 1
        assert not self._calls("POST")
        assert not watches.events

    def _assert_locked(self, args):
        # The lock is read from the node right before the migration, cluster/resources may be older
        with self.assertLogs("root", level="WARNING") as log:
            result, watches = self._run(["--target", "pve-devel-2", "--online", *args], lock="backup")

        assert result.exit_code == 1
        assert any("VM 100 (vm-100) is now locked (backup), skipping" in msg for msg in log.output)
        assert any("VM(s) not migrated, locked VM(s): 100" in msg for msg in log.output)
        assert not self._calls("GET")
        assert not self._calls("POST")
        assert not watches.events

    @responses.activate
    def test_migrate_locked(self):
        self._assert_locked([])

    @responses.activate
    def test_migrate_locked_dry_run(self):
        # A dry run tells the real migration would be refused
        self._assert_locked(["--dry-run"])


class VmMigrateBatchTestcase(VmMigrateBaseTestcase):
    """Several migrations at once with --batch"""

    def _batch(self, args, watches=None):
        watches = watches or FakeWatches()
        result, calls = self._migrate(args, watches=watches)
        return result, calls, watches

    def test_batch(self):
        result, calls, watches = self._batch(["100", "101", "102", "-t", "pve-devel-3", "--online", "--batch", "2"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [100, 101, 102]
        assert watches.max_running() == 2
        assert watches.events[:3] == [("start", 0), ("start", 1), ("end", 0)]
        assert watches.displays == [Display.END] * 3

    def test_failure_does_not_stop_the_others(self):
        result, calls, _ = self._batch(
            ["100", "101", "102", "-t", "pve-devel-3", "--online", "-b", "2"], FakeWatches(exitstatus={0: "aborted"})
        )
        assert result.exit_code == 1
        assert list(calls) == [100, 101, 102]
        assert self._logged("Migration failed for VM(s): 100")

    def test_room_left_by_a_vm_not_reused(self):
        # VM 102 could start before VM 100 has left pve-devel-1
        self._room("pve-devel-1", 0)
        self._room("pve-devel-2", 1)
        result, calls, _ = self._batch(["100", "102", "-t", "pve-devel-[12]", "--online", "--batch", "2"])
        assert result.exit_code == 1
        assert calls == {100: ("pve-devel-2", True, False)}
        assert self._logged("VM(s) not migrated, no target for VM(s): 102")

    def test_dry_run(self):
        result, calls, watches = self._batch(
            ["100", "101", "-t", "pve-devel-3", "--online", "--batch", "3", "--dry-run"]
        )
        assert result.exit_code == 0, result.output
        assert all(dry_run for *_, dry_run in calls.values())
        assert result.stdout.count("Dry run, skipping migration") == 2
        assert not watches.events

    def test_source_node_goes_offline(self):
        def node_goes_offline():
            self.cluster.find_node("pve-devel-1").status = NodeStatus.OFFLINE

        # VM 100 and VM 102 run at once, VM 101 is checked once one of them ended
        result, calls = self._migrate(
            ["100", "102", "101", "-t", "pve-devel-3", "--online", "--batch", "2"],
            refresh=after_the_first_refresh(node_goes_offline),
        )
        assert result.exit_code == 1
        assert list(calls) == [100, 102]
        assert self._logged("VM(s) not migrated, the source node went offline before VM(s): 101")

    def test_interrupted(self):
        # Ctrl-C through the pvecontrol group, which exits 130 at once on SIGINT by itself
        result, calls = self._migrate(
            ["100", "101", "102", "-t", "pve-devel-3", "--online", "--batch", "2"],
            watches=FakeWatches(polls={0: 3, 1: 3}),
            sleep=interrupt,
        )
        assert result.exit_code == 130
        assert list(calls) == [100, 101]
        assert self._logged(
            "Interrupted, these tasks still run in Proxmox (follow them with task get UPID --follow): "
            "UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmigrate:100:root@pam:, "
            "UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmigrate:101:root@pam:"
        )

    def test_interrupted_during_the_checks(self):
        # Ctrl-C while the lock of VM 101 is read: VM 101 is not migrated, VM 100 is listed as running
        class Locks(dict):
            def get(self, vmid, default=None):
                if vmid == 101:
                    interrupt()
                return super().get(vmid, default)

        result, calls = self._migrate(
            ["100", "101", "102", "-t", "pve-devel-3", "--online", "--batch", "2"],
            locks=Locks({999: ""}),
            watches=FakeWatches(polls={0: 3}),
        )
        assert result.exit_code == 130
        # The migration of VM 101 is cancelled after its precheck: only VM 100 has a task
        assert list(calls) == [100, 101]
        assert len(self.watches.displays) == 1
        assert self._logged(
            "Interrupted, these tasks still run in Proxmox (follow them with task get UPID --follow): "
            "UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmigrate:100:root@pam:"
        )

    def test_wait_still_accepted(self):
        result, calls = self._migrate(["100", "-t", "pve-devel-3", "--online", "--wait"])
        assert result.exit_code == 0, result.output
        assert list(calls) == [100]
        assert self._logged("--wait is the default, the option is deprecated and will be removed")


class VmMigrateMovedTestcase(VmMigrateBaseTestcase):
    """A VM moved, or deleted, while the migrations before it ran: the plan holds the VM read at the start"""

    def test_vm_moved_while_waiting(self):
        # VM 101 moved to pve-devel-2 while VM 100 was migrated, then pve-devel-1 went offline: it is migrated from
        # pve-devel-2
        def refresh():
            if self.cluster.get_vm(101).node == "pve-devel-1":
                self._move(101, "pve-devel-2")
                self.cluster.find_node("pve-devel-1").status = NodeStatus.OFFLINE

        result, calls = self._migrate(
            ["100", "101", "-t", "pve-devel-3", "--online"], refresh=after_the_first_refresh(refresh)
        )
        assert result.exit_code == 0, self.log
        assert list(calls) == [100, 101]
        assert self.sources == {100: "pve-devel-1", 101: "pve-devel-2"}
        assert self._logged("VM 101 (vm-101) moved from pve-devel-1 to pve-devel-2 since the plan was made")
        assert "Migrate VM: 101 / vm-101 from pve-devel-2 to pve-devel-3" in result.stdout

    def test_vm_moved_to_its_target(self):
        def refresh():
            if self.cluster.get_vm(101).node == "pve-devel-1":
                self._move(101, "pve-devel-3")

        result, calls = self._migrate(["100", "101", "-t", "pve-devel-3", "--online"], refresh=refresh)
        assert result.exit_code == 0, self.log
        assert list(calls) == [100]
        assert self._logged("VM 101 (vm-101) is already on node pve-devel-3, skipping")

    def test_vm_gone_while_waiting(self):
        def refresh():
            vm = self.cluster.get_vm(101)
            if vm:
                self.cluster.find_node(vm.node).vms.remove(vm)

        result, calls = self._migrate(["100", "101", "-t", "pve-devel-3", "--online"], refresh=refresh)
        assert result.exit_code == 1
        assert list(calls) == [100]
        assert self._logged("VM 101 (vm-101) is not in the cluster anymore, skipping")
        assert self._logged("VM(s) not migrated, VM(s) not in the cluster anymore: 101")

    def test_first_vm_moved_during_the_confirmation(self):
        # The cluster is read again before the first migration: the confirmation may wait long
        def refresh():
            if self.cluster.get_vm(101).node == "pve-devel-1":
                self._move(101, "pve-devel-2")

        result, calls = self._migrate(["101", "-t", "pve-devel-3", "--online"], refresh=refresh)
        assert result.exit_code == 0, self.log
        assert list(calls) == [101]
        assert self.sources == {101: "pve-devel-2"}

    def test_progress_shows_the_node_migrated_from(self):
        # VM 101 still runs when the cluster read after the end of VM 100 shows it on its target: the progress line
        # shows the node it is migrated from
        def refresh():
            self._move(101, "pve-devel-3")

        with patch("pvecontrol.batch.PROGRESS_INTERVAL", 0):
            result, _ = self._migrate(
                ["100", "101", "-t", "pve-devel-3", "--online", "--batch", "2"],
                refresh=after_the_first_refresh(refresh),
                watches=FakeWatches(polls={0: 1, 1: 3}),
            )
        assert result.exit_code == 0, self.log
        assert self._logged("Running: VM 101 (pve-devel-1 -> pve-devel-3)")
        assert not self._logged("Running: VM 101 (pve-devel-3")

    def test_progress_shows_the_node_a_moved_vm_is_migrated_from(self):
        # VM 101 moved during the confirmation: the progress line shows the node it is migrated from
        def refresh():
            if self.cluster.get_vm(101).node == "pve-devel-1":
                self._move(101, "pve-devel-2")

        with patch("pvecontrol.batch.PROGRESS_INTERVAL", 0):
            result, _ = self._migrate(
                ["100", "101", "-t", "pve-devel-3", "--online", "--batch", "2"],
                refresh=refresh,
                watches=FakeWatches(polls={0: 3, 1: 3}),
            )
        assert result.exit_code == 0, self.log
        assert self._logged("Running: VM 100 (pve-devel-1 -> pve-devel-3), VM 101 (pve-devel-2 -> pve-devel-3)")

    def test_vm_moved_to_a_node_not_online(self):
        # No "migrated from" warning for a node that is not online: the VM is reported as such
        def refresh():
            if self.cluster.get_vm(101).node == "pve-devel-1":
                self._move(101, "pve-devel-2")
                self.cluster.find_node("pve-devel-2").status = NodeStatus.OFFLINE

        result, calls = self._migrate(["100", "101", "-t", "pve-devel-3", "--online"], refresh=refresh)
        assert result.exit_code == 1
        assert list(calls) == [100]
        assert not self._logged("moved from")
        assert self._logged("Node pve-devel-2 is not online anymore, its VMs left are not migrated")
