# 澎湃备份（pengpai.yueqihe 1.1.31）原理分析与 Unraid 移植

> 目标：让小米 HyperOS 手机把整机备份（相册、应用数据、联系人等）直接写进 Unraid 上的目录，
> 效果等同于小米官方「智能存储」NAS。
>
> 结论：**可以**。这个 fpk 本质上是「fnOS 应用外壳 + 一个 Go 管理服务 + 一套 Python 协议桥」，
> 所有和 fnOS 绑定的部分（包环境变量、网关登录、共享目录、向导）只有薄薄一层。
> 本目录提供了一套已验证可启动的 Docker/Unraid 封装。

## 现成镜像 / 仓库

- GitHub（私有）：<https://github.com/hecang01/pengpai-backup>
- Docker Hub：`hecang01/pengpai-backup:1.1.31-r2`（同时提供 `latest`；应用本身仍为 1.1.31）。
  若 Docker Hub 尚未推送或当前不可达，可按 4.3 在本地构建，或使用本机已加载的 `1.1.31-r2` 镜像/tar。
- Unraid 双实例模板：`pengpai-backup-a.xml`（192.168.1.71）、`pengpai-backup-b.xml`（192.168.1.72）

```bash
docker pull hecang01/pengpai-backup:1.1.31-r2
```

不想自己构建可直接用上面的镜像，跳到 4.4。

---

## 0. 结论速览

| 项目 | 结论 |
|---|---|
| 技术可行性 | 高。协议实现完整，不依赖 fnOS 私有驱动；只依赖 Python3、Samba、FUSE |
| 已验证（本机 Debian 12 容器） | 后端启动、管理页反代、小米扫码会话发起、守护/重启/优雅停止 |
| 未验证（缺条件） | 真机扫码后的证书签发、云端注册、手机配对、SMB 写入、FUSE 跨设备还原 |
| 必要适配 | 3 处：`TRIM_*` 环境变量、fnOS 网关身份头、数据目录初始化 |
| 运行要求 | 单实例可用 host 网络；双实例使用 Unraid 自定义网络 `br0`（ipvlan）+ 固定 IP；非 root 用户；`/dev/fuse`（仅跨设备还原） |
| 主要风险 | 小米账号/协议风险；管理页权限极高；逆向协议随小米更新失效 |

---

## 1. 它到底是什么

`pengpai.yueqihe` 是飞牛 fnOS 应用商店的第三方应用「澎湃备份」。它在 NAS 上**伪装成一台
小米「智能存储」设备（设备类型 20）**，走小米手机自带的 MiConnect / Lyra 互联协议：

1. 用**小米账号扫码授权**，向小米云登记一台类型为 20 的存储设备；
2. 在局域网用 mDNS 广播 `_lyra-mdns._udp`，让手机「设备互联」发现它；
3. 手机与 NAS 完成证书双向认证（AccountPair）；
4. 手机通过 DFS（DistributedFile）RPC 拿到 NAS 上的 SMB 账号、端口、路径、容量；
5. 手机用 SMB 把备份文件直接写进 NAS 目录；
6. NAS 端 Go 服务负责管理页、备份浏览、删除/回收站、保留策略、跨设备还原（FUSE）。

包结构（`tar tzf *.fpk`）：

```
manifest                 应用元数据（平台 x86、版本、依赖）
cmd/main                 启停脚本：拉起 guicang-console-amd64
cmd/install_*            安装钩子：检查 /dev/fuse、python 依赖、初始化存储
config/resource          声明 fnOS 数据共享目录 MiuyBackup
app.tgz                  guicang-console-amd64（16MB Go 二进制）+ protocol/*.py
ui/                      管理页 iframe 配置（fnOS 网关代理 unix socket）
```

`app.tgz` 里的 `protocol/` 是作者从手机端 `libmicontinuity.so`、
`com.milink.service` APK 逆向出来的协议实现（代码注释里保留了 native 函数地址），
Go 二进制负责 UI/任务/存储，Python 负责协议与 SMB 编排。

---

## 2. 原理分层

### 2.1 安装与运行环境（fnOS 外壳）

`cmd/main start` 做三件事（对应源码行）：

