import fnmatch
import logging
import re
import sys
from dataclasses import dataclass

import click
import proxmoxer.core
from humanize import naturalsize

from pvecontrol.models.storage import PVEStorage, StorageShared, COLUMNS
from pvecontrol.models.vm import VmStatus, vm_selected, COLUMNS as VM_COLUMNS
from pvecontrol.models.volume import PVEVolume
from pvecontrol.models.cluster import PVECluster
from pvecontrol.batch import run_tasks, stop_requested
from pvecontrol.cli import ResourceGroup, batch_option, check_batch_follow, filter_option, target_option
from pvecontrol.utils import confirm


@click.group(
    cls=ResourceGroup,
    name="storage",
    columns=COLUMNS,
    default_sort="storage",
    list_callback=PVEStorage.get_flattened_grouped_list,
)
def root():
    pass


@dataclass
class DiskMove:
    """A disk of a VM on the source storage, and the storage the plan moves it to"""

    vm: object
    disk: object
    size: int
    target: object = None
    # The format of the source volume, and the one Proxmox writes on the target, empty when unknown
    source_format: str = ""
    target_format: str = ""

    def __str__(self):
        return f"{self.vm.vmid}/{self.disk.key}"

    def describe(self):
        """The source and the target of the move, with the format and the size of the disk on each"""
        size = naturalsize(self.size, binary=True)
        return (
            f"from {self.disk.storage} ({self.source_format or 'unknown format'}, {size}) "
            f"to {self.target.storage} ({self.target_format or 'unknown format'}, {size})"
        )


@root.command()
@click.argument("storage", required=True)
@target_option(
    "STORAGE",
    "Target storage, a name or a glob pattern (can be set multiple times, by default every other storage of the same "
    "kind, local or shared)",
)
@click.option(
    "--node",
    "nodes",
    multiple=True,
    metavar="NODE",
    help="Only evacuate the disks of the VMs of NODE (can be set multiple times), mandatory for a local storage",
)
@click.option("--include-unused", is_flag=True, help="Move the unused disks (unusedN) of the VMs too")
@click.option(
    "--include-cloudinit",
    is_flag=True,
    help="Move the cloud-init drives of the VMs too, which Proxmox generates from the VM config",
)
@click.option(
    "--ignore-kind",
    is_flag=True,
    help="Allow target storages of the other kind than the source one: local to shared, or shared to local",
)
@click.option(
    "--keep-source",
    is_flag=True,
    help="Keep the source volume of each disk moved, as an unused disk of its VM, instead of deleting it",
)
@filter_option(
    VM_COLUMNS,
    "--filter",
    "filters",
    help_text="Only move the disks of the VMs whose column matches the regex, as vm list --filter (can be set "
    "multiple times)",
)
@filter_option(
    VM_COLUMNS,
    "--exclude",
    "excludes",
    help_text="Leave the disks of the VMs whose column matches the regex on the storage (can be set multiple times)",
)
@click.option(
    "--format",
    "disk_format",
    type=click.Choice(["raw", "qcow2", "vmdk"]),
    help="Format of the moved disks: only the target storages that store it are used. By default, a disk keeps its "
    "format when its target stores it, else it takes the default format of the target",
)
@click.option("--dry-run", is_flag=True, help="Dry run, do not move the disks for real")
@click.option("--force", is_flag=True, help="Do not ask for confirmation before moving the disks")
@click.option(
    "--thin-ignore-reserve",
    is_flag=True,
    help="Don't keep the diskminimum reserve of the configuration free on the thin provisioned target storages",
)
@batch_option("disk moves", ". Never 2 disks of the same VM, Proxmox locks it during a move")
@click.option("-f", "--follow", is_flag=True, help="Follow the log of each disk move, with --batch 1")
@click.pass_context
# Each option is an argument, they are most of the locals
# pylint: disable-next=too-many-locals
def evacuate(
    ctx,
    storage,
    target,
    nodes,
    include_unused,
    include_cloudinit,
    ignore_kind,
    keep_source,
    filters,
    excludes,
    disk_format,
    dry_run,
    force,
    thin_ignore_reserve,
    batch,
    follow,
):
    """Evacuate a storage by moving the disks of its VMs, live, to one or multiple target storages"""
    check_batch_follow(batch, follow)
    proxmox = PVECluster.create_from_config(ctx.obj["args"].cluster)
    sources, shared = _source_storages(proxmox, storage, nodes)
    left = {reason: [] for reason in _LEFT_REASONS}
    allowed = _privilege_check(proxmox)
    moves = _select_disks(
        proxmox,
        storage,
        sources,
        shared,
        nodes,
        (include_unused, include_cloudinit),
        keep_source,
        (filters, excludes),
        allowed,
        left,
    )
    _check_vm_privilege(moves, allowed)
    # Without a kind to match, any storage holding VM disks is a target
    targets, formats = _find_targets(
        proxmox, storage, None if ignore_kind else shared, target, nodes, allowed, disk_format
    )
    reserves = _reserves(proxmox, targets, thin_ignore_reserve)
    plan = _place(moves, targets, reserves, shared, left)
    for move in plan:
        move.target_format = _target_disk_format(move, formats, disk_format)

    if not plan:
        if _log_disks_left(storage, left):
            _print_summary(storage, plan, ([], []), left, keep_source, dry_run)
            sys.exit(1)
        logging.info("No disk to move")
        return
    for move in plan:
        print(
            f"Moving disk {move.disk.key} ({move.disk.volid}) of VM {move.vm.vmid} ({move.vm.name}) on {move.vm.node} "
            + move.describe()
        )
    if keep_source:
        print("The source volumes are kept as unused disks of their VM")
    else:
        print("The source volumes are deleted once copied")
    if not confirm(force):
        sys.exit(1)

    moved, failed = _move_plan(proxmox, plan, reserves, left, (keep_source, disk_format), (dry_run, batch, follow))
    # Without --keep-source, a moved disk has no volume left on the source storage
    if moved and not keep_source:
        _check_sources_freed(proxmox, sources, moved, left)
    if failed:
        logging.error("Move failed for disk(s): %s", _disk_ids(failed))
    incomplete = _log_disks_left(storage, left)
    _print_summary(storage, plan, (moved, failed), left, keep_source, dry_run)
    if incomplete or failed:
        sys.exit(1)


