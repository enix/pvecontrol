import json
import logging

from types import SimpleNamespace
from unittest.mock import patch

import proxmoxer.core
import responses

from click.testing import CliRunner

from pvecontrol.actions.storage import _volid_format, evacuate
from pvecontrol.models.node import NodeStatus
from pvecontrol.models.task import PVETask, TaskRunningStatus
from pvecontrol.models.vm import PVEVm
from tests.fixtures.api import fake_node, fake_offline_vm, fake_storage_resource, fake_vm
from tests.testcase import PVEControlTestcase

GIB = 1024**3
MIB = 1024**2
UPID = "UPID:pve-devel-1:00001234:00005678:6AE38CD2:qmmove:100:root@pam:"

# VM 100 (pve-devel-1) has its disks on local-lvm, VM 101 (pve-devel-1) and VM 102 (pve-devel-2) on ceph
VM_CONFIGS = {
    100: {
        "name": "vm-100",
        "scsi0": "local-lvm:vm-100-disk-0,size=10G,ssd=1",
        "efidisk0": "local-lvm:vm-100-disk-1,efitype=4m,size=4M",
        "unused0": "local-lvm:vm-100-disk-2",
        "ide2": "local-lvm:vm-100-cloudinit,media=cdrom",
        "ide0": "local:iso/debian.iso,media=cdrom",
        # An ISO image, not the cloud-init drive Proxmox generates
        "ide3": "local-lvm:iso/cloudinit.iso,media=cdrom",
        "ide1": "none,media=cdrom",
    },
    101: {"name": "vm-101", "scsi0": "ceph:vm-101-disk-0,size=20G"},
    102: {"name": "vm-102", "virtio0": "ceph:vm-102-disk-0,size=30G"},
}


def volume(storage, name, vmid, size):
    return {"volid": f"{storage}:{name}", "vmid": vmid, "content": "images", "format": "raw", "size": size}


# Volumes of the local storages by node, of the shared ones on every node
LOCAL_VOLUMES = {
    "pve-devel-1": {
        "local-lvm": [
            volume("local-lvm", "vm-100-disk-0", 100, 10 * GIB),
            volume("local-lvm", "vm-100-disk-1", 100, 4 * MIB),
            volume("local-lvm", "vm-100-disk-2", 100, 5 * GIB),
            volume("local-lvm", "vm-100-cloudinit", 100, 4 * MIB),
            # VM 999 doesn't exist, VM 102 is on pve-devel-2
            volume("local-lvm", "vm-999-disk-0", 999, GIB),
            volume("local-lvm", "vm-102-disk-0", 102, GIB),
        ]
    },
}
SHARED_VOLUMES = {
    "ceph": [
        volume("ceph", "vm-101-disk-0", 101, 20 * GIB),
        volume("ceph", "vm-102-disk-0", 102, 30 * GIB),
        # Not in the config of VM 103: a snapshot state, for instance
        volume("ceph", "vm-103-state-snap1", 103, GIB),
    ]
}


# /storage: local-zfs is not sparse, nfs2 preallocates its volumes, the others are thin provisioned
STORAGE_CONFIGS = [
    {"storage": "local-lvm", "type": "lvmthin", "thinpool": "data", "vgname": "pve"},
    {"storage": "local-zfs", "type": "zfspool", "pool": "rpool/data"},
    {"storage": "local-dir", "type": "dir", "path": "/srv"},
    {"storage": "ceph", "type": "rbd", "pool": "vms"},
    {"storage": "nfs", "type": "nfs", "server": "10.0.0.1", "export": "/nfs"},
    {"storage": "nfs2", "type": "nfs", "server": "10.0.0.2", "export": "/nfs2", "preallocation": "full"},
]


# The formats of the VM disk images of each storage plugin, as nodes/{node}/storage?format=1 gives them
PLUGIN_FORMATS = {"nfs": ["raw", "qcow2", "vmdk"], "dir": ["raw", "qcow2", "vmdk", "subvol"]}


def storage_resource(name, node, shared, plugintype, maxdisk, disk, content="images,rootdir"):
    resource = fake_storage_resource(name, node["status"]["name"], shared=shared, plugin_type=plugintype)
    resource.update({"maxdisk": maxdisk, "disk": disk, "content": content})
    return resource