```bash
mkdir -p "$VAR/state" "$VAR/protocol/kcp-reference"
cp "$DEST"/protocol/*.py "$DEST/protocol/public-root-*.pem" "$VAR/protocol/"
nohup "$console" -fpk-core -listen 127.0.0.1:8767 \
      -unix-socket "$DEST/guicang.sock" -python /usr/bin/python3 \
      -bridge "$VAR/protocol" -runtime-root "$VAR/protocol" \
      -data-dir "$VAR/state" >> "$VAR/pengpai-backup.log" 2>&1 &
```

- `-fpk-core`：后端；会再拉起一个 `-fpk-web @guicang-backend-…` 子进程（管理页）。
- 管理页不监听 TCP，只监听 `TRIM_APPDEST/guicang.sock`（Unix socket），由 fnOS 网关鉴权后转发。
- 环境变量：`TRIM_APPDEST`（程序目录）、`TRIM_PKGVAR`（数据目录）、`TRIM_USERNAME`（SMB 用户名）、
  `TRIM_DATA_SHARE_PATHS`（数据共享）。
- `install_init` 检查 `python3/smbd/smbclient/testparm/fusermount3` 与 `requests/cryptography`；
  `install_callback` 要求可读写 `/dev/fuse`。
- `install_storage.py` 在 `state/application.json` 写入备份根目录，并校验它必须位于 `/vol*` 下。
  **这一步我们可以绕开：直接预置 application.json。**

### 2.2 NAS 身份与证书

- 本地生成 P-256 私钥、32 字节设备哈希；DID = `base64url(device_hash)`。
- 账号哈希 = `base64url(sha256(did + 小米 userId))`。
- 证书 CN 形如 `lyra.<账号哈希>.<DID>.<设备类型>`，设备类型必须是 **20（NAS/存储）**。
- CSR 通过小米官方接口签发（`miconnect` 服务）：
  - `…/MiconnectService/common/lv2Cert` → 中间证书（mijia-cert2，指纹被硬编码允许）
  - `…/MiconnectService/common/lyra/getCert` → 设备证书（mijia-cert3）
- 信任根固定在 `public-root-0efa59bd9691.pem`。
- 证据：`protocol/certificate_identity.py`、`installation_identity.py`、`account_pair_server.py`。

### 2.3 让手机在「智能存储」里看到它（云端 + 局域网）

两条路径同时存在：

**(a) 云端目录（跨网也能看到）** — `protocol/ui_bridge.py::publish`
调用小米 IDM 网关：

```
POST https://idm.api.io.mi.com/app/appgateway/miot/miconnect_server/
     MiconnectService/dm/lyra/updateDevice
payload = {bizCode:1, did, originDid, deviceType:20,
           deviceInfo: JSON{did, type:20, ext:{net_service: base64(frame)}}}
```

`net_service` 帧里带：设备名（默认取 NAS 主机名）、型号 `小米存储`、版本 `1.0`、
IP、`kcp_port=49520`、`medium_types=128`、服务 `DistributedFile/com.milink.service`。
手机拉取账号设备目录（`pullDeviceInfo`）时就能看到这台「存储」。

**(b) 局域网 mDNS** — `protocol/mdns_advertiser.py` + `lyra_advertising.py`

- 服务类型：`_lyra-mdns._udp.local.`，端口 5353；
- 实例名 = 设备哈希前 4 字节的十六进制（如 `A1B2C3D4`）；
- TXT/AppData 是按 native 代码逆向出来的 TLV：通用头（flags/设备类型/短 ID）、
  账号 ID、连接能力、`KCP 端口`、服务位图、状态版本号；
- 加入 224.0.0.251 组播，并响应 `_lyra-mdns` 的 PTR/SRV/TXT 查询；
- 还支持在管理页填「定向发现 IP」，向指定手机单播公告（跨 VLAN/组播被禁时用）。

> 手机上必须开启 **设置 → 设备互联**，否则「智能存储」列表里不会出现 NAS。
> 管理页里的原话：*请先在小米手机的设置中搜索并开启「设备互联」*。

### 2.4 连接与双向认证（KCP + Mesh + AccountPair）