def _source_storages(proxmox, name, nodes):
    """The entries of the source storage whose images are read: 1 per node for a local storage, 1 for a shared one"""
    entries = [s for s in proxmox.storages if s.storage == name]
    if not entries:
        logging.error("Storage %s does not exist", name)
        sys.exit(1)
    shared = entries[0].shared == StorageShared.SHARED
    for node in nodes:
        if not proxmox.find_node(node):
            logging.error("Node %s does not exist", node)
            sys.exit(1)
    if shared:
        # Every node reads the same content, through any online one where it is available: a failed NFS mount
        # leaves it unavailable on its node only
        online = [s for s in entries if proxmox.is_node_online(s.node) and s.status == "available"]
        if not online:
            logging.error("Storage %s is available on no online node", name)
            sys.exit(1)
        return online[:1], shared
    if not nodes:
        logging.error("Storage %s is a local storage, select the node(s) to evacuate it on with --node", name)
        sys.exit(1)
    sources = []
    for node in sorted(set(nodes)):
        entry = next((s for s in entries if s.node == node), None)
        if entry is None:
            logging.error("Storage %s is not on node %s", name, node)
            sys.exit(1)
        if not proxmox.is_node_online(node):
            logging.error("Node %s is not online", node)
            sys.exit(1)
        sources.append(entry)
    return sources, shared


def _volume_name(volid):
    """The name of a volume without its storage and its base image: a linked clone volume is listed as
    local:9000/base-9000-disk-0.qcow2/100/vm-100-disk-0.qcow2 on a directory storage, local-lvm:vm-100-disk-0 on LVM"""
    return volid.split(":", 1)[-1].rsplit("/", 1)[-1]


def _volid_format(volid):
    """The format of a volume from the extension of its name, empty when it has none: a block storage (LVM, ZFS,
    Ceph) names its raw volumes without extension"""
    extension = _volume_name(volid).rsplit(".", 1)
    return extension[1] if len(extension) == 2 and extension[1] in ("raw", "qcow2", "vmdk") else ""


def _images(proxmox, source, fatal=True):
    """The VM disks of a storage, read through one of its nodes. None when it can't be read and fatal is False"""
    try:
        content = proxmox.api.nodes(source.node).storage(source.storage).content.get(content="images")
    except proxmoxer.core.ResourceException as e:
        logging.log(
            logging.ERROR,
            "Can't list the disks of storage %s on node %s: %s",
            source.storage,
            source.node,
            e,
        )
        if fatal:
            sys.exit(1)
        return None
    return [PVEVolume.from_api(volume) for volume in content]


