"""Run the tasks of a plan, up to a number of them at once, waiting for each one: Proxmox VE has no queue, the tasks
started at once all run in parallel. Shared by node evacuate, vm migrate and storage evacuate"""

import logging
import signal
import sys
import time
from enum import Enum

from proxmoxer.tools import Tasks

from pvecontrol.models.task import PVETask, TaskRunningStatus
from pvecontrol.utils import (
    HA_MIGRATION_SETTLE_TIMEOUT,
    HA_POWER_PENDING_STATES,
    HA_POWER_STATES,
    HA_POWER_TASK_TYPES,
    HA_TASK_START_TIMEOUT,
    NODE_ERRORS,
    exitstatus_ok,
    find_ha_migration_upid,
    find_ha_tasks,
    ha_migrating,
    ha_service_state,
    node_unreachable,
    print_taskstatus,
)

POLL_INTERVAL = 2
PROGRESS_INTERVAL = 30
# How long the node of a running task may fail to answer before the task is lost
TASK_ERROR_TIMEOUT = 120

# The _Runner of the run_tasks() call running, for stop_requested()
_RUNNER = None


def stop_requested():
    """Tell whether a Ctrl-C asked to stop starting tasks: the start callbacks of run_tasks() check it right before the
    API call that starts their task, after their own checks, which may take long"""
    return bool(_RUNNER and _RUNNER.interrupted)


class Display(Enum):
    """What a TaskWatch prints of its task: its status once it ended, or its status, then a dot per poll or its log"""

    END = 1
    DOTS = 2
    LOG = 3


