# ASA 专用服务端 API 缓存更新器

自动跟踪《ARK: Survival Ascended》专用服务端的 Steam 构建，按服务端 EXE 的 SHA-256 下载对应的 API 缓存 ZIP。更新器启动时立即检查，此后每 5 分钟检查一次。

## Docker 部署（推荐）

| 你的部署场景 | 选择哪种方案 | ZIP 发布到哪里 |
| --- | --- | --- |
| 直接提供下载，或复用同一台主机上的网站 | [方案一 · 无需 Hook（默认）](#方案一-无需-hook) | Docker 卷或网站的 `cache/` 目录，校验后即可下载 |
| 将文件交给另一台服务器、对象存储或已有上传接口 | [方案二 · 使用上传 Hook](#方案二-使用上传-hook) | 先按构建在本机归档，再由脚本投递到指定目的地 |

在装有 Git、Bash、Docker 和 `docker compose` 的 Linux 主机上克隆项目，然后在仓库根目录执行所选方案的命令。支持 amd64 和 arm64，镜像构建所需的 DepotDownloader 安装包已随仓库提供。[Compose 配置](./compose.yaml)

```bash
git clone https://github.com/mangobubu/ARK-Survival-Ascended-Server-API-Cache-Auto-Update.git
cd ARK-Survival-Ascended-Server-API-Cache-Auto-Update
```

### 方案一 无需 Hook

**使用内置下载站时，克隆后即可启动，无需创建 `.env`。** `updater` 把校验通过的 ZIP 写入卷 `asa-cache-published`，`downloads` 以只读方式提供文件。

```bash
bash compose.sh up -d --build
docker compose ps
docker compose logs --tail=30 updater
```

从 Hook 方案切换到直写时，删除 `.env` 中的 `UPLOAD_HOOK` 行，在当前终端执行 `unset UPLOAD_HOOK`，再运行上述启动命令。显式填写 `UPLOAD_HOOK=` 会进入仅归档模式。

在浏览器打开 `http://服务器地址:18780/cache/`。首个构建就绪后，从清单的 `filename` 字段复制完整文件名，替换下方的 `<exe_sha256>.zip`。第二个请求应返回 HTTP `200` 和 `Content-Type: application/zip`。

```bash
curl -fsS 'http://127.0.0.1:18780/cache/catalog.json'
curl -I 'http://127.0.0.1:18780/cache/<exe_sha256>.zip'
```

**已有同机网站时**，可以让更新器直接写入网站的专用 `cache/` 子目录。假设网站根目录为 `/www/wwwroot/example.com`，在与 `compose.yaml` 同级的 `.env` 中填写宿主机绝对路径。

```ini
ASA_SITE_CACHE_DIR=/www/wwwroot/example.com/cache
```

提前创建缓存目录，让更新器可写、网站进程可读取其中的 ZIP。Ubuntu 常规 Docker 部署中，如果项目的 `runtime/` 由 Docker 新建或归 root 所有，更新器使用 UID/GID `10001:10001`。在这种情况下，可用以下命令创建专用目录。

```bash
sudo install -d -m 0711 -o 10001 -g 10001 /www/wwwroot/example.com/cache
```

若 `runtime/` 归普通用户所有，用 `stat -c '%u:%g' runtime` 查看实际 UID/GID，并按该身份授权。若网站也运行在容器中，将同一宿主机目录以 `:ro` 挂载到网站的 `cache/`。执行 `bash compose.sh up -d --build` 应用配置后，可通过 `https://你的域名/cache/<exe_sha256>.zip` 验证同一文件。

### 方案二 使用上传 Hook

需要把 ZIP 交给其他服务时，将上传脚本保存为宿主机的 `hooks/upload`。Compose 将 `hooks/` 只读挂载到容器的 `/hooks`。更新器把校验过的文件存入 `./runtime/archives/<buildid>/<exe_sha256>.zip`，再用三个独立参数调用脚本。

| 参数 | 脚本收到的值 |
| --- | --- |
| `$1` | 容器内已校验 ZIP 的绝对路径，可直接读取 |
| `$2` | Steam 构建号（Build ID） |
| `$3` | 服务端 EXE 的小写 SHA-256，可用 `${3}.zip` 作为远端文件名 |

下面是一个适用于 HTTP PUT 接收端的 `hooks/upload` 示例。将示例地址替换为实际上传地址，并按接收端要求配置认证。镜像已包含 `curl`。脚本使用 Linux 换行（LF），并在接收端确认成功后返回 `0`。

```sh
#!/bin/sh
set -eu
status=$(curl --silent --show-error --output /dev/null --write-out '%{http_code}' \
    --upload-file "$1" "https://upload.example.com/cache/${3}.zip")
case "$status" in
    2??) exit 0 ;;
    *)   echo "Upload returned HTTP $status" >&2; exit 1 ;;
esac
```

在项目的 `.env` 中填写**容器内可执行脚本的路径**。上传地址由脚本管理。

```ini
UPLOAD_HOOK=/hooks/upload
```

在 Linux 宿主机上赋予脚本执行权限，然后启动服务。

```bash
chmod +x hooks/upload
bash compose.sh up -d --build
docker compose logs --tail=30 updater
```

日志出现 `Uploaded build=<buildid>` 表示该构建的 Hook 已成功退出，可到接收端核对 `<exe_sha256>.zip`。本机 `/cache/` 页面仍显示下载进度，私有归档显示「已归档」。远端文件的下载地址由接收端提供。

脚本返回非零或执行超过 5 分钟时，更新器会保留归档，下次从本地重试。同一构建可能多次调用脚本，接收端可用构建号和哈希识别重复投递。

要临时暂停投递，可在 `.env` 中显式设为 `UPLOAD_HOOK=`，再运行 `bash compose.sh up -d`。恢复脚本路径并重新应用后，待上传的归档会自动补传。从方案一切换过来时，已直写完成的历史构建会保留完成状态。

## Docker 配置与运维

### 构建地区与镜像源

启动脚本 `compose.sh` 先按宿主机公网出口选择镜像仓库，再交给 Compose 构建和启动。

中国大陆出口通过 DaoCloud 拉取 Ubuntu 和 Nginx，APT 使用清华大学的 `ubuntu`（amd64）或 `ubuntu-ports`（arm64）镜像，包括安全更新。其他地区使用 Docker Hub 和 Ubuntu 镜像自带的 APT 源。构建日志中的 `ASA source region: cn` 和 `global` 分别表示这两种选择。[DaoCloud 镜像说明](https://github.com/DaoCloud/public-image-mirror) · [清华 Ubuntu 镜像](https://mirrors.tuna.tsinghua.edu.cn/help/ubuntu/) · [清华 Ubuntu Ports 镜像](https://mirrors.tuna.tsinghua.edu.cn/help/ubuntu-ports/)

DepotDownloader 3.4.0 的两个官方 Linux ZIP 随项目放在 `vendor/DepotDownloader_3.4.0/`，合计约 65.47 MB。更新生产服务器上的项目时请一并复制此目录。BuildKit 只读取目标架构的 ZIP，核对固定 SHA-256 后解包。看到 `/tmp/depot.zip: OK` 表示校验通过。[上游发行版](https://github.com/SteamRE/DepotDownloader/releases/tag/DepotDownloader_3.4.0)

使用代理、部署出口与宿主机不一致或地区探测超时时，可直接指定地区，例如 `ASA_REGION=cn bash compose.sh up -d --build`。境外出口可指定 `global`。要在固定的大陆服务器上继续使用原命令 `docker compose up -d --build`，把下面两行加入已有的 `.env`。Compose 在 Dockerfile 运行前就会解析镜像仓库，因此裸命令需要显式的仓库地址。[Compose 变量插值](https://docs.docker.com/reference/compose-file/interpolation/)

```ini
ASA_REGION=cn
ASA_REGISTRY=m.daocloud.io/docker.io
```

### 下载看板

内置下载站的根路径 `/` 会进入 `/cache/`。公网直连需要服务器具有可达地址，并在防火墙或安全组放行所用的 TCP 端口。位于路由器后的服务器也可以通过已有的公网域名反向代理。[本机缓存目录](http://127.0.0.1:18780/cache/)

目录按 Steam Build ID 从新到旧排列，可搜索版本号或完整、部分哈希值。每行显示 `<服务端 EXE 的 SHA-256>.zip`、版本号、已下载大小、总大小、下载速度、下载日期和进度。传输期间显示服务器的下载开始时间，完成后显示文件的下载日期，均按访客本地时间展示。旧记录优先使用已有归档的文件时间，其次使用已发布 ZIP 的文件时间。

看板约每秒自动更新。文件大小和速度使用十进制单位，每 1,000 B 为 1 KB，每 1,000 KB 为 1 MB。下载速度按最近一个采样间隔内实际收到的字节计算，预计剩余时间为剩余字节数除以当前速度。传输停顿时速度降为零，恢复后重新估算。上游未提供总大小时仍显示速度和已下载大小。

校验完成的记录显示「下载成功」、实际下载用时和平均速度。用时从开始接收 ZIP 到传输结束，校验、发布和本地复制单独处理。复用文件时沿用已有的实测用时，缺少历史计时的文件显示「未记录」。失败时保留该次已接收的大小，并自动更新重试倒计时。

### 修改配置、手动同步与迁移

Compose 项目名为 `asa-cache`。`updater` 和 `downloads` 均使用 `restart: always`，Docker 引擎重启后会自动启动。修改运行参数后执行 `bash compose.sh up -d`，更换构建地区或仓库时加上 `--build`。[Docker 重启策略](https://docs.docker.com/engine/containers/start-containers-automatically/)

需要手动同步时，执行 `docker compose run --rm updater sync`。迁移主机时，停止原容器后，一并复制项目、部署用的 `.env` 和 Hook、`runtime/`，以及站点缓存目录或发布卷。`runtime/` 保存 SQLite 构建记录、Steam 工作文件和按构建保存的私有归档。将项目和 `runtime/` 放在网站公开目录之外，只共享 `cache/`。

### 修复发布目录的 Permission denied

更新器在发布目录中创建 `.catalog-*.tmp`，写完后原子替换 `catalog.json`。日志中出现该临时文件的 `Permission denied`，说明更新器在发布时遇到了目录权限问题。`Steam public build=… already recorded` 表示该构建已登记。可在生产项目目录查看发布目录的实际挂载类型、来源和读写标志。

```bash
docker inspect --format '{{range .Mounts}}{{if eq .Destination "/srv/asa-cache-published"}}{{.Type}} {{.Source}} rw={{.RW}}{{end}}{{end}}' "$(docker compose ps -q updater)"
```

**默认 Docker 卷（`volume`）**。保留生产的 `.env`、`runtime/` 和发布卷，同步新版代码及部署文件（包括 `.dockerignore`），然后执行 `bash compose.sh up -d --build updater`。启动时会按更新器的实际 UID/GID 设置卷根目录和已有的 `.asa-cache-staging/` 暂存目录。下载服务使用只读挂载。

**宿主机目录（`bind`）**。由网站管理员分配权限。若上面显示的来源是交给更新器管理的专用缓存目录，可将本项目的 `scripts/prepare_published.py` 复制到生产项目的同一位置，在 Bash 中执行下列命令。此方法也适用于旧镜像和默认卷。脚本只对挂载根目录和已有的暂存目录设置属主及权限。

```bash
read -r uid gid < <(docker compose exec -T updater stat -c '%u %g' /var/lib/asa-cache)
if [ "$uid" = 0 ]; then uid=10001; gid=10001; fi
docker compose exec -T --user 0 updater python3 -I - "$uid" "$gid" < scripts/prepare_published.py
docker compose restart updater
```

若缓存目录需要继续归网站账户所有，可保留属主，在宿主机为更新器的 UID 授予该目录的读、写和遍历权限。在常规 Ubuntu Docker 部署中，可用 `sudo setfacl -m "u:$uid:rwx" -- "$cache_dir"`，其中 `cache_dir` 为上面显示的宿主机路径，`uid` 来自前两条身份查询命令。若该 UID 已是属主，使用 `sudo chmod u+rwx -- "$cache_dir"`。已有的 `.asa-cache-staging/` 也需允许更新器读写和遍历。内置下载服务 UID `65534` 需要缓存根目录的遍历权限。

重启后会立即刷新清单。检查启动后的日志，并请求清单，确认返回 JSON 中包含已登记的构建。自定义端口时替换下方的 `18780`。

```bash
docker compose logs --since=2m updater
curl -fsS 'http://127.0.0.1:18780/cache/catalog.json'
```

### 本机静态下载与发布权限

更新器在目标目录内部的 `.asa-cache-staging/` 暂存下载。该目录权限为 `0700`。ZIP 大小和各条目 CRC 校验通过后，才在同一文件系统上原子创建供下载的 `<exe_sha256>.zip`。构建记录保留在私有 SQLite 中。同一哈希可供多个构建复用。更换缓存目录后，更新器优先用已有私有归档恢复缺失文件，其余按已记录的 EXE 哈希从 CDN 补取。

内置 `downloads` 使用独立的非 root 用户、只读文件系统和只读挂载。公开内容包括 `/cache/` 页面、页面使用的静态资源、`/cache/catalog.json` 和已发布的哈希 ZIP。更新器原子替换目录清单。SQLite、原始错误日志、Steam 工作目录和下载暂存文件都保存在公开路由之外。

以下选项可在项目 `.env` 中调整。带 `_MIB` 后缀的容量配置取正整数，每单位为 1,048,576 B。

| 配置项 | 默认值 | 作用 |
| --- | --- | --- |
| `UPLOAD_HOOK` | 未设置 | 未设置时直接发布，填写容器内脚本路径时归档并投递，显式留空时仅归档 |
| `ASA_SITE_CACHE_DIR` | Docker 卷 `asa-cache-published` | 填宿主机绝对路径可切换为站点目录直写 |
| `ASA_DOWNLOAD_PORT` | `18780` | 公开目录和 ZIP 下载端口 |
| `ASA_DOWNLOAD_BIND` | `0.0.0.0` | 默认监听所有 IPv4 网卡。仅由同机反向代理访问时，可设为 `127.0.0.1` |
| `ASA_MAX_ZIP_MIB` | `256` | 单个 ZIP 允许写入的最大体积 |
| `ASA_MAX_EXPANDED_MIB` | `1024` | 校验 CRC 前允许的 ZIP 条目展开总量 |
| `ASA_MIN_FREE_MIB` | `256` | 写入时在目标文件系统上预留的空间 |

已有 HTTPS 网站时，可在宿主机 Nginx 的虚拟主机中加入以下配置。访客即可使用 `https://你的域名/cache/` 打开页面，同域的文件链接也会经过代理。[内置 Nginx 下载配置](./nginx-downloads.conf)

```nginx
location /cache/ {
    proxy_pass http://127.0.0.1:18780;
}
```

如果反向代理也是 Docker 容器，可把该代理接入已创建的 Docker 网络 `asa-cache-downloads`，将上游设为 `http://downloads:8080`，并保留请求的 `/cache/` 路径。该网络只连接下载服务与接入它的代理。

自有静态网站也可以直接提供该页面。先配置同机直写，让更新器在网站的 `cache/` 中生成 ZIP 和 `catalog.json`。再从项目目录运行下面的命令，把前端安装到同一目录。原生 systemd 部署同样适用。

```bash
sudo install -m 0644 web/index.html web/catalog.css web/catalog.js web/island.jpg /www/wwwroot/example.com/cache/
```

为 `/cache/` 配置 `index.html` 首页，并允许 GET、HEAD 访问上述四个静态文件、`catalog.json` 和 64 位小写十六进制命名的 ZIP。为 `catalog.json` 设置 `Cache-Control: no-store`，关闭目录索引，并拒绝其余缓存路径。

## Ubuntu 原生部署（可选）

使用 systemd 管理服务的 Ubuntu 主机也可以原生部署。需要 Python 3.10 或更高版本。安装脚本支持 amd64 和 arm64，会校验 DepotDownloader 安装包，并创建服务账户 `asa-cache`。

```bash
sudo bash install.sh
```

原生服务默认仅归档，文件位于 `/var/lib/asa-cache/archives/<buildid>/<exe_sha256>.zip`。要启用发布，用 `sudoedit /etc/default/asa-cache` 配置以下任一方式。systemd 每次启动服务时读取该文件。

- **同机直写**　设置 `SITE_CACHE_DIRECTORY=/www/wwwroot/example.com/cache`，确保该目录对 `asa-cache` 可写，并移除 `UPLOAD_HOOK` 配置。
- **脚本投递**　设置 `UPLOAD_HOOK=/usr/local/libexec/asa-upload`，确保 `asa-cache` 可执行该脚本。参数和退出码与 Docker 方案二相同。如需输出状态清单，可将 `PUBLIC_CATALOG_DIRECTORY` 设为服务账户可写的站点缓存目录。

如需恢复旧归档，可在首次启动前将备份的 `runtime/` 解包到空的数据目录，以保留待上传记录。

```bash
sudo tar -C runtime -cf - archives state.sqlite3 | sudo -u asa-cache tar -C /var/lib/asa-cache -xkf -
```

启动定时器并立即同步一次。此后每 5 分钟检查一次。

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now asa-cache.timer
sudo systemctl start asa-cache.service
systemctl list-timers asa-cache.timer
sudo journalctl -u asa-cache.service -n 50 --no-pager
```

## 工作原理与重试

更新器查询 Steam App `2430930` 的 `public` 分支，按对应的 depot `2430931` manifest，以匿名账户下载 `ShooterGame/Binaries/Win64/ArkAscendedServer.exe`。它对 EXE 的原始字节计算 SHA-256，再从 `https://cdn.fonzie.asia/cache/<exe_sha256>.zip` 下载缓存。公开文件名由 64 个小写十六进制字符和 `.zip` 组成。更新器在发布或归档前会检查 ZIP 大小、非空内容及各条目的 CRC。[SteamCMD 实时接口](https://api.steamcmd.net/v1/info/2430930) · [DepotDownloader 文档](https://github.com/SteamRE/DepotDownloader#parameters)

SQLite 数据库位于 `/var/lib/asa-cache/state.sqlite3`。`exe` 表示待取 EXE，`cache` 表示已保存哈希、待取得并校验 ZIP。直写模式在站点文件就绪后写入 `done`。兼容的脚本模式使用 `upload` 表示私有归档已就绪，脚本确认成功后进入 `done`。

每轮先登记新构建，再处理已到重试时间的任务。遇到 CDN 返回 403 或 404、网络错误、损坏的 ZIP 或 Hook 失败时，日志会记录构建号、阶段、错误和下次重试时间。重试间隔依次为 5、10、20、40、60 分钟，之后保持 60 分钟。即使 SteamCMD 查询临时失败，已登记的任务仍会继续处理。单次 `sync` 遇到错误返回退出码 `1`，容器常驻的 `watch` 会按计划继续轮询。

覆盖范围从首次轮询开始。接口仅提供查询当时的公开构建。某个历史 manifest 若被 Steam 限制访问，该构建会保留原始 manifest 和错误记录，后续构建可以继续下载。

## 本地验证

在 Linux 的项目目录运行 `python3 -m unittest discover -s tests -v`。测试使用本地 HTTP 服务和可执行的 DepotDownloader、Hook 测试替身，覆盖并发锁、连续发布、损坏的 ZIP、上传补传和中断恢复。

手动使用单独的数据目录时，可运行 `asa-cache sync --state-dir /path/to/state`。设置 `DEPOT_DOWNLOADER` 可以指定自备 DepotDownloader 的绝对路径。