def _check_sources_freed(proxmox, sources, moved, left):
    """Read the source storage again and add to left the moved disks whose source volume is still there.

    Proxmox ends a move with TASK OK when it can't delete the source volume, a qcow2 base image a linked clone still
    uses for instance: the disk is moved but the storage is not emptied.
    """
    for source in sources:
        # A local storage holds the disks of the VMs of its node only
        checked = [m for m in moved if source.shared == StorageShared.SHARED or m.vm.node == source.node]
        volumes = None
        if proxmox.is_node_online(source.node):
            volumes = _images(proxmox, source, fatal=False)
        else:
            logging.error("Node %s is not online, can't check what is left on storage %s", source.node, source.storage)
        if volumes is None:
            # The source volumes may be there: the storage is not known to be evacuated
            left["unverified"] += checked
            continue
        names = {_volume_name(volume.volid) for volume in volumes}
        for move in checked:
            if _volume_name(move.disk.volid) in names:
                logging.error(
                    "Volume %s of disk %s of VM %s is still on storage %s after its move, "
                    "it may be a base image a linked clone uses",
                    move.disk.volid,
                    move.disk.key,
                    move.vm.vmid,
                    source.storage,
                )
                left["source_kept"].append(move)


# Each option of evacuate is an argument, they are most of the locals
# pylint: disable-next=too-many-locals
def _select_disks(proxmox, name, sources, shared, nodes, kinds, keep_source, vm_filters, allowed, left):
    """The disks to move, in VM order. kinds tells whether the unused disks and the cloud-init drives are moved,
    vm_filters holds the --filter and --exclude of the VMs. The ones evacuate leaves are added to left by reason, the
    volumes no VM config references are only reported: Proxmox can move the disks of a VM only.

    The disks come from the current configs of the VMs, read for every VM the storage may hold disks of, as move_disk
    sees them: without the pending changes of a running VM. The storage content is no inventory: Proxmox silently
    drops from it the volumes of the VMs the user lacks VM.Config.Disk on, unless it holds Datastore.Allocate on the
    storage.
    """
    moves = []
    for source in sources:
        volumes = {_volume_name(volume.volid): volume for volume in _images(proxmox, source)}
        # A local storage holds the disks of the VMs of its node, a shared one of the VMs of every node
        scope = (set(nodes) or None) if shared else {source.node}
        listed = {}
        for volname, volume in volumes.items():
            if volume.vmid is not None:
                listed.setdefault(int(volume.vmid), []).append(volname)
        referenced = set()
        for vm in sorted(proxmox.vms, key=lambda vm: vm.vmid):
            if scope is not None and vm.node not in scope:
                continue
            mine = listed.get(vm.vmid, [])
            # An excluded VM is left on purpose: it doesn't make the evacuation fail
            if not vm_selected(vm, *vm_filters):
                if mine:
                    logging.debug("VM %s (%s) is excluded by --filter / --exclude, skipping", vm.vmid, vm.name)
                referenced.update(mine)
                continue
            if not proxmox.is_node_online(vm.node):
                # Its config can't be read, nor its disks moved: only the storage content tells it has some
                referenced.update(mine)
                if mine:
                    logging.warning(
                        "VM %s (%s) is on node %s, which is not online, skipping", vm.vmid, vm.name, vm.node
                    )
                    left["offline"].append(f"{vm.vmid} ({len(mine)} volume(s))")
                elif not (
                    allowed(f"/vms/{vm.vmid}", "VM.Config.Disk") or allowed(f"/storage/{name}", "Datastore.Allocate")
                ):
                    # The content hides its volumes: it may have some
                    logging.warning(
                        "VM %s (%s) is on node %s, which is not online, and its volumes on storage %s can't be listed "
                        "without VM.Config.Disk, skipping",
                        vm.vmid,
                        vm.name,
                        vm.node,
                        name,
                    )
                    left["offline"].append(f"{vm.vmid} (volumes unknown)")
                continue
            vm.read_config(current=True)
            disks = sorted((disk for disk in vm.disks if disk.storage == name), key=_disk_order)
            referenced.update(_volume_name(disk.volid) for disk in disks)
            moves += _select_vm_disks(vm, disks, volumes, kinds, keep_source, left)
        _log_unreferenced(source, volumes, referenced, nodes, proxmox)
    # The templates go last: the linked clones of a template moved before it free its base image, which Proxmox can't
    # delete while a clone uses it
    moves.sort(key=lambda move: _template(move.vm))
    return moves