底层是 UDP + KCP（固定 conv `0x12345678`），上面依次是：

```
UDP → KCP（message 模式）
    → TransPackMesh（data_type: 1 物理控制 / 2 逻辑控制 / 4、5 业务载荷）
    → MiConnectFrame / LogiConnInnerFrame（protobuf）
    → AccountPair 握手（帧类型 4/5/6）
```

AccountPair（`protocol/account_pair_server.py`）：

1. 手机发 ClientNotify（随机数、能力、P-256 公钥）；
2. NAS 用临时 P-256 做 ECDH，返回自己的设备证书 + 用设备私钥对
   `server_pub || client_pub` 的签名，整体用 ECDH 共享密钥 AES-GCM 加密；
3. 手机回传自己的证书 + 签名；
4. 双方校验证书链（到固定根）、证书 CN 里的账号哈希 == `sha256(did+account)`，
   从而确认「同一个小米账号」；
5. HKDF 派生 `session_key`/`ticket_key`，后续业务载荷用 AES-GCM 加密。

之后还有「网络服务同步」（NetworkingWorker），交换设备名/型号/IP/服务列表，
再进入 DFS 业务服务。

### 2.5 DFS：把 SMB 凭据交给手机

手机通过逻辑服务 `com.milink.service:DistributedFile` 发起 JSON-RPC
（`protocol/dfs_channel.py`、`dfs_rpc_service.py`、`dfs_data_endpoint.py`）：

- 独立的一次性 UDP/KCP 数据端口 + DataSocket 分帧 + GCM；
- 方法：
  - `distributedfile.init` → 返回 `SambaUserInfo{mUserName, mPassword, mPort, mSambaRoot}`
  - `distributedfile.getPathInfo` → 返回共享名、绝对路径、总容量/可用容量
  - `distributedfile.isExist` / `removeDirectory` → 备份目录探测/清理
- 这些 RPC 包在 NPacket TLV 里，再套 Channel 头（destination channel id）。

**SMB 是私有实例，不碰 fnOS/Unraid 自带的 Samba**（`protocol/managed_storage.py`）：

- Go 服务生成 `smb.conf`（二进制内模板），关键项：

```ini
[global]
security = user
smb ports = <专用高位端口>
interfaces = 127.0.0.1
bind interfaces only = yes
passdb backend = smbpasswd:<私有目录>/smbpasswd
private dir = <私有目录>/private
[XiaomiStorage]
path = <备份根目录>
valid users = <TRIM_USERNAME>
force user = <TRIM_USERNAME>
```

- 私有 smbd 只监听 `127.0.0.1:<port>`；
- Go 的 `storageLANListener.forward` 在各 LAN IP 的**同一端口**上监听并转发到
  `127.0.0.1:<port>`（`main.(*storageLANListener).forward` / `syncLANListeners`），
  手机连 `NAS_IP:<mPort>`；
- 账号密码按小米账号随机生成，只存在内存/私有 passdb 中，通过已加密的 DFS 通道下发。

这样设计的好处：手机不需要知道真实 Samba 用户，NAS 也不暴露共享给局域网其他设备
（端口上只有 SMB 认证，密码是一次性的）。

### 2.6 备份在磁盘上的样子

```
<备份根>/storage/backups/
└── .guicang-devices/
    └── <手机型号>--<12位设备ID>/          # 例：Xiaomi 12S--a1b2c3d4e5f6
        ├── .AllBackup/
        │   └── 20261213_223000/           # 每次备份一个时间戳目录
        │       ├── descript.xml           # 小米备份清单
        │       ├── <各类数据文件/目录>
        │       └── end                    # 完成标记
        └── .AppBackup/                    # 应用备份
```

- 账号隔离：`.guicang-accounts/小米账号-XXXX-<hash>/`；
- 回收站：删除先进 trash，保留策略默认 7 份（`retention`）；
- 跨设备还原时临时目录：`.guicang-restore/<源设备>/<任务ID>/`，含 `active.json`；
- 证据：`managed_storage.py` 的 `DEVICE_ROOTS/BACKUP_FOLDERS/device_root`。

### 2.7 管理页与 Go 服务

