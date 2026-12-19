# 常见问题（FAQ）

## 会不会封号？

有可能。默认数据源走社区库 `mijiaAPI` 访问米家云的非公开接口，不属于官方开放平台，可能违反服务条款。
**建议用小号**；不要把检测频率调到 1 分钟（米家有频控）。本项目的定位是"自己家里够用"，不是商用服务。

## token 多久过期？要一直扫码吗？

约一个月。程序每天 04:00 检查一次，剩余 ≤7 天时尝试免扫码续期；续期失败会推送"登录即将失效"。
彻底过期后到「扫码登录」页重新扫码即可。token 存在 `auth/mijia.json`，已包含在备份里。

## Bark 收不到通知 / 返回 400

1. 「通知设置」→「发送测试通知」，页面会原样显示 Bark 的 HTTP 状态码与响应体；
2. 400 多半是 key 填错，或把地址一起填进了 key 输入框（只填设备 key）；
3. 401/404 检查自建 server 地址；
4. 都正常但没收到：看「事件历史」的"送达"列，未送达的会在 30 分钟内每轮重试一次。

## 页面打不开 / 端口不对

`docker ps` 看容器是否在跑；容器内始终监听 80，宿主机端口看 `docker-compose.yml` 的 `ports` 左侧（默认 8080）。
绑不上 80 时应用会回退 8080 并在日志里写明原因。

## 改了 config.yaml 为什么没生效？

优先级是：**Web 保存的设置 > 环境变量/.env > config.yaml**。
改完执行 `docker compose restart mi-notifier`；改的是 `.env` 则要 `docker compose up -d`（restart 不重读 env）。
启动日志会打印实际读取的文件与修改时间，先确认改的是不是同一个文件。

## 设备分组为什么是空的？

分组取自米家的房间：设备列表接口本身不返回房间，程序会调用 `/v2/homeroom/gethome_merged`（`get_homes_list`）取 `roomlist[].dids`。
如果页面提示"没有返回房间信息"，说明接口返回的 `roomlist` 里没有你设备的 did；此时分组退回档案里手动设置的值。
房间信息缓存 6 小时，在米家改完房间后重启容器可立即刷新。

## 两台设备被合并成一个档案

档案按规范化设备名匹配，同名设备（例如两个家庭各有一台"客厅灯"）会落到同一个档案。
目前没有家庭前缀，建议改名区分，或在「设备配置」里给其中一台设别名。

## 报告 / 历史能保留多久？

`report.retention_days` 控制，默认 90 天。手动检测是纯预览：不写历史、不覆盖报告文件。

## 数据怎么备份？换机器怎么迁移？

```bash
sh dist/backup-on-nas.sh            # DB + token + .env + config.yaml，带完整性校验
sh dist/backup-on-nas.sh restore <stamp>
```

备份在同一块盘上，只防误删/库损坏；请再用 Hybrid Backup Sync 之类的工具同步到别处。
换机器：把数据目录整体拷过去，`docker compose up -d` 即可。

## 能不能接 Home Assistant？

代码里有两个 HA 通道：数据源（替代米家云）和通知渠道（Bark 的备用通道）。
但**它们没有在真实 HA 环境实测过**，只按官方 REST 文档实现，字段与行为可能有偏差。
切换前先用「数据源 → 测试连接」确认；出问题请以米家云为准。

## CI 一直卡在 "Set up job" / 没有可用 runner

Gitea Actions 需要一台 runner。卡在 `Set up job` 说明任务容器起不来：

- runner 主机拉不到 `docker.gitea.com/runner-images:ubuntu-latest`（国内常见）——先在那台机器上 `docker pull` 一次；
- runner 是 ARM Mac 而镜像是 amd64，模拟运行极慢，建议换成 Linux x86_64 的 runner；
- runner 的名字（如 `mac-arm-runner`）和标签（`ubuntu-latest`）是**注册时**指定的，不是仓库里的配置。
  改名/删除在 Gitea「设置 → Actions → Runner」。

镜像打包任务还需要 runner 能访问 Docker（挂载 `/var/run/docker.sock`）。
做不到时，在 NAS 上手动构建即可：

```bash
IMAGE_REPO=ghcr.io/<owner>/mi-notifier TAG=v1.0.0 sh dist/publish-image.sh
```

不需要 CI 时，仓库 Settings → Actions 关掉即可，提交不受影响。

## 为什么没有 HTTPS？能放公网吗？

不能。项目没有 TLS、没有 WAF，也没有防重放之外的额外加固。放公网意味着米家 token 和 Bark key 随时可能被拿走。
远程访问请用 VPN，或在前面加一层带鉴权与 HTTPS 的反向代理。

## 支持哪些设备？

米家云通道按账号拉取全部设备（含共享设备、网关子设备、蓝牙子设备）。
蓝牙子设备本身没有 IP，设备列表里不会显示 IP；网关掉线时子设备会合并进网关的告警，不逐台刷屏。
