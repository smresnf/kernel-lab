"use strict";
// Detailed reports, receipts and the existing review workflows.
function peak(rows) {
  const events = [];
  for (const row of rows) if (row.started) events.push([row.started, 1], [row.ended || Infinity, -1]);
  let max = 0,
    n = 0;
  for (const [, v] of events.sort((a, b) => a[0] - b[0] || a[1] - b[1])) max = Math.max(max, (n += v));
  return max;
}
const jobKind = (kind) =>
  ({ pod: "Pod 命令", pool: "OpenSandbox", verify: "受控测试", harbor: "历史验收" })[kind] || "本地";
function checkLabel(c) {
  if (!c.reused_check) return c.peer || jobKind(c.kind);
  return c.live_checks ? "复用常规测试，重跑实时测试" : "复用受控结果";
}
function checkSource(c) {
  const ref = c.reused_check;
  const original = ref
    ? kv(c.live_checks ? "复用常规测试" : "复用受控结果", action("cmd", ref.review + "-" + ref.command, ref.review + " · #" + ref.command + " ↗"))
    : "";
  const live = c.live_checks;
  if (!live) return original;
  const checks = live.stages.map((s) => s.name + " 退出 " + s.exit).join(" · ");
  return original + kv("本次实时测试", mono(checks + " · " + live.seconds + " s")) + kv("实时测试 Pod", mono(live.pod));
}
function auxiliaryPods(row) {
  if (row.auxiliary) return row.auxiliary;
  // Older records have task times only. Partition zero is the builder.
  const children = [];
  for (const item of row.probe_replays || []) {
    if (item.executor) children.push({...item, id: "probe-" + item.index, role: "probe"});
  }
  for (const item of row.executor?.shards?.workers || []) {
    if (item.index) children.push({id: "shard-" + item.index, role: "shard", index: item.index,
      executor: {...item, created: item.started}, ended: item.ended, exit: item.exit});
  }
  return children.map((a) => ({...a, state:a.ended ? (a.error ? "failed":"completed") : "running"}));
}
function sandboxIntervals(rows, jobs) {
  const running = new Map();
  const local = [];
  function add(actor) {
    const pod = actor.executor;
    if (!pod) return;
    const interval = pod.lifetime
      ? {started: pod.lifetime.created, ended: pod.lifetime.released}
      : {started: pod.created || actor.started, ended: pod.released || actor.ended};
    if (pod.uid) {
      if (!running.has(pod.uid)) running.set(pod.uid, interval);
    } else local.push(interval);
  }
  for (const row of rows) {
    for (const actor of [row, ...(row.peers || []), ...auxiliaryPods(row)]) add(actor);
  }
  for (const c of jobs) {
    if (c.kind === "pod" || c.reused_check) continue;
    if (c.executor) add(c);
    else local.push(c);
  }
  return [...local,...running.values()];
}
function stats(d) {
  const jobs = d.agents.flatMap((a) => a.commands).filter((c) => !c.reused_check || c.live_checks),
    sandboxes = sandboxIntervals(d.agents,jobs),
    usage = d.agents.map((a) => a.usage).filter(Boolean);
  const waiting = d.agents.flatMap((row) => [...(row.peers || []), ...auxiliaryPods(row)])
    .filter((item) => item.state === "waiting" || (item.state === "running" && !item.executor)).length;
  const occupancy = active(d)
    ? "当前占用 " + sandboxes.filter((item) => item.started && !item.ended).length + " · 验收等待 " + waiting
    : jobs.length + " 个作业 · " + jobs.filter((c) => ["pool", "verify", "pod"].includes(c.kind)).length + " 个远端";
  const total = (k) => usage.reduce((n, u) => n + (u[k] || 0), 0);
  const tokens = total("input_tokens") + total("output_tokens");
  const sessions = d.agents
    .filter((a) => a.role !== "integration")
    .flatMap((a) =>
      a.peers ? a.peers.map((peer) => ({ ...peer, role: "review", started: peer.thread_started })) : [a],
    );
  const count = (role) => sessions.filter((a) => a.role === role).length;
  const rounds =
    (count("lead") ? count("lead") + " 轮协调 · " : "") +
    count("dev") +
    " 轮开发 · " +
    count("review") +
    " 个验收会话";
  const metric = (ico, name, value, note) =>
    `<div class="stat"><div class="row">${icon(ico)}${name}</div><strong>${value}</strong><div class="small">${note}</div></div>`;
  const timing = active(d)
    ? d.remaining_seconds == null
      ? "本轮不限时"
      : "整轮剩余 " + dur(d.remaining_seconds)
    : "含准备和验收时间";
  return `<div class="stats box">${metric("clock", "总耗时", dur((d.ended || time()) - d.created), timing)}
  ${metric("activity", "会话并发峰值", peak(sessions) + "<small>个</small>", rounds)}
  ${metric("layers", "沙箱并发峰值", peak(sandboxes) + "<small>/ " + d.spec.slots + "</small>", occupancy)}
  ${metric("coins", "Token 用量", usage.length ? fmt(tokens) : "—", sessions.some((a) => a.started && !a.usage) ? "用量尚不完整" : "含缓存输入 " + fmt(total("cached_input_tokens")))}</div>`;
}
function buildReports(reports, fromProject) {
  const list = reports.map((r, i) => {
    const changes = r.changes.map((item) =>
      `<tr><td>${mono(item.file)}</td><td>${fmt(item.dependent)}</td><td>${fmt(item.rebuilt)}</td></tr>`,
    ).join("");
    const deps = r.fanout.map((item) =>
      `<tr><td>${mono(item.file)}</td><td>${fmt(item.dependent)}</td></tr>`,
    ).join("");
    const delta = r.saved_ms == null ? "没有同节点、同版本的冷构建对照"
      : `比冷构建${r.saved_ms >= 0 ? "快" : "慢"} ${dur(Math.abs(r.saved_ms) / 1000)}`;
    const figures = [
      ["目标文件", r.objects], ["沿用", r.reused], ["重编", r.rebuilt],
      ["内容相同", r.identical], ["新增", r.new], ["待核实", r.unknown],
    ].map(([name, count]) => '<span>' + name + '<b>' + fmt(count) + '</b></span>').join("");
    const scope = r.selected
      ? "指定目标 " + (r.targets_sha256 ? mono(r.targets_sha256.slice(0, 10)) : "（旧报告，范围未知）")
      : "全部目标";
    return `<details class="box buildCard" ${i ? "" : "open"}><summary>
      ${mono(r.base.slice(0, 9))} → ${mono(r.revision.slice(0, 9))} · ${scope} · ${fmt(r.objects)} 项</summary>
      ${r.artifacts_sha256 ? "" : '<p class="note">旧报告缺少产物核验记录。</p>'}
      <p class="buildFigures">${figures}</p>
      <p class="note">整个构建耗时 ${dur(r.compile_ms / 1000)} · ${delta}。缺少依赖记录 ${fmt(r.missing_deps)} 项。</p>
      ${table(["改动文件", "关联目标", "其中重编"], changes)}
      <p class="note">多处改动可能影响同一目标。关联数不能直接相加。</p>
      <details><summary>重编后内容相同的目标 · ${fmt(r.identical)}</summary>
        <p class="note">编译命令累计 ${dur(r.same_ms / 1000)}，含并行重叠时间。按近期同配置、同目标范围的重复次数排序，最多显示 30 项。</p>
        ${r.same.map((item) => `<div>${fmt(item.builds)} 次 · ${mono(item.file)}</div>`).join("")}</details>
      <details><summary>影响范围最大的依赖</summary>${table(["文件", "关联目标"], deps)}</details></details>`;
  });
  const back = fromProject ? action("preferences", "projects", "← 返回项目管理") : action("report", "", "← 返回会话详情");
  panel("项目构建分析", back +
    (list.join("") || '<p class="note">该项目还没有构建报告。可用 kernel-lab-insights builds 导入历史构建对照。</p>'));
  $panel.classList.add("report");
}
function timeline(d) {
  const seconds = Math.max(1, (d.ended || time()) - d.created);
  const lanes = d.agents
    .map((a) => {
      const span = a.started ? (a.ended || time()) - a.started : 0;
      const x = Math.max(0, Math.min(100, ((a.started - d.created) * 100) / seconds));
      const width = Math.max(0, Math.min(100 - x, (100 * span) / seconds));
      return `<button class="lane" data-act="agent" data-id="${a.id}" title="查看会话详情">
    <span class="row"><i class="avatar ${a.role}">${icon({ lead: "layers", dev: "code", review: "review", integration: "branch" }[a.role])}</i>${esc(a.name)}</span>
    <span class="track">${a.started ? `<i class="${a.role} ${a.state === "running" ? "active" : a.state}" style="left:${x}%;width:${width}%"></i>` : ""}</span>
    <time>${a.started ? dur(span) : "—"}</time><span class="small">${stateNames[a.state]}</span></button>`;
    })
    .join("");
  return `<section class="box"><div class="boxTitle line"><h2>会话时间线</h2>
    <span class="row small">${d.spec.coordinated && !d.replay ? '<i class="key lead"></i>协调与整合　' : ""}<i class="key"></i>开发　<i class="key review"></i>独立验收</span></div>
    <div class="timeline">${lanes || '<p class="note">正在固定源码、子模块和只读输入…</p>'}
    <div class="lane axis"><span></span><div class="chartTicks">${[0, 1, 2, 3, 4].map((i) => "<span>" + dur((seconds * i) / 4) + "</span>").join("")}</div><span></span><span></span></div>
    </div></section>`;
}
const table = (cols, rows) =>
  `<div class="scroll"><table><thead><tr>${cols.map((c) => "<th>" + esc(c) + "</th>").join("")}</tr></thead><tbody>${rows}</tbody></table></div>`;