Go 二进制内嵌整套前端（`web/app.js`、`live.js`、`tasks.js` 等），提供：

- 扫码登录/退出小米账号；
- 设备、备份记录、备份内容浏览、单文件下载；
- 完整性校验、回收站/永久删除、保留策略/定时清理；
- 跨设备还原：把源手机备份通过 **FUSE** 挂载成一个只读视图给当前手机读取；
- 导出 ZIP/CSV、日志/诊断、广播目标 IP、显示名等。

管理 API 是 `/api/v1/*`，写操作要求 `X-Guicang-CSRF`（页面 meta 注入）和
`X-Guicang-Request: 1`。原本的登录鉴权完全交给 fnOS 网关：
请求必须带 `X-Trim-Userid` / `X-Trim-Username` / `X-Trim-Isadmin: true`。

---

## 3. 关键证据索引

| 结论 | 位置 |
|---|---|
| 设备必须类型 20、证书 CN 规则 | `protocol/account_pair_server.py`（`own.device_type != 20`、CN 拆分） |
| 云端登记 updateDevice / 类型 20 / kcp 49520 | `protocol/ui_bridge.py::publish` |
| mDNS 服务类型与 AppData TLV | `protocol/lyra_advertising.py`、`mdns_advertiser.py` |
| 同账号校验 | `account_pair_server.py` 的 `peer_not_same_account` |
| SMB 共享名 `XiaomiStorage`、目录布局 | `protocol/managed_storage.py` |
| DFS RPC 方法 | `protocol/dfs_rpc_service.py` |
| 私有 smbd 配置模板 | Go 二进制字符串 `[global] … [XiaomiStorage]` |
| LAN 端口转发 | Go 符号 `main.(*storageLANListener).forward` / `syncLANListeners` |
| 管理 socket | `cmd/main`（`SOCKET="$DEST/guicang.sock"`） |
| FUSE 还原 | Go 符号 `restoreFuse*`、`mountRestoreView`；`install_callback` 检查 `/dev/fuse` |

---

## 4. Unraid 落地架构

```
小米手机 ──mDNS/UDP 5353──┐
   │  KCP/UDP 49520       │
   │  SMB → NAS_IP:高位端口 │
   ▼                       ▼
┌─────────────────────────────────────────────┐
│ Unraid (host network)                       │
│  ┌───────────────────────────────────────┐  │
│  │ 容器 pengpai-backup                   │  │
│  │  nginx :8867 ──unix──► guicang.sock   │  │
│  │      │ 注入 X-Trim-*（Basic Auth 可选）      │  │
│  │  guicang-console（非 root）            │  │
│  │   ├─ Python 协议桥（KCP/DFS/mDNS）     │  │
│  │   └─ 私有 smbd 127.0.0.1:<port>       │  │
│  └───────────────────────────────────────┘  │
│   A: /mnt/user/appdata/pengpai → /data      │
│      /mnt/user/backup/mi       → /vol1/backup│
│   B: /mnt/user/appdata/pengpai-b → /data    │
│      /mnt/user/backup/mi-b     → /vol1/backup│
└─────────────────────────────────────────────┘
```

### 4.1 三个适配点（与 fnOS 的差异）

1. **包环境变量**：入口脚本设置
   `TRIM_APPDEST=/opt/pengpai/app`、`TRIM_PKGVAR=/data`、`TRIM_USERNAME=pengpai`、
   `TRIM_DATA_SHARE_PATHS=/vol1/backup`，并预置 `/data/state/application.json`。
2. **网关鉴权**：nginx 反代 Unix socket，注入
   `X-Trim-Userid: 1`、`X-Trim-Username: admin`、`X-Trim-Isadmin: true`，
   对外再加私网白名单；Basic Auth 可选（当前部署未启用）。
3. **共享目录**：不使用 fnOS 的 `MiuyBackup` 共享，直接把宿主目录挂到 `/vol1/backup`；
   备份根为 `/vol1/backup/storage/backups`。

> **为什么必须是 `/vol1/backup`**：程序沿用 fnOS 的存储授权检查，备份目录必须位于
> `/vol*` 存储空间下的**子目录**，且不能是卷根，也不能是符号链接或嵌套 bind mount。
> 挂到 `/backups` 或直接挂到 `/vol1` 都会在 UI 报「备份位置缺少读写权限」。

