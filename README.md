# AliasDock

常驻在 Docker 中的身份浏览器：每个浏览器是一个独立的“分身”，有自己的指纹、数据和登录状态，并绑定代理池中的一个出口。适用于管理多个独立 web 身份。

- **代理池**：所有代理集中管理，可以导入、去重、检测和备注
- **绑定**：把代理绑到浏览器上，可以随时改绑，一个代理也可以给多个浏览器实例共用
- **代理内核**：每个浏览器有一个独立的代理容器，内核按协议自动选择 sing-box 或 Xray
- **独立指纹**：基于 fingerprint-chromium，按种子生成 Canvas、WebGL、音频、字体、UA 等指纹；时区和语言按出口所在地自动设置
- **面板**：一个网页面板管理全部浏览器和代理，包括改名、备注、启停、备份和恢复。每个浏览器通过面板地址下的 `/b/<uuid>/` 访问，面板关闭后，浏览器实例会继续运行
- **共享书签**：在面板里维护一组书签，所有浏览器的书签栏上都会出现这个只读文件夹，修改后几秒内生效，不用重启浏览器
- **浏览器主页**：浏览器的主页和新标签页是一块 Google Keep 风格的记事板，顶部带 TOTP 两步验证码

## 界面概览

以下截图中的代理、出口和账号均为虚构数据。

**浏览器**：每个浏览器一张卡片，显示绑定的代理、出口、时区和指纹；共用代理、时区与出口不一致等问题会直接标出。

![浏览器页（卡片）](docs/screenshots/browsers-cards.webp)

也可以切换为列表，适合浏览器较多时查看：

![浏览器页（列表）](docs/screenshots/browsers-list.webp)

**代理池**：集中管理全部代理，显示协议、内核、可用性、出口 IP、地区和绑定的浏览器。

![代理池](docs/screenshots/proxies.webp)

**远程桌面**：点“打开”即在网页中使用该浏览器。书签栏上是共享书签，主页是这个浏览器自己的记事板。

![远程桌面](docs/screenshots/desktop.webp)

**记事板**：每个浏览器一块，顶部是 TOTP 两步验证码，点击即可复制。

![记事板](docs/screenshots/notes.webp)

## 快速开始

只需要 [`compose.yaml`](compose.yaml) 这一个文件。新建一个目录，把它放进去，然后执行：

```bash
docker compose up -d
```

打开 http://127.0.0.1:3000 ，第一次打开时设置面板密码。然后：

1. 点“＋ 添加代理”，粘贴代理或分享链接后点“检测”。想让每个新代理直接配一个浏览器，就勾选“新建浏览器”。
2. 或者点“＋ 新建浏览器”，从代理池里选一个代理（也可以选直连）。

第一次新建浏览器时会自动下载浏览器镜像（约 1.5 GB，需要几分钟），以及 sing-box 或 Xray 镜像，进度显示在页面顶部。之后新建只需几秒。

需要修改端口、默认时区等配置时，把 [`.env.example`](.env.example) 复制为同目录下的 `.env` 再修改。

### 升级

```bash
docker compose pull && docker compose up -d
```

然后在面板 ⚙ → **更新浏览器镜像**（浏览器镜像有变化时各浏览器重启一次，登录状态保留）。

- 代理池、浏览器配置、记事板和浏览器数据都在 Docker 卷里，升级不会丢失
- manager 重启后会自动对齐，只重建配置有变化的容器
- 升级前可以先在面板 ⚙ → 下载备份，以防万一
- 想固定版本，在 `.env` 里设置 `ALIASDOCK_VERSION=1.0.0` 这样的版本号

### 从源码构建

不使用 GHCR 镜像（例如修改了代码）时，在源码目录执行：

```bash
docker compose -f compose.yaml -f compose.build.yaml up -d --build
```

manager 镜像在本机构建；浏览器镜像在首次需要时由 manager 在本机构建，修改 `docker/browser/` 后在面板 ⚙ → 更新浏览器镜像即可重新构建。

## 架构

```
127.0.0.1:3000 ──► manager（面板 + 登录校验，通过 docker.sock 管理容器；只接入 aliasdock-egress）
                      │ /n/ 记事板、/api/totp/        │ /b/<uuid>/ 远程桌面（含 WebSocket）
                      ▼                                ▼
                    hub（记事板 + TOTP，无特权）     desk-<key> :3000 ──► browser-<key>
                      ▲                              （纯转发）           │（net-<key>：internal 网络，无外网）
                      └──── 各浏览器经 http://hub:8080 ───────────────────┤
                                                       proxy-<key> :1080 ◄┘ 浏览器的全部流量
                                                       （sing-box 或 Xray）
                                                         └─► 绑定的代理 ──► 互联网（或直连 / 拒绝）
```

