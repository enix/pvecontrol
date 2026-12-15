import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from proxmoxer.tools import Tasks

from pvecontrol.utils import NODE_ERRORS, exitstatus_ok, node_unreachable

COLUMNS = [
    "upid",
    "exitstatus",
    "node",
    "type",
    "starttime",
    "endtime",
    "runningstatus",
]


class TaskRunningStatus(Enum):
    RUNNING = 0
    STOPPED = 1
    VANISHED = 2
    UNKNOWN = 3

    def __str__(self):
        return self.name.lower()


@dataclass(eq=False)
class PVETaskData:
    upid: str = field(default="")
    node: str = field(default="")
    starttime: int = field(default=0)
    type: str = field(default="")
    user: str = field(default="")
    runningstatus: Optional[TaskRunningStatus] = TaskRunningStatus.VANISHED
    endtime: int = field(default=0)
    exitstatus: str = field(default="UNK")


class PVETask(PVETaskData):
    """Proxmox VE Task"""

    _api = None

    def __init__(self, api, upid, summary=None, node_online=True):
        """summary: the cluster/tasks entry of this task, used instead of fetching the status from its node"""
        task = Tasks.decode_upid(upid)
        super().__init__(
            upid=upid,
            node=task["node"],
            starttime=task["starttime"],
            type=task["type"],
            user=task["user"],
        )

        self._api = api
        self._log_available = True

        if summary is None:
            self.refresh()
        elif "endtime" in summary:
            # In cluster/tasks, "status" holds the exit status of a finished task
            self.runningstatus = TaskRunningStatus.STOPPED
            self.endtime = summary["endtime"]
            self.exitstatus = summary.get("status", "")
        elif node_online:
            self.runningstatus = TaskRunningStatus.RUNNING
        else:
            # It was running when its node stopped answering
            self.runningstatus = TaskRunningStatus.UNKNOWN

    def log(self, limit=0, start=0):
        if not self._log_available:
            return []
        try:
            return self._api.nodes(self.node).tasks(self.upid).log.get(limit=limit, start=start)
        except NODE_ERRORS as e:
            if not node_unreachable(e):
                raise
            # The status of the task stays as last read, only stop asking its node for the log
            logging.warning("Can't read the log of task %s, node %s can't be reached", self.upid, self.node)
            self._log_available = False
            return []

    def running(self):
        return self.runningstatus == TaskRunningStatus.RUNNING

    def vanished(self):
        return self.runningstatus == TaskRunningStatus.VANISHED

    def unknown(self):
        return self.runningstatus == TaskRunningStatus.UNKNOWN

    def failed(self):
        """Tell whether the task is known to have ended in error.

        A running task has no result yet, and neither has a vanished or unknown one: none of them is a failure.
        """
        return not self.running() and not self.vanished() and not self.unknown() and not exitstatus_ok(self.exitstatus)

    def refresh(self, raise_errors=False):
        """Read the status of the task from its node. An error makes it unknown (node unreachable) or vanished, unless
        raise_errors: it is then raised, the status left as it was, for the caller to try again"""
        try:
            status = self._api.nodes(self.node).tasks(self.upid).status.get()
        # Some task information can be vanished over time (tasks status files removed from the node filesystem)
        # In this case API return an error and we consider this tasks vanished and don't get more informations
        except NODE_ERRORS as e:
            if raise_errors:
                raise
            # The node can't be reached, the task may still be running there
            if node_unreachable(e):
                self.runningstatus = TaskRunningStatus.UNKNOWN
            else:
                self.runningstatus = TaskRunningStatus.VANISHED
        else:
            self.runningstatus = TaskRunningStatus[status.get("status", "stopped").upper()]
            self.endtime = status.get("endtime", 0)
            self.exitstatus = status.get("exitstatus", "")

    def decode_log(self, limit=0, start=0):
        log = self.log(limit, start)
        return Tasks.decode_log(log)
