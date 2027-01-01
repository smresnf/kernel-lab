"""Operator trust boundaries and user-selected project inputs."""

import os
import re
import tomllib
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

from . import sources
from .models import Choices, Effort

# OpenSandbox can wait 600 s for scheduling. Leave time for endpoint publication.
POD_START_SECONDS = 660

Slug = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,39}$")]
Goal = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Service(Strict):
    domain: str = Field(pattern=r"^127\.0\.0\.1:[0-9]{1,5}$")
    key_file: Path


class PodCheck(Strict):
    image: str
    run_uid: int = Field(default=1000, ge=1)
    baseline_library: str | None = None
    cpu: int = Field(default=1, ge=1, le=64)
    memory_mb: int = Field(default=1024, ge=256)
    # A Pod may combine several independently bounded operator checks and a suite.
    command: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=65536)]
    verifier: Path | None = None
    test_timings: bool = False
    # Operator verifier can replay exact native cases on a clean baseline.
    compare_failures: bool = False
    # Existing project key for a review Pod separate from the controlled builder.
    parallel_review: bool = False
    # Builder protocol is opt-in. Old snapshot-only verifiers run normally without a PVC.
    build_workspace: bool = False
    build_snapshot: bool = Field(default=False, exclude=True)
    # Explicit operator protocol. Older one-shot checks keep their current behavior.
    phased_review: bool = False
    test_shards: int = Field(default=1, ge=1, le=8)
    compiler_inputs: list[str] = []
    # Ordinary checks depend on the commit and scope. Candidate checks using
    # live data run once on every request, even after an ordinary cache hit.
    live_checks: dict[
        Slug, Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=65536)]
    ] = {}
    # Inputs to a live-only Pod. Existing commands may compare both libraries.
    live_libraries: set[Literal["baseline", "candidate"]] = {"baseline", "candidate"}
    # Opt out when the main command still mixes ordinary and live tests.
    reuse_test_results: bool = True
    # Explicit operator protocol for complete, hermetic suites with declared runtime inputs.
    reuse_native_suites: bool = False
    suites: dict[
        Slug, Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16384)]
    ] = {}
    lane_suites: list[Slug] = []
    seconds: int = Field(default=90, ge=1, le=1800)

    @model_validator(mode="after")
    def source_mode(self):
        if self.reuse_native_suites and not (
            self.reuse_test_results and self.test_timings and self.verifier and self.baseline_library
        ):
            raise ValueError("跨提交测试复用需要受控脚本、候选库和逐项测试记录")
        if self.compare_failures and not (self.verifier and self.test_timings):
            raise ValueError("失败对照需要受控脚本和逐项测试记录")
        if self.phased_review and not (self.verifier and self.test_timings and self.baseline_library):
            raise ValueError("分阶段验收需要受控脚本、逐项测试记录和候选库")
        if self.test_shards > 1 and not self.phased_review:
            raise ValueError("测试分片需要分阶段验收")
        for pattern in self.compiler_inputs:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError("无效的编译输入路径表达式") from exc
        if self.build_workspace and not (
            self.parallel_review and self.verifier and self.compiler_inputs
        ):
            raise ValueError("持久构建需要独立验收、受控脚本和允许增量编译的输入范围")
        if self.verifier and not self.verifier.is_absolute():
            raise ValueError("验收脚本需要绝对路径")
        if self.baseline_library is not None:
            path = Path(self.baseline_library)
            if (
                not path.parts
                or path.is_absolute()
                or ".." in path.parts
                or str(path) != self.baseline_library
            ):
                raise ValueError("基线库必须是 /out 中的相对路径")
        if not set(self.lane_suites) <= self.suites.keys():
            raise ValueError("按任务选择反例的套件必须已配置")
        return self


class CacheRelease(Strict):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    dependencies: str = Field(pattern=r"^[0-9a-f]{64}$")
    resources: list[Slug]
    claims: dict[
        Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.-]{0,252}$")],
        Annotated[str, StringConstraints(pattern=r"^kl-cache-[0-9a-f]{32}$")],
    ] = Field(min_length=1)