class StorageEvacuateTestcase(PVEControlTestcase):
    """3 online nodes. Local storages: local-lvm (lvmthin) everywhere, local-zfs on pve-devel-1 and pve-devel-2,
    local-dir on pve-devel-1 holds no VM disk. Shared storages: ceph, nfs (800 GiB of room) and nfs2 (450 GiB)"""

    local_zfs_disk = 50 * GIB

    def _build_fixtures(self):
        super()._build_fixtures()
        self.vms[1] = fake_vm(101, self.nodes[0], status="stopped")
        for vm in self.vms:
            vm["config"] = VM_CONFIGS.get(vm["vmid"])
        for node in self.nodes:
            self.storage_resources += [
                storage_resource("local-lvm", node, 0, "lvmthin", 100 * GIB, 10 * GIB),
                storage_resource("ceph", node, 1, "rbd", 1000 * GIB, 100 * GIB),
                storage_resource("nfs", node, 1, "nfs", 1000 * GIB, 100 * GIB),
                storage_resource("nfs2", node, 1, "nfs", 500 * GIB, 0),
            ]
        for node in self.nodes[:2]:
            self.storage_resources.append(
                storage_resource("local-zfs", node, 0, "zfspool", 100 * GIB, self.local_zfs_disk)
            )
        self.storage_resources.append(
            storage_resource("local-dir", self.nodes[0], 0, "dir", 100 * GIB, 0, "iso,backup")
        )
        # Copies, the moves remove their source volumes; a shared storage has one list for every node
        shared = {storage: list(SHARED_VOLUMES.get(storage, [])) for storage in ("ceph", "nfs", "nfs2")}
        for node in self.nodes:
            name = node["status"]["name"]
            contents = self.storages_contents[name]
            for storage in ("local-lvm", "local-zfs", "local-dir"):
                contents[storage] = list(LOCAL_VOLUMES.get(name, {}).get(storage, []))
            contents.update(shared)

    storage_configs = STORAGE_CONFIGS
    # The nodes whose storage formats can't be read
    formats_unavailable = ()
    # /access/permissions, None when it can't be read
    permissions = {"/": {"VM.Config.Disk": 1, "Datastore.AllocateSpace": 1}}
    # The (node, storage) pairs whose content can't be read
    unavailable = ()
    # The digest and the format passed to each move_disk call of the last run, by vmid
    digests = None
    formats = None

    def _register_api(self, rsps):
        """The routes evacuate reads: the content of the storages and the config of the VMs, on online nodes only,
        and the config of the storages"""
        if self.storage_configs is None:
            # A token without Datastore.Audit on the storages
            rsps.get("https://host:8006/api2/json/storage", status=403, json={"data": None})
        else:
            self.responses_get("/api2/json/storage", data=self.storage_configs)
        if self.permissions is None:
            rsps.get("https://host:8006/api2/json/access/permissions", status=500, json={"data": None})
        else:
            self.responses_get("/api2/json/access/permissions", data=self.permissions)
        online = {n["status"]["name"] for n in self.nodes if n["status"]["online"]}
        self._register_formats(rsps, online)
        for resource in self.storage_resources:
            if (resource["node"], resource["storage"]) in self.unavailable:
                # As Proxmox answers for a storage it can't activate on the node
                rsps.get(
                    f"https://host:8006/api2/json/nodes/{resource['node']}/storage/{resource['storage']}/content",
                    status=500,
                    json={"data": None},
                )
            elif resource["node"] in online:
                # Read on each call: the content changes as the disks are moved
                volumes = self.storages_contents[resource["node"]][resource["storage"]]
                rsps.add_callback(
                    responses.GET,
                    f"https://host:8006/api2/json/nodes/{resource['node']}/storage/{resource['storage']}/content",
                    callback=lambda _request, volumes=volumes: (200, {}, json.dumps({"data": volumes})),
                )
        for vm in self.vms:
            if vm["node"] in online:
                self.responses_get(f"/api2/json/nodes/{vm['node']}/qemu/{vm['vmid']}/config")

    def _register_formats(self, rsps, online):
        """nodes/{node}/storage?format=1 on the online nodes, failing on the ones in formats_unavailable"""
        for node in online:
            url = f"https://host:8006/api2/json/nodes/{node}/storage"
            if node in self.formats_unavailable:
                rsps.get(url, status=500, json={"data": None})
                continue
            storages = []
            for resource in self.storage_resources:
                if resource["node"] == node:
                    formats = PLUGIN_FORMATS.get(resource["plugintype"], ["raw"])
                    storages.append({"storage": resource["storage"], "format": [dict.fromkeys(formats, 1), "raw"]})
            rsps.get(url, json={"data": storages})

    def _fake_move_disk(self, errors=None, kept=()):
        """PVEVm.move_disk() raising the API error of each VM in errors, by vmid, else removing the source volume
        from the storage when asked to, except for the VMs in kept, as Proxmox does for a base image in use"""

        # pylint: disable-next=unused-argument
        def move_disk(vm, disk, _storage, delete=True, digest=None, disk_format=None):
            if vm.vmid in (errors or {}):
                raise proxmoxer.core.ResourceException(500, "Internal Server Error", errors[vm.vmid])
            volid = vm.config[disk].split(",")[0]
            if delete and vm.vmid not in kept:
                for contents in self.storages_contents.values():
                    for volumes in contents.values():
                        volumes[:] = [volume for volume in volumes if volume["volid"] != volid]
            return UPID

        return move_disk

    @staticmethod
    def _fake_read_config(locks=None, changes=None):
        """PVEVm.read_config(): the first read of a VM makes the plan, from its config route. The next ones, before
        each move, read the lock of each VM from locks and the changes of its config from changes, both by vmid"""
        planned = set()

        def read_config(vm, current=False):
            # The current config, the one move_disk sees, not the pending changes
            assert current
            if vm.vmid not in planned:
                planned.add(vm.vmid)
                vm.lock = vm.config.get("lock", vm.lock)
                return vm.config
            # pylint: disable-next=protected-access
            vm._config = {**vm.config, **(changes or {}).get(vm.vmid, {})}
            vm.lock = (locks or {}).get(vm.vmid, "")
            return vm.config

        return read_config

    # Each option of the run is an argument, they are most of the locals
    # pylint: disable-next=too-many-locals
    def _evacuate(
        self,
        args,
        confirmation="yes",
        task_exitstatus="OK",
        locks=None,
        move_errors=None,
        refresh=None,
        waited=None,
        kept=(),
        changes=None,
    ):
        """Run storage evacuate, return the result and the move_disk calls as (vmid, disk, storage, delete)"""
        task = PVETask(None, UPID, summary={"endtime": 1, "status": task_exitstatus})
        with (
            responses.RequestsMock() as rsps,
            patch("pvecontrol.actions.storage.PVECluster.create_from_config", return_value=self.cluster),
            patch.object(self.cluster, "refresh", side_effect=refresh),
            patch("pvecontrol.actions.storage.print_task", return_value=task, side_effect=waited) as print_task,
            patch.object(PVEVm, "read_config", autospec=True, side_effect=self._fake_read_config(locks, changes)),
            patch.object(
                PVEVm, "move_disk", autospec=True, side_effect=self._fake_move_disk(move_errors, kept)
            ) as move_disk,
            self.assertLogs(level="DEBUG") as logs,
        ):
            with patch("tests.fixtures.api.responses", rsps):
                self._register_api(rsps)
            rsps.assert_all_requests_are_fired = False
            result = CliRunner().invoke(
                evacuate, args, obj={"args": SimpleNamespace(cluster="test")}, input=f"{confirmation}\n"
            )
        self.logs = [record.getMessage() for record in logs.records]
        self.warnings = [record.getMessage() for record in logs.records if record.levelno >= logging.WARNING]
        # Every move is waited for: the next one may be a disk of the same VM. A lost node doesn't stop the others
        assert all(call.kwargs["wait"] for call in print_task.call_args_list)
        assert all(call.kwargs["exit_if_lost"] is False for call in print_task.call_args_list)
        calls = [(c.args[0].vmid, c.args[1], c.args[2], c.kwargs["delete"]) for c in move_disk.call_args_list]
        self.digests = {c.args[0].vmid: c.kwargs["digest"] for c in move_disk.call_args_list}
        self.formats = {c.args[0].vmid: c.kwargs["disk_format"] for c in move_disk.call_args_list}
        return result, calls

    def _logged(self, text):
        return any(text in message for message in self.logs)