### 4.2 目录说明

```
unraid-pengpai/
├── Dockerfile
├── build.sh                 # 从 fpk 重新组装构建上下文并 docker build
├── app/                     # 已从 fpk 解出的程序（可直接构建）
├── rootfs/entrypoint.sh     # 用户/目录/配置/后端/nginx/守护
├── rootfs/auto_merge.py     # 自动合并手机分片备份并触发校验（1.1.31-r2+）
├── pengpai-backup-a.xml     # Unraid 实例 A 模板（br0，192.168.1.71）
├── pengpai-backup-b.xml     # Unraid 实例 B 模板（br0，192.168.1.72）
└── docker-compose.yml       # 非 Unraid 环境备用
```

### 4.3 构建（Unraid 上 SSH 执行）

```bash
# 1) 把本目录放到 Unraid，例如
#    /mnt/user/appdata/pengpai-backup/build/
cd /mnt/user/appdata/pengpai-backup/build
chmod +x build.sh rootfs/entrypoint.sh
./build.sh                       # 使用已解包的 app/
# 或者从原始 fpk 重新解包：
# ./build.sh /path/to/pengpai.yueqihe-1.1.31-x86-signed.fpk

docker images | grep pengpai-backup
```

`build.sh` 会在本目录执行 `docker build -t hecang01/pengpai-backup:1.1.31-r2 .`。
镜像约 250–300MB（Samba + Python + nginx）。

**GitHub Actions（可选）**：仓库已带 `.github/workflows/docker.yml`。
在 GitHub 仓库的 Settings → Secrets and variables → Actions 中添加：

- `DOCKERHUB_USERNAME`
- `DOCKERHUB_TOKEN`

然后在 Actions 页手动运行 `docker` 工作流（或推 `v*` tag），会自动构建并推送
`hecang01/pengpai-backup:1.1.31-r2` 和 `:latest`。

### 4.4 Unraid 双实例部署（A/B，当前方案）

两个实例使用同一个镜像，各自绑定一个小米账号。**同一个 Unraid 上要给每个容器独立 IP，不能使用 `host` 网络**：使用 Unraid 已有自定义网络 `br0`（ipvlan）并给每个容器分配固定 IP。

| 项目 | 实例 A | 实例 B |
|---|---|---|
| 模板文件 | `pengpai-backup-a.xml` | `pengpai-backup-b.xml` |
| 容器名 | `pengpai-backup-a` | `pengpai-backup-b` |
| 网络 | `br0`（Custom） | `br0`（Custom） |
| 固定 IP | `192.168.1.71` | `192.168.1.72` |
| 管理页 | `http://192.168.1.71:8867/` | `http://192.168.1.72:8867/` |
| 应用数据 `/data` | `/mnt/user/appdata/pengpai` | `/mnt/user/appdata/pengpai-b` |
| 备份目录 `/vol1/backup` | `/mnt/user/backup/mi` | `/mnt/user/backup/mi-b` |
| 绑定账号 | 现有 7011 | 第二个小米账号 |

步骤：

1. 在 Unraid 的 `br0` 网络（本机为 ipvlan）上使用固定 IP；在路由器上为 `192.168.1.71`、`192.168.1.72` 做 DHCP 保留或放到 DHCP 池外。
2. 把 `pengpai-backup-a.xml`、`pengpai-backup-b.xml` 复制到
   `/boot/config/plugins/dockerMan/templates-user/`，并按 DockerMan 习惯改名为
   `my-pengpai-backup-a.xml`、`my-pengpai-backup-b.xml`。
   **当前部署不启用 Basic Auth，模板里也没有 WEB_PASSWORD 配置**；管理页只在内网开放。如需认证，可自行添加 `WEB_USER`/`WEB_PASSWORD` 环境变量。
