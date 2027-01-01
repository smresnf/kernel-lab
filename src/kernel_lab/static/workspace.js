"use strict";

const pages = {
  harness: ["settings", "运行方式"],
  models: ["cpu", "模型与思考"],
  nodes: ["server", "节点监控"],
  projects: ["folder", "项目管理"],
};
const modeDescriptions = {
  solo: "1 个 Codex 独立完成，不派验收。",
  layers: "一个开发 Agent 提交，一个验收 Agent 独立复核。",
  team: "主 Agent 可并行分派不同任务并整合交付。",
};
function harnessFields(values) {
  const h = sessionHarness(values),
    mode = modeOf(h),
    p = current();
  return `<div class="line"><h3>Harness</h3><span class="engine">${icon("terminal")} Codex</span></div>
    <div class="modes">${Object.entries(titles)
      .map(
        ([key, label]) => `<label>
      <input type="radio" name="mode" value="${key}" ${key === mode ? "checked" : ""}/>
      ${icon(key)}<span><b>${label}</b><small>${modeDescriptions[key]}</small></span>${icon("check")}
    </label>`,
      )
      .join("")}</div>
    <div class="fields">
      ${field("developers", "并行开发上限", h.developers, 1, cfg.max_agents)}
      ${field("reviewers", "并行验收提交数", h.reviewers, 0, cfg.max_agents)}
      ${field("slots", "沙盒总上限", h.slots, 1, cfg.max_slots)}
      ${field("per_agent", "单个 Agent 沙盒上限", h.per_agent, 1, Math.min(16, cfg.max_slots))}
    </div>
    ${timeField(h.minutes)}
    ${
      p.check_suites.length
        ? `<label class="field">验收附加测试<select name="check_suite"><option value="">仅运行固定测试</option>
      ${p.check_suites.map((name) => `<option value="${esc(name)}" ${name === h.check_suite ? "selected" : ""}>${esc(name)}</option>`).join("")}</select></label>`
        : ""
    }
    <p class="note">时限包含排队、开发和验收。留空不限时，可随时排空。每份送验的提交只派一个验收 Agent。并发上限按不同任务计算。</p>`;
}
function adjustMode(form) {
  const { developers, reviewers, mode } = form.elements;
  const team = mode.value === "team";
  if (!team) {
    developers.value = 1;
    reviewers.value = mode.value === "solo" ? 0 : 1;
  } else if (+reviewers.value < 1) {
    reviewers.value = 1;
  }
  developers.disabled = reviewers.disabled = !team;
  reviewers.min = team ? 1 : 0;
}
$panel.addEventListener("change", (e) => {
  if (e.target.name === "mode") adjustMode(e.target.form);
});
function getHarness(form) {
  const { developers, reviewers, slots, per_agent, minutes, check_suite, mode } = form.elements;
  if (+per_agent.value > +slots.value) throw Error("单个 Agent 的沙盒数不能超过本轮总上限");
  return {
    coordinated: mode.value === "team",
    developers: +developers.value,
    reviewers: +reviewers.value,
    slots: +slots.value,
    per_agent: +per_agent.value,
    minutes: +minutes.value || null,
    check_suite: check_suite?.value || null,
  };
}
function settingsForm(key, once) {
  const p = current();
  const model = key === "models";
  const fields = model
    ? `<div class="line"><h3>按角色配置</h3>
      <button type="button" class="link" data-act="${once ? "project-models" : "default-models"}">${once ? "使用项目默认" : "恢复推荐值"}</button></div>
      ${roleFields(once ? choices() : p.role_models)}
      <p class="note">思考强度从 low 到 max 逐级提高。可选强度取决于当前模型。实际使用的配置可在会话的上下文中核对。</p>`
    : harnessFields(once ? harness() : p.harness);
  return `<form data-form="${key}" data-scope="${once ? "session" : "project"}">${fields}
    ${footer(once ? "仅用于本次会话" : "保存项目默认值")}</form>`;
}
function preferences(key) {
  if (!current() && key !== "nodes") key = "projects";
  const page = pages[key];
  layout.classList.remove("showRail");
  const body =
    key === "nodes"
      ? '<div class="nodes"></div>'
      : key === "projects"
        ? projectList()
        : settingsForm(key, false);
  const nav = Object.entries(pages)
    .map(
      ([k, [ico, label]]) =>
        `<button type="button" data-act="preferences" data-id="${k}" aria-current="${key === k}">${icon(ico)}${label}</button>`,
    )
    .join("");
  panel(
    "设置",
    `<div class="prefNav">${nav}</div><div class="prefPage"><h2>${page[1]}</h2>
    ${!["nodes", "projects"].includes(key) ? `<p class="note">${esc(current().name)} · 仅对新会话生效</p>` : ""}
    ${body}</div>`,
  );
  $panel.classList.add("preferences");
  if (key === "harness") adjustMode($panel.querySelector("form"));
  if (key === "nodes") {
    drawNodes();
    loadNodes();
  }
}
function optionsDialog(key) {
  panel("本次会话 · " + pages[key][1], settingsForm(key, true));
  if (key === "harness") adjustMode($panel.querySelector("form"));
}

