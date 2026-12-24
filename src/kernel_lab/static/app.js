"use strict";
const $ = (s) => document.querySelector(s);
const esc = (s) =>
  String(s ?? "").replace(
    /[&<>"']/g,
    (x) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[x],
  );
const icons = {
  box: "M12 2 3 7v10l9 5 9-5V7z M3 7l9 5 9-5M12 12v10M8 5l9 5",
  plus: "M12 5v14M5 12h14",
  down: "m6 9 6 6 6-6",
  close: "m5 5 14 14M5 19 19 5",
  settings:
    "M3 7h10m5 0h3M3 17h3m5 0h10M18 7a2.5 2.5 0 1 0-5 0 2.5 2.5 0 1 0 5 0M11 17a2.5 2.5 0 1 0-5 0 2.5 2.5 0 1 0 5 0",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0m-2 5 6 6",
  branch: "M6 3v12m0 0a3 3 0 1 0 .01 0m3 3c6 0 9-3 9-9m0 0a3 3 0 1 0-.01 0",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2",
  cpu: "M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3m6 4h-2m2 6h-2M3 9h2m-2 6h2m4 4v3m6-3v3",
  activity: "M2 12h5l3-8 4 16 3-8h5",
  code: "M7 7l-5 5 5 5M17 7l5 5-5 5M14 4l-4 16",
  check: "m5 12 4 4 10-10",
  review: "m12 2 8 3v7q0 6-8 10-8-4-8-10V5z M8 12l3 3 5-6",
  coins: "M4 6a8 3.5 0 1 0 16 0 8 3.5 0 1 0-16 0M4 6v12c0 5 16 5 16 0V6M4 12c0 5 16 5 16 0",
  play: "M6 4l13 8-13 8z",
  stop: "M5 5h14v14H5z",
  download: "M12 3v12M7 10l5 5 5-5M4 16v4h16v-4",
  loop: "M20 7a9 9 0 1 0 .5 9M20 3v5h-5",
  more: "M9 5l7 7-7 7",
  back: "M20 12H4m7-7-7 7 7 7",
  layers: "M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5",
};
const icon = (k) =>
  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${icons[k]}"/></svg>`;
document.querySelectorAll("[data-icon]").forEach((el) => (el.innerHTML = icon(el.dataset.icon)));
const active = (r) => ["starting", "developing", "reviewing", "draining"].includes(r.state);
const stateNames = {
  starting: "准备中",
  developing: "开发中",
  reviewing: "验收中",
  draining: "排空中",
  drained: "已排空",
  failed: "异常",
  completed: "已完成",
  running: "运行中",
  waiting: "等待中",
  interrupted: "已中断",
  skipped: "已跳过",
  timeout: "超时",
  pass: "通过",
  reject: "退回",
  uncertain: "待核实",
  unreviewed: "未验收",
  nodiff: "无改动",
};
const badge = (s, label) =>
  `<span class="badge ${["pass", "completed"].includes(s) ? "good" : ["failed", "reject", "timeout", "interrupted"].includes(s) ? "bad" : ["running", "developing", "starting", "reviewing"].includes(s) ? "live" : ["draining", "uncertain"].includes(s) ? "hold" : ""}"><i class="dot"></i>${esc(label || stateNames[s] || s)}</span>`;
const mono = (s) => `<code>${esc(s)}</code>`;
const time = () => Date.now() / 1000;
const clock = (n) => [Math.floor(n / 60), Math.floor(n % 60)].map((x) => String(x).padStart(2, "0")).join(":");
const dur = (n) => (n == null ? "—" : clock(Math.max(0, Math.round(n))));
const stamp = (t) =>
  new Date(t * 1000).toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
const fmt = (n) => n?.toLocaleString("zh-CN") ?? "—";
const subject = (d) =>
  d.replay
    ? d.replay.agent === "delivery" ? "复测整合及来源 · " + d.replay.run.slice(0, 7) : "复测 · " + (d.agents[0]?.sha || d.replay.agent).slice(0, 8)
    : (d.continued_from ? "接续修复 · " : "") + (d.spec.goal.split(/[。\n]/)[0].slice(0, 62) || "研发实验");
const $panel = $("#panel");
let cfg,
  list = [],
  run = null,
  project = "",
  selected = "",
  tab = "candidates",
  query = "",
  toastTimer,
  lastRequest = 0,
  refreshing = false,
  requestToken;
function notify(msg) {
  const t = $("#toast");
  t.hidden = false;
  t.textContent = msg;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 4300);
}
class LoginRequired extends Error {}
async function api(path, params) {
  const options = { redirect: "manual" };
  if (params) {
    options.method = "POST";
    options.headers = { "Content-Type": "application/json", "X-Kernel-Lab": "1" };
    options.body = JSON.stringify(params);
  }
  const resp = await fetch("/api/" + path, options);
  if (resp.type === "opaqueredirect") throw new LoginRequired("登录已过期，请刷新页面重新登录");
  const body = await resp.json();
  if (!resp.ok)
    throw Error(
      Array.isArray(body.detail) ? body.detail.map((x) => x.msg).join(" · ") : body.detail || "请求失败",
    );
  return body;
}
const current = () => cfg.projects.find((p) => p.id === project);
const url = (r = run) => "runs/" + r.id;
async function refresh(force = false) {
  if (refreshing && !force) return;
  refreshing = true;
  const n = ++lastRequest;
  try {
    if (!cfg || force) {
      cfg = await api("projects");
      $("#project").innerHTML = cfg.projects
        .map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`)
        .join("");
    }
    const updated = await api("runs");
    if (n !== lastRequest) return;
    list = updated;
    if (!project) {
      const requested =
        list.find((r) => r.id === location.hash.slice(1)) ||
        list.find((r) => active(r)) ||
        list.find((r) => !r.replay) ||
        list[0];
      project = cfg.projects.find((p) => p.id === requested?.spec.project)?.id || cfg.projects[0].id;
      selected = requested?.id || "";
    }
    $("#project").value = project;
    const items = list.filter((d) => d.spec.project === project);
    selected =
      items.find((d) => d.id === selected)?.id ||
      items.find(active)?.id ||
      items.find((d) => !d.replay)?.id ||
      items[0]?.id ||
      "";
    const keep = !force && selected && run?.id === selected && !active(run)
      && !list.some(item => item.continued_from === selected && run.can_continue);
    const data = keep ? run : selected ? await api("runs/" + selected) : null;
    if (n !== lastRequest) return;
    const changed = force || run?.id !== data?.id || (run && active(run)) || !run || run.can_continue !== data?.can_continue;
    if (run?.id !== data?.id) tab = "candidates";
    run = data;
    history.replaceState(null, "", run ? "#" + run.id : location.pathname);
    $("#status").className = "online";
    $("#status").textContent = location.protocol === "https:" ? "已连接" : "本机已连接";
    drawSide();
    if (changed) {
      const scroll = $("#run .scroll")?.parentElement;
      const offset = [scroll?.scrollTop || 0, $("#run .scroll")?.scrollLeft || 0];
      drawRun();
      const next = $("#run .scroll");
      if (next) {
        next.parentElement.scrollTop = offset[0];
        next.scrollLeft = offset[1];
      }
    }
  } catch (e) {
    $("#status").textContent = e instanceof LoginRequired ? "请刷新登录" : "连接中断";
    $("#status").className = "online offline";
    if (force) notify(e.message);
  } finally {
    if (n === lastRequest) refreshing = false;
  }
}
function drawSide() {
  const matches = list.filter(
    (d) =>
      d.spec.project === project &&
      [d.spec.goal, d.id, d.base, ...d.agents.map((a) => a.candidate?.sha)]
        .join(" ")
        .toLowerCase()
        .includes(query),
  );
  $("#count").textContent = matches.length;
  const markup =
    matches
      .map(
        (d) => `<button class="${selected === d.id ? "selected" : ""}" data-act="open" data-id="${d.id}">
  <div class="line small">${mono("#" + d.id.slice(0, 7))} ${badge(d.state)}</div><b>${esc(subject(d))}</b>
  <div class="line stamp small"><span>${stamp(d.created)}</span>${d.replay ? "独立复测" : d.spec.coordinated ? "主 Agent 协调" : d.spec.developers + " 开发"}</div></button>`,
      )
      .join("") || '<div class="small" style="padding:12px">暂无匹配实验</div>';
  if ($("#history").innerHTML !== markup) $("#history").innerHTML = markup;
  const agents = list.filter(active).flatMap((d) => d.agents);
  const gauge = (k, n, limit) =>
    `<div class="line"><span>${k}</span><code>${n} / ${limit}</code></div><div class="gauge"><i style="width:${(100 * n) / limit}%"></i></div>`;
  $("#limits").innerHTML =
    `<div class="row">${icon("cpu")}<b>实验容量</b></div>${gauge("活跃会话", agents.filter((a) => a.state === "running").length, cfg.max_agents)}${gauge(
      "沙箱作业",
      agents.reduce((n, a) => n + (a.busy || 0), 0),
      cfg.max_slots,
    )}<div style="margin-top:12px">本地沙箱 ${cfg.cpu} 核 · ${cfg.memory / 1024} GiB</div>
    ${cfg.projects.some((p) => p.pod_development) ? `<div>开发 Pod ${cfg.pod_cpu} 核 · ${cfg.pod_memory / 1024} GiB</div>` : ""}`;
}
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
function stats(d) {
  const jobs = d.agents.flatMap((a) => a.commands),
    sandboxes = [
      ...jobs.filter((c) => c.kind !== "pod" && !(c.kind === "verify" && c.label?.endsWith(" · candidate") && c.executor)),
      ...d.agents.flatMap((a) => [a, ...(a.peers || [])]).filter((a) => a.executor).map((a) => ({
        started: a.executor.created, ended: a.executor.released || a.ended,
      })),
    ],
    usage = d.agents.map((a) => a.usage).filter(Boolean);
  const total = (k) => usage.reduce((n, u) => n + (u[k] || 0), 0);
  const tokens = total("input_tokens") + total("output_tokens");
  const sessions = d.agents.filter((a) => a.role !== "integration")
    .flatMap((a) => a.peers ? a.peers.map((peer) => ({ ...peer, role: "review", started: peer.thread_started })) : [a]);
  const count = (role) => sessions.filter((a) => a.role === role).length;
  const rounds = (count("lead") ? count("lead") + " 轮协调 · " : "") + count("dev") + " 轮开发 · " + count("review") + " 个验收会话";
  const metric = (ico, name, value, note) =>
    `<div class="stat"><div class="row">${icon(ico)}${name}</div><strong>${value}</strong><div class="small">${note}</div></div>`;
  const timing = active(d)
    ? d.remaining_seconds == null ? "本轮不限时" : "整轮剩余 " + dur(d.remaining_seconds)
    : "含准备和验收时间";
  return `<div class="stats box">${metric("clock", "总耗时", dur((d.ended || time()) - d.created), timing)}
  ${metric("activity", "会话并发峰值", peak(sessions) + "<small>个</small>", rounds)}
  ${metric("layers", "沙箱并发峰值", peak(sandboxes) + "<small>/ " + d.spec.slots + "</small>", jobs.length + " 个作业 · " + jobs.filter((c) => ["pool", "verify", "pod"].includes(c.kind)).length + " 个远端")}
  ${metric("coins", "Token 用量", usage.length ? fmt(tokens) : "—", sessions.some((a) => a.started && !a.usage) ? "用量尚不完整" : "含缓存输入 " + fmt(total("cached_input_tokens")))}</div>`;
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
const action = (what, id, label) => `<button class="link" data-act="${what}" data-id="${id}">${label}</button>`;
const checks = (a) => a?.checks || [];
const baselineLink = (source) =>
  source ? action("cmd", source.agent + "-" + source.command, "共享基线") : "";
function candidates(d) {
  const devs = d.agents.filter((a) => ["dev", "integration"].includes(a.role) && a.candidate);
  if (d.replay) return d.agents.map((a) => ({ a, review: a, hash: a.sha }));
  return devs.map((a) => ({ a, review: d.agents.findLast((v) => v.candidate_of === a.id), hash: a.candidate.sha }));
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
  const agents = d.agents.filter(a => a.role !== "integration" && !a.reused_candidate)
    .flatMap(row => (row.peers || [row]).filter(a => a.thread || a.instruction_sha256)
      .map(actor => ({ row, actor })));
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
          return `<tr><td>${mono(hash?.slice(0, 9) || "…")}</td><td>${d.replay ? esc(a.integrated ? "整合版本" : a.candidate_of) : esc(a.name)}</td>
      <td>${cases.length ? `${cases.filter((c) => c.candidate === 0).length} / ${cases.length} 通过` : "—"}</td>
      <td>${badge(r?.verdict || (r?.state === "completed" ? "uncertain" : r?.state) || "unreviewed")}</td>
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
  const final = byId(d.integration);
  const jobs = new Map(d.agents.filter((a) => a.role === "dev").map((a) => [a.lane, a]));
  const leads = d.agents.filter((a) => a.role === "lead");
  const last = leads.at(-1);
  return `<section class="box team"><div class="boxTitle line"><h2>主 Agent 分工</h2>
    <span class="small">${last ? action("agent", last.id, "最近一次决策 ↗") : "准备中"}</span></div>
    ${Array.from(jobs.values(), (a) => {
      const review = d.agents.findLast((r) => r.candidate_of === a.id);
      const outcome = review?.verdict || review?.state || a.state;
      const status = review && !review.verdict && ["running", "waiting"].includes(outcome) ? "验收中" : "";
      return `<div class="assignment">${action("agent", a.id, esc(a.name))}<span title="${esc(a.goal)}">${esc(a.goal)}</span>
        ${badge(outcome, status || null)}</div>`;
    }).join("") || '<p class="note">主 Agent 正在探索仓库，分工后会在这里显示各自的目标。</p>'}
    ${final ? `<div class="line delivery"><span>${icon("check")} 整体验收通过　${action("agent", final.id, final.candidate.sha.slice(0, 10))}</span>
      <div class="row">${!active(d) ? action("replay", "delivery", "一起复测") : ""}
      <a class="btn" download href="/api/${url()}/${final.id}/patch">${icon("download")}整合补丁</a></div></div>` : ""}
    </section>`;
}
function drawRun() {
  const d = run,
    main = $("#run");
  if (!d) {
    main.innerHTML = `<div class="box empty">${icon("layers")}<h2>${esc(current().name)}</h2><p>从固定提交出发，让多个 Codex 并行开发，再由独立会话验收每一份候选。</p><button data-act="new" class="primary">${icon("plus")}发起第一次实验</button></div>`;
    return;
  }
  const title = subject(d),
    spec = d.spec;
  const errors = d.agents.filter((a) => a.error && a.error !== d.error);
  const originalTitle = title.replace(/^接续修复 · /, "");
  const desc = !d.replay && spec.goal.startsWith(originalTitle)
    ? spec.goal.slice(originalTitle.length).replace(/^。/, "") : spec.goal;
  const next = list.find((r) => r.continued_from === d.id);
  const limit = spec.review_minutes != null
    ? "原开发时限 " + dur(spec.minutes * 60) + (spec.reviewers ? "　原验收时限 " + dur(spec.review_minutes * 60) : "")
    : spec.minutes == null ? "本轮不限时" : "整轮总时限 " + dur(spec.minutes * 60);
  main.innerHTML = `<div class="row crumb">研发实验 <span>/</span> ${mono("#" + d.id.slice(0, 7))} ${badge(d.state)}</div>
    <div class="line head"><div class="headBody"><h1>${esc(title)}</h1>
     <div class="row subhead"><span class="row">${icon("branch")} 基线 ${mono(d.base.slice(0, 9))}</span><span>${stamp(d.created)} 启动</span><span>${d.replay ? "仅验收" : (spec.coordinated ? "主 Agent 协调 · 最多 " : "") + spec.developers + " 个开发 · 最多 " + spec.reviewers + " 份提交同时验收"}</span></div></div>
     <div class="row">${active(d) && !d.drain ? `<button class="warn" data-act="drain">${icon("stop")}排空</button>` : ""}
     ${d.can_continue ? `<button class="primary" data-act="continue">${spec.coordinated ? "接续未完成任务" : "继续修复"}</button>` : ""}
     <button data-act="copy">${icon("loop")}沿用配置</button></div></div>
    ${desc ? `<p class="desc">${esc(desc)}</p>` : ""}
    ${d.replay ? `<p class="note">来自 ${action("open", d.replay.run, "实验 #" + d.replay.run.slice(0, 7))} · ${d.replay.agent === "delivery" ? "整合版本及各来源提交" : esc(d.replay.agent)}</p>` : ""}
    ${d.delivery_base ? `<p class="note">本轮开发和验收基线来自 lab/delivery ${mono(d.delivery_base.slice(0, 12))}</p>` : ""}
    ${d.continued_from ? `<p class="note">接续自 ${action("open", d.continued_from, "实验 #" + d.continued_from.slice(0, 7))}。</p>` : ""}
    ${next ? `<p class="note">${action("open", next.id, "查看后续修复 #" + next.id.slice(0, 7))}</p>` : ""}
    ${d.ended || spec.minutes != null ? `<p class="note">${esc(limit)}</p>` : ""}
    ${d.spent && d.ended && !d.replay ? `<p class="note">累计开发 ${dur(d.spent.dev)}　累计验收 ${dur(d.spent.review)}　两者可能同时进行</p>` : ""}
    ${d.error ? `<p class="info error">${esc(d.error)}</p>` : ""}
    ${errors.map((a) => `<div class="info error">${esc(a.name)}　${esc(a.error)}</div>`).join("")}
    ${stats(d)}${coordination(d)}${timeline(d)}${tabs(d)}
    <p class="note">点击时间线查看会话输出和用量。验收通过的候选仍需人工决定是否合入。</p>`;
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
const roleOf = (row) => row.integrated ? "integrated_review" : row.role;
const contextKey = (a, actor) => a.id + (a === actor ? "" : "/" + actor.id);
const modelLabel = (choice) => [choice?.model || "未记录", choice?.effort || "未记录"].map(esc).join(" · ");
function choiceOptions(values, selected) {
  return [...new Set([...values, selected].filter(Boolean))].map(v =>
    `<option value="${esc(v)}" ${selected === v ? "selected" : ""}>${esc(v)}</option>`).join("");
}
function roleFields(values) {
  const models = [...Object.keys(cfg.models), ...Object.values(values).map(v => v.model)];
  return `<div class="roleGrid">
    <div class="roleLabels"><span>角色</span><span>模型</span><span>推理强度</span></div>
    ${Object.entries(roles).map(([role, label]) => {
      const v = values[role];
      return `<div class="roleChoice" data-role="${role}">
        <span>${label}</span>
        <label class="field"><select aria-label="${label}模型" data-value="model">${choiceOptions(models, v.model)}</select></label>
        <label class="field"><select aria-label="${label}推理强度" data-value="effort">${choiceOptions(cfg.models[v.model] || cfg.efforts, v.effort)}</select></label>
      </div>`;
    }).join("")}</div>`;
}
function roleEditor(values) {
  return `<details class="roleEditor"><summary>模型与推理强度<span>按角色调整</span></summary>
    ${roleFields(values || current().role_models)}
    <div class="line"><small>仅用于此次实验</small><button class="link" type="button" data-act="project-models">使用项目默认值</button></div></details>`;
}
function modelSettings() {
  const p = current();
  panel("模型与推理强度", `<form data-form="models">
    <div class="line"><strong>${esc(p.name)}</strong><button class="link" type="button" data-act="default-models">恢复推荐值</button></div>
    ${roleFields(p.role_models)}
    <p class="note">保存后用于此项目的新实验。已启动的会话保持原配置。接续与复测默认沿用原实验，可在启动前调整。</p>
    ${footer("保存项目默认值")}</form>`);
}
$panel.addEventListener("change", ev => {
  if (!ev.target.matches('[data-value="model"]')) return;
  const effort = ev.target.closest(".roleChoice").querySelector('[data-value="effort"]');
  const levels = cfg.models[ev.target.value] || cfg.efforts;
  effort.innerHTML = choiceOptions(levels, levels.includes(effort.value) ? effort.value : levels.at(-1));
});
function selectedModels(form) {
  return Object.fromEntries([...form.querySelectorAll(".roleChoice")].map(row => [
    row.dataset.role, {model: row.querySelector('[data-value="model"]').value,
      effort: row.querySelector('[data-value="effort"]').value}
  ]));
}
function contextButton(row, actor) {
  return `<div class="contextEntry">
    <div><small>模型与推理 · Codex 回执</small><div>${modelLabel(actor)}</div></div>
    <button data-act="context" data-id="${esc(contextKey(row, actor))}">${icon("layers")}上下文与 AGENTS.md</button>
    </div>`;
}
function contextTable(agents) {
  return `<div class="contextTable">${table(["会话", "角色", "请求模型 · 强度", "Codex 回执", "查看"],
    agents.map(({row, actor}) => `<tr><td>${action("agent", row.id, esc(actor.id))}</td>
      <td>${roles[roleOf(row)]}</td><td>${modelLabel(actor.requested)}</td><td>${modelLabel(actor)}</td>
      <td>${action("context", contextKey(row, actor), "上下文与 AGENTS.md")}</td></tr>`).join(""))}</div>`;
}
async function showContext(key) {
  const [id, peer] = key.split("/");
  const origin = run.id;
  const data = await api(`${url()}/${id}/context` + (peer ? "?peer=" + encodeURIComponent(peer) : ""));
  if (run?.id !== origin) return;
  const detail = data.actual;
  const changed = ["model", "effort"].some(k => data.requested?.[k] && detail[k] && data.requested[k] !== detail[k]);
  const attachments = Object.entries(data.attachments || {});
  const doc = d => `<details class="doc"><summary>${mono(d.path)}<span>${d.loaded ? "Codex 已加载" : d.origin || "未归档"}</span></summary>
    ${d.alias ? kv("挂载别名", mono(d.alias)) : ""}
    ${d.revision ? kv("对应提交", mono(d.revision.slice(0, 12))) : ""}
    ${d.sha256 ? kv("SHA-256", mono(d.sha256)) : ""}
    ${d.notice ? `<p class="info error">${esc(d.notice)}</p>` : `<pre>${esc(d.content)}</pre>`}
  </details>`;
  panel(roles[data.role] + " · " + data.id, `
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
    ${data.prompt != null ? `<pre class="inputText">${esc(data.prompt)}</pre>` : '<p class="muted">没有保存本次输入。</p>'}
    ${data.sha256 ? kv("输入 SHA-256", mono(data.sha256)) : ""}
    ${attachments.length ? `<details><summary>交接附件 · ${attachments.length} 份</summary><pre>${esc(attachments.map(([name, digest]) => name + "  " + digest).join("\n"))}</pre></details>` : ""}`, true);
}

function configure() {
  const p = current();
  panel(
    "项目资源",
    `<h3>${esc(p.name)}</h3><p class="muted">${esc(p.repo)}</p>
    ${kv("源码仓库 HEAD", mono(p.revision?.slice(0, 12) || "不可用"))}
    ${kv("lab/delivery", p.delivery ? mono(p.delivery.slice(0, 12)) : "尚无交付")}${kv("默认模型", action("models", "", "按角色调整"))}
    ${kv("开发工作区", mono(p.pod_development ? "K8s · 每会话独立 Pod" : "本机 · Bubblewrap"))}
    ${p.pod_development ? kv("开发 Pod", mono(`${cfg.pod_cpu} 核 · ${cfg.pod_memory / 1024} GiB`)) : ""}
    ${p.check_resources ? kv("Pod 验收", mono(`${p.check_resources.cpu} 核 · ${p.check_resources.memory / 1024} GiB`)) : ""}
    ${kv("远端计算", p.pool || p.pod_development ? mono("OpenSandbox · " + (p.pod_development ? "按需创建" : p.pool) + " · 上限 " + cfg.pool_slots) : "未启用")}
    <h3>项目约定</h3><p class="muted">${esc(p.brief)}</p>
    <h3>只读资源</h3>${
      Object.entries(p.resources)
        .map(
          ([name, r]) => `<div class="kv">
       <div class="line">${mono("/refs/" + name)} ${badge(r.exists ? "completed" : "failed", r.exists ? "已找到" : "未找到")}</div>
       <small>${esc(r.path)}</small></div>`,
        )
        .join("") || "<small>无外部资源</small>"
    }
    <h3>固定测试</h3><p class="muted">${esc(p.checks.join(" · ") || "当前项目由独立 Codex 自选测试。")}</p>
    <div class="info">项目目录、测试命令和资源授权由本机配置文件管理。一次实验只使用一个固定的 Git 提交，工作区里没有提交的改动不参与实验。</div>`,
    true,
  );
}
function launch(copy) {
  const p = current(),
    base = copy ? run.spec : {};
  if (!p.revision && !copy) throw Error(p.error || "项目不可用");
  requestToken = crypto.randomUUID();
  const revision = p.delivery || (copy ? run.base : p.revision);
  panel(
    copy ? "沿用实验配置" : "新建实验",
    `<form data-form="launch">
 <div class="line"><h3>${esc(p.name)}</h3><div class="row small">${icon("branch")}${p.delivery ? "已验收基线" : "固定基线"} ${mono(revision.slice(0, 10))}</div></div>
 <input type="hidden" name="revision" value="${esc(revision)}">
 <div class="info">${esc(p.brief.split("\n")[0])}</div>
 ${p.pod_development ? '<p class="note">每个开发会话使用独立的 OpenSandbox Pod。开发池最多接受 ' + cfg.pool_slots + ' 个请求，实际并行数取决于 Kubernetes 可用资源。' + (p.check_resources && !p.parallel_review ? '每份候选在独立 Pod 内完成受控测试和自主验收。' : '') + '</p>' : ""}
 ${p.check_suites?.length ? `<label class="field">验收附加测试
 <select name="check_suite">
   <option value="">仅运行固定测试</option>
   ${p.check_suites.map((name) => `<option value="${esc(name)}" ${base.check_suite === name ? "selected" : ""}>${esc(name)}</option>`).join("")}
 </select></label>` : ""}
 <label class="field">协作方式
 <select name="coordinated"><option value="false">独立探索 · 分别提交候选</option>
 <option value="true" ${base.coordinated ? "selected" : ""}>主 Agent 协调 · 自主分工、整合并复验</option></select></label>
 <label class="field">研发目标<textarea required maxlength="4000" name="goal" placeholder="本轮需要探索、修复或验证什么？">${esc(base.goal || "")}</textarea></label>
 <div class="fields">
 ${field("developers", "并行开发上限", base.developers ?? Math.min(2, cfg.max_agents), 1, cfg.max_agents)}
 ${field("reviewers", "并行验收提交数", base.reviewers ?? 1, 0, cfg.max_agents)}
 ${field("slots", "本轮沙箱总上限", base.slots ?? (p.pod_development ? cfg.max_slots : Math.min(4, cfg.max_slots)), 1, cfg.max_slots)}
 ${field("per_agent", "每个 Agent 沙箱上限", base.per_agent ?? Math.min(2, cfg.max_slots), 1, Math.min(cfg.max_slots, 16))}
 </div>
 ${timeField(base.reviewers && base.review_minutes != null ? base.minutes + base.review_minutes : base.minutes)}
 ${p.parallel_review ? '<p class="note">单项和返工由 2 名 Agent 验收，整合版本由 3 名 Agent 验收。每人独占一个 Pod，复用同一份构建和受控测试结果。</p>' : ""}
 <p class="note">留空不限时，可随时排空。填写后从启动起统一计时，包含准备和排队。主 Agent 自行安排开发、返工、整合和验收。首次退回自动修一次，再次退回由主 Agent 决定。独立探索会持续自动返工，可将验收上限设为 0。使用本机已登录的 Codex，会产生实际用量。</p>
 ${roleEditor(copy ? run.settings.role_models : null)}
 ${footer("启动实验")}</form>`,
  );
  $panel.querySelector("textarea").focus();
}
function agentDetail(id) {
  const a = byId(id),
    u = a.usage,
    rev = a.role === "review",
    hash = a.candidate?.sha || a.sha;
  const linked = rev && !run.replay ? byId(a.candidate_of) : run.agents.findLast((r) => r.candidate_of === id);
  const text = (k, v) => (v ? `<h3>${k}</h3><p>${esc(v)}</p>` : "");
  panel(
    a.name + " · 会话详情",
    `<div class="line">${badge(a.verdict || a.state)}
    <span class="small">${stamp(a.started || run.created)}　${dur(a.started ? (a.ended || time()) - a.started : null)}</span></div>
   ${a.role !== "integration" && !a.peers && !a.reused_candidate && (a.thread || a.instruction_sha256) ? contextButton(a, a) : ""}
   ${a.reused_candidate ? '<p class="note">复验沿用原提交，本轮未新增开发会话。</p>' : ""}
   ${a.port ? kv("原任务提交", mono(a.port.original.slice(0, 12))) + kv("合并至交付基线", mono(a.port.baseline.slice(0, 12))) + (a.port.conflicts.length ? kv("需解决的冲突", esc(a.port.conflicts.join("、"))) : "") : ""}
   ${a.base ? kv(rev ? "验收基线" : "起始提交", mono(a.base.slice(0, 12))) : ""}
   ${hash ? kv("候选版本", mono(hash.slice(0, 12))) : ""}
   ${linked ? kv("关联会话", action("agent", linked.id, linked.name + " ↗")) : ""}
   ${a.thread ? kv("Codex 会话", mono(a.thread)) : ""}
   ${a.continued_task ? kv("接续任务", action("open", a.continued_task.run, "实验 #" + a.continued_task.run.slice(0, 7) + " · " + esc(a.continued_task.task))) : ""}
   ${a.recovered_from ? kv("会话来源", "旧临时会话已结束，按提交和开发报告重建") :
     a.resumed_thread ? kv("会话来源", "已恢复原开发会话") : ""}
   ${a.turn ? kv("本轮对话", mono(a.turn)) : ""}
   ${(a.feedback || []).map((f, i) => kv("退回 " + (i + 1),
     (f.run === run.id ? action("agent", f.review, "查看验收") : action("open", f.run, "实验 #" + f.run.slice(0, 7))) +
     " · " + mono(f.sha.slice(0, 9)) + " · " + esc(Object.keys(f.files).join("、") || "复现说明"))).join("")}
   ${a.executor ? kv(a.peers ? "受控测试 Pod" : "Kubernetes Pod", mono(a.executor.pod)) +
     (a.executor.node ? kv("Kubernetes 节点", mono(a.executor.node)) : "") +
     kv("Pod UID", mono(a.executor.uid)) +
     kv("执行器镜像", mono(a.executor.image)) +
     (a.executor.inputs?.readonly ? kv("已核验只读输入", fmt(a.executor.inputs.submodules) + " 个子模块 · " +
       fmt(a.executor.inputs.lfs) + " 个 LFS 文件 · " + fmt(Math.round(a.executor.inputs.bytes / 1048576)) + " MiB") : "") +
     (rev ? kv("只读挂载", a.executor.readonly ? "核对通过" : "尚未核对") : kv("工作区标记", a.executor.markers_verified ? "核对通过" : "尚未核对")) +
     (a.executor.tree ? kv("交付 Git 树", mono(a.executor.tree.slice(0, 12))) : "") : ""}
   ${u ? kv("输入 / 输出 Token", mono(fmt(u.input_tokens) + " / " + fmt(u.output_tokens))) + kv("其中缓存输入", mono(fmt(u.cached_input_tokens))) : '<p class="note">暂无完整用量</p>'}
   ${a.executor?.inputs?.probe ? `<details><summary>只读资源核验</summary><pre>${esc(a.executor.inputs.probe)}</pre></details>` : ""}
   ${a.executor?.before_commit ? `<details><summary>提交前测试和 Git 钩子</summary><pre>${esc(a.executor.before_commit + "\n" + (a.executor.commit_log || ""))}</pre></details>` : ""}
   ${text("分配目标", a.goal)}
   ${text("本次修复建议", a.direction)}
   ${a.sources?.length ? kv("来源", a.sources.map((id) => a.sources_run && a.sources_run !== run.id ? action("open", a.sources_run, "实验 #" + a.sources_run.slice(0, 7) + " · " + esc(id)) : action("agent", id, esc(byId(id)?.name || id))).join("　")) : ""}
   ${(a.decisions || []).map(({request: req, result}) => {
     const label = { dispatch: "派发任务", retry: "再修一版", integrate: "整合", verify: "整体验收" }[req.kind];
     return text(label + " " + (result.task || result.id || ""), result.error || req.direction || req.goal || req.tasks?.join("、") || result.sha);
   }).join("")}
   ${text("研究方向", a.focus)}${text("异常信息", a.error)}
   ${
     a.candidate
       ? `<h3>代码修改</h3><div class="line"><p>${esc(a.candidate.stat)}</p><a class="btn" download href="/api/${url()}/${a.id}/patch">${icon("download")}补丁</a></div>
       <p class="muted">${esc(a.candidate.files.join("\n"))}</p>`
       : ""
   }
   ${rev && run.spec.check_suite ? kv("验收附加测试", mono(run.spec.check_suite)) : ""}
   ${checks(a).length ? `<h3>同条件测试结果</h3><div class="box">${table(["测试项", "基线", "候选", "变化"], a.checks.map((c) => `<tr><td>${esc(c.name)}</td><td>${codeStatus(c.base)} ${baselineLink(a.baseline_sources?.[c.name])}</td><td>${codeStatus(c.candidate)}</td><td>${compare(c)}</td></tr>`).join(""))}</div>` : ""}
   ${(a.peers || []).map((p) => `<details><summary>${esc(p.id)} · ${badge(p.state === "completed" ? p.verdict : p.state)}</summary>
     ${contextButton(a, p)}
     ${kv("验收重点", esc(p.focus))}
     ${p.thread ? kv("Codex 会话", mono(p.thread)) : ""}
     ${p.executor ? kv("独立 Pod", mono(p.executor.pod)) + kv("所在节点", mono(p.executor.node)) + kv("Pod UID", mono(p.executor.uid)) : ""}
     ${p.usage ? kv("输入 / 输出 Token", mono(fmt(p.usage.input_tokens) + " / " + fmt(p.usage.output_tokens))) : ""}
     ${text("结论", p.answer)}${text("复现方法", p.reproduction)}${text("异常信息", p.error || p.attachment_error)}</details>`).join("")}
   ${text(rev ? "独立验收报告" : a.role === "lead" ? "协调说明" : "开发报告", a.answer)}${text("复现方法", a.reproduction)}
   <h3>作业记录 · ${a.commands.length}</h3>
   ${a.commands
     .map(
       (
         c,
       ) => `<button class="cmd" data-act="cmd" data-id="${id}-${c.id}"><span class="small">#${c.id}</span><code>${esc(c.label || c.command.split("\n")[0])}</code><small>${esc(c.peer || jobKind(c.kind))}</small>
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
  const sorted = [...rows].sort((a, b) => b.seconds - a.seconds);
  const details = sorted.map((r) =>
    `${r.seconds.toFixed(3).padStart(9)} s  ${labels[r.status] || r.status}  ${r.suite}  ${r.name}`
  );
  return error + `<details><summary>逐项测试耗时 · ${rows.length} 项，最长 ${sorted[0].seconds.toFixed(2)} 秒</summary><pre>${esc(details.join("\n"))}</pre></details>`;
}
async function commandDetail(id) {
  const [agent, i] = id.split("-");
  const data = await api(`${url()}/${agent}/commands/${i}`);
  const c = data.meta;
  panel(
    byId(agent).name + " · 作业 #" + i,
    `<div class="line">${action("agent", agent, icon("back") + " 会话详情")}${badge(c.state, c.exit == null ? null : "退出码 " + c.exit)}</div>
 ${kv("执行环境", mono(c.kind === "pod" ? "K8s · exec-server" : jobKind(c.kind)))}
 ${c.job ? kv("历史作业", mono(c.job)) + (c.rollout ? kv("执行 ID", mono(c.rollout)) : "") : c.sandbox ? kv("沙箱 ID", mono(c.sandbox)) : ""}
 ${kv("等待时间", mono(((c.started || c.ended || time()) - c.queued).toFixed(2) + " s"))}
 ${kv("执行时间", mono(c.started ? ((c.ended || time()) - c.started).toFixed(2) + " s" : "—"))}
 ${c.ccache_entries != null ? kv("本次更新的 ccache 条目", mono(fmt(c.ccache_entries))) : ""}
 ${c.ccache_error ? kv("ccache 更新失败", esc(c.ccache_error)) : ""}
 ${testTimings(data)}
 <h3>命令</h3><pre>${esc(data.command || c.command)}</pre><h3>输出</h3><pre>${esc(c.error || data.output || "无输出")}</pre>`,
    true,
  );
}
document.addEventListener("click", async (ev) => {
  const target = ev.target.closest("[data-act]");
  if (!target) return;
  const { act, id } = target.dataset;
  try {
    switch (act) {
      case "close":
        $panel.close();
        break;
      case "models":
        modelSettings();
        break;
      case "default-models":
      case "project-models":
        $panel.querySelector(".roleGrid").outerHTML = roleFields(act === "default-models" ? cfg.defaults : current().role_models);
        break;
      case "context":
        await showContext(id);
        break;
      case "config":
      case "new":
      case "copy":
        cfg = await api("projects");
        if (act === "config") configure();
        else launch(act === "copy");
        break;
      case "open":
        selected = id;
        $panel.close();
        await refresh(true);
        break;
      case "tab":
        tab = id;
        drawRun();
        break;
      case "agent":
        agentDetail(id);
        break;
      case "cmd":
        await commandDetail(id);
        break;
      case "drain":
        panel(
          "排空本轮实验",
          `<form data-form="drain"><p>停止启动新会话和新沙箱，已在执行的命令继续收尾。不会合入或删除代码。本轮排空后可另开复测。</p>${footer("确认排空", true)}</form>`,
        );
        break;
      case "continue": {
        requestToken = crypto.randomUUID();
        const minutes = run.spec.reviewers && run.spec.review_minutes != null
          ? (run.spec.minutes ?? 0) + run.spec.review_minutes : run.spec.minutes;
        const limit = timeField(minutes) + "<p class='note'>本轮独立计时，不扣除之前的耗时。留空不限时。</p>";
        if (run.spec.coordinated) {
          panel("接续未完成任务",
            `<form data-form="continue"><p>主 Agent 会查看历史未完成任务，自行选择接续或暂缓。接续时恢复原开发会话、提交和验收反例，重新独立验收。如有新交付，旧改动会与已验收版本做三方合并，冲突交给原开发者。</p>
            <label class="field">本轮总目标<textarea name="goal" required maxlength="4000" rows="5">${esc(run.spec.goal)}</textarea></label>
            ${limit}${roleEditor(run.settings.role_models)}${footer("启动接续")}</form>`);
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
     <input type="hidden" name="agent" value="${id}"><br>${timeField()}${roleEditor(run.settings.role_models)}${footer("启动复测")}</form>`,
        );
    }
  } catch (e) {
    notify(e.message);
  }
});
$panel.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const form = ev.target,
    action = form.dataset.form,
    data = Object.fromEntries(new FormData(form));
  const btn = form.querySelector("[type=submit]");
  if (btn.disabled) return;
  btn.disabled = true;
  try {
    if (action === "models") {
      current().role_models = await api("projects/" + project + "/role-models", selectedModels(form));
      $panel.close();
      notify("项目默认模型与推理强度已保存");
      return;
    }
    if (form.querySelector(".roleGrid")) data.role_models = selectedModels(form);
    if (action === "launch" && !data.goal.trim()) throw Error("请填写本轮研发目标");
    if (+data.per_agent > +data.slots) throw Error("单个 Agent 的沙箱数不能超过本轮总上限");
    if (action === "launch") {
      data.coordinated = data.coordinated === "true";
      if (data.coordinated && !+data.reviewers) throw Error("主 Agent 模式需要至少 1 个验收会话");
    }
    if (!data.check_suite) delete data.check_suite;
    if (data.minutes === "") delete data.minutes;
    const body =
      action === "launch"
        ? { ...data, project, request_id: requestToken }
        : action === "review" || action === "continue"
          ? { ...data, request_id: requestToken }
          : {};
    const response = await api(action === "launch" ? "runs" : url() + "/" + action, body);
    selected = response.id;
    $panel.close();
    await refresh(true);
    notify(action === "drain" ? "已请求排空" : "已发起实验");
  } catch (e) {
    const el = $("#panelError");
    el.hidden = false;
    el.textContent = e.message;
    el.scrollIntoView();
    btn.disabled = false;
  }
});
$("#project").onchange = (ev) => {
  project = ev.target.value;
  selected = "";
  query = "";
  $("#search").value = "";
  refresh(true);
};
$("#search").oninput = (ev) => {
  query = ev.target.value.toLowerCase().trim();
  drawSide();
};
refresh(true);
setInterval(() => {
  if (!document.hidden) refresh();
}, 3000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
