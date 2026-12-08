import logging
import fnmatch
import sys
from dataclasses import dataclass, field

from proxmoxer import ProxmoxAPI
from proxmoxer.core import AuthenticationError, ResourceException
from proxmoxer.tools import Tasks
from requests.exceptions import ConnectionError as RequestsConnectionError, SSLError, Timeout

from pvecontrol.utils import defaulter, parse_pve_version, run_auth_commands
from pvecontrol.models.ha import PVEHaResource, PVEHaRule, sid_vmid
from pvecontrol.models.node import NodeHaState, PVENode, parse_node_ha_states
from pvecontrol.models.storage import PVEStorage
from pvecontrol.models.task import PVETask
from pvecontrol.models.acl import PVEAcl
from pvecontrol.models.backup_job import PVEBackupJob
from pvecontrol.models.crs import PVECrs
from pvecontrol.models.group import PVEGroup
from pvecontrol.models.user import PVEUser
from pvecontrol.models.volume import PVEVolume
from pvecontrol.config import set_config


# FIXME: remove pylint disable annotations
# pylint: disable=too-many-public-methods
class PVECluster:
    """Proxmox VE Cluster"""

    def __init__(self, name, host, config, timeout, verify_ssl=False, **auth):
        self.name = name
        self.config = config
        self._tasks = None
        self._ha = None
        self._ha_manager_status = None
        self._node_ha_states = None
        self._ha_rules = None
        self._backups = None
        self._backup_jobs = None
        self._users = None
        self._groups = None
        self._acls = None
        self._crs = None
        self._storage_configs = None
        self._permissions = None
        # With a password, ProxmoxAPI authenticates right away; with a token, the first call does
        try:
            self.api = ProxmoxAPI(host, timeout=timeout, verify_ssl=verify_ssl, **auth)
            self._initstatus()
        except (RequestsConnectionError, Timeout, AuthenticationError, ResourceException) as e:
            message = _connection_error_message(host, timeout, auth, e)
            if message is None:
                raise
            logging.debug("Connection to %s failed", host, exc_info=True)
            logging.error(message)
            sys.exit(1)

    def _initstatus(self):
        self.version = self.api.version.get()
        self.status = self.api.cluster.status.get()
        self.resources = self.api.cluster.resources.get()
        cluster_entry = [item for item in self.status if item.get("type") == "cluster"][0]
        self.cluster_name = str(cluster_entry["name"])

        self.nodes = [PVENode.from_api(self, node) for node in self.resources_nodes]
        self.storages = [PVEStorage.from_api(self.api, storage) for storage in self.resources_storages]

    @staticmethod
    def create_from_config(cluster_name):
        logging.info("Proxmox cluster: %s", cluster_name)

        clusterconfig = set_config(cluster_name)
        auth = run_auth_commands(clusterconfig)
        proxmoxcluster = PVECluster(
            clusterconfig.name,
            clusterconfig.host,
            config={"node": clusterconfig.node, "vm": clusterconfig.vm, "storage": clusterconfig.storage},
            verify_ssl=clusterconfig.ssl_verify,
            timeout=clusterconfig.timeout,
            **auth,
        )

        return proxmoxcluster

    @property
    def ha(self):
        if self._ha is not None:
            return self._ha

        # use rules instead of ha in newer versions
        if parse_pve_version(self.version["release"]) >= (9, 1):
            _ha_groups = self.api.cluster.ha.rules.get()
        else:
            _ha_groups = self.api.cluster.ha.groups.get()
        self._ha = {
            "groups": _ha_groups,
            "manager_status": self.ha_manager_status,
            "resources": self.api.cluster.ha.resources.get(),
        }
        return self._ha

    @property
    def ha_manager_status(self):
        """Status of the HA manager: manager_status, lrm_status and quorum (needs Sys.Audit on /)"""
        if self._ha_manager_status is None:
            status = self.api.cluster.ha.status.manager_status.get()
            # A cluster where HA was never used has no status object
            self._ha_manager_status = status if isinstance(status, dict) else {}
        return self._ha_manager_status

    @property
    def node_ha_states(self):
        """HA state of each node, empty when HA is not used or its status can't be read"""
        if self._node_ha_states is None:
            try:
                status = self.ha_manager_status
            except ResourceException as e:
                logging.warning("Cannot read the HA manager status, note that it requires Sys.Audit on /: %s", e)
                status = {}
            states = parse_node_ha_states(status)
            if states:
                try:
                    queued = self.ha_queued_requests()
                except ResourceException as e:
                    logging.warning("Cannot read the queued HA maintenance requests: %s", e)
                    queued = set()
                # The request waits in a queue until the next round of the CRM, about 10 s
                for node in queued:
                    if states.get(node) == NodeHaState.ONLINE:
                        states[node] = NodeHaState.MAINTENANCE_REQUESTED
            self._node_ha_states = states
        return self._node_ha_states

    def ha_queued_requests(self):
        """Nodes with a maintenance request not yet read by the CRM (pve-ha-manager >= 5.2.7), not cached"""
        return {
            entry.get("node")
            for entry in self.api.cluster.ha.status.current.get()
            if entry.get("type") == "lrm" and int(entry.get("maintenance-request-queued", 0))
        }

    def refresh_ha_status(self):
        """Read the HA manager status again on next use, without the inventory"""
        self._ha_manager_status = None
        self._node_ha_states = None

    @property
    def ha_rules(self):
        """HA rules, read from cluster/ha/rules whatever the version (PVE >= 9.0), needs Sys.Audit on /"""
        if self._ha_rules is None:
            self._ha_rules = [PVEHaRule.from_api(rule) for rule in self.api.cluster.ha.rules.get()]
        return self._ha_rules

    @property
    def ha_resources(self):
        """The VMs managed by HA, with their name, their node and their state in the HA manager"""
        try:
            rules = self.ha_rules
        except ResourceException as e:
            logging.warning("Cannot read the HA rules: %s", e)
            rules = []
        vms = {vm.vmid: vm for vm in self.vms}
        service_status = (self.ha_manager_status.get("manager_status") or {}).get("service_status") or {}
        resources = []
        for payload in self.api.cluster.ha.resources.get(type="vm"):
            sid = payload["sid"]
            vm = vms.get(sid_vmid(sid))
            service = service_status.get(sid) or {}
            resources.append(
                PVEHaResource.from_api(
                    payload,
                    name=vm.name if vm else "",
                    node=service.get("node") or (vm.node if vm else ""),
                    ha_state=service.get("state", "-"),
                    rules=[rule.rule for rule in rules if sid in rule.sids],
                )
            )
        return resources

    @property
    def crs(self):
        """HA Cluster Resource Scheduler settings, from cluster/options (needs Sys.Audit on /)"""
        if self._crs is None:
            self._crs = PVECrs.from_api(self.api.cluster.options.get().get("crs"))
        return self._crs

    def set_crs(self, crs):
        """Write the whole crs value: Proxmox replaces it, keys left out are reset to their default"""
        value = crs.to_property_string()
        if value:
            self.api.cluster.options.put(crs=value)
        else:
            self.api.cluster.options.put(delete="crs")
        self._crs = None

    def reset_crs(self):
        self.api.cluster.options.put(delete="crs")
        self._crs = None

    @property
    def ha_imbalance(self):
        """Current HA imbalance as a fraction (0-1) computed by the HA manager, None when unknown (PVE < 9.2)"""
        manager_status = self.ha_manager_status.get("manager_status")
        if not isinstance(manager_status, dict):
            return None
        imbalance = manager_status.get("imbalance")
        return None if imbalance is None else float(imbalance)

    @property
    def tasks(self):
        if self._tasks is not None:
            return self._tasks

        # cluster/tasks holds the status of every task: no need for one call per task to its node
        self._tasks = []
        for task in self.api.cluster.tasks.get():
            logging.debug("Get task informations: %s", (str(task)))
            node_online = self.is_node_online(task["node"])
            self._tasks.append(PVETask(self.api, task["upid"], summary=task, node_online=node_online))
        return self._tasks

    def refresh(self):
        self._initstatus()

        # tasks are fetched again on next use
        self._tasks = None

        # force ha information refesh
        self._ha = None
        self._ha_manager_status = None
        self._node_ha_states = None
        self._ha_rules = None
        _ = self.ha

    def __str__(self):
        output = f"Proxmox VE Cluster {self.name}\n"
        output += f"  Status: {self.status}\n"
        output += f"  Resources: {self.resources}\n"
        output += "  Nodes:\n"
        for node in self.nodes:
            output += f"{node}\n"
        return output

    @property
    def vms(self):
        """Return all vms on this cluster"""
        vms = []
        for node in self.nodes:
            for vm in node.vms:
                vms.append(vm)
        return vms

    def find_node(self, nodename):
        """Check for node is running on this cluster"""
        for node in self.nodes:
            if node.node == nodename:
                return node
        return False

    def is_node_online(self, nodename):
        """Only the API calls proxied to an online node can succeed"""
        node = self.find_node(nodename)
        return bool(node) and node.online

    def find_nodes(self, pattern):
        """Find a list of nodes running on this cluster based on a glob pattern"""
        nodes = []
        for node in self.nodes:
            if fnmatch.fnmatchcase(node.node, pattern):
                nodes.append(node)
        return nodes

    def get_task(self, upid):
        """Return a task with its current status, or None if it can't be found"""
        node = Tasks.decode_upid(upid)["node"]
        if self.is_node_online(node):
            # A task started a moment ago may not be listed in cluster/tasks yet, its node knows it
            return PVETask(self.api, upid)
        # The node can't answer, cluster/tasks is the only source left
        return next((task for task in self.tasks if task.upid == upid), None)

    @property
    def is_healthy(self):
        return bool([item for item in self.status if item.get("type") == "cluster"][0]["quorate"])

    def get_vm(self, vm_id):
        if isinstance(vm_id, str):
            vm_id = int(vm_id)

        return next((vm for vm in self.vms if vm.vmid == vm_id), None)

    @property
    def resources_nodes(self):
        return [
            defaulter(resource, ["cpu", "mem", "maxmem", "maxcpu", "disk", "maxdisk"], 0)
            for resource in self.resources
            if resource["type"] == "node"
        ]

    @property
    def resources_vms(self):
        return [
            defaulter(resource, ["maxcpu", "maxdisk", "maxmem"], 0)
            for resource in self.resources
            if resource["type"] == "qemu"
        ]

    @property
    def resources_storages(self):
        return [
            defaulter(resource, ["disk", "maxdisk"], 0) for resource in self.resources if resource["type"] == "storage"
        ]

    def is_storage_available(self, nodename, storage_name):
        """The storage is enabled on the node and the node reports it available, from cluster/resources"""
        return any(s.node == nodename and s.storage == storage_name and s.status == "available" for s in self.storages)

    def get_storage(self, storage_name):
        return next(filter(lambda s: s.storage == storage_name, self.storages), None)

    @property
    def cpu_metrics(self):
        # A node that is not online provides no capacity, and its usage is missing or stale
        nodes = [node for node in self.resources_nodes if self.is_node_online(node["node"])]
        total_cpu = sum(node["maxcpu"] for node in nodes)
        total_cpu_usage = sum(node["cpu"] for node in nodes)
        total_cpu_allocated = sum(node.allocatedcpu for node in self.nodes)
        cpu_percent = total_cpu_usage / total_cpu * 100 if total_cpu else 0

        return {
            "total": total_cpu,
            "usage": total_cpu_usage,
            "allocated": total_cpu_allocated,
            "percent": cpu_percent,
        }

    @property
    def memory_metrics(self):
        # A node that is not online provides no capacity, and its usage is missing or stale
        nodes = [node for node in self.resources_nodes if self.is_node_online(node["node"])]
        total_memory = sum(node["maxmem"] for node in nodes)
        total_memory_usage = sum(node["mem"] for node in nodes)
        total_memory_allocated = sum(node.allocatedmem for node in self.nodes)
        memory_percent = total_memory_usage / total_memory * 100 if total_memory else 0

        return {
            "total": total_memory,
            "usage": total_memory_usage,
            "allocated": total_memory_allocated,
            "percent": memory_percent,
        }

    @property
    def disk_metrics(self):
        # The usage of a storage seen through a node that is not online is missing or stale
        storages = [storage for storage in self.resources_storages if self.is_node_online(storage["node"])]
        total_disk = sum(node["maxdisk"] for node in storages)
        total_disk_usage = sum(node["disk"] for node in storages)
        disk_percent = total_disk_usage / total_disk * 100 if total_disk else 0

        return {
            "total": total_disk,
            "usage": total_disk_usage,
            "percent": disk_percent,
        }

    @property
    def metrics(self):
        return {
            "cpu": self.cpu_metrics,
            "memory": self.memory_metrics,
            "disk": self.disk_metrics,
        }

    @property
    def backups(self):
        if self._backups is None:
            self._backups = []
            # A shared storage is listed through one of its nodes: it must be one that can answer
            for item in PVEStorage.get_grouped_list(self, online_only=True):
                logging.debug("Find storage: %s", (str(item)))
                for backup in item["storage"].get_content("backup"):
                    logging.debug("New vm backup: %s", (str(backup)))
                    self._backups.append(PVEVolume.from_api(backup))
        return self._backups

    @property
    def acls(self):
        if self._acls is None:
            self._acls = [PVEAcl.from_api(entry) for entry in self.api.access.acl.get()]
        return self._acls

    @property
    def groups(self):
        if self._groups is None:
            self._groups = [PVEGroup.from_api(g) for g in self.api.access.groups.get()]
        return self._groups

    @property
    def users(self):
        if self._users is None:
            self._users = [PVEUser.from_api(u) for u in self.api.access.users.get(full=1)]
        return self._users

    @property
    def storage_configs(self):
        """The configuration of each storage of the datacenter (/storage), by storage name"""
        if self._storage_configs is None:
            self._storage_configs = {storage["storage"]: storage for storage in self.api.storage.get()}
        return self._storage_configs

    @property
    def permissions(self):
        """The privileges of the user or token (/access/permissions), by path: of the top level paths, of the paths of
        the ACLs and of the pool members, those where it holds any. Each privilege maps to its propagate flag"""
        if self._permissions is None:
            self._permissions = self.api.access.permissions.get()
        return self._permissions

    def has_privilege(self, path, privilege):
        """Tell whether the user or token holds privilege on path, or inherits it from the closest parent path listed
        by /access/permissions, which only lists some paths"""
        permissions = self.permissions
        if path in permissions:
            return privilege in permissions[path]
        while path != "/":
            path = path.rsplit("/", 1)[0] or "/"
            if path in permissions:
                # A privilege that does not propagate applies to its own path only
                return bool(permissions[path].get(privilege))
        return False

    def storage_formats(self, node):
        """The formats of the VM disk images each storage of a node stores, and its default one, by storage name, as
        Proxmox computes them from the storage plugin and its config (an LVM storage stores qcow2 with
        snapshot-as-volume-chain). Not cached.

        Only the storages the user holds Datastore.Audit or Datastore.AllocateSpace on are listed.
        """
        return {
            storage["storage"]: _supported_formats(storage) for storage in self.api.nodes(node).storage.get(format=1)
        }

    @property
    def backup_jobs(self):
        if self._backup_jobs is None:
            self._backup_jobs = []
            for backup_job in self.api.cluster.backup.get():
                logging.debug("New backup job: %s", (str(backup_job)))
                self._backup_jobs.append(PVEBackupJob.from_api(backup_job))
        return self._backup_jobs


