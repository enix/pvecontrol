import contextlib
import io
import unittest
from unittest.mock import MagicMock, patch

import proxmoxer.core

from pvecontrol.batch import Display, TaskWatch
from tests.fixtures.batch import poll_watch

# As captured on PVE 9.2.34: the API answers a start of a VM managed by HA with a hastart task, which only hands the
# request to the HA manager. Its LRM runs the qmstart task on its next round, and starts the VM again when it fails
UPID_HASTART = "UPID:pve-devel-2:002AE663:0633071E:6B215427:hastart:8103:root@pam:"
UPID_QMSTART_FAILED = "UPID:pve-devel-2:002AE668:06330800:6B21542A:qmstart:8103:root@pam:"
UPID_QMSTART = "UPID:pve-devel-2:002AE66F:06330C00:6B215434:qmstart:8103:root@pam:"
UPID_OLD_QMSTART = "UPID:pve-devel-2:002ADF8F:0632B4D0:6B215354:qmstart:8103:root@pam:"
UPID_HASTOP = "UPID:pve-devel-2:002AE720:06330EF3:6B21543B:hastop:8103:root@pam:"
UPID_QMSTOP = "UPID:pve-devel-2:002AE730:06330F80:6B215445:qmstop:8103:root@pam:"
UPID_PLAIN_QMSTART = "UPID:pve-devel-2:002AEB54:063344AA:6B2154C4:qmstart:8103:root@pam:"


def entry(upid, starttime):
    """A task as cluster/tasks lists it"""
    fields = upid.split(":")
    return {"upid": upid, "type": fields[5], "id": fields[6], "node": fields[1], "starttime": starttime}


QMSTART_FAILED = entry(UPID_QMSTART_FAILED, 0x6B21542A)
QMSTART = entry(UPID_QMSTART, 0x6B215434)
# An older start of the VM, before the request: never followed
OLD_QMSTART = entry(UPID_OLD_QMSTART, 0x6B215354)
QMSTOP = entry(UPID_QMSTOP, 0x6B215445)


def ha_service(state):
    """An entry of cluster/ha/status/current for vm:8103"""
    return {"id": "service:vm:8103", "sid": "vm:8103", "type": "service", "state": state}


