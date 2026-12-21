# mi-notifier

定时检测米家账号下所有设备的在线状态（与米家 App 显示一致），生成报告，并在设备离线时通过 Bark 推送。以 Docker 容器方式运行，支持**双数据源一键切换**和**带密码登录的 Web 管理后台**：

- `mijia_cloud`：社区米家云 API（mijiaAPI），扫码登录，覆盖 Wi-Fi 设备、网关子设备、第三方接入设备。开箱即用。
- `home_assistant`：Home Assistant REST API。需要自备 HA 并接入米家集成；**该通道未在真实 HA 上实测**（见下方免责声明）。

Web 后台提供：设备配置（忽略/别名/阈值/静音，分组取自云端房间）、数据源切换、扫码登录（二维码+状态+token 有效期+一键刷新）、Bark 与检测参数配置、全局报告与历史趋势、手动触发检测。访问地址 `http://<NAS IP>:8080/`（端口以 `docker-compose.yml` 里 `ports` 的左侧为准，容器内始终监听 80）。

## ⚠️ 免责声明（请先读完）

**这不是官方工具。** 本项目与小米、米家、Home Assistant 均无关联，也未获其授权或背书。

- **账号风险**：默认数据源通过社区库 `mijiaAPI` 访问米家云的非公开接口，绕过了官方开放平台的限制。这可能违反《小米用户服务协议》，存在账号被限流、限制登录或封禁的风险。**建议使用一个独立的米家小号**，不要用主账号。
- **凭证风险**：运行后会在数据卷里保存米家账号 token（`auth/mijia.json`）、Bark key、HA 令牌。这些凭证泄露等于设备可被他人控制。**不要把 Web 端口直接暴露到公网**（本项目没有 HTTPS，也没有 WAF）；需要远程访问请走 VPN 或带鉴权的反向代理。
- **功能未验证**：`home_assistant` 数据源与 HA 通知通道**只在本地按官方 REST 文档实现，没有在真实 HA 环境实测过**，字段与行为可能有偏差。切换前务必用「数据源 → 测试连接」确认。
- **无担保**：软件按"现状"提供，不承诺可用性、准确性或持续维护。漏报、误报、数据丢失、账号受限等后果由使用者自行承担。
- **许可范围**：[MIT 许可证](LICENSE) 只授予代码的使用许可，不代表对第三方接口、账号或服务条款的任何授权。请勿用于商业转售。

## 为什么这样设计

米家官方 IoT 开放平台只允许控制"开发者自己接入的设备"，读不到你账号下已有的第三方设备；小米官方 HA 集成的许可证禁止用于独立软件产品。因此本项目采用社区云 API 作为默认数据源，同时保留 HA 通道作为更稳定的备选，两者对上层检测逻辑完全透明。

已知固有局限（无法通过技术手段消除，只能减轻）：

1. 云端状态有缓存延迟，设备断电后米家 App 可能过一阵才显示离线；
2. 社区接口非官方，可能随小米接口调整而失效（失效时会推送 `provider_error`，不会静默）；
3. 米家云登录 token 约一个月需重新扫码一次（有效期到时推送告警提醒）。
4. Home Assistant 数据源与 HA 通知通道按官方 REST 文档实现，**尚未在真实 HA 上验证**；切换前先用「数据源 → 测试连接」确认。

为抑制误报与噪音，实现了：连续 N 次离线才告警、恢复通知、**离线比例超阈值判定为云端故障并抑制逐台告警**、低频心跳证明服务存活。

## 快速开始

### 安装方式

**A. 用预构建镜像（推荐）**

```bash
# 把 docker-compose.yml 里的 image 改成发布地址：
#   image: ghcr.io/guanchen-super/mi-notifier:latest
docker compose up -d
```

**B. 本地构建**

```bash
docker build -t mi-notifier:latest .
docker compose up -d
```