class LocalStorageTestcase(StorageEvacuateTestcase):

    def test_unknown_storage(self):
        result, calls = self._evacuate(["nope"])
        assert result.exit_code == 1
        assert calls == []
        assert self._logged("Storage nope does not exist")

    def test_local_storage_needs_node(self):
        result, calls = self._evacuate(["local-lvm"])
        assert result.exit_code == 1
        assert calls == []
        assert self._logged("local-lvm is a local storage, select the node(s)")

    def test_storage_not_on_node(self):
        result, _ = self._evacuate(["local-zfs", "--node", "pve-devel-3"])
        assert result.exit_code == 1
        assert self._logged("Storage local-zfs is not on node pve-devel-3")

    def test_evacuation(self):
        result, calls = self._evacuate(["local-lvm", "--node", "pve-devel-1"])
        assert result.exit_code == 0, result.output
        # local-zfs is the only local storage of the node holding VM disks: not local-dir, not the shared ones
        assert sorted(calls) == [(100, "efidisk0", "local-zfs", True), (100, "scsi0", "local-zfs", True)]
        assert (
            "Moving disk scsi0 (local-lvm:vm-100-disk-0) of VM 100 (vm-100) on pve-devel-1 "
            "from local-lvm (raw, 10.0 GiB) to local-zfs (raw, 10.0 GiB)" in result.output
        )
        assert (
            "Move disk scsi0 of VM 100 (vm-100) from local-lvm (raw, 10.0 GiB) to local-zfs (raw, 10.0 GiB)"
            in result.output
        )
        assert "The source volumes are deleted once copied" in result.output
        assert self._logged("Disk unused0 of VM 100 (vm-100) is unused, use --include-unused")
        # Still a disk of the VM, not an orphan volume
        assert self._logged("Disk ide2 of VM 100 (vm-100) is a cloud-init drive, use --include-cloudinit to move it")
        assert not self._logged("vm-100-cloudinit is not a disk")
        assert self._logged("Volume local-lvm:vm-999-disk-0 belongs to no VM")
        assert self._logged("Volume local-lvm:vm-102-disk-0 on node pve-devel-1 belongs to VM 102, which is on node")

    def test_include_unused_keep_source(self):
        result, calls = self._evacuate(["local-lvm", "--node", "pve-devel-1", "--include-unused", "--keep-source"])
        assert result.exit_code == 0, result.output
        assert (100, "unused0", "local-zfs", False) in calls
        assert len(calls) == 3
        assert "The source volumes are kept as unused disks" in result.output

    def test_include_cloudinit(self):
        result, calls = self._evacuate(["local-lvm", "--node", "pve-devel-1", "--include-cloudinit"])
        assert result.exit_code == 0, result.output
        assert (100, "ide2", "local-zfs", True) in calls
        assert len(calls) == 3
        assert not self._logged("is a cloud-init drive")

    def test_nothing_to_move(self):
        # local-lvm of pve-devel-2 holds no disk: no target needed
        result, calls = self._evacuate(["local-lvm", "--node", "pve-devel-2", "-t", "nope"])
        assert result.exit_code == 0
        assert calls == []
        assert self._logged("No disk to move")

    def test_ignore_kind(self):
        # From local-lvm to the shared ceph, which has the most room
        result, calls = self._evacuate(
            ["local-lvm", "--node", "pve-devel-1", "--ignore-kind", "-t", "ceph", "-t", "local-dir"]
        )
        assert result.exit_code == 0, result.output
        assert {storage for _, _, storage, _ in calls} == {"ceph"}
        assert len(calls) == 2
        assert self._logged("Target storage local-dir on node pve-devel-1 does not hold VM disks")
        assert not self._logged("the source storage is local")

    def test_targets_of_other_nodes_ignored(self):
        # local-zfs of pve-devel-2 is out of --node: no warning about it, whatever its status
        next(s for s in self.cluster.storages if (s.node, s.storage) == ("pve-devel-2", "local-zfs")).status = "unknown"
        result, calls = self._evacuate(["local-lvm", "--node", "pve-devel-1", "-t", "local-zfs"])
        assert result.exit_code == 0, result.output
        assert len(calls) == 2
        assert not self._logged("Target storage local-zfs on node pve-devel-2")

    def test_explicit_target_of_other_kind(self):
        result, calls = self._evacuate(
            ["local-lvm", "--node", "pve-devel-1", "-t", "ceph", "-t", "local-dir", "-t", "local-lvm"]
        )
        assert result.exit_code == 1
        assert calls == []
        assert self._logged("Target storage ceph on node pve-devel-1 is shared, the source storage is local")
        assert self._logged("Target storage local-dir on node pve-devel-1 does not hold VM disks")
        assert self._logged("Target storage local-lvm is the source storage")
        assert self._logged("not fully evacuated, no target storage for disk(s): 100/scsi0, 100/efidisk0")


class FullTargetTestcase(StorageEvacuateTestcase):
    # Keeping diskminimum (10 GiB) free, local-zfs has room for the cloud-init drive (4 MiB) and scsi0 (10 GiB),
    # moved first, not for efidisk0 (4 MiB)
    local_zfs_disk = 100 * GIB - 10 * GIB - 10 * GIB - 6 * MIB

    def test_space_is_accounted(self):
        result, calls = self._evacuate(["local-lvm", "--node", "pve-devel-1", "--include-cloudinit"])
        assert result.exit_code == 1
        assert [call[:2] for call in calls] == [(100, "ide2"), (100, "scsi0")]
        assert self._logged("No target storage with 4.0 MiB free on node pve-devel-1 for disk efidisk0")
        assert self._logged("Storage local-lvm not fully evacuated, no target storage for disk(s): 100/efidisk0")

    def test_diskminimum(self):
        # No reserve leaves room for everything
        self.cluster.config["storage"]["diskminimum"] = 0
        result, calls = self._evacuate(["local-lvm", "--node", "pve-devel-1", "--include-cloudinit"])
        assert result.exit_code == 0
        assert len(calls) == 3


