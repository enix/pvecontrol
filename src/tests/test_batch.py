import contextlib
import io
import os
import signal
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import proxmoxer.core
from click.testing import CliRunner

from pvecontrol.actions.node import evacuate as node_evacuate
from pvecontrol.actions.storage import _target_has_room, evacuate as storage_evacuate
from pvecontrol.actions.vm import migrate as vm_migrate
from pvecontrol.batch import TaskWatch, run_tasks
from pvecontrol.models.storage import StorageShared
from pvecontrol.models.task import PVETask
from tests.test_ha_migration import HaMigrationTestcase, QMIGRATE_ENTRY, UPID_HAMIGRATE, UPID_QMIGRATE

UPID = "UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmigrate:100:root@pam:"


def task_upid(item):
    """The UPID of the task of a test item, the item as its id"""
    return f"UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmigrate:{item}:root@pam:"


def interrupt(*_args, **_kwargs):
    """Ctrl-C, as the terminal sends it"""
    os.kill(os.getpid(), signal.SIGINT)


class FakeWatches:
    """Stands for batch.TaskWatch: the n-th task started is done after polls[n] polls (1 by default), with the exit
    status exitstatus[n] ("OK" by default). events records ("start", n) and ("end", n) in order"""

    def __init__(self, polls=None, exitstatus=None):
        self.polls = polls or {}
        self.exitstatus = exitstatus or {}
        self.events = []

    def __call__(self, _proxmox, upid):
        index = sum(1 for event, _ in self.events if event == "start")
        self.events.append(("start", index))
        return _FakeWatch(self, index, upid)

    def max_running(self):
        running = top = 0
        for event, _ in self.events:
            running += 1 if event == "start" else -1
            top = max(top, running)
        return top


class _FakeWatch:
    def __init__(self, watches, index, upid):
        self.watches, self.index, self.upid, self.current = watches, index, upid, upid
        self.left = watches.polls.get(index, 1)
        self.task = None
        self.done = False

    def poll(self):
        self.left -= 1
        if self.left <= 0 and not self.done:
            self.done = True
            status = self.watches.exitstatus.get(self.index, "OK")
            self.task = PVETask(None, UPID, summary={"endtime": 1, "status": status})
            self.watches.events.append(("end", self.index))
        return self.done


@contextlib.contextmanager
def batched(watches):
    """Run the batches with the fake watches, without waiting between the polls"""
    with patch("pvecontrol.batch.TaskWatch", watches), patch("pvecontrol.batch.time.sleep"):
        yield