# The kinds of disks, in the order their disks are moved. Proxmox names a moved volume with the first free index of
# the VM on the target: moved by kind then by index, scsi0 gets vm-ID-disk-0, scsi1 vm-ID-disk-1...
DISK_KINDS = ("ide", "sata", "scsi", "virtio", "efidisk", "tpmstate", "unused")
DISK_KEY_PARTS = re.compile(r"([a-z]*)(\d*)")


def _disk_order(disk):
    """The sort key of a disk of a VM: its kind, then its numeric index (scsi2 before scsi10). A kind missing from
    DISK_KINDS goes last, with a warning, rather than stopping the evacuation"""
    match = DISK_KEY_PARTS.fullmatch(disk.key)
    kind, index = match.groups() if match else (disk.key, "")
    rank = DISK_KINDS.index(kind) if kind in DISK_KINDS else len(DISK_KINDS)
    if rank == len(DISK_KINDS):
        logging.warning(
            "Disk %s (%s) is of a kind pvecontrol doesn't order, it is moved after the others", disk.key, disk.volid
        )
    return rank, kind, int(index or 0)


def _select_vm_disks(vm, disks, volumes, kinds, keep_source, left):
    include_unused, include_cloudinit = kinds
    moves = []
    for disk in disks:
        volume = volumes.get(_volume_name(disk.volid))
        # The full size of the disk, from its config: a storage lists the space a sparse or thin volume uses, which
        # grows up to that size on the target. The listing is only read for a disk without size, an unused one
        move = DiskMove(
            vm,
            disk,
            disk.size or (volume.size if volume else 0),
            source_format=volume.format if volume and volume.format else _volid_format(disk.volid),
        )
        if disk.unused and not include_unused:
            logging.info("Disk %s of VM %s (%s) is unused, use --include-unused to move it", disk.key, vm.vmid, vm.name)
        # Proxmox generates it from the VM config, it holds nothing to keep: left without failing the evacuation
        elif disk.cloudinit and not include_cloudinit:
            logging.info(
                "Disk %s of VM %s (%s) is a cloud-init drive, use --include-cloudinit to move it",
                disk.key,
                vm.vmid,
                vm.name,
            )
        # PVE refuses to move a disk of a locked VM (backup, snapshot...)
        elif vm.lock:
            logging.warning("VM %s (%s) is locked (%s), skipping disk %s", vm.vmid, vm.name, vm.lock, disk.key)
            left["locked"].append(move)
        # PVE refuses to move the TPM state of a running VM: "cannot move TPM state while VM is running"
        elif disk.key == "tpmstate0" and vm.status == VmStatus.RUNNING:
            logging.warning("VM %s (%s) is running, stop it to move its TPM state (tpmstate0)", vm.vmid, vm.name)
            left["tpm_running"].append(move)
        # PVE refuses to delete the source of a disk a snapshot uses
        elif vm.has_snapshots and not keep_source:
            logging.warning("VM %s (%s) has snapshots, use --keep-source to move disk %s", vm.vmid, vm.name, disk.key)
            left["snapshots"].append(move)
        else:
            moves.append(move)
    return moves


def _log_unreferenced(source, volumes, referenced, nodes, proxmox):
    """Warn about the volumes of the source storage that no disk of a VM config references"""
    for volname, volume in volumes.items():
        if volname in referenced:
            continue
        vm = proxmox.get_vm(int(volume.vmid)) if volume.vmid is not None else None
        if vm is None:
            logging.warning("Volume %s belongs to no VM, it can't be moved", volume.volid)
        elif source.shared != StorageShared.SHARED and vm.node != source.node:
            logging.warning(
                "Volume %s on node %s belongs to VM %s, which is on node %s: it can't be moved",
                volume.volid,
                source.node,
                vm.vmid,
                vm.node,
            )
        elif nodes and vm.node not in nodes:
            # The disks of the VMs out of --node are out of scope
            continue
        elif key := _unknown_disk_key(vm, source.storage, volname):
            # A kind of disk PVEVm.disks doesn't know, a new one of Proxmox for instance
            logging.warning(
                "Volume %s is disk %s of VM %s, of a kind pvecontrol doesn't know: it can't be moved",
                volume.volid,
                key,
                vm.vmid,
            )
        else:
            # A volume of a snapshot or of a suspended VM state, or one the VM config lost
            logging.warning(
                "Volume %s is not a disk of the current config of VM %s, it can't be moved", volume.volid, vm.vmid
            )
    logging.debug("Volumes of storage %s read on node %s: %s", source.storage, source.node, list(volumes))


