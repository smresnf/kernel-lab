"""Project settings select operator-approved capabilities. Never persist a copy of a credential."""

import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, TypeAdapter

from . import repo
from .config import Goal, Project, Settings, Slug, Strict
from .delivery import Delivery
from .runtime import write


class Selection(Strict):
    repository: Slug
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
        return cls(
            repository=key,
            name=source.name,
            brief=source.brief,
            environment="pod" if source.pod_development else "pool" if source.use_pool else "local",
            resources=list(source.resources),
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


def resolve(settings, source, choice):
    if choice.environment not in environments(source):
        raise ValueError("仓库不支持该开发环境")
    pod = choice.environment == "pod"
    resources = subset(choice.resources, source.resources, "只读资源")
    checks = subset(choice.checks, source.checks, "固定测试")
    if pod and not required(source) <= resources.keys():
        raise ValueError("所选 Pod 环境需要完整挂载已发布的依赖")
    if not pod and (choice.cpu or choice.memory_mb):
        raise ValueError("只有开发 Pod 可以调整资源")
    if (choice.cpu or 0) > settings.pod_cpu or (choice.memory_mb or 0) > settings.pod_memory_mb:
        raise ValueError("开发 Pod 资源超出服务上限")
    check = source.pod_check if pod else None
    if choice.seconds and (not check or choice.seconds > check.seconds):
        raise ValueError("验收超时超出配置范围")
    if choice.parallel_review and not (check and check.parallel_review):
        raise ValueError("当前环境未开放并行验收")
    if check:
        check = check.model_copy(
            update=dict(seconds=choice.seconds or check.seconds, parallel_review=choice.parallel_review)
        )
    brief = choice.brief
    if choice.acceptance:
        brief += "\n\n验收要求\n" + choice.acceptance
    if len(brief) > 4000:
        raise ValueError("项目约定与验收要求合计不能超过 4000 字")
    return Project(
        repo=source.repo,
        name=choice.name,
        brief=brief,
        resources=resources,
        checks=checks,
        use_pool=choice.environment == "pool" or (pod and source.use_pool),
        pod_development=pod,
        pod_cpu=choice.cpu,
        pod_memory_mb=choice.memory_mb,
        inputs=source.inputs if pod else None,
        pod_check=check,
    )


def inspect_source(project):
    repo.revision(project.repo)
    missing = [name for name, path in project.resources.items() if not path.exists()]
    if missing:
        raise ValueError("找不到只读资源 " + "、".join(missing))
    if project.pod_check and (script := project.pod_check.verifier) and not script.is_file():
        raise ValueError("找不到受控验收脚本")


def entries(parent):
    """Only immediate, real entries in the server's dedicated catalog. No symlinks."""
    if parent.is_dir() and parent.resolve() == parent:
        for path in sorted(parent.iterdir()):
            if not path.is_symlink() and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,39}", path.name):
                yield path


def catalog(data, registered):
    sources = registered.copy()
    for path in entries(data / "repositories"):
        git = path / ".git"
        if path.name in sources or not git.is_dir() or git.is_symlink():
            continue
        refs = entries(data / "resources" / path.name)
        sources[path.name] = Project(
            repo=path,
            name=path.name,
            brief="遵循仓库约定，按任务要求开发并验证。",
            resources={p.name: p for p in refs if p.is_file() or p.is_dir()},
        )
    return sources


class Projects:
    def __init__(self, settings: Settings, root: Path):
        self.registered = settings.projects | settings.repositories
        self.data = root.resolve().parent
        sources = catalog(self.data, self.registered)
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
            source = sources.get(selection.repository)
            try:
                if not source or source.repo.resolve() != entry.repo:
                    raise ValueError("原仓库已移除或更换，请检查服务端授权")
                if key in self.registered and key != selection.repository:
                    raise ValueError("项目 ID 与其他已登记仓库冲突")
                self.settings.projects[key] = resolve(settings, source, selection)
                self.choices[key] = selection
            except ValueError as exc:
                self.unavailable[key] = str(exc)
                self.settings.projects.pop(key, None)
        for key in self.settings.projects.keys() - self.choices.keys():
            self.choices[key] = Selection.defaults(key, sources[key])

    def options(self):
        sources = {}
        for key, source in catalog(self.data, self.registered).items():
            try:
                revision = repo.revision(source.repo)
            except (RuntimeError, ValueError):
                revision = None
            inputs, check = source.inputs, source.pod_check
            locked = required(source)
            sources[key] = dict(
                defaults=Selection.defaults(key, source),
                path=str(source.repo),
                revision=revision,
                resources={
                    name: dict(path=str(path), exists=path.exists(), required=name in locked)
                    for name, path in source.resources.items()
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
        return dict(repositories=sources, projects=self.choices, unavailable=self.unavailable)

    def prepare(self, choice):
        source = catalog(self.data, self.registered).get(choice.repository)
        if not source:
            raise ValueError("请选择已授权的仓库")
        project = resolve(self.settings, source, choice)
        inspect_source(project)
        return project

    def save(self, lab, harness, key, choice, project, *, create):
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
            if any(run.spec.project == key for run in lab.active.values()):
                raise ValueError("该项目有会话正在运行，请在结束后再保存")
        if (
            harness
            and harness.check_suite
            and (not project.pod_check or harness.check_suite not in project.pod_check.suites)
        ):
            raise ValueError("请先在运行方式中取消该项目的附加测试")
        store = Delivery(lab.root, key, project)
        if key in lab.deliveries and store.path != lab.deliveries[key].path:
            raise ValueError("仓库路径已改变，不能复用原有交付历史")
        updated = self.saved | {key: Saved(selection=choice, repo=project.repo.resolve())}
        write(self.path, self.codec.dump_python(updated, mode="json"))
        self.saved = updated
        self.choices = self.choices | {key: choice}
        lab.deliveries[key] = store
        self.settings.projects = self.settings.projects | {key: project}
        return {"id": key}
