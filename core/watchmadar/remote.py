"""Everything the dashboard runs on the cluster's login node.

All commands are read-only. One refresh is a single SSH round trip: the probe
starts the Slurm queries in parallel on the login node, writes each answer to
a temporary file, then prints them one after another between ``__MADAR_*__``
marker lines, which :func:`split_sections` takes apart again. Keeping the
shell text in one place makes it easy to review what touches the cluster.
"""

from __future__ import annotations


# The login name drives every "is this mine" decision, so try several sources
# and always terminate the line: a bare `id -un` that prints nothing would
# otherwise glue the next marker onto the USER| line.
USER_PROBE_COMMAND = (
    r'''madar_u=$(id -un 2>/dev/null); [ -n "$madar_u" ] || madar_u=$(whoami 2>/dev/null); '''
    r'''[ -n "$madar_u" ] || madar_u=${USER:-$LOGNAME}; printf 'USER|%s\n' "$madar_u"; '''
)

TEST_COMMAND = (
    USER_PROBE_COMMAND +
    r'''printf 'HOST|%s\n' "$(hostname 2>/dev/null)"; '''
    r'''if command -v squeue >/dev/null 2>&1; then echo 'SLURM|yes'; else echo 'SLURM|no'; fi'''
)

# Sizes of the top-level entries of $HOME, each scan capped at 35 s, run in the background.
DU_COMMAND = r'''printf 'HOME_PATH|'; printf '%s\n' "$HOME"; printf 'HOME_DIRS|\n'; for d in "$HOME"/.[!.]* "$HOME"/*; do [ -e "$d" ] && [ ! -L "$d" ] && (timeout 35 du -sk -x "$d" 2>/dev/null &); done; wait; true'''


def build_probe_command(need_static: bool, need_init_fs: bool) -> str:
    """The shell text of one refresh.

    ``need_static`` adds the slow-changing partition, priority-config and QoS
    queries; ``need_init_fs`` adds the one-time $HOME / project storage probe.
    """
    # Run independent Slurm queries in parallel inside a single SSH round-trip.
    parts = [
        r'''madar_u=$(id -un 2>/dev/null); [ -n "$madar_u" ] || madar_u=$(whoami 2>/dev/null); '''
        r'''[ -n "$madar_u" ] || madar_u=${USER:-$LOGNAME}; '''
        r'''madar_d=$(mktemp -d /tmp/madar.XXXXXX 2>/dev/null || mktemp -d); '''
        r'''trap 'rm -rf "$madar_d"' EXIT INT TERM; '''
        r'''scontrol show node -o 2>/dev/null >"$madar_d/nodes" & '''
        r'''squeue -h -p gpu,interactive -o "%i|%j|%u|%P|%b|%M|%T|%N|%r|%Q|%a|%q|%l" 2>/dev/null >"$madar_d/queue" & '''
        r'''sprio -h -p gpu,interactive -o "%i|%Y|%A|%F|%J|%P|%Q|%N|%a|%f" 2>/dev/null >"$madar_d/sprio" & '''
        r'''sshare -a -P -l 2>/dev/null >"$madar_d/sshare" & '''
        r'''sacctmgr -nP show assoc user="$madar_u" format=QOS 2>/dev/null >"$madar_d/myqos" & '''
        r'''squeue -h -u "$madar_u" -o "%q|%T" 2>/dev/null >"$madar_d/myjobs" & '''
        r'''(sacctmgr -nP show assoc format=Account,User,ParentName,GrpJobs,GrpSubmit,MaxJobs,MaxSubmit 2>/dev/null '''
        r'''| awk -F'|' -v u="$madar_u" '$2=="" || $2==u' >"$madar_d/assoc") & '''
    ]
    if need_static:
        parts.append(
            r'''scontrol show partition -o 2>/dev/null >"$madar_d/partitions" & '''
            r'''(scontrol show config 2>/dev/null | grep -E "^(Priority|FairShare|SchedulerType|PreemptMode|AccountingStorageEnforce)" >"$madar_d/prio_cfg") & '''
            r'''sacctmgr -nP show qos format=Name,Priority,MaxWall,MaxJobsPU,MaxSubmitPU 2>/dev/null >"$madar_d/qos" & '''
        )
    if need_init_fs:
        parts.append(
            r'''(printf 'USER|%s\n' "$madar_u"; '''
            r'''printf 'HOME_PATH|'; printf '%s\n' "$HOME"; printf 'DF_HOME|'; df -Pk -T "$HOME" 2>/dev/null | tail -1; '''
            r'''printf '\nDF_PROJECT|'; df -Pk -T /dpc 2>/dev/null | tail -1; printf '\n'; '''
            r'''for madar_a in $(sacctmgr -nP show assoc user="$madar_u" format=Account 2>/dev/null | sort -u); do '''
            r'''[ -d "/dpc/$madar_a" ] && printf 'PROJECT_DIR|/dpc/%s\n' "$madar_a"; done) >"$madar_d/storage" 2>/dev/null & '''
        )

    parts.append(
        r'''wait; '''
        r'''printf '__MADAR_NODES__\n'; cat "$madar_d/nodes" 2>/dev/null; '''
        r'''printf '__MADAR_QUEUE__\n'; cat "$madar_d/queue" 2>/dev/null; '''
        r'''printf '__MADAR_SPRIO__\n'; cat "$madar_d/sprio" 2>/dev/null; '''
        r'''printf '__MADAR_SSHARE__\n'; cat "$madar_d/sshare" 2>/dev/null; '''
        r'''printf '__MADAR_MYQOS__\n'; cat "$madar_d/myqos" 2>/dev/null; '''
        r'''printf '__MADAR_MYJOBS__\n'; cat "$madar_d/myjobs" 2>/dev/null; '''
        r'''printf '__MADAR_ASSOC__\n'; cat "$madar_d/assoc" 2>/dev/null'''
    )
    if need_static:
        parts.append(
            r'''; printf '__MADAR_PARTITIONS__\n'; cat "$madar_d/partitions" 2>/dev/null; '''
            r'''printf '__MADAR_PRIO_CFG__\n'; cat "$madar_d/prio_cfg" 2>/dev/null; '''
            r'''printf '__MADAR_QOS__\n'; cat "$madar_d/qos" 2>/dev/null'''
        )
    if need_init_fs:
        parts.append(r'''; printf '__MADAR_STORAGE__\n'; cat "$madar_d/storage" 2>/dev/null''')
    parts.append("; true")
    probe_command = "".join(parts)
    return probe_command


def split_sections(raw: str) -> dict[str, list[str]]:
    """Split the probe's output at its marker lines into lists of lines."""
    sections = {
        "partitions": [], "nodes": [], "queue": [], "sprio": [], "sshare": [], "prio_cfg": [],
        "qos": [], "my_qos": [], "my_jobs": [], "assoc": [], "storage": [],
    }
    marker_map = {
        "__MADAR_PARTITIONS__": "partitions",
        "__MADAR_NODES__": "nodes",
        "__MADAR_QUEUE__": "queue",
        "__MADAR_SPRIO__": "sprio",
        "__MADAR_SSHARE__": "sshare",
        "__MADAR_PRIO_CFG__": "prio_cfg",
        "__MADAR_QOS__": "qos",
        "__MADAR_MYQOS__": "my_qos",
        "__MADAR_MYJOBS__": "my_jobs",
        "__MADAR_ASSOC__": "assoc",
        "__MADAR_STORAGE__": "storage",
    }
    current = None
    for line in raw.splitlines():
        marker = marker_map.get(line.strip())
        if marker:
            current = marker
            continue
        if current:
            sections[current].append(line)
    return sections
