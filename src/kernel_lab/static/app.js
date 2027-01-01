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
  panel: "M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2z M9 4v16",
  folder: "M3 6q0-2 2-2h5l2 3h7q2 0 2 2v9q0 2-2 2H5q-2 0-2-2z",
  edit: "M13 4H6a3 3 0 0 0-3 3v11a3 3 0 0 0 3 3h11a3 3 0 0 0 3-3v-7M10 11 18 3a2.1 2.1 0 0 1 3 3l-8 8-4 1z",
  server:
    "M5 3h14a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2zm0 11h14a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2zM7 6.5h.5M7 17.5h.5",
  gear: "m10 2-.6 2.4-2 .9L5 4.6 2.6 8l1.8 2v4l-1.8 2L5 19.4l2.4-.7 2 .9L10 22h4l.6-2.4 2-.9 2.4.7 2.4-3.4-1.8-2v-4l1.8-2L19 4.6l-2.4.7-2-.9L14 2z M15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0",
  up: "M12 20V4M5 11l7-7 7 7",
  bug: "M7 8h10v8a5 5 0 0 1-10 0zM9 8V6a3 3 0 0 1 6 0v2M7 11 3 7m4 7H2m5 3-4 3m14-9 4-4m-4 7h5m-5 3 4 3m-9-6v7",
  flask: "M9 3h6m-5 0v7L4 19q-1 2 2 2h12q3 0 2-2l-6-9V3M7 15h10",
  chart: "M4 20V4m0 16h17M9 15V9m5 6V5m5 10v-3",
  solo: "M16 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21v-2a5 5 0 0 1 5-5h6a5 5 0 0 1 5 5v2",
  team: "M10 3h4v5h-4zM3 16h6v5H3zM15 16h6v5h-6zM12 8v4m-6 4v-4h12v4",
  terminal: "m4 6 6 6-6 6m9 0h7",
  copy: "M9 9h11v12H9zM15 5V3H4v12h1",
  filter: "M4 6h16M7 12h10m-7 6h4",
  files: "M6 3h8l5 5v13H6zM14 3v6h5M10 13h5m-5 4h4",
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
function clock(n) {
  const parts = [Math.floor(n / 60) % 60, n % 60];
  if (n >= 3600) parts.unshift(Math.floor(n / 3600));
  return parts.map((x) => String(x).padStart(2, "0")).join(":");
}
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
  toastTimer = setTimeout(() => (t.hidden = true), 2200);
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

const layout = $("#layout"),
  goal = $("#goal"),
  transcript = $("#transcript");
const mobile = matchMedia("(max-width: 800px)");
const titles = { solo: "单会话", layers: "开发与验收", team: "主 Agent 协调" };
const efforts = { low: "低", medium: "中", high: "高", xhigh: "超高", max: "最高" };
const modeOf = (s) => (s.coordinated ? "team" : +s.developers === 1 && !+s.reviewers ? "solo" : "layers");
const shortTitle = (r) =>
  (r.replay ? "复测 · " : "") + (r.spec.goal.split(/[。\n]/)[0].slice(0, 90) || "研发会话");
const drafts = new Map();
function draft() {
  if (!drafts.has(project)) drafts.set(project, { text: "" });
  return drafts.get(project);
}
function sessionHarness(h) {
  if (h.coordinated) return h;
  return { ...h, developers: 1, reviewers: h.reviewers ? 1 : 0 };
}
const harness = () => sessionHarness(draft().harness || current().harness);
const choices = () => draft().models || current().role_models;
const pending = (item) => item && ["waiting", "running"].includes(item.state);
const shortTime = (t) =>
  new Date(t * 1000).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" });
const batch = 26;
let windowSize = batch,
  sending = false;
const expanded = new Set();
function markup(el, html) {
  if (el._html !== html) {
    el.innerHTML = html;
    el._html = html;
  }
}
function connection(label, ok) {
  $("#status").textContent = label;
  $("#status").className = ok ? "" : "offline";
}