自己发布镜像：`IMAGE_REPO=ghcr.io/guanchen-super/mi-notifier TAG=v1.0.0 sh dist/publish-image.sh`。
打 `v*` tag 时 `.gitea/workflows/release.yml` 会先跑测试，通过后再构建并推送镜像（只需配置 secret `REGISTRY_TOKEN`：GitHub PAT，需 `write:packages` 权限）。普通分支提交走 `ci.yml`，两者共用 `dist/ci-pipeline.sh`，改流程只改这一处。

遇到问题先跑 `python -m src.main --doctor`，或看 [docs/faq.md](docs/faq.md)。

```bash
# 1. 准备配置（docker-compose.yml 里的卷与 env_file 用的是 NAS 绝对路径，
#    换机器部署时改成自己的目录）
cp .env.example .env
#    编辑 .env：填 BARK_KEY；HA 相关项等你的 HA 部署好后再填

# 2. 启动服务（Web 后台同时启动）
docker compose up -d

# 3. 打开后台并设置登录密码
#    浏览器访问 http://<NAS IP>:8080/ （端口见 compose 的 ports 映射）
#    首次访问会要求设置用户名、密码（至少 8 位）和「初始化令牌」
#    初始化令牌：在 .env 里设 WEB_SETUP_TOKEN=你自定义的一串字符，
#    或执行 docker compose logs mi-notifier 查看启动日志中的 WEB_SETUP_TOKEN
#    （该令牌只用于防止局域网内他人抢先设置密码）

# 4. 在后台「扫码登录」页生成二维码，用米家 App 扫描
#    （token 持久化在挂载卷的 auth/mijia.json，扫码后检测自动开始）

# 5. 校验配置 / 试跑（可选）
docker compose run --rm mi-notifier python -m src.main --check

# 6. 查看日志
docker compose logs -f mi-notifier
```



## 切换数据源到 Home Assistant

前提：NAS 上已部署 HA，并安装 Xiaomi Home（官方）或 Xiaomi Miot Auto 集成，设备已接入。

**方式一（推荐）：在 Web 后台「数据源」页切换。** 填入 HA 地址和长期访问令牌，点切换即可，**下一次检测生效，无需重启容器，配置自动沿用**（见下节）。

地址必须以 `http://` 或 `https://` 开头，填错会直接提示而不落库。输入框留空表示保持原值；要删除已保存的地址和令牌，勾选「清空已保存的地址与令牌」。

方式二：改 `.env` 后 `docker compose up -d` 重启：

```bash
PROVIDER=home_assistant
HA_URL=http://你的HA地址:8123
HA_TOKEN=你的长期访问令牌
```

HA 侧可选精细化配置（写进挂载的 config.yaml，或通过环境变量）：

- `include_domains`：只检测指定实体域，如 `switch,sensor,light`；
- `include_entity_regex`：只检测实体 ID 匹配该正则的设备；
- `aggregation`：`all_unavailable`（全部实体不可用才算离线，默认，更保守）或 `any_unavailable`。

关于 `aggregation`：HA 的 `/api/states` **不返回** `device_id`（它属于实体注册表，不在 state 对象里），所以"一个设备的多个实体"无法在拉取阶段可靠合并。本项目的做法是：拉取时按实体产出，判定时按**设备档案**把同一台设备的全部实体聚合成一次判定——

- `all_unavailable`：只有该设备名下**所有**实体都 `unavailable` 才计入连续离线；
- `any_unavailable`：任一实体 `unavailable` 即计入连续离线，通知里会写明"其中 N/M 个来源不可用"。

这样一个物理设备只会产生一条告警，不会因为某个传感器抖动而误报整机离线。

## 设备配置与跨数据源沿用

在 Web 后台「设备配置」页可以为每台设备设置：**忽略**（不参与检测）、**别名**、**单设备离线阈值**、**静音告警**、**临时静音**（1 小时 / 4 小时 / 1 天，到期自动恢复）。这些配置存在「设备档案」里，**按规范化后的设备名匹配，与数据源的 ID 无关**。因此切换数据源（米家云 ↔ HA）后，只要设备名一致，配置自动沿用，**不需要重新配置**。

