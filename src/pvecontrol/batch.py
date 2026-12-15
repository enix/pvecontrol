"""Run the tasks of a plan, up to a number of them at once, waiting for each one: Proxmox VE has no queue, the tasks
started at once all run in parallel. Shared by node evacuate, vm migrate and storage evacuate"""

import contextlib
import logging
import signal
import sys
import time

from proxmoxer.tools import Tasks

from pvecontrol.models.task import TaskRunningStatus
from pvecontrol.utils import (
    HA_MIGRATION_SETTLE_TIMEOUT,
    HA_MIGRATION_START_TIMEOUT,
    NODE_ERRORS,
    exitstatus_ok,
    find_ha_migration_upid,
    ha_migrating,
    print_task,
    print_taskstatus,
)

POLL_INTERVAL = 2
PROGRESS_INTERVAL = 30


class TaskWatch:
    """Wait for the end of a task without blocking: poll() reads its state once. As print_task() does, a hamigrate
    request is followed by the qmigrate task the HA manager runs, then by the end of the migrate state of the VM"""

    def __init__(self, proxmox, upid):
        self.upid = upid
        # The task that tells the result once done: the qmigrate task of an HA migration, None when it never started
        self.task = None
        self.done = False
        # The task waited for now: the qmigrate task of an HA migration once the HA manager started it
        self.current = upid
        self._proxmox = proxmox
        self._sid = None
        # The end of the HA step waited for, None while a task runs
        self._deadline = None
        self._step = self._poll_task

    def poll(self):
        """Read the state of the task once, return True once it is done. An API error is retried on the next poll"""
        try:
            self._step()
        except NODE_ERRORS as e:
            logging.warning("Can't read the state of task %s, trying again: %s", self.current, e)
            if self._deadline is not None and time.monotonic() >= self._deadline:
                self._expired()
        return self.done

    def _poll_task(self):
        if self.task is None or self.task.upid != self.current:
            self.task = self._proxmox.get_task(self.current)
            if self.task is None:
                logging.error("Task %s not found", self.current)
                self.done = True
                return
        elif not self._proxmox.is_node_online(self.task.node):
            # Every call proxied to a node that is not online fails or hangs until the timeout
            self.task.runningstatus = TaskRunningStatus.UNKNOWN
        else:
            self.task.refresh()
        if self.task.running():
            return
        print_taskstatus(self.task)
        if self.task.unknown():
            logging.error("Lost track of task %s, node %s can't be reached anymore", self.task.upid, self.task.node)
            self.done = True
        elif self.task.type == "hamigrate" and exitstatus_ok(self.task.exitstatus):
            self._deadline = time.monotonic() + HA_MIGRATION_START_TIMEOUT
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

    def _poll_ha_settled(self):
        # The HA manager records the end of a migration on its next round only, and ignores new requests until then
        if not ha_migrating(self._proxmox, self._sid):
            self.done = True
        elif time.monotonic() >= self._deadline:
            self._expired()

    def _expired(self):
        """The HA step waited for didn't come in time"""
        if self._step == self._poll_ha_start:
            logging.error("The HA manager didn't start the migration requested by %s", self.upid)
            self.task = None
        else:
            logging.warning("The HA manager still reports %s as migrating", self._sid)
        self.done = True


def run_tasks(proxmox, items, size, start, end, *, follow=False, ready=None, describe=str):
    """Start the task of each item, in order, with at most size of them running at once, and wait for each one.

    start(item) runs the checks of the item and starts its task: it returns the UPID, None when the item is left out
    (it reports why). end(item, task) gets the task that tells the result, None when an HA migration never started.
    ready(item, running) tells whether item may start while the running items run: an item not ready waits, the next
    ones go first. The cluster is read again once a task ends, before the next ones start. With size 1, the task is
    printed as print_task() does, following its log with follow.

    Ctrl-C stops starting tasks and exits 130, listing the tasks left running in Proxmox: at once while waiting for
    them, right after the start of a task while one starts, so that its UPID is known. A second Ctrl-C exits at once.
    """
    runner = _Runner(proxmox, start, end, describe)
    previous = signal.signal(signal.SIGINT, runner.interruption.handle)
    try:
        if size == 1:
            runner.one_by_one(items, follow)
        else:
            runner.window(items, size, ready or (lambda _item, _running: True))
    except _Interrupted:
        runner.interrupted()
    finally:
        signal.signal(signal.SIGINT, previous)


