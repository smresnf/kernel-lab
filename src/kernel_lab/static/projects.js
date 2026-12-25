"use strict";

const environmentNames = {
  local: "本机沙盒",
  pool: "本机沙盒 + 远程命令",
  pod: "独立 Pod",
};
function projectList() {
  const rows = cfg.projects.map((p) => {
    const here = p.id === project;
    const env = p.pod_development ? "pod" : p.pool ? "pool" : "local";
    return `<article class="projectEntry">
      <div class="line"><b>${icon("folder")}${esc(p.name)} ${here ? badge("pass", "当前") : ""}</b>
      <div class="row">${here ? "" : `<button type="button" class="ghost" data-act="project-switch" data-id="${p.id}">切换</button>`}
      <button type="button" data-act="project-edit" data-id="${p.id}">编辑</button></div></div>
      <p>${mono(p.id)} · ${esc(p.repo)}</p>
      <div class="projectFacts"><span>${environmentNames[env]}</span>
      <span>${Object.keys(p.resources).length} 项只读资源</span>
      <span>${p.checks.length ? p.checks.length + " 项固定测试" : "自主验收"}</span></div>
      <div class="projectRefs">${icon("branch")} HEAD ${mono(p.revision?.slice(0, 12) || "不可用")} <span>lab/delivery</span> ${p.delivery ? mono(p.delivery.slice(0, 12)) : "尚无交付"}</div>
      ${p.error ? `<small class="error">${esc(p.error)}</small>` : ""}
    </article>`;
  });
  return `<div class="line projectTools"><span>共 ${rows.length} 个项目</span>
    <button type="button" class="primary" data-act="project-edit">${icon("plus")}新建项目</button></div>
    ${rows.join("")}
    ${Object.entries(cfg.unavailable || {})
      .map(([key, message]) => `<p class="error">${esc(key)} · ${esc(message)}</p>`)
      .join("")}
    <p class="note">每个项目独立保存会话、交付分支和模型设置。新会话优先使用已验收的交付版本。</p>`;
}
async function switchProject(id) {
  const keep = project === id;
  project = id;
  if (!keep) query = $("#search").value = "";
  await navigate(keep ? selected : "");
}

function projectTab(id) {
  $panel.querySelectorAll("[data-act=project-tab]").forEach((el) => {
    el.setAttribute("aria-current", el.dataset.id === id);
  });
  $panel.querySelectorAll("[data-section]").forEach((el) => {
    el.hidden = el.dataset.section !== id;
  });
  $(".projectBody").scrollTop = 0;
}

function projectCheck(key, value, title, detail, checked, locked = false) {
  return `<label class="projectCheck">
    <input type="checkbox" name="${key}" value="${esc(value)}" ${checked ? "checked" : ""} ${locked ? "disabled" : ""}>
    <span><b>${title}</b>${detail ? `<small>${esc(detail)}</small>` : ""}</span>
  </label>`;
}

function environmentFields(source, values) {
  const options = source.environments
    .map(
      (mode) =>
        `<option value="${mode}" ${values.environment === mode ? "selected" : ""}>${environmentNames[mode]}</option>`,
    )
    .join("");
  return `<label class="field">开发工作区<select name="environment">${options}</select></label>
    <div class="podConfig">
    <p class="note">每个开发会话使用一个独立的 OpenSandbox Pod。${source.mounted ? "" : "含子模块或 LFS 的仓库需先在服务端配置只读卷。"}</p>
    ${kv("镜像", mono(source.image))}
    <div class="fields">
    ${field("cpu", "CPU 核数", values.cpu || cfg.pod_cpu, 1, cfg.pod_cpu)}
    ${field("memory_mb", "内存（MiB）", values.memory_mb || cfg.pod_memory, 256, cfg.pod_memory)}</div>
    <p class="note">每个开发 Pod 最多 ${cfg.pod_cpu} 核、${cfg.pod_memory / 1024} GiB 内存。</p></div>
    <div class="localConfig">
    <p class="note">使用 Bubblewrap 隔离命令，开发工作区位于服务器本机。</p>
    ${kv("本机上限", mono(cfg.cpu + " 核 · " + cfg.memory / 1024 + " GiB"))}
    <p class="note poolNote">可额外分派远程命令。远程命令只接收显式上传的输入，不共享本机挂载。</p></div>`;
}

