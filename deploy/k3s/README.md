# K3s 工作站资源池

本页的 Compose 配置用于维护旧工作站。新安装请使用[原生 WireGuard 全互联与存储](../INSTALL.md#节点直连与只读存储)。管理端跑在 server。K3s 负责选择节点，OpenSandbox 创建开发和验收 Pod。控制端复用自己的 Codex 登录，节点只拿到执行器、项目材料和本轮连接凭据。

## 资源和权限

- server 上的 Docker Compose 运行 WireGuard、K3s API、K3s 工作节点和 Samba。API 管理入口只转发到本机 16443，节点通过 WireGuard 私网访问 6443。只向外提供 WireGuard 的 UDP 51885。每台机器有独立的密钥。
- K3s v1.35.12+k3s1 的控制面使用 [agentless 模式](https://docs.k3s.io/advanced#running-agentless-servers-experimental)，上游标为实验性。server 的工作节点按 [K3s Docker 示例](https://github.com/k3s-io/k3s/blob/v1.35.12%2Bk3s1/docker-compose.yml) 运行在单独的特权容器中。只在节点内部给 kubelet 目录启用 CSI 要求的双向挂载传播。开发容器禁用特权、宿主目录和服务账号令牌。
- 两个示例节点 使用 Linux systemd、WireGuard 与原生 K3s agent。节点地址分别为 10.85.35.2 和 10.85.35.3，server 为 10.85.35.1。kubelet 和隧道共用相同的私网地址。主机防火墙需允许集群内的 Flannel VXLAN 和 kubelet。WSL 需要发行版保持运行。
- [SMB CSI](https://github.com/kubernetes-csi/csi-driver-smb) 以 SMB 3.1.1、加密和 POSIX 扩展挂载已有的只读卷。需要支持 [SMB3 UNIX 扩展的 Samba](https://www.samba.org/samba/history/samba-4.23.0.html)。开发和 Pod 按现有配置申请具体子路径，分别写到本 Pod 的私有工作区和构建目录。删除 Pod 后本地临时文件随之消失。server 保存提交、补丁、运行记录和验收结果。
- 只有明确授权的项目资源和输入暂存目录可由共享服务读取。server 配置目录和离线包目录为 0700，密钥、入群令牌和集群凭据为 0600。工作节点持有共享卷的挂载权限，加入前需信任该机器的管理员。

## 添加工作节点

使用旧版容器化 vpn 的工作站需先迁移至原生 server，再使用新版全互联安装器。新节点加入 K3s 后，特定项目使用的只读资料和缓存仍按下文准备。

## 维护已有部署

以下命令从项目根目录执行。保留工作站已有的 `~/.config/kernel-lab/cluster/`、`~/.config/kernel-lab/k3s` 和 `~/.local/share/kernel-lab/cluster-setup/`。前两处含密钥，第三处含各节点独立的 WireGuard 配置、固定的 SSH 主机公钥、K3s 官方校验清单、二进制和 Helm chart。仓库不包含这些文件。

```bash
umask 077
cluster="$HOME/.config/kernel-lab/cluster"
setup="$HOME/.local/share/kernel-lab/cluster-setup"
export KUBECONFIG="$HOME/.config/kernel-lab/k3s"
export PATH="$setup/bin:$HOME/.local/share/kernel-lab:$PATH"
docker compose -f "$cluster/compose.yaml" -f "$cluster/refs.yaml" ps
kubectl get nodes -o wide
kubectl -n opensandbox get pvc,pods -o wide
```

更新服务前先排空实验。OpenSandbox 的控制器、入口和 API 以及 SMB CSI 控制器固定在常开的 lab-server，开发与验收 Pod 由 Kubernetes 按节点分散。通过 `services.Dockerfile` 的 network 和 shares 两个构建目标生成 Compose 对应镜像。只将该 Dockerfile 发送给构建器。将 `compose.yaml` 部署到配置目录。选定用于发布共享卷的预设、共享名和容器内共享根目录，保持已有集群的名称和路径不变。示例命令中的值应替换成部署的实际配置。工具读取预设的 `inputs.claim`、`inputs.staging`、`inputs.exports` 和资源表，生成只读共享、Compose 覆盖、PV/PVC 和 reader 清单。AppArmor 加载器默认用预设镜像，也可用 `--loader-image` 指定每个目标节点上已有的镜像。

```bash
export KERNEL_LAB_PROJECT=geometry
conf="$HOME/.config/kernel-lab"
.venv/bin/python deploy/k3s/project_mounts.py "$conf/config.toml" "$KERNEL_LAB_PROJECT" \
    --share team --share-root /srv/team --output "$cluster"
```

检查渲染结果后再运行 Compose。用 `bash deploy/k3s/install-services.sh` 更新固定版本的 OpenSandbox 和 SMB CSI。切换前保留原来的 kind 配置。

## 镜像和入群

离线包按 [K3s 官方导入机制](https://docs.k3s.io/installation/airgap) 分发。先构建或拉取两个清单中的镜像。每次更新本地执行器或项目镜像时使用新标签，并同步修改项目配置。仅向工作节点分发镜像归档，不发送 Docker 凭据。

```bash
set -eo pipefail
mapfile -t app < deploy/k3s/app-images.txt
# 按需把本地项目镜像加到 app 数组
mapfile -t smb < deploy/k3s/smb-images.txt
docker image save "${app[@]}" | zstd -T2 -3 > "$cluster/images/lab-amd64.tar.zst.new"
docker image save "${smb[@]}" | zstd -T2 -3 > "$cluster/images/smb-amd64.tar.zst.new"
for image in lab smb; do
    mv "$cluster/images/$image-amd64.tar.zst.new" "$cluster/images/$image-amd64.tar.zst"
done
```

按[安装说明](../INSTALL.md)把需要的离线镜像和校验清单放到工作节点，运行统一安装脚本。安装完成后用 `kubectl get nodes -o wide` 检查分配的地址。以下示例假设有两个名为 `lab-worker-2` 和 `lab-worker-3` 的节点，请按实际节点名替换。示例 SMB 白名单只列出前三个私网地址，扩容时只添加获授权节点的地址。

## 节点本地缓存

开启下文的 Git 增量缓存后，开发和验收都通过镜像卷读取源码及固定依赖。未开启时，[K3s 自带的 local-path](https://docs.k3s.io/add-ons/storage) 管理两类本地卷。工作 Pod 只读挂载经授权的子路径，编译和测试输出留在私有的 /out。

1. 每个节点预热一份长期依赖卷。下方示例包含子模块、LFS、工具链、只读 ccache、项目文档、OCCT 和 Parasolid，模型库保留共享只读挂载。归档参考目录时排除宿主 .git。请只选已授权在所有目标节点存储的资料。
2. 开发用的 Git 包按需创建源码卷。未启用跨节点验收时，Pod 的只读快照也会单独创建源码卷。缓存按仓库、固定提交、依赖发布清单和挂载布局区分版本。开发 Pod 各自在私有工作区解包，候选提交使用自己的快照。首次准备时，Kubernetes 调度非特权解包 Job，[WaitForFirstConsumer](https://kubernetes.io/docs/concepts/storage/storage-classes/#volume-binding-mode) 将新卷绑定到该节点。Job 只读本次归档，验证 SHA-256 后解包。
3. 命中时直接复用本地只读卷，跳过打包、上传和解包 Job。先核对节点可用性、Job 成功记录、PVC 归属、节点绑定和摘要。每次验收仍创建独立的新 Pod。完成的 Job 连同源码卷保留 24 小时，最后 11 分钟不再用于新请求，给调度和挂载留足时间。由 [Kubernetes Job TTL](https://kubernetes.io/docs/concepts/workloads/controllers/ttlafterfinished/) 级联回收，命中不续期。已完成的解包 Job 和 Pod 不代表仍有实验运行。local-path 的容量声明不限制目录真实用量，需监控剩余空间。

控制端需要 kubectl，安装 pigz 可加快压缩，项目镜像需有支持 tarfile 安全解包的 Python 3.12。控制端需要列出节点，并在 opensandbox 命名空间列出和管理 Job、PVC。配置命令沿用上文的环境变量。将 SHA 设为准备运行的提交。发布前确认各节点已有对应镜像和 SMB CSI，并应用渲染后的 inputs.yaml 和本目录的 sandbox.yaml。

```bash
conf="$HOME/.config/kernel-lab"
release="$conf/${KERNEL_LAB_PROJECT}-cache-$(date +%Y%m%d-%H%M%S).json"
.venv/bin/python deploy/k3s/prewarm.py "$conf/config.toml" "$KERNEL_LAB_PROJECT" "$SHA" "$release" \
    --node lab-server --node lab-worker-2 --node lab-worker-3 \
    --resource sdk --resource cache
```

排空实验后，在配置的 `[projects.<ID>.inputs]` 下将 `node_cache` 设为上面生成的 JSON 清单绝对路径，再重启 kernel-lab.service。清单包含节点和 PVC 的对应关系、归档摘要及 Git 依赖指纹。不要在原卷上刷新。文档、参考资料、工具链、只读 ccache 或构建脚本变更后需发布新版本，切换前仍使用发布时的版本。子模块提交或 LFS 对象不匹配时会拒绝启动。只调整普通源码无需重发。新增节点要先为它准备缓存。恢复共享卷方式时，先移除已配置的 `image_inputs` 和 `node_cache`，再重启服务。旧版本的 PVC 等确认不再需要回退后按对应清单逐个回收。

使用镜像卷时，在对应项目的 `inputs` 设置 `manage_layouts = true` 可在面板保存时发布开发与验收两套挂载规则。服务端需要权限管理 MutatingAdmissionPolicy 及其绑定。手动管理规则的集群升级后，先按下文重新生成并应用规则。挂载按目录选择子路径，删除某项后其余资料不会把该项重新带进 Pod。新建的普通项目只需通用 PVC，无需镜像卷规则。

## 跨 Pod 编译缓存

上面两个资源名仅为示例。需要排除只读的初始编译缓存时，在项目输入表中设置 `ccache_seed = "cache"`，名称与实际资源一致。示例项目在 `[projects.<ID>.inputs]` 中设置 `ccache_ref = "refs/heads/main"` 后，开发和验收还会挂载一个按仓库、可信分支、验收镜像和依赖版本隔离的只读目录。它位于共享卷的 `inputs/ccache/<摘要>`，Pod 内路径为 `/kl-ccache`。使用新版 [构建脚本](../../examples/zmproject/build.sh) 并重新发布一次依赖即可启用。普通源码更新无需重新制作初始副本。

每个 Pod 在自己的 `/out/ccache` 编译。控制端仅允许与指定分支头一致的基线在 Pod 固定检查成功后，通过验收产物提交新增的 ccache 清单和编译结果。开发者、候选和整合提交都不能写入共享目录。控制端检查归档大小、文件名与格式，对同一目录加锁后合并并原子替换 `entries.zip`，条目总大小最多 96 MiB，优先保留新条目。发布失败在原作业记录中显示，测试退出码仍取自验收进程。运行记录中的 `ccache_entries` 统计本次提交的条目数，编译命中率见固定命令输出中的 `ccache --show-log-stats`。

## 节点编译缓存

在 K3s 上使用 Git 镜像输入、`ccache_ref` 和相同的摘要固定开发与验收镜像时，默认同时开启节点缓存。镜像需要 Python 3、支持 [文件存储的 ccache](https://ccache.dev/manual/4.9.1.html#_file_storage_backend) 和 `ccache --trim-dir`。升级后一起更新开发和验收的挂载规则。只需要跨节点的可信基线归档时，在项目的 `inputs` 中设置 `node_ccache = false`。

K3s 先为工作 Pod 分配节点，再通过 `local-path` 临时卷在本机交换编译结果。构建命令应保留 `CCACHE_REMOTE_STORAGE`。短时复制 Pod 仅挂载临时卷与同节点、同项目、同工具链、同角色的长期 PVC。读取时长期卷只读，保存时临时卷只读。工作 Pod 不接触长期 PVC、宿主目录或缓存服务。复制过程不经过控制端。每个长期卷用 `ccache --trim-dir` 清理到 256 MiB 以内。

开发 Pod 正常退出时保存开发缓存。受控验收的缓存按提交分目录，只有固定命令正常通过才保存，保存发生在实时测试和独立评审之前。完整 OCI 产物、轮内构建快照和单纯的评审不申请验收编译缓存。独立评审人不能向长期卷写入结果。节点缓存不更新 `/kl-ccache/entries.zip`，也不会发布 OCI。

运行记录的 `executor.node_ccache` 列出角色、PVC、装入和保存的条目数、字节数、秒数或错误。编译命中以 `ccache --show-log-stats` 为准。可用 `kubectl -n opensandbox get pvc -l kernel-lab.dev/compiler -o wide` 查看长期卷。迁移或删除项目后，可在排空工作 Pod 后按名称释放已弃用的卷。

## 跨节点验收

只启用 `image_inputs` 时，开发 Pod 继续使用每节点的 local-path 卷。验收时，控制端把授权的固定资料打成 OCI 依赖层，每个版本的只读源码追加为独立层。Pod 对相同输入复用已发布的摘要。调度前不选择节点，也不等待解包 Job。K3s 在分配节点之后通过 [image 卷](https://kubernetes.io/docs/tasks/configure-pod-container/image-volumes/) 挂载该摘要，containerd 按需拉取本地缺少的层。已有模型库继续使用 SMB 只读子路径。开发 Pod、验收 Pod 都无需仓库凭据。

镜像分发使用 [Distribution](https://distribution.github.io/distribution/about/configuration/#readonly)。本机 Compose 只将发布端口映射到 127.0.0.1 的 17950 端口。每个工作节点的 `kernel-lab-reader` DaemonSet 仅在节点回环地址的 17951 端口为 kubelet 只读服务，底层是同一份加密 SMB 共享上的 `inputs/oci` 子目录。读写账号分开，发布凭据只保留在控制端，读取凭据通过 `imagePullSecrets` 传给 kubelet。所有工作节点必须受信任。

### 开发和验收共用 Git 增量缓存

在已配置的 `[projects.<ID>.inputs.image_inputs]` 表内设置 `git_cache = true`，保留原来的依赖摘要和地址。项目镜像需要 Git 和 Python 3，验收必须设置非 root 的 `run_uid`。按下文重新生成两种角色的准入策略，等实验排空后重载控制面。关闭此选项可恢复原路径。

启用后，在 `[projects.<ID>.inputs]` 设置 `frozen_refs = ["guidelines", "decisions", "todo", "build"]`。只列出已获授权、已在节点缓存发布的小文件。每轮读取一次原文件，本地会话挂载该副本，开发和验收 Pod 通过只读子路径读取同一份副本，工作区文件别名由检出容器从对应镜像层生成。准备开发环境和执行验收前核对原路径与别名的 SHA-256。更新这些文件只影响新实验，无需重新发布工具链。

1. 控制端先固定一个提交。首次使用时，Git 只打包这个提交和目录树可达的对象。后续从同仓库、同依赖的第一父提交历史中查找最近已发布的基线，比较两棵 Git 树的对象 ID，用 `git pack-objects` 生成新增对象包和索引。候选和整合各从该轮基线生成独立镜像，不会成为后续基线的增量来源。
2. 每次只追加一个只读 OCI 层。各层叠加成一个裸仓库，HEAD 和浅边界固定到目标提交。K3s 调度后由 kubelet 通过本机 reader 拉取缺失层，containerd 跨 Pod 复用。无可用祖先或父镜像已达 48 层时生成完整源码层。节点若被回收缓存，下次会自动补齐缺失层。子模块或 LFS 变化仍需重新发布依赖。
3. 只有受信任的初始化容器能读取完整裸仓库。初始化容器核对提交，在私有 emptyDir 中给开发 Pod 提取一个浅提交包，给验收 Pod 导出基线、候选两份只读工作树。开发进程可以提交和修改自己的副本。验收进程先核对只读的 `/kl-revision` 与 `/kl-base`。双方都看不到缓存的旧历史、发布凭据和其他任务的临时目录。
4. `local_inputs.cache_hit` 和 `bytes` 分别表示控制端是否找到了已发布的镜像、本次发布的层大小。节点实际接收的字节数要查看 reader 的 GET 日志，镜像的总大小包含已缓存层。Kubelet 的 Pulled 事件记录拉取和解包耗时。初始化容器的终止消息包含提交、目录树和本地准备秒数。

### 发布与验证

以下命令针对已有工作站。先按上文设置 `cluster`、`setup`、`KUBECONFIG` 和 `PATH`。在清空活动实验后更新服务。保持原有密钥、缓存卷和验收回执。先按下方命令准备 Registry 镜像和发布端，然后再为新版本运行上文的 `prewarm.py`。

```bash
conf="$HOME/.config/kernel-lab"
root="$HOME/.local/share/kernel-lab"
bash deploy/k3s/registry-setup.sh
install -m 600 deploy/k3s/compose.yaml "$cluster/compose.yaml"
registry="registry@sha256:5899cc96578f6bebce9d7cf8a910ced5f15b42ca5914544d2552ba8e89cfb92a"
docker pull "$registry"
docker tag "$registry" localhost/kernel-lab-registry:3-5899cc96
docker save localhost/kernel-lab-registry:3-5899cc96 | zstd -T2 -3 > "$cluster/images/registry-amd64.tar.zst.new"
mv "$cluster/images/registry-amd64.tar.zst.new" "$cluster/images/registry-amd64.tar.zst"
docker compose -f "$cluster/compose.yaml" -f "$cluster/refs.yaml" up -d --no-deps publisher
curl -fLSs https://github.com/google/go-containerregistry/releases/download/v0.22.1/go-containerregistry_Linux_x86_64.tar.gz -o "$setup/crane.tgz"
echo "0ab7a1d6932a213aed964ce97666c3077fe691c8606413674a8b3e0b9ec4cda0  $setup/crane.tgz" | sha256sum -c -
tar -xzf "$setup/crane.tgz" -C "$root" crane
```

工作节点使用安装器导入离线镜像。已安装的工作节点也可按 [K3s 在线导入](https://docs.k3s.io/add-ons/import-images) 将校验过的归档放入各自的 `/var/lib/rancher/k3s/agent/images/`。执行 `kubectl apply -f "$cluster/registry.yaml"`，确认三台节点的只读服务均 Ready。生成密码需要本项目开发依赖中的 bcrypt。

首次启用时在 `prewarm.py` 参数中增加 `--publish-verification`，后续已有配置会自动发布。将 `node_cache` 设为新清单的路径，在项目配置中单独填入同一次发布产生的 `[projects.<ID>.inputs.image_inputs]` 表。先确认每台节点的 reader 已就绪，发布清单不代表节点已拉取镜像。不要将镜像摘要或依赖清单混用。分发只包括明确授权的内容。containerd 2.2 的镜像卷仅支持目录子路径，文件别名在发布时就进入固定层。开发和验收使用相同的依赖版本。当前部署支持整目录的子模块和 LFS 数据，挂载布局改变时需要重新发布。

```bash
.venv/bin/python deploy/k3s/volume_policy.py "$conf/config.toml" "$KERNEL_LAB_PROJECT" "$SHA" > "$setup/verification-inputs.json"
kubectl apply --dry-run=server -f "$setup/verification-inputs.json"
kubectl apply -f "$setup/verification-inputs.json"
systemctl --user restart kernel-lab.service
```

OpenSandbox 1.3.1 接受 PVC 和元数据。按发布清单生成的准入策略限定命名空间、服务账号、角色和布局标识。镜像摘要使用完整 SHA-256，分两个标签传递，以满足标签值长度限制。更换基础镜像、检出程序或挂载清单后重新生成策略。回退时恢复原配置，排空后删除已停用的对应策略和 binding。

节点上的镜像层由 kubelet 管理。首次取依赖会比命中缓存慢，测量时查看 Pod 的 Pulled 事件和各节点 reader 的传输字节数。发布端保留按摘要索引的层，不适用 local-path 解包 Job 的 24 小时回收规则。监控 `$root/inputs/oci` 的磁盘用量，清理前保留在用的版本和需复测的版本，按 Distribution 的维护流程执行回收。

## Ubuntu 26.04 的容器退出

当内核日志中同一容器内的 `signal=term` 被拒绝，且目标为 `cri-containerd.apparmor.d//&unconfined` 时，核对节点的内核版本、containerd 版本和 AppArmor 强制执行状态。参见 [containerd 问题 14485](https://github.com/containerd/containerd/issues/14485) 和 [上游修复 14487](https://github.com/containerd/containerd/pull/14487)。仅在确认受影响的 Ubuntu 26.04 工作节点上使用此配置。

以下操作适用于这里的 containerd 2.2.10-k3s1。先排空实验。把节点标记为受影响后，加载器在节点启动时将修正后的默认策略加载到内核。该策略会影响本节点使用该 containerd 默认策略的所有容器。与该版本默认模板相比，只为精确匹配的叠加标签补上原有信号和进程跟踪权限。工作负载继续使用强制执行的 AppArmor 策略，系统 sysctl 保持原值。仅加载器的短期初始化容器使用 MAC_ADMIN、Unconfined 和 AppArmor 内核接口。常驻容器没有这些权限，也没有任何宿主挂载。

```bash
kubectl get node lab-worker-3 -o jsonpath='{.status.nodeInfo.containerRuntimeVersion}'
kubectl label node lab-worker-3 kernel-lab.dev/stacked-apparmor=containerd-2.2.10
kubectl -n kube-system create configmap kernel-lab-apparmor --from-file=deploy/k3s/cri-containerd.apparmor.d --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f "$cluster/apparmor.yaml"
kubectl -n kube-system rollout status daemonset/kernel-lab-apparmor
```

更换 containerd 版本前，核对新版是否已含修复，移除受影响节点的标签并在维护窗口重启节点，使新版运行时重新加载其自身默认策略。只移除标签不会卸载内核已经加载的策略。验证容器内子进程可以收到 SIGTERM，查看 egress 和 sandbox 的退出码及 Pod 的实际终止时间。正常释放采用 Kubernetes 默认 30 秒退出宽限期。

## 并行开发和验收

工作站的 `[executor]` 为开发 Pod 申请 4 核、6144 MiB，`[projects.<ID>.pod_check]` 为验收申请 4 核、10240 MiB。当前三台机器各能同时放下 3 个开发 Pod，开发可以占满 9 个位置。配置中的 `max_agents`、`max_slots` 和 `[pool].capacity` 均为 16，允许多余请求进入 Kubernetes 排队。新 Pod 实验默认启动 2 个开发会话，本轮沙箱总上限默认取 `max_slots`，显式指定的上限仍有效。

OpenSandbox 1.3.1 传递元数据。K3s 1.35 的[原生准入策略](https://v1-35.docs.kubernetes.io/docs/reference/access-authn-authz/mutating-admission-policy/)只为 OpenSandbox 服务账号在 opensandbox 命名空间新建、标记为 `client=kernel-lab,role=review` 的 BatchSandbox 设置优先级类。开发 Pod 优先级为 0，验收 Pod 为 1000，使用[非抢占式优先级](https://kubernetes.io/docs/concepts/scheduling-eviction/pod-priority-preemption/#non-preempting-priorityclass)。Kubernetes 优先尝试调度验收，不会为它驱逐正在运行的开发 Pod。调度仍受退避、CPU、内存和工作节点约束。使用跨节点镜像卷时，验收等待任一符合条件的节点。仅使用 local-path 时，需要在卷所在节点腾出资源。

OpenSandbox 等待创建最多 600 秒，客户端的就绪时限为 660 秒。验收脚本的执行时限独立计算，可选的整轮总时限包含排队。验收由 OpenSandbox 创建独立 Pod，控制端通过 `pods/exec` 运行受控命令，保存回执后将同一 Pod 的执行器连接至新 Codex 线程。测试产物留在本地 `/out`。验收结束或中断就释放 Pod。超过宽限期的容器可能被强制结束。

已有 v1.35 集群先排空实验，核对配置并在项目根目录执行以下命令。Compose 为 API Server 启用 MutatingAdmissionPolicy 和 v1beta1，安装脚本应用 `priority.yaml` 和沙箱模板。只调整资源配额时无需重建缓存。

```bash
install -m 600 deploy/k3s/compose.yaml "$cluster/compose.yaml"
docker compose -f "$cluster/compose.yaml" -f "$cluster/refs.yaml" up -d --no-deps server
for i in {1..60}; do kubectl get --raw='/readyz' >/dev/null 2>&1 && break; sleep 2; done
kubectl get --raw='/readyz' || exit 1
bash deploy/k3s/install-services.sh
kubectl -n opensandbox-system rollout status deployment/opensandbox-server --timeout=180s
kubectl get priorityclass kernel-lab-review
systemctl --user restart kernel-lab-tunnel.service kernel-lab.service
```

## 独立验证

运行 smoke、benchmark、priority 或并发检出测试前，将 `KERNEL_LAB_PROJECT` 设为要验证的配置 ID。下列部署工具按服务端预设验证。面板中自定义的挂载由对应项目会话使用。

开发与验收用 `uname -n` 读取 Pod 名，再和 Kubernetes 记录核对。旧的项目配置如果在 `[projects.<ID>.pod_check].command` 中单独执行 `hostname`，请将该行改为 `uname -n`。在 Ubuntu 工作节点实测，`hostname` 重定向到文件时可能成功退出却写入 0 字节，导致回执缺少身份信息。

对比两个提交时，指定完整 Git SHA。以下脚本分别准备旧提交、新提交和新提交复测。每次每节点各创建独立的开发 Pod 和 验收作业，执行配置中的固定检查，并把路径、可执行标志、符号链接和文件内容与控制端核对。摘要包含子模块和已展开的 LFS，排除 Git 元数据和外部资料别名。测试只读已有 ccache。每个目录的 `receipt.json` 和 `downloads.log` 保存分段耗时和实测传输记录。已有缓存保留，首次运行也可能命中。

```bash
results=$(mktemp -d "$setup/git-benchmark.XXXXXXXX")
.venv/bin/python -u deploy/k3s/git_benchmark.py "$conf/config.toml" "$KERNEL_LAB_PROJECT" "$OLD_SHA" "$NEW_SHA" "$results" \
    --node lab-server --node lab-worker-2 --node lab-worker-3
```

三节点集群空闲且已启用验收镜像卷时执行下面的验证。每轮 9 个真实开发 Pod 检出 ZMProject 并启动执行器，不调用模型。每个节点先排队一个开发请求，再提交不带本地卷的 Pod。满载保持 70 秒后，测试只释放指定节点上的一个开发 Pod。核对 Pod 优先获得位置、其余 8 个工作区保持可用且先排队的开发随后接上。每轮调度和验收记录分别位于 `priority.jsonl` 和 `verification/receipt.json`。指定的节点只决定测试在哪台机器上结束一个开发任务。

```bash
export KERNEL_LAB_REQUIRED_NODES=lab-server,lab-worker-2,lab-worker-3
for worker in lab-server lab-worker-3 lab-worker-2; do
    KERNEL_LAB_RELEASE_NODE="$worker" bash deploy/k3s/verify.sh --priority "$SHA" || break
done
unset KERNEL_LAB_REQUIRED_NODES
```

- `KERNEL_LAB_REQUIRED_NODES=lab-server,lab-worker-2,lab-worker-3 bash deploy/k3s/verify.sh --benchmark "$SHA"` 依次在指定节点使用已启用的 Git 缓存或 local-path 对相同提交运行配置的基线检查。可用 `KERNEL_LAB_SUITE` 指定附加套件，用 `KERNEL_LAB_EXPECT_EXIT` 指定预期退出码，默认为 0。每个节点保留单独的 receipt.json，包含 Pod UID、资源请求与上限、镜像、归档与检查脚本摘要、退出码、完整输出和分段耗时。比较总耗时用 including_cleanup，包含本次源码准备、验收作业和结果回收。固定资料预热和公共基线准备另计。在同一版本上再次运行，核对 local_inputs.cache_hit、bytes、镜像摘要或 source_claim 与 Pod UID。已有命中时不应清空工作卷来制造首次样本。
- `KERNEL_LAB_PROJECT=zm KERNEL_LAB_REQUIRED_NODES=lab-server,lab-worker-2,lab-worker-3 KERNEL_LAB_CHECKOUTS=4 KERNEL_LAB_LOCAL_INPUTS="$conf/config.toml" .venv/bin/pytest -q -s tests/test_local_inputs.py::test_concurrent_project_checkouts` 并发准备四个开发 Pod，核对真实落点、cgroup 配额、只读约束、Git 状态、子模块、LFS、模型读取和空补丁。面板保存过挂载选择的项目还需设置 `KERNEL_LAB_RUNS="$HOME/.local/share/kernel-lab/runs"`，使检查使用同一套挂载策略。不调用模型。
- `bash deploy/k3s/verify.sh --smoke` 对当前可用节点检查执行器、示例程序、所选项目的只读输入和原版 Pod 构建。不会启动模型。
- `bash deploy/k3s/verify.sh` 要求 lab-worker-2 和 lab-worker-3 均已就绪。实测两个不同节点上的独立工作区、断连隔离、并发编译和 Pod 示例反例。可用 `KERNEL_LAB_REQUIRED_NODES` 指定其他两台需要核实的节点。此变量只检查实际调度结果。
- `bash deploy/k3s/verify.sh <已结束的双开发实验ID>` 继续从原提交和目标启动一次全新的真实实验。沿用原实验的整轮总时限或不限时设置，旧版的两项时限合并计算。核对两个节点、两条开发线程、并行时段、提交哈希、基线和候选的独立 验收作业及最终评审。

真实开发和验收可能跨越终端的生命周期。可在 server 上交给 systemd 用户服务运行，登录凭据仍由控制端本地读取。下面的例子验证 server 和 WSL。把 RUN_ID 设为一个已完成的双开发实验 ID。

```bash
umask 077
unit="kernel-lab-k3s-validation-$(date +%Y%m%d-%H%M%S)"
systemd-run --user --unit="$unit" --working-directory="$PWD" \
    --property=UMask=0077 --property=KillMode=mixed --property=TimeoutStopSec=1h \
    --property=StandardOutput="append:$setup/$unit.log" --property=StandardError=inherit \
    --setenv=PATH="$HOME/.local/bin:$HOME/.codex/packages/standalone/current/codex-path:/usr/local/bin:/usr/bin:/bin" \
    --setenv=KERNEL_LAB_REQUIRED_NODES=lab-server,lab-worker-2 \
    /bin/bash "$PWD/deploy/k3s/verify.sh" "${RUN_ID:?}"
```

验收使用本机专用端口 17839，记录保存在 `cluster-setup/verification.*/`，包括原生 Pod 事件、实验记录、验收作业及输出。脚本退出后关闭本次验证启动的服务，不切换线上入口。

## 工作站切换

在服务没有活动会话、验收作业和沙箱时，备份用户配置和隧道的 systemd drop-in。将本机配置的 `executor.kubeconfig` 指向 `~/.config/kernel-lab/k3s` 的绝对路径，将 `tunnel.conf` 放入 `~/.config/systemd/user/kernel-lab-tunnel.service.d/`。切换时一并移出依赖 kind 输入挂载的 `zm-inputs.conf`。重载用户 systemd，再启动隧道与控制端。核对端口 17829 和 7820，以及历史实验和两台机器的实际 Pod 落点。回退时恢复保存的配置与 drop-in，保留两个集群的数据。

共享卷会按实际 POSIX 权限检查可执行文件。这里的 `actimeo=0` 和 `nolease` 配合使用，避免程序第一次读完后丢失执行权限。未启用节点缓存时，远端 Git、CMake 和 Ninja 会产生大量元数据请求。测量并发时分别看 Pod 创建时间、模型实际开始和结束时间、提交完成时间以及 Pod 的两次构建耗时。
