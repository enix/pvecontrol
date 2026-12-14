from tests.test_batch import FakeWatches, batched
from tests.test_storage_evacuate import GIB, VM_CONFIGS, StorageEvacuateTestcase


class StorageEvacuateBatchTestcase(StorageEvacuateTestcase):
    """Several disk moves at once with --batch"""

    def test_batch(self):
        watches = FakeWatches()
        with batched(watches):
            result, calls = self._evacuate(["ceph", "--batch", "2"])
        assert result.exit_code == 0, result.output
        assert calls == [(101, "scsi0", "nfs", True), (102, "virtio0", "nfs", True)]
        assert watches.events == [("start", 0), ("start", 1), ("end", 0), ("end", 1)]

    def test_templates_last_with_batch(self):
        # Template 101 starts once the move of VM 102 has ended
        # pylint: disable-next=protected-access
        self.cluster.get_vm(101)._config = {**VM_CONFIGS[101], "template": 1}
        watches = FakeWatches()
        with batched(watches):
            result, calls = self._evacuate(["ceph", "--batch", "2"])
        assert result.exit_code == 0, result.output
        assert [vmid for vmid, *_ in calls] == [102, 101]
        assert watches.events == [("start", 0), ("end", 0), ("start", 1), ("end", 1)]

    def test_disks_of_a_vm_one_after_the_other(self):
        # Proxmox locks a VM during the move of one of its disks
        watches = FakeWatches(exitstatus={0: "failed"})
        with batched(watches):
            result, calls = self._evacuate(["local-lvm", "--node", "pve-devel-1", "--batch", "2"])
        assert result.exit_code == 1
        assert [call[:2] for call in calls] == [(100, "scsi0"), (100, "efidisk0")]
        assert watches.events == [("start", 0), ("end", 0), ("start", 1), ("end", 1)]
        assert self._logged("Move failed for disk(s): 100/scsi0")


class ThickTargetBatchTestcase(StorageEvacuateTestcase):
    """nfs has room for the disks of VM 101 (20 GiB) and VM 102 (30 GiB) and its reserve, and allocates a volume
    whole when a move starts: the usage read during the move holds it already"""

    def _post_setup(self):
        super()._post_setup()
        reserve = self.cluster.config["storage"]["diskminimum"]
        for storage in self._nfs():
            storage.disk = storage.maxdisk - 50 * GIB - reserve

    def _nfs(self):
        return [storage for storage in self.cluster.storages if storage.storage == "nfs"]

    def _fake_move_disk(self, errors=None, kept=()):
        move_disk = super()._fake_move_disk(errors, kept)

        def allocate(vm, disk, storage, **kwargs):
            for entry in self._nfs():
                entry.disk += vm.disks[0].size
            return move_disk(vm, disk, storage, **kwargs)

        return allocate

    def test_move_waits_for_the_running_moves_to_its_target(self):
        # The move of VM 102 doesn't fit with the one of VM 101 counted twice: it waits for it, then fits
        watches = FakeWatches()
        with batched(watches):
            result, calls = self._evacuate(["ceph", "-t", "nfs", "--batch", "2"])
        assert result.exit_code == 0, result.output
        assert [vmid for vmid, *_ in calls] == [101, 102]
        assert watches.events == [("start", 0), ("end", 0), ("start", 1), ("end", 1)]
        assert not self._logged("not enough for disk")

    def test_no_room_once_the_running_moves_ended(self):
        # Another workload took the room meanwhile: the move is left out once it is checked alone
        refreshes = []

        def full(*_args):
            # The first refresh comes before the first move, the second once it ended
            refreshes.append(True)
            if len(refreshes) > 1:
                for entry in self._nfs():
                    entry.disk = entry.maxdisk

        watches = FakeWatches()
        with batched(watches):
            result, calls = self._evacuate(["ceph", "-t", "nfs", "--batch", "2"], refresh=full)
        assert result.exit_code == 1
        assert [vmid for vmid, *_ in calls] == [101]
        assert self._logged("Target storage nfs has 0 Bytes free now, not enough for disk virtio0 of VM 102")