class FullThickTargetTestcase(FullTargetTestcase):

    def test_thin_ignore_reserve_on_thick(self):
        # local-zfs is not sparse: its reserve is kept
        result, calls = self._evacuate(
            ["local-lvm", "--node", "pve-devel-1", "--include-cloudinit", "--thin-ignore-reserve"]
        )
        assert result.exit_code == 1
        assert len(calls) == 2

    def test_thin_ignore_reserve_on_sparse(self):
        self.storage_configs = [
            {**config, "sparse": 1} if config["type"] == "zfspool" else config for config in STORAGE_CONFIGS
        ]
        result, calls = self._evacuate(
            ["local-lvm", "--node", "pve-devel-1", "--include-cloudinit", "--thin-ignore-reserve"]
        )
        assert result.exit_code == 0, result.output
        assert len(calls) == 3
        assert self._logged("Storage local-zfs is thin provisioned, its reserve is ignored")


class SharedStorageTestcase(StorageEvacuateTestcase):

    def test_evacuation(self):
        result, calls = self._evacuate(["ceph"])
        assert result.exit_code == 0, result.output
        # nfs has the most room; s3, of unknown size, and the local storages are no targets
        assert calls == [(101, "scsi0", "nfs", True), (102, "virtio0", "nfs", True)]
        assert self._logged("Volume ceph:vm-103-state-snap1 is not a disk of the current config of VM 103")

    def test_ignore_kind_to_local(self):
        self.cluster.get_vm(102).hastate = "started"
        result, calls = self._evacuate(["ceph", "--ignore-kind", "-t", "local-*"])
        assert result.exit_code == 0, result.output
        # local-lvm (90 GiB free) has more room than local-zfs (50 GiB free) on both nodes
        assert calls == [(101, "scsi0", "local-lvm", True), (102, "virtio0", "local-lvm", True)]
        assert self._logged("VM 102 (vm-102) is managed by HA, its disk virtio0 on local storage local-lvm keeps it")
        assert not self._logged("VM 101 (vm-101) is managed by HA")

    def test_other_kind_without_ignore_kind(self):
        result, calls = self._evacuate(["ceph", "-t", "local-*"])
        assert result.exit_code == 1
        assert calls == []
        assert self._logged("Target storage local-lvm on node pve-devel-1 is local, the source storage is shared")

    def test_templates_last(self):
        # Template 101 is moved after VM 102: its linked clones, moved first, would free its base image
        # pylint: disable-next=protected-access
        self.cluster.get_vm(101)._config = {**VM_CONFIGS[101], "template": 1}
        result, calls = self._evacuate(["ceph"])
        assert result.exit_code == 0, result.output
        assert [vmid for vmid, *_ in calls] == [102, 101]

    def test_source_kept(self):
        # Proxmox ends the move with TASK OK but keeps the source of VM 101: a base image a linked clone uses
        result, calls = self._evacuate(["ceph"], kept={101})
        assert result.exit_code == 1
        assert len(calls) == 2
        assert self._logged("Volume ceph:vm-101-disk-0 of disk scsi0 of VM 101 is still on storage ceph after its move")
        assert self._logged("not fully evacuated, source volume(s) of moved disk(s) still there: 101/scsi0")
        assert not self._logged("vm-102-disk-0 of disk")

    def test_source_kept_on_purpose(self):
        # With --keep-source, the source volumes stay as unused disks: nothing to check
        result, _ = self._evacuate(["ceph", "--keep-source"])
        assert result.exit_code == 0
        assert not self._logged("still on storage")

    def test_targets(self):
        result, calls = self._evacuate(["ceph", "-t", "nfs2", "-t", "nope"])
        assert result.exit_code == 0
        assert {storage for _, _, storage, _ in calls} == {"nfs2"}
        assert self._logged("No storage match the pattern nope")

    def test_positional_target_refused(self):
        with patch("pvecontrol.actions.storage.PVECluster.create_from_config") as create:
            result = CliRunner().invoke(evacuate, ["ceph", "nfs2"], obj={"args": SimpleNamespace(cluster="test")})
        assert result.exit_code == 2
        assert "Got unexpected extra argument (nfs2)" in result.output
        create.assert_not_called()

    def test_target_pattern(self):
        # nfs (900 GiB free) keeps 20 GiB of room, nfs2 (500 GiB free) none: the 20 GiB disk of VM 101 fills nfs,
        # the shared room is accounted once whatever the node of the VM, the 30 GiB disk of VM 102 fits nowhere
        self.cluster.config["storage"]["diskminimum"] = 880 * GIB
        result, calls = self._evacuate(["ceph", "-t", "nfs*"])
        assert result.exit_code == 1
        assert calls == [(101, "scsi0", "nfs", True)]
        assert self._logged("not fully evacuated, no target storage for disk(s): 102/virtio0")

    def test_thin_ignore_reserve(self):
        # nfs is thin provisioned: without its reserve, it has room for both disks; nfs2 preallocates its volumes
        self.cluster.config["storage"]["diskminimum"] = 880 * GIB
        result, calls = self._evacuate(["ceph", "-t", "nfs*", "--thin-ignore-reserve"])
        assert result.exit_code == 0, result.output
        assert calls == [(101, "scsi0", "nfs", True), (102, "virtio0", "nfs", True)]
        assert self._logged("Storage nfs is thin provisioned, its reserve is ignored")
        assert not self._logged("Storage nfs2 is thin provisioned")

    def test_thin_ignore_reserve_without_storage_config(self):
        self.storage_configs = None
        self.cluster.config["storage"]["diskminimum"] = 880 * GIB
        result, calls = self._evacuate(["ceph", "-t", "nfs*", "--thin-ignore-reserve"])
        assert result.exit_code == 1
        assert calls == [(101, "scsi0", "nfs", True)]
        assert self._logged("Can't read the storage configuration, the reserve is kept on every target")

    def test_node_option(self):
        result, calls = self._evacuate(["ceph", "--node", "pve-devel-1"])
        assert result.exit_code == 0
        assert calls == [(101, "scsi0", "nfs", True)]
        # VM 103 is on pve-devel-2, out of scope
        assert not self._logged("config of VM 103")

    def test_filter_exclude(self):
        result, calls = self._evacuate(["ceph", "--exclude", "vmid", "^101$"])
        assert result.exit_code == 0
        assert [vmid for vmid, *_ in calls] == [102]
        assert self._logged("VM 101 (vm-101) is excluded by --filter / --exclude")
        result, calls = self._evacuate(["ceph", "--filter", "status", "stopped"])
        assert [vmid for vmid, *_ in calls] == [101]

    def test_locked(self):
        self.cluster.get_vm(101).lock = "backup"
        result, calls = self._evacuate(["ceph"], locks={102: "snapshot"})
        assert result.exit_code == 1
        assert calls == []
        assert self._logged("VM 101 (vm-101) is locked (backup), skipping disk scsi0")
        assert self._logged("VM 102 (vm-102) is now locked (snapshot), skipping disk virtio0")
        assert self._logged("not fully evacuated, disk(s) of locked VM(s): 101/scsi0, 102/virtio0")

    def test_snapshots(self):
        # pylint: disable-next=protected-access
        self.cluster.get_vm(101)._config = {**VM_CONFIGS[101], "parent": "snap1"}
        result, calls = self._evacuate(["ceph"])
        assert result.exit_code == 1
        assert [vmid for vmid, *_ in calls] == [102]
        assert self._logged("not fully evacuated, disk(s) of VM(s) with snapshots, which need --keep-source: 101/scsi0")
        result, calls = self._evacuate(["ceph", "--keep-source"])
        assert result.exit_code == 0
        assert (101, "scsi0", "nfs", False) in calls

    def test_move_refused(self):
        result, calls = self._evacuate(["ceph"], move_errors={101: "you can't move a disk"})
        assert result.exit_code == 1
        # The next disk is moved anyway
        assert [vmid for vmid, *_ in calls] == [101, 102]
        assert self._logged("Error moving disk scsi0 of VM 101 (vm-101)")
        assert self._logged("Move failed for disk(s): 101/scsi0")

    def test_move_task_failed(self):
        result, calls = self._evacuate(["ceph"], task_exitstatus="storage migration failed")
        assert result.exit_code == 1
        assert len(calls) == 2
        assert self._logged("Move failed for disk(s): 101/scsi0, 102/virtio0")

    def test_dry_run(self):
        result, calls = self._evacuate(["ceph", "--dry-run"])
        assert result.exit_code == 0
        assert calls == []
        assert "Dry run, skipping move" in result.output

    def test_force(self):
        # No answer: --force doesn't ask
        result, calls = self._evacuate(["ceph", "--force"], confirmation="")
        assert result.exit_code == 0, result.output
        assert len(calls) == 2
        assert "Confirm" not in result.output

    def test_declined(self):
        result, calls = self._evacuate(["ceph"], confirmation="no")
        assert result.exit_code == 1
        assert calls == []
        assert "Summary" not in result.output