3. Unraid Docker → Add Container → 分别选择两个模板。模板中：
   - `Network` 为 `br0`，`MyIP` 为对应固定 IP（不要改成 host）
   - `ExtraParams` 含 `--device=/dev/fuse --cap-add=SYS_ADMIN --stop-timeout=90 --restart unless-stopped`
   - `/data` 与 `/vol1/backup` 按上表设置，**两个实例必须使用不同目录**
   - 环境变量 `PUID=99`、`PGID=100`、`APP_USER=pengpai`、`WEB_PORT=8867`（两个实例 IP 不同，端口可以相同）、`TZ=Asia/Shanghai`；管理页默认不启用 Basic Auth，如需可额外设置 `WEB_USER`/`WEB_PASSWORD`
4. 分别在浏览器打开 `http://192.168.1.71:8867/`、`http://192.168.1.72:8867/`：
   - A 保留原设备身份/证书/小米账号会话，不需要重新扫码；IP 变化后手机 1 可能需要刷新“智能存储”列表或重启小米备份 App。
   - B 是新身份，首次打开后显示二维码，用**手机 2 自己的小米账号**扫码绑定；手机 2 开启「设置 → 设备互联」。
5. 管理页“智能存储显示名称”分别设为 `NAS-A`、`NAS-B`，便于区分。
6. 后续更新：在 Unraid Docker 页面分别点 Update 即可。两个容器使用同一个镜像 tag，建议一起更新。

**已验证（本机 Unraid 7.4.0）**：

- `br0` 为 ipvlan，子网 192.168.1.0/24、网关 192.168.1.1；
- 固定 IP 容器可被局域网访问，mDNS 组播收发正常（可收到手机的 `_lyra-mdns` 查询），容器可正常访问互联网；
- 应用镜像在 ipvlan 容器中可启动，管理页和 `/api/v1/storage` 正常；
- 注意：ipvlan 下 Unraid 主机自身默认 ping 不到容器 IP（“Host access to custom networks”关闭），这**不影响手机和局域网客户端**；如果要从主机访问容器，可在 Settings → Docker 中打开该设置（通常需要重启 Docker 服务）。

**单实例 host 网络（旧方案，仅作回滚参考）**

```bash
docker run -d --name pengpai-backup \
  --network host --device /dev/fuse --cap-add SYS_ADMIN \
  --stop-timeout 90 --restart unless-stopped \
  -e PUID=99 -e PGID=100 -e APP_USER=pengpai \
  -e WEB_PORT=8867 \
  -e TZ=Asia/Shanghai \
  -v /mnt/user/appdata/pengpai:/data \
  -v /mnt/user/backup/mi:/vol1/backup \
  hecang01/pengpai-backup:1.1.31-r2
```

**迁移与回滚（当前部署已执行）**

- 迁移前保存旧容器 `docker inspect`、旧模板和 `/data` 备份到 `/mnt/user/appdata/pengpai-rollback/`；
- 先创建 B，再用同一份 `/data` 创建 A；**不要同时运行新旧 A**；
- 切换 A 后若需要回滚：停止/删除 A，按上面的 host 网络命令用原 `/data` 重新创建旧容器；
- 两个实例的 `/data` 不可共用；备份目录也不可共用。

### 4.4.1 自动合并手机分片（镜像 1.1.31-r2）

较新的手机系统/备份客户端会把超大文件按 1GB 分片上传（例如
`微信(com.tencent.mm).bak.000`、`...001`），但 `descript.xml` 仍声明未分片的
`微信(com.tencent.mm).bak`。闭源 Go 校验只查这个基名，于是报「备份项声明的文件未找到」。

镜像 `1.1.31-r2` 随容器启动一个 `rootfs/auto_merge.py` 伴随服务（不修改 Go 二进制）：

- 扫描同时含 `end` 和 `descript.xml` 的已完成备份；
- 发现 `xxx.000`、`xxx.001`… 且基名 `xxx` 不存在时，按编号顺序原子拼接为基名，**保留分片**；
- 合并后调用本容器管理 API `POST /api/v1/records/<id>/verify`，等待校验通过；
- 日志在 `docker logs <容器>`，前缀 `[auto-merge]`；
- 默认开启。`AUTO_MERGE_CHUNKS=0` 关闭合并；`AUTO_MERGE_VERIFY=0` 只合并不触发校验；
  `AUTO_MERGE_INTERVAL` 默认扫描间隔 30 秒；