class _Interrupted(Exception):
    """A first Ctrl-C, raised where the tasks running are known"""


class _Interruption:
    """The SIGINT handler of run_tasks(). The pvecontrol group exits 130 at once on SIGINT, which would lose the tasks
    running, or a task started whose UPID didn't come back yet"""

    def __init__(self):
        self.requested = False
        self._waiting = False

    def handle(self, _signum, _frame):
        if self.requested:
            sys.exit(130)
        self.requested = True
        if self._waiting:
            raise _Interrupted

    @contextlib.contextmanager
    def waiting(self):
        """While waiting for the tasks, a Ctrl-C stops at once. Elsewhere, it stops at the next check()"""
        self.check()
        self._waiting = True
        try:
            yield
        finally:
            self._waiting = False

    def check(self):
        if self.requested:
            raise _Interrupted


class _Runner:
    """The tasks of run_tasks() and the ones running"""

    def __init__(self, proxmox, start, end, describe):
        self.proxmox = proxmox
        self.start = start
        self.end = end
        self.describe = describe
        self.interruption = _Interruption()
        # The items running and their TaskWatch, the UPID of the task waited for by print_task() one by one
        self.running = []
        self.upid = None

    def one_by_one(self, items, follow):
        for item in items:
            self.interruption.check()
            self.upid = self._start(item)
            if not self.upid:
                continue
            self.proxmox.refresh()
            with self.interruption.waiting():
                # A task lost, or a migration the HA manager didn't start, fails this item only: the next ones go on
                task = print_task(self.proxmox, self.upid, follow, wait=True, exit_if_lost=False)
            self.upid = None
            # The node of the next task may have gone offline during this one: read its status again before calling it
            self.proxmox.refresh()
            self.end(item, task)
        self.interruption.check()

    def window(self, items, size, ready):
        pending = list(items)
        progress = time.monotonic() + PROGRESS_INTERVAL
        while pending or self.running:
            self._start_ready(pending, size, ready)
            if not self.running:
                continue
            with self.interruption.waiting():
                time.sleep(POLL_INTERVAL)
                for _, watch in self.running:
                    watch.poll()
            for item, watch in [(item, watch) for item, watch in self.running if watch.done]:
                self.running.remove((item, watch))
                # The node of the next task may have gone offline meanwhile, the storages filled
                self.proxmox.refresh()
                self.end(item, watch.task)
            if self.running and time.monotonic() >= progress:
                logging.info("Running: %s", ", ".join(self.describe(item) for item, _ in self.running))
                progress = time.monotonic() + PROGRESS_INTERVAL
        self.interruption.check()

    def _start_ready(self, pending, size, ready):
        """Start the pending items that may start, until size of them run"""
        for item in list(pending):
            if len(self.running) >= size:
                return
            # Nothing running: the item can't wait for anything, it starts whatever ready says
            if self.running and not ready(item, [running_item for running_item, _ in self.running]):
                continue
            self.interruption.check()
            pending.remove(item)
            upid = self._start(item)
            if upid:
                self.running.append((item, TaskWatch(self.proxmox, upid)))

    def _start(self, item):
        # A Ctrl-C meanwhile waits for the UPID: the task may be started already
        upid = self.start(item)
        if upid:
            logging.debug("Task UPID: %s", upid)
        return upid

    def interrupted(self):
        """Exit 130, listing the tasks still running in Proxmox"""
        upids = [self._running_upid(watch.current) for _, watch in self.running if not watch.done]
        if self.upid:
            # The dots of print_task() waiting for the task end no line
            print("")
            upids.append(self._running_upid(self.upid))
        if upids:
            logging.error(
                "Interrupted, these tasks still run in Proxmox (follow them with task get UPID --follow): %s",
                ", ".join(upids),
            )
        sys.exit(130)

    def _running_upid(self, upid):
        """The qmigrate task the HA manager started for a hamigrate request, the request itself until it started"""
        if Tasks.decode_upid(upid)["type"] != "hamigrate":
            return upid
        try:
            return find_ha_migration_upid(self.proxmox, upid) or upid
        except NODE_ERRORS:
            return upid