class TaskWatch:
    """Wait for the end of a task: poll() reads its state once. A hamigrate request is followed by the qmigrate task
    the HA manager runs, then by the end of the migrate state of the VM, as print_task() does. A hastart / hastop
    request is followed by every task the HA manager runs for it (it may try again, relocate the VM), until the HA
    state of the VM is the one requested, or error.

    An API error is retried on the next poll: the HA timeouts still apply, and a task whose node is not online
    anymore, or didn't answer for TASK_ERROR_TIMEOUT, is lost (UNKNOWN). A node that answers an error for as long
    makes it VANISHED. The log is not retried: it is only shown"""

    def __init__(self, proxmox, upid, display=Display.END):
        self.upid = upid
        # The task that tells the result once done: the qmigrate task of an HA migration, None when it never started
        self.task = None
        self.done = False
        # The task waited for now: the qmigrate task of an HA migration once the HA manager started it
        self.current = upid
        # A line of dots is open on stdout
        self.dots = False
        self._proxmox = proxmox
        self._display = display
        self._sid = None
        # The end of the HA step waited for, None while a task runs
        self._deadline = None
        # Since when the node of the task doesn't answer, None while it does
        self._failing_since = None
        # The HA state a hastart / hastop request waits for, None for any other task
        self._power_state = None
        # The tasks the HA manager ran for a hastart / hastop request, followed already
        self._followed = set()
        # The HA state of the VM read last while waiting for a hastart / hastop request
        self._ha_state = None
        # The hastart / hastop request once it ended OK
        self._request = None
        # An API error was logged while waiting for an HA step
        self._ha_warned = False
        self._log_failed = False
        self._lastline = 0
        self._shown = False
        self._step = self._poll_task

    def poll(self):
        """Read the state of the task once, return True once it is done"""
        try:
            self._step()
        except NODE_ERRORS as e:
            self._error(e)
        return self.done

    def running_upid(self):
        """The task still running in Proxmox, None once its wait is over: the qmigrate task of an HA migration once
        the HA manager started it, the hamigrate request before, a hastart / hastop request between the tasks the HA
        manager runs for it"""
        if self.done or self._step == self._poll_ha_settled:
            return None
        if self._step == self._poll_ha_power:
            # Between 2 tasks of the HA manager: the request is still handled
            return self.upid
        if self._step == self._poll_ha_start:
            try:
                return find_ha_migration_upid(self._proxmox, self.upid) or self.upid
            except NODE_ERRORS:
                return self.upid
        return self.current

    def _poll_task(self):
        if self.task is None or self.task.upid != self.current:
            self._shown = False
            self._lastline = 0
            # The next task the HA manager runs for a request: its log may be read
            self._log_failed = False
            if self._proxmox.is_node_online(Tasks.decode_upid(self.current)["node"]):
                self.task = PVETask(self._proxmox.api, self.current, summary={})
            else:
                # Every call proxied to a node that is not online fails or hangs: cluster/tasks tells what it knows
                self.task = self._proxmox.get_task(self.current)
                if self.task is None:
                    self._end_dots()
                    logging.error("Task %s not found", self.current)
                    self.done = True
                    return
        if self.task.running():
            if self._proxmox.is_node_online(self.task.node):
                self.task.refresh(raise_errors=True)
            else:
                self.task.runningstatus = TaskRunningStatus.UNKNOWN
        self._failing_since = None
        self._show_progress()
        if not self.task.running():
            self._task_ended()

    def _error(self, error):
        if self._step != self._poll_task:
            if not self._ha_warned:
                self._ha_warned = True
                # The request the HA manager handles: the task followed last, if any, has ended
                logging.warning("Can't read the state of task %s, trying again: %s", self.upid, error)
            if time.monotonic() >= self._deadline:
                self._expired()
            return
        now = time.monotonic()
        if self._failing_since is None:
            self._failing_since = now
            logging.warning("Can't read the state of task %s, trying again: %s", self.current, error)
        # The node may have gone offline: read the cluster status again before calling it
        try:
            self._proxmox.refresh()
        except NODE_ERRORS as e:
            logging.debug("Can't read the cluster status: %s", e)
        node = Tasks.decode_upid(self.current)["node"]
        offline = not self._proxmox.is_node_online(node)
        if offline or now - self._failing_since >= TASK_ERROR_TIMEOUT:
            if self.task is None or self.task.upid != self.current:
                self.task = PVETask(self._proxmox.api, self.current, summary={})
            # A node that answers an error all along lost the status of the task
            unknown = offline or node_unreachable(error)
            self.task.runningstatus = TaskRunningStatus.UNKNOWN if unknown else TaskRunningStatus.VANISHED
            self._task_ended()

    def _show_progress(self):
        if self._display == Display.END:
            return
        if not self._shown:
            self._shown = True
            if self.task.running():
                # The dots of the wait for the HA manager
                self._end_dots()
                print_taskstatus(self.task)
                if self._display == Display.LOG:
                    print("log output, follow mode")
        if self._display == Display.LOG:
            self._print_log()
        elif self.task.running():
            print(".", end="", flush=True)
            self.dots = True

    def _print_log(self):
        if self.task.unknown() or self.task.vanished() or self._log_failed:
            return
        try:
            log = self.task.log(limit=0, start=self._lastline)
        except NODE_ERRORS as e:
            # Only shown: the status of the task tells its end
            logging.warning("Can't read the log of task %s, it is not followed anymore: %s", self.task.upid, e)
            self._log_failed = True
            return
        for line in log:
            print(str(line["t"]))
            self._lastline = max(self._lastline, line["n"])

    def _end_dots(self):
        """End the line of the dots of the wait"""
        if self.dots:
            print("")
            self.dots = False

    def _task_ended(self):
        self._end_dots()
        print_taskstatus(self.task)
        if self.task.unknown():
            logging.error("Lost track of task %s, node %s can't be reached anymore", self.task.upid, self.task.node)
            self.done = True
        elif self.task.vanished():
            logging.error("Lost track of task %s, node %s can't read its status", self.task.upid, self.task.node)
            self.done = True
        elif self._power_state:
            # A task the HA manager ran for a hastart / hastop request: its HA state tells whether it tries again
            if self.task.failed():
                logging.warning(
                    "Task %s failed: %s, waiting for the HA manager, which may try again",
                    self.task.upid,
                    self.task.exitstatus,
                )
            self._wait_ha_power()
        elif self.task.type in HA_POWER_STATES and exitstatus_ok(self.task.exitstatus):
            self._power_state = HA_POWER_STATES[self.task.type]
            self._request = self.task
            self._sid = f"vm:{Tasks.decode_upid(self.upid)['id']}"
            self._wait_ha_power()
        elif self.task.type == "hamigrate" and exitstatus_ok(self.task.exitstatus):
            self._deadline = time.monotonic() + HA_TASK_START_TIMEOUT
            self._step = self._poll_ha_start
        elif self._sid:
            self._deadline = time.monotonic() + HA_MIGRATION_SETTLE_TIMEOUT
            self._step = self._poll_ha_settled
        else:
            self.done = True

    def _poll_ha_start(self):
        ha_upid = find_ha_migration_upid(self._proxmox, self.upid)
        if ha_upid:
            logging.info("Following the migration run by the HA manager: %s", ha_upid)
            self.current = ha_upid
            self._sid = f"vm:{Tasks.decode_upid(self.upid)['id']}"
            self._deadline = None
            self._step = self._poll_task
        elif time.monotonic() >= self._deadline:
            self._expired()

    def _wait_ha_power(self):
        self._deadline = time.monotonic() + HA_TASK_START_TIMEOUT
        # The state of an earlier round, and its read errors, tell nothing about this one
        self._ha_state = None
        self._ha_warned = False
        self._step = self._poll_ha_power

    def _poll_ha_power(self):
        # The next task the HA manager ran for the request, then its HA state once no task is left to follow
        started = [
            upid for upid in find_ha_tasks(self._proxmox, self.upid, HA_POWER_TASK_TYPES) if upid not in self._followed
        ]
        if started:
            self._followed.add(started[0])
            self._end_dots()
            logging.info("Following the task run by the HA manager: %s", started[0])
            self.current = started[0]
            self._deadline = None
            self._step = self._poll_task
            return
        if self._display == Display.DOTS:
            print(".", end="", flush=True)
            self.dots = True
        state = self._ha_state = ha_service_state(self._proxmox, self._sid)
        if state in (self._power_state, "error"):
            self._end_dots()
        if state == self._power_state:
            # The HA state tells the result: a task that failed before was tried again
            if self.task.failed():
                self.task = self._request
            self.done = True
        elif state == "error":
            action = "start" if self._power_state == "started" else "stop"
            logging.error("The HA manager couldn't %s %s, it is in the error state", action, self._sid)
            self.task = None
            self.done = True
        elif state in HA_POWER_PENDING_STATES[self._request.type]:
            # The HA manager took the request: its task may wait for others, max_workers at once on a node
            self._deadline = time.monotonic() + HA_TASK_START_TIMEOUT
        elif time.monotonic() >= self._deadline:
            self._expired()

    def _poll_ha_settled(self):
        # The HA manager records the end of a migration on its next round only, and ignores new requests until then
        if not ha_migrating(self._proxmox, self._sid):
            self.done = True
        elif time.monotonic() >= self._deadline:
            self._expired()

    def _expired(self):
        """The HA step waited for didn't come in time"""
        self._end_dots()
        if self._step == self._poll_ha_start:
            logging.error("The HA manager didn't start the migration requested by %s", self.upid)
            self.task = None
        elif self._step == self._poll_ha_power:
            logging.error(
                "The HA manager didn't act on the request %s, the HA state of %s is %s",
                self.upid,
                self._sid,
                self._ha_state or "unknown",
            )
            self.task = None
        else:
            logging.warning("The HA manager still reports %s as migrating", self._sid)
        self.done = True