def _unknown_disk_key(vm, storage, volname):
    """The key of the current config of a VM that references the volume when it is no disk key pvecontrol knows, else
    None"""
    return next((key for key, volid in vm.unknown_disks({storage}) if _volume_name(volid) == volname), None)


def _matching(storages, name, patterns):
    """The storages matching one of the target patterns, the source storage name excluded"""
    selected = []
    for pattern in set(patterns):
        matching = [s for s in storages if fnmatch.fnmatchcase(s.storage, pattern)]
        if fnmatch.fnmatchcase(name, pattern):
            logging.warning("Target storage %s is the source storage, skipping", name)
        elif not matching:
            logging.warning("No storage match the pattern %s, skipping", pattern)
        selected += matching
    return selected


def _privilege_check(proxmox):
    """A function telling whether the user or token holds a privilege on a path. It allows everything when the
    privileges can't be read: Proxmox then refuses what is not allowed"""
    try:
        permissions = proxmox.permissions
    except proxmoxer.core.ResourceException as e:
        logging.warning("Can't read the privileges of the user, they are not checked: %s", e)
        return lambda _path, _privilege: True
    logging.debug("Privileges of the user: %s", permissions)
    return proxmox.has_privilege


def _check_vm_privilege(moves, allowed):
    """Exit when the user lacks VM.Config.Disk on a VM to move a disk of: Proxmox refuses the move"""
    denied = sorted({move.vm.vmid for move in moves if not allowed(f"/vms/{move.vm.vmid}", "VM.Config.Disk")})
    if denied:
        logging.error(
            "The VM.Config.Disk privilege is needed to move the disks of VM(s) %s, exclude them with --exclude",
            ", ".join(str(vmid) for vmid in denied),
        )
        sys.exit(1)


def _find_targets(proxmox, name, shared, patterns, nodes, allowed, disk_format=None):
    """The storages that can hold the disks: of the kind given by shared (local or shared, any if None), available
    on an online node, one of nodes when given, holding VM disks, where allowed tells the user can allocate, and
    storing disk_format when given. The formats of the candidates are returned along, by node then by storage name"""
    # A disk only goes to a storage of the node of its VM: the storages of the other nodes are not even considered
    candidates = [
        s
        for s in proxmox.storages
        if s.storage != name and proxmox.is_node_online(s.node) and (not nodes or s.node in nodes)
    ]
    if patterns:
        candidates = _matching(candidates, name, patterns)
    # Read without --format too: they tell the format of the moved disks
    formats = _target_formats(proxmox, candidates, disk_format is not None)
    targets = []
    explicit = bool(patterns)
    for storage in {(s.node, s.storage): s for s in candidates}.values():
        reason = _not_a_target(storage, shared)
        if reason is None and not allowed(f"/storage/{storage.storage}", "Datastore.AllocateSpace"):
            reason = "needs the Datastore.AllocateSpace privilege"
        if reason is None and disk_format:
            reason = _format_reason(formats, storage, disk_format)
        if reason is None:
            targets.append(storage)
        elif explicit:
            logging.warning("Target storage %s on node %s %s, skipping", storage.storage, storage.node, reason)
        else:
            logging.debug("Storage %s on node %s %s, not a target", storage.storage, storage.node, reason)
    if not targets:
        # A storage with nothing to move needs no target: the disks that can't be placed are reported later
        logging.warning("No target storage available")
    logging.debug("Target storages: %s", sorted({s.storage for s in targets}))
    return targets, formats


def _target_formats(proxmox, storages, needed):
    """The formats of the VM disk images each storage stores, by node then by storage name, None for a node they can't
    be read on: Proxmox moves a disk to a format its target doesn't store in the default format of the target. Not
    needed, they are only displayed: a failure is no warning"""
    formats = {}
    for node in sorted({storage.node for storage in storages}):
        try:
            formats[node] = proxmox.storage_formats(node)
        except proxmoxer.core.ResourceException as e:
            logging.log(
                logging.WARNING if needed else logging.DEBUG,
                "Can't read the disk formats of the storages of node %s: %s",
                node,
                e,
            )
            formats[node] = None
    logging.debug("Disk formats of the target storages: %s", formats)
    return formats


def _format_reason(formats, storage, disk_format):
    """Why a storage can't receive disks in disk_format, None if it can"""
    node_formats = formats.get(storage.node)
    if node_formats is None:
        return "has unknown disk formats"
    if storage.storage not in node_formats:
        return "is not listed on its node, its disk formats are unknown"
    if disk_format not in node_formats[storage.storage].supported:
        return f"does not store {disk_format} disks"
    return None


