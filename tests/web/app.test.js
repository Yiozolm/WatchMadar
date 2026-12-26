// Behaviour of web/app.js that matters outside the page: the commands the
// builder hands out. Run by tests/test_web.py, or: node tests/web/app.test.js
"use strict";

const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const test = require("node:test");

const { loadApp } = require("./harness.js");

// Shaped like the real cluster: the GRES type is not the model name, one node
// is partly cut into MIG slices, and "interactive" only accepts an admin account.
function clusterData() {
  const node = (name, extra = {}) => ({
    name, model: "NVIDIA H200", gres_type: "nvidia_h200", total: 8, allocated: 8, mig: [],
    cpu_total: 64, cpu_allocated: 64, cpu_free: 0, cpus_per_gpu: 8,
    mem_total_gb: 1920, mem_allocated_gb: 1900, mem_free_gb: 20,
    stranded_gpus: 0, partitions: ["gpu"], mode: "normal", state: "MIXED", reason: "", ...extra,
  });
  return {
    cluster: { connected: true, data_source: "ssh", active_jobs: 1, queued_jobs: 1, gpu_total: 24 },
    nodes: [
      node("gpu-15-1"),
      node("gpu-15-2", { allocated: 4, cpu_allocated: 32, cpu_free: 32, mem_free_gb: 900 }),
      node("gpu-15-3", {
        total: 7, allocated: 0, cpu_free: 64, mem_free_gb: 1920, mode: "drain",
        mig: [{ type: "nvidia_h200_1g.18gb", profile: "1g.18gb", total: 7, allocated: 2 }],
      }),
      node("gpu-14-1", {
        model: "NVIDIA L40S", gres_type: "nvidia_l40s", total: 1, allocated: 0, cpu_free: 64, mem_free_gb: 500,
        partitions: ["interactive"], mode: "restricted",
      }),
    ],
    gpus: [],
    jobs: [
      { id: "101", name: "train", owner: "me", partition: "gpu", node: "gpu-15-2", gpus: 4, cpus: 32, status: "RUNNING", priority: 9, elapsed: "1:00", is_mine: true },
      { id: "102_[1-3]", name: "slices", owner: "me", partition: "gpu", node: "", gpus: 0, mig_slices: 2, cpus: 2, task_count: 3, status: "PENDING", reason: "Priority", priority: 5, elapsed: "0:00", is_mine: true },
    ],
    cpu: { summary: {}, partitions: [], jobs: [] },
    storage: { user: "me" },
    priority: {
      summary: { my_best_account: "proj01" },
      user_accounts: [{ account: "proj01", can_submit: true, base_priority: 100, fairshare_points: 50 }],
      partitions: [
        { name: "gpu", restricted: false, allow_accounts: "ALL", max_time: "3-00:00:00" },
        { name: "interactive", restricted: true, allow_accounts: "rcadmin", max_time: "08:00:00" },
      ],
      qos: [],
      queue_groups: [],
    },
  };
}

function builder(data = clusterData()) {
  const page = loadApp();
  page.state.data = data;
  page.command = (format, fields = {}) => {
    page.state.cmdFormat = format;
    for (const [selector, value] of Object.entries(fields)) page.element(selector).value = value;
    page.app.syncBuilderOptions();
    page.app.renderCommandBuilder();
    return page.element("#cmdOutputPre").textContent;
  };
  return page;
}

const values = (select) => select.options.map((o) => o.value);

test("the GRES type is the one Slurm uses, not the model name", () => {
  const page = builder();
  for (const format of ["sbatch_script", "sbatch_cli", "srun_pty"]) {
    assert.match(page.command(format), /--gres=gpu:nvidia_h200:1(\s|$)/);
  }
  // Also when no node has room, and without a type for nodes that have none.
  assert.match(page.command("sbatch_cli", { "#cmdGpusSelect": "8" }), /--gres=gpu:nvidia_h200:8 /);
  const untyped = clusterData();
  untyped.nodes.forEach((n) => delete n.gres_type);
  assert.match(builder(untyped).command("sbatch_cli"), /--gres=gpu:1 /);
});

test("only partitions the user may submit to are offered", () => {
  const page = builder();
  assert.match(page.command("srun_pty"), /^srun --pty .* -p gpu /);
  assert.deepEqual(values(page.element("#cmdPartitionSelect")), ["gpu"]);

  const admin = clusterData();
  admin.priority.user_accounts.push({ account: "rcadmin", can_submit: true, base_priority: 1, fairshare_points: 1 });
  const adminPage = builder(admin);
  adminPage.command("srun_pty");
  assert.deepEqual(values(adminPage.element("#cmdPartitionSelect")), ["gpu", "interactive"]);
  adminPage.element("#cmdPartitionSelect").value = "interactive";
  adminPage.element("#cmdPartitionSelect").dispatch("change");
  const command = adminPage.element("#cmdOutputPre").textContent;
  // Node type, account and time limit all follow the partition.
  assert.match(command, /-A rcadmin -p interactive .*--gres=gpu:nvidia_l40s:1 .* -t 08:00:00 /);
  assert.deepEqual(values(adminPage.element("#cmdGpusSelect")), ["1"]);
  assert.deepEqual(values(adminPage.element("#cmdNodeSelect")), ["auto", "gpu-14-1"]);
});