def run_tasks(proxmox, items, size, start, end, *, follow=False, ready=None, describe=str):
    """Start the task of each item, in order, with at most size of them running at once, and wait for each one.

    start(item) runs the checks of the item and starts its task: it returns the UPID, None when the item is left out
    (it reports why). end(item, task) gets the task that tells the result, None when an HA migration never started.
    ready(item, running, waiting) tells whether item may start while the running items run, waiting being the items
    before it that wait: an item not ready waits, the next ones go first. The cluster is read again once a task ends,
    before the next ones start. With size 1, the status of the task and a dot per poll are printed, or its log with
    follow; above 1, the status of each task once it ended.

    Ctrl-C stops starting tasks and exits 130 within a poll, listing the tasks left running in Proxmox: start(item)
    checks stop_requested() right before starting its task. A second Ctrl-C exits at once.
    """
    global _RUNNER  # pylint: disable=global-statement
    runner = _Runner(proxmox, start, end, describe)
    display = Display.LOG if follow else Display.DOTS if size == 1 else Display.END
    previous = signal.signal(signal.SIGINT, runner.handle_interrupt)
    _RUNNER = runner
    try:
        runner.run(items, size, ready or (lambda _item, _running, _waiting: True), display)
    finally:
        _RUNNER = None
        signal.signal(signal.SIGINT, previous)