def _target_disk_format(move, formats, disk_format):
    """The format Proxmox writes the disk in on its target: the asked one, else the one of the source, when the target
    stores it, else the default one of the target. Empty when the formats of the target are unknown"""
    target = (formats.get(move.target.node) or {}).get(move.target.storage)
    wanted = disk_format or move.source_format
    if target is None:
        return disk_format or ""
    if wanted in target.supported or not target.default:
        return wanted
    return target.default


def _not_a_target(storage, shared):
    """Why a storage can't receive the disks of the source storage, None if it can"""
    if shared is not None and (storage.shared == StorageShared.SHARED) != shared:
        return f"is {storage.shared}, the source storage is {'shared' if shared else 'local'}"
    if not storage.has_content("images"):
        return "does not hold VM disks (images)"
    if storage.status != "available":
        return f"is {storage.status or 'not available'}"
    if not storage.maxdisk:
        return "has an unknown size"
    return None


def _target_key(storage):
    # A shared storage has one free space, whatever the node that reports it
    return storage.storage if storage.shared == StorageShared.SHARED else (storage.node, storage.storage)


def _reserves(proxmox, targets, thin_ignore_reserve):
    """The space to keep free on each target storage, by storage name: diskminimum, or nothing on a thin provisioned
    storage with thin_ignore_reserve"""
    diskminimum = proxmox.config["storage"]["diskminimum"]
    reserves = {storage.storage: diskminimum for storage in targets}
    if not thin_ignore_reserve or not targets:
        return reserves
    try:
        configs = proxmox.storage_configs
    except proxmoxer.core.ResourceException as e:
        logging.warning("Can't read the storage configuration, the reserve is kept on every target: %s", e)
        return reserves
    for storage in targets:
        config = configs.get(storage.storage)
        if config is None:
            # Not knowing its preallocation, a file storage can't be told thin provisioned
            if reserves[storage.storage]:
                logging.warning("Storage %s is not in the storage configuration, its reserve is kept", storage.storage)
            continue
        if storage.thin_provisioned(config):
            if reserves[storage.storage]:
                logging.info("Storage %s is thin provisioned, its reserve is ignored", storage.storage)
            reserves[storage.storage] = 0
    return reserves


def _place(moves, targets, reserves, shared, left):
    """Greedy placement, disk after disk, on the target storage of the node of the VM with the most room left, keeping
    its reserve free on each target: the moves to do. The disks that fit nowhere are added to left"""
    room = {}
    for storage in targets:
        room.setdefault(_target_key(storage), storage.free - reserves[storage.storage])
    plan = []
    for move in moves:
        if not move.size:
            logging.warning("The size of disk %s of VM %s is unknown, skipping", move.disk.key, move.vm.vmid)
            left["unplaced"].append(move)
            continue
        fitting = [s for s in targets if s.node == move.vm.node and room[_target_key(s)] >= move.size]
        if not fitting:
            logging.warning(
                "No target storage with %s free on node %s for disk %s of VM %s (%s), skipping",
                naturalsize(move.size, binary=True),
                move.vm.node,
                move.disk.key,
                move.vm.vmid,
                move.vm.name,
            )
            left["unplaced"].append(move)
            continue
        # Sorted first: the same room on 2 storages gives the same plan on every run
        move.target = max(sorted(fitting, key=lambda s: s.storage), key=lambda s: room[_target_key(s)])
        room[_target_key(move.target)] -= move.size
        logging.debug(
            "Disk %s goes to %s, %i bytes left there", move, move.target.storage, room[_target_key(move.target)]
        )
        if shared and move.target.shared != StorageShared.SHARED and move.vm.ha_state != "-":
            # From a shared storage to a local one with --ignore-kind: Proxmox can't migrate a VM with a local disk
            # live, nor recover it on another node
            logging.warning(
                "VM %s (%s) is managed by HA, its disk %s on local storage %s keeps it on node %s",
                move.vm.vmid,
                move.vm.name,
                move.disk.key,
                move.target.storage,
                move.vm.node,
            )
        plan.append(move)
    return plan