class RunTasksTestcase(unittest.TestCase):

    def setUp(self):
        self.proxmox = MagicMock()
        self.ended = []

    def _run(self, items, size, watches, start=None, ready=None):
        with batched(watches):
            run_tasks(
                self.proxmox,
                items,
                size,
                start or task_upid,
                lambda item, task: self.ended.append((item, task.exitstatus if task else None)),
                ready=ready,
            )

    def test_one_by_one_prints_and_waits_for_each_task(self):
        task = PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})
        with patch("pvecontrol.batch.print_task", return_value=task) as print_task:
            run_tasks(self.proxmox, ["a", "b"], 1, task_upid, lambda *args: self.ended.append(args))
        assert [call.args[1] for call in print_task.call_args_list] == [task_upid("a"), task_upid("b")]
        assert all(call.kwargs == {"wait": True, "exit_if_lost": False} for call in print_task.call_args_list)
        assert self.ended == [("a", task), ("b", task)]

    def test_window(self):
        # Task 0 runs longer than task 1: task 2 takes the slot of task 1
        watches = FakeWatches(polls={0: 3, 1: 1, 2: 1}, exitstatus={1: "failed"})
        self._run(["a", "b", "c"], 2, watches)
        assert watches.events == [("start", 0), ("start", 1), ("end", 1), ("start", 2), ("end", 2), ("end", 0)]
        assert watches.max_running() == 2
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
        # a1 and a2 can't run together: b goes before a2
        watches = FakeWatches(polls={0: 2, 1: 5})
        started = []

        def start(item):
            started.append(item)
            return task_upid(item)

        self._run(
            ["a1", "a2", "b"], 2, watches, start, ready=lambda item, running: item[0] not in {r[0] for r in running}
        )
        assert started == ["a1", "b", "a2"]
        assert ("end", 0) in watches.events[: watches.events.index(("start", 2))]

    def test_progress(self):
        watches = FakeWatches(polls={0: 3, 1: 3})
        with patch("pvecontrol.batch.PROGRESS_INTERVAL", 0), self.assertLogs(level="INFO") as logs:
            self._run(["a", "b"], 2, watches)
        assert "Running: a, b" in "\n".join(logs.output)

    def test_interrupted_while_waiting(self):
        with (
            batched(FakeWatches()),
            patch("pvecontrol.batch.time.sleep", side_effect=interrupt),
            self.assertLogs(level="ERROR") as logs,
            self.assertRaises(SystemExit) as exit_info,
        ):
            run_tasks(self.proxmox, ["a", "b", "c"], 2, task_upid, MagicMock())
        assert exit_info.exception.code == 130
        assert (
            f"these tasks still run in Proxmox (follow them with task get UPID --follow): {task_upid('a')}, "
            f"{task_upid('b')}" in "\n".join(logs.output)
        )

    def test_interrupted_one_by_one(self):
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            patch("pvecontrol.batch.print_task", side_effect=interrupt),
            self.assertLogs(level="ERROR") as logs,
            self.assertRaises(SystemExit) as exit_info,
        ):
            run_tasks(self.proxmox, ["a", "b"], 1, task_upid, MagicMock())
        assert exit_info.exception.code == 130
        assert f"still run in Proxmox (follow them with task get UPID --follow): {task_upid('a')}" in (
            "\n".join(logs.output)
        )
        # The message doesn't follow the dots of the wait on the same line
        assert output.getvalue() == "\n"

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
                patch("pvecontrol.batch.print_task") as print_task,
                self.assertLogs(level="ERROR") as logs,
                self.assertRaises(SystemExit) as exit_info,
            ):
                run_tasks(self.proxmox, ["a", "b"], size, start, MagicMock())
            assert exit_info.exception.code == 130
            assert started == ["a"], size
            print_task.assert_not_called()
            assert f"still run in Proxmox (follow them with task get UPID --follow): {task_upid('a')}" in (
                "\n".join(logs.output)
            )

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

    def test_ha_migration_listed_by_its_qmigrate_task(self):
        # The hamigrate request ended already, the HA manager runs the migration in its own task
        self.proxmox.api.cluster.tasks.get.return_value = [QMIGRATE_ENTRY]
        with (
            patch("pvecontrol.batch.print_task", side_effect=interrupt),
            self.assertLogs(level="ERROR") as logs,
            self.assertRaises(SystemExit),
        ):
            run_tasks(self.proxmox, ["a"], 1, lambda _item: UPID_HAMIGRATE, MagicMock())
        assert f"still run in Proxmox (follow them with task get UPID --follow): {UPID_QMIGRATE}" in (
            "\n".join(logs.output)
        )


class TaskWatchTestcase(HaMigrationTestcase):
    """A hamigrate request, the qmigrate task the HA manager starts on its next round, then the end of its migrate
    state, as print_task() follows them, one call per poll"""

    def _watch(self, upid=UPID_HAMIGRATE, polls=20):
        watch = TaskWatch(self.proxmox, upid)
        with contextlib.redirect_stdout(io.StringIO()):
            for count in range(1, polls + 1):
                if watch.poll():
                    return watch, count
        return watch, None

    def test_ha_migration(self):
        watch, polls = self._watch()
        # The request ends, the HA manager starts its task on the second look, the task runs, then its HA state leaves
        # migrate on the second look
        assert polls == 7
        assert [call.args[0] for call in self.proxmox.get_task.call_args_list] == [UPID_HAMIGRATE, UPID_QMIGRATE]
        assert self.cluster_tasks.call_count == 2
        assert self.ha_status.call_count == 2
        assert watch.task.upid == UPID_QMIGRATE
        assert watch.upid == UPID_HAMIGRATE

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

    def test_api_error_retried(self):
        error = proxmoxer.core.ResourceException(500, "Internal Server Error", "cluster/tasks")
        self.cluster_tasks.side_effect = [error, [QMIGRATE_ENTRY]]
        with self.assertLogs(level="WARNING") as logs:
            watch, _ = self._watch()
        assert watch.task.upid == UPID_QMIGRATE
        assert f"Can't read the state of task {UPID_HAMIGRATE}, trying again" in "\n".join(logs.output)

    def test_api_error_until_the_ha_timeout(self):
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

    def test_node_goes_offline(self):
        watch = TaskWatch(self.proxmox, UPID_QMIGRATE)
        assert not watch.poll()
        # No call reaches the node once it is not online
        self.proxmox.is_node_online.return_value = False
        with contextlib.redirect_stdout(io.StringIO()), self.assertLogs(level="ERROR") as logs:
            assert watch.poll()
        assert watch.task.unknown()
        assert self.endpoints[UPID_QMIGRATE].status.get.call_count == 1
        assert "Lost track of task" in "\n".join(logs.output)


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