- `compose.yaml` 只启动 manager
- 其余容器由 manager 生成并维护，放在另一个 compose 项目 `aliasdock-browsers` 中：一个 hub，以及每个浏览器的 proxy、desk、browser 三个容器
- 全部配置都内联在 compose 文件里，数据存放在 Docker 命名卷中，不依赖宿主机的目录结构，所以能跨平台运行
- 每个浏览器有三个标识：
  - `id`：UUID，用于访问地址 `/b/<id>/`
  - `key`：创建时确定、之后不变的内部名，用于容器名和卷名
  - 名字：显示用，随时可改（不超过 40 字，不区分大小写，不能重名）。改名不会重启任何容器
- 代理有自己的 `id` 和名字。名字同样可以随时修改，代理名与浏览器名分开计算重名
- 远程桌面只通过 manager 反向代理，manager 会校验面板登录，所以没有登录的人打不开任何浏览器


## 支持的代理地址格式

可以混合粘贴，每行一个：

```
vless://…  vmess://…  trojan://…  ss://…  hysteria2://…  hy2://…  tuic://…  anytls://…
（整段 base64 订阅内容也可以，会自动解码）
socks5h://用户:密码@主机:端口     socks5://…     http://…     https://…
用户:密码@主机:端口               主机:端口:用户:密码（密码可含 @ :）   主机:端口
```

- 分享链接 `#` 后面的名字会作为代理名。
- socks/http 写法的行尾可以加 `# 备注`。没写协议时，会依次尝试 socks5h、http、https，自动识别。
- 暂不支持：
  - 带插件的 Shadowsocks、VLESS encryption、Hysteria2 端口跳跃。
  - 直接填订阅 URL：请先自己下载订阅内容再粘贴，以免面板主机直连订阅服务器。

**JSON 导出文件**：格式如 `{"proxies": [{"protocol", "host", "port", "username", "password", "name", "status", …}]}`，也接受直接是数组。


**去重规则**：两条代理是否算同一个，看“身份”是否相同。
- 身份的组成：
  - socks/http：主机 + 端口 + 用户名
  - 其他协议：协议 + 主机 + 端口 + UUID 或密码
- 处理方式：
  - 与已有代理完全相同：跳过
  - 身份相同但其他参数不同（例如密码、SNI、Reality 公钥、传输路径）：更新该代理，名字和绑定保留
  - 同一批里重复出现：只保留一条

## 命令行

日常操作用网页面板就够了。批量导入或写脚本时，可以在 `compose.yaml` 所在目录使用命令行：

```sh
docker compose exec manager aliasdock                 # 查看全部命令
docker compose exec manager aliasdock proxies         # 列出代理
docker compose exec -T manager aliasdock import -b < 代理.txt   # 从文件导入，并为每个新代理新建浏览器
docker compose exec manager aliasdock passwd          # 忘记面板密码时重置
```

## 数据在哪里

| Docker 卷 | 内容 |
|---|---|
| `aliasdock-state` | `state.json`（代理池、浏览器、共享书签，含代理密码，权限 600）、面板密码哈希、登录会话（只存令牌哈希）、生成的 compose 文件 |
| `aliasdock-notes` | 记事板（`notes/`）和 TOTP 密钥（`totp/`，权限 600） |
| `aliasdock-data-<key>` | 该浏览器的配置、Cookie、登录状态和标签页 |

- 执行 `docker compose down` 只会停止 manager，不会删除任何卷，浏览器也照常运行
- 要停止全部浏览器，执行 `docker compose -p aliasdock-browsers stop`
- 完全卸载的步骤：
  1. 执行 `docker compose -p aliasdock-browsers down` 和 `docker compose down`
  2. 删除上面列出的卷，以及 `aliasdock-egress` 网络

## 第三方组件

AliasDock 本身的代码以 MIT 许可证发布。发布的镜像中包含以下第三方组件，它们各自沿用原有的许可证：

| 组件 | 用途 | 许可证 |
|---|---|---|
| [fingerprint-chromium](https://github.com/adryfish/fingerprint-chromium)（基于 ungoogled-chromium） | 浏览器内核 | BSD-3-Clause |
| [linuxserver/docker-chromium](https://github.com/linuxserver/docker-chromium)（含 Selkies 网页桌面） | 浏览器镜像的基础 | GPL-3.0（Selkies 为 MPL-2.0） |
| [sing-box](https://github.com/SagerNet/sing-box) | 代理内核、检测 | GPL-3.0-or-later |
| [Xray-core](https://github.com/XTLS/Xray-core) | 代理内核、检测 | MPL-2.0 |
| [Python](https://www.python.org/)、[Alpine Linux](https://alpinelinux.org/)、Docker CLI | manager 运行环境 | 各自的许可证 |

这些组件都以独立程序或基础镜像的形式使用，源码可在上表的项目地址获取。本项目与上述项目没有隶属关系。
