# 独立的 Git 基线构建服务

`publish.py` 只依赖 Python 3.12+ 标准库、Git、kubectl 和 crane。它直接读取配置中允许的本地 Git 分支，可以单独部署，不读取开发会话、实验状态或调度队列。Git 工作目录中的未提交修改不会进入构建。服务不执行仓库提供的本机脚本。

## 运行方式

先准备一份受信任的 JSON 构建配置。以已有 OCI 依赖层的 ZMProject 为例，配置生成步骤见下文。构建服务只读取导出文件和其中指定的资源。复制整个 `baseline/` 目录即可移到独立构建机，按实际位置更改 Git 仓库、工具及配置文件路径。

在构建主机上安装服务，或让现有 CI 在 Git 更新后直接调用一次。

```bash
bash baseline/install.sh zm "$HOME/.config/ci/zm.json"
systemctl --user status oci-baseline@zm.timer
journalctl --user -u oci-baseline@zm.service -n 30
```

```bash
python3 -I baseline/publish.py "$HOME/.config/ci/zm.json"
```

一次性调用前也需在目标命名空间应用 `network.yaml`。安装脚本负责安装此策略，并启用独立的 systemd 用户定时器。一次检查完成后约 20 秒再检查。相同配置和 Git 提交只发布一次。多个分支指向同一提交也只编译一次。失败后对这份配置和提交首次等待 60 秒再试，后续等待时间翻倍，最长 30 分钟。等待记录保存在状态目录的 `retries/`，新提交和新构建配置无需等待。构建时发生更新，下一次检查会读取最新分支头。没有持续占用 CPU 的构建 Pod。停止定时器可用 `systemctl --user disable --now oci-baseline@zm.timer`。

## 配置与发布

- `refs` 列出允许发布的 `repo` 和 `ref`，只允许完整的 `refs/heads/...`。可以使用普通或裸仓库。`optional` 允许分支尚未创建。不要指向未经审核的开发分支。
- `plan` 固定编译器镜像、依赖镜像摘要、UID、并行度、构建目标、只读挂载、子模块及 LFS 根对象、别名和脚本名。`files` 列出需固定的操作员文件。配置和文件内容共同决定构建标识。依赖对象变化时必须重新发布对应依赖镜像及配置。
- `publisher`、`reader` 对应同一 OCI 仓库的写入及只读地址。`auth` 指向发布端 Docker 配置目录，仅限构建机读取。`pull_secret` 用于节点拉取。K3s 需支持镜像卷及其子目录、网络策略和动态 RWO 存储。工具路径、kubeconfig、命名空间、存储类和本地 `state` 目录均在配置中指定。
- 服务从 Git 对象直接生成只读源码层。支持普通文件和可执行文件，子模块及 LFS 内容由已固定的 OCI 依赖层提供。遇到不支持的条目会中止。Job 使用独立 PVC、非 root 用户、只读输入和禁止出入站的网络策略，无 API 令牌。脚本从 `/work` 执行，目标作为参数传入 `/tests/build`，产物写入 `/out/build`。构建不得依赖开发者工作树、外网或私有凭证。
- Job 成功退出后，临时 Pod 只读挂载结果卷，在自己的临时卷里压缩构建目录。通过 `kubectl cp --retries` 回传，核对两端 SHA-256 并校验归档后再发布。Job、读取 Pod 及工作卷关联同一归属，正常退出后删除，异常退出由 Job TTL 回收。服务不发布实验 Pod 的文件、测试结论、开发分支或失败作业。OCI 产物和构建机的清单独立于实验历史，需按仓库的保留策略管理。
## 文件级复用