function session(id, tail, focus = "") {
  const query = new URLSearchParams({ compact: "true" });
  if (tail) query.set("tail", tail);
  if (focus) query.set("focus", focus.split("/")[0]);
  return api("runs/" + id + "?" + query);
}
async function refresh(force = false) {
  if (!force && (refreshing || $panel.open)) return;
  const n = ++lastRequest;
  refreshing = true;
  try {
    const [updated, projects] = await Promise.all([
      api("runs?compact=true"),
      force || !cfg ? api("projects") : null,
    ]);
    if (n !== lastRequest) return;
    if (projects) {
      cfg = projects;
      markup(
        $("#project"),
        cfg.projects
          .map((p) => `<option value="${esc(p.id)}">${esc(p.name)} · ${esc(p.id)}</option>`)
          .join(""),
      );
    }
    list = updated;
    if (!cfg.projects.length) {
      $("#loading").innerHTML =
        '<button data-act="preferences" data-id="projects" class="primary">打开项目管理，创建首个项目</button>';
      connection("已连接", true);
      return;
    }
    if (!current()) {
      const target =
        list.find((r) => r.id === location.hash.slice(1)) || (!location.hash && list.find(active));
      project = cfg.projects.find((p) => p.id === target?.spec.project)?.id || cfg.projects[0].id;
      selected = target?.id || "";
    }
    $("#project").value = project;
    const record = list.find((r) => r.id === selected && r.spec.project === project);
    if (!record) selected = "";
    const reload =
      force ||
      !run ||
      run.id !== selected ||
      active(run) ||
      (run.can_continue && list.some((item) => item.continued_from === selected));
    const data = !selected
      ? null
      : reload
        ? await session(selected, run?.id === selected ? windowSize : batch, workspace)
        : run;
    if (n !== lastRequest) return;
    const changed = run?.id !== data?.id;
    if (changed) {
      windowSize = batch;
      expanded.clear();
      resetInspector();
    }
    run = data;
    connection("已连接", true);
    if (run && !location.hash) history.replaceState(null, "", "#" + run.id);
    drawSide();
    if (changed || force || (run && reload) || !$("#loading").hidden) drawMain(changed);
  } catch (e) {
    if (n !== lastRequest) return;
    connection(e instanceof LoginRequired ? "请刷新登录" : "连接中断", false);
    if (!$("#loading").hidden) $("#loading").textContent = e.message;
    if (force) notify(e.message);
  } finally {
    if (n === lastRequest) refreshing = false;
  }
}
function drawSide() {
  const day = new Date();
  const today = day.toLocaleDateString("zh-CN");
  day.setDate(day.getDate() - 1);
  const yesterday = day.toLocaleDateString("zh-CN");
  const buckets = { 进行中: [] };
  for (const r of list) {
    if (r.spec.project !== project) continue;
    if (query && ![r.spec.goal, r.id, r.base, ...r.commits].join(" ").toLowerCase().includes(query)) continue;
    const date = new Date(r.created * 1000).toLocaleDateString("zh-CN");
    const group = active(r) ? "进行中" : date === today ? "今天" : date === yesterday ? "昨天" : date;
    (buckets[group] ??= []).push(r);
  }
  const groups = Object.entries(buckets)
    .filter(([, rows]) => rows.length)
    .map(
      ([label, rows]) =>
        `<h3>${label}</h3>` +
        rows
          .map(
            (r) => `<button data-act="open" data-id="${r.id}" aria-current="${selected === r.id}"
      title="${esc(shortTitle(r))} · ${stamp(r.created)} · ${esc(stateNames[r.state])}">
      <span>${esc(shortTitle(r))}</span>${
        active(r) ? '<i class="dot"></i>' : `<time>${shortTime(r.created)}</time>`
      }</button>`,
          )
          .join(""),
    )
    .join("");
  markup($("#history"), groups || `<h3>最近会话</h3><p>${query ? "没有匹配的会话" : "暂无会话"}</p>`);
}