async function saveOptions(form, kind) {
  const values = kind === "harness" ? getHarness(form) : selectedModels(form);
  const local = form.dataset.scope === "session";
  if (local) draft()[kind] = values;
  else {
    const id = project;
    const configKey = kind === "models" ? "role_models" : kind;
    const saved = await api("projects/" + id + "/" + configKey.replace("_", "-"), values);
    cfg.projects.find((p) => p.id === id)[configKey] = saved;
    if (project !== id) return;
    delete draft()[kind];
  }
  if (form.isConnected) $panel.close();
  if (!run) {
    updateComposer();
    drawDock();
  }
  notify(local ? "已应用到本次会话" : "项目默认值已保存");
}

let snapshot,
  reading = false;
async function loadNodes() {
  if (reading) return;
  reading = true;
  try {
    snapshot = await api("nodes");
  } catch {
    snapshot = { state: "unavailable", nodes: [] };
  } finally {
    reading = false;
  }
  drawNodes();
}
function drawNodes() {
  const ready = snapshot?.nodes.filter((n) => n.ready === "True").length || 0;
  const total = snapshot?.nodes.length || 0;
  const online = snapshot?.state === "connected";
  const text = !snapshot
    ? "正在读取节点…"
    : snapshot.state === "unconfigured"
      ? "当前服务未配置 Kubernetes 客户端。"
      : !online
        ? "未能读取集群状态，稍后自动重试。"
        : "未找到节点。";
  $("#nodeCount").innerHTML = online
    ? `<i class="dot ${ready === total && total ? "ok" : "attention"}"></i>${ready} / ${total}`
    : snapshot?.state === "unconfigured"
      ? "未配置"
      : !snapshot
        ? "…"
        : "不可用";
  const mounts = document.querySelectorAll(".nodes");
  if (!mounts.length) return;
  const heading = online
    ? `<div class="line nodeHead"><strong>Kubernetes</strong>
    <small>${shortTime(snapshot.observed)} 更新</small></div>
    <div class="nodeSummary">${ready} / ${total} 节点就绪　${snapshot.pending == null ? "暂无 Pod 统计" : snapshot.pending + " 个 Pod 等待中"}</div>`
    : "";
  const body = total
    ? snapshot.nodes
        .map((node) => {
          const label =
            node.ready !== "True"
              ? node.ready === "False"
                ? "未就绪"
                : "未知"
              : node.cordoned
                ? "已暂停调度"
                : "就绪";
          const status = node.ready !== "True" ? "failed" : node.cordoned ? "draining" : "pass";
          return `<section class="node">
      <div class="line"><b>${icon("server")}${esc(node.name)}</b>${badge(status, label)}</div>
      <small>${esc([node.os, node.version].filter(Boolean).join(" · "))}</small>
      ${meter("CPU", node.cpu_used, node.cpu, "核", 1)}
      ${meter("内存", node.memory_used, node.memory, "GiB", 1024 ** 3)}
      <div class="line footnote"><span>运行中沙盒 Pod</span><span>${node.running ?? "—"}</span></div>
    </section>`;
        })
        .join("") +
      `<p class="note">显示节点整体用量和可分配总量。沙盒 Pod 仅统计执行命名空间。${snapshot.nodes.some((n) => n.cpu_used == null || n.memory_used == null) ? "部分实时指标不可用。" : ""}</p>`
    : `<p class="note">${text}</p>`;
  for (const mount of mounts) markup(mount, heading + body);
}
function meter(title, used, capacity, unit, divisor) {
  const pct = used != null && capacity ? (100 * used) / capacity : null;
  const precision = (value) => (value == null ? "—" : Number((value / divisor).toFixed(2)));
  return `<div class="meter"><div class="line"><span>${title}</span>
      <span>${precision(used)} / ${precision(capacity)} ${unit}</span></div>
    ${pct == null ? "" : `<div><i class="${pct >= 90 ? "hot" : ""}" style="width:${Math.min(pct, 100)}%"></i></div>`}</div>`;
}