- 发布回执的 `previous` 对应增量编译使用的提交，`storage_parent` 对应复用文件的 OCI 镜像摘要。即使新增头文件或删除文件要求从头编译，仍能从兼容的父层复用相同内容。`output_sha256` 将本版归档中的普通文件路径及硬链接绑定到原始内容摘要，供离线分析核验。
- 基线标签为 `baseline-v2-<配置 SHA256>-<Git 提交>`。消费者按配置和提交优先解析 v2，找不到时读取原有 v1。已有 v1 的提交不会在升级时批量重新发布。先更新消费者，再更新独立构建机的发布服务。
- 开发和验收都优先查找当前检出提交的发布产物。即使新增头文件令增量构建不可用，同一提交的完整产物仍然可用。没有完全匹配的产物时才检查能否从本轮基线增量构建。比较新旧行为的 Git 基线和旧库保持不变。回执中的 `executor.baseline_build.revision` 记录实际恢复的构建版本。
- 发布端检查 POSIX tar 和 gzip 完整性，按普通文件的原始字节计算 SHA-256。每段文件内容和中间的 tar 记录各自压成独立 gzip 成员。`objects/` 按原文摘要命名，`build.parts` 按顺序记录压缩成员的摘要和路径。路径、权限、链接、纳秒时间戳和对齐填充保留在原始记录里。即使改名或时间戳变化，文件内容相同就能复用。
- `crane append` 只向同配置、已固定摘要的父镜像追加新对象和新版清单。达到 8 层，或缺少兼容的父清单时，发布自包含根层。上限只限制镜像链长度，独立于编译增量和保留策略。`bytes` 是本次新增的压缩图层大小，`raw_bytes` 和 `reused_bytes` 是解压前原始文件内容的总量和其中免重复存储的部分，二者不含 tar 元数据。节点冷拉取仍会下载所需父层。旧版本的清理仍由注册表保留策略负责。
- `baseline.json` 固定版本、构建配置、源码和清单摘要。消费者在只读镜像卷核对摘要后按清单流式还原私有目录。旧版 `build.tar` 可为原始 tar 或 gzip。构建环境需要 Bash、GNU tar、gzip、GNU coreutils、grep 和 xargs。恢复构建时，Pod 通过 Git 比较基线和当前检出，沿用未改动的普通源码文件的原检出时间。开发工作区还会比较未暂存的变动。Pod 无须重新计算每个源码文件的摘要。删除或替换文件类型、新增未声明的源码时重新构建。不要把可能改变头文件查找顺序的扩展名列入 `new_sources`。
- 只复用受信任的基线产物。开发目录、临时反例和验收判断均不进入发布层。内容一致性不能证明编译可跳过，实际增量由项目构建系统决定。

## 从 Kernel Lab 导出一次

在已有的 [Git 镜像缓存](../deploy/k3s/README.md#开发和验收共用-git-增量缓存) 上，开发和验收使用相同的、由 `@sha256:...` 固定的镜像。把构建脚本列入 `frozen_refs`，在项目 `inputs` 表加入以下配置。下面的目标名及扩展名由 ZMProject 自行指定。

```toml
baseline = {script="build", files=[], targets=["zmkernel/test/all"], new_sources=[".cpp", ".cu", ".c", ".cc", ".cxx"]}
```

```bash
umask 077
mkdir -p "$HOME/.config/ci"
config="$HOME/.config/kernel-lab/config.toml"
history="$HOME/.local/share/kernel-lab/runs"
.venv/bin/python deploy/k3s/build_profile.py "$config" zm "$history" \
  "$HOME/.local/state/oci-baseline/zm" > "$HOME/.config/ci/zm.json"
```

可用 `files` 列出除构建脚本外必需的固定文件名。空列表表示只需要脚本，未配置时保留所有固定文件。构建不会读取未选中的说明文档，必需文件被移除时会报错。首次启用或改变构建输入后需重新导出并安装。

导出器从项目授权的资源生成配置，默认监听本地 `refs/heads/main` 与独立裸仓库的 `refs/heads/lab/delivery`。后者只在交付通过整体验收后前移。若更换了依赖层、镜像、挂载、构建目标或更改资源路径，需要重新导出配置并再次安装。只修改固定文件内容时服务会自行识别新摘要。

启用后还要重新发布两个角色的挂载规则。可使用现有的面板项目保存流程，或用 `deploy/k3s/volume_policy.py` 生成并通过 kubectl 应用配置。构建镜像给开发与受控构建 Pod 只读挂载，验收 Agent 仍只接收受控回执和导出的库。已有返工工作区和同轮整合快照优先。镜像还未发布时可以正常独立构建，校验失败不能当成验收通过。检查回执中的 `executor.baseline_build` 可核对实际使用的摘要、版本及恢复耗时。