**分组取自米家的房间**：设备列表接口本身不返回房间，程序会额外调用 `/v2/homeroom/gethome_merged`（库的 `get_homes_list`），用返回的 `roomlist[].dids` 建立 did → 房间名映射，6 小时缓存一次。房间在米家 App「房间管理」里改，页面不提供编辑；接口拿不到房间时，分组退回档案里手动设置的值。

页面分「设备列表 / 已有档案」两个页签：点「配置」在弹窗里修改，不用滚到页面底部；勾选多台设备可**批量**设置阈值、忽略、静音与临时静音——只改你填写的项，留空或「不修改」的字段保持原值，提交前会显示"N 台设备 → M 个档案"（多台设备可能共用同一档案）。待关联设备没有档案，勾选框不可用，需先关联。

「通知设置 → 界面显示」可开启**显示局域网 IP**（默认关闭）：仅在设备列表展示，设备没有 IP 时留空；不写入报告、通知与历史记录。型号列悬停可看固件版本与信号强度（数据源返回时才显示）。

临时静音用于换路由、断电测试这类"我知道它会离线，先别吵"的场景：到期后自动恢复告警，不用记得回来改配置；保存档案时该选项留空表示保持原值，不会误清。

匹配优先级：手动关联 > 规范化名称 > 去属性后缀（如"客厅主灯 亮度"→"客厅主灯"）> 唯一包含匹配。名称完全一致却对不上（例如你在 HA 里改了名）的设备会标为「待关联」，在页面上手动选一次档案即可，之后永久生效。

同一台设备在切换数据源前后的离线计数会延续，不会重复推送告警。

设备较多时不必逐台点「配置」：设备页顶部有「一键关联待关联」，会按设备名给所有待关联设备建档案并关联；已存在的同名档案直接复用（"客厅灯 亮度" 归到 "客厅灯"），避免把一台设备的离线计数拆成两份。

## 手动检测与自动检测的区别

Web「报告」页的「立即检测」和 CLI 的 `--once` / `--check` 都是**预览（dry run）**：只按当前状态演示判定结果并生成报告，**不推进连续离线计数、不置已通知标记、不写历史**。因此手动检测多少次都不会影响定时检测的告警节奏，也不会把本该推送的告警"吞掉"。只有调度器触发的周期检测才会推进状态机并推送 Bark。

Web 端另有 30 秒服务端节流：前端只禁用按钮，挡不住脚本或多标签页连点，而米家云有频控，连点可能触发限流甚至影响 token。

## 告警可靠性

四处容易「该响却没响」的地方做了兜底：

- **抖动冷却期**：设备恢复后 `RECOVERY_COOLDOWN_MINUTES`（默认 30 分钟）内再次离线不重复推送，避免 Wi-Fi 不稳导致"离线→恢复→离线"刷屏。冷却期内计数照常累计，若一直离线，冷却结束后仍会正常告警。
- **推送失败重试**：Bark 5xx 或手机断网导致推送失败时，事件以"未送达"入库；下一轮检测开始前会补发（限最近 30 分钟、最多 20 条），成功后标记已送达，不会重复推。
- **登录凭证自动续期**：每天 04:00 检查米家 token，剩余 7 天内尝试免扫码续期；续期失败或凭证已过期时推送明确提示"去后台扫码登录"，而不是含糊的"接口不可用"。同一问题每天只提醒一次。token 缺失或过期时也不会再去请求必然失败的云端接口。
- **同轮离线汇总**：同一轮有 3 台及以上设备同时达到阈值时，合并成一条"N 台设备离线"摘要推送（逐台事件仍照常入库，历史粒度不丢）。Bark 连发会被限流，逐台推既刷屏又容易丢消息。

离线通知正文会带"最后在线于 MM-DD HH:MM"，直接区分"刚断网"和"早就没上线"。