class SummaryTestcase(StorageEvacuateTestcase):
    """The summary printed at the end of storage evacuate"""

    def _summary(self, output):
        return output[output.index("Summary of the evacuation of storage ceph:") :].splitlines()

    def test_summary(self):
        result, _ = self._evacuate(["ceph"])
        assert result.exit_code == 0, result.output
        assert self._summary(result.output) == [
            "Summary of the evacuation of storage ceph:",
            "  Moved: 2 disk(s), 50.0 GiB",
            "    101/scsi0 from ceph (raw, 20.0 GiB) to nfs (raw, 20.0 GiB)",
            "    102/virtio0 from ceph (raw, 30.0 GiB) to nfs (raw, 30.0 GiB)",
            "    The source volumes are deleted",
        ]
        result, _ = self._evacuate(["ceph", "--keep-source"])
        assert "    The source volumes are kept as unused disks of their VM" in self._summary(result.output)

    def test_summary_dry_run(self):
        result, _ = self._evacuate(["ceph", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert self._summary(result.output) == [
            "Summary of the evacuation of storage ceph:",
            "  Dry run, nothing moved: 2 disk(s), 50.0 GiB planned",
            "    101/scsi0 from ceph (raw, 20.0 GiB) to nfs (raw, 20.0 GiB)",
            "    102/virtio0 from ceph (raw, 30.0 GiB) to nfs (raw, 30.0 GiB)",
        ]

    def test_summary_failed_and_left(self):
        # pylint: disable-next=protected-access
        self.cluster.get_vm(101)._config = {**VM_CONFIGS[101], "parent": "snap1"}
        result, _ = self._evacuate(["ceph"], move_errors={102: "you can't move a disk"})
        assert result.exit_code == 1
        assert self._summary(result.output) == [
            "Summary of the evacuation of storage ceph:",
            "  Moved: 0 disk(s), 0 Bytes",
            "  Failed: 1 disk(s), 30.0 GiB",
            "    102/virtio0 from ceph (raw, 30.0 GiB) to nfs (raw, 30.0 GiB)",
            "  Left on the storage:",
            "    disk(s) of VM(s) with snapshots, which need --keep-source: 101/scsi0",
        ]

    def test_summary_nothing_to_move(self):
        # pylint: disable=protected-access
        self.cluster.get_vm(101)._config = {**VM_CONFIGS[101], "parent": "snap1"}
        self.cluster.get_vm(102)._config = {**VM_CONFIGS[102], "parent": "snap1"}
        result, calls = self._evacuate(["ceph"])
        assert result.exit_code == 1
        assert calls == []
        assert self._summary(result.output) == [
            "Summary of the evacuation of storage ceph:",
            "  Moved: 0 disk(s), 0 Bytes",
            "  Left on the storage:",
            "    disk(s) of VM(s) with snapshots, which need --keep-source: 101/scsi0, 102/virtio0",
        ]


class DiskSelectionTestcase(StorageEvacuateTestcase):
    """The size and the disks Proxmox can't move"""

    def test_size_from_config(self):
        # The storage lists the space a sparse volume uses: the disk takes its full size on the target
        ceph = self.storages_contents["pve-devel-1"]["ceph"]
        ceph[0] = {**ceph[0], "size": 16 * 1024}
        result, _ = self._evacuate(["ceph", "--dry-run"])
        assert result.exit_code == 0
        assert "from ceph (raw, 20.0 GiB) to nfs (raw, 20.0 GiB)" in result.output

    def test_tpm_state_of_running_vm(self):
        # pylint: disable=protected-access
        tpmstate = {"tpmstate0": "ceph:vm-{}-disk-1,size=4M,version=v2.0"}
        self.cluster.get_vm(101)._config = {**VM_CONFIGS[101], "tpmstate0": tpmstate["tpmstate0"].format(101)}
        self.cluster.get_vm(102)._config = {**VM_CONFIGS[102], "tpmstate0": tpmstate["tpmstate0"].format(102)}
        result, calls = self._evacuate(["ceph"])
        assert result.exit_code == 1
        # VM 101 is stopped, VM 102 runs: Proxmox refuses to move its TPM state
        assert [call[:2] for call in calls] == [(101, "scsi0"), (101, "tpmstate0"), (102, "virtio0")]
        assert self._logged("VM 102 (vm-102) is running, stop it to move its TPM state (tpmstate0)")
        assert self._logged(
            "not fully evacuated, TPM state(s) of running VM(s), which need the VM stopped: 102/tpmstate0"
        )


class FormatTestcase(StorageEvacuateTestcase):
    """--format: only the targets storing the format are used"""

    def test_format(self):
        result, calls = self._evacuate(["ceph", "--format", "qcow2"])
        assert result.exit_code == 0, result.output
        assert calls == [(101, "scsi0", "nfs", True), (102, "virtio0", "nfs", True)]
        assert self.formats == {101: "qcow2", 102: "qcow2"}
        assert "Move disk scsi0 of VM 101 (vm-101) from ceph (raw, 20.0 GiB) to nfs (qcow2, 20.0 GiB)" in result.output
        # Without --format, Proxmox picks the format
        self._evacuate(["ceph"])
        assert self.formats == {101: None, 102: None}

    def test_format_not_stored_by_target(self):
        # local-lvm (lvmthin) and local-zfs store raw disks only
        result, calls = self._evacuate(["ceph", "--ignore-kind", "--format", "qcow2", "-t", "local-*", "-t", "nfs2"])
        assert result.exit_code == 0, result.output
        assert {storage for _, _, storage, _ in calls} == {"nfs2"}
        assert self._logged("Target storage local-lvm on node pve-devel-1 does not store qcow2 disks")
        assert self._logged("Target storage local-zfs on node pve-devel-2 does not store qcow2 disks")

    def test_format_unreadable(self):
        # VM 102 is on pve-devel-2: no target with a known format there
        self.formats_unavailable = ("pve-devel-2",)
        result, calls = self._evacuate(["ceph", "--format", "vmdk", "-t", "nfs"])
        assert result.exit_code == 1
        assert calls == [(101, "scsi0", "nfs", True)]
        assert self._logged("Can't read the disk formats of the storages of node pve-devel-2")
        assert self._logged("Target storage nfs on node pve-devel-2 has unknown disk formats")

    def test_moved_disk_format(self):
        # Without --format, Proxmox keeps the format of the source when the target stores it, else it writes the
        # default one of the target
        ceph = self.storages_contents["pve-devel-1"]["ceph"]
        ceph[0] = {**ceph[0], "format": "qcow2"}
        result, _ = self._evacuate(["ceph", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert (
            "Move disk scsi0 of VM 101 (vm-101) from ceph (qcow2, 20.0 GiB) to nfs (qcow2, 20.0 GiB)" in result.output
        )
        result, _ = self._evacuate(["ceph", "--dry-run", "--ignore-kind", "-t", "local-lvm", "-t", "local-zfs"])
        assert result.exit_code == 0, result.output
        assert "from ceph (qcow2, 20.0 GiB) to local-lvm (raw, 20.0 GiB)" in result.output

    def test_moved_disk_format_unknown(self):
        # Only displayed without --format: the targets are kept, and no warning
        self.formats_unavailable = ("pve-devel-2",)
        result, calls = self._evacuate(["ceph"])
        assert result.exit_code == 0, result.output
        assert [call[:3] for call in calls] == [(101, "scsi0", "nfs"), (102, "virtio0", "nfs")]
        assert "from ceph (raw, 30.0 GiB) to nfs (unknown format, 30.0 GiB)" in result.output
        assert self._logged("Can't read the disk formats of the storages of node pve-devel-2")
        assert not any("Can't read the disk formats" in message for message in self.warnings)

    def test_source_format_from_the_volume_name(self):
        assert _volid_format("local:9012/base-9012-disk-0.qcow2/100/vm-100-disk-0.qcow2") == "qcow2"
        assert _volid_format("nfs:101/vm-101-disk-0.vmdk") == "vmdk"
        assert _volid_format("ceph:vm-101-disk-0") == ""


class PrivilegesTestcase(StorageEvacuateTestcase):
    """What the user may see and do"""

    def test_disks_missing_from_the_content(self):
        # Proxmox drops from the content the volumes of the VMs the user lacks VM.Config.Disk on: the disks come from
        # the configs of the VMs
        for contents in self.storages_contents.values():
            contents["ceph"] = []
        result, calls = self._evacuate(["ceph"])
        assert result.exit_code == 0, result.output
        assert calls == [(101, "scsi0", "nfs", True), (102, "virtio0", "nfs", True)]

    def test_vm_privilege(self):
        # VM.Config.Disk on VM 101 only, from a pool for instance
        self.permissions = {"/": {"Datastore.AllocateSpace": 1}, "/vms/101": {"VM.Config.Disk": 1}}
        result, calls = self._evacuate(["ceph"])
        assert result.exit_code == 1
        assert calls == []
        assert self._logged("The VM.Config.Disk privilege is needed to move the disks of VM(s) 102")
        result, calls = self._evacuate(["ceph", "--exclude", "vmid", "^102$"])
        assert result.exit_code == 0, result.output
        assert calls == [(101, "scsi0", "nfs", True)]

    def test_target_privilege(self):
        self.permissions = {"/": {"VM.Config.Disk": 1}, "/storage/nfs2": {"Datastore.AllocateSpace": 1}}
        result, calls = self._evacuate(["ceph", "-t", "nfs*"])
        assert result.exit_code == 0, result.output
        assert {storage for _, _, storage, _ in calls} == {"nfs2"}
        assert self._logged("Target storage nfs on node pve-devel-1 needs the Datastore.AllocateSpace privilege")

    def test_privileges_unreadable(self):
        self.permissions = None
        result, calls = self._evacuate(["ceph"])
        assert result.exit_code == 0, result.output
        assert len(calls) == 2
        assert self._logged("Can't read the privileges of the user, they are not checked")

    def test_has_privilege(self):
        # pylint: disable-next=protected-access
        self.cluster._permissions = {
            "/": {"Sys.Audit": 1, "VM.Audit": 0},
            "/vms": {"VM.Config.Disk": 1},
            "/vms/100": {"VM.Audit": 1},
        }
        assert self.cluster.has_privilege("/vms/101", "VM.Config.Disk")
        assert self.cluster.has_privilege("/storage/ceph", "Sys.Audit")
        # Listed, /vms/100 holds its own privileges
        assert not self.cluster.has_privilege("/vms/100", "VM.Config.Disk")
        assert self.cluster.has_privilege("/vms/100", "VM.Audit")
        # Not propagated from /
        assert self.cluster.has_privilege("/", "VM.Audit")
        assert not self.cluster.has_privilege("/vms/101", "VM.Audit")
        assert not self.cluster.has_privilege("/storage/ceph", "Datastore.AllocateSpace")


class SharedStorageChangesTestcase(StorageEvacuateTestcase):
    """What changes between the plan and the moves, or during them"""

    def test_target_full_at_move(self):
        # Another workload fills nfs while the disk of VM 101 moves: the plan said there was room for VM 102 too
        def refresh():
            for storage in self.cluster.storages:
                if storage.storage == "nfs":
                    storage.disk = 990 * GIB - 20 * GIB

        result, calls = self._evacuate(["ceph", "-t", "nfs"], refresh=refresh)
        assert result.exit_code == 1
        assert [vmid for vmid, *_ in calls] == [101]
        assert self._logged(
            "Target storage nfs has 30.0 GiB free now, not enough for disk virtio0 of VM 102 (30.0 GiB)"
        )
        assert self._logged("not fully evacuated, no target storage for disk(s): 102/virtio0")

    def test_target_filled_during_confirmation(self):
        # The cluster is read again once confirmed: another workload filled nfs while the question was asked
        def refresh():
            for storage in self.cluster.storages:
                if storage.storage == "nfs":
                    storage.disk = 990 * GIB

        result, calls = self._evacuate(["ceph", "-t", "nfs"], refresh=refresh)
        assert result.exit_code == 1
        assert calls == []
        assert self._logged("Target storage nfs has 10.0 GiB free now, not enough for disk scsi0 of VM 101")

    def test_disk_grew_since_the_plan(self):
        result, calls = self._evacuate(["ceph"], changes={102: {"virtio0": "ceph:vm-102-disk-0,size=40G"}})
        assert result.exit_code == 1
        assert [vmid for vmid, *_ in calls] == [101]
        assert self._logged("Disk virtio0 of VM 102 (vm-102) grew to 40.0 GiB since the plan, skipping")
        assert self._logged("not fully evacuated, disk(s) changed in their VM config since the plan: 102/virtio0")

    def test_disk_changed_since_the_plan(self):
        changes = {101: {"digest": "abc"}, 102: {"virtio0": "ceph:vm-102-disk-1,size=30G"}}
        result, calls = self._evacuate(["ceph"], changes=changes)
        assert result.exit_code == 1
        assert [vmid for vmid, *_ in calls] == [101]
        # The move is refused by Proxmox if the config changes after it was read
        assert self.digests == {101: "abc"}
        assert self._logged("Disk virtio0 of VM 102 (vm-102) is ceph:vm-102-disk-1 now, not ceph:vm-102-disk-0 anymore")
        assert self._logged("not fully evacuated, disk(s) changed in their VM config since the plan: 102/virtio0")

    def test_move_task_vanished(self):
        def vanished(*_args, **_kwargs):
            task = PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})
            task.runningstatus = TaskRunningStatus.VANISHED
            return task

        result, calls = self._evacuate(["ceph"], waited=vanished)
        assert result.exit_code == 1
        assert len(calls) == 2
        assert self._logged("The result of the move of disk scsi0 of VM 101 is unknown, task")
        assert self._logged("Move failed for disk(s): 101/scsi0, 102/virtio0")

    def test_source_unavailable_on_a_node(self):
        # A failed NFS mount on pve-devel-1: the content is read through pve-devel-2
        self.unavailable = {("pve-devel-1", "ceph")}
        for storage in self.cluster.storages:
            if (storage.node, storage.storage) == ("pve-devel-1", "ceph"):
                storage.status = "unavailable"
        result, calls = self._evacuate(["ceph"])
        assert result.exit_code == 0, result.output
        assert len(calls) == 2

    def test_source_not_checked(self):
        # The node ceph is read through goes offline during the last move: its source can't be checked
        node = self.cluster.find_node("pve-devel-1")
        moves = []

        def waited(*_args, **_kwargs):
            moves.append(1)
            if len(moves) == 2:
                node.status = NodeStatus.OFFLINE
            return PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})

        result, calls = self._evacuate(["ceph"], waited=waited)
        assert result.exit_code == 1
        assert len(calls) == 2
        assert self._logged("Node pve-devel-1 is not online, can't check what is left on storage ceph")
        assert self._logged(
            "not fully evacuated, source volume(s) of moved disk(s) not checked: 101/scsi0, 102/virtio0"
        )

    def test_thin_ignore_reserve_without_target_config(self):
        # nfs is missing from /storage: its preallocation is unknown, its reserve is kept
        self.storage_configs = [config for config in STORAGE_CONFIGS if config["storage"] != "nfs"]
        self.cluster.config["storage"]["diskminimum"] = 880 * GIB
        result, calls = self._evacuate(["ceph", "-t", "nfs*", "--thin-ignore-reserve"])
        assert result.exit_code == 1
        assert calls == [(101, "scsi0", "nfs", True)]
        assert self._logged("Storage nfs is not in the storage configuration, its reserve is kept")


