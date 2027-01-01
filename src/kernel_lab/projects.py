"""Project settings select operator-approved capabilities. Never persist a copy of a credential."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, TypeAdapter

from . import repo, sources
from .config import Goal, Mount, Project, Repository, Settings, Slug, Strict
from .delivery import Delivery
from .records import write


class Selection(Strict):
    repository: Slug | None = None
    main: Repository | None = None
    mounts: list[Mount] | None = Field(default=None, max_length=80)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    brief: Goal
    acceptance: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""
    environment: Literal["local", "pool", "pod"]
    resources: list[Slug] = []
    checks: list[str] = []
    cpu: int | None = Field(default=None, ge=1)
    memory_mb: int | None = Field(default=None, ge=256)
    seconds: int | None = Field(default=None, ge=1)
    parallel_review: bool = False

    @classmethod
    def defaults(cls, key, source):
        check = source.pod_check
        mounts = (
            [declared_mount(source, name) for name in source.resource_names] if source.mounts else None
        )
        return cls(
            repository=key,
            main=source.main,
            mounts=mounts,
            name=source.name,
            brief=source.brief,
            environment="pod" if source.pod_development else "pool" if source.use_pool else "local",
            resources=[] if mounts is not None else source.resource_names,
            checks=list(source.checks),
            cpu=source.pod_cpu,
            memory_mb=source.pod_memory_mb,
            seconds=check.seconds if check else None,
            parallel_review=bool(check and check.parallel_review),
        )


class NewProject(Selection):
    id: Slug


class Saved(Strict):
    selection: Selection
    # An operator changing the source behind an ID must not rebind its delivery history.
    repo: Path


def environments(source):
    modes = ["local"]
    if source.use_pool:
        modes.append("pool")
    if source.pod_development:
        modes.append("pod")
    return modes


def declared_mount(source, name):
    if name in source.mounts:
        return source.mounts[name]
    return Mount(name=name, location=str(source.resources[name]), target=source.target(name))


def resource_option(source, name, path):
    item = declared_mount(source, name)
    aliases = source.inputs.aliases if source.inputs else {}
    return dict(
        path=item.location,
        ref=item.ref,
        purpose=item.purpose,
        use_alias=item.use_alias,
        git=(path / ".git").exists(),
        exists=path.exists(),
        target=item.target,
        alias=aliases.get(name),
        required=name in aliases,
    )


def required(source):
    inputs = source.inputs
    if not inputs:
        return set()
    # A published volume layout and its admission policy are an indivisible set.
    if inputs.node_cache:
        return set(source.resources)
    return set(inputs.aliases) | set(inputs.frozen_refs)


def subset(names, allowed, label):
    if len(set(names)) != len(names) or not set(names) <= allowed.keys():
        raise ValueError(f"{label}重复或未授权")
    # Preserve the configured order of dependent tests.
    return {key: value for key, value in allowed.items() if key in names}


def resolve(settings, source, choice, data):
    if choice.environment not in environments(source):
        raise ValueError("仓库不支持该开发环境")
    pod = choice.environment == "pod"
    main = choice.main or source.main or Repository(location=str(source.repo))
    primary = sources.source_path(
        settings.access, main, data, [source.repo] if choice.repository else ()
    )
    inputs = source.inputs if pod else None
    if choice.mounts is None:
        # Older selections only stored resource names. Keep their existing authorization scope.
        selected = subset(choice.resources, source.resources | source.shared, "只读资源")
        if pod and not required(source) <= selected.keys():
            raise ValueError("旧配置缺少依赖，请在项目管理中设置挂载")
        resources = {key: path for key, path in source.resources.items() if key in selected}
        mounts = {key: declared_mount(source, key) for key in selected}
        external = [key for key in resources if mounts[key].ref]
    else:
        if choice.resources:
            raise ValueError("不能同时提交旧版和新版挂载配置")
        mounts = {m.name: m for m in choice.mounts}
        if len(mounts) != len(choice.mounts):
            raise ValueError("资源名称重复")
        resources = {}
        external = []
        for name, item in mounts.items():
            if item.shared:
                continue
            approved = source.resources.values() if choice.repository else ()
            if item.ref:
                path = sources.source_path(settings.access, item, data, approved)
                if path == primary:
                    raise ValueError("主仓库已经挂载，无需再次添加")
            else:
                path = sources.local_path(settings.access, item.location, approved)
            resources[name] = path
            if item.ref or path != source.resources.get(name):
                external.append(name)
        if inputs:
            aliases = {
                k: v
                for k, v in inputs.aliases.items()
                if k in resources and mounts[k].use_alias and mounts[k].target != v
            }
            frozen = [k for k in inputs.frozen_refs if k in resources and k not in external]
            if inputs.baseline:
                inputs.baseline.inputs(frozen)
            if any(
                key in external
                and mount.startswith("/work/")
                and not mounts[key].ref
                and not resources[key].is_dir()
                for key, mount in aliases.items()
            ):
                raise ValueError("工作区文件别名必须使用已发布的原始文件，请更换资源名称")
            inputs = inputs.model_copy(update={"aliases": aliases, "frozen_refs": frozen})
    checks = subset(choice.checks, source.checks, "固定测试")
    if not pod and (choice.cpu or choice.memory_mb):
        raise ValueError("只有开发 Pod 可以调整资源")
    if (choice.cpu or 0) > settings.pod_cpu or (choice.memory_mb or 0) > settings.pod_memory_mb:
        raise ValueError("开发 Pod 资源超出服务上限")
    check = source.pod_check if pod else None
    if choice.seconds and (not check or choice.seconds > check.seconds):
        raise ValueError("验收超时超出配置范围")
    if choice.parallel_review and not (check and check.parallel_review):
        raise ValueError("当前环境未开放独立验收工作区")
    if check:
        check = check.model_copy(
            update=dict(
                seconds=choice.seconds or check.seconds,
                parallel_review=choice.parallel_review,
                build_workspace=check.build_workspace and choice.parallel_review,
            )
        )
    brief = choice.brief
    if choice.acceptance:
        brief += "\n\n验收要求\n" + choice.acceptance
    if len(brief) > 4000:
        raise ValueError("项目约定与验收要求合计不能超过 4000 字")
    return Project(
        repo=primary,
        main=main,
        mounts=mounts,
        external=external,
        excluded=sorted(source.resources.keys() - resources.keys()),
        name=choice.name,
        brief=brief,
        resources=resources,
        checks=checks,
        use_pool=choice.environment == "pool" or (pod and source.use_pool),
        pod_development=pod,
        pod_cpu=choice.cpu,
        pod_memory_mb=choice.memory_mb,
        inputs=inputs,
        pod_check=check,
    )


def inspect_source(project):
    sources.update(project.repo, project.main.location)
    repo.revision(project.repo, project.reference)
    for key, item in project.mounts.items():
        if item.shared:
            continue
        path = project.resources[key]
        if item.ref:
            sources.update(path, item.location)
            repo.revision(path, item.ref)
        elif key in project.external and (path / ".git").exists():
            raise ValueError("Git 工作副本请放在「其他仓库」中，以便固定版本")
        elif not (path.is_dir() or path.is_file()):
            raise ValueError(f"找不到只读资源 {key}")
    missing = [name for name, path in project.resources.items() if not path.exists()]
    if missing:
        raise ValueError("找不到只读资源 " + "、".join(missing))
    if project.pod_check and (script := project.pod_check.verifier) and not script.is_file():
        raise ValueError("找不到受控验收脚本")


def custom(settings, choice, data):
    if not choice.main:
        raise ValueError("请填写主仓库")
    path = sources.source_path(settings.access, choice.main, data)
    return Project(
        name=choice.name,
        brief=choice.brief,
        repo=path,
        pod_development=bool(settings.executor and settings.pool),
        use_pool=bool(settings.pool),
        inputs=settings.default_inputs,
    )


class Projects:
    def __init__(self, settings: Settings, root: Path):
        self.registered = settings.projects | settings.repositories
        self.data = root.resolve().parent
        self.settings = settings.model_copy(
            update={"projects": settings.projects.copy(), "repositories": {}}
        )
        self.path = root / "projects.json"
        self.codec = TypeAdapter(dict[Slug, Saved])
        self.saved = self.codec.validate_json(self.path.read_bytes()) if self.path.exists() else {}
        self.choices = {}
        self.unavailable = {}
        for key, entry in self.saved.items():
            selection = entry.selection
            try:
                source = self.source(selection)
                project = resolve(settings, source, selection, self.data)
                if project.repo.resolve() != entry.repo:
                    raise ValueError("原仓库已移除或更换，请检查服务端授权")
                if key in self.registered and key != selection.repository:
                    raise ValueError("项目 ID 与其他已登记仓库冲突")
                self.settings.projects[key] = project
                self.choices[key] = selection
            except ValueError as exc:
                self.unavailable[key] = str(exc)
                self.settings.projects.pop(key, None)
        for key in self.settings.projects.keys() - self.choices.keys():
            self.choices[key] = Selection.defaults(key, self.registered[key])

    def source(self, choice):
        if choice.repository is None:
            return custom(self.settings, choice, self.data)
        if choice.repository not in self.registered:
            raise ValueError("仓库配置已移除")
        return self.registered[choice.repository]

    def options(self):
        sources = {}
        for key, source in self.registered.items():
            try:
                revision = repo.revision(source.repo, source.reference)
            except (RuntimeError, ValueError):
                revision = None
            inputs, check = source.inputs, source.pod_check
            sources[key] = dict(
                defaults=Selection.defaults(key, source),
                path=str(source.repo),
                revision=revision,
                resources={
                    name: resource_option(source, name, path) for name, path in source.resources.items()
                }
                | {
                    name: dict(
                        shared=ref, target=source.target(name), purpose=source.mounts[name].purpose
                    )
                    for name, ref in source.shared.items()
                },
                environments=environments(source),
                image=(inputs and inputs.image)
                or (self.settings.executor.image if source.pod_development else None),
                mounted=bool(inputs),
                review=dict(
                    cpu=check.cpu,
                    memory_mb=check.memory_mb,
                    seconds=check.seconds,
                    parallel=check.parallel_review,
                    suites=list(check.suites),
                )
                if check
                else None,
            )
        settings = self.settings
        return dict(
            repositories=sources,
            projects=self.choices,
            unavailable=self.unavailable,
            roots=[str(p) for p in settings.access.roots],
            git_hosts=settings.access.git_hosts,
            environments=["local"]
            + (["pool"] if settings.pool else [])
            + (["pod"] if settings.pool and settings.executor else []),
            image=settings.executor.image if settings.executor else None,
            mounted=bool(settings.default_inputs),
        )

    def prepare(self, choice):
        source = self.source(choice)
        project = resolve(self.settings, source, choice, self.data)
        inspect_source(project)
        return project

    def validate(self, lab, harness, key, choice, project, *, create):
        # Recheck identity and active runs after the slow Git/volume checks, on the event loop.
        if create:
            if (
                key in self.choices
                or key in self.saved
                or (key in self.registered and key != choice.repository)
            ):
                raise ValueError("项目 ID 已被占用")
        else:
            old = self.choices.get(key)
            if not old or old.repository != choice.repository:
                raise ValueError("已有项目不能更换仓库，请新建项目")
            if lab.busy(key):
                raise ValueError("该项目有会话正在运行，请在结束后再保存")
        if (
            harness
            and harness.check_suite
            and (not project.pod_check or harness.check_suite not in project.pod_check.suites)
        ):
            raise ValueError("请先在运行方式中取消该项目的附加测试")
        store = Delivery(lab.root, key, project)
        if (
            key in lab.deliveries
            and store.path != lab.deliveries[key].path
            and (
                lab.deliveries[key].head()
                or any(r["spec"]["project"] == key for r in lab.records.values())
            )
        ):
            raise ValueError("该项目已有历史，换主仓库请新建项目")
        return store

    def save(self, lab, harness, key, choice, project, *, create):
        store = self.validate(lab, harness, key, choice, project, create=create)
        updated = self.saved | {key: Saved(selection=choice, repo=project.repo.resolve())}
        write(self.path, self.codec.dump_python(updated, mode="json"))
        self.saved = updated
        self.choices = self.choices | {key: choice}
        lab.deliveries[key] = store
        self.settings.projects = self.settings.projects | {key: project}
        return {"id": key}