**两条推送通道**：Bark 为主、Home Assistant 通知为备（复用「数据源」里的 HA 地址与长期令牌），两条都发、任一成功即视为送达。另可配置外部存活监控（`notify.deadman.url`）：每轮检测后 GET 一次该地址，检测失败时 GET `<地址>/fail`——整台 NAS 失联时，只有"收不到 ping"能发现，Bark 和 HA 通知都做不到。

## 服务自身是否还在干活

容器健康检查探的是 `/healthz`，不只看端口：

- 端口活着但**最近一次检测超过两个周期**（默认 10 分钟）没更新时返回 503，`docker ps` 直接显示 `unhealthy`——调度线程卡死不必等 24 小时一次的心跳推送才发现；
- 概览页也会用同一份数据，超过阈值时顶部标红提示；
- 心跳发送失败（Bark 未启用或推送失败）会写 WARNING 日志，不再只是"事件入库但没送达"。



## 减少误报：网关与子设备

网关一掉线，它下面的子设备（温湿度计、门窗传感器、蓝牙开关…）在云端必然全部显示离线。逐台判定就会一次连推 N 条通知，Bark 还可能因为连发被限流。

现在改为：**父设备（网关）离线时，其下子设备不再单独告警**，合并进网关那一条通知，正文里注明"其下 N 台子设备一并离线"。子设备的离线计数在网关恢复后重新累计，所以网关正常但某台子设备真的坏了，仍然会正常告警。报告里会给这些设备标注"（网关离线）"，避免看起来像漏检。

云端故障抑制（`CLOUD_FAILURE_RATIO`）只兜得住整网大面积掉线；挂 1 个网关 + 20 台 Wi-Fi 设备时，网关挂掉只有 4/24 = 17%，达不到 80% 阈值，仍然会逐台刷屏——这个规则就是补这个缺口。可用 `SUPPRESS_GATEWAY_CHILDREN=false` 关掉。

两条安全边界：父设备不在本次结果里（被忽略/已删除）时不做推断，宁可多推一条也不漏报；父链成环（A.parent=B 且 B.parent=A，多见于外部返回的脏数据）时**成环的设备一律不参与抑制**，各报各的——否则两者互相抑制会让整组一台都不告警，静默漏报比多推一条严重得多，日志里会有 `父链成环` 警告。

## 后台能看到什么

- **概览**：当前数据源与登录剩余天数、最近检测、**在线率趋势折线**（24 小时 / 3 天 / 7 天，内联 SVG，不依赖任何外部图表库）、最近事件、**耗材与电池余量**；最近一次检测超过两个周期没更新时，页面顶部标红提示调度器可能已停止。
- **数据源**：切换前可以点「测试连接」，用当前表单里的地址/令牌试连一次（不落库、不切换）；HA 填错令牌不必等下一轮检测才发现。
- **报告**：结构化展示最近一次检测——设备总数 / 在线 / 离线 / 未知四张指标卡、离线设备表（含分组、型号、可悬停查看的 DID、归属网关与「网关离线」标记）、本次事件、最近 12 次检测；Markdown 原文收在页面底部折叠区，与落盘文件一致，可直接复制。
- **事件历史**：按类型、关键字、时间范围（24 小时 / 7 / 30 / 90 天）筛选并分页，每条事件标注"已送达 / 未送达"。推送失败重试、抖动冷却这些机制都依赖这张表，出问题时在这里能直接看出来。
- **耗材与电池**：每天 09:00 拉取一次米家耗材信息（滤芯、门锁电池、扫地机耗材…），剩余低于阈值或米家已标记"不足/耗尽"时推送一条聚合通知。同一批耗材同一天只提醒一次，重启不会重复推。该接口按家庭遍历且有频控，因此不能跟 5 分钟一轮的检测同频。



## 安全说明