const byId = (id) => run.agents.find((a) => a.id === id);
const action = (what, id, label) =>
  `<button class="link" data-act="${what}" data-id="${id}">${label}</button>`;
const checks = (a) => a?.checks || [];
const baselineLink = (source) =>
  source ? action("cmd", source.agent + "-" + source.command, "共享基线") : "";
function candidates(d) {
  const devs = d.agents.filter((a) => ["dev", "integration"].includes(a.role) && a.candidate);
  if (d.replay) return d.agents.map((a) => ({ a, review: a, hash: a.sha }));
  return devs.map((a) => ({
    a,
    review: d.agents.findLast((v) => v.candidate_of === a.id),
    hash: a.candidate.sha,
  }));
}
function compare(check) {
  if (check.incomplete || check.base == null || check.candidate == null) return "待核实";
  if (check.base === 0) return check.candidate === 0 ? "保持通过" : "新增失败";
  return check.candidate === 0 ? "修复" : "仍失败";
}
function tabs(d) {
  const versions = candidates(d),
    jobs = d.agents
      .flatMap((a) => a.commands.map((c) => ({ ...c, agent: a })))
      .sort((a, b) => b.queued - a.queued);
  const agents = d.agents
    .filter((a) => a.role !== "integration" && !a.reused_candidate)
    .flatMap((row) =>
      (row.peers || [row]).filter((a) => a.thread || a.instruction_sha256).map((actor) => ({ row, actor })),
    );
  const tabs = [
    ["candidates", "候选验收", versions.length],
    ["diff", "测试对照", new Set(versions.flatMap((v) => checks(v.review).map((c) => c.name))).size],
    ["contexts", "Agent 上下文", agents.length],
    ["logs", "作业记录", jobs.length],
  ];
  let content = "";
  const seen = new Set(),
    shared = new Set(),
    latest = new Map(versions.map(({ a }) => [a.lane || a.id, a]));
  for (const a of latest.values()) {
    if (a.role === "integration") continue;
    for (const filename of a.candidate?.files || []) {
      if (seen.has(filename)) shared.add(filename);
      seen.add(filename);
    }
  }
  if (tab === "candidates" && versions.length)
    content = table(
      ["候选提交", "来源", "固定测试", "验收结论", "操作"],
      versions
        .map(({ a, review: r, hash }) => {
          const cases = checks(r);
          const label = !d.replay && a.role === "integration" && r?.state === "completed" &&
            r.verdict === "pass" && r.sha === hash
            ? (d.integration === a.id || d.publications?.some(p => p.task === a.id) ? "已交付" : "验收通过 · 未交付") : null;
          return `<tr><td>${mono(hash?.slice(0, 9) || "…")}</td><td>${d.replay ? esc(a.integrated ? "整合版本" : a.candidate_of) : esc(a.name)}</td>
      <td>${cases.length ? `${cases.filter((c) => c.candidate === 0).length} / ${cases.length} 通过` : "—"}</td>
      <td>${badge(r?.verdict || (r?.state === "completed" ? "uncertain" : r?.state) || "unreviewed", label)}</td>
      <td>${action("agent", r?.id || a.id, "详情")} ${!d.replay && !active(d) ? action("replay", a.id, "复测") : ""}
      ${!d.replay ? `<a class="link" href="/api/${url()}/${a.id}/patch" download>补丁</a>` : ""}</td></tr>`;
        })
        .join(""),
    );
  if (tab === "candidates" && shared.size)
    content += `<p class="overlap">多份候选修改了相同文件　${[...shared].slice(0, 3).map(mono).join(" · ")}${shared.size > 3 ? " 等" : ""}。合入前请检查重复修改。</p>`;
  if (tab === "diff") {
    const rows = versions
      .flatMap(({ hash, review: r }) =>
        checks(r).map(
          (c) => `<tr><td>${esc(c.name)}</td><td>${mono(hash?.slice(0, 8))}</td>
       <td>${codeStatus(c.base)} ${baselineLink(r.baseline_sources?.[c.name])}</td><td>${codeStatus(c.candidate)}</td><td>${action("agent", r.id, compare(c))}</td></tr>`,
        ),
      )
      .join("");
    if (rows) content = table(["测试项", "候选", "基线", "候选结果", "变化"], rows);
  }
  if (tab === "contexts" && agents.length) content = contextTable(agents);
  if (tab === "logs" && jobs.length)
    content = `<div style="max-height:480px;overflow:auto">${table(
      ["会话", "沙箱", "命令", "耗时", "退出码"],
      jobs
        .map(
          (j) =>
            `<tr><td>${esc(j.agent.name)}</td><td>${jobKind(j.kind)}</td><td>${action("cmd", j.agent.id + "-" + j.id, '<code class="ellipsis" style="max-width:260px">' + esc(j.label || j.command.split("\n")[0]) + "</code>")}</td><td>${j.started ? dur((j.ended || time()) - j.started) : "—"}</td><td>${badge(j.state, j.exit == null ? null : String(j.exit))}</td></tr>`,
        )
        .join(""),
    )}</div>`;
  if (!content)
    content = `<div class="empty">${tab === "diff" ? "尚无固定测试结果，可点击验收会话查看独立验证。" : tab === "logs" ? "暂无沙箱作业" : active(d) ? "候选提交将在开发会话结束后显示。" : "本轮没有交付代码改动。点击时间线查看会话详情。"}</div>`;
  return `<section class="box ${tab}"><div class="row tabs">${tabs.map(([key, name, n]) => `<button class="tab ${tab === key ? "selected" : ""}" data-act="tab" data-id="${key}">${name}<span class="count">${n}</span></button>`).join("")}</div>${content}</section>`;
}
function codeStatus(code) {
  return code == null ? "—" : badge(code === 0 ? "pass" : "failed", code === 0 ? "通过" : "失败 " + code);
}
function coordination(d) {
  if (!d.spec.coordinated || d.replay) return "";
  const final = byId(d.integration || d.publications?.at(-1)?.task);
  const jobs = new Map(d.agents.filter((a) => a.role === "dev").map((a) => [a.lane, a]));
  const leads = d.agents.filter((a) => a.role === "lead");
  const last = leads.at(-1);
  return `<section class="box team"><div class="boxTitle line"><h2>主 Agent 分工</h2>
    <span class="small">${last ? action("agent", last.id, "最近一次决策 ↗") : "准备中"}</span></div>
    ${
      Array.from(jobs.values(), (a) => {
        const review = d.agents.findLast((r) => r.candidate_of === a.id);
        const outcome = review?.verdict || review?.state || a.state;
        const status = !review && a.candidate && a.reviewers === 0
          ? "未送验"
          : review && !review.verdict && ["running", "waiting"].includes(outcome) ? "验收中" : "";
        return `<div class="assignment">${action("agent", a.id, esc(a.name))}<span title="${esc(a.goal)}">${esc(a.goal)}</span>
        ${badge(outcome, status || null)}</div>`;
      }).join("") || '<p class="note">主 Agent 正在探索仓库，分工后会在这里显示各自的目标。</p>'
    }
    ${
      final
        ? `<div class="line delivery"><span>${icon("check")} 已交付　${action("agent", final.id, final.candidate.sha.slice(0, 10))}</span>
      <div class="row">${!active(d) ? action("replay", "delivery", "一起复测") : ""}
      <a class="btn" download href="/api/${url()}/${final.id}/patch">${icon("download")}整合补丁</a></div></div>`
        : ""
    }
    </section>`;
}
function panel(title, html, drawer = false) {
  $panel.className = drawer ? "drawer" : "";
  $panel.innerHTML = `<div class="line dialogHead"><h2>${esc(title)}</h2><button data-act="close" aria-label="关闭" class="ghost">${icon("close")}</button></div>
    <div class="dialogBody">${html}<p id="panelError" class="error info" hidden></p></div>`;
  if (!$panel.open) $panel.showModal();
  $panel.scrollTop = 0;
}
const footer = (label, danger = false) =>
  `<div class="row footer"><button type="button" data-act="close">取消</button><button class="${danger ? "warn" : "primary"}" type="submit">${label}</button></div>`;
