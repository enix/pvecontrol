import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from pvecontrol.models import api_kwargs
from pvecontrol.utils import as_row, format_row, match_filters

COLUMNS = ["vmid", "name", "status", "ha_state", "lock", "node", "cpus", "maxmem", "maxdisk", "tags"]

# The config keys of the volumes of a VM: disks, EFI vars, TPM state and the unused disks
# A new kind of disk goes in actions.storage.DISK_KINDS too, the order storage evacuate moves them in
DISK_KEY = re.compile(r"(ide|sata|scsi|virtio)\d+|efidisk0|tpmstate0|unused\d+")
# A cloud-init drive Proxmox generates, as PVE::QemuServer::drive_is_cdrom() tells it from an ISO image
# The name of the cloud-init drive Proxmox generates, a file on a directory storage
# The name of a disk volume, without its storage nor its base image: vm-100-disk-0, base-9000-disk-0.qcow2...
DISK_VOLUME_NAME = re.compile(r"(vm|base)-\d+-[\w.-]+")
# The keys of the config that never hold a disk: free text, or a volume that is no disk
NOT_DISK_KEYS = {"description", "args", "tags", "name", "meta", "hookscript", "cicustom", "vmstate"}
# An option of a disk: key=value, without space (size=32G, ssd=1...)
DISK_OPTION = re.compile(r"[\w-]+=\S*")
CLOUDINIT_VOLUME = re.compile(r"vm-\d+-cloudinit(\.\w+)?")


def is_cloudinit_volume(volid):
    """Tell whether a volume is a cloud-init drive, from its name without its storage nor its directory: a storage
    may be named like one"""
    return bool(CLOUDINIT_VOLUME.fullmatch(volid.split(":", 1)[-1].rsplit("/", 1)[-1]))


SIZE_UNITS = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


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


def parse_size(size):
    """Bytes of a size in a drive of a VM config ("32G", "512M", or bytes alone), 0 when it can't be read"""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)", size or "")
    if not match:
        return 0
    return int(float(match.group(1)) * SIZE_UNITS.get(match.group(2), 1))


@dataclass(frozen=True)
class VmDisk:
    """A volume the current config of a VM references"""

    key: str
    volid: str
    size: int

    @property
    def storage(self):
        return self.volid.split(":", 1)[0]

    @property
    def unused(self):
        return self.key.startswith("unused")

    @property
    def cloudinit(self):
        """A cloud-init drive, which Proxmox generates from the VM config"""
        return is_cloudinit_volume(self.volid)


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

    @property
    def has_snapshots(self):
        """The current config of a VM with snapshots names its parent snapshot"""
        return "parent" in self.config

    @property
    def storages(self):
        """The names of the storages the volumes of the VM config are on, sorted: disks, unused disks, cloud-init
        drive, CD-ROM images and the state of a hibernated VM. The VM can only run on a node where they are all
        available"""
        names = set()
        for key, value in self.config.items():
            if not (DISK_KEY.fullmatch(key) or key == "vmstate"):
                continue
            volid = str(value).split(",", 1)[0]
            # "none" (an empty drive), "cdrom" (the host drive) and /dev paths are not volumes of a storage
            if ":" in volid:
                names.add(volid.split(":", 1)[0])
        return sorted(names)

    def unknown_disks(self, storage_names):
        """The (key, volid) pairs of the current config that look like disks under a key DISK_KEY doesn't match, a
        kind of disk newer than pvecontrol: a disk volume (vm-ID-... or base-ID-...) on one of storage_names, followed
        by key=value options only. The free text keys (description...) and the state of a suspended VM (vmstate) are
        no disk"""
        disks = []
        for key, value in self.config.items():
            if DISK_KEY.fullmatch(key) or key in NOT_DISK_KEYS:
                continue
            volid, *options = str(value).split(",")
            storage, _, name = volid.partition(":")
            if (
                storage in storage_names
                and DISK_VOLUME_NAME.fullmatch(name.rsplit("/", 1)[-1])
                and all(DISK_OPTION.fullmatch(option) for option in options)
            ):
                disks.append((key, volid))
        return disks

    @property
    def disks(self):
        """The volumes of the current config of the VM, unused disks included, CD-ROMs and passed through devices
        excluded. A cloud-init drive is a CD-ROM held on a storage, it is kept."""
        disks = []
        for key, value in self.config.items():
            if not DISK_KEY.fullmatch(key):
                continue
            volid, *options = str(value).split(",")
            # "none" (an empty drive), "cdrom" (the host drive) and /dev paths are not volumes of a storage
            if ":" not in volid:
                continue
            if "media=cdrom" in options and not is_cloudinit_volume(volid):
                continue
            size = next((option.split("=", 1)[1] for option in options if option.startswith("size=")), None)
            disks.append(VmDisk(key, volid, parse_size(size)))
        return disks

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

    def migrate(self, target, online=False, dry_run=False, cancelled=None):
        """Migrate the VM to the target node, return the UPID of the migration task.

        The migration precheck runs even in dry run, which then stops before starting the migration and returns None.
        So does a migration that cancelled(), called once the precheck answered, tells to stop.
        """
        options = {}
        options["node"] = self.node
        options["target"] = target
        check = self._api.nodes(self.node).qemu(self.vmid).migrate.get(**options)
        logging.debug("Migration check: %s", check)
        options["online"] = int(online)
        if len(check["local_disks"]) > 0:
            options["with-local-disks"] = int(True)

        if dry_run or (cancelled and cancelled()):
            return None
        upid = self._api.nodes(self.node).qemu(self.vmid).migrate.post(**options)
        return upid

    def read_config(self, current=False):
        """Read the config of the VM from its node now, and its lock with it.

        The config is cached on first use: it may have changed since, a disk moved or a lock set by a backup job.
        Proxmox gives the config with its pending changes applied, or the current one, the one a running VM uses, with
        current.
        """
        options = {"current": 1} if current else {}
        self._config = self._api.nodes(self.node).qemu(self.vmid).config.get(**options)
        self.lock = self._config.get("lock", "")
        return self._config

    def move_disk(self, disk, storage, delete=True, digest=None, disk_format=None):
        """Move a disk of the VM to another storage, live when the VM runs, return the UPID of the move task.

        With delete, the source volume is removed once copied, else Proxmox keeps it as an unused disk. With the digest
        of the config read, Proxmox refuses the move if the config changed since. Without disk_format, the disk keeps
        its format when the target storage stores it, else it takes the default format of the target.
        """
        options = {"disk": disk, "storage": storage, "delete": int(delete)}
        if digest:
            options["digest"] = digest
        if disk_format:
            options["format"] = disk_format
        return self._api.nodes(self.node).qemu(self.vmid).move_disk.post(**options)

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
