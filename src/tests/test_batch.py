import contextlib
import io
import signal
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import proxmoxer.core
import requests
from click.testing import CliRunner

from pvecontrol.actions.node import evacuate as node_evacuate
from pvecontrol.actions.storage import _DiskMover, _target_has_room, evacuate as storage_evacuate
from pvecontrol.actions.vm import migrate as vm_migrate
from pvecontrol.batch import Display, TaskWatch, run_tasks, stop_requested
from pvecontrol.models.storage import StorageShared
from tests.fixtures.batch import FakeWatches, batched, interrupt, task_upid
from tests.test_ha_migration import HaMigrationTestcase, QMIGRATE_ENTRY, UPID_HAMIGRATE, UPID_QMIGRATE


class RunTasksTestcase(unittest.TestCase):

    def setUp(self):
        self.proxmox = MagicMock()
        self.ended = []

    # pylint: disable-next=too-many-arguments
    def _run(self, items, size, watches, start=None, ready=None, follow=False):
        with batched(watches):
            run_tasks(
                self.proxmox,
                items,
                size,
                start or task_upid,
                lambda item, task: self.ended.append((item, task.exitstatus if task else None)),
                ready=ready,
                follow=follow,
            )

    def test_one_by_one(self):
        watches = FakeWatches(polls={0: 3})
        self._run(["a", "b"], 1, watches)
        assert watches.events == [("start", 0), ("end", 0), ("start", 1), ("end", 1)]
        # The status of the task, then a dot per poll
        assert watches.displays == [Display.DOTS, Display.DOTS]
        assert self.ended == [("a", "OK"), ("b", "OK")]

    def test_follow(self):
        watches = FakeWatches()
        self._run(["a"], 1, watches, follow=True)
        assert watches.displays == [Display.LOG]

    def test_window(self):
        # Task 0 runs longer than task 1: task 2 takes the slot of task 1
        watches = FakeWatches(polls={0: 3, 1: 1, 2: 1}, exitstatus={1: "failed"})
        self._run(["a", "b", "c"], 2, watches)
        assert watches.events == [("start", 0), ("start", 1), ("end", 1), ("start", 2), ("end", 2), ("end", 0)]
        assert watches.max_running() == 2
        # The status of each task once it ended
        assert watches.displays == [Display.END] * 3
        # A failure doesn't stop the others
        assert self.ended == [("b", "failed"), ("c", "OK"), ("a", "OK")]
        # The cluster is read again after each task
        assert self.proxmox.refresh.call_count == 3

    def test_size_larger_than_the_plan(self):
        watches = FakeWatches()
        self._run(["a", "b"], 5, watches)
        assert watches.events == [("start", 0), ("start", 1), ("end", 0), ("end", 1)]

    def test_item_left_out_frees_its_slot(self):
        watches = FakeWatches()
        self._run(["a", "b", "c"], 2, watches, start=lambda item: None if item == "a" else task_upid(item))
        assert watches.events == [("start", 0), ("start", 1), ("end", 0), ("end", 1)]
        assert [item for item, _ in self.ended] == ["b", "c"]

    def test_item_not_ready_waits(self):
        # The items of a group run one after the other, and in order: a2 waits for a1, which waits for x
        watches = FakeWatches(polls={0: 2, 1: 5})
        started = []

        def start(item):
            started.append(item)
            return task_upid(item)

        def ready(item, running, waiting):
            if item[0] in {other[0] for other in [*running, *waiting]}:
                return False
            return item != "a1" or "x" not in running

        self._run(["x", "a1", "a2", "b"], 2, watches, start, ready)
        assert started == ["x", "b", "a1", "a2"]

    def test_progress(self):
        watches = FakeWatches(polls={0: 3, 1: 3})
        with patch("pvecontrol.batch.PROGRESS_INTERVAL", 0), self.assertLogs(level="INFO") as logs:
            self._run(["a", "b"], 2, watches)
        assert "Running: a, b" in "\n".join(logs.output)

    def test_interrupted_while_waiting(self):
        for size in [1, 2]:
            watches = FakeWatches(polls={0: 3, 1: 3})
            with (
                batched(watches, sleep=interrupt),
                self.assertLogs(level="ERROR") as logs,
                self.assertRaises(SystemExit) as exit_info,
            ):
                run_tasks(self.proxmox, ["a", "b", "c"], size, task_upid, MagicMock())
            assert exit_info.exception.code == 130
            running = ", ".join(task_upid(item) for item in ["a", "b"][:size])
            assert (
                f"these tasks still run in Proxmox (follow them with task get UPID --follow): {running}"
                in "\n".join(logs.output)
            ), (size)
            # No task started after the interruption
            assert len(watches.displays) == size

    def test_interrupted_during_a_poll(self):
        # A poll waiting for a slow node: the next tasks are not polled, the command exits
        polled = []

        class Watch:
            def __init__(self, _proxmox, upid, _display):
                self.upid, self.done, self.dots, self.task = upid, False, False, None

            def poll(self):
                polled.append(self.upid)
                interrupt()
                return False

            def running_upid(self):
                return self.upid

        with (
            patch("pvecontrol.batch.TaskWatch", Watch),
            patch("pvecontrol.batch.time.sleep"),
            self.assertLogs(level="ERROR") as logs,
            self.assertRaises(SystemExit) as exit_info,
        ):
            run_tasks(self.proxmox, ["a", "b"], 2, task_upid, MagicMock())
        assert exit_info.exception.code == 130
        assert polled == [task_upid("a")]
        assert f"{task_upid('a')}, {task_upid('b')}" in "\n".join(logs.output)

    def test_interrupted_while_starting(self):
        # The API call that starts the task is not cut: its UPID comes back and is listed, no other task starts
        started = []

        def start(item):
            started.append(item)
            interrupt()
            return task_upid(item)

        for size in [1, 2]:
            started.clear()
            with (
                batched(FakeWatches()),
                self.assertLogs(level="ERROR") as logs,
                self.assertRaises(SystemExit) as exit_info,
            ):
                run_tasks(self.proxmox, ["a", "b"], size, start, MagicMock())
            assert exit_info.exception.code == 130
            assert started == ["a"], size
            assert f"still run in Proxmox (follow them with task get UPID --follow): {task_upid('a')}" in (
                "\n".join(logs.output)
            )

    def test_interrupted_during_the_checks_of_a_start(self):
        # A Ctrl-C while start() checks its item (reads its lock, its config): its task is not started
        def start(item):
            interrupt()
            return None if stop_requested() else task_upid(item)

        end = MagicMock()
        with batched(FakeWatches()), self.assertRaises(SystemExit) as exit_info:
            run_tasks(self.proxmox, ["a", "b"], 2, start, end)
        assert exit_info.exception.code == 130
        end.assert_not_called()
        assert not stop_requested()

    def test_refresh_error(self):
        # The cluster read last is used, the tasks go on
        self.proxmox.refresh.side_effect = proxmoxer.core.ResourceException(500, "Internal Server Error", "")
        watches = FakeWatches()
        with self.assertLogs(level="WARNING") as logs:
            self._run(["a", "b", "c"], 2, watches)
        assert [item for item, _ in self.ended] == ["a", "b", "c"]
        assert "Can't read the cluster again, its state read last is used" in "\n".join(logs.output)

    def test_second_interrupt_exits_at_once(self):
        # An API call that hangs
        def start(_item):
            interrupt()
            interrupt()
            raise AssertionError("not reached")

        with self.assertRaises(SystemExit) as exit_info:
            run_tasks(self.proxmox, ["a"], 2, start, MagicMock())
        assert exit_info.exception.code == 130

    def test_interrupted_without_task_running(self):
        def start(_item):
            interrupt()

        end = MagicMock()
        with self.assertRaises(SystemExit) as exit_info:
            run_tasks(self.proxmox, ["a", "b"], 2, start, end)
        assert exit_info.exception.code == 130
        end.assert_not_called()

    def test_handler_restored(self):
        previous = signal.getsignal(signal.SIGINT)
        with batched(FakeWatches()):
            run_tasks(self.proxmox, ["a"], 2, task_upid, MagicMock())
        assert signal.getsignal(signal.SIGINT) is previous