let dockTab = "sandbox",
  workspace = "",
  inspectCommand = "",
  outputSerial = 0;
const dockPages = { sandbox: ["box", "沙盒"], changes: ["branch", "变更"], nodes: ["server", "节点"] };
function resetInspector() {
  workspace = inspectCommand = "";
  outputSerial++;
  $("#inspector").scrollTop = 0;
}
function toggleDock(open) {
  $("#dock").hidden = !open;
  $("#inspect").setAttribute("aria-expanded", String(open));
  layout.classList.toggle("dockOpen", open);
  if (open) {
    layout.classList.remove("showRail");
    drawDock();
    if (dockTab === "nodes") loadNodes();
  }
  if (!run) resizeGoal();
}
function openInspector(tab, id) {
  if (id) workspace = id;
  dockTab = tab;
  inspectCommand = "";
  $("#inspector").scrollTop = 0;
  toggleDock(true);
}
function drawDock() {
  if ($("#dock").hidden) return;
  markup(
    $("#dockTabs"),
    Object.entries(dockPages)
      .map(
        ([k, [ico, text]]) =>
          `<button data-act="inspect" aria-current="${dockTab === k}" data-id="${k}">${icon(ico)}${text}</button>`,
      )
      .join(""),
  );
  if (dockTab === "nodes") {
    markup($("#inspector"), '<div class="nodes"></div>');
    drawNodes();
  } else if (dockTab === "changes") {
    markup($("#inspector"), changesPane());
  } else if (inspectCommand && run) {
    const [id, i] = inspectCommand.split("-");
    const job = byId(id)?.commands?.find((c) => c.id === +i);
    if (job && $("#inspector").querySelector(".jobPending")) commandOutput(inspectCommand);
  } else {
    const inner = $("#inspector");
    const offset = inner.scrollTop;
    markup(inner, sandboxPane());
    inner.scrollTop = offset;
  }
}
function sandboxPane() {
  const p = current();
  const workspaces = run?.agents.filter(hasWorkspace);
  if (!workspaces?.length)
    return `<h3>工作区</h3>${kv("开发环境", mono(p.pod_development ? "OpenSandbox Pod" : "Bubblewrap"))}
      ${kv("开发资源", mono(p.pod_development ? p.pod_cpu + " 核 · " + p.pod_memory / 1024 + " GiB" : cfg.cpu + " 核 · " + cfg.memory / 1024 + " GiB"))}
      ${kv("远程沙盒", p.pool || p.pod_development ? "OpenSandbox" : "未启用")}
      ${kv("会话沙盒上限", run?.spec.slots || harness().slots)}
      <div class="noJobs">${icon("terminal")}<strong>${run && active(run) ? "正在准备工作区" : "暂无沙盒作业"}</strong><p>会话执行命令后，可在这里查看输出和退出码。</p></div>`;
  const rows = workspaces.flatMap((row) => [
    { row, actor: row, name: row.name + (row.peers ? " · 受控测试" : "") },
    ...(row.peers || []).map((actor, i) => ({ row, actor, name: row.name + (row.peers.length > 1 ? " · 验收人 " + (i + 1) : " · 独立验收") })),
    ...auxiliaryPods(row).map((actor) => ({
      row, actor,
      name: row.name + (actor.role === "control" ? " · 基线对照" :
        (actor.role === "shard" ? " · 测试分片 " : " · 反例回放 ") + actor.index),
    })),
  ]);
  const { row, actor } =
    rows.find((x) => contextKey(x.row, x.actor) === workspace) ||
    rows.findLast((x) => x.actor.state === "running" && x.actor.executor) ||
    rows.findLast((x) => x.actor.state === "running") ||
    rows.findLast((x) => x.actor.executor) ||
    rows.at(-1);
  const sel = contextKey(row, actor);
  const env = actor.executor;
  const life = env?.lifetime;
  const podState = life && (life.released ? badge("drained", "Pod 已释放")
    : active(run) ? badge("running", "Pod 驻留") : badge(actor.state));
  const jobs = row.commands.filter((c) => (actor === row ? !c.peer : c.peer === actor.id));
  const isRemote = env || ["shard","probe","control"].includes(actor.role) || jobs.some((j) => ["pool", "pod", "verify"].includes(j.kind));
  const remote = jobs.filter((c) => c.kind === "pool").length;
  return `<label class="field">查看工作区<select id="workspaces" aria-label="查看工作区">
    ${rows
      .map((x) => {
        const key = contextKey(x.row, x.actor);
        return `<option value="${esc(key)}" ${key === sel ? "selected" : ""}>${esc(x.name)} · ${esc(stateNames[x.actor.state] || x.actor.state)}</option>`;
      })
      .join("")}</select></label>
    <div class="environment">
      <div class="line"><b>${isRemote ? (remote && !env ? "本机与 OpenSandbox" : "OpenSandbox") : "本机沙盒"}</b>
      ${podState || (env?.released ? badge("drained", "已释放") : badge(actor.state))}</div>
      ${actor.queued ? kv("等待就绪",dur((env?.created || actor.ended || time()) - actor.queued)) : ""}
      ${env?.created ? kv("运行时间",dur((env.released || actor.ended || time()) - env.created)) : ""}
      ${env?.node ? kv("节点", mono(env.node)) : ""}
      ${env?.pod ? kv("Pod", mono(env.pod)) : ""}
      ${env?.container ? kv("容器",mono(env.container)) : ""}
      ${life && env.resources?.limits?.cpu ? kv("Pod 共享 CPU", mono(env.resources.limits.cpu + " 核")) : ""}
      ${env?.image ? kv("镜像", mono(env.image)) : ""}
      ${kv("提交", mono((env?.revision || row.sha || row.base || run.base).slice(0, 12)))}
      ${actor.model ? kv("实际模型", mono([actor.model, actor.effort].filter(Boolean).join(" · "))) : ""}
      <div class="line">${action("agent", row.id, "会话详情 ↗")}
        ${actor.thread || actor.instruction_sha256 ? action("context", sel, "上下文与 AGENTS.md") : ""}</div>
    </div>
    <div class="line"><h3>命令记录</h3><small>${jobs.length} 条</small></div>
    <div class="jobs">${
      [...jobs]
        .reverse()
        .map(
          (c) => `<button data-act="output" data-id="${row.id}-${c.id}">
      <span class="line"><span>${icon("terminal")} #${c.id} · ${esc(checkLabel(c))}</span>
        ${badge(c.state, c.exit == null ? null : "退出 " + c.exit)}</span>
      <code>${esc(c.label || c.command?.split("\n")[0])}</code>
      <small>${shortTime(c.queued)} · ${c.started ? dur((c.ended || time()) - c.started) : "—"}</small></button>`,
        )
        .join("") || '<p class="note">此工作区还没有命令记录。</p>'
    }</div>`;
}
$("#inspector").onchange = async (e) => {
  if (e.target.id !== "workspaces") return;
  const key = e.target.value;
  try {
    if ((await readDetails(key.split("/")[0])) && !$("#dock").hidden && dockTab === "sandbox")
      openInspector("sandbox", key);
  } catch (err) {
    notify(err.message);
    drawDock();
  }
};