- 触发校验使用容器的管理 API；当前部署未启用 Basic Auth，若自行设置了 `WEB_USER`/`WEB_PASSWORD` 会自动使用；要求容器自身 IP 在 `WEB_ALLOW` 允许范围内（默认允许私网，满足）；
- 首次启动会处理历史已完成的分片备份；没有 `end` 的未完成备份不会动；
- 分片会保留，合并后的备份占用约双倍空间；确认手机恢复流程不需要分片前不要删分片；
- 回滚可继续用 `1.1.31` 镜像，数据格式未变。

如果通过管理页手动触发校验仍看到「备份项声明的文件未找到」，先确认该备份目录里
所有分片连续（`.000` 起无缺号），再查看 `docker logs` 的 `[auto-merge]`；手动处理步骤
见 skill `pengpai-backup-unraid` 的「分片备份导致…」一节。

### 4.5 首次使用

1. 双实例部署时，分别打开 `http://192.168.1.71:8867/`、`http://192.168.1.72:8867/`（当前不启用 Basic Auth，直接打开；若自行设置了密码则输入）；单实例时用对应 IP；
2. A 已保留现有小米账号；B 的页面显示二维码 → 用**手机 2 自己的小米账号**扫码授权；
3. 手机确认后，该实例会申请设备证书并在小米云端登记；
4. 手机上开启 **设置 → 设备互联**；
5. 手机「设置 → 小米澎湃OS → 备份与恢复」或相册的「智能存储」里应出现对应实例
   （显示名在管理页改，建议 NAS-A / NAS-B）；
6. 选择备份项开始备份；管理页可看进度、浏览/删除备份。

首次备份完成后确认落盘：

```bash
ls -la /mnt/user/xiaomi-backup/storage/backups/.guicang-devices/
```

---

## 5. 已验证 / 未验证

**已在 Debian 12 容器（Unraid 内核 6.18）中验证：**

- `cmd/main start` 正常启动（非 root 用户，UID 99/500/999/1000 均可）；
- 管理页经 nginx 反代 + 注入 `X-Trim-*` 头可 200 打开；
- `/api/v1/session` 读取、`POST /api/v1/session` 发起小米扫码会话成功，
  服务器返回 `awaiting_scan` 与 260×260 登录二维码 PNG；
- 写操作能通过 CSRF 校验（页面下发的 `guicang-csrf-token` 回传）；
- 后端被杀后守护循环能自动重启；SIGTERM 3 秒内优雅停止；
- 私有 Samba 以非 root 在 `127.0.0.1:<高位端口>` 启动；用独立 `smbpasswd` 文件认证，
  `smbclient` 能成功建目录并写入文件（等价于手机侧 SMB 写入路径）。

**未验证（需要小米账号 + HyperOS 3.0.305+ 真机）：**

- 扫码授权后的证书签发、`updateDevice` 云端登记是否被小米接受；
- 手机 mDNS 发现、AccountPair、DFS RPC、SMB 写入全链路；
- 跨设备还原（当前测试容器无 `/dev/fuse`；Unraid 上有，但需 `SYS_ADMIN`）。

这些代码路径是完整的，作者在 fnOS 上实测可用（manifest 注明小米 12S 在
HyperOS 3.0.4.0 上无法使用智能存储备份，需 3.0.305+）。

---

## 6. 风险与限制

1. **账号/合规风险**：它用你的小米账号走官方扫码与证书接口，把自己注册成
   小米存储设备。这属于对小米互联协议的第三方实现，可能不符合小米服务条款，
   存在账号被风控、设备被下线、接口被封的可能。请自行评估。
2. **协议逆向**：完全依赖小米私有协议（Lyra/MiConnect/DFS），小米一更新就可能失效；
   应用也需要跟着更新。不要把它当唯一备份。
3. **管理页权限极高**：能浏览、下载、永久删除所有备份，能退出账号并注销云端设备。
   当前部署未启用 Basic Auth，**只在内网开放，不要做公网端口转发**；如需认证可设置 `WEB_PASSWORD`。