function mountFields(source, values) {
  const rows = Object.entries(source.resources).map(([name, item]) =>
    projectCheck(
      "resources",
      name,
      mono("/refs/" + name) +
        (!item.exists
          ? badge("failed", "路径不可用")
          : item.required
            ? '<small class="podConfig">Pod 必需</small>'
            : ""),
      item.path,
      values.resources.includes(name),
    ),
  );
  return rows.length
    ? `<p class="note">勾选的文件或目录将只读挂载到沙盒。<span class="podConfig">已发布的依赖随 Pod 环境一起挂载。</span></p>
    ${rows.join("")}`
    : '<p class="info">此仓库暂未授权外部资源。可在服务端配置该仓库的 resources 后再选择挂载。</p>';
}

function ruleFields(source, values) {
  const review = source.review;
  const checks = source.defaults.checks
    .map((name) => projectCheck("checks", name, esc(name), "", values.checks.includes(name)))
    .join("");
  return `<label class="field">验收要求（可选）
    <textarea name="acceptance" maxlength="2000" placeholder="描述必须满足的行为、边界和测试证据">${esc(values.acceptance)}</textarea></label>
    <p class="note">开发和验收会收到相同的要求。单会话模式不派独立验收。</p>
    ${checks ? `<h3>固定测试</h3>${checks}` : ""}
    ${
      review
        ? `<div class="podConfig"><h3>Pod 受控测试</h3>
      <p class="note">由独立的验收 Pod 执行服务端脚本，使用 ${review.cpu} 核和 ${review.memory_mb / 1024} GiB 内存。${review.suites.length ? "可在运行方式中追加 " + esc(review.suites.join("、")) + " 测试。" : ""}</p>
      ${field("seconds", "单次测试超时（秒）", values.seconds || review.seconds, 1, review.seconds)}
      ${review.parallel ? projectCheck("parallel_review", "on", "并行验收", "单项分配 2 个验收 Agent，整合分配 3 个，共享测试结果。", values.environment === "pod" ? values.parallel_review : source.defaults.parallel_review) : ""}</div>`
        : ""
    }
    ${!checks ? `<p class="note ${review ? "localConfig" : ""}">当前环境没有固定测试，独立验收 Agent 将根据任务自行验证。</p>` : ""}`;
}

function adaptEnvironment(form, source) {
  const mode = form.elements.environment.value;
  const pod = mode === "pod";
  for (const [selector, visible] of [
    [".podConfig", pod],
    [".localConfig", !pod],
    [".poolNote", mode === "pool"],
  ]) {
    form.querySelectorAll(selector).forEach((el) => {
      el.hidden = !visible;
      el.querySelectorAll("input").forEach((input) => {
        input.disabled = !visible;
      });
    });
  }
  form.querySelectorAll("input[name=resources]").forEach((input) => {
    if (!source.resources[input.value].required) return;
    if (pod && !input.disabled) {
      input.dataset.local = input.checked ? "1" : "0";
      input.checked = true;
    } else if (!pod && input.disabled) input.checked = input.dataset.local === "1";
    input.disabled = pod;
  });
}

