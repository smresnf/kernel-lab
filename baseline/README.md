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
- 基线标签为 `baseline-v1-<配置 SHA256>-<Git 提交>`。拉取时固定到 OCI 摘要。图层内包含 `baseline.json`、`build.tar` 和 `build.sha256`。消费者校验配置、提交、归档摘要，按原路径恢复到私有目录。Ninja 依赖数据库要求保留纳秒精度，使用 POSIX tar 保存。只有路径、内容和可执行位一致的文件才能沿用原检出时间。删除或替换文件类型、新增未声明的文件时，消费者退回全新构建。不要把新增头文件等可能改变查找顺序的文件列入 `new_sources`。

## 从 Kernel Lab 导出一次

在已有的 [Git 镜像缓存](../deploy/k3s/README.md#开发和验收共用-git-增量缓存) 上，开发和验收使用相同的、由 `@sha256:...` 固定的镜像。把构建脚本列入 `frozen_refs`，在项目 `inputs` 表加入以下配置。下面的目标名及扩展名由 ZMProject 自行指定。

```toml
baseline = {script="build", targets=["zmkernel/test/all"], new_sources=[".cpp", ".cu", ".c", ".cc", ".cxx"]}
```

```bash
umask 077
mkdir -p "$HOME/.config/ci"
config="$HOME/.config/kernel-lab/config.toml"
history="$HOME/.local/share/kernel-lab/runs"
.venv/bin/python deploy/k3s/build_profile.py "$config" zm "$history" \
  "$HOME/.local/state/oci-baseline/zm" > "$HOME/.config/ci/zm.json"
```

导出器从项目授权的资源生成配置，默认监听本地 `refs/heads/main` 与独立裸仓库的 `refs/heads/lab/delivery`。后者只在交付通过整体验收后前移。若更换了依赖层、镜像、挂载、构建目标或更改资源路径，需要重新导出配置并再次安装。只修改固定文件内容时服务会自行识别新摘要。

启用后还要重新发布两个角色的挂载规则。可使用现有的面板项目保存流程，或用 `deploy/k3s/volume_policy.py` 生成并通过 kubectl 应用配置。构建镜像给开发与受控构建 Pod 只读挂载，验收 Agent 仍只接收受控回执和导出的库。已有返工工作区和同轮整合快照优先。镜像还未发布时可以正常独立构建，校验失败不能当成验收通过。检查回执中的 `executor.baseline_build` 可核对实际使用的摘要、版本及恢复耗时。