4. **仅小米手机**：非小米/非 HyperOS 3.0.305+ 无法使用；iPhone、其他安卓不行。
5. **身份隔离**：一个 `/data` 对应一套身份/账号；双实例的 `/data` 和备份目录都必须独立，不能共用。
6. **`/dev/fuse`**：没有它也能备份，但「跨设备还原」会失败；Unraid 需
   `--device /dev/fuse --cap-add SYS_ADMIN`。
7. **文件系统**：`/vol1/backup` 建议用阵列共享或独立数据集；shfs/FUSE 之上再叠 SMB
   写入性能一般，但可用。备份目录的属主必须是 `PUID:PGID`。
8. **mDNS**：每个实例在各自 IP 上使用 5353/udp；双实例使用 Unraid `br0`（ipvlan）时已验证组播收发正常。若同机还有 Avahi 等服务，出现发现异常时先排查这里。
9. **来源与签名**：这是飞牛商店的第三方签名包，在 fnOS 之外运行不受官方支持。

---

## 7. 故障排查

| 现象 | 排查 |
|---|---|
| 管理页 502/无法连接 | `docker logs pengpai-backup`；确认 `guicang.sock` 存在且属主为 APP_USER；`main status` |
| 二维码不出现 | 容器能否访问 `account.xiaomi.com`；`/data/pengpai-backup.log` 是否有 `xiaomi.account` 错误 |
| 扫码后登记失败 | 日志 `registration_failed` / `publication_failed`；换网络（IPv6/代理）重试；确认账号状态正常 |
| 手机看不到 NAS | 手机「设备互联」是否开启；NAS 与手机是否同网段；5353/udp 是否被防火墙/组播隔离；可在管理页加「定向发现 IP」 |
| 手机能看到但备份失败 | 看 `/data/protocol/events.jsonl` 与 `connection-status.json`；确认私有 smbd 已启动（`ps` 里应有 `smbd -s /data/...`）；检查 `/vol1/backup` 属主/空间 |
| 跨设备还原失败 | 确认 `/dev/fuse` 存在、容器有 `SYS_ADMIN`；`fusermount3` 可用 |
| 端口冲突 | 私有 smbd 用专用高位端口；若日志提示「本机文件服务端口 %d 已被占用」，换时间重启或排查占用 |
| 备份需检查，提示声明的文件未找到（如微信 `.bak`） | 手机把大文件分片上传了。镜像 `1.1.31-r2` 的 `[auto-merge]` 会自动合并并触发校验；先看 `docker logs` 是否合并成功，分片是否从 `.000` 起连续。更早的镜像需手动拼接，见 skill |
| 删除提示“有文件任务进行中” | `/api/v1/tasks` 只显示 backup 任务；去 `/data/state/accounts/<account-key>/application.json` 的 `tasks` 查 `kind=verify`、`state=verifying` 的残留任务。停容器、备份该文件、移除该任务、重启后再删除。不要热改；清理任务历史不影响备份文件 |
| 升级 | 替换镜像 tag + 重建容器；`/data` 保留身份与账号，无需重新扫码 |

清理：

```bash
docker rm -f pengpai-backup
# 备份数据在 /mnt/user/xiaomi-backup/storage/backups，按需保留
# 身份/账号在 /mnt/user/appdata/pengpai-backup，删除后需重新扫码
```

---

## 8. 附：fnOS 与 Unraid 的对应关系

| fnOS | 本方案 |
|---|---|
| `TRIM_APPDEST=/var/apps/pengpai.yueqihe/target` | `/opt/pengpai/app`（镜像内） |
| `TRIM_PKGVAR=/var/apps/pengpai.yueqihe/var` | `/data`（持久卷） |
| fnOS 数据共享 `MiuyBackup` | `/vol1/backup`（Unraid 共享） |
| fnOS 网关 unix socket + 登录态 | nginx 反代 + 注入 `X-Trim-*`（Basic Auth 可选，当前未启用） |
| fnOS 安装向导选目录 | 预置 `application.json` |
| `TRIM_USERNAME`（包用户） | 容器内 `pengpai`（PUID/PGID 可配） |
| `/dev/fuse`（安装时检查） | `--device /dev/fuse --cap-add SYS_ADMIN` |
