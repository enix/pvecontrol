import re
import logging
import click

from pvecontrol.utils import column_value, print_output
from pvecontrol.models.cluster import PVECluster


class RegexpType(click.ParamType):
    name = "regexp"

    def convert(self, value, param, ctx):
        if isinstance(value, re.Pattern):
            return value
        try:
            return re.compile(value)
        except re.error as e:
            self.fail(f"invalid regular expression: '{value}' ({e})", param, ctx)


def filter_option(columns, *param_decls, help_text):
    """A repeatable option taking a column name and a regular expression"""
    return click.option(
        *param_decls,
        type=(click.Choice(columns), RegexpType()),
        metavar="COLUMN REGEXP",
        multiple=True,
        help=help_text,
    )


def with_table_options(columns, default_sort):
    def check_cols(cols):
        res = []
        for col in cols.split(","):
            if col in columns:
                res.append(col)
            else:
                logging.warning("Column (%s) doesn't exist, will be ignored...", col)
        return res

    def _add_options(func):
        func = click.option(
            "--columns",
            type=str,
            metavar="COLUMNS",
            default=",".join(columns),
            help="Comma-separated list of columns",
            callback=lambda *v: check_cols(v[2]),
        )(func)
        func = filter_option(
            columns, "--filter", "filters", help_text="Regex to filter items (can be set multiple times)"
        )(func)
        func = click.option(
            "--sort-by",
            type=click.Choice(columns),
            default=default_sort,
            show_default=True,
            help="Key used to sort items",
        )(func)
        return func

    return _add_options


def task_related_command(func):
    func = click.option("-w", "--wait", is_flag=True, help="Wait task end")(func)
    func = click.option("-f", "--follow", is_flag=True, help="Follow task log output")(func)
    return func


def _deprecated_wait(_ctx, _param, value):
    if value:
        logging.warning("--wait is the default, the option is deprecated and will be removed")
    return value


def batch_option(tasks, help_text=""):
    """The number of tasks run at once by the commands that start several, each one waited for"""
    return click.option(
        "-b",
        "--batch",
        type=click.IntRange(min=1),
        default=1,
        show_default=True,
        metavar="N",
        help=f"Number of {tasks} running at once, each one waited for: Proxmox has no queue, the {tasks} started "
        f"at once all run in parallel{help_text}",
    )


def check_batch_follow(batch, follow):
    """The logs of several tasks running at once would interleave"""
    if follow and batch > 1:
        raise click.UsageError("--follow can't be used with --batch above 1")


def _waited_tasks_options(func, tasks, batch_help):
    """--batch, the deprecated --wait and --follow of the commands that wait for each of their tasks"""
    func = batch_option(tasks, batch_help)(func)
    func = click.option(
        "-w", "--wait", is_flag=True, hidden=True, expose_value=False, callback=_deprecated_wait, help="Deprecated"
    )(func)
    task = tasks.rstrip("s")
    return click.option("-f", "--follow", is_flag=True, help=f"Follow the log of each {task}, with --batch 1")(func)


def migration_related_command(func):
    func = click.option("--force", is_flag=True, help="Do not ask for confirmation before migrating")(func)
    func = click.option(
        "--dry-run",
        is_flag=True,
        help="Dry run, run the Proxmox migration precheck of each VM but do not execute the migrations",
    )(func)
    func = click.option("--online", is_flag=True, default=False, help="Perform an online migration")(func)
    return _waited_tasks_options(
        func,
        "migrations",
        ". The HA manager runs at most max_workers (datacenter.cfg, 4 by default) tasks at once on a node: a migration "
        "of a VM managed by HA that it doesn't start within 120 s fails",
    )


def power_related_command(action):
    """The options of vm start, vm shutdown and vm stop, action being start, shutdown or stop"""

    def _add_options(func):
        func = click.option("--force", is_flag=True, help=f"Do not ask for confirmation before the {action}s")(func)
        func = click.option("--dry-run", is_flag=True, help=f"Dry run, only show the VMs to {action}")(func)
        return _waited_tasks_options(
            func,
            f"{action}s",
            ". The HA manager runs at most max_workers (datacenter.cfg, 4 by default) tasks at once on a node",
        )

    return _add_options


def target_option(metavar, help_text):
    """The targets of an evacuation or a migration, names or glob patterns, shared by node evacuate, storage evacuate
    and vm migrate"""
    return click.option("-t", "--target", metavar=metavar, multiple=True, help=help_text)


node_target_option = target_option(
    "NODE",
    "Target node, a name or a glob pattern (can be set multiple times, every other online node by default)",
)


def vm_filter_options(columns, action):
    """--filter and --exclude, which select the VMs to act on among those given, shared by node evacuate, vm migrate,
    vm start, vm shutdown and vm stop"""

    def _add_options(func):
        func = filter_option(
            columns,
            "--exclude",
            "excludes",
            help_text="Leave out the VMs whose column matches the regex (can be set multiple times)",
        )(func)
        return filter_option(
            columns,
            "--filter",
            "filters",
            help_text=f"Only {action} the VMs whose column matches the regex, as vm list --filter (can be set "
            "multiple times)",
        )(func)

    return _add_options


def vm_selection_options(columns):
    """The options that select the VMs to migrate among those given, shared by node evacuate and vm migrate"""

    def _add_options(func):
        func = vm_filter_options(columns, "migrate")(func)
        return click.option("--no-skip-stopped", is_flag=True, help="Don't skip VMs that are stopped")(func)

    return _add_options


class VmidRangeType(click.ParamType):
    """A VMID, or an inclusive range of VMIDs FIRST-LAST, converted to a (first, last) pair, last None for a VMID"""

    name = "vmid"

    def convert(self, value, param, ctx):
        if isinstance(value, tuple):
            return value
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", str(value).strip())
        if not match:
            self.fail(f"'{value}' is neither a VMID nor a range of VMIDs FIRST-LAST", param, ctx)
        first = int(match.group(1))
        last = int(match.group(2)) if match.group(2) is not None else None
        if last is not None and first > last:
            self.fail(f"invalid range '{value}': {first} is greater than {last}", param, ctx)
        return (first, last)


class ResourceGroup(click.Group):
    def __init__(self, name, columns, default_sort, list_callback, *args, **kwargs):
        kwargs["help"] = f"{name[0].upper()+name[1:]} related commands"
        super().__init__(*args, **kwargs)
        add_list_resource_command(name, self, columns, default_sort, list_callback)


def add_list_resource_command(
    resource_name, root_cmd, default_columns, default_sort, list_callback, command_name="list"
):
    @root_cmd.command(command_name, help=f"List {resource_name}s in the cluster")
    @with_table_options(default_columns, default_sort)
    @click.pass_context
    def _(ctx, sort_by, columns, filters):
        proxmox = PVECluster.create_from_config(ctx.obj["args"].cluster)
        output = ctx.obj["args"].output

        data = list_callback(proxmox)
        data = [{key: column_value(item, key) for key in default_columns} for item in data]

        print_output(data, columns=columns, sortby=sort_by, filters=filters, output=output)