class NodeLostTestcase(StorageEvacuateTestcase):
    """A node goes offline once the plan is made"""

    def test_node_goes_offline_on_a_refused_move(self):
        # The move of scsi0 fails with HTTP 595: the node is read again, its other disk is not sent to it
        node = self.cluster.find_node("pve-devel-1")
        refreshes = []

        def refresh():
            refreshes.append(1)
            # Online once confirmed, offline after the refused move
            node.status = NodeStatus.ONLINE if len(refreshes) == 1 else NodeStatus.OFFLINE

        result, calls = self._evacuate(
            ["local-lvm", "--node", "pve-devel-1"], refresh=refresh, move_errors={100: "no route to host"}
        )
        assert result.exit_code == 1
        assert [disk for _, disk, *_ in calls] == ["scsi0"]
        assert self._logged("Node pve-devel-1 is not online anymore, skipping disk efidisk0 of VM 100")

    def test_node_goes_offline_during_a_move(self):
        node = self.cluster.find_node("pve-devel-1")
        # What the cluster status says, refresh() reads it
        status = {"pve-devel-1": NodeStatus.ONLINE}

        def node_goes_offline(*_args, **_kwargs):
            status["pve-devel-1"] = NodeStatus.OFFLINE
            return PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})

        def refresh():
            node.status = status["pve-devel-1"]

        result, calls = self._evacuate(
            ["local-lvm", "--node", "pve-devel-1", "--include-cloudinit"], refresh=refresh, waited=node_goes_offline
        )
        assert result.exit_code == 1
        assert [disk for _, disk, *_ in calls] == ["ide2"]
        # pve-devel-1 went offline during the move of ide2: the next disks are left before their lock is read from it
        assert self._logged("not fully evacuated, disk(s) of VM(s) on a node not online: 100/scsi0, 100/efidisk0")
        assert not self._logged("Move failed")

    def test_node_lost_during_a_move(self):
        # pve-devel-1 can't be reached anymore while the disk of VM 101 moves: VM 102 on pve-devel-2 goes on
        lost = PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})
        lost.runningstatus = TaskRunningStatus.UNKNOWN
        tasks = iter([lost, PVETask(None, UPID, summary={"endtime": 1, "status": "OK"})])
        result, calls = self._evacuate(["ceph"], waited=lambda *_args, **_kwargs: next(tasks))
        assert result.exit_code == 1
        assert [vmid for vmid, *_ in calls] == [101, 102]
        assert self._logged(
            "The result of the move of disk scsi0 of VM 101 is unknown, node pve-devel-1 can't be reached"
        )
        assert self._logged("Move failed for disk(s): 101/scsi0")


