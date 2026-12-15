import logging
import time
import sys
import re
import curses
import json
import subprocess

from collections import OrderedDict
from enum import Enum
from functools import cache

import click
import proxmoxer.core
import yaml
from proxmoxer.tools import Tasks

from humanize import naturalsize
from prettytable import PrettyTable, TableStyle
from requests.exceptions import ConnectionError as RequestsConnectionError, Timeout


def parse_pve_version(version):
    """Turn a Proxmox VE version string ("9.1", "9.2.4", "9.0~beta1") into a tuple of ints.

    Tuples compare component by component, so (9, 10) > (9, 2) and (10, 0) > (9, 1),
    unlike the float values of the same strings.
    """
    match = re.match(r"\d+(?:\.\d+)*", str(version).strip())
    if match is None:
        raise ValueError(f"Cannot parse Proxmox VE version {version!r}")
    return tuple(int(part) for part in match.group(0).split("."))


class Fonts:
    BLUE = "\033[94m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BOLD = "\033[1m"
    UNDERLINE = "\033[4m"
    END = "\033[0m"


class OutputFormats(Enum):
    TEXT = "text"
    JSON = "json"
    CSV = "csv"
    YAML = "yaml"
    MARKDOWN = "md"

    def __str__(self):
        return self.value


@cache
def terminal_support_colors():
    """Tell whether the terminal supports colors.

    Probing goes through curses.initscr() / endwin(), which writes terminal control
    sequences to stdout each time. The answer does not change during a run, so it is
    computed once per process: sanitycheck asks for it for every check and message.
    """
    try:
        _stdscr = curses.initscr()
        curses.start_color()
        if curses.has_colors():
            _num_colors = curses.color_pair(1)
            return curses.COLORS > 0
        return False
    except Exception:  # pylint: disable=broad-exception-caught
        return False
    finally:
        try:
            curses.endwin()
        except Exception:  # pylint: disable=broad-exception-caught
            pass


def terminal_support_utf_8():
    return sys.stdout.encoding.lower() == "utf-8"


NATURALSIZE_KEYS = [
    "mem",
    "allocatedmem",
    "maxmem",
    "disk",
    "allocateddisk",
    "maxdisk",
]


def render_output(table, columns=None, sortby=None, filters=None, output=OutputFormats.TEXT):
    if not columns:
        columns = []
    if not filters:
        filters = []

    if len(columns) == 0:
        columns = list(table[0].keys()) if table else []
    else:
        table = [as_row(item, columns) for item in table]

    x = prepare_prettytable(table, sortby, filters, columns)

    if sortby is not None:
        sortby = "sortby"

    if output in (OutputFormats.TEXT, OutputFormats.MARKDOWN):
        if output == OutputFormats.MARKDOWN:
            x.set_style(TableStyle.MARKDOWN)
        return x.get_string(sortby=sortby, fields=columns)
    if output == OutputFormats.CSV:
        return x.get_csv_string(sortby=sortby, fields=columns)
    if output in (OutputFormats.JSON, OutputFormats.YAML):
        json_string = x.get_json_string(sortby=sortby, fields=columns)
        data = json.loads(json_string)[1:]
        if output == OutputFormats.JSON:
            return json.dumps(data)
        return yaml.dump(data)

    return None


def prepare_prettytable(table, sortby, filters, columns=()):
    do_sort = sortby is not None

    x = PrettyTable()
    x.align = "l"
    # An empty table still has its header, from the columns
    keys = list(table[0].keys()) if table else list(columns)
    x.field_names = [*keys, "sortby"] if do_sort else keys

    for line in table:
        _normalize_values(line)
        # Sort on the raw sizes, not on their human readable form
        if do_sort:
            line["sortby"] = line[sortby]
        _humanize_sizes(line)

    table = [line for line in table if match_filters(line, filters)]

    for line in table:
        x.add_row(line.values())

    return x


def _normalize_values(line):
    for key in line:
        if isinstance(line[key], Enum):
            line[key] = str(line[key])
        # transform set to list as some output does not support it, sorted: the order of a set changes with the
        # hash seed of each process, a filter must select the same items in every run
        if isinstance(line[key], set):
            line[key] = sorted(line[key], key=str)


def _humanize_sizes(line):
    for key in NATURALSIZE_KEYS:
        if key in line:
            line[key] = naturalsize(line[key], binary=True)


def format_row(line):
    """Turn the values of a row into what the output displays, in place, and return it"""
    _normalize_values(line)
    _humanize_sizes(line)
    return line


def match_filters(line, filters):
    """Tell whether a formatted row matches every (column, regexp) filter.

    A filter is searched in the displayed value of its column (see format_row()), so a filter selects
    the same items in every command that takes one.
    """
    return all(re.search(regexp, str(line[column])) for column, regexp in filters)


def print_output(table, columns=None, sortby=None, filters=None, output=OutputFormats.TEXT):
    print(render_output(table, columns, sortby, filters, output))


def column_value(item, key):
    """Read a column of a dict, or of a model.

    A model is read through getattr(): some columns are not dataclass fields but computed attributes
    (the allocated counters of a node, the cpus of a VM), and its private attributes must stay out of the output.
    """
    return item[key] if isinstance(item, dict) else getattr(item, key)


def as_row(item, columns):
    """Turn a dict or a model into a table row, its columns first"""
    if isinstance(item, dict):
        return reorder_keys(item, columns)
    return {key: column_value(item, key) for key in columns}


def reorder_keys(input_d, keys):
    # Reorder keys from input dict
    output = OrderedDict()
    input_keys = input_d.keys()
    output_keys = keys + [item for item in input_keys if item not in keys]
    for key in output_keys:
        output[key] = input_d[key]
    return output


def print_taskstatus(task):
    columns = [
        "upid",
        "exitstatus",
        "node",
        "runningstatus",
        "type",
        "user",
        "starttime",
    ]
    print_output([task], columns)


# The HA manager handles a request (migration, start, stop) on its next round, every 10 s
HA_TASK_START_TIMEOUT = 120
HA_MIGRATION_SETTLE_TIMEOUT = 60

# The HA state a hastart / hastop request ends in, and the tasks the HA manager runs for it: it may start a VM again,
# or relocate it to another node, when a start fails
HA_POWER_STATES = {"hastart": "started", "hastop": "stopped"}
HA_POWER_TASK_TYPES = {"qmstart", "qmshutdown", "qmstop", "qmigrate"}
# The HA states that tell the HA manager took a hastart / hastop request and is carrying it out: no timeout applies
# then, its task may wait for the tasks running on the node
HA_POWER_PENDING_STATES = {
    "hastart": {"starting", "request_start", "request_start_balance", "migrate", "relocate", "recovery", "fence"},
    "hastop": {"request_stop", "stopping"},
}


def _ha_migration_upid(proxmox, upid):
    """Return the qmigrate task the HA manager runs for a hamigrate request, or None if it doesn't start one"""
    deadline = time.monotonic() + HA_TASK_START_TIMEOUT
    while time.monotonic() < deadline:
        ha_upid = find_ha_migration_upid(proxmox, upid)
        if ha_upid:
            return ha_upid
        time.sleep(2)
    return None


def find_ha_migration_upid(proxmox, upid):
    """The qmigrate task the HA manager started for the hamigrate request upid, None if it didn't start it yet"""
    request = Tasks.decode_upid(upid)
    for task in proxmox.api.cluster.tasks.get():
        if task["type"] == "qmigrate" and task.get("id") == request["id"] and task["starttime"] >= request["starttime"]:
            return task["upid"]
    return None


def find_ha_tasks(proxmox, upid, types):
    """The tasks of the given types the HA manager started for the VM of the request upid since it, in start order"""
    request = Tasks.decode_upid(upid)
    tasks = [
        task
        for task in proxmox.api.cluster.tasks.get()
        if task["type"] in types and task.get("id") == request["id"] and task["starttime"] >= request["starttime"]
    ]
    return [task["upid"] for task in sorted(tasks, key=lambda task: (task["starttime"], task["upid"]))]


def ha_service_state(proxmox, sid):
    """The state of the service sid in the HA manager, None when it doesn't list it"""
    services = [entry for entry in proxmox.api.cluster.ha.status.current.get() if entry.get("sid") == sid]
    return services[0].get("state") if services else None


def ha_migrating(proxmox, sid):
    """Tell whether the HA manager still reports the service sid in the migrate state"""
    return ha_service_state(proxmox, sid) == "migrate"


def _follow_ha_migration(proxmox, task, follow, wait, exit_if_lost):
    """A VM managed by HA is not migrated by a hamigrate task: it only asks the HA manager to do it in a task of its own.
    Return the task that actually migrated the VM, the given task otherwise. When the HA manager didn't start it, exit 1,
    or return None if exit_if_lost is False."""
    if task.type != "hamigrate" or not exitstatus_ok(task.exitstatus) or not (follow or wait):
        return task
    ha_upid = _ha_migration_upid(proxmox, task.upid)
    if ha_upid is None:
        logging.error("The HA manager didn't start the migration requested by %s", task.upid)
        if exit_if_lost:
            sys.exit(1)
        return None
    logging.info("Following the migration run by the HA manager: %s", ha_upid)
    ha_task = print_task(proxmox, ha_upid, follow, wait, exit_if_lost)
    _wait_ha_settled(proxmox, f"vm:{Tasks.decode_upid(task.upid)['id']}")
    return ha_task


def _wait_ha_settled(proxmox, sid):
    """The HA manager records the end of a migration on its next round only, and ignores new requests for the service
    until then: a request to migrate it back would be dropped as 'already on target node'"""
    deadline = time.monotonic() + HA_MIGRATION_SETTLE_TIMEOUT
    while time.monotonic() < deadline:
        if not ha_migrating(proxmox, sid):
            return
        time.sleep(2)
    logging.warning("The HA manager still reports %s as migrating", sid)


def _get_task(proxmox, upid):
    task = proxmox.get_task(upid)
    logging.debug("Task: %s", task)
    if task is None:
        logging.error("Task %s not found", upid)
        sys.exit(1)
    return task


def _follow_log(task):
    """Print the log of a running task as it goes, until it ends"""
    print_taskstatus(task)
    lastline = 0
    print("log output, follow mode")
    while task.running():
        task.refresh()
        # The log of a task whose status is gone is gone too
        if task.unknown() or task.vanished():
            break
        log = task.log(limit=0, start=lastline)
        logging.debug("Task Log: %s", log)
        for line in log:
            print(str(line["t"]))
            if line["n"] > lastline:
                lastline = line["n"]
        time.sleep(1)


def _wait_end(task):
    """Wait for the end of a running task, printing a dot each second"""
    print_taskstatus(task)
    while task.running():
        task.refresh()
        print(".", end="")
        sys.stdout.flush()
        time.sleep(1)
    print("")


def print_task(proxmox, upid, follow=False, wait=False, exit_if_lost=True):
    """Print a task, follow its log or wait for its end. A task whose node can't be reached makes it exit 1, unless
    exit_if_lost is False: the task is then returned with the UNKNOWN status, for the caller to go on. So does a VM
    migration the HA manager didn't start, None is then returned"""
    task = _get_task(proxmox, upid)
    # Vanished tasks don't have any more information available in the API, and the log is read from the node
    if task.vanished() or task.unknown() or not proxmox.is_node_online(task.node):
        print_taskstatus(task)
        if task.unknown() and (follow or wait):
            logging.error("Can't wait for task %s, node %s can't be reached", upid, task.node)
            if exit_if_lost:
                sys.exit(1)
        return task

    log = task.log(limit=0)
    logging.debug("Task Log: %s", log)

    if task.running():
        if follow:
            _follow_log(task)
        elif wait:
            _wait_end(task)
    elif not wait:
        print(task.decode_log())

    print_taskstatus(task)
    if task.unknown():
        logging.error("Lost track of task %s, node %s can't be reached anymore", upid, task.node)
        if exit_if_lost:
            sys.exit(1)
        return task
    return _follow_ha_migration(proxmox, task, follow, wait, exit_if_lost)


def exit_if_task_failed(task, follow=False, wait=False):
    """Exit in error when a task followed or waited for failed.

    Without follow or wait the task is usually still running and its result is not known yet, it is not checked.
    """
    if (follow or wait) and task.failed():
        logging.error("Task %s failed: %s", task.upid, task.exitstatus)
        sys.exit(1)


def confirm(force=False):
    """Ask the user to confirm before running a destructive action.

    Returns True when the action is confirmed, either interactively or because force is set.
    Returns False when the user declines, the caller is expected to abort.
    """
    if force:
        return True

    confirmation = click.confirm("Confirm")
    logging.debug("Confirmation input: %s", confirmation)
    if not confirmation:
        logging.error("Aborting")
        return False

    return True


# Errors of an API call proxied to a node, the ones node_unreachable() can tell about
NODE_ERRORS = (proxmoxer.core.ResourceException, RequestsConnectionError, Timeout)


def exitstatus_ok(exitstatus):
    """A task that ends with warnings succeeded: Proxmox reports it as "WARNINGS: <count>" instead of "OK",
    as in PVE::Tools::upid_status_is_error()"""
    return exitstatus == "OK" or re.fullmatch(r"WARNINGS: \d+", exitstatus or "") is not None


def node_unreachable(error):
    """The API answers 595 when it can't reach the node, a network partition can also make the request fail"""
    if isinstance(error, proxmoxer.core.ResourceException):
        return error.status_code == 595
    return isinstance(error, (RequestsConnectionError, Timeout))


def defaulter(resource: dict, keys, default):
    for k in keys:
        if k not in resource.keys():
            resource[k] = default
    return resource


def _execute_command(cmd):
    return subprocess.run(cmd, shell=True, check=True, capture_output=True, text=True).stdout.rstrip()


SECRET_KEYS = ["password", "token_value"]


def redact_secrets(value):
    """Return a copy of a configuration value that is safe to log, with its secrets masked"""
    if isinstance(value, dict):
        return {k: "***" if k in SECRET_KEYS and v is not None else redact_secrets(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_secrets(v) for v in value]
    return value


def run_auth_commands(clusterconfig):
    auth = {}
    regex = r"^\$\((.*)\)$"

    keys = ["user", "password", "token_name", "token_value"]

    if clusterconfig["proxy_certificate"] is not None:
        if isinstance(clusterconfig.get("proxy_certificate"), str):
            keys.append("proxy_certificate")
        else:
            auth["proxy_certificate"] = clusterconfig["proxy_certificate"]

    for key in keys:
        value = clusterconfig.get(key)
        if value is not None:
            result = re.match(regex, value)
            if result:
                try:
                    value = _execute_command(result.group(1))
                except subprocess.CalledProcessError as e:
                    message = f"Auth: the command for {key} failed with exit status {e.returncode}"
                    if e.stderr.strip():
                        message += f": {e.stderr.strip()}"
                    logging.error(message)
                    sys.exit(1)
            auth[key] = value

    if "proxy_certificate" in auth and isinstance(auth["proxy_certificate"], str):
        proxy_certificate = json.loads(auth["proxy_certificate"])
        auth["proxy_certificate"] = {
            "cert": proxy_certificate.get("cert"),
            "key": proxy_certificate.get("key"),
        }

    if "proxy_certificate" in auth:
        auth["cert"] = (auth["proxy_certificate"]["cert"], auth["proxy_certificate"]["key"])
        del auth["proxy_certificate"]

    logging.debug("Auth: %s", redact_secrets(auth))
    # check for "incompatible" auth options
    if "password" in auth and ("token_name" in auth or "token_value" in auth):
        logging.error("Auth: cannot use both password and token options together.")
        sys.exit(1)
    if "token_name" in auth and "token_value" not in auth:
        logging.error("Auth: token-name requires token-value option.")
        sys.exit(1)

    return auth