const field = (k, label, value, min, max) =>
  `<label class="field">${label}<input name="${k}" type="number" required min="${min}" max="${max}" value="${value}"></label>`;
const timeField = (minutes) =>
  `<label class="field">整轮总时限（分钟，可选）<input name="minutes" type="number" min="1" value="${esc(minutes ?? "")}" placeholder="留空不限时"></label>`;
const kv = (k, v) => `<div class="line kv"><span>${k}</span>${v}</div>`;
const roles = {
  lead: "主 Agent",
  dev: "开发 Agent",
  review: "单项验收",
  integrated_review: "整体验收",
};
const roleOf = (row) => (row.integrated ? "integrated_review" : row.role);
const contextKey = (a, actor) => a.id + (a === actor ? "" : "/" + actor.id);
const modelLabel = (choice) => [choice?.model || "未记录", choice?.effort || "未记录"].map(esc).join(" · ");
function choiceOptions(values, selected) {
  return [...new Set([...values, selected].filter(Boolean))]
    .map((v) => `<option value="${esc(v)}" ${selected === v ? "selected" : ""}>${esc(v)}</option>`)
    .join("");
}
function roleFields(values) {
  const models = [...Object.keys(cfg.models), ...Object.values(values).map((v) => v.model)];
  return `<div class="roleGrid">
    <div class="roleLabels"><span>角色</span><span>模型</span><span>思考强度</span></div>
    ${Object.entries(roles)
      .map(([role, label]) => {
        const v = values[role];
        return `<div class="roleChoice" data-role="${role}">
        <span>${label}</span>
        <label class="field"><select aria-label="${label}模型" data-value="model">${choiceOptions(models, v.model)}</select></label>
        <label class="field"><select aria-label="${label}思考强度" data-value="effort">${choiceOptions(cfg.models[v.model] || cfg.efforts, v.effort)}</select></label>
      </div>`;
      })
      .join("")}</div>`;
}
function roleEditor(values) {
  return `<details class="roleEditor"><summary>模型与思考强度<span>按角色调整</span></summary>
    ${roleFields({ ...current().role_models, ...values })}
    <div class="line"><small>仅用于此次实验</small><button class="link" type="button" data-act="project-models">使用项目默认值</button></div></details>`;
}
$panel.addEventListener("change", (ev) => {
  if (!ev.target.matches('[data-value="model"]')) return;
  const effort = ev.target.closest(".roleChoice").querySelector('[data-value="effort"]');
  const levels = cfg.models[ev.target.value] || cfg.efforts;
  effort.innerHTML = choiceOptions(levels, levels.includes(effort.value) ? effort.value : levels.at(-1));
});
function selectedModels(form) {
  return Object.fromEntries(
    [...form.querySelectorAll(".roleChoice")].map((row) => [
      row.dataset.role,
      {
        model: row.querySelector('[data-value="model"]').value,
        effort: row.querySelector('[data-value="effort"]').value,
      },
    ]),
  );
}
function contextButton(row, actor) {
  return `<div class="contextEntry">
    <div><small>模型与推理 · Codex 回执</small><div>${modelLabel(actor)}</div></div>
    <button data-act="context" data-id="${esc(contextKey(row, actor))}">${icon("layers")}上下文与 AGENTS.md</button>
    </div>`;
}
function contextTable(agents) {
  return `<div class="contextTable">${table(
    ["会话", "角色", "请求模型 · 强度", "Codex 回执", "查看"],
    agents
      .map(
        ({ row, actor }) => `<tr><td>${action("agent", row.id, esc(actor.id))}</td>
      <td>${roles[roleOf(row)]}</td><td>${modelLabel(actor.requested)}</td><td>${modelLabel(actor)}</td>
      <td>${action("context", contextKey(row, actor), "上下文与 AGENTS.md")}</td></tr>`,
      )
      .join(""),
  )}</div>`;
}
function phaseContext(part) {
  const names = {plan: "制订计划", investigate: "实测", conclude: "核对证据与结论"};
  const u = part.usage;
  const title = names[part.phase] || part.phase;
  const cost = u?.input_tokens && u.cached_input_tokens != null && u.output_tokens != null
    ? "缓存命中 " + (100 * u.cached_input_tokens / u.input_tokens).toFixed(2) + "% · 非缓存 " +
        fmt(u.input_tokens - u.cached_input_tokens + u.output_tokens) + " tokens"
    : "未记录完整用量";
  const model = [part.model,part.effort].filter(Boolean).join(" · ");
  const when = part.started ? shortTime(part.started)+" – "+(part.ended ? shortTime(part.ended)+" · "+dur(part.ended-part.started) : "未结束") : "";
  return `<details class="doc"><summary>${esc(title)} · ${esc(when)}</summary>
    <p>${esc(cost)}${model ? " · " + esc(model) : ""}</p>
    <pre class="inputText">${esc(part.prompt ?? "未保存输入")}</pre>
    ${part.inputs?.length ? "<p>本回合可用材料</p><pre>"+esc(part.inputs.join("\n"))+"</pre>" : ""}
    </details>`;
}
async function showContext(key) {
  const [id, peer] = key.split("/");
  const origin = run.id;
  const data = await api(`${url()}/${id}/context` + (peer ? "?peer=" + encodeURIComponent(peer) : ""));
  if (run?.id !== origin) return;
  const detail = data.actual;
  const changed = ["model", "effort"].some(
    (k) => data.requested?.[k] && detail[k] && data.requested[k] !== detail[k],
  );
  const attachments = Object.entries(data.attachments || {});
  const doc = (
    d,
  ) => `<details class="doc"><summary>${mono(d.path)}<span>${d.loaded ? "Codex 已加载" : esc(d.origin || "未归档")}</span></summary>
    ${d.alias ? kv("挂载别名", mono(d.alias)) : ""}
    ${d.revision ? kv("对应提交", mono(d.revision.slice(0, 12))) : ""}
    ${d.sha256 ? kv("SHA-256", mono(d.sha256)) : ""}
    ${d.notice ? `<p class="info error">${esc(d.notice)}</p>` : `<pre>${esc(d.content)}</pre>`}
  </details>`;
  panel(
    roles[data.role] + " · " + data.id,
    `
    <div class="line">${action("agent", id, "← 会话详情")} <span class="small">${data.resumed ? "恢复原会话" : "本次会话"}</span></div>
    ${kv("请求模型 · 推理", mono(data.requested?.model || "未记录") + " " + mono(data.requested?.effort || "未记录"))}
    ${kv("Codex 回执", mono(detail.model || "未记录") + " " + mono(detail.effort || "未记录"))}
    ${detail.reported_by ? kv("回执来源", mono(detail.reported_by)) : ""}
    ${changed || detail.rerouted_from ? '<p class="info error">运行回执与请求配置存在差异，请核对实际使用的模型。</p>' : ""}
    <h3>项目规范 · AGENTS.md</h3>
    <p class="note">${data.snapshot ? "本次分配的文件快照。" : "根据原提交与归档资料还原。"}工作区和挂载文件可供读取，加载状态以 Codex 回执为准。</p>
    ${data.documents.map(doc).join("") || '<p class="muted">没有可核对的项目规范文件。</p>'}
    ${data.instruction_sources.length ? `<details><summary>Codex 报告的指令来源</summary><pre>${esc(data.instruction_sources.join("\n"))}</pre></details>` : ""}
    <h3>本次注入的上下文</h3>
    <p class="note">以下是框架发送的本次输入。历史对话和运行时读取的文件内容不在此列。</p>
    ${data.recovery ? `<details><summary>恢复前的核对指令</summary><pre>${esc(data.recovery)}</pre></details>` : ""}
    ${data.phases?.length ? data.phases.map(phaseContext).join("") : data.prompt != null ? `<pre class="inputText">${esc(data.prompt)}</pre>` : '<p class="muted">没有保存本次输入。</p>'}
    ${data.sha256 ? kv(data.phases?.length ? "首回合输入 SHA-256" : "输入 SHA-256", mono(data.sha256)) : ""}
    ${attachments.length ? `<details><summary>交接附件 · ${attachments.length} 份</summary><pre>${esc(attachments.map(([name, digest]) => name + "  " + digest).join("\n"))}</pre></details>` : ""}`,
    true,
  );
}