async function editProject(id) {
  const previous = $(".projectTools");
  const { repositories, projects, unavailable } = await api("project-options");
  if (!$panel.open || !previous?.isConnected) return;
  const keys = Object.keys(repositories);
  if (id && (!Object.hasOwn(projects, id) || !Object.hasOwn(repositories, projects[id].repository)))
    throw Error("项目或仓库已变更，请刷新页面并检查授权");
  const first = id ? projects[id].repository : keys.find((k) => !Object.hasOwn(projects, k)) || keys[0];
  const tabs = [
    ["basic", "基本信息"],
    ["environment", "开发环境"],
    ["mounts", "只读资源"],
    ["rules", "验收规则"],
  ];
  panel(
    id ? "编辑项目" : "新建项目",
    `<form data-form="project" data-id="${id || ""}">
    <nav class="projectTabs">${tabs
      .map(
        ([key, title]) => `<button type="button" data-act="project-tab" data-id="${key}">${title}</button>`,
      )
      .join("")}</nav>
    <div class="projectBody">
      <section data-section="basic">
        <label class="field">源码仓库<select name="repository" ${id ? "disabled" : ""}>
          ${keys.map((k) => `<option value="${k}" ${k === first ? "selected" : ""}>${esc(repositories[k].defaults.name)} · ${k}</option>`).join("")}
        </select></label>
        <div class="sourceInfo"></div>
        ${id ? "" : '<p class="note">找不到仓库？将 Git 工作副本放入服务端数据目录的 repositories/ 下，然后重新打开此页。</p>'}
        <div class="fields">
          <label class="field">项目名称<input name="title" required maxlength="100"></label>
          <label class="field">项目 ID<input name="key" required maxlength="40" pattern="[a-zA-Z][a-zA-Z0-9_\\-]{0,39}" title="以字母开头，可用字母、数字、短横线、下划线" ${id ? "readonly" : ""}></label>
        </div>
        <label class="field">项目约定<textarea name="brief" required maxlength="4000"></textarea></label>
      </section>
      ${tabs
        .slice(1)
        .map(([key]) => `<section data-section="${key}"></section>`)
        .join("")}
    </div>
    <div class="row projectActions"><button type="button" class="ghost" data-act="preferences" data-id="projects">${icon("back")}项目列表</button>
      <button class="primary" type="submit">${id ? "保存更改" : "创建项目"}</button></div>
    </form>`,
  );
  $panel.classList.add("projectEditor");
  const form = $panel.querySelector("form"),
    inputs = form.elements;
  function selectSource() {
    const key = inputs.repository.value,
      source = repositories[key];
    const values = id ? projects[id] : source.defaults;
    const used = (key) => Object.hasOwn(projects, key) || Object.hasOwn(unavailable, key);
    let next = key;
    for (let n = 2; used(next); n++) next = key.slice(0, 34) + "-" + n;
    inputs.key.value = id || next;
    inputs.title.value = values.name;
    inputs.brief.value = values.brief;
    $(".sourceInfo").innerHTML =
      `<span>${icon("branch")}${source.revision ? mono(source.revision.slice(0, 12)) : badge("failed", "无法读取 HEAD")}</span> ${esc(source.path)}`;
    form.querySelector("[type=submit]").disabled = !source.revision;
    $('[data-section="environment"]').innerHTML = environmentFields(source, values);
    $('[data-section="mounts"]').innerHTML = mountFields(source, values);
    $('[data-section="rules"]').innerHTML = ruleFields(source, values);
    inputs.environment.onchange = () => adaptEnvironment(form, source);
    adaptEnvironment(form, source);
  }
  inputs.repository.onchange = selectSource;
  selectSource();
  projectTab("basic");
  form.addEventListener(
    "invalid",
    (e) => {
      const first = form.querySelector(":invalid");
      if (first === e.target) projectTab(first.closest("section").dataset.section);
    },
    true,
  );
}
async function saveProject(form) {
  const data = new FormData(form),
    id = form.dataset.id;
  const values = {
    repository: form.elements.repository.value,
    name: data.get("title"),
    brief: data.get("brief"),
    acceptance: data.get("acceptance"),
    environment: data.get("environment"),
    resources: Array.from(form.querySelectorAll("input[name=resources]:checked"), (el) => el.value),
    checks: data.getAll("checks"),
    cpu: +data.get("cpu") || null,
    memory_mb: +data.get("memory_mb") || null,
    parallel_review: data.has("parallel_review"),
    seconds: +data.get("seconds") || null,
  };
  if (!id) values.id = data.get("key");
  const result = await api(id ? "projects/" + id : "projects", values);
  if (form.isConnected) {
    if (drafts.get(result.id)?.harness?.check_suite && values.environment !== "pod")
      delete drafts.get(result.id).harness.check_suite;
    await switchProject(result.id);
  } else await refresh(true);
  notify(id ? "项目已保存，下次启动会话时生效" : "项目已创建");
}
