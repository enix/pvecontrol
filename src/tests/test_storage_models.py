from urllib.parse import parse_qs

import responses

from pvecontrol.models.cluster import StorageFormats
from pvecontrol.models.storage import PVEStorage
from pvecontrol.models.vm import VmDisk, parse_size
from tests.test_storage_evacuate import GIB, MIB, UPID, VM_CONFIGS
from tests.testcase import PVEControlTestcase


class VmDiskTestcase(PVEControlTestcase):
    """The models storage evacuate relies on"""

    def test_thin_provisioned(self):
        def thin(plugintype, **config):
            return PVEStorage(None, plugintype=plugintype).thin_provisioned(config)

        assert thin("lvmthin") and thin("rbd")
        assert not thin("lvm") and not thin("iscsi")
        assert thin("zfspool", sparse=1) and not thin("zfspool")
        assert thin("dir") and thin("nfs", preallocation="metadata") and thin("cifs", preallocation="off")
        assert not thin("nfs", preallocation="full") and not thin("dir", preallocation="falloc")

    @responses.activate
    def test_storage_formats(self):
        responses.get(
            "https://host:8006/api2/json/nodes/pve-devel-1/storage",
            json={
                "data": [
                    {"storage": "local", "format": [{"raw": 1, "qcow2": 1, "vmdk": 1}, "raw"]},
                    {
                        "storage": "pvelvm",
                        "format": [{"raw": 1}, "raw"],
                        "formats": {"default": "raw", "supported": ["raw"]},
                    },
                    {"storage": "nothing"},
                ]
            },
        )
        assert self.cluster.storage_formats("pve-devel-1") == {
            "local": StorageFormats({"raw", "qcow2", "vmdk"}, "raw"),
            "pvelvm": StorageFormats({"raw"}, "raw"),
            "nothing": StorageFormats(),
        }
        assert parse_qs(responses.calls[0].request.url.split("?", 1)[1]) == {"format": ["1"]}

    def test_parse_size(self):
        assert parse_size("10G") == 10 * GIB
        assert parse_size("4M") == 4 * MIB
        assert parse_size("1.5T") == int(1.5 * 1024**4)
        assert parse_size("1024") == 1024
        assert parse_size(None) == 0
        assert parse_size("big") == 0

    def test_disks(self):
        vm = self.cluster.get_vm(100)
        vm._config = VM_CONFIGS[100]  # pylint: disable=protected-access
        disks = {disk.key: disk for disk in vm.disks}
        # The ISO, the empty drive and the name are not disks, the cloud-init drive is
        assert set(disks) == {"scsi0", "efidisk0", "unused0", "ide2"}
        assert disks["scsi0"] == VmDisk("scsi0", "local-lvm:vm-100-disk-0", 10 * GIB)
        assert disks["scsi0"].storage == "local-lvm"
        assert disks["unused0"].unused
        assert disks["unused0"].size == 0
        assert disks["ide2"].cloudinit and not disks["scsi0"].cloudinit
        assert VmDisk("ide2", "local:9012/vm-9012-cloudinit.qcow2", 0).cloudinit
        # The name of the volume tells, not the name of its storage
        assert not VmDisk("scsi0", "vm-42-cloudinit:vm-101-disk-0", 0).cloudinit
        vm._config = {"ide2": "vm-42-cloudinit:iso/debian.iso,media=cdrom"}  # pylint: disable=protected-access
        assert not vm.disks
        assert not vm.has_snapshots

    @responses.activate
    def test_move_disk(self):
        url = "https://host:8006/api2/json/nodes/pve-devel-1/qemu/100/move_disk"
        responses.post(url, json={"data": UPID})
        vm = self.cluster.get_vm(100)
        assert vm.move_disk("scsi0", "ceph") == UPID
        assert parse_qs(responses.calls[0].request.body) == {"disk": ["scsi0"], "storage": ["ceph"], "delete": ["1"]}
        vm.move_disk("scsi0", "ceph", delete=False)
        assert parse_qs(responses.calls[1].request.body)["delete"] == ["0"]
        vm.move_disk("scsi0", "nfs", disk_format="qcow2")
        assert parse_qs(responses.calls[2].request.body)["format"] == ["qcow2"]

    @responses.activate
    def test_read_config(self):
        url = "https://host:8006/api2/json/nodes/pve-devel-1/qemu/100/config"
        responses.get(url, json={"data": {"scsi0": "ceph:vm-100-disk-0,size=10G", "lock": "backup"}})
        vm = self.cluster.get_vm(100)
        assert vm.read_config(current=True)["scsi0"] == "ceph:vm-100-disk-0,size=10G"
        assert vm.lock == "backup"
        # The current config, without the pending changes
        assert "current=1" in responses.calls[0].request.url
        vm.read_config()
        assert "current" not in responses.calls[1].request.url