function navigate(id = "", push = true) {
  $panel.close();
  layout.classList.remove("showRail");
  if (mobile.matches) toggleDock(false);
  selected = id;
  if (push && location.hash !== "#" + (id || "new")) history.pushState(null, "", "#" + (id || "new"));
  if (id !== (run?.id || "")) {
    $("#loading").textContent = "正在读取会话…";
    $("#loading").hidden = false;
    $("#compose").hidden = $("#conversation").hidden = true;
    $("#report").hidden = true;
    resetInspector();
    markup($("#inspector"), "");
  }
  return refresh(true);
}
function drawMain(changed) {
  const p = current(),
    revision = run?.base || p.delivery || draft().revision || p.revision;
  document.title = (run ? shortTitle(run) : p.name) + " · Kernel Lab";
  $("#projectName").textContent = p.name;
  $("#branch").innerHTML = icon("branch") + esc(revision?.slice(0, 8) || "不可用");
  $("#loading").hidden = true;
  $("#compose").hidden = !!run;
  $("#conversation").hidden = $("#report").hidden = !run;
  if (run) drawConversation(changed);
  else {
    goal.value = draft().text;
    updateComposer();
    if (changed && !mobile.matches) goal.focus();
  }
  drawDock();
}

function updateComposer() {
  const h = harness(),
    mode = modeOf(h),
    c = choices()[h.coordinated ? "lead" : "dev"];
  $("#mode").innerHTML = `${icon(mode)}<span>${titles[mode]}</span>${icon("down")}`;
  $("#choice").innerHTML = `<span>${esc(c.model)}</span><small>· ${efforts[c.effort]}</small>${icon("down")}`;
  $("#choice").title = (h.coordinated ? "主 Agent" : "开发 Agent") + " · " + c.model + " · " + c.effort;
  $("#composeError").textContent = current().error || "";
  $("#composeError").hidden = !current().error;
  resizeGoal();
}
function resizeGoal() {
  goal.style.height = "auto";
  goal.style.height = goal.scrollHeight + "px";
  $("#send").disabled = sending || !goal.value.trim() || !current()?.revision;
}
const prompts = {
  debug: "请在当前仓库中定位一个可复现的缺陷，解释根因，修复并补充回归测试。",
  test: "请检查现有测试的覆盖范围，为缺失的关键边界条件补充测试并运行验证。",
  review: "请审查当前提交，重点关注行为回归、边界条件和缺失的测试，按影响排序报告问题。不要修改代码。",
};
goal.oninput = () => {
  draft().text = goal.value;
  resizeGoal();
};
goal.onkeydown = (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    if (!$("#send").disabled) $("#composer").requestSubmit();
  }
};
$("#composer").onsubmit = async (e) => {
  e.preventDefault();
  if (sending || !goal.value.trim() || !current()?.revision || run) return;
  const p = current(),
    entry = draft();
  const params = {
    ...harness(),
    role_models: choices(),
    goal: goal.value.trim(),
    project,
    revision: p.delivery || entry.revision || "HEAD",
  };
  const signature = JSON.stringify(params);
  if (entry.signature !== signature) {
    entry.signature = signature;
    entry.token = crypto.randomUUID();
  }
  sending = true;
  goal.readOnly = true;
  resizeGoal();
  try {
    const result = await api("runs", { ...params, request_id: entry.token });
    drafts.delete(p.id);
    if (project === p.id && !selected) await navigate(result.id);
    else notify("会话已启动");
  } catch (err) {
    notify(err.message);
  } finally {
    sending = false;
    goal.readOnly = false;
    if (!run) resizeGoal();
  }
};

