"""A fake batch.TaskWatch, for the tests of the commands that run their tasks through batch.run_tasks()"""

import contextlib
import io
import os
import signal
from unittest.mock import patch

from pvecontrol.batch import TaskWatch
from pvecontrol.models.task import PVETask

UPID = "UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmigrate:100:root@pam:"


def task_upid(item):
    """The UPID of the task of a test item, the item as its id"""
    return f"UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmigrate:{item}:root@pam:"


def interrupt(*_args, **_kwargs):
    """Ctrl-C, as the terminal sends it"""
    os.kill(os.getpid(), signal.SIGINT)


class FakeWatches:
    """Stands for batch.TaskWatch: the n-th task started is done after polls[n] polls (1 by default). Its task is
    results() when results is callable, results[n] when it is a list (None for an HA migration never started), else a
    finished task with the exit status exitstatus[n] ("OK" by default). events records ("start", n) and ("end", n) in
    order, displays the display of each watch"""

    def __init__(self, polls=None, exitstatus=None, results=None):
        self.polls = polls or {}
        self.exitstatus = exitstatus or {}
        self.results = results
        self.events = []
        self.displays = []

    def __call__(self, _proxmox, upid, display=None):
        index = len(self.displays)
        self.displays.append(display)
        self.events.append(("start", index))
        return _FakeWatch(self, index, upid)

    def max_running(self):
        running = top = 0
        for event, _ in self.events:
            running += 1 if event == "start" else -1
            top = max(top, running)
        return top

    def result(self, index):
        if callable(self.results):
            return self.results()
        if self.results is not None:
            return self.results[index]
        return PVETask(None, UPID, summary={"endtime": 1, "status": self.exitstatus.get(index, "OK")})


class _FakeWatch:
    def __init__(self, watches, index, upid):
        self.watches, self.index, self.upid = watches, index, upid
        self.left = watches.polls.get(index, 1)
        self.task = None
        self.done = False
        self.dots = False

    def poll(self):
        self.left -= 1
        if self.left <= 0 and not self.done:
            self.done = True
            self.task = self.watches.result(self.index)
            self.watches.events.append(("end", self.index))
        return self.done

    def running_upid(self):
        return None if self.done else self.upid


@contextlib.contextmanager
def batched(watches, sleep=None):
    """Run the batches with the fake watches, without waiting between the polls: sleep is called instead"""
    with patch("pvecontrol.batch.TaskWatch", watches), patch("pvecontrol.batch.time.sleep", side_effect=sleep):
        yield


def poll_watch(proxmox, upid, display, polls):
    """Poll a real TaskWatch of the task upid until it is done, at most polls times. Return the watch, the number of
    polls it took (None when it never ended) and what it printed"""
    watch = TaskWatch(proxmox, upid, display)
    count = None
    with contextlib.redirect_stdout(io.StringIO()) as output:
        for poll in range(1, polls + 1):
            if watch.poll():
                count = poll
                break
    return watch, count, output.getvalue()
