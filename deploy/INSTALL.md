# 安装 Kernel Lab

## 一条命令安装

```bash
curl -fsSL https://github.com/smresnf/kernel-lab/releases/latest/download/install.sh | bash
```

同一个入口可以在每台机器上反复运行。选择 `1` 安装 server，已有 server 会直接进入签发步骤。输入客户端可达的域名，脚本将单行密钥保存到家目录的私有 `.join` 文件。选择 `2` 安装 client，按提示粘贴密钥或填写文件路径。若已放在 `~/kernel-lab.join`，确认使用即可。密钥输入不回显。留空只在 `~/.local/share/kernel-lab/client/` 安装经过校验的 K3s 程序和安装文件，不创建网卡或启动服务。重新运行即可加入。

若要锁定版本或先审阅脚本，在空目录执行以下命令。

```bash
release=https://github.com/smresnf/kernel-lab/releases/download/v0.1.8
curl -fsSLO "$release/install.sh"
curl -fsSLO "$release/SHA256SUMS"
sha256sum -c --ignore-missing SHA256SUMS && bash install.sh
```

独立脚本选择 server 时会下载并校验对应版本的源码包。解压源码包后也可在根目录直接运行。选择 client 不下载项目源码。

### 非交互用法

```bash
# server 在本机生成一份独立的单行密钥
bash install.sh invite --wireguard --server lab.example.com --out "$HOME/client.join"

# client 仅安装，之后再用私下收到的文件加入
bash install.sh client --prepare
bash install.sh client --join "$HOME/kernel-lab.join" --check
bash install.sh client --join "$HOME/kernel-lab.join"
```

### 从旧工作站迁移

已安装新版时，重复使用同一份配置会保留原服务。若检测到由旧版工作站脚本安装的 client，先在 server 上排空旧节点，正常卸载共享卷，迁移或清理本机卷，撤销旧 WireGuard 对端并删除旧节点登记。为原地址重新签发邀请，可用 `--name` 保留节点名。请确认旧节点无法重新连接，且本地需要保存的内容已备份。安装器只在识别出旧版标记、确认同一私网地址、没有剩余本机卷或外部挂载、用户输入 `REINSTALL` 后才调用 K3s 原生卸载器。它会删除本机旧容器数据。其他来源的 K3s 不会被覆盖。

### 镜像拉取与代理

默认安装不下载离线镜像包。各节点的 containerd 按需从 Docker Hub 和 OpenSandbox 使用的阿里云镜像仓库拉取镜像。第一次运行示例时还要拉取 GCC 镜像，后续复用本机缓存。

每台机器使用自己的代理。先让当前终端拿到系统代理环境变量，再以普通用户运行安装器。仅在浏览器里设置代理不会传给安装器。WSL2 里填写的代理地址须能从该发行版访问。