class ImageRepository(Strict):
    # Private, operator-controlled repositories. The two endpoints share storage.
    publisher: str = Field(pattern=r"^127\.0\.0\.1:[0-9]{1,5}/[a-z0-9][a-z0-9/_-]*$")
    reader: str = Field(pattern=r"^127\.0\.0\.1:[0-9]{1,5}/[a-z0-9][a-z0-9/_-]*$")
    crane: Path
    auth: Path


class ImageCache(ImageRepository):
    base: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    cache_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    git_cache: bool = False


Claim = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.-]{0,62}$")]


class BuildBaseline(Strict):
    script: Slug
    # Additional frozen files needed by the independent build. None keeps the legacy full set.
    files: list[Slug] | None = None
    new_sources: list[Annotated[str, StringConstraints(pattern=r"^\.[a-zA-Z0-9_+-]+$")]] = []
    targets: list[Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_./+-]+$")]] = Field(
        min_length=1
    )

    def inputs(self, frozen):
        if self.script not in frozen:
            raise ValueError("基线构建需要固定构建脚本")
        if self.files is None:
            return sorted(frozen)
        required = {self.script, *self.files}
        if not required.issubset(frozen):
            raise ValueError("基线构建依赖的固定文件未授权或已移除")
        return sorted(required)


class PodInputs(Strict):
    baseline: BuildBaseline | None = None
    exports: dict[Slug, Path] = {}
    # A dedicated PVC exposes exactly the export root, never the staging share.
    export_claims: dict[Slug, Claim] = {}
    manage_layouts: bool = False
    # Parse stored project settings without re-enabling the retired cache transports.
    ccache_seed: Slug | None = Field(default=None, exclude=True)
    frozen_refs: list[Slug] = []
    node_cache: Path | None = None
    ccache_ref: str | None = Field(default=None, exclude=True)
    node_ccache: bool = Field(default=False, exclude=True)
    image_inputs: ImageCache | None = None
    claim: Claim
    staging: Path
    aliases: dict[Slug, str] = {}
    image: str | None = None
    probe: Goal | None = None
    before_commit: Goal | None = None
    hook_env: Goal | None = None
    hooks: str | None = Field(default=None, pattern=r"^[.a-zA-Z0-9_-]+$")

    @model_validator(mode="after")
    def check_exports(self):
        if (
            not self.export_claims.keys() <= self.exports.keys()
            or self.claim in self.export_claims.values()
        ):
            raise ValueError("独立共享卷需要对应的授权目录，不能使用输入暂存卷")
        if len(set(self.exports.values())) != len(self.exports):
            raise ValueError("每个共享目录只能对应一个来源")
        for path in self.exports.values():
            if not path.is_absolute() or ".." in path.parts or path in (Path("/"), Path.home()):
                raise ValueError("共享目录必须使用独立的绝对路径")
        return self

    def export_for(self, path):
        return max(
            (k for k, root in self.exports.items() if path.is_relative_to(root)),
            key=lambda k: len(self.exports[k].parts),
            default=None,
        )


Purpose = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]
Location = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
Ref = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class Access(Strict):
    roots: list[Path] = []
    git_hosts: list[str] = []

    @model_validator(mode="after")
    def dedicated(self):
        for path in self.roots:
            if not path.is_absolute() or path.resolve() != path or path in (Path("/"), Path.home()):
                raise ValueError("请授权独立的项目目录")
        return self


class Repository(Strict):
    location: Location
    ref: Ref = "HEAD"
    purpose: Purpose = ""


class SharedDirectory(Strict):
    """Identity of a registered PVC and a relative directory inside that share."""

    claim: Claim
    uid: Annotated[str, StringConstraints(pattern=r"^[a-f0-9-]{36}$")]
    subpath: str = Field(default="", max_length=2048)

    @model_validator(mode="after")
    def check_path(self):
        if self.subpath and any(
            not part
            or part in (".", "..", ".git", ".ssh", ".gnupg")
            or re.search(r"[\\:\x00-\x1f\x7f]", part)
            or len(part.encode("utf-8")) > 255
            for part in self.subpath.split("/")
        ):
            raise ValueError("共享子目录必须是共享根目录内的相对路径")
        return self