async function commandOutput(key) {
  const origin = run.id,
    seq = ++outputSerial;
  const [id, index] = key.split("-");
  const el = $("#inspector");
  const same = inspectCommand === key;
  inspectCommand = key;
  const back = `<button class="link" data-act="back">${icon("back")} 命令记录</button>`;
  if (!same) {
    markup(el, back + '<p class="note">读取命令输出…</p>');
    el.scrollTop = 0;
  }
  const currentOutput = () =>
    seq === outputSerial && run?.id === origin && key === inspectCommand && dockTab === "sandbox";
  try {
    const data = await api(`${url()}/${id}/commands/${index}`);
    if (!currentOutput()) return;
    const c = data.meta;
    markup(
      el,
      back +
        `<div class="line ${pending(c) ? "jobPending" : ""}"><h3>${esc(byId(id).name)} · #${index}</h3>
      ${badge(c.state, c.exit == null ? null : "退出 " + c.exit)}</div>
      ${checkSource(c) || kv("执行环境", jobKind(c.kind))}
      ${c.executor?.node ? kv(c.reused_check ? "原执行节点" : "节点", mono(c.executor.node)) : ""}
      ${c.sandbox ? kv("沙盒 ID", mono(c.sandbox)) : ""}
      ${kv(
        "等待 / 执行",
        mono(
          dur((c.started || c.ended || time()) - c.queued) +
            " / " +
            (c.started ? dur((c.ended || time()) - c.started) : "—"),
        ),
      )}
      <h3>命令</h3><pre>${esc(data.command || c.command)}</pre>
      <h3>输出</h3><pre>${esc(c.error || data.output || (pending(c) ? "等待执行结果…" : "无输出"))}</pre>
      ${testTimings(data)}${action("cmd", key, "完整作业详情 ↗")}`,
    );
  } catch (err) {
    if (currentOutput()) markup(el, back + `<p class="error info">${esc(err.message)}</p>`);
  }
}
function changesPane() {
  const versions = run ? candidates(run) : [];
  if (!versions.length)
    return `<div class="noJobs">${icon("branch")}<strong>暂无变更</strong><p>开发完成后，这里会显示候选提交和验收结果。</p></div>`;
  const selectedId = workspace.split("/")[0];
  const selectedRow = byId(selectedId);
  const linked = selectedRow?.candidate_of || selectedId;
  return `<div class="line"><h3>候选提交 · ${versions.length}</h3>${action("report", "", "全部验收记录")}</div>
    ${versions
      .reverse()
      .sort((a, b) => Number(b.a.id === linked) - Number(a.a.id === linked))
      .map(
        ({ a, review: r, hash }) =>
          `<section class="change">
      <div class="line"><b>${esc(a.name)}</b>${badge(r?.verdict || r?.state || "unreviewed")}</div>
      <code>${esc(hash?.slice(0, 12))}</code>
      <p>${esc(a.candidate?.stat)}</p>
      ${(a.candidate?.files || []).map((f) => `<div class="file">${icon("files")}${mono(f)}</div>`).join("")}
      <div class="line">${action("agent", r?.id || a.id, "查看详情")}
        ${!run.replay && !active(run) ? action("replay", a.id, "复测") : ""}
        ${!run.replay ? `<a class="link" download href="/api/${url()}/${a.id}/patch">${icon("download")}补丁</a>` : ""}</div>
      </section>`,
      )
      .join("")}`;
}