test("the walltime stays within the partition's limit", () => {
  const data = clusterData();
  const page = builder(data);
  const walltime = (maxTime) => {
    data.priority.partitions[0].max_time = maxTime;
    return / -t (\S+) /.exec(page.command("sbatch_cli"))[1];
  };
  assert.equal(walltime("3-00:00:00"), "1-00:00:00");
  assert.equal(walltime("12:00:00"), "12:00:00");
  assert.equal(walltime("01:00:00"), "01:00:00"); // below the shortest preset
  assert.equal(walltime("UNLIMITED"), "1-00:00:00");
  assert.equal(values(page.element("#cmdTimeSelect")).length, 6);
});

test("the preset of a node card selects that node's partition", () => {
  const data = clusterData();
  data.priority.user_accounts.push({ account: "rcadmin", can_submit: true, base_priority: 1, fairshare_points: 1 });
  const page = builder(data);
  page.state.cmdFormat = "sbatch_cli";
  page.app.openBuilderWithPreset({ node: "gpu-14-1" });
  assert.match(page.element("#cmdOutputPre").textContent, / -p interactive .*--gres=gpu:nvidia_l40s:1 .*--nodelist=gpu-14-1 /);
  page.app.openBuilderWithPreset({ node: "gpu-15-2" });
  assert.match(page.element("#cmdOutputPre").textContent, / -p gpu .*--gres=gpu:nvidia_h200:\d .*--nodelist=gpu-15-2 /);
});

test("an unknown account is left out instead of guessed", () => {
  const data = clusterData();
  data.priority.user_accounts = [];
  data.priority.summary = {};
  const page = builder(data);
  assert.doesNotMatch(page.command("sbatch_script"), /--account/);
  assert.doesNotMatch(page.command("sbatch_cli"), / -A /);
});

test("the typed command and job name survive the shell unchanged", (t) => {
  const page = builder();
  const typed = `python train.py --out "runs/$SLURM_JOB_ID" --note 'it''s' && echo \`hostname\``;
  const name = "my run $1; it's";
  const fields = { "#cmdScriptInput": typed, "#cmdJobNameInput": name };
  const sbatch = page.command("sbatch_cli", fields);
  const srun = page.command("srun_pty", fields);
  const script = page.command("sbatch_script", fields);
  assert.ok(script.endsWith(`\n\n${typed}`));
  assert.ok(script.includes("\n#SBATCH --job-name='my run $1; it'\\''s'\n"));

  // A script with arguments is passed on as it was typed.
  assert.match(page.command("sbatch_cli", { "#cmdScriptInput": "run.slurm --lr 1" }), / run\.slurm --lr 1$/);
  assert.match(page.command("srun_pty", { "#cmdScriptInput": "python a.py --x 1" }), / python a\.py --x 1$/);
  // Shell syntax belongs to the job: the login shell must not start the second command itself.
  assert.match(page.command("sbatch_cli", { "#cmdScriptInput": "setup.sh && python a.py" }), / --wrap='setup\.sh && python a\.py'$/);
  assert.match(page.command("sbatch_cli", { "#cmdScriptInput": "run.sh $SLURM_JOB_ID > out.log" }), / --wrap='run\.sh \$SLURM_JOB_ID > out\.log'$/);
  assert.match(page.command("srun_pty", { "#cmdScriptInput": "LR=1 python a.py" }), / bash -c 'LR=1 python a\.py'$/);

  if (spawnSync("sh", ["-c", "exit 0"]).status !== 0) return t.skip("no sh here");
  const args = (command) => {
    const stub = "show() { for a in \"$@\"; do printf '%s\\0' \"$a\"; done; }; sbatch() { show \"$@\"; }; srun() { show \"$@\"; }; ";
    const run = spawnSync("sh", ["-c", stub + command], { encoding: "utf8" });
    assert.equal(run.stderr, "");
    return run.stdout.split("\0").slice(0, -1);
  };
  const sbatchArgs = args(sbatch);
  assert.equal(sbatchArgs[sbatchArgs.indexOf("-J") + 1], name);
  assert.equal(sbatchArgs.at(-1), `--wrap=${typed}`);
  assert.deepEqual(args(srun).slice(-3), ["bash", "-c", typed]);
});

test("an offline snapshot still lists its jobs", () => {
  const page = loadApp();
  page.state.data = clusterData();
  page.state.data.cluster = { ...page.state.data.cluster, connected: false, data_source: "snapshot" };
  page.app.renderJobsTableOnly();
  assert.equal(page.element("#jobsShownCount").textContent, 2);
  assert.match(page.element("#jobsTable").innerHTML, /train/);
});

test("MIG slices are labelled as slices", () => {
  const page = loadApp();
  page.state.data = clusterData();
  page.app.renderJobsTableOnly();
  assert.match(page.element("#jobsTable").innerHTML, />2<small[^>]*> MIG ×3<\/small>/);
  assert.equal(page.app.gpuAmount({ gpus: 0, mig_slices: 2 }), "2 MIG");
  assert.equal(page.app.gpuAmount({ gpus: 0 }), "0 GPU");
  page.app.renderGpusPage();
  assert.match(page.element("#gpuPageNodeGrid").innerHTML, /MIG 1g\.18gb <b>2 \/ 7<\/b>/);
  assert.match(page.element("#gpuPageNodeFoot").textContent, /另有 7 个 MIG 切片/);
});