// Keep repository text inert. Only the small set of formatting used by the reports is supported.
function richText(value) {
  const inline = (s) =>
    s
      .split(/(`[^`\n]+`)/g)
      .map((part, i) =>
        i % 2
          ? mono(part.slice(1, -1))
          : esc(part)
              .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
              .replace(/^#{1,5} (.*)$/gm, "<strong>$1</strong>")
              .replace(/^[*-] /gm, "• "),
      )
      .join("");
  return String(value)
    .split("```")
    .map((s, i) => (i % 2 ? `<pre>${esc(s.replace(/^[\w+-]*\n/, "").trimEnd())}</pre>` : inline(s)))
    .join("");
}
function message(key, value, limit = 680) {
  if (!value) return "";
  const long = value.length > limit,
    more = long && !expanded.has(key);
  const content = more ? value.slice(0, limit).trimEnd() + "…" : value;
  return `<div class="prose">${richText(content)}</div>${long ? action("more", key, more ? "展开全文" : "收起") : ""}`;
}
const roleIcon = { lead: "team", dev: "code", review: "review", integration: "branch" };
const hasWorkspace = (row) => row.role !== "integration" && !row.reused_candidate;
function modelProgress(actor, command) {
  if (!pending(actor)) return "";
  const m = actor.model_response;
  if (command) return command.kind === "verify" ? "正在运行受控测试" : "正在执行命令";
  if (!m || m.ended) return "";
  const wait = dur(time() - m.started);
  const retry = m.will_retry ? "Codex 正在重连" : m.attempt > 1 ? "原会话已恢复" : "";
  const stage = m.first_activity ? "模型处理中" : (m.warning ? "首条回复延迟 " : "等待模型首条回复 ") + wait;
  return [retry, stage, m.error && m.error !== "other" ? m.error : ""].filter(Boolean).join(" · ");
}

function agentMessage(a) {
  const name = esc(a.name),
    brief = a.candidate;
  const count = a.commands.filter((c) => !c.peer).length;
  const commands = a.peers?.length ? "受控测试 · " + count + " 条命令" : count ? count + " 条命令" : "沙盒";
  const busy = pending(a),
    cmd = a.commands.findLast((c) => c.state === "running");
  const state = busy ? a.state : a.verdict || a.state;
  const focus = a.focus || a.direction || (a.role === "dev" && a.goal !== run.spec.goal ? a.goal : "");
  const note =
    a.error ||
    a.answer ||
    (a.reused_candidate
      ? "沿用原候选提交进行复验。"
      : a.role === "integration" && brief
        ? brief.stat
        : busy
          ? cmd?.label || cmd?.command?.split("\n")[0] || (state === "waiting" ? "等待执行" : "正在处理…")
          : "");
  const decisions = (a.decisions || [])
    .map((decision) => {
      const { title, summary, target, review } = decisionInfo(decision);
      const plan = decision.request.reason || decision.request.stop_when;
      return `<button class="decide" data-act="agent" data-id="${esc(plan ? a.id : byId(target)?.id || a.id)}">
      ${icon("branch")}<b>${esc(title)}</b><span>${esc(summary)}</span>${review ? badge(review.verdict || review.state) : ""}${icon("more")}</button>`;
    })
    .join("");
  const identity = a.model
    ? `<span class="identity">${esc(a.model)}${a.effort ? " · " + esc(efforts[a.effort] || a.effort) : ""}</span>`
    : "";
  return `<article class="reply" id="reply-${a.id}">
    <button class="avatar ${a.role}" data-act="agent" data-id="${a.id}" aria-label="查看${name}">${icon(roleIcon[a.role])}</button>
    <div class="replyBody">
      <div class="author"><button data-act="agent" data-id="${a.id}">${name}</button>
        ${state !== "completed" ? badge(state) : ""}${identity}
        <time>${a.started ? shortTime(a.ended || a.started) : ""}</time>
      </div>
      ${busy && !a.peers?.length && modelProgress(a, cmd) ? `<div class="note">${esc(modelProgress(a,cmd))}</div>` : ""}
      ${a.model_recovery ? `<div class="note">已在原线程恢复一次</div>` : ""}
      ${focus ? `<button class="focus" data-act="agent" data-id="${a.id}">${esc(focus)}</button>` : ""}
      ${decisions ? `<div class="decisions">${decisions}</div>` : ""}
      <div class="${a.error ? "trouble" : busy ? "working" : ""}">${message(a.id, note)}</div>
      ${
        a.peers?.length
          ? `<div class="reviewers">${a.peers
              .map(
                (p, i) => `<button data-act="workspace" data-id="${contextKey(a, p)}">
        ${icon("box")}${a.peers.length > 1 ? "验收人 " + (i + 1) : "独立验收"} · ${esc(modelProgress(p, a.commands.find(c => c.peer === p.id && c.state === "running")) || stateNames[pending(p) ? p.state : p.verdict || p.state])}</button>`,
              )
              .join("")}</div>`
          : ""
      }
      <div class="replyTools">
        ${a.reused_review ? `<button data-act="agent" data-id="${esc(a.reused_review)}">${icon("review")}查看 ${esc(a.reused_review)} 的单项证据</button>` : ""}
        ${hasWorkspace(a) ? `<button data-act="workspace" data-id="${a.id}">${icon("terminal")}${commands}</button>` : ""}
        ${brief ? `<button data-act="changes" data-id="${a.id}">${icon("branch")}${esc(brief.sha.slice(0, 8))}</button>` : ""}
        <button data-act="agent" data-id="${a.id}">${icon("files")}详情</button>
        ${a.instruction_sha256 || a.thread ? `<button data-act="context" data-id="${a.id}">${icon("layers")}上下文</button>` : ""}
        ${a.answer ? `<button data-act="clipboard" data-id="${a.id}" aria-label="复制回复" title="复制回复">${icon("copy")}</button>` : ""}
      </div>
    </div>
  </article>`;
}
const atEnd = () => transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 68;
transcript.onscroll = () => ($("#toBottom").hidden = atEnd());
function drawConversation(changed = false, keep = false) {
  const stick = changed || (!keep && atEnd()),
    offset = transcript.scrollTop;
  const d = run,
    next = list.find((x) => x.continued_from === d.id);
  const earlier = d.continued_from || d.replay?.run;
  const rows = d.agents.filter((a, i) => pending(a) || i >= d.agents.length - windowSize);
  const hidden = d.agents.length - rows.length;
  const summary = [titles[modeOf(d.spec)], stamp(d.created), dur((d.ended || time()) - d.created)];
  const final = byId(d.integration || d.publications?.at(-1)?.task);
  const title = d.replay ? "独立复测" : summary[0];
  markup(
    $("#messages"),
    `<div class="dateLine">${title} · ${summary[1]}${earlier ? action("open", earlier, "查看上一轮") : ""}</div>
    <div class="userMessage">${message("goal", d.spec.goal, 210)}</div>
    ${hidden ? `<button class="earlier" data-act="earlier">加载更早的消息 · 还有 ${hidden} 条</button>` : ""}
    ${rows.map(agentMessage).join("")}
    ${!rows.length && active(d) ? '<p class="working">正在准备工作区…</p>' : ""}
    ${d.error ? `<div class="info error">${esc(d.error)}</div>` : ""}
    ${d.post_delivery_error ? `<div class="info">交付已完成，收尾时出现异常。 ${esc(d.post_delivery_error)}</div>` : ""}
    ${
      final?.candidate
        ? `<div class="delivery line"><span>${icon("check")} 已交付 · ${mono(final.candidate.sha.slice(0, 9))}</span>
      <a class="btn" download href="/api/${url()}/${final.id}/patch">${icon("download")}整合补丁</a></div>`
        : ""
    }
    ${next ? action("open", next.id, "查看接续会话 →") : ""}`,
  );
  const usage = d.agents.reduce(
    (n, a) => n + (a.usage?.input_tokens || 0) + (a.usage?.output_tokens || 0),
    0,
  );
  markup(
    $("#runActions"),
    `<div class="actionBar">
    <button class="ghost" data-act="report">${badge(d.state)}<span>${summary[2]}</span>${usage ? `<span class="tokens">${fmt(usage)} tokens</span>` : ""}${icon("more")}</button>
    <div class="spacer"></div>
    ${active(d) && !d.drain ? `<button class="warn" data-act="drain">${icon("stop")}排空</button>` : ""}
    ${d.can_continue ? `<button class="primary" data-act="continue">${icon("play")}${d.spec.coordinated ? "接续任务" : "继续修复"}</button>` : ""}
    <button data-act="copy">${icon("loop")}沿用配置</button></div>`,
  );
  transcript.scrollTop = stick ? transcript.scrollHeight : offset;
  transcript.onscroll();
}
function report() {
  const s = run.spec;
  const desc = [
    stamp(run.created),
    run.replay ? "独立复测" : titles[modeOf(s)],
    "开发并发 " + s.developers,
    s.reviewers ? "验收并发 " + s.reviewers : "未启用验收",
    s.slots + " 沙盒",
    s.minutes ? s.minutes + (s.reviewers ? s.review_minutes || 0 : 0) + " 分钟" : "不限时",
  ];
  panel(
    "会话详情",
    `<div class="line">${mono("#" + run.id.slice(0, 8))} ${badge(run.state)}</div>
    <p class="note">${desc.map(esc).join(" · ")}<br>基线 ${mono(run.base.slice(0, 12))} ${run.delivery_base ? "来自 lab/delivery" : ""}</p>
    ${stats(run)}
    <div class="line box buildSummary"><h2>项目构建</h2>${action("builds", s.project, "查看编译依赖和复用情况 ↗")}</div>
    ${coordination(run)}${timeline(run)}
    <div id="reportTabs">${tabs(run)}</div>
    ${run.spent ? `<p class="note">
      ${run.round_spent ? `本轮开发与协调 ${dur(run.round_spent.dev)}　验收 ${dur(run.round_spent.review)}<br>` : ""}
      ${run.continued_from ? `跨轮累计开发与协调 ${dur(run.spent.dev)}　验收 ${dur(run.spent.review)}<br>` : ""}
      同类并行只计一次，开发与验收时间可能重叠。</p>` : ""}`,
  );
  $panel.classList.add("report");
}

async function readDetails(id, tail = id ? windowSize : null) {
  if (tail === windowSize ? !byId(id)?.deferred : !run.agents.some((a) => a.deferred)) return true;
  const source = run.id;
  const n = ++lastRequest;
  refreshing = true;
  try {
    const data = await session(source, tail, id);
    if (lastRequest !== n || run?.id !== source) return false;
    // Opening a different historical message must not discard the selected sandbox.
    const pinned = byId(workspace.split("/")[0]);
    if (pinned && !pinned.deferred) {
      const item = data.agents.find((a) => a.id === pinned.id && a.deferred);
      if (item) Object.assign(item, pinned, { deferred: false });
    }
    run = data;
    return true;
  } finally {
    if (n === lastRequest) refreshing = false;
  }
}

function setRail(open) {
  layout.classList.toggle(mobile.matches ? "showRail" : "hideRail", mobile.matches ? open : !open);
  if (open && matchMedia("(max-width: 1100px)").matches) toggleDock(false);
}
function hideOverlays() {
  layout.classList.remove("showRail");
  toggleDock(false);
}
function setGoal(text) {
  goal.value = draft().text = text;
  goal.focus();
  resizeGoal();
}

document.addEventListener("click", async (e) => {
  const button = e.target.closest("[data-act]");
  if (!button) return;
  const { act, id } = button.dataset;
  try {
    if (act === "rail") return setRail(button.id === "openRail");
    if (act === "close") return $panel.close();
    if (act === "dismiss") return hideOverlays();
    if (!cfg) return refresh(true);
    switch (act) {
      case "new":
        if (!run && !sending && !draft().text.trim()) drafts.delete(project);
        await navigate();
        goal.focus();
        break;
      case "copy": {
        const s = run.spec;
        const h = Object.fromEntries(Object.keys(current().harness).map((k) => [k, s[k] ?? null]));
        h.coordinated = !!s.coordinated;
        if (s.review_minutes && s.reviewers) h.minutes = (s.minutes || 0) + s.review_minutes;
        drafts.set(project, {
          text: s.goal,
          revision: run.base,
          harness: h,
          models: { ...current().role_models, ...run.settings.role_models },
        });
        await navigate();
        goal.focus();
        break;
      }
      case "starter":
        setGoal(prompts[id]);
        break;
      case "open":
        await navigate(id);
        break;
      case "latest":
        transcript.scrollTop = transcript.scrollHeight;
        break;
      case "earlier": {
        const pos = transcript.scrollHeight - transcript.scrollTop;
        if (!(await readDetails(workspace, windowSize + batch))) break;
        windowSize += batch;
        drawConversation(false, true);
        transcript.scrollTop = transcript.scrollHeight - pos;
        break;
      }
      case "more":
        if (expanded.has(id)) expanded.delete(id);
        else expanded.add(id);
        drawConversation(false, true);
        break;
      case "clipboard":
        await navigator.clipboard.writeText(byId(id).answer);
        notify("已复制回复");
        break;
      case "preferences":
        preferences(id);
        break;
      case "project-edit":
        await editProject(id);
        break;
      case "project-switch":
        await switchProject(id);
        break;
      case "project-tab":
        projectTab(id);
        break;
      case "models":
        preferences("models");
        break;
      case "options":
        optionsDialog(id);
        break;
      case "project-models":
      case "default-models":
        $panel.querySelector(".roleGrid").outerHTML = roleFields(
          act === "default-models" ? cfg.defaults : current().role_models,
        );
        break;
      case "dock":
        toggleDock($("#dock").hidden);
        break;
      case "inspect":
        openInspector(id);
        break;
      case "workspace":
        openInspector("sandbox", id);
        break;
      case "changes":
        openInspector("changes", id);
        break;
      case "output":
        await commandOutput(id);
        break;
      case "back":
        inspectCommand = "";
        drawDock();
        break;
      case "report":
        if (await readDetails()) {
          tab = "candidates";
          report();
        }
        break;
      case "project-builds":
      case "builds": {
        const reports = await api("projects/" + encodeURIComponent(id) + "/builds");
        if ($panel.open && button.isConnected) buildReports(reports, act === "project-builds");
        break;
      }
      case "tab":
        tab = id;
        $("#reportTabs").innerHTML = tabs(run);
        break;
      case "agent":
        if (await readDetails(id)) agentDetail(id);
        break;
      case "context":
        await showContext(id);
        break;
      case "cmd":
        await commandDetail(id);
        break;
      case "continue":
      case "drain":
      case "replay":
        runDialog(act, id);
        break;
    }
  } catch (err) {
    if ($panel.open) dialogError(err);
    else notify(err.message);
  }
});
function dialogError(err) {
  const el = $("#panelError");
  el.hidden = false;
  el.textContent = err.message;
  el.scrollIntoView({ block: "nearest" });
}
$panel.addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.target,
    kind = form.dataset.form;
  const btn = form.querySelector("[type=submit]");
  if (btn.disabled) return;
  btn.disabled = true;
  try {
    if (kind === "project") {
      await saveProject(form);
      return;
    }
    if (["harness", "models"].includes(kind)) {
      await saveOptions(form, kind);
      return;
    }
    const data = Object.fromEntries(new FormData(form));
    if (form.querySelector(".roleGrid")) data.role_models = selectedModels(form);
    if (kind === "review") data.blind = data.blind === "true";
    if (kind === "continue" && !data.goal?.trim()) delete data.goal;
    if (data.minutes === "") delete data.minutes;
    const result = await api(
      url() + "/" + kind,
      kind === "drain" ? {} : { ...data, request_id: requestToken },
    );
    await navigate(result.id);
    notify(kind === "drain" ? "已请求排空" : "已启动会话");
  } catch (err) {
    if (form.isConnected) {
      dialogError(err);
      btn.disabled = false;
    } else notify(err.message);
  }
});
$("#project").onchange = (e) => {
  project = e.target.value;
  query = $("#search").value = "";
  navigate();
};
$("#search").oninput = (e) => {
  query = e.target.value.toLowerCase().trim();
  drawSide();
};
document.addEventListener("keydown", (e) => {
  if ($panel.open || e.isComposing) return;
  if (e.key === "Escape") hideOverlays();
  if (!cfg || !(e.metaKey || e.ctrlKey)) return;
  if (e.key.toLowerCase() === "k") {
    e.preventDefault();
    setRail(true);
    $("#search").focus();
    $("#search").select();
  } else if (e.shiftKey && e.key.toLowerCase() === "o") {
    e.preventDefault();
    navigate().then(() => goal.focus());
  }
});
window.onpopstate = () => {
  const target = list.find((item) => item.id === location.hash.slice(1));
  if (target && cfg.projects.some((p) => p.id === target.spec.project)) project = target.spec.project;
  navigate(target?.id, false);
};
document.addEventListener("DOMContentLoaded", () => {
  refresh(true);
  loadNodes();
  setInterval(() => {
    if (!document.hidden) refresh();
  }, 3000);
  setInterval(() => {
    if (!document.hidden) loadNodes();
  }, 15000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refresh();
      loadNodes();
    }
  });
});
