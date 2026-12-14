import re

from pvecontrol.actions.storage import DISK_KINDS, _disk_order
from pvecontrol.models.vm import DISK_KEY, VmDisk
from tests.test_storage_evacuate import StorageEvacuateTestcase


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

    def test_disk_order_of_several_vms(self):
        # The VMs keep the vmid order, the disks of each one are sorted
        self._shuffle(101)
        self._shuffle(102)
        result, calls = self._evacuate(["ceph", "--include-unused"])
        assert result.exit_code == 1
        # VM 102 runs: Proxmox refuses to move its TPM state
        expected = [(101, disk) for disk in self.ordered] + [(102, d) for d in self.ordered if d != "tpmstate0"]
        assert [call[:2] for call in calls] == expected
        assert self._logged("VM 102 (vm-102) is running, stop it to move its TPM state (tpmstate0)")

    def test_every_disk_kind_is_ordered(self):
        # Each kind of disk PVEVm.disks returns has its place in the order
        keys = ["ide0", "sata5", "scsi30", "virtio15", "efidisk0", "tpmstate0", "unused255"]
        assert all(DISK_KEY.fullmatch(key) for key in keys)
        disks = [VmDisk(key, "ceph:vm-100-disk-0", 0) for key in reversed(keys)]
        assert [disk.key for disk in sorted(disks, key=_disk_order)] == keys
        kinds = re.findall(r"[a-z]+", DISK_KEY.pattern.replace(r"\d", ""))
        assert set(kinds) <= set(DISK_KINDS), kinds

    def test_unknown_disk_kind_last(self):
        # A kind DISK_KINDS lacks, as a new one of Proxmox would be: moved last, with a warning, no crash
        keys = ["nvme10", "scsi1", "foo-bar", "virtio0", "nvme2", "scsi0"]
        disks = [VmDisk(key, "ceph:vm-100-disk-0", 0) for key in keys]
        with self.assertLogs(level="WARNING") as logs:
            ordered = [disk.key for disk in sorted(disks, key=_disk_order)]
        assert ordered == ["scsi0", "scsi1", "virtio0", "foo-bar", "nvme2", "nvme10"]
        assert any(
            "Disk nvme10 (ceph:vm-100-disk-0) is of a kind pvecontrol doesn't order" in line for line in logs.output
        )

    def test_disk_order_with_template(self):
        # Template 101 still comes last, its disks sorted as well
        self._shuffle(101, {"template": 1})
        result, calls = self._evacuate(["ceph", "--include-unused"])
        assert result.exit_code == 0, result.output
        assert [call[:2] for call in calls] == [(102, "virtio0")] + [(101, disk) for disk in self.ordered]