@dataclass
class StorageFormats:
    """The formats of the VM disk images a storage stores, and the one Proxmox writes when no format is asked or the
    asked one is not stored"""

    supported: set = field(default_factory=set)
    default: str = ""


def _supported_formats(storage):
    """The formats of a storage of nodes/{node}/storage?format=1: {"default": "raw", "supported": ["raw"]} in formats,
    [{"raw": 1}, "raw"] in format, the older form"""
    if storage.get("formats"):
        return StorageFormats(set(storage["formats"].get("supported", [])), storage["formats"].get("default", ""))
    if storage.get("format"):
        return StorageFormats(set(storage["format"][0]), storage["format"][1])
    return StorageFormats()


def _connection_error_message(host, timeout, auth, error):
    """Explain why the cluster can't be reached, or None when the error is not about reaching it"""
    # requests wraps the urllib3 error, whose reason is the readable part
    reason = getattr(error.args[0], "reason", error) if error.args else error
    user = auth.get("user", "")
    if "token_name" in auth:
        user = f"{user}!{auth['token_name']}"

    if isinstance(error, SSLError):
        return f"TLS error with {host}: {reason}"
    if isinstance(error, Timeout):
        return f"Connection to {host} timed out after {timeout}s"
    if isinstance(error, RequestsConnectionError):
        return f"Can't connect to {host}: {reason}"
    if isinstance(error, AuthenticationError) or (isinstance(error, ResourceException) and error.status_code == 401):
        return f"Authentication failed on {host} for {user}"
    return None