- 安装器按协议优先使用 `CONTAINERD_HTTP_PROXY` 和 `CONTAINERD_HTTPS_PROXY`，其次用 `HTTP_PROXY` 和 `HTTPS_PROXY`，缺少时用 `ALL_PROXY`。普通代理变量也支持小写。新机器没有代理时直连。
- 安装器通过 systemd 的 `EnvironmentFile` 给 K3s 传递[原生 containerd 代理变量](https://docs.k3s.io/advanced#configuring-an-http-proxy)。代理地址仅写入 root 可读的 `/etc/rancher/k3s/kernel-lab-proxy.env`。面板和隧道使用扩展过的 `NO_PROXY`，保留原有条目并加入本机、Pod、Service 和启用的 WireGuard 私网。containerd 额外保留 `CONTAINERD_NO_PROXY`。
- 代理配置在安装时保存。修改代理后，用更新过的环境重新执行原安装命令。重装 server 前需先排空并停止面板。安装器保留运行中的 K3s，按提示排空对应节点后重启 `k3s` 或 `k3s-agent` 即可生效。重跑时未传代理会保留已保存的 containerd 配置。

### 可选的离线镜像包

无法访问镜像站时，在 server 和每台 client 上运行以下命令，按原来的菜单选择角色。

```bash
curl -fsSL https://github.com/smresnf/kernel-lab/releases/latest/download/install.sh | bash -s -- menu --offline-images
```

非交互安装同样可以加 `--offline-images`。分两步安装 client 时，准备和加入都要带这个选项。

```bash
# server
bash install.sh server --wireguard --offline-images

# client，可跳过 prepare 直接加入
bash install.sh client --prepare --offline-images
bash install.sh client --join "$HOME/kernel-lab.join" --offline-images
```

该选项只预载镜像。安装器从 GitHub Releases 下载归档并核对 SHA-256，启动前交给 [K3s 原生镜像导入](https://docs.k3s.io/add-ons/import-images)。主程序和系统依赖仍需下载或提前准备。v0.1.8 沿用 v0.1.1 的镜像，amd64 归档的下载量如下。

| 镜像包 | server | client |
|---|---:|---:|
| K3s 官方 air-gap 包 | 186 MiB | 186 MiB |
| OpenSandbox execd、egress 和示例 C++ 工具链 | 378 MiB | 378 MiB |
| OpenSandbox 控制器、网关和 API 服务 | 203 MiB | 无需下载 |

默认下载缓存为 `~/.cache/kernel-lab/downloads/`。用 `client --prepare` 提前准备的客户端会沿用 `~/.local/share/kernel-lab/client/`。可预先放入同名文件，安装器仍会校验。ARM64 节点只下载相应架构的 K3s 镜像包。只有传入 `--offline-images` 才会读取 `~/.local/share/kernel-lab/client/images/SHA256SUMS` 并导入额外镜像。清单中与发行包同名的文件必须匹配该版本的校验值。只使用可信管理员提供的归档。

K3s 从 `/var/lib/rancher/k3s/agent/images/` 导入，启用 [K3s 条件导入](https://docs.k3s.io/installation/airgap)。重跑安装时不重写相同文件，K3s 重启时复用 `.cache.json`。若镜像已被手动清除，先排空该节点，再按 K3s 文档重新导入。已有集群模式沿用原有镜像和配置。本地模式无需这些镜像。

## 先选机器

指定一台 server，可以自动建立 WireGuard 私网，也可以沿用已有私网。它运行主程序、面板、OpenSandbox 和原生 K3s，也可以承接工作。每台 client 只运行 K3s agent 和集群分配的 Pod。客户端无需 Python、Docker、项目仓库或 Codex 登录文件。

- 支持使用 systemd 的 Linux 与 WSL2。新资源池和现有项目镜像使用 x86-64。ARM64 可安装 K3s agent，但现有开发模板只会把任务分给 amd64 节点。
- WSL2 需要在发行版内启动 systemd，检查 `ps -p 1 -o comm=` 的结果。若还没启用，按 [微软的 systemd 说明](https://learn.microsoft.com/windows/wsl/systemd) 设置。WSL 实例停机或宿主休眠时，节点也会离线。
- server 需要普通用户的 systemd 会话、Python 3.12 以上版本、venv、Git、bubblewrap、g++ 和 curl。使用 apt 的系统会安装缺少的依赖。其他系统请先安装发行版对应的包。使用 LFS 的项目另需 Git LFS。server 和 client 都要能使用 Bash、curl、CA 证书、sha256sum 和管理员权限。
- 节点名需唯一。按 [K3s 网络要求](https://docs.k3s.io/installation/requirements) 配置私网和防火墙。client 要能访问 server 的 TCP 6443，节点之间需要 UDP 8472 和 TCP 10250。只允许集群内部通信。脚本不改公网入站防火墙或反代。K3s 默认的 Pod 和 Service 网段分别是 `10.42.0.0/16` 和 `10.43.0.0/16`，不能与实际内网冲突。
- 当前版本使用 K3s v1.35.12+k3s1、Helm v3.19.4 和 OpenSandbox 1.3.1。安装时下载这些固定版本并校验 SHA-256。请确保能访问 GitHub、系统包源、Helm 下载站和 Python 包源，或提前准备这些依赖。自定义项目的镜像需要另行提供。

## 使用域名和密钥自动组网

1. 给 server 准备一个能从 client 访问的域名，允许 UDP 51885 入站。对动态 IPv6，使用路由器或 DDNS 服务更新 AAAA 记录。推荐使用指向这台机器的独立域名，避免不可达的 A 记录和 HTTP 代理。client 必须有能到达该地址的网络，WSL2 也要在发行版内验证。脚本不需要域名服务商的账号。
2. 预留 `klwg` 和 `10.85.35.0/24`。两端需要内核支持 WireGuard、VXLAN 和 systemd。在 apt 系统上安装器会补齐 wireguard-tools、iproute2、iptables。其他系统请预装，server 还需要 flock。只允许私网访问 K3s 端口。不要将 UDP 8472 暴露到公网。
3. 在新 server 上用日后登录 Codex 的普通用户安装。已有原生集群可按下文单独升级组网服务。

```bash
bash install.sh server --wireguard
```

节点间的 Flannel、kubelet 和存储流量经过各自的 WireGuard 直连链路。每台 client 在 server 上单独签发。加 `--check` 只检查服务和可用地址。

```bash
bash install.sh invite --wireguard --out "$HOME/client.join"
```

签发使用 `wg genkey` 为该机器生成一对密钥。server 依次分配 `10.85.35.2` 到 `10.85.35.254`，把新公钥及唯一的 /32 写进 WireGuard 配置，用 `wg set` 在线添加，无需断开已有节点。密钥文件权限为 0600，内含该机器的私钥、server 公钥、私网信息和绑定集群 CA 的 [K3s 临时令牌](https://docs.k3s.io/cli/token)。server 的私钥和集群管理凭据留在 server。

通过受信任的私有连接把 `install.sh` 和 `client.join` 放到 client 自己的家目录。WSL2 请使用 Linux 家目录。下方是旧格式邀请的用法，域名在客户端指定。使用包含域名的新密钥时省略 `--server`。

```bash
cd "$HOME"
chmod 600 client.join
bash install.sh client --server lab.example.com --join client.join
```

client 先用 `wg-quick` 建立隧道，握手成功后再连接 `https://10.85.35.1:6443`。节点名默认为 `lab-worker-<地址末段>`，可用 `--name` 覆盖。K3s 和 Flannel 使用 klwg，原来的上网默认路由不变。服务由 systemd 管理，重启时先启动隧道。中途网络断开时，恢复后可以用同一条命令重试。

- **一小时内完成首次注册**。K3s 临时令牌到期后，已经加入的节点使用自己的证书。WireGuard 对端一直保留。每份文件只能交给一台可信机器，复制到另一台会争用同一地址。确认加入后删除两端的邀请文件。令牌过期不会自动释放地址，也不会撤销 WireGuard 权限。
- 撤销权限时，对已加入节点先排空工作并移除 K3s 节点。在 server 上按地址核对 `sudo wg show klwg allowed-ips`，把相应的公钥保存到变量 `peer`，用 `sudo wg set klwg peer "$peer" remove` 移除该对端，同时从 `/etc/wireguard/klwg.conf` 删除相应的 `[Peer]` 段。容器化工作站在 vpn 服务内运行 wg，持久配置位于 `~/.config/kernel-lab/cluster/klwg.conf`。若邀请泄露，立即撤销对端并用 [K3s token delete](https://docs.k3s.io/cli/token) 删除尚未过期的入群令牌。不要粘贴令牌或私钥。
- 使用动态 IPv6 时，配置始终保留域名。client 每 30 秒调用 [WireGuard 官方 DNS 脚本](https://git.zx2c4.com/wireguard-tools/tree/contrib/reresolve-dns/reresolve-dns.sh)，距上次握手超过 135 秒才重新解析。恢复时间也受 DNS 缓存、DDNS 更新和握手重试影响。使用系统随附的脚本，缺少时下载固定版本并校验 SHA-256。
- 在 client 查看 `systemctl is-active wg-quick@klwg kernel-lab-wg-dns.timer k3s-agent`、`sudo wg show klwg endpoints` 及 `sudo wg show klwg latest-handshakes`。在 server 按下文检查节点状态。IPv6 改变后无需重装 K3s。

## 节点直连与只读存储

新装的原生 server 和 client 自动加入全互联网络。已有原生集群先在 server、再在每台 client 上执行 `bash install.sh mesh`。只更新组网服务，保留 WireGuard 身份和 K3s 注册。容器化 vpn 旧部署请先迁移到原生 server。升级期间没有完成互联的节点之间可能暂时无法通信，先排空工作。

- 每个节点只给对端一个 `/32`。server 在隧道内的 `10.85.35.1:51886` 提供 [WireGuard](https://www.wireguard.com/) 已知的公钥、内网 IP 和最近认证的 UDP 地址。Linux 用 systemd 定时器每 30 秒获取一次，Windows 用计划任务每分钟获取一次。新节点第一次握手后，其他机器用 `wg set` 增量更新。撤销也在下一次成功同步时生效。目录短暂离线时保留原有连接。
- server 仍需域名和 DDNS。其他节点可以使用动态公网 IPv6，无需逐台维护 DNS。节点之间需要可达的 UDP 路径，受限 NAT 或入站防火墙可能阻止直连。不会自动改用 server 中继。只通过隧道开放服务端口。`sudo wg show klwg allowed-ips` 和 `sudo wg show klwg latest-handshakes` 可核对每个对端。
- Windows 同机运行 [WSL2 镜像网络](https://learn.microsoft.com/windows/wsl/networking#mirrored-mode-networking) 时，两个系统要分别领取邀请，使用不同地址和端口。Windows 默认 UDP 51887，Linux 自动选端口。同机 WireGuard 通过本机回环通信。安装器为 WSL 的实验网段设置独立路由，不改变默认上网路径。

### 一台机器提供共享

已有的 server、client 直接使用各自的 WireGuard 地址。仅用于存储的机器，在 server 上另签发一份邀请。这份邀请只含隧道信息，没有 K3s 令牌。仅授予可信设备。请通过私密通道传输邀请文件和共享凭据。

```bash
bash install.sh invite --wireguard --storage-only --server lab.example.com --out "$HOME/storage.join"
```

**Linux** 上仅存储的主机运行 `bash install.sh storage --join "$HOME/storage.join"`。已有集群节点跳过这步。使用本机 Samba 在 klwg 地址上提供已有目录，限制来源为隧道网段，使用专门的只读账号，禁用访客并要求 SMB 3.1.1 加密。保留主机原有 Samba 服务和权限管理。暂存卷的配置模板也可用 `project_mounts.py --storage-ip` 指定其实际宿主地址。

**Windows x64** 上从同一版本的 Releases 获取 `install-storage.ps1` 并核对 SHA-256。准备已有目录和专用账号凭据。凭据文本文件只有两行，分别是 `username=` 加一个新本地账号名，以及 `password=` 加至少 30 位随机密码。建议使用随机生成的 Base64 文本，使用 ASCII 文件，权限只给管理员。以管理员身份执行以下命令。

```powershell
.\install-storage.ps1 -Join .\storage.join -Share Models -Path 'D:\data' -CredentialFile .\reader.ini
```

脚本使用[官方隧道服务](https://github.com/WireGuard/wireguard-windows/blob/master/docs/enterprise.md)，缺少 WireGuard 时校验 MSI 签名后安装。只为指定目录新建加密的只读共享。请确认 NTFS 权限允许专用账号读取该目录，脚本不会递归修改磁盘权限。仅在 klwg 上为隧道网段添加 TCP 445 入站规则，不要在公网开放 SMB。若已安装这个存储节点，后续更新脚本可以省略 `-Join`。

### 在 server 注册共享

在 server 上使用同一份专用凭据文件，以普通用户运行。`--node` 可以是 K3s 节点名或存储机的 WireGuard 地址。以下假设该机器分到了 `10.85.35.4`。

```bash
chmod 600 "$HOME/reader.ini"
bash install.sh volume --node 10.85.35.4 --share Models --claim project-models \
  --node-label files --directory 'D:\data' --credentials "$HOME/reader.ini"
```

该命令在缺少 [SMB CSI](https://github.com/kubernetes-csi/csi-driver-smb/blob/master/docs/driver-parameters.md) 时通过 Helm 安装驱动，然后创建 Secret、保留数据的静态 PV 和 opensandbox 命名空间的只读 PVC。`--check` 使用 API server 的 dry-run，不能替代实际挂载测试。每个共享单独使用一个卷，更换来源时使用新卷名。确认加入和挂载后删除两端临时邀请与凭据文件，将所需备份留在受限存储中。

### 启用独立 Pod

按[执行器镜像说明](../README.md#任务-pod-与独立工作区)准备带有 `codex-exec-server`、Python 3 和项目工具链的非 root 镜像，确保各计算节点都能拉取。首次安装可以直接传入镜像地址。

```bash
bash install.sh server --wireguard --executor-image registry.example.com/team/kernel-lab-executor:0.177.3
```

安装器会写入 `[executor]` 并核对 K3s 权限。镜像可用性需在实际运行时验证。示例项目仍使用命令池，在面板为新项目选择「独立 Pod」后才使用执行器。现有安装请按[配置示例](../examples/executor.toml)补充该表，排空会话后重启服务。普通 Git 项目的验收使用 K3s 临时卷，子模块、LFS 和本机资料另需只读输入卷。

### 在面板选择共享目录

打开「项目管理 → 编辑项目 → 其他目录 → 添加目录」。在「存储节点」里选择一台机器，再选择共享目录。点击「浏览」可以逐级进入子目录，点击路径上的目录名返回，点击「使用当前目录」确认。也可以直接输入 `cases/step` 这样的相对路径。选择根目录需要点击「挂载整个共享目录」或勾选确认。浏览中的新路径需要明确选用，点击「取消浏览」保留原选择。填写名称、沙盒挂载路径和用途说明后保存。挂载路径使用容器内的绝对路径，例如 `/samples/step`。

- 新注册的共享会在下次打开项目编辑器时出现。`--node-label` 和 `--directory` 给节点和目录设置显示名称，不改变实际绑定的 SMB 地址。已有卷也可以单独补充这两项显示信息。

```bash
kubectl annotate pv kl-share-project-models kernel-lab.dev/node=files \
  'kernel-lab.dev/directory=D:\data'
```

- 面板只列出由安装器登记、在当前命名空间内绑定并满足只读限制的卷。控制面需要列举 PV 和 PVC、管理临时 Job 和执行 `pods/exec` 的权限。浏览时使用执行器镜像启动短时只读 Job，只返回当前层的目录名。首次打开需等待 Pod 就绪，后续点击会短暂复用。Job 到期由 Kubernetes 自动清理。无需在 server 上挂载共享或添加 `access.roots`。
- 项目记录 PVC 名称、UID 和相对子目录。保存时核对目录，启动时复核卷身份。同名重建后需要重新选择。开发和验收 Pod 用 Kubernetes `subPath` 只读挂载。只选子目录时不会同时挂载共享根。主 Agent 在本机只能看到挂载说明。可变数据不能当作固定版本。
- 使用共享时，开发探针可读取 `/tmp/lab-inputs.json` 中的 `shared`，验收脚本可读取只读的 `/tests/shared.json`。两者都按资源名称列出 `target`、`subpath` 和 `claim`。脚本应使用当前挂载路径，避免依赖固定目录。
- 在有输入暂存区的项目中，自定义开发探针可从 `/tmp/lab-inputs.json` 的 `shared` 读取每个资源的 `target`、`claim` 和 `subpath`。按实际挂载路径查找文件，未选择的子树不应被探针访问。
- 本机目录仍可用。旧的 `exports` 和 `export_claims` 路径映射保持兼容。迁移时在原挂载上选择对应共享并保存，复核沙盒路径与检查脚本，再清理预设中不再使用的原路径授权和转发项。已有会话记录无需改写。

迁移原有暂存共享时按以下顺序操作。只注册新的独立 PVC 不需要重建暂存共享。

1. 用 `deploy/k3s/project_mounts.py` 重新生成清单。它会排除独立卷，核对没有其他上层目录重复共享这份数据。
2. 排空会话，暂停面板。若需要重建 Samba 容器，先停止所有引用暂存 PVC 的 Pod。使用本仓库的镜像服务时还需暂时移除 `kernel-lab-reader` DaemonSet，保存原始清单。保留 PVC、PV 和数据。各节点用 `findmnt -t cifs` 确认 CSI 已卸载暂存共享，否则旧文件句柄可能导致 `stale file handle`。
3. 应用共享清单，确认共享就绪，再用原清单恢复镜像服务并等待 DaemonSet 就绪。重启面板后在实际 Pod 中检查 `/proc/mounts` 的服务器地址和只读标志，也可在 Windows 通过 `Get-SmbSession` 核对各工作节点的来源。

## 沿用已有私网新建 server

在源码包根目录，用日后登录 Codex 的普通用户执行。只有系统安装步骤调用 sudo。

```bash
bash install.sh server --check
bash install.sh server
```

多网卡机器可在两条命令末尾加 `--interface klwg`，以这块已有网卡的首个 IPv4 地址作为节点地址并供 Flannel 使用。选择各机器可以互通的网卡。WSL2 使用 NAT 时通常需要另行准备私网。

server 启用 `kernel-lab.service` 和本机的 OpenSandbox 隧道，并为当前账号开启 systemd linger，使退出 SSH 后服务继续运行。面板绑定 [127.0.0.1:7820](http://127.0.0.1:7820/)。开放 HTTPS 请按 [网关配置](../README.md#可选的-https-入口) 单独设置身份验证。

首次生成独立的向量示例仓库。新集群默认使用 `docker.io/library/gcc:14-bookworm`。server 安装时指定 `--offline-images` 会让示例使用 `localhost/kernel-lab-cxx:0.1.1`，所有运行示例的节点都要预载该镜像。重装保留已有项目配置。首次安装时，交互菜单会询问独立 Pod 执行器镜像。留空只启用命令池。面板可以列出已登记的共享，浏览子目录和挂载需要独立 Pod 执行器。安装不会接入任意本地仓库、上传资料或启动模型任务。安装 Codex CLI 后在 server 上运行 `codex login status` 核对登录。

## 面板维护

首次从面板内运行实验的旧版升级时，先排空已有实验。新版把每轮实验交给同一普通用户的独立 systemd 服务。安装后保留用户管理器和 OpenSandbox 隧道运行，单独重启面板即可。

```bash
systemctl --user list-units 'kernel-lab-run-*.service'
systemctl --user restart kernel-lab.service
systemctl --user status kernel-lab.service kernel-lab-tunnel.service
```

在 `~/.local/share/kernel-lab/runs/<实验 ID>/record.json` 中查看 `runner.unit` 和 `runner.invocation`。用 `journalctl --user -u kernel-lab-run-<实验 ID>.service` 查执行日志。面板停用时无法提交新实验或点击排空，恢复后可继续查看。

重新安装 server 会替换执行服务仍在使用的 Python 环境。先排空所有实验，等上面的列表为空，再停止面板并运行安装脚本。停面板本身不会排空实验。

## 已有私网签发邀请并加入

在 server 上执行，使用节点可达的 K3s HTTPS 地址。面板地址和 server 本机的管理转发端口都不能用于入群。

```bash
bash install.sh invite --url https://10.85.35.1:6443 --out "$HOME/client.join"
```

新安装的 server 也保留了独立脚本 `~/.local/share/kernel-lab/server/install.sh`。输出文件权限为 0600，包含版本、地址和 [K3s 临时入群令牌](https://docs.k3s.io/cli/token)。令牌绑定集群 CA，一小时后过期，在有效期内可以重复使用。建议每台机器单独签发，私下传输，加入后删除两端的邀请文件。不要放入仓库或聊天记录。客户端的管理员可以控制其承载的工作负载，只给可信机器发邀请。

把脚本和邀请文件放到 client 的家目录，在 client 上执行。

```bash
cd "$HOME"
chmod 600 client.join
bash install.sh client --join client.join --check
bash install.sh client --join client.join --name worker-01
```

`--name` 可省略，默认使用本机名。client 有多张网卡时同样使用 `--interface`。仅需判断 Linux、WSL2 和 systemd 环境时，使用 `bash install.sh client --check`。检查不会连接集群，实际加入时由 K3s 验证令牌和集群身份。首次启动可能需要数分钟。排查可查看 `journalctl -u k3s-agent`，不要在聊天中粘贴凭据。

## 核对与维护

新 server 上运行以下命令，两端的节点都应显示 Ready。面板接口与 OpenSandbox 隧道均应返回成功。

```bash
systemctl --user status kernel-lab kernel-lab-tunnel
export KUBECONFIG="$HOME/.config/kernel-lab/k3s"
export NO_PROXY="${NO_PROXY:-${no_proxy:-}},127.0.0.1,10.85.35.1"
export no_proxy="$NO_PROXY"
~/.local/share/kernel-lab/server/bin/kubectl get nodes -o wide
curl -fsS http://127.0.0.1:7820/api/projects
curl -fsS http://127.0.0.1:17829/health
```

换地址后，节点可能先恢复 `Ready`，稍后才能执行 Pod 命令。可以在 server 上检查 K3s 到该节点的连接。将示例节点名换成实际名称，预期返回 `ok`。若刚恢复时出现 502，稍后复查。若仍失败，在 client 查看 `journalctl -u k3s-agent` 和 `journalctl -u kernel-lab-wg-dns`。

```bash
~/.local/share/kernel-lab/server/bin/kubectl get --raw /api/v1/nodes/lab-worker-2/proxy/healthz
```

| 场景 | 操作 |
| --- | --- |
| 现有容器化 K3s 工作站 | 运行 `bash install.sh server --existing --check` 只读核对。需要新节点时直接使用 `invite`，不重装现有服务。 |
| 已有 Kernel Lab 资源池的新面板主机 | 准备私有的 `~/.config/kernel-lab/k3s`、`pool.key` 和 kubectl，运行 `bash install.sh server --existing`。沿用部署好的 OpenSandbox 服务，不改集群。签发邀请还需要同版本 K3s CLI。 |
| 仅运行本地示例 | `bash install.sh server --local` 不安装 K3s 或 OpenSandbox。 |
| 暂不启动面板 | 给 server 加 `--no-start`。新建集群时 K3s 与集群组件仍会启动。只检查请用 `--check`。 |
| 更新安装器管理的 server | 先排空实验，停止面板和隧道，再用原模式和网卡参数安装。保留配置、运行记录和项目。 |
| 已有其他安装 | 发现未托管的服务、不同的集群或不同的安装参数时会停止。旧部署的维护方法见 [工作站说明](k3s/README.md)。 |

应用配置保存在 `~/.config/kernel-lab/`，程序位于 `~/.local/share/kernel-lab/server/`，用户服务位于 `~/.config/systemd/user/`。K3s 使用系统服务及其原生数据目录。安装器不会自动清理已有数据。