- Web 后台：密码登录（Werkzeug 哈希）、登录失败限速（5 次/5 分钟/IP）、全站 CSRF Token 校验、会话 Cookie `HttpOnly + SameSite=Lax`。
- Bark Key、HA Token 等敏感配置**不在页面上回显**，输入框留空表示保持原值。
- 设备名等云端数据在页面渲染时一律经 JSON 转义（`tojson`），不直接拼接进 HTML/JS；二维码图片地址来自米家云 API，服务端做 `data:image/`/`https?` 白名单校验，前端用 DOM 属性赋值（非 `innerHTML`）。
- 登录成功会轮换会话与 CSRF Token，避免会话固定；退出也是带 CSRF 的 POST。**“免扫码刷新 token”先校验有效期确实延长且关键字段未丢失，才写回认证文件**——米家库静默失败时不会把还能用的 token 抹掉。
- 后台「账号」页可修改登录密码，修改后强制重新登录。**没有找回密码入口**（不接邮件/短信），确实忘记时只能清空账号表再重新初始化，页面里给了现成命令。
- 会话过期时接口返回 `401 JSON`，前端自动跳登录页并提示"登录已过期"。此前接口一律 `302` 到登录页，fetch 拿到 HTML 后解析失败，页面只会显示"请求失败"，看起来像服务挂了。
- 认证文件以 `0600` 原子写入，防止同机其他用户读取米家 token；报告文件同样先写临时文件再原子替换。
- 所有响应统一带 `Content-Security-Policy`、`X-Frame-Options: DENY`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`Cache-Control: no-store`。页面使用内联脚本，因此 CSP 中的 `script-src` 含 `'unsafe-inline'`。
- 反向代理部署时请设置 `WEB_TRUST_PROXY=1`：否则 `request.remote_addr` 全是代理 IP，一个人连错 5 次密码就会把所有人一起锁在门外。直接暴露端口时**不要**开启，开启后客户端可伪造 `X-Forwarded-For` 绕过限速。
- 「立即检测」为纯预览：不写 DB 历史、不覆盖磁盘报告文件。
- 容器以非 root 用户（UID 1000）运行。因此绑定 80 依赖 `docker-compose.yml` 里的 `sysctls: net.ipv4.ip_unprivileged_port_start=0`（只影响本容器网络命名空间）；万一该设置不生效，应用会自动回退 8080 并在日志里说明。宿主机 `./data` 目录需可被其写入：`mkdir -p data && sudo chown -R 1000:1000 data`。
- 镜像内置 `HEALTHCHECK`（每 60s 探测 `/healthz`）：除端口外还要求最近一次检测没有超过两个周期，`docker ps` 能直接看出"Web 活着但调度器已停"。该端点不要求登录（容器内环回访问），只返回时间戳与计数，不含任何配置。



## 配置项说明

完整配置见 `config/config.example.yaml`。**生效优先级：Web 后台保存的设置 > 环境变量 > YAML**。页面改完后下一次检测周期自动生效，无需重启容器。关键项：


| 环境变量                                                       | 说明                                                          | 默认                 |
| ---------------------------------------------------------- | ----------------------------------------------------------- | ------------------ |
| `PROVIDER`                                                 | `mijia_cloud` / `home_assistant`                            | `mijia_cloud`      |
| `CHECK_CRON`                                               | 检测周期（cron）                                                  | `*/5 * * * *`      |
| `CHECK_INTERVAL_MINUTES`                                   | 固定检测间隔（分钟），>0 时优先于 `CHECK_CRON`                             | `0`                |
| `OFFLINE_THRESHOLD`                                        | 连续几次离线才告警                                                   | `2`                |
| `RECOVERY_COOLDOWN_MINUTES`                                | 恢复后多少分钟内再次离线不重复告警（0 关闭）                                     | `30`               |
| `SUPPRESS_GATEWAY_CHILDREN`                                | 网关离线时合并其下子设备的告警                                             | `true`             |
| `CLOUD_FAILURE_RATIO`                                      | 离线占比超过此值判为云端异常                                              | `0.8`              |
| `CLOUD_FAILURE_MIN_DEVICES`                                | 启用云端故障抑制的最少设备数                                              | `3`                |
| `HEARTBEAT_ENABLED` / `HEARTBEAT_HOURS`                    | 心跳开关与间隔（小时）                                                 | `true` / `24`      |
| `HA_AGGREGATION`                                           | 同设备多实体的折叠方式（见上文）                                            | `all_unavailable`  |
| `WEB_TRUST_PROXY`                                          | 反代后设为 `1`，否则登录限速按代理 IP 计算                                   | 不设（关闭）             |
| `BARK_ENABLED` / `BARK_SERVER` / `BARK_KEY` / `BARK_GROUP` | Bark 推送                                                     | -                  |
| `CONSUMABLE_ENABLED` / `CONSUMABLE_THRESHOLD`              | 耗材预警开关与剩余百分比阈值（仅米家云数据源）                                     | `true` / `20`      |
| `DB_PATH` / `REPORT_DIR` / `RETENTION_DAYS`                | 历史与报告存储；过期报告文件也会按此天数清理                                      | `/data/...` / `90` |
| `WEB_SETUP_TOKEN`                                          | 首次设置密码所需的初始化令牌；不设则自动生成并打印到启动日志                              | -                  |
| `WEB_PORT`                                                 | 容器内监听端口。qnet 静态 IP 模式直接对外，默认 `80`；bridge 模式改 `ports` 映射左侧即可 | `80`               |