function decisionInfo({ request: req, result }) {
  const target = result.next || result.task || result.id || req.task;
  const kind = { dispatch: "派发", retry: "返工", integrate: "整合", verify: "提交验收", publish: "交付并继续", finish: "结束本轮", deliver: "交付并结束" }[req.kind];
  const source = req.redesign_from || (req.kind === "retry" && result.next ? req.task : "");
  const title = [
    req.redesign_from ? "换人" : kind,
    source,
    source && target ? "→" : "",
    target,
    req.reviewers === 0 ? "先存提交" : req.reviewers ? req.reviewers + " 人验收" : "",
  ].filter(Boolean).join(" ");
  const review = !result.error && target && (byId(result.review) || run.agents.find((a) => a.candidate_of === target));
  return {
    title,
    target,
    summary: result.error || result.goal || req.goal || req.direction || req.tasks?.join("、") || result.sha,
    review,
  };
}

function agentDetail(id) {
  const a = byId(id),
    u = a.usage,
    rev = a.role === "review",
    hash = a.candidate?.sha || a.sha;
  const linked =
    rev && !run.replay ? byId(a.candidate_of) : run.agents.findLast((r) => r.candidate_of === id);
  const text = (k, v) => (v ? `<h3>${k}</h3><p>${esc(v)}</p>` : "");
  function probes(actor) {
    if (!actor.archive) {
      return actor.verdict === "pass" && actor.reproduction?.includes("/out/")
        ? '<p class="note">旧回执未归档 Pod 内的复现文件。</p>' : "";
    }
    const peer = actor === a ? "" : "?peer=" + encodeURIComponent(actor.id);
    const links = Object.entries(actor.archive.files)
      .map(([name, digest]) =>
        `<a class="link" download title="SHA-256 ${esc(digest)}" href="/api/${url()}/${id}/probes/${encodeURIComponent(name)}${peer}">${esc(name)}</a>`)
      .join(" · ");
    return (links ? kv("复现材料", links) : "") + text("Pod 内文件未归档", actor.archive.missing.join("、"));
  }
  panel(
    a.name + " · 会话详情",
    `<div class="line">${badge(a.verdict || a.state)}
    <span class="small">${stamp(a.started || run.created)}　${dur(a.started ? (a.ended || time()) - a.started : null)}</span></div>
   ${a.role !== "integration" && !a.peers && !a.reused_candidate && (a.thread || a.instruction_sha256) ? contextButton(a, a) : ""}
   ${a.reused_candidate ? '<p class="note">复验沿用原提交，本轮未新增开发会话。</p>' : ""}
   ${a.port ? kv("原任务提交", mono(a.port.original.slice(0, 12))) + kv("合并至交付基线", mono(a.port.baseline.slice(0, 12))) + (a.port.conflicts.length ? kv("需解决的冲突", esc(a.port.conflicts.join("、"))) : "") : ""}
   ${a.base ? kv(rev ? "验收基线" : "起始提交", mono(a.base.slice(0, 12))) : ""}
   ${hash ? kv("候选版本", mono(hash.slice(0, 12))) : ""}
   ${a.sample_count || a.samples?.length ? kv("只读样本", `<a class="link" download href="/api/${url()}/${id}/samples">下载清单 · ${a.sample_count || a.samples.length} 条</a>`) : ""}
   ${(a.probe_replays || []).map((item)=>kv("反例回放 "+item.index, item.log_sha256 ? `<a class="link" download href="/api/${url()}/${id}/replays/${item.index}">退出 ${esc(item.exit)} · 下载日志${item.truncated ? "（超限截断）" : ""}</a>` : esc(item.error||item.skipped||(item.ended?"无日志":"进行中")))).join("")}
   ${a.cleanup_errors ? kv("清理异常",esc(a.cleanup_errors.join(" · "))) : ""}
   ${linked ? kv("关联会话", action("agent", linked.id, esc(linked.name) + " ↗")) : ""}
   ${a.thread ? kv("Codex 会话", mono(a.thread)) : ""}
   ${a.continued_task ? kv("接续任务", action("open", a.continued_task.run, "会话 #" + a.continued_task.run.slice(0, 7) + " · " + esc(a.continued_task.task))) : ""}
   ${a.redesigned_from ? kv("换人前的任务", a.redesigned_from.run === run.id
      ? action("agent", a.redesigned_from.task, esc(a.redesigned_from.task))
      : action("open", a.redesigned_from.run, "会话 #" + a.redesigned_from.run.slice(0, 7) + " · " + esc(a.redesigned_from.task))) : ""}
   ${
     a.recovered_from
       ? kv("会话来源", "旧临时会话已结束，按提交和开发报告重建")
       : a.resumed_thread
         ? kv("会话来源", "已恢复原开发会话")
         : ""
   }
   ${a.turn ? kv("本轮对话", mono(a.turn)) : ""}
   ${(a.feedback || [])
     .map((f, i) =>
       kv(
         "退回 " + (i + 1),
         (f.run === run.id
           ? action("agent", f.review, "查看验收")
           : action("open", f.run, "会话 #" + f.run.slice(0, 7))) +
           " · " +
           mono(f.sha.slice(0, 9)) +
           " · " +
           esc(Object.keys(f.files).join("、") || "复现说明"),
       ),
     )
     .join("")}
   ${
     a.executor
       ? kv(a.peers ? "受控测试 Pod" : "Kubernetes Pod", mono(a.executor.pod)) +
         (a.executor.node ? kv("Kubernetes 节点", mono(a.executor.node)) : "") +
         kv("Pod UID", mono(a.executor.uid)) +
         (a.executor.container ? kv("容器", mono(a.executor.container)) + kv("容器 ID", mono(a.executor.container_id)) : "") +
         kv("执行器镜像", mono(a.executor.image)) +
         (a.executor.inputs?.readonly
           ? kv(
               "已核验只读输入",
               fmt(a.executor.inputs.submodules) +
                 " 个子模块 · " +
                 fmt(a.executor.inputs.lfs) +
                 " 个 LFS 文件 · " +
                 fmt(Math.round(a.executor.inputs.bytes / 1048576)) +
                 " MiB",
             )
           : "") +
         (rev
           ? kv("只读挂载", a.executor.readonly ? "核对通过" : "尚未核对")
           : kv("工作区标记", a.executor.markers_verified ? "核对通过" : "尚未核对")) +
         (a.executor.tree ? kv("交付 Git 树", mono(a.executor.tree.slice(0, 12))) : "")
       : ""
   }
   ${u ? kv("输入 / 输出 Token", mono(fmt(u.input_tokens) + " / " + fmt(u.output_tokens))) + kv("其中缓存输入", mono(fmt(u.cached_input_tokens))) : '<p class="note">暂无完整用量</p>'}
   ${a.executor?.inputs?.probe ? `<details><summary>只读资源核验</summary><pre>${esc(a.executor.inputs.probe)}</pre></details>` : ""}
   ${a.executor?.before_commit ? `<details><summary>提交前测试和 Git 钩子</summary><pre>${esc(a.executor.before_commit + "\n" + (a.executor.commit_log || ""))}</pre></details>` : ""}
   ${text("分配目标", a.goal)}
   ${text("本次修复建议", a.direction)}
   ${a.sources?.length ? kv("来源", a.sources.map((id) => (a.sources_run && a.sources_run !== run.id ? action("open", a.sources_run, "会话 #" + a.sources_run.slice(0, 7) + " · " + esc(id)) : action("agent", id, esc(byId(id)?.name || id)))).join("　")) : ""}
   ${(a.decisions || [])
     .map((decision) => {
       const { title, summary, target, review } = decisionInfo(decision);
       const heading = byId(target) ? action("agent", target, esc(title)) : esc(title);
       return `<h3>${heading}</h3>${summary ? `<p>${esc(summary)}</p>` : ""}
         ${text("判断依据", decision.request.reason)}
         ${text("停止条件", decision.request.stop_when)}
         ${review ? kv("该版本验收", action("agent", review.id, esc(review.id) + " · " + esc(stateNames[review.verdict || review.state]))) : ""}`;
     })
     .join("")}
   ${text("研究方向", a.focus)}${text("异常信息", a.error)}
   ${
     a.candidate
       ? `<h3>代码修改</h3><div class="line"><p>${esc(a.candidate.stat)}</p><a class="btn" download href="/api/${url()}/${a.id}/patch">${icon("download")}补丁</a></div>
       <p class="muted">${esc(a.candidate.files.join("\n"))}</p>`
       : ""
   }
   ${rev && run.spec.check_suite ? kv("验收附加测试", mono(run.spec.check_suite)) : ""}
   ${checks(a).length ? `<h3>同条件测试结果</h3><div class="box">${table(["测试项", "基线", "候选", "变化"], a.checks.map((c) => `<tr><td>${esc(c.name)}</td><td>${codeStatus(c.base)} ${baselineLink(a.baseline_sources?.[c.name])}</td><td>${codeStatus(c.candidate)}</td><td>${compare(c)}</td></tr>`).join(""))}</div>` : ""}
   ${(a.peers || [])
     .map(
       (
         p,
       ) => `<details><summary>${esc(p.id)} · ${badge(p.state === "completed" ? p.verdict : p.state)}</summary>
     ${contextButton(a, p)}
     ${kv("验收重点", esc(p.focus))}
     ${p.thread ? kv("Codex 会话", mono(p.thread)) : ""}
     ${p.executor ? kv("独立 Pod", mono(p.executor.pod)) + kv("所在节点", mono(p.executor.node)) + kv("Pod UID", mono(p.executor.uid)) : ""}
     ${p.usage ? kv("输入 / 输出 Token", mono(fmt(p.usage.input_tokens) + " / " + fmt(p.usage.output_tokens))) : ""}
     ${text("结论", p.answer)}${text("复现方法", p.reproduction)}${probes(p)}${text("异常信息", p.error || p.attachment_error)}</details>`,
     )
     .join("")}
   ${text(rev ? "独立验收报告" : a.role === "lead" ? "协调说明" : "开发报告", a.answer)}${text("复现方法", a.reproduction)}
   ${rev && !a.peers ? probes(a) + text("归档异常", a.attachment_error) : ""}
   <h3>作业记录 · ${a.commands.length}</h3>
   ${a.commands
     .map(
       (
         c,
       ) => `<button class="cmd" data-act="cmd" data-id="${id}-${c.id}"><span class="small">#${c.id}</span><code>${esc(c.label || c.command.split("\n")[0])}</code><small>${esc(checkLabel(c))}</small>
   ${badge(c.state, c.exit == null ? null : "退出 " + c.exit)}${icon("more")}</button>`,
     )
     .join("")}`,
    true,
  );
}
function testTimings(data) {
  const rows = data.test_timings || [];
  const error = data.timing_error ? kv("耗时记录不完整", esc(data.timing_error)) : "";
  if (!rows.length) return error;
  const labels = { passed: "通过", failed: "失败", skipped: "跳过", partial: "日志" };
  const reused = (r) => data.reused_check || data.meta?.reused_check || r.reused;
  const sorted = [...rows].sort((a, b) => Number(!!reused(a)) - Number(!!reused(b)) || b.seconds - a.seconds);
  const fresh = rows.filter((r) => !reused(r)).length;
  const origin = data.reused_tests;
  const source = origin
    ? kv("单项测试来源", action("cmd", origin.review + "-" + origin.command, origin.review + " · #" + origin.command + " ↗"))
    : "";
  const suites = Object.entries(data.reused_suites || {}).map(([name, src]) =>
    kv(esc(name) + " · " + src.count + " 项", action("cmd", src.review + "-" + src.command, src.review + " · #" + src.command + " ↗"))
  ).join("");
  const details = sorted.map(
    (r) => `${r.seconds.toFixed(3).padStart(9)} s  ${reused(r) ? "复用原记录" : labels[r.status] || r.status}  ${r.suite}  ${r.name}`,
  );
  const summary = [`实跑 ${fresh} 项`];
  if (fresh) summary.push(`最长 ${sorted[0].seconds.toFixed(2)} 秒`);
  if (fresh < rows.length) summary.push(`复用 ${rows.length - fresh} 项`);
  return (
    error + source + suites +
    `<details><summary>逐项测试耗时 · ${summary.join("，")}</summary><pre>${esc(details.join("\n"))}</pre></details>`
  );
}
async function commandDetail(id) {
  const [agent, i] = id.split("-");
  const data = await api(`${url()}/${agent}/commands/${i}`);
  const c = data.meta;
  panel(
    byId(agent).name + " · 作业 #" + i,
    `<div class="line">${action("agent", agent, icon("back") + " 会话详情")}${badge(c.state, c.exit == null ? null : "退出码 " + c.exit)}</div>
 ${checkSource(c) || kv("执行环境", mono(c.kind === "pod" ? "K8s · exec-server" : jobKind(c.kind)))}
 ${c.job ? kv("历史作业", mono(c.job)) + (c.rollout ? kv("执行 ID", mono(c.rollout)) : "") : c.sandbox ? kv("沙箱 ID", mono(c.sandbox)) : ""}
 ${kv("等待时间", mono(((c.started || c.ended || time()) - c.queued).toFixed(2) + " s"))}
 ${kv("执行时间", mono(c.started ? ((c.ended || time()) - c.started).toFixed(2) + " s" : "—"))}
 ${c.build_workspace ? kv("受控构建卷", mono(c.build_workspace.claim)) : ""}
 ${c.executor?.builder ? kv("构建 Pod", mono(c.executor.builder.pod) + " · " +
   (c.executor.builder.workspace?.resumed ? "续用工作区" : "新工作区")) : ""}
 ${c.ccache_entries != null ? kv("本次更新的 ccache 条目", mono(fmt(c.ccache_entries))) : ""}
 ${c.ccache_error ? kv("ccache 更新失败", esc(c.ccache_error)) : ""}
 ${c.failure_control ? kv("同名用例基线对照", esc(c.failure_control.error ||
   (c.failure_control.reused ? "复用 " + c.failure_control.origin.review + " · " : "") +
   (c.failure_control.cases || []).map((t) => t.suite + " / " + t.name +
     (t.status === "passed" ? " 通过" : " 失败")).join("，"))) : ""}
 ${testTimings(data)}
 <h3>命令</h3><pre>${esc(data.command || c.command)}</pre><h3>输出</h3><pre>${esc(c.error || data.output || "无输出")}</pre>`,
    true,
  );
}
function runDialog(act, id) {
  switch (act) {
    case "drain":
      panel(
        "排空本轮会话",
        `<form data-form="drain"><p>停止启动新会话和新沙箱，已在执行的命令继续收尾。不会合入或删除代码。本轮排空后可另开复测。</p>${footer("确认排空", true)}</form>`,
      );
      break;
    case "continue": {
      requestToken = crypto.randomUUID();
      const minutes =
        run.spec.reviewers && run.spec.review_minutes != null
          ? (run.spec.minutes ?? 0) + run.spec.review_minutes
          : run.spec.minutes;
      const limit = timeField(minutes) + "<p class='note'>本轮独立计时，不扣除之前的耗时。留空不限时。</p>";
      if (run.spec.coordinated) {
        panel(
          "接续未完成任务",
          `<form data-form="continue"><p>主 Agent 可接续原会话、换人重做、送验已有提交或暂缓。已保存的提交和反例会保留。如有新交付，旧改动会与已验收版本做三方合并，冲突交给原开发者。</p>
            <details><summary>上轮目标（仅供参考）</summary><p class="note">${esc(run.spec.goal)}</p></details>
            <label class="field">本轮目标<textarea name="goal" maxlength="4000" rows="4" placeholder="留空则接续上一轮未完成的任务"></textarea></label>
            ${limit}${roleEditor(run.settings.role_models)}${footer("启动接续")}</form>`,
        );
        break;
      }
      panel(
        "继续修复退回的任务",
        `<form data-form="continue"><p>从被退回的提交继续开发，带上验收反例，每次提交由新会话独立验收。保留原记录。</p>
          ${run.settings.persistent_threads ? "" : "<p>本轮使用了旧版临时会话，将根据旧提交和报告重建上下文。</p>"}
          ${limit}${roleEditor(run.settings.role_models)}${footer("继续修复")}</form>`,
      );
      break;
    }
    case "replay":
      requestToken = crypto.randomUUID();
      panel(
        "独立复测",
        `<form data-form="review"><p>${id === "delivery" ? "固定原基线，分别复测整合版本及其来源提交。每份提交都使用独立验收会话。" : "固定候选 " + mono(byId(id).candidate.sha.slice(0, 12)) + " 和原基线，重新独立验收。"}使用当前项目的测试配置，保留原记录。</p>
     <label><input type="checkbox" name="blind" value="true">盲测，隐藏历史验收反例和探针</label><input type="hidden" name="agent" value="${id}"><br>${timeField()}${roleEditor(run.settings.role_models)}${footer("启动复测")}</form>`,
      );
  }
}