class TaskWatchTestcase(HaMigrationTestcase):
    """A hamigrate request, the qmigrate task the HA manager starts on its next round, then the end of its migrate
    state, as print_task() follows them, one call per poll"""

    def setUp(self):
        super().setUp()
        # TaskWatch reads the tasks from their node itself
        self.proxmox.api.nodes.return_value.tasks.side_effect = lambda upid: self.endpoints[upid]
        self.output = ""

    def _watch(self, upid=UPID_HAMIGRATE, polls=20, display=Display.END):
        watch = TaskWatch(self.proxmox, upid, display)
        count = None
        with contextlib.redirect_stdout(io.StringIO()) as output:
            for poll in range(1, polls + 1):
                if watch.poll():
                    count = poll
                    break
        self.output = output.getvalue()
        return watch, count

    def _status_calls(self, upid):
        return self.endpoints[upid].status.get.call_count

    def test_ha_migration(self):
        watch, polls = self._watch()
        # The request ends, the HA manager starts its task on the second look, the task runs, then its HA state leaves
        # migrate on the second look
        assert polls == 7
        assert self._status_calls(UPID_HAMIGRATE) == 1
        assert self._status_calls(UPID_QMIGRATE) == 2
        assert self.cluster_tasks.call_count == 2
        assert self.ha_status.call_count == 2
        assert watch.task.upid == UPID_QMIGRATE
        assert watch.upid == UPID_HAMIGRATE
        # The status of each task once it ended
        assert self.output.count(UPID_HAMIGRATE) == 1
        assert self.output.count(UPID_QMIGRATE) == 1

    def test_running_upid(self):
        watch = TaskWatch(self.proxmox, UPID_HAMIGRATE)
        with contextlib.redirect_stdout(io.StringIO()):
            watch.poll()
            # Waiting for the HA manager to start its task: it is listed once it started
            self.cluster_tasks.side_effect = None
            self.cluster_tasks.return_value = [QMIGRATE_ENTRY]
            assert watch.running_upid() == UPID_QMIGRATE
            # Found, then running
            for _ in range(2):
                watch.poll()
            assert watch.running_upid() == UPID_QMIGRATE
            # The qmigrate task ended, the HA manager records it: nothing runs anymore
            watch.poll()
            assert watch.running_upid() is None

    def test_failed_request_is_not_followed(self):
        self.endpoints[UPID_HAMIGRATE] = self._endpoint([{"status": "stopped", "exitstatus": "no such target"}])
        watch, polls = self._watch()
        assert polls == 1
        assert watch.task.failed()
        self.cluster_tasks.assert_not_called()

    def test_ha_manager_never_starts_the_migration(self):
        with patch("pvecontrol.batch.HA_MIGRATION_START_TIMEOUT", 0), self.assertLogs(level="ERROR") as logs:
            watch, _ = self._watch()
        assert watch.done and watch.task is None
        assert f"didn't start the migration requested by {UPID_HAMIGRATE}" in "\n".join(logs.output)

    def test_ha_manager_slow_to_settle(self):
        self.ha_status.side_effect = None
        self.ha_status.return_value = [{"sid": "vm:110", "state": "migrate"}]
        with patch("pvecontrol.batch.HA_MIGRATION_SETTLE_TIMEOUT", 0), self.assertLogs(level="WARNING") as logs:
            watch, _ = self._watch()
        assert watch.task.upid == UPID_QMIGRATE
        assert "still reports vm:110 as migrating" in "\n".join(logs.output)

    def test_ha_api_error_retried(self):
        error = proxmoxer.core.ResourceException(500, "Internal Server Error", "cluster/tasks")
        self.cluster_tasks.side_effect = [error, [QMIGRATE_ENTRY]]
        with self.assertLogs(level="WARNING") as logs:
            watch, _ = self._watch()
        assert watch.task.upid == UPID_QMIGRATE
        assert f"Can't read the state of task {UPID_HAMIGRATE}, trying again" in "\n".join(logs.output)

    def test_ha_api_error_until_the_ha_timeout(self):
        self.cluster_tasks.side_effect = proxmoxer.core.ResourceException(500, "Internal Server Error", "")
        with patch("pvecontrol.batch.HA_MIGRATION_START_TIMEOUT", 0), self.assertLogs(level="WARNING") as logs:
            watch, _ = self._watch()
        assert watch.done and watch.task is None
        assert f"didn't start the migration requested by {UPID_HAMIGRATE}" in "\n".join(logs.output)

    def test_plain_task(self):
        watch, polls = self._watch(UPID_QMIGRATE)
        assert polls == 2
        assert watch.task.exitstatus == "OK"
        self.cluster_tasks.assert_not_called()

    def test_status_error_retried(self):
        # A timeout of the node, then it answers again: the task is not lost
        error = requests.exceptions.Timeout("read timed out")
        self.endpoints[UPID_QMIGRATE] = self._endpoint(
            [{"status": "running"}, error, error, {"status": "stopped", "exitstatus": "OK"}]
        )
        with self.assertLogs(level="WARNING") as logs:
            watch, polls = self._watch(UPID_QMIGRATE)
        assert polls == 4
        assert watch.task.exitstatus == "OK"
        # Warned once, the cluster status read again on each error
        assert "\n".join(logs.output).count("Can't read the state of task") == 1
        assert self.proxmox.refresh.call_count == 2

    def test_status_error_and_node_offline(self):
        def node_goes_offline():
            self.proxmox.is_node_online.return_value = False

        self.proxmox.refresh.side_effect = node_goes_offline
        self.endpoints[UPID_QMIGRATE] = self._endpoint(
            [{"status": "running"}, proxmoxer.core.ResourceException(595, "Errors during connection", "")]
        )
        with self.assertLogs(level="ERROR") as logs:
            watch, polls = self._watch(UPID_QMIGRATE)
        assert polls == 2
        assert watch.task.unknown()
        # No call to the node once it is not online
        assert self._status_calls(UPID_QMIGRATE) == 2
        assert "Lost track of task" in "\n".join(logs.output)

    def test_status_error_until_the_timeout(self):
        # A node that doesn't answer loses the task, one that answers an error lost its status
        for error, lost in [
            (requests.exceptions.Timeout("read timed out"), "can't be reached anymore"),
            (proxmoxer.core.ResourceException(500, "Internal Server Error", ""), "can't read its status"),
        ]:
            self.endpoints[UPID_QMIGRATE] = self._endpoint([{"status": "running"}, error])
            with patch("pvecontrol.batch.TASK_ERROR_TIMEOUT", 0), self.assertLogs(level="ERROR") as logs:
                watch, polls = self._watch(UPID_QMIGRATE)
            assert polls == 2
            assert watch.task.unknown() if lost.startswith("can't be") else watch.task.vanished()
            assert f"Lost track of task {UPID_QMIGRATE}, node pve-devel-2 {lost}" in "\n".join(logs.output)

    def test_log_error_does_not_hold_the_end(self):
        # The log is only shown: the end of the task comes from its status
        endpoint = self._endpoint([{"status": "running"}, {"status": "stopped", "exitstatus": "OK"}])
        endpoint.log.get.side_effect = proxmoxer.core.ResourceException(500, "Internal Server Error", "")
        self.endpoints[UPID_QMIGRATE] = endpoint
        with self.assertLogs(level="WARNING") as logs:
            watch, polls = self._watch(UPID_QMIGRATE, display=Display.LOG)
        assert polls == 2
        assert watch.task.exitstatus == "OK"
        assert endpoint.log.get.call_count == 1
        assert "Can't read the log of task" in "\n".join(logs.output)

    def test_ha_error_warned_once(self):
        self.cluster_tasks.side_effect = proxmoxer.core.ResourceException(500, "Internal Server Error", "")
        with self.assertLogs(level="WARNING") as logs:
            self._watch(polls=10)
        assert "\n".join(logs.output).count("Can't read the state of task") == 1

    def test_node_goes_offline(self):
        watch = TaskWatch(self.proxmox, UPID_QMIGRATE)
        assert not watch.poll()
        # No call reaches the node once it is not online
        self.proxmox.is_node_online.return_value = False
        with contextlib.redirect_stdout(io.StringIO()), self.assertLogs(level="ERROR") as logs:
            assert watch.poll()
        assert watch.task.unknown()
        assert self._status_calls(UPID_QMIGRATE) == 1
        assert "Lost track of task" in "\n".join(logs.output)

    def test_node_goes_offline_while_tasks_run(self):
        # The real TaskWatch in run_tasks(): the 2 tasks of a node that goes offline are lost, and failed
        upids = [UPID_QMIGRATE.replace(":110:", f":{vmid}:") for vmid in (111, 112)]
        for upid in upids:
            self.endpoints[upid] = self._endpoint([{"status": "running"}] * 5)
        polls = []

        def sleep(_seconds):
            polls.append(True)
            if len(polls) == 2:
                self.proxmox.is_node_online.return_value = False

        ended = []
        with (
            patch("pvecontrol.batch.time.sleep", side_effect=sleep),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertLogs(level="ERROR") as logs,
        ):
            run_tasks(self.proxmox, upids, 2, lambda upid: upid, lambda upid, task: ended.append((upid, task)))
        assert [upid for upid, _ in ended] == upids
        assert all(task.unknown() for _, task in ended)
        # Read once while the node was online, never after
        assert [self._status_calls(upid) for upid in upids] == [1, 1]
        assert "\n".join(logs.output).count("Lost track of task") == 2

    def test_dots(self):
        self.endpoints[UPID_QMIGRATE] = self._endpoint(
            [{"status": "running"}, {"status": "running"}, {"status": "stopped", "exitstatus": "OK"}]
        )
        watch, _ = self._watch(UPID_QMIGRATE, display=Display.DOTS)
        # The status of the running task, a dot per poll, then the status of the task ended on a line of its own
        assert self.output.count(UPID_QMIGRATE) == 2
        assert "\n..\n" in self.output
        assert not watch.dots

    def test_log(self):
        endpoint = self._endpoint([{"status": "running"}, {"status": "stopped", "exitstatus": "OK"}])
        endpoint.log.get.side_effect = [[{"n": 1, "t": "starting migration"}], [{"n": 2, "t": "TASK OK"}]]
        self.endpoints[UPID_QMIGRATE] = endpoint
        self._watch(UPID_QMIGRATE, display=Display.LOG)
        assert "log output, follow mode\nstarting migration\nTASK OK\n" in self.output
        # The log is read from the last line read
        assert [call.kwargs["start"] for call in endpoint.log.get.call_args_list] == [0, 1]