自建 Bark Server 时把 `BARK_SERVER` 改为自建地址（末尾不要斜杠）即可。

### Bark 配置要点

- key 只填**设备 key**（Bark App 首页那串，形如 `SDGHREAfefh89753qofhndfklvb`），不要带地址、斜杠或空格；
- 占位文案（如 `在这里填Bark的key`）在保存时就会被拒绝。之前这种值能直接存进配置，直到推送时收到 400 才发现；
- 「通知设置」页的「发送测试通知」会把 Bark 的 HTTP 状态码和响应体原样显示出来，排障不用再去翻容器日志；
- 勾选「启用」但从未填过 key 也会被拦下——否则页面显示"已保存"，实际一条通知都发不出去。



### 时间与时区

容器内已安装 `tzdata` 并把 `/etc/localtime` 指向 `$TZ`（默认 `Asia/Shanghai`）。仅设置 `TZ` 环境变量是不够的：`python:3.12-slim-bookworm` 基础镜像不含时区数据，`datetime.now()` 会退回 UTC，报告、事件、心跳时间全部早 8 小时。

## 运维命令（容器内）

```bash
python -m src.main --validate        # 只校验配置
python -m src.main --check           # 试跑一次，打印报告与脱敏配置，不推送
python -m src.main --dump-devices    # 打印数据源返回的原始设备字段（token/uid/mac 已脱敏）
python -m src.main --doctor          # 自检：配置/权限/数据库/端口/凭证
python -m src.main --doctor --online # 额外真实拉取一次（会请求米家云）
python -m src.main --once            # 执行一次，打印报告，不推送
python -m src.main --login           # 米家云扫码登录（终端打印二维码，不依赖 Web）
python -m src.main --no-web          # 只跑检测调度器，不启动 Web
python -m src.main --web-port 9090   # 自定义 Web 端口
```

## 备份与恢复

```bash
sh dist/backup-on-nas.sh              # 备份 DB + 米家 token + .env + config.yaml，并做 integrity_check
sh dist/backup-on-nas.sh list         # 看现有备份
sh dist/backup-on-nas.sh restore <stamp>   # 恢复（会停容器）
```

备份落在数据卷的 `backups/` 下，默认保留最近 7 份。**同一块盘只防误删和库损坏**，
请用 Hybrid Backup Sync 把该目录同步到另一块盘或异地。

**改配置**：编辑宿主机上的 `/share/Container/mi-notifier/config/config.yaml`（检测周期用
`detection.interval_minutes`，或 `cron`），然后 `docker compose restart mi-notifier`。
宿主机没有这个文件时，容器启动会自动从内置默认配置生成一份，不会启动失败。
Web 页面保存过的项优先于 config.yaml；优先级、校验命令与故障排查见 [docs/runbook.md](docs/runbook.md)。