class OfflineNodeTestcase(StorageEvacuateTestcase):
    """pve-devel-3 is offline, with VM 105 whose disk is on ceph"""

    def _build_fixtures(self):
        super()._build_fixtures()
        self.nodes[2] = fake_node(3, online=False)
        self.vms.append(fake_offline_vm(105, self.nodes[2]))
        ceph = [*SHARED_VOLUMES["ceph"], volume("ceph", "vm-105-disk-0", 105, GIB)]
        for contents in self.storages_contents.values():
            contents["ceph"] = ceph

    def test_vm_on_offline_node(self):
        # No call reaches pve-devel-3: the response mock has no route for it
        result, calls = self._evacuate(["ceph"])
        assert result.exit_code == 1
        assert [vmid for vmid, *_ in calls] == [101, 102]
        assert self._logged("VM 105 () is on node pve-devel-3, which is not online")
        assert self._logged("disk(s) of VM(s) on a node not online: 105 (1 volume(s))")

    def _hide_volumes_of_105(self, privileges):
        """The content without the volume of VM 105, as Proxmox lists it to a user without VM.Config.Disk on it"""
        for contents in self.storages_contents.values():
            contents["ceph"] = list(SHARED_VOLUMES["ceph"])
        self.permissions = {
            "/": {"Datastore.AllocateSpace": 1, **privileges},
            "/vms/101": {"VM.Config.Disk": 1},
            "/vms/102": {"VM.Config.Disk": 1},
        }

    def test_volumes_hidden_on_offline_node(self):
        # The content hides the volumes of VM 105: it may have disks there
        self._hide_volumes_of_105({})
        result, _ = self._evacuate(["ceph"])
        assert result.exit_code == 1
        assert self._logged("VM 105 () is on node pve-devel-3, which is not online, and its volumes on storage ceph")
        assert self._logged("disk(s) of VM(s) on a node not online: 105 (volumes unknown)")

    def test_volumes_hidden_on_offline_node_excluded(self):
        self._hide_volumes_of_105({})
        result, _ = self._evacuate(["ceph", "--exclude", "vmid", "^105$"])
        assert result.exit_code == 0, result.output

    def test_volumes_listed_on_offline_node(self):
        # With Datastore.Allocate on the storage, the content lists every volume: VM 105 has none there
        self._hide_volumes_of_105({"Datastore.Allocate": 1})
        result, _ = self._evacuate(["ceph"])
        assert result.exit_code == 0, result.output
        assert not self._logged("not online")

    def test_excluded_vm_on_offline_node(self):
        result, _ = self._evacuate(["ceph", "--exclude", "vmid", "^105$"])
        assert result.exit_code == 0
        assert not self._logged("not online")