class HaPowerTestcase(unittest.TestCase):
    """A hastart / hastop request, the tasks the HA manager runs for it, then the HA state of the VM"""

    def setUp(self):
        self.endpoints = {
            UPID_HASTART: self._endpoint([{"status": "stopped", "exitstatus": "OK"}]),
            UPID_HASTOP: self._endpoint([{"status": "stopped", "exitstatus": "OK"}]),
            UPID_QMSTART: self._endpoint([{"status": "running"}, {"status": "stopped", "exitstatus": "OK"}]),
            UPID_QMSTART_FAILED: self._endpoint(
                [{"status": "stopped", "exitstatus": "start failed: QEMU exited with code 1"}]
            ),
            UPID_QMSTOP: self._endpoint([{"status": "stopped", "exitstatus": "OK"}]),
            UPID_PLAIN_QMSTART: self._endpoint([{"status": "stopped", "exitstatus": "OK"}]),
        }
        self.proxmox = MagicMock()
        self.proxmox.is_node_online.return_value = True
        self.proxmox.api.nodes.return_value.tasks.side_effect = lambda upid: self.endpoints[upid]
        self.cluster_tasks = self.proxmox.api.cluster.tasks.get
        self.ha_status = self.proxmox.api.cluster.ha.status.current.get
        self.output = ""

    @staticmethod
    def _endpoint(statuses):
        endpoint = MagicMock()
        endpoint.status.get.side_effect = statuses
        endpoint.log.get.return_value = [{"n": 1, "t": "TASK OK"}]
        return endpoint

    def _watch(self, upid=UPID_HASTART, polls=30, display=Display.END):
        watch, count, self.output = poll_watch(self.proxmox, upid, display, polls)
        return watch, count

    def test_start(self):
        # The HA manager starts its task on the second look, the task runs, then the HA state is started on the
        # second look
        self.cluster_tasks.side_effect = [[OLD_QMSTART], [QMSTART, OLD_QMSTART], [QMSTART], [QMSTART]]
        self.ha_status.side_effect = [[ha_service("starting")], [ha_service("starting")], [ha_service("started")]]
        with self.assertLogs(level="INFO") as logs:
            watch, polls = self._watch()
        assert polls == 7
        assert watch.task.upid == UPID_QMSTART
        assert not watch.task.failed()
        assert f"Following the task run by the HA manager: {UPID_QMSTART}" in "\n".join(logs.output)
        # The status of each task once it ended
        assert self.output.count(UPID_HASTART) == 1
        assert self.output.count(UPID_QMSTART) == 1

    def test_start_tried_again(self):
        # The first start fails, the HA manager starts the VM again
        self.cluster_tasks.side_effect = [[QMSTART_FAILED], [QMSTART_FAILED], [QMSTART, QMSTART_FAILED], [QMSTART]]
        self.ha_status.side_effect = [[ha_service("starting")], [ha_service("started")]]
        with self.assertLogs(level="WARNING") as logs:
            watch, _ = self._watch()
        assert watch.task.upid == UPID_QMSTART
        assert not watch.task.failed()
        assert (
            f"Task {UPID_QMSTART_FAILED} failed: start failed: QEMU exited with code 1, waiting for the HA manager"
            in "\n".join(logs.output)
        )

    def test_error_state(self):
        # The HA manager gave up: the VM fails, whatever the last task
        self.cluster_tasks.side_effect = [[QMSTART_FAILED], [QMSTART_FAILED]]
        self.ha_status.side_effect = [[ha_service("error")]]
        with self.assertLogs(level="ERROR") as logs:
            watch, _ = self._watch()
        assert watch.done and watch.task is None
        assert "The HA manager couldn't start vm:8103, it is in the error state" in "\n".join(logs.output)

    def test_stop(self):
        self.cluster_tasks.side_effect = [[], [QMSTOP], [QMSTOP]]
        self.ha_status.side_effect = [[ha_service("started")], [ha_service("stopped")]]
        watch, _ = self._watch(UPID_HASTOP)
        assert watch.task.upid == UPID_QMSTOP
        assert self.ha_status.call_count == 2

    def test_stop_error_state(self):
        self.cluster_tasks.return_value = []
        self.ha_status.return_value = [ha_service("error")]
        with self.assertLogs(level="ERROR") as logs:
            watch, _ = self._watch(UPID_HASTOP)
        assert watch.task is None
        assert "The HA manager couldn't stop vm:8103" in "\n".join(logs.output)

    def test_ha_manager_never_acts(self):
        # The request ended OK, the HA state never shows the HA manager took it
        self.cluster_tasks.return_value = []
        self.ha_status.return_value = [ha_service("stopped")]
        with patch("pvecontrol.batch.HA_TASK_START_TIMEOUT", 0), self.assertLogs(level="ERROR") as logs:
            watch, _ = self._watch()
        assert watch.done and watch.task is None
        assert (
            f"The HA manager didn't act on the request {UPID_HASTART}, the HA state of vm:8103 is stopped"
            in "\n".join(logs.output)
        )

    def test_request_taken_has_no_timeout(self):
        # The HA manager took the request, its task waits for the max_workers tasks running on the node
        self.cluster_tasks.side_effect = [[]] * 5 + [[QMSTOP], [QMSTOP]]
        self.ha_status.side_effect = [[ha_service("request_stop")]] * 5 + [[ha_service("stopped")]]
        with patch("pvecontrol.batch.HA_TASK_START_TIMEOUT", 0):
            watch, _ = self._watch(UPID_HASTOP)
        assert watch.task.upid == UPID_QMSTOP
        assert not watch.task.failed()

    def test_shutdown(self):
        upid_qmshutdown = UPID_QMSTOP.replace("qmstop", "qmshutdown")
        self.endpoints[upid_qmshutdown] = self._endpoint(
            [{"status": "running"}, {"status": "stopped", "exitstatus": "OK"}]
        )
        qmshutdown = entry(upid_qmshutdown, 0x6B215445)
        self.cluster_tasks.return_value = [qmshutdown]
        self.ha_status.side_effect = [[ha_service("request_stop")], [ha_service("stopped")]]
        watch, _ = self._watch(UPID_HASTOP)
        assert watch.task.upid == upid_qmshutdown

    def test_relocation(self):
        # The start fails, the HA manager relocates the VM to another node and starts it there
        upid_qmigrate = "UPID:pve-devel-2:002AE0A4:0632BC86:6B215440:qmigrate:8103:root@pam:"
        upid_qmstart_3 = "UPID:pve-devel-3:00018B62:00167BF1:6B215450:qmstart:8103:root@pam:"
        self.endpoints[upid_qmigrate] = self._endpoint([{"status": "stopped", "exitstatus": "OK"}])
        self.endpoints[upid_qmstart_3] = self._endpoint([{"status": "stopped", "exitstatus": "OK"}])
        tasks = [QMSTART_FAILED, entry(upid_qmigrate, 0x6B215440), entry(upid_qmstart_3, 0x6B215450)]
        self.cluster_tasks.return_value = tasks
        self.ha_status.side_effect = [[ha_service("started")]]
        with self.assertLogs(level="INFO") as logs:
            watch, _ = self._watch()
        assert watch.task.upid == upid_qmstart_3
        output = "\n".join(logs.output)
        assert all(f"Following the task run by the HA manager: {task['upid']}" in output for task in tasks)

    def test_success_after_a_failed_task(self):
        # The HA state tells the result, even when the retry of the HA manager isn't listed yet
        self.cluster_tasks.return_value = [QMSTART_FAILED]
        self.ha_status.side_effect = [[ha_service("started")]]
        with self.assertLogs(level="WARNING"):
            watch, _ = self._watch()
        assert watch.task.upid == UPID_HASTART
        assert not watch.task.failed()

    def test_dots(self):
        # With --batch 1, a dot per poll while waiting for the HA manager too, the line ended before each status
        self.cluster_tasks.side_effect = [[], [QMSTART], [QMSTART], [QMSTART]]
        self.ha_status.side_effect = [[ha_service("starting")], [ha_service("starting")], [ha_service("started")]]
        self._watch(display=Display.DOTS)
        lines = self.output.splitlines()
        # The wait for the qmstart task, its run, the wait for the HA state
        assert [line for line in lines if line.startswith(".")] == [".", ".", ".."]
        # No status table starts on a line of dots, the last line is ended
        assert not any(line.startswith(".") and "+" in line for line in lines)
        assert self.output.endswith("\n")

    def test_failed_request_is_not_followed(self):
        self.endpoints[UPID_HASTART] = self._endpoint(
            [
                {
                    "status": "stopped",
                    "exitstatus": "command 'ha-manager set vm:8103 --state started' failed: exit code 255",
                }
            ]
        )
        watch, polls = self._watch()
        assert polls == 1
        assert watch.task.failed()
        self.cluster_tasks.assert_not_called()

    def test_plain_task(self):
        # A VM whose HA state is ignored: the API starts it itself
        watch, polls = self._watch(UPID_PLAIN_QMSTART)
        assert polls == 1
        assert watch.task.exitstatus == "OK"
        self.cluster_tasks.assert_not_called()

    def test_api_error_retried(self):
        error = proxmoxer.core.ResourceException(500, "Internal Server Error", "cluster/tasks")
        self.cluster_tasks.side_effect = [error, [QMSTOP], [QMSTOP]]
        self.ha_status.side_effect = [[ha_service("stopped")]]
        with self.assertLogs(level="WARNING") as logs:
            watch, _ = self._watch(UPID_HASTOP)
        assert watch.task.upid == UPID_QMSTOP
        assert f"Can't read the state of task {UPID_HASTOP}, trying again" in "\n".join(logs.output)

    def test_running_upid(self):
        self.cluster_tasks.side_effect = [[], [QMSTART], [QMSTART], [QMSTART]]
        self.ha_status.side_effect = [[ha_service("starting")], [ha_service("starting")], [ha_service("started")]]
        watch = TaskWatch(self.proxmox, UPID_HASTART)
        with contextlib.redirect_stdout(io.StringIO()):
            # The request ended, the HA manager hasn't started its task: the request is listed
            watch.poll()
            watch.poll()
            assert watch.running_upid() == UPID_HASTART
            # Its task found, then running
            watch.poll()
            watch.poll()
            assert watch.running_upid() == UPID_QMSTART
            # Its task ended, the HA state not settled yet
            watch.poll()
            assert watch.running_upid() == UPID_HASTART
            watch.poll()
            watch.poll()
            assert watch.done
            assert watch.running_upid() is None

    def test_api_errors_until_the_timeout(self):
        # The HA state can't be read anymore once the task ended: the request, not the task, is named
        error = proxmoxer.core.ResourceException(500, "Internal Server Error", "cluster/ha/status/current")
        self.cluster_tasks.return_value = [QMSTOP]
        self.ha_status.side_effect = error
        with patch("pvecontrol.batch.HA_TASK_START_TIMEOUT", 0), self.assertLogs(level="WARNING") as logs:
            watch, _ = self._watch(UPID_HASTOP)
        assert watch.done and watch.task is None
        output = "\n".join(logs.output)
        assert f"Can't read the state of task {UPID_HASTOP}, trying again" in output
        assert f"didn't act on the request {UPID_HASTOP}, the HA state of vm:8103 is unknown" in output

    def test_dots_ended_before_the_log(self):
        # The dots of the wait go to stdout, the log to stderr: the line is ended first
        self.cluster_tasks.side_effect = [[], [QMSTART], [QMSTART], [QMSTART]]
        self.ha_status.side_effect = [[ha_service("starting")], [ha_service("started")]]
        events = []
        with (
            patch("pvecontrol.batch.logging.info", side_effect=lambda *_args: events.append("log")),
            patch("builtins.print", side_effect=lambda *args, **_kwargs: events.append(args[0] if args else "")),
        ):
            self._watch(display=Display.DOTS)
        log = events.index("log")
        assert events[log - 2 : log] == [".", ""]

    def test_log_of_the_next_task_after_a_log_error(self):
        # The log of the first start can't be read: the log of the start tried again is still printed
        self.endpoints[UPID_QMSTART_FAILED].log.get.side_effect = proxmoxer.core.ResourceException(
            500, "Internal Server Error", "log"
        )
        self.endpoints[UPID_QMSTART].log.get.return_value = [{"n": 1, "t": "started again"}]
        self.cluster_tasks.return_value = [QMSTART_FAILED, QMSTART]
        self.ha_status.side_effect = [[ha_service("started")]]
        with self.assertLogs(level="WARNING"):
            self._watch(display=Display.LOG)
        assert "started again" in self.output