## 目录结构

```
src/
  main.py                 主入口：调度器 + Web 后台
  app_context.py          调度器与 Web 共享的运行时
  config.py               YAML + 环境变量覆盖
  runtime_config.py       Web 设置热生效（settings 表）
  models.py               统一数据模型
  profiles.py             设备档案与跨数据源名称匹配
  login_service.py        扫码异步服务与 token 状态
  mijia_compat.py         mijiaAPI 适配层：私有方法与版本提示收在一处
  healthcheck.py          容器健康检查：探 /healthz，含"多久没检测"判定
  providers/
    base.py               数据源接口
    mijia_cloud.py        B：社区米家云 API
    home_assistant.py     C：HA REST API
  detector.py             判定逻辑（阈值/抑制/恢复/心跳/静音）
  storage.py              SQLite 状态机与历史
  reporter.py             Markdown 报告
  notifiers/
    base.py               通知渠道接口（后续扩展其它渠道的入口）
    bark.py               Bark 推送（主通道）
    home_assistant.py     HA 通知（备用通道，复用数据源的地址与令牌）
  web/
    app.py                Web 路由与鉴权
    templates/            页面模板
config/config.example.yaml
data/                     运行时数据（token、报告、DB），已挂载持久化
docs/runbook.md           运维手册：备份恢复 / 换 token / 回滚 / 故障速查
docs/faq.md               常见问题：封号风险 / token / Bark / 端口 / 分组 / HA
docs/showcase.md          发布用物料清单（截图与文案模板）
dist/backup-on-nas.sh     备份与恢复脚本
tests/selftest.py         核心检测逻辑自检
tests/test_web.py         档案匹配 / 跨源沿用 / Web 鉴权自检
tests/test_fixes.py       历轮审计问题的回归用例
tests/test_features.py    改密码 / Bark 测试推送 / 批量关联 / 接口 401
tests/test_reliability.py 抖动冷却 / 推送重试 / token 续期与过期提示
tests/test_insight.py     网关合并告警 / 事件历史 / 在线率趋势 / 耗材预警
tests/conftest.py         pytest 入口：让 src 可导入，排除脚本式自检
tests/test_selfchecks.py  以子进程逐个执行上面六个自检脚本
tests/test_new_features.py 本轮加固的行为回归（判定口径 / 节流 / 健康检查 / 静音等）
tests/test_profile_ui.py  设备页页签 / 配置弹窗 / 批量配置接口
tests/test_channels.py    HA 通知渠道与 dead-man 存活信号
tests/test_mijia_compat.py mijiaAPI 升级回归（库未安装时跳过）
```



## 开发与测试

```bash
python -m pytest -q     # 全部回归：新用例 + 历史自检脚本（子进程逐个执行）
ruff check src          # 静态检查（语法 / 未定义名 / 未使用导入）
```

`tests/` 下六个 `selftest/test_*.py` 是历史遗留的"导入即执行"脚本（`print OK` + assert）。
`tests/conftest.py` 把它们排除在 pytest 收集之外，改由 `tests/test_selfchecks.py` 以子进程
逐个执行——输出完整、环境干净，不会互相污染模块级状态。本轮加固的行为回归在
`tests/test_new_features.py`（网关抑制口径、HA 档案折叠、时间基准、档案清零、节流、
`/healthz`、临时静音、最后在线时间、离线汇总）。

CI 见 `.gitea/workflows/`：分支提交走 `ci.yml`，打 `v*` 标签走 `release.yml`，两者共用 `dist/ci-pipeline.sh`（Python 3 上跑 `ruff check src` 与 `python3 -m pytest -q`，标签额外构建并推送镜像）。工作流需要 Gitea 启用 Actions 并注册 runner，否则只会停在排队状态，不影响服务运行。

## 扩展其它推送渠道

在 `src/notifiers/` 新增实现 `Notifier` 基类的文件，并在 `src/notifiers/__init__.py` 的 `build_notifiers` 中注册即可，检测逻辑无需改动。