def _target_has_room(proxmox, move, reserves, running=(), warn=True):
    """Tell whether the target of a move still has room for its disk, from the storage usage read last.

    The plan is made once, the moves can take hours: the earlier moves, other storages on the same file system or
    other workloads use the space meanwhile. The usage read during a move may not hold the space it will take yet:
    the moves running to the same target count for their whole size. A thick storage may hold it already, which this
    counts twice: _DiskMover.ready() makes a move wait for them instead of leaving it out.
    """
    storage = next(
        (s for s in proxmox.storages if (s.node, s.storage) == (move.target.node, move.target.storage)), None
    )
    if storage is None or storage.status != "available":
        if not warn:
            return False
        logging.warning(
            "Target storage %s is not available anymore on node %s, skipping disk %s of VM %s",
            move.target.storage,
            move.target.node,
            move.disk.key,
            move.vm.vmid,
        )
        return False
    busy = sum(other.size for other in running if _target_key(other.target) == _target_key(move.target))
    if storage.free - busy - reserves[storage.storage] < move.size:
        if not warn:
            return False
        logging.warning(
            "Target storage %s has %s free now, not enough for disk %s of VM %s (%s) and its reserve, skipping",
            storage.storage,
            naturalsize(storage.free - busy, binary=True),
            move.disk.key,
            move.vm.vmid,
            naturalsize(move.size, binary=True),
        )
        return False
    return True


def _start_move(move, keep_source, disk_format, left):
    """Read the config of the VM again and start the move of the disk, return its UPID, None when it is left.

    A backup job may have locked the VM since the plan was made, and the config key may now name another volume, or
    the disk may have grown: the move is checked against the volume and the size of the plan, and refused by Proxmox
    if the config changes meanwhile.
    """
    vm = move.vm
    config = vm.read_config(current=True)
    if vm.lock:
        logging.warning("VM %s (%s) is now locked (%s), skipping disk %s", vm.vmid, vm.name, vm.lock, move.disk.key)
        left["locked"].append(move)
        return None
    disk = next((disk for disk in vm.disks if disk.key == move.disk.key), None)
    volid = disk.volid if disk else None
    if volid != move.disk.volid:
        logging.warning(
            "Disk %s of VM %s (%s) is %s now, not %s anymore, skipping",
            move.disk.key,
            vm.vmid,
            vm.name,
            volid or "gone",
            move.disk.volid,
        )
        left["changed"].append(move)
        return None
    # The target was checked for the size of the plan
    if disk.size > move.size:
        logging.warning(
            "Disk %s of VM %s (%s) grew to %s since the plan, skipping",
            move.disk.key,
            vm.vmid,
            vm.name,
            naturalsize(disk.size, binary=True),
        )
        left["changed"].append(move)
        return None
    # A Ctrl-C during the checks: no task started, run_tasks() exits
    if stop_requested():
        return None
    return vm.move_disk(
        move.disk.key,
        move.target.storage,
        delete=not keep_source,
        digest=config.get("digest"),
        disk_format=disk_format,
    )


def _move_plan(proxmox, plan, reserves, left, move_options, run_options):
    """Move the disks of the plan, batch at once, waiting for each move, return the moved ones and the failed ones: one
    failure doesn't stop the others. Never 2 disks of the same VM at once, the templates once every other disk moved.
    move_options holds keep_source and disk_format, run_options dry_run, batch and follow"""
    dry_run, batch, follow = run_options
    mover = _DiskMover(proxmox, reserves, left, move_options, dry_run)
    if not dry_run:
        # The confirmation may have waited long: a node may have gone offline, another workload filled a target
        proxmox.refresh()
    # The templates go once every other disk moved: the linked clones moved before them free their base image
    for moves in (
        [move for move in plan if not _template(move.vm)],
        [move for move in plan if _template(move.vm)],
    ):
        run_tasks(
            proxmox,
            moves,
            batch,
            mover.start,
            mover.end,
            follow=follow,
            ready=mover.ready,
            describe=lambda move: f"disk {move} ({move.disk.storage} -> {move.target.storage})",
        )
    return mover.moved, mover.failed


