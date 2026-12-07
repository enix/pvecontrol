import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from pvecontrol.models import api_kwargs
from pvecontrol.utils import as_row, format_row, match_filters

COLUMNS = ["vmid", "name", "status", "ha_state", "lock", "node", "cpus", "maxmem", "maxdisk", "tags"]


class VmStatus(Enum):
    STOPPED = 0
    RUNNING = 1
    PAUSED = 2
    SUSPENDED = 3
    POSTMIGRATE = 4
    PRELAUNCH = 5
    UNKNOWN = 6

    def __str__(self):
        return self.name.lower()


@dataclass(eq=False)
class PVEVmData:
    node: str = field(default="")
    status: Optional[VmStatus] = None
    vmid: int = field(default=0)
    name: str = field(default="")
    lock: str = field(default="")
    pool: str = field(default="")
    maxcpu: int = field(default=0)
    maxdisk: int = field(default=0)
    maxmem: int = field(default=0)
    uptime: int = field(default=0)
    tags: str = field(default="")
    template: int = field(default=0)
    # State of the HA resource of the VM, absent from cluster/resources for a VM not managed by HA
    hastate: str = field(default="")


class PVEVm(PVEVmData):
    """Proxmox VE Qemu VM"""

    _api = None
    _config = None

    def __init__(self, api, **kwargs):
        super().__init__(**kwargs)
        if isinstance(self.status, str):
            self.status = VmStatus[self.status.upper()]
        self._api = api
        self.tags = set(filter(None, self.tags.split(";")))
        self.cpus = self.maxcpu

    @classmethod
    def from_api(cls, api, payload):
        return cls(api, **api_kwargs(PVEVmData, payload))

    @property
    def ha_state(self):
        """State of the VM in the HA manager (started, migrate, freeze...), "-" when HA doesn't manage it"""
        return self.hastate or "-"

    @property
    def config(self):
        if not self._config:
            self._config = self._api.nodes(self.node).qemu(self.vmid).config.get()

        return self._config

    def __str__(self):
        str_keys = [
            "vmid",
            "status",
            "name",
            "lock",
            "cpus",
            "maxdisk",
            "maxmem",
            "uptime",
            "tags",
            "template",
        ]
        output = []
        for k in str_keys:
            output.append(f"{k}: {getattr(self, k)}")
        return ", ".join(output)

    def start(self):
        return self._api.nodes(self.node).qemu(self.vmid).status.start.post()

    def shutdown(self, timeout=None):
        options = {}
        if timeout is not None:
            options["timeout"] = timeout
        return self._api.nodes(self.node).qemu(self.vmid).status.shutdown.post(**options)

    def stop(self, overrule_shutdown=False):
        options = {}
        if overrule_shutdown:
            options["overrule-shutdown"] = 1
        return self._api.nodes(self.node).qemu(self.vmid).status.stop.post(**options)

    def migrate(self, target, online=False, dry_run=False):
        """Migrate the VM to the target node, return the UPID of the migration task.

        The migration precheck runs even in dry run, which then stops before starting the migration and returns None.
        """
        options = {}
        options["node"] = self.node
        options["target"] = target
        check = self._api.nodes(self.node).qemu(self.vmid).migrate.get(**options)
        logging.debug("Migration check: %s", check)
        options["online"] = int(online)
        if len(check["local_disks"]) > 0:
            options["with-local-disks"] = int(True)

        if dry_run:
            return None
        upid = self._api.nodes(self.node).qemu(self.vmid).migrate.post(**options)
        return upid

    def current_lock(self):
        """Read the lock of the VM from its node now, "" when it is not locked.

        cluster/resources is read once at the start of a command: a backup job may have locked the VM since.
        """
        self.lock = self._api.nodes(self.node).qemu(self.vmid).status.current.get().get("lock", "")
        return self.lock

    def unlock(self):
        """Remove the lock set on the VM, equivalent to `qm unlock`"""
        # skiplock is mandatory to update the config of a locked VM, and the API restricts it to root@pam
        # with a hardcoded check on the authenticated user (still true as of PVE 9.2)
        return self._api.nodes(self.node).qemu(self.vmid).config.put(delete="lock", skiplock=1)

    @staticmethod
    def create(proxmox, vmid, target, **options):
        if "force" in options:
            options["force"] = 1 if options["force"] else 0
        return proxmox.api.nodes(target).qemu().post(vmid=vmid, **options)

    def get_backup_jobs(self, proxmox):
        vm_backup_jobs = []
        for backup_job in proxmox.backup_jobs:
            if backup_job.is_selection_matching(self):
                vm_backup_jobs.append(backup_job)
        return vm_backup_jobs

    def get_backups(self, proxmox):
        return [backup for backup in proxmox.backups if backup.vmid == self.vmid]

    def get_last_backup(self, proxmox):
        backups = sorted(self.get_backups(proxmox), key=lambda x: x.ctime)
        return backups[-1] if len(backups) > 0 else None


def vm_selected(vm, filters, excludes):
    """Tell whether a VM matches every filter and no exclude, on the values vm list displays"""
    row = format_row(as_row(vm, COLUMNS))
    return match_filters(row, filters) and not any(match_filters(row, [exclude]) for exclude in excludes)
