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
      <button type="button" class="ghost" data-act="project-builds" data-id="${p.id}">构建分析</button>
      <button type="button" data-act="project-edit" data-id="${p.id}">编辑</button></div></div>
      <p>${mono(p.id)} · ${esc(p.repo)}</p>
      <div class="projectFacts"><span>${environmentNames[env]}</span>
      <span>${Object.keys(p.resources).length} 项只读资源</span>
      <span>${p.checks.length ? p.checks.length + " 项固定测试" : "自主验收"}</span></div>
      <div class="projectRefs">${icon("branch")} ${esc(p.ref)} ${mono(p.revision?.slice(0, 12) || "不可用")} <span>lab/delivery</span> ${p.delivery ? mono(p.delivery.slice(0, 12)) : "尚无交付"}</div>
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
    <p class="note">开发和验收各自使用独立的 OpenSandbox Pod。验收只读挂载候选版本、基线和项目资料。${source.mounted ? "" : "普通 Git 项目会创建临时验收卷。子模块、LFS 和本机资料需要服务端配置只读卷。"}</p>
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
      <p class="note">验收环境执行服务端脚本。单独运行时使用 ${review.cpu} 核和 ${review.memory_mb / 1024} GiB 内存。使用任务 Pod 时，开发与验收共用该 Pod 的资源。${review.suites.length ? "可在运行方式中追加 " + esc(review.suites.join("、")) + " 测试。" : ""}</p>
      ${field("seconds", "单次测试超时（秒）", values.seconds || review.seconds, 1, review.seconds)}
      ${review.parallel ? projectCheck("parallel_review", "on", "独立验收工作区", "启用后，验收 Agent 在自己的容器中读取受控结果。关闭时使用受控测试的工作区。每次只派一个验收 Agent。", values.environment === "pod" ? values.parallel_review : source.defaults.parallel_review) : ""}</div>`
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
}

function inputField(name, text, value = "", placeholder = "", options = "required") {
  return `<label class="field">${text}<input name="${name}" value="${esc(value)}" placeholder="${esc(placeholder)}" ${options}></label>`;
}
const slugOptions =
  'required pattern="[a-zA-Z][a-zA-Z0-9_\\-]{0,39}" maxlength="40" title="以英文字母开头，可用字母、数字、短横线和下划线"';
const pathHint = 'required list="inputPaths" maxlength="2048"';
const purposeField = (key, value) =>
  inputField(key, "用途说明", value, "可选，将随实际路径传给 Agent", 'maxlength="1000"');

function directorySource(row, item, shares, form, source) {
  const node = row.querySelector("[name=storageNode]");
  const host = row.querySelector("[data-local]");
  const remote = row.querySelector("[data-remote]");
  const folders = row.querySelector("[name=share]");
  const path = row.querySelector("[name=subpath]");
  const tree = row.querySelector("[data-tree]");
  const toggle = row.querySelector("[data-browse]");
  const whole = row.querySelector("[name=wholeShare]");
  const saved = item.shared;
  const current = saved && shares.find((s) => s.uid === saved.uid && s.claim === saved.claim);
  const nodes = new Map(shares.map((s) => [s.address, s.node]));
  for (const [value, text] of nodes) node.add(new Option(text, value));
  if (saved && !current) node.add(new Option("共享已变更，请重新选择", "missing"));
  node.value = current?.address || (saved ? "missing" : "");
  node.closest("label").hidden = !saved && !shares.length;
  let request = 0;
  let browsing = null;
  path.value = saved?.subpath || "";
  whole.checked = !!current && !path.value;
  function validate() {
    path.disabled = !node.value;
    whole.closest("label").hidden = !!path.value || !folders.value;
    whole.disabled = whole.closest("label").hidden || !node.value;
    const pending = browsing !== null && browsing !== path.value;
    path.setCustomValidity(
      !node.value || !folders.value ? "" :
        pending ? "请先使用当前目录，或取消浏览以保留原选择" :
        !path.value && !whole.checked ? "选择子目录，或明确确认挂载整个共享目录" : "",
    );
  }
  function hide() {
    request++;
    browsing = null;
    tree.hidden = true;
    toggle.setAttribute("aria-expanded", "false");
    toggle.innerHTML = icon("folder") + "浏览";
    validate();
  }
  function changeNode(initial) {
    const useShare = !!node.value;
    hide();
    host.hidden = useShare;
    host.querySelector("input").disabled = useShare;
    remote.hidden = !useShare;
    for (const el of row.querySelectorAll("[data-convert], .alsoMount")) el.hidden = useShare;
    const options = shares.filter((s) => s.address === node.value);
    folders.replaceChildren(new Option(options.length ? "请选择共享目录" : "共享目录不可用", ""));
    for (const share of options) {
      const label = share.directory === share.share ? share.share : share.directory + " · " + share.share;
      const option = new Option(label, share.uid);
      option.dataset.claim = share.claim;
      folders.add(option);
    }
    folders.disabled = !useShare;
    if (initial && current) folders.value = current.uid;
    else if (options.length === 1) folders.selectedIndex = 1;
    if (!initial) whole.checked = false;
    toggle.disabled = !folders.value;
    validate();
    if (!initial && useShare && form.elements.environment.value !== "pod") {
      form.elements.environment.value = "pod";
      adaptEnvironment(form, source);
    }
  }
  node.onchange = () => changeNode(false);
  folders.onchange = () => {
    whole.checked = false;
    toggle.disabled = !folders.value;
    hide();
  };
  path.oninput = () => {
    whole.checked = false;
    hide();
  };
  whole.onchange = validate;
  const button = (text, click) => {
    const el = document.createElement("button");
    el.type = "button";
    el.className = "ghost";
    el.textContent = text;
    el.onclick = click;
    return el;
  };
  async function open(subpath, after = "") {
    const id = ++request;
    browsing = subpath;
    tree.hidden = false;
    toggle.textContent = "取消浏览";
    toggle.setAttribute("aria-expanded", "true");
    validate();
    if (!after) {
      tree.innerHTML = `<div class="folderNav"></div><div class="folderItems"></div><div role="status"></div>`;
      const nav = tree.querySelector(".folderNav");
      nav.append(button("根目录", () => open("")));
      const parts = subpath ? subpath.split("/") : [];
      parts.forEach((part, i) =>
        nav.append(" / ", button(part, () => open(parts.slice(0, i + 1).join("/")))),
      );
    }
    const status = tree.querySelector("[role=status]");
    const list = tree.querySelector(".folderItems");
    status.textContent = "正在读取目录…";
    try {
      const value = { ...sharedValue(row), subpath, after };
      const data = await api("storage/directories", value);
      if (request !== id || !row.isConnected) return;
      for (const name of data.children) {
        const child = button(name, () => open(subpath ? subpath + "/" + name : name));
        child.insertAdjacentHTML("afterbegin", icon("folder"));
        child.insertAdjacentHTML("beforeend", icon("more"));
        list.append(child);
      }
      if (data.more)
        list.append(button("显示更多", (e) => {
          e.currentTarget.remove();
          open(subpath, data.children.at(-1));
        }));
      status.textContent = list.childElementCount ? "" : "没有子目录";
      const choose = button(subpath ? "使用当前目录" : "挂载整个共享目录", () => {
        path.value = subpath;
        whole.checked = !subpath;
        hide();
      });
      choose.className = "primary";
      status.append(choose);
    } catch (err) {
      if (request !== id) return;
      status.textContent = err.message;
      status.append(button("返回根目录", () => open("")));
    }
  }
  toggle.onclick = () => (tree.hidden ? open(path.value) : hide());
  changeNode(true);
}

function sharedValue(row) {
  const option = row.querySelector("[name=share]").selectedOptions[0];
  return {
    uid: option.value,
    claim: option.dataset.claim,
    subpath: row.querySelector("[name=subpath]").value,
  };
}

function directoryFields(item) {
  return `<div class="storageFields">
    <label class="field">存储节点<select name="storageNode"><option value="">server 本机路径</option></select></label>
    <div data-local>${inputField("location", "服务端目录或文件", item.location, "填写绝对路径", pathHint)}</div>
    <div data-remote hidden>
      <label class="field">共享目录<select name="share" required></select></label>
      <label class="field">子目录<input name="subpath" maxlength="2048" placeholder="浏览选择或填写相对路径"></label>
      <button type="button" data-browse aria-expanded="false">${icon("folder")}浏览</button>
      <div data-tree hidden></div>
      <label class="alsoMount" data-whole><input type="checkbox" name="wholeShare">确认挂载整个共享目录</label>
      <small>选择共享目录会切换到独立 Pod。开发和验收按下方路径只读挂载。</small>
    </div>
  </div>`;
}

function mountRow(item, source) {
  const git = item.ref != null,
    known = Object.hasOwn(source.resources, item.name) && source.resources[item.name],
    alias = known?.alias;
  return `<fieldset class="mountRow" data-kind="${git ? "git" : "directory"}" data-alias="${item.use_alias !== false}">
    <div class="line">
      <strong>${icon(git ? "branch" : "folder")}<span>${esc(item.name || (git ? "新仓库" : "新目录"))}</span></strong>
      <div class="row">
        ${known?.git || git ? `<button type="button" class="ghost" data-convert>${git ? "改为目录" : "按 Git 固定版本"}</button>` : ""}
        <button type="button" data-remove class="ghost">移除</button>
      </div>
    </div>
    ${git ? inputField("location", "仓库路径或 HTTPS 地址", item.location, "本地 Git 工作副本或 HTTPS 地址", pathHint) : directoryFields(item)}
    <div class="fields">
      ${inputField("resourceName", "名称", item.name, "例如 sdk", slugOptions)}
      ${git ? inputField("resourceRef", "分支、标签或提交", item.ref, "HEAD") : ""}
      ${inputField("target", "沙盒挂载路径 · 只读", item.target, "填写绝对路径")}
    </div>
    ${purposeField("purpose", item.purpose)}
    ${alias ? `<label class="alsoMount"><input type="checkbox" name="useAlias" ${item.use_alias !== false ? "checked" : ""}>Pod 中同时挂载到 ${mono(alias)}</label>` : ""}
  </fieldset>`;
}
function mountValue(row) {
  const get = (name) => row.querySelector(`[name="${name}"]`);
  const shared = !!get("storageNode")?.value;
  return {
    name: get("resourceName").value.trim(),
    ...(shared ? { shared: sharedValue(row) } : { location: get("location").value.trim() }),
    ref: get("resourceRef")?.value.trim() ?? null,
    target: get("target").value.trim(),
    purpose: get("purpose").value.trim(),
    use_alias: get("useAlias")?.checked ?? row.dataset.alias === "true",
  };
}
function drawMounts(form, source, values, shares, error) {
  const items =
    values.mounts ??
    values.resources.map((name) => {
      const resource = source.resources[name];
      return { name, location: resource.path, shared: resource.shared, target: resource.target, purpose: resource.purpose, ref: resource.ref, use_alias: resource.use_alias };
    });
  for (const [key, kind, label, desc] of [
    ["repositories", "git", "仓库", "使用指定提交的只读副本，同轮开发和验收共用。"],
    ["directories", "directory", "目录", error || (shares.length ? "选择本机路径或存储节点的共享目录。" : "可挂载 SDK、模型库、工具链或单个文件。")],
  ]) {
    const section = form.querySelector(`[data-section="${key}"]`);
    section.innerHTML = `<div class="line mountHead"><span>${esc(desc)}</span><button type="button" data-add="${kind}">${icon("plus")}添加${label}</button></div>
      <div data-rows="${kind}"></div>`;
  }
  function update() {
    for (const row of form.querySelectorAll("[data-rows]")) {
      const key = row.closest("section").dataset.section;
      form.querySelector(`[data-id="${key}"] small`).textContent = row.childElementCount;
    }
  }
  function add(item, reveal) {
    const key = item.ref == null ? "directory" : "git";
    const rows = form.querySelector(`[data-rows="${key}"]`);
    rows.insertAdjacentHTML("beforeend", mountRow(item, source));
    const row = rows.lastElementChild,
      name = row.querySelector("[name=resourceName]"),
      target = row.querySelector("[name=target]");
    if (key === "directory") directorySource(row, item, shares, form, source);
    row.querySelector("[data-remove]").onclick = () => {
      row.remove();
      update();
    };
    const convert = row.querySelector("[data-convert]");
    if (convert)
      convert.onclick = () => {
        const value = mountValue(row);
        row.remove();
        add({ ...value, ref: value.ref == null ? "HEAD" : null }, true);
      };
    let suggested = "";
    name.oninput = () => {
      row.querySelector("strong span").textContent = name.value || "新挂载";
      if (!target.value || target.value === suggested) {
        suggested = name.value ? "/refs/" + name.value : "";
        target.value = suggested;
      }
    };
    if (reveal) {
      projectTab(rows.closest("section").dataset.section);
      row.scrollIntoView({ block: "nearest" });
      row.querySelector("label:not([hidden]) > select, input:not(:disabled)").focus({ preventScroll: true });
    }
    update();
  }
  for (const btn of form.querySelectorAll("[data-add]"))
    btn.onclick = () => add({ ref: btn.dataset.add === "git" ? "HEAD" : null }, true);
  items.forEach((item) => add(item, false));
  update();
}

async function editProject(id) {
  const previous = $(".projectTools");
  const [catalog, storage] = await Promise.all([
    api("project-options"),
    api("storage").catch((e) => ({ error: e.message })),
  ]);
  if (!$panel.open || !previous?.isConnected) return;
  const { repositories, projects, unavailable, roots, git_hosts } = catalog;
  const keys = Object.keys(repositories);
  if (
    id &&
    (!Object.hasOwn(projects, id) ||
      (projects[id].repository && !Object.hasOwn(repositories, projects[id].repository)))
  )
    throw Error("项目或仓库已变更，请刷新后检查授权");
  const first = id ? projects[id].repository || "" : "";
  const tabs = [
    ["basic", "主仓库"],
    ["repositories", "其他仓库"],
    ["directories", "其他目录"],
    ["environment", "开发环境"],
    ["rules", "验收规则"],
  ];
  const paths = [
    ...new Set([
      ...roots,
      ...Object.values(repositories).flatMap((r) => [
        r.path,
        ...Object.values(r.resources).map((v) => v.path).filter(Boolean),
      ]),
    ]),
  ];
  panel(
    id ? "编辑项目" : "新建项目",
    `<form data-form="project" data-id="${id || ""}">
    <datalist id="inputPaths">${paths.map((p) => `<option value="${esc(p)}"></option>`).join("")}</datalist>
    <nav class="projectTabs">${tabs.map(([key, title]) => `<button type="button" data-act="project-tab" data-id="${key}">${title}<small></small></button>`).join("")}</nav>
    <div class="projectBody">
      <section data-section="basic">
        <label class="field">项目预设<select name="repository" ${id ? "disabled" : ""}>
          <option value="">自定义路径与挂载</option>
          ${keys.map((k) => `<option value="${k}" ${k === first ? "selected" : ""}>${esc(repositories[k].defaults.name)} · ${k}</option>`).join("")}
        </select></label>
        <div class="fields">
          ${inputField("title", "项目名称", "", "填写名称", 'required maxlength="100"')}
          ${inputField("key", "项目 ID", "", "英文字母开头", slugOptions + (id ? " readonly" : ""))}
        </div>
        ${inputField("mainLocation", "主仓库路径或 HTTPS 地址", "", "本地 Git 工作副本或 HTTPS 地址", pathHint)}
        <details class="sourcePaths"><summary>可用路径和 Git 站点</summary>
          <div>${[...roots, ...git_hosts].map(mono).join("") || "使用服务端配置的项目预设"}</div>
        </details>
        <div class="fields">
          ${inputField("mainRef", "分支、标签或提交", "HEAD")}
          <label class="field">沙盒工作区<input readonly value="/work"></label>
        </div>
        ${purposeField("mainPurpose", "")}
        <label class="field">项目约定<textarea name="brief" required maxlength="4000"></textarea></label>
      </section>
      ${tabs
        .slice(1)
        .map(([key]) => `<section data-section="${key}"></section>`)
        .join("")}
    </div>
    <div class="row projectActions">
      <button type="button" class="ghost" data-act="preferences" data-id="projects">${icon("back")}项目列表</button>
      <button class="primary" type="submit">${id ? "保存更改" : "创建项目"}</button>
    </div>
  </form>`,
  );
  $panel.classList.add("projectEditor");
  const form = $panel.querySelector("form"),
    inputs = form.elements;
  function selectSource() {
    const key = inputs.repository.value;
    const source = key
      ? repositories[key]
      : {
          ...catalog,
          resources: {},
          path: "",
          defaults: {
            name: "",
            resources: [],
            checks: [],
            environment: "local",
            brief: "遵循仓库约定，按任务要求开发并验证。",
          },
        };
    const values = id ? projects[id] : source.defaults;
    const used = (key) => Object.hasOwn(projects, key) || Object.hasOwn(unavailable, key);
    let next = key;
    for (let n = 2; used(next); n++) next = key.slice(0, 34) + "-" + n;
    inputs.key.value = id || next;
    inputs.title.value = values.name;
    inputs.brief.value = values.brief;
    inputs.mainLocation.value = values.main?.location || source.path;
    inputs.mainRef.value = values.main?.ref || "HEAD";
    inputs.mainPurpose.value = values.main?.purpose || "";
    const shares = source.environments.includes("pod") && !storage.error ? storage : [];
    const registered = storage.length ? "已登记 " + storage.map(s => s.node + " · " + s.directory).join("、") + "。" : "";
    const issue = storage.error || (!source.environments.includes("pod") &&
      registered + (catalog.image ? "该项目预设未开放独立 Pod，无法使用共享目录。" : "请在服务端配置 [executor]，或首次安装时指定 --executor-image。"));
    drawMounts(form, source, values, shares, issue);
    $('[data-section="environment"]').innerHTML = environmentFields(source, values);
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
      if (form.querySelector(":invalid") === e.target)
        projectTab(e.target.closest("section").dataset.section);
    },
    true,
  );
}
async function saveProject(form) {
  const data = new FormData(form),
    id = form.dataset.id;
  const values = {
    repository: form.elements.repository.value || null,
    main: { location: data.get("mainLocation"), ref: data.get("mainRef"), purpose: data.get("mainPurpose") },
    mounts: Array.from(form.querySelectorAll(".mountRow"), mountValue),
    name: data.get("title"),
    brief: data.get("brief"),
    acceptance: data.get("acceptance"),
    environment: data.get("environment"),
    checks: data.getAll("checks"),
    cpu: +data.get("cpu") || null,
    memory_mb: +data.get("memory_mb") || null,
    parallel_review: data.has("parallel_review"),
    seconds: +data.get("seconds") || null,
  };
  if (!id) values.id = data.get("key");
  if (values.environment !== "pod" && values.mounts.some((m) => m.shared)) {
    projectTab("environment");
    throw Error("共享目录只在独立 Pod 中可用，请选择独立 Pod 或移除共享目录");
  }
  const button = form.querySelector("[type=submit]"),
    label = button.textContent;
  button.textContent = "正在核对配置…";
  $("#panelError").hidden = true;
  let result;
  try {
    result = await api(id ? "projects/" + id : "projects", values);
  } finally {
    button.textContent = label;
  }
  if (form.isConnected) {
    if (drafts.get(result.id)?.harness?.check_suite && values.environment !== "pod")
      delete drafts.get(result.id).harness.check_suite;
    await switchProject(result.id);
  } else await refresh(true);
  notify(id ? "项目已保存，下次启动会话时生效" : "项目已创建");
}