class _Runner:
    """The tasks of run_tasks() and the ones running"""

    def __init__(self, proxmox, start, end, describe):
        self.proxmox = proxmox
        self.start = start
        self.end = end
        self.describe = describe
        # The items running and their TaskWatch
        self.running = []
        self.interrupted = False

    def handle_interrupt(self, _signum, _frame):
        """The SIGINT handler: the pvecontrol group exits 130 at once, which would lose the tasks running, or a task
        started whose UPID didn't come back yet. Raised anywhere, an exception could land in a logging call, which
        swallows it: the first Ctrl-C is only recorded, checked between the polls"""
        if self.interrupted:
            sys.exit(130)
        self.interrupted = True

    def run(self, items, size, ready, display):
        pending = list(items)
        progress = time.monotonic() + PROGRESS_INTERVAL
        while pending or self.running:
            self._start_ready(pending, size, ready, display)
            if not self.running:
                continue
            time.sleep(POLL_INTERVAL)
            # A poll may wait for a node that answers slowly: a Ctrl-C doesn't wait for the polls of the others
            self._check_interrupted()
            for _, watch in self.running:
                watch.poll()
                self._check_interrupted()
            for item, watch in [(item, watch) for item, watch in self.running if watch.done]:
                self.running.remove((item, watch))
                self._refresh()
                self.end(item, watch.task)
            if size > 1 and self.running and time.monotonic() >= progress:
                logging.info("Running: %s", ", ".join(self.describe(item) for item, _ in self.running))
                progress = time.monotonic() + PROGRESS_INTERVAL
        self._check_interrupted()

    def _refresh(self):
        """The node of the next task may have gone offline meanwhile, the storages filled: read the cluster again"""
        try:
            self.proxmox.refresh()
        except NODE_ERRORS as e:
            # The checks of the next tasks use the cluster read last, Proxmox refuses what they miss
            logging.warning("Can't read the cluster again, its state read last is used: %s", e)

    def _start_ready(self, pending, size, ready, display):
        """Start the pending items that may start, until size of them run"""
        waiting = []
        for item in list(pending):
            if len(self.running) >= size:
                return
            # Nothing running: the item can't wait for anything, it starts whatever ready says
            if self.running and not ready(item, [running_item for running_item, _ in self.running], waiting):
                waiting.append(item)
                continue
            self._check_interrupted()
            pending.remove(item)
            # A Ctrl-C meanwhile waits for the UPID: the task may be started already
            upid = self.start(item)
            if upid:
                logging.debug("Task UPID: %s", upid)
                self.running.append((item, TaskWatch(self.proxmox, upid, display)))
            self._check_interrupted()

    def _check_interrupted(self):
        """Exit 130 after a Ctrl-C, listing the tasks still running in Proxmox"""
        if not self.interrupted:
            return
        if any(watch.dots for _, watch in self.running):
            # The line of dots of the wait
            print("")
        upids = [upid for upid in (watch.running_upid() for _, watch in self.running) if upid]
        if upids:
            logging.error(
                "Interrupted, these tasks still run in Proxmox (follow them with task get UPID --follow): %s",
                ", ".join(upids),
            )
        sys.exit(130)