class Mount(Strict):
    name: Slug
    location: Location | None = None
    shared: SharedDirectory | None = None
    target: Location
    purpose: Purpose = ""
    use_alias: bool = True
    # A ref identifies a repository. Directories and individual files have no Git revision.
    ref: Ref | None = None

    @model_validator(mode="after")
    def check_origin(self):
        if (self.location is None) == (self.shared is None) or (self.shared and self.ref):
            raise ValueError("请选择唯一的目录来源，仓库不能引用共享卷")
        return self


class Project(Strict):
    model_config = ConfigDict(hide_input_in_errors=True)

    name: str
    repo: Path
    main: Repository | None = None
    mounts: dict[Slug, Mount] = {}
    external: list[Slug] = []
    excluded: list[Slug] = []
    revisions: dict[Slug, str] = {}
    brief: Goal
    resources: dict[Slug, Path] = {}
    checks: dict[str, Goal] = {}
    use_pool: bool = False
    pod_development: bool = False
    pod_cpu: int | None = Field(default=None, ge=1, le=64)
    pod_memory_mb: int | None = Field(default=None, ge=256)
    inputs: PodInputs | None = None
    pod_check: PodCheck | None = None

    def target(self, name):
        return self.mounts[name].target if name in self.mounts else f"/refs/{name}"

    @property
    def shared(self):
        return {key: item.shared for key, item in self.mounts.items() if item.shared}

    @property
    def resource_names(self):
        return [*self.resources, *self.shared]

    @property
    def reference(self):
        return self.main.ref if self.main else "HEAD"

    def mount_manifest(self):
        """Container paths only. A resource name stays stable when the operator moves it."""
        entries = {}
        for name in self.resource_names:
            item = entries[name] = {"target": self.target(name)}
            if self.inputs and name in self.inputs.aliases:
                item["alias"] = self.inputs.aliases[name]
            if (mount := self.mounts.get(name)) and mount.shared:
                item["subpath"] = mount.shared.subpath
            if name in self.revisions:
                item["revision"] = self.revisions[name]
        return entries

    def instructions(self):
        lines = [self.brief, "", "本轮工作区（路径均位于沙盒内）"]
        main = self.main.purpose if self.main else ""
        lines.append(f"主仓库 /work · {self.reference} · " + (main or "开发与交付对象"))
        for name in self.resource_names:
            mount = self.mounts.get(name)
            desc = "其他仓库" if mount and mount.ref else "其他目录或文件"
            if mount and mount.shared:
                desc = "共享目录（仅在 Pod 内可用）"
            line = f"{desc} {name} · 只读 {self.target(name)}"
            if self.inputs and (alias := self.inputs.aliases.get(name)):
                line += f" · Pod 内另挂到 {alias}"
            if name in self.revisions:
                line += " · Git " + self.revisions[name]
            if mount and mount.purpose:
                line += " · " + mount.purpose
            lines.append(line)
        return "\n".join(lines)

    @model_validator(mode="after")
    def validate_paths(self):
        if self.mounts:
            sources.check_targets(
                (self.target(k) for k in self.resource_names), self.inputs.aliases if self.inputs else {}
            )
        if self.shared and not self.pod_development:
            raise ValueError("共享目录需要选择独立 Pod 开发环境")
        if self.shared.keys() & self.resources.keys() or any(
            k != m.name for k, m in self.mounts.items()
        ):
            raise ValueError("资源名称重复或不匹配")
        if self.inputs and any(s.claim == self.inputs.claim for s in self.shared.values()):
            raise ValueError("不能把输入暂存卷作为共享目录")
        if self.pod_development and self.resources and not self.inputs:
            raise ValueError("远程资料挂载需要配置只读 PVC")
        if self.pod_check:
            if not self.pod_development:
                raise ValueError("Pod 验收需要独立 Pod 开发环境")
            if not self.inputs and (
                self.pod_check.verifier
                or self.pod_check.baseline_library
                or self.pod_check.parallel_review
                or self.pod_check.test_timings
            ):
                raise ValueError("验收脚本、共享产物、独立验收 Pod 及逐项计时需要配置只读 PVC")
        paths = [self.repo, *self.resources.values()]
        if self.inputs:
            if not self.pod_development or self.inputs.hooks in (".", "..", ".git"):
                raise ValueError("无效的 Pod 或 Git hooks 配置")
            paths.append(self.inputs.staging)
            paths.extend(self.inputs.exports.values())
            if self.inputs.frozen_refs and not (
                self.inputs.image_inputs
                and self.inputs.image_inputs.git_cache
                and set(self.inputs.frozen_refs) <= self.resources.keys()
            ):
                raise ValueError("固定资料需要 Git 镜像缓存和已授权的文件")
            if recipe := self.inputs.baseline:
                recipe.inputs(self.inputs.frozen_refs)
                if not (
                    self.inputs.image_inputs
                    and self.inputs.image_inputs.git_cache
                    and recipe.script in self.inputs.frozen_refs
                    and self.pod_check
                    and self.inputs.image == self.pod_check.image
                    and re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", self.inputs.image)
                ):
                    raise ValueError("基线构建需要 Git 缓存、固定构建脚本和相同的摘要固定镜像")
            if channel := self.inputs.image_inputs:
                if not self.inputs.node_cache or not self.pod_check:
                    raise ValueError("镜像卷需要已发布的依赖和 Pod 快照")
                paths.extend([channel.crane, channel.auth])
            if self.inputs.node_cache:
                paths.append(self.inputs.node_cache)
                if not self.inputs.image:
                    raise ValueError("节点缓存需要项目镜像")
            for key, dest in self.inputs.aliases.items():
                path = Path(dest)
                if (
                    key not in self.resources
                    or path.as_posix() != dest
                    or any(p in ("..", ".git") for p in path.parts)
                    or not (dest.startswith("/usr/local/") or dest.startswith("/work/"))
                ):
                    raise ValueError("非法的只读挂载目标")
        for path in paths:
            if not path.is_absolute() or path.resolve() in [Path("/"), Path.home()]:
                raise ValueError(f"需要单独授权的绝对路径 {path}")
        return self