class DiskOrderTestcase(StorageEvacuateTestcase):
    """The disks of a VM are moved by kind, then by index: Proxmox names a moved volume with the first free index"""

    shuffled = ["unused0", "scsi10", "virtio0", "efidisk0", "scsi1", "scsi2", "scsi0", "ide0", "tpmstate0"]
    ordered = ["ide0", "scsi0", "scsi1", "scsi2", "scsi10", "virtio0", "efidisk0", "tpmstate0", "unused0"]

    def _shuffle(self, vmid, extra=None):
        config = {"name": f"vm-{vmid}", **(extra or {})}
        for index, key in enumerate(self.shuffled):
            config[key] = f"ceph:vm-{vmid}-disk-{index}" + ("" if key.startswith("unused") else ",size=1G")
        # pylint: disable-next=protected-access
        self.cluster.get_vm(vmid)._config = config

    def test_disk_order(self):
        # VM 101 is stopped: its TPM state is moved too
        self._shuffle(101)
        result, calls = self._evacuate(["ceph", "--include-unused"])
        assert result.exit_code == 0, result.output
        assert [disk for vmid, disk, *_ in calls if vmid == 101] == self.ordered

    def test_disk_order_dry_run(self):
        self._shuffle(101)
        result, calls = self._evacuate(["ceph", "--include-unused", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert calls == []
        positions = [result.output.index(f"Move disk {disk} of VM 101 ") for disk in self.ordered]
        assert positions == sorted(positions)

    def test_disk_order_with_template(self):
        # Template 101 still comes last, its disks sorted as well
        self._shuffle(101, {"template": 1})
        result, calls = self._evacuate(["ceph", "--include-unused"])
        assert result.exit_code == 0, result.output
        assert [call[:2] for call in calls] == [(102, "virtio0")] + [(101, disk) for disk in self.ordered]
