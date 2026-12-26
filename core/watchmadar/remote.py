"""Everything the dashboard runs on the cluster's login node.

All commands are read-only. One refresh is a single SSH round trip: the probe
starts the Slurm queries in parallel on the login node, writes each answer to
a temporary file, then prints them one after another between ``__MADAR_*__``
marker lines, which :func:`split_sections` takes apart again. Keeping the
shell text in one place makes it easy to review what touches the cluster.
"""

from __future__ import annotations

import re
import shlex

from .slurm import is_valid_job_id
from .storage import normalize_project_scan_path

SACCT_FORMAT = (
    "JobID,JobName,Account,Partition,QOS,State,ExitCode,Elapsed,ElapsedRaw,"
    "Timelimit,ReqMem,AllocCPUS,AllocNodes,AllocTRES,MaxRSS,TotalCPU,Start,End,NodeList,WorkDir"
)
SACCT_FORMAT_FALLBACK = (
    "JobID,JobName,Account,Partition,QOS,State,ExitCode,Elapsed,ElapsedRaw,"
    "Timelimit,ReqMem,AllocCPUS,AllocNodes,AllocTRES,MaxRSS,TotalCPU,Start,End,NodeList"
)
# What the notifications need; the job name is last because it may contain "|".
RECENT_JOBS_FORMAT = "JobID,State,ExitCode,Elapsed,AllocCPUS,AllocTRES,MaxRSS,NodeList,JobName"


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

# Sizes of the top-level entries of $HOME, bounded to 12 concurrent NFS walks
# with a 120 s cap per entry; timed-out entries emit TIMEOUT\t<path> instead
# of disappearing silently.
DU_COMMAND = (
    r'''printf 'HOME_PATH|'; printf '%s\n' "$HOME"; printf 'HOME_DIRS|\n'; '''
    r'''madar_n=0; for d in "$HOME"/.[!.]* "$HOME"/*; do '''
    r'''[ -e "$d" ] && [ ! -L "$d" ] || continue; '''
    r'''(madar_out=$(timeout 120 du -sk -x "$d" 2>/dev/null); madar_rc=$?; '''
    r'''if [ -n "$madar_out" ]; then printf '%s\n' "$madar_out"; '''
    r'''elif [ "$madar_rc" -eq 124 ] || [ "$madar_rc" -eq 137 ] || [ "$madar_rc" -eq 143 ]; then printf 'TIMEOUT\t%s\n' "$d"; fi) & '''
    r'''madar_n=$((madar_n + 1)); if [ "$madar_n" -ge 12 ]; then wait; madar_n=0; fi; '''
    r'''done; wait; true'''
)

# Official Madar (and legacy AlMesbar) login quota banner script, which reads
# OceanStor user + project quotas from the cluster exporter in <0.2 s.
QUOTA_COMMAND = (
    r'''(for madar_q in /apps/rc_util/admin_tools/scripts/user_disk_usage.sh /apps/rc_util/script/user_disk_usage.sh; do '''
    r'''if [ -x "$madar_q" ]; then timeout 5 "$madar_q" 2>/dev/null; break; fi; done)'''
)


def build_project_du_command(target_path: str) -> str:
    """Read-only ``du`` scan of a user-configured directory under ``/dpc``.

    Bounded to 6 concurrent walks with a 120 s cap per entry so shared
    project storage metadata servers are not overloaded.
    """
    norm = normalize_project_scan_path(target_path)
    if not norm:
        raise ValueError(f"invalid project scan path: {target_path!r}")
    quoted = shlex.quote(norm)
    return (
        f"madar_p={quoted}; "
        r'''printf 'USER_PATH|%s\n' "$madar_p"; '''
        r'''if [ ! -d "$madar_p" ]; then printf 'EXISTS|no\n'; '''
        r'''elif [ ! -r "$madar_p" ] || [ ! -x "$madar_p" ]; then printf 'EXISTS|unreadable\n'; '''
        r'''else printf 'EXISTS|yes\nUSER_DIRS|\n'; '''
        r'''madar_n=0; for d in "$madar_p"/.[!.]* "$madar_p"/*; do '''
        r'''[ -e "$d" ] && [ ! -L "$d" ] || continue; '''
        r'''(madar_out=$(timeout 120 du -sk -x "$d" 2>/dev/null); madar_rc=$?; '''
        r'''if [ -n "$madar_out" ]; then printf '%s\n' "$madar_out"; '''
        r'''elif [ "$madar_rc" -eq 124 ] || [ "$madar_rc" -eq 137 ] || [ "$madar_rc" -eq 143 ]; then printf 'TIMEOUT\t%s\n' "$d"; fi) & '''
        r'''madar_n=$((madar_n + 1)); if [ "$madar_n" -ge 6 ]; then wait; madar_n=0; fi; '''
        r'''done; wait; fi; true'''
    )