class Pool(Service):
    image: str
    name: Slug | None = None
    capacity: int = Field(default=2, ge=1, le=64)


class Kubernetes(Strict):
    kubectl: Path
    kubeconfig: Path
    namespace: str = Field(default="opensandbox", pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")


class Executor(Kubernetes):
    image: str = Field(min_length=1)
    workspace_class: Claim | Literal[""] = "local-path"
    cpu: int | None = Field(default=None, ge=1, le=64)
    memory_mb: int | None = Field(default=None, ge=256)


class Settings(Strict):
    access: Access = Access()
    default_inputs: PodInputs | None = None
    projects: dict[Slug, Project] = {}
    repositories: dict[Slug, Project] = {}
    max_agents: int = Field(default=8, ge=1, le=64)
    max_slots: int = Field(default=6, ge=1, le=64)
    cpu: int = Field(default=2, ge=1, le=64)
    memory_mb: int = Field(default=4096, ge=256)
    max_command_seconds: int = Field(default=900, ge=5, le=3600)
    model: str | None = None
    role_models: Choices = {}
    reasoning_effort: Effort | None = Field(default=None, exclude=True)
    pool: Pool | None = None
    executor: Executor | None = None

    def cluster(self):
        """Discovery also works on a pool-only installation. It grants no execution rights."""
        if self.executor:
            return self.executor
        if self.pool:
            binary = state_dir() / "server/bin/kubectl"
            config = self.pool.key_file.parent / "k3s"
            if binary.is_file() and config.is_file():
                return Kubernetes(kubectl=binary, kubeconfig=config)

    @property
    def pod_cpu(self):
        return (self.executor and self.executor.cpu) or self.cpu

    @property
    def pod_memory_mb(self):
        return (self.executor and self.executor.memory_mb) or self.memory_mb

    @model_validator(mode="after")
    def check_pool(self):
        sources = [*self.projects.values(), *self.repositories.values()]
        if self.default_inputs and (
            not self.pool
            or not self.executor
            or self.default_inputs.node_cache
            or self.default_inputs.aliases
            or self.default_inputs.baseline
            or self.default_inputs.frozen_refs
            or self.default_inputs.image_inputs
        ):
            raise ValueError("通用 Pod 只读卷不能引用某个项目的缓存或别名")
        if not sources and not (self.access.roots or self.access.git_hosts):
            raise ValueError("请至少登记一个项目或仓库")
        if self.projects.keys() & self.repositories.keys():
            raise ValueError("项目和仓库不能重复登记同一 ID")
        if any(p.pod_development for p in sources) and not (self.pool and self.executor):
            raise ValueError("Pod 开发需要 OpenSandbox 和 executor 配置")
        if any(p.use_pool for p in sources) and not self.pool:
            raise ValueError("项目启用了 OpenSandbox，但没有配置 pool")
        for p in sources:
            if (p.pod_cpu or 0) > self.pod_cpu or (p.pod_memory_mb or 0) > self.pod_memory_mb:
                raise ValueError("开发 Pod 资源超出服务上限")
        return self

    def source(self, key):
        return self.repositories.get(key) or self.projects[key]

    def development_settings(self, project: Project):
        executor = self.executor.model_copy()
        if project.inputs and project.inputs.image:
            executor.image = project.inputs.image
        executor.cpu = project.pod_cpu or self.pod_cpu
        executor.memory_mb = project.pod_memory_mb or self.pod_memory_mb
        return self.model_copy(update={"executor": executor})

    @classmethod
    def load(cls, path: Path):
        return cls.model_validate(tomllib.loads(path.read_text()))


Minutes = Annotated[int, Field(ge=1)]


class Harness(Strict):
    """Defaults used by the operator when composing a new session."""

    coordinated: bool = False
    check_suite: Slug | None = Field(
        default=None, validation_alias=AliasChoices("check_suite", "harbor_suite")
    )
    developers: int = Field(ge=1, le=64, default=1)
    reviewers: int = Field(ge=0, le=64, default=1)
    minutes: Minutes | None = None
    slots: int = Field(ge=1, le=64, default=2)
    per_agent: int = Field(ge=1, le=16, default=2)

    @classmethod
    def defaults(cls, settings: Settings, project: str):
        return cls(
            slots=settings.max_slots
            if settings.projects[project].pod_development
            else min(4, settings.max_slots),
            per_agent=min(2, settings.max_slots),
        )

    def check_limits(self, settings: Settings, project: str):
        if project not in settings.projects:
            raise ValueError("没有配置该项目")
        if self.coordinated and not self.reviewers:
            raise ValueError("主 Agent 模式需要独立验收")
        check = settings.projects[project].pod_check
        if self.check_suite and (not check or self.check_suite not in check.suites):
            raise ValueError("没有配置选定的 Pod 测试")
        if max(self.developers, self.reviewers) > settings.max_agents:
            raise ValueError("Agent 数超过服务上限")
        if self.per_agent > self.slots or self.slots > settings.max_slots:
            raise ValueError("单个 Agent 沙箱数 ≤ 本轮沙箱总数 ≤ 服务上限")


class Launch(Harness):
    request_id: UUID
    project: Slug
    revision: str = Field(default="HEAD", pattern=r"^(HEAD|[a-f0-9]{40,64})$")
    goal: Goal
    role_models: Choices | None = None

    @model_validator(mode="before")
    @classmethod
    def legacy_minutes(cls, data):
        """Read old requests and records without modifying their stored parameters."""
        if not isinstance(data, dict) or "review_minutes" not in data:
            return data
        params = data.copy()
        minute = TypeAdapter(Minutes)
        review = minute.validate_python(params.pop("review_minutes"))
        if params.get("reviewers") not in (0, "0"):
            dev = minute.validate_python(params["minutes"]) if "minutes" in params else 0
            params["minutes"] = dev + review
        return params

    def validate_limits(self, settings: Settings):
        self.check_limits(settings, self.project)


def state_dir():
    return Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local/share")) / "kernel-lab"


def valid_id(value: str):
    return bool(re.fullmatch(r"[0-9a-f]{32}", value))