class BatchOptionsTestcase(unittest.TestCase):
    """The options are checked before the cluster is read"""

    COMMANDS = {
        "node evacuate": (node_evacuate, ["pve-devel-1"]),
        "vm migrate": (vm_migrate, ["100"]),
        "storage evacuate": (storage_evacuate, ["ceph"]),
    }

    def _run(self, name, args):
        command, arguments = self.COMMANDS[name]
        with patch("pvecontrol.models.cluster.PVECluster.create_from_config", side_effect=AssertionError) as create:
            result = CliRunner().invoke(command, [*arguments, *args], obj={"args": SimpleNamespace(cluster="test")})
        return result, create

    def test_follow_with_batch_refused(self):
        for name in self.COMMANDS:
            result, create = self._run(name, ["--batch", "2", "--follow"])
            assert result.exit_code == 2, name
            assert "--follow can't be used with --batch above 1" in result.output, name
            create.assert_not_called()

    def test_batch_zero_refused(self):
        for name in self.COMMANDS:
            result, _ = self._run(name, ["-b", "0"])
            assert result.exit_code == 2, name
            assert "Invalid value for '-b' / '--batch'" in result.output, name

    def test_wait_deprecated(self):
        for name in ["node evacuate", "vm migrate"]:
            with self.assertLogs(level="WARNING") as logs:
                self._run(name, ["--wait"])
            assert "--wait is the default, the option is deprecated and will be removed" in "\n".join(logs.output)

    def test_wait_hidden(self):
        for name in ["node evacuate", "vm migrate"]:
            result, _ = self._run(name, ["--help"])
            assert "--batch" in result.output
            assert "--wait" not in result.output