class _DiskMover:
    """The checks and the start of each move, and its result, for run_tasks()"""

    def __init__(self, proxmox, reserves, left, move_options, dry_run):
        self.proxmox = proxmox
        self.reserves = reserves
        self.left = left
        self.keep_source, self.disk_format = move_options
        self.dry_run = dry_run
        self.moved = []
        self.failed = []
        self.running = []

    def start(self, move):
        """Check the move and start it, return its UPID, None when it is left"""
        vm = move.vm
        # The cluster status is read again after each move. Every API call proxied to a node that is not online
        # fails or hangs until the timeout
        if not self.dry_run and not self.proxmox.is_node_online(vm.node):
            logging.error("Node %s is not online anymore, skipping disk %s of VM %s", vm.node, move.disk.key, vm.vmid)
            self.left["offline"].append(str(move))
            return None
        if not self.dry_run and not _target_has_room(self.proxmox, move, self.reserves, self.running):
            self.left["unplaced"].append(move)
            return None
        print(f"Move disk {move.disk.key} of VM {vm.vmid} ({vm.name}) {move.describe()}")
        if self.dry_run:
            print("Dry run, skipping move")
            return None
        try:
            upid = _start_move(move, self.keep_source, self.disk_format, self.left)
        except proxmoxer.core.ResourceException as e:
            logging.error("Error moving disk %s of VM %s (%s): %s", move.disk.key, vm.vmid, vm.name, e)
            self.failed.append(move)
            # The node may have gone offline (HTTP 595): its status is read again before its next disk
            self.proxmox.refresh()
            return None
        if upid:
            self.running.append(move)
        return upid

    def end(self, move, task):
        """Record the result of a move"""
        self.running.remove(move)
        vm = move.vm
        if task is None:
            self.failed.append(move)
        elif task.unknown():
            # Its node can't be reached anymore: the disks of the other nodes go on
            logging.error(
                "The result of the move of disk %s of VM %s is unknown, node %s can't be reached",
                move.disk.key,
                vm.vmid,
                vm.node,
            )
            self.failed.append(move)
        elif task.vanished():
            # Its status is gone from the node: the VM may still be locked, the move may have failed
            logging.error(
                "The result of the move of disk %s of VM %s is unknown, task %s vanished",
                move.disk.key,
                vm.vmid,
                task.upid,
            )
            self.failed.append(move)
        elif task.failed():
            self.failed.append(move)
        else:
            self.moved.append(move)

    def ready(self, move, running, waiting):
        """Proxmox locks a VM during the move of one of its disks, and a disk moved before the ones waiting before it
        would take their name on the target. A move that doesn't fit while moves to its target run waits for them:
        their volumes may be in the usage read already, the check counts them twice"""
        if any(other.vm.vmid == move.vm.vmid for other in [*running, *waiting]):
            return False
        if not any(_target_key(other.target) == _target_key(move.target) for other in running):
            return True
        return _target_has_room(self.proxmox, move, self.reserves, running, warn=False)


def _template(vm):
    # Its config tells, cluster/resources lags a few seconds behind a new template
    return bool(int(vm.config.get("template", 0)))


def _disk_ids(moves):
    return ", ".join(str(move) for move in moves)


_LEFT_REASONS = {
    "unplaced": "no target storage for disk(s)",
    "source_kept": "source volume(s) of moved disk(s) still there",
    "unverified": "source volume(s) of moved disk(s) not checked",
    "locked": "disk(s) of locked VM(s)",
    "changed": "disk(s) changed in their VM config since the plan",
    "snapshots": "disk(s) of VM(s) with snapshots, which need --keep-source",
    "tpm_running": "TPM state(s) of running VM(s), which need the VM stopped",
    "offline": "disk(s) of VM(s) on a node not online",
}


def _print_summary(name, plan, results, left, keep_source, dry_run):
    """Print what was done at the end: the moved disks, the failed ones and the ones left on the storage by reason.
    results holds the moved and the failed moves. The errors were logged along the way, this sums them up"""
    moved, failed = results
    print(f"Summary of the evacuation of storage {name}:")
    if dry_run:
        print(f"  Dry run, nothing moved: {_count(plan)} planned")
        done = plan
    else:
        print(f"  Moved: {_count(moved)}")
        done = moved
    for move in done:
        print(f"    {move} {move.describe()}")
    if not dry_run and done:
        if keep_source:
            print("    The source volumes are kept as unused disks of their VM")
        else:
            print("    The source volumes are deleted")
    if failed:
        print(f"  Failed: {_count(failed)}")
        for move in failed:
            print(f"    {move} {move.describe()}")
    # The VMs of an offline node are counted, not their disks: no total
    if any(left.values()):
        print("  Left on the storage:")
        for reason, moves in left.items():
            if moves:
                print(f"    {_LEFT_REASONS[reason]}: {_disk_ids(moves)}")


def _count(moves):
    """The number of disks of moves and their size"""
    return f"{len(moves)} disk(s), {naturalsize(sum(move.size for move in moves), binary=True)}"


def _log_disks_left(name, left):
    """Log the disks that evacuate leaves on the storage, by reason, return True if there are any"""
    for reason, moves in left.items():
        if moves:
            logging.error("Storage %s not fully evacuated, %s: %s", name, _LEFT_REASONS[reason], _disk_ids(moves))
    return any(left.values())