def _own_jobs_listing(selection: str) -> str:
    """Shell text that lists the user's own jobs for :func:`watchmadar.slurm.parse_recent_jobs`.

    Of the job steps only those that ran out of memory are kept, because their
    job itself may just say FAILED. The last line tells an empty answer from a
    failed query. SLURM_BITSTR_LEN=0 keeps long array task lists complete. The
    query takes well under a second; the time limit keeps a stuck accounting
    database from holding up the whole refresh.
    """
    return (
        f'madar_r=$(SLURM_BITSTR_LEN=0 timeout 5 sacct -u "$madar_u" {selection} -n -P --format={RECENT_JOBS_FORMAT} 2>/dev/null) '
        r'''&& { printf '%s\n' "$madar_r" | awk -F'|' '$1 !~ /\./ || $2 ~ /^OUT_OF_ME/'; echo 'SACCT|ok'; }'''
    )


def build_probe_command(
    need_static: bool,
    need_init_fs: bool,
    need_quota: bool | None = None,
    need_recent_jobs: bool = False,
) -> str:
    """The shell text of one refresh.

    ``need_static`` adds the slow-changing partition, priority-config and QoS
    queries; ``need_init_fs`` adds the one-time $HOME / project storage probe;
    ``need_quota`` runs the cluster's fast user/project quota banner script
    (defaults to ``need_init_fs`` when omitted); ``need_recent_jobs`` lists the
    user's own jobs of the last day, for the start and end notifications.
    """
    if need_quota is None:
        need_quota = need_init_fs
    # Run independent Slurm queries in parallel inside a single SSH round-trip.
    # squeue and sprio list every partition the user can see; the collector tells
    # GPU from CPU partitions by their nodes, so no partition name is fixed here.
    parts = [
        r'''madar_u=$(id -un 2>/dev/null); [ -n "$madar_u" ] || madar_u=$(whoami 2>/dev/null); '''
        r'''[ -n "$madar_u" ] || madar_u=${USER:-$LOGNAME}; '''
        r'''madar_d=$(mktemp -d /tmp/madar.XXXXXX 2>/dev/null || mktemp -d); '''
        r'''trap 'rm -rf "$madar_d"' EXIT INT TERM; '''
        r'''scontrol show node -o 2>/dev/null >"$madar_d/nodes" & '''
        r'''squeue -h -o "%i|%j|%u|%P|%b|%M|%T|%N|%r|%Q|%a|%q|%l|%D|%C" 2>/dev/null >"$madar_d/queue" & '''
        r'''sprio -h -o "%i|%Y|%A|%F|%J|%P|%Q|%N|%a|%f" 2>/dev/null >"$madar_d/sprio" & '''
        r'''sshare -a -P -l 2>/dev/null >"$madar_d/sshare" & '''
        r'''squeue -h -u "$madar_u" -o "%q|%T" 2>/dev/null >"$madar_d/myjobs" & '''
    ]
    if need_static:
        parts.append(
            r'''sacctmgr -nP show assoc user="$madar_u" format=QOS 2>/dev/null >"$madar_d/myqos" & '''
            r'''(sacctmgr -nP show assoc format=Account,User,ParentName,GrpJobs,GrpSubmit,MaxJobs,MaxSubmit 2>/dev/null '''
            r'''| awk -F'|' -v u="$madar_u" '$2=="" || $2==u' >"$madar_d/assoc") & '''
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
    if need_quota:
        parts.append(QUOTA_COMMAND + r''' >"$madar_d/quota" 2>/dev/null & ''')
    if need_recent_jobs:
        parts.append(f'({_own_jobs_listing("-S now-1days")}) >"$madar_d/recent" & ')

    parts.append(
        r'''wait; '''
        r'''printf '__MADAR_NODES__\n'; cat "$madar_d/nodes" 2>/dev/null; '''
        r'''printf '__MADAR_QUEUE__\n'; cat "$madar_d/queue" 2>/dev/null; '''
        r'''printf '__MADAR_SPRIO__\n'; cat "$madar_d/sprio" 2>/dev/null; '''
        r'''printf '__MADAR_SSHARE__\n'; cat "$madar_d/sshare" 2>/dev/null; '''
        r'''printf '__MADAR_MYJOBS__\n'; cat "$madar_d/myjobs" 2>/dev/null'''
    )
    if need_static:
        parts.append(
            r'''; printf '__MADAR_MYQOS__\n'; cat "$madar_d/myqos" 2>/dev/null; '''
            r'''printf '__MADAR_ASSOC__\n'; cat "$madar_d/assoc" 2>/dev/null; '''
            r'''printf '__MADAR_PARTITIONS__\n'; cat "$madar_d/partitions" 2>/dev/null; '''
            r'''printf '__MADAR_PRIO_CFG__\n'; cat "$madar_d/prio_cfg" 2>/dev/null; '''
            r'''printf '__MADAR_QOS__\n'; cat "$madar_d/qos" 2>/dev/null'''
        )
    if need_init_fs:
        parts.append(r'''; printf '__MADAR_STORAGE__\n'; cat "$madar_d/storage" 2>/dev/null''')
    if need_quota:
        parts.append(r'''; printf '__MADAR_QUOTA__\n'; cat "$madar_d/quota" 2>/dev/null''')
    if need_recent_jobs:
        parts.append(r'''; printf '__MADAR_RECENT__\n'; cat "$madar_d/recent" 2>/dev/null''')
    parts.append("; true")
    probe_command = "".join(parts)
    return probe_command


def split_sections(raw: str) -> dict[str, list[str]]:
    """Split the probe's output at its marker lines into lists of lines."""
    sections = {
        "partitions": [], "nodes": [], "queue": [], "sprio": [], "sshare": [], "prio_cfg": [],
        "qos": [], "my_qos": [], "my_jobs": [], "assoc": [], "storage": [], "quota": [], "recent_jobs": [],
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
        "__MADAR_QUOTA__": "quota",
        "__MADAR_RECENT__": "recent_jobs",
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


def build_sacct_history_command(days: int = 7) -> str:
    """Read-only ``sacct`` query for the current user's jobs over the last ``days`` days."""
    clamped_days = max(1, min(int(days), 30))
    return (
        USER_PROBE_COMMAND
        + r'''printf '__MADAR_SACCT__\n'; '''
        + f'sacct -u "$madar_u" -S "now-{clamped_days}days" -n -P --format={SACCT_FORMAT} 2>/dev/null '
        + f'|| sacct -u "$madar_u" -S "now-{clamped_days}days" -n -P --format={SACCT_FORMAT_FALLBACK} 2>/dev/null; '
        + "true"
    )


def build_own_jobs_command(job_ids: list[str]) -> str:
    """Read-only ``sacct`` query for some of the user's own jobs, however old; arrays with all their tasks."""
    if not job_ids or not all(re.fullmatch(r"[0-9]+", job_id) for job_id in job_ids):
        raise ValueError(f"invalid job ids: {job_ids!r}")
    return USER_PROBE_COMMAND + _own_jobs_listing(f"-j {','.join(job_ids)}") + "; true"


def build_job_inspect_command(job_id: str, max_bytes: int = 65536) -> str:
    """Read-only single-SSH-round-trip metadata & log tail probe for one of the user's own jobs."""
    norm_id = (job_id or "").strip()
    if not is_valid_job_id(norm_id):
        raise ValueError(f"invalid job id: {job_id!r}")
    cap = max(4096, min(int(max_bytes), 262144))
    quoted_id = shlex.quote(norm_id)
    return (
        f"madar_jid={quoted_id}; "
        + USER_PROBE_COMMAND
        + r'''madar_u_short=${madar_u%%@*}; '''
        r'''madar_d=$(mktemp -d /tmp/madar.XXXXXX 2>/dev/null || mktemp -d); '''
        r'''trap 'rm -rf "$madar_d"' EXIT INT TERM; '''
        # Only a record counts: for an ended task of an unfinished array, scontrol
        # says "Job 4815800_1 not found" on stdout, which is not another user's job.
        r'''scontrol show job -o "$madar_jid" 2>/dev/null | grep '^JobId=' >"$madar_d/scontrol" & '''
        + f'(sacct -j "$madar_jid" -u "$madar_u" -n -P --format={SACCT_FORMAT} 2>/dev/null '
        + f'|| sacct -j "$madar_jid" -u "$madar_u" -n -P --format={SACCT_FORMAT_FALLBACK} 2>/dev/null) >"$madar_d/sacct" & '
        + r'''sacct -j "$madar_jid" -u "$madar_u" -n -P --format=JobID,StdOut,StdErr,SubmitLine 2>/dev/null >"$madar_d/sacct_ext" & '''
        r'''wait; '''
        r'''madar_sc=$(head -n 1 "$madar_d/scontrol" 2>/dev/null); '''
        r'''madar_forbid=no; '''
        r'''if [ -n "$madar_sc" ]; then '''
        r'''case " $madar_sc " in '''
        r'''*" UserId=$madar_u("*|*" UserId=$madar_u "*|*" UserId=$madar_u_short("*|*" UserId=$madar_u_short "*) ;; '''
        r'''*) madar_forbid=yes ;; '''
        r'''esac; fi; '''
        r'''printf '__MADAR_JMETA__\nUSER|%s\nFORBIDDEN|%s\n' "$madar_u" "$madar_forbid"; '''
        r'''if [ "$madar_forbid" = "yes" ]; then exit 0; fi; '''
        r'''printf '__MADAR_SCONTROL__\n'; cat "$madar_d/scontrol" 2>/dev/null; '''
        r'''printf '\n__MADAR_SACCT__\n'; cat "$madar_d/sacct" 2>/dev/null; '''
        r'''printf '\n__MADAR_SACCT_EXT__\n'; cat "$madar_d/sacct_ext" 2>/dev/null; '''
        r'''awk -v jid="$madar_jid" -v usr="$madar_u_short" '
function rep(s, tok, val,    p) {
  while ((p = index(s, tok)) > 0) s = substr(s, 1, p - 1) val substr(s, p + length(tok))
  return s
}
FILENAME == ARGV[1] {
  for (i = 1; i <= NF; i++) {
    if (index($i, "StdOut=") == 1) out = substr($i, 8)
    else if (index($i, "StdErr=") == 1) err = substr($i, 8)
    else if (index($i, "WorkDir=") == 1) wd = substr($i, 9)
    else if (index($i, "JobName=") == 1) jn = substr($i, 9)
  }
  next
}
FILENAME == ARGV[2] {
  n = split($0, f, "|")
  if (f[1] == jid) {
    if (jn == "" && n >= 2) jn = f[2]
    if (wd == "" && n >= 20) wd = f[20]
  }
  next
}
FILENAME == ARGV[3] {
  n = split($0, f, "|")
  if (f[1] == jid) {
    if (out == "" && n >= 2) out = f[2]
    if (err == "" && n >= 3) err = f[3]
  }
  next
}
END {
  us = index(jid, "_")
  ajid = (us > 0) ? substr(jid, 1, us - 1) : jid
  atid = (us > 0) ? substr(jid, us + 1) : "0"
  if (out == "" && wd != "") out = wd "/slurm-" jid ".out"
  out = rep(out, "%j", jid); out = rep(out, "%J", jid); out = rep(out, "%A", ajid); out = rep(out, "%a", atid); out = rep(out, "%u", usr); out = rep(out, "%x", jn)
  err = rep(err, "%j", jid); err = rep(err, "%J", jid); err = rep(err, "%A", ajid); err = rep(err, "%a", atid); err = rep(err, "%u", usr); err = rep(err, "%x", jn)
  if (out != "" && substr(out, 1, 1) != "/" && wd != "") out = wd "/" out
  if (err != "" && substr(err, 1, 1) != "/" && wd != "") err = wd "/" err
  print out
  print err
}' "$madar_d/scontrol" "$madar_d/sacct" "$madar_d/sacct_ext" >"$madar_d/paths" 2>/dev/null; '''
        r'''madar_out=$(sed -n '1p' "$madar_d/paths" 2>/dev/null); '''
        r'''madar_err=$(sed -n '2p' "$madar_d/paths" 2>/dev/null); '''
        r'''printf '\n__MADAR_STDOUT_META__\nPATH|%s\n' "$madar_out"; '''
        r'''if [ -n "$madar_out" ] && [ -f "$madar_out" ] && [ -r "$madar_out" ]; then '''
        r'''madar_osz=$(wc -c <"$madar_out" 2>/dev/null | tr -d ' '); '''
        r'''madar_omt=$(date -r "$madar_out" +%Y-%m-%dT%H:%M:%S%z 2>/dev/null || true); '''
        r'''printf 'EXISTS|yes\nSIZE|%s\nMTIME|%s\n__MADAR_STDOUT__\n' "$madar_osz" "$madar_omt"; '''
        + f'tail -c {cap} "$madar_out" 2>/dev/null; '
        + r'''printf '\n__MADAR_END_STDOUT__\n'; '''
        r'''else printf 'EXISTS|no\n'; fi; '''
        r'''printf '__MADAR_STDERR_META__\nPATH|%s\n' "$madar_err"; '''
        r'''if [ -z "$madar_err" ] || [ "$madar_err" = "$madar_out" ]; then '''
        r'''printf 'MERGED|yes\n'; '''
        r'''elif [ -f "$madar_err" ] && [ -r "$madar_err" ]; then '''
        r'''madar_esz=$(wc -c <"$madar_err" 2>/dev/null | tr -d ' '); '''
        r'''madar_emt=$(date -r "$madar_err" +%Y-%m-%dT%H:%M:%S%z 2>/dev/null || true); '''
        r'''printf 'MERGED|no\nEXISTS|yes\nSIZE|%s\nMTIME|%s\n__MADAR_STDERR__\n' "$madar_esz" "$madar_emt"; '''
        + f'tail -c {cap} "$madar_err" 2>/dev/null; '
        + r'''printf '\n__MADAR_END_STDERR__\n'; '''
        r'''else printf 'MERGED|no\nEXISTS|no\n'; fi; true'''
    )


def split_inspect_sections(raw: str) -> dict[str, list[str]]:
    """Split ``build_job_inspect_command`` output into named marker sections."""
    sections: dict[str, list[str]] = {
        "jmeta": [],
        "scontrol": [],
        "sacct": [],
        "sacct_ext": [],
        "stdout_meta": [],
        "stdout": [],
        "stderr_meta": [],
        "stderr": [],
    }
    marker_map = {
        "__MADAR_JMETA__": "jmeta",
        "__MADAR_SCONTROL__": "scontrol",
        "__MADAR_SACCT__": "sacct",
        "__MADAR_SACCT_EXT__": "sacct_ext",
        "__MADAR_STDOUT_META__": "stdout_meta",
        "__MADAR_STDOUT__": "stdout",
        "__MADAR_END_STDOUT__": None,
        "__MADAR_STDERR_META__": "stderr_meta",
        "__MADAR_STDERR__": "stderr",
        "__MADAR_END_STDERR__": None,
    }
    current: str | None = None
    for line in raw.replace("\r\n", "\n").split("\n"):
        stripped = line.strip()
        if stripped in marker_map:
            current = marker_map[stripped]
            continue
        if current:
            sections[current].append(line)
    return sections