class TargetRoomTestcase(unittest.TestCase):
    """The moves running to a target hold the space they will take, the storage usage doesn't tell it yet"""

    GIB = 1024**3

    def setUp(self):
        self.storage = SimpleNamespace(
            node="pve-devel-1", storage="nfs", status="available", free=30 * self.GIB, shared=StorageShared.SHARED
        )
        self.proxmox = SimpleNamespace(storages=[self.storage])

    def _move(self, size, node="pve-devel-1"):
        target = SimpleNamespace(node=node, storage="nfs", shared=StorageShared.SHARED)
        return SimpleNamespace(size=size * self.GIB, target=target, disk=SimpleNamespace(key="scsi0"), vm=MagicMock())

    def test_running_moves_hold_their_space(self):
        reserves = {"nfs": 5 * self.GIB}
        move = self._move(10)
        assert _target_has_room(self.proxmox, move, reserves)
        # A shared storage has one free space, whatever the node of the move running there
        running = [self._move(10, node="pve-devel-2")]
        assert _target_has_room(self.proxmox, move, reserves, running)
        with self.assertLogs(level="WARNING") as logs:
            assert not _target_has_room(self.proxmox, move, reserves, running + [self._move(6)])
        assert "has 14.0 GiB free now" in "\n".join(logs.output)


class DiskMoverReadyTestcase(unittest.TestCase):
    """The moves of storage evacuate wait for the moves of their VM, running or waiting"""

    def _move(self, vmid, target):
        return SimpleNamespace(
            vm=SimpleNamespace(vmid=vmid),
            target=SimpleNamespace(node="pve-devel-1", storage=target, shared=StorageShared.LOCAL),
        )

    def test_ready(self):
        mover = _DiskMover(MagicMock(), {}, {}, (False, None), False)
        other = self._move(200, "zfs")
        scsi0, efidisk0 = self._move(100, "lvm"), self._move(100, "lvm")
        assert mover.ready(scsi0, [other], [])
        # A disk of a VM moving waits
        assert not mover.ready(efidisk0, [scsi0], [])
        # So does a disk after one of its VM waiting (for room): it would take its name on the target
        assert not mover.ready(efidisk0, [other], [scsi0])
