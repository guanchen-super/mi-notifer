# 运维手册

面向"只有你一个人维护"的场景。出问题时按顺序查，别从代码开始。

## 1. 先看这两个地方

```bash
docker ps                                            # STATUS 是否 healthy
curl -s http://127.0.0.1:8080/healthz                # ok / age_seconds
docker compose logs -f --tail 100 mi-notifier        # 最近日志
```

`/healthz` 返回 `ok:false`，或 `age_seconds` 超过阈值（默认两个检测周期、至少 10 分钟）=
**调度器已经没在干活了**。只探端口的老办法区分不了"Web 活着、检测停了"。

## 2. 备份与恢复

数据全在挂载卷（默认 `./data`），配置在 `./config` 与 `./.env`。

```bash
# 冷备：停容器整目录打包
docker compose stop mi-notifier
tar czf mi-notifier-$(date +%Y%m%d).tar.gz data config .env
docker compose start mi-notifier

# 热备：不停容器，用 SQLite backup API 生成一致性快照
docker compose exec mi-notifier python -c "
import sqlite3
src = sqlite3.connect('/data/mi-notifier.db')
dst = sqlite3.connect('/data/backups/snapshot.db')
with dst: src.backup(dst)
src.close(); dst.close()
"
```

- 热备后建议跑一次 `PRAGMA integrity_check` 确认快照可用；坏快照不如没有。
- **备份和数据在同一块盘**：只防误删和库损坏，请再同步到另一块盘或异地。
- 恢复时先停容器，覆盖 `data/`（DB、`auth/mijia.json`、报告）、`config/config.yaml`、`.env`，
  并清理 DB 旁的 `-wal/-shm` 文件。先停掉正在进行的扫码。

**演练**：每月拿一份旧备份恢复到一个临时目录，确认能打开（`sqlite3 xxx.db "pragma integrity_check"`）。

## 3. 修改配置（config.yaml）

配置文件在宿主机 `./config/config.yaml`，整个 `config/` 目录挂进容器：

```bash
vi ./config/config.yaml
docker compose restart mi-notifier      # 进程启动时才读配置，restart 即可
```

改完先校验，别等容器起不来才发现：

```bash
docker compose run --rm --entrypoint python mi-notifier -m src.main --validate
```

**怎么确认改动生效**：启动日志会打印实际读取的文件与它的修改时间：

```bash
docker compose logs --tail 20 mi-notifier | grep 使用配置文件
# 使用配置文件：/app/config/config.yaml（修改于 2026-12-19 13:05:02）
```

时间对得上说明读到了；还是旧时间，说明改的不是这个文件（或没重启）。

**容器会替你生成配置文件**：宿主机 `config/` 下没有 `config.yaml` 时，容器启动入口
会从镜像内置默认配置复制一份过去，日志里能看到：

```
[entrypoint] 已从内置默认配置生成 /app/config/config.yaml（在宿主机 config/ 目录下可见，可直接编辑）
```

所以不会再有"宿主机缺文件 → Docker 建成目录 → 启动失败"的坑。
若目录不可写（属主不是 UID 1000、只读挂载），入口会退回内置配置运行并打印警告——
此时你改宿主机文件不会生效，先修正权限：`chown -R 1000:1000 <数据目录>/config`。

**配置写错了会怎样**：

- YAML 语法错误 → 启动失败，日志给出行列（如"第 7 行第 3 列"）；
- 结构/数值错误（数据源地址、阈值、间隔）→ **拒绝启动**，退出码 2，逐条列出原因；
- 只是 Bark key 没填 → 照常启动，日志里报错（首次部署仍能进后台配置）。

### 检测周期

两种写法二选一，`interval_minutes > 0` 时优先于 `cron`：

```yaml
detection:
  interval_minutes: 10        # 每 10 分钟
  cron: "*/5 * * * *"         # interval_minutes=0 时才用它
```

- 间隔范围 1~1440 分钟；填 0 表示回到 cron。
- 别把周期调到 1 分钟：米家云有频控，5 分钟是相对安全的频率。
- 也可以在 Web「通知设置 → 检测周期」里直接改：**保存即生效**（热替换调度任务，不用重启），
  留空保存 = 清除这里的覆盖，回到 config.yaml。
- 环境变量 `CHECK_CRON` / `CHECK_INTERVAL_MINUTES` 优先级高于 config.yaml。
  旧版 `.env.example` 带着 `CHECK_CRON=*/5 * * * *`，会让改配置文件"看起来没生效"；
  新版部署脚本会自动把它注释掉，Web 页面也会提示"环境变量正在覆盖"。
- 概览页「检测周期」卡片显示当前生效值；`/healthz` 的 `stale_after_seconds` 也按它推算。

### 配置优先级（很重要）

`Web 页面保存的设置 > 环境变量/.env（含 compose 的 environment）> config.yaml`。

- **环境变量高于 YAML**：`.env` 里的 `OFFLINE_THRESHOLD` 会盖掉 `detection.offline_threshold`。
  改 YAML 前先确认 `.env` 和 compose 里没有同名项，否则会对着被覆盖的配置调半天。
- 通知设置页能改的项（阈值、冷却、Bark、HA 通知、存活监控…）一旦保存过，就进了
  数据库的 `settings` 表，**改 config.yaml 和 .env 都不会覆盖它**。
- 不在 Web 白名单里的项（检测周期 `interval_minutes`/`cron`、时区）只认环境变量和 config.yaml。
- 想让某项回到配置文件的值：在 Web 里重新保存成目标值（没有"清除覆盖"按钮）。

## 4. 米家 token

- 正常：每天 04:00 检查，剩余 ≤7 天尝试免扫码续期；失败推送"登录即将失效"。
- 过期：后台「扫码登录」重新扫码，或 `docker exec -it mi-notifier python -m src.main --login`。
- 文件：`/data/auth/mijia.json`（0600，已包含在备份里）。

## 5. 告警没收到

按顺序查，不要猜：

1. **事件历史页**看"送达"列。未送达 = 渠道明确失败，原因在下一轮补发日志里。
2. 「通知设置」→「发送测试通知」：Bark 的 HTTP 状态码与响应体、HA 的报错会原样显示。
3. Bark 400：key 填错或带了地址；401/404：自建 server 地址不对。
4. HA 通知 404：服务名写错（到 HA「开发者工具 → 服务」里找 `notify.xxx`）。
5. 两条渠道都失败时事件仍会入库，30 分钟内每轮重试一次（最多 20 条）。

## 6. "服务在跑但没检测"

```bash
curl -s http://127.0.0.1:8080/healthz
docker inspect -f '{{.State.Health.Status}}' mi-notifier
```

`unhealthy` 且日志无异常 → 多半是调度线程卡在外部请求上，重启容器即可。
配了外部存活监控（`notify.deadman.url`）时，它会比你先发现整机失联。

## 7. 升级 mijiaAPI

`requirements.txt` 锁 `<5.1`，扫码登录依赖库的私有方法。

1. 改 `requirements.txt` 的版本上界；
2. 确认 mijiaAPI 的私有方法签名未变（`_get_qr_login_data` / `_complete_qr_login`）——改了会在扫码时抛 `AttributeError`；
3. 重建镜像后，用「扫码登录」页**真扫一次**（扫码流程自动化测不了）；
4. 不行就回滚镜像，别在生产上边试边改。

## 8. 回滚镜像

```bash
docker images | grep mi-notifier                 # 找到上一个 tag
docker tag mi-notifier:<旧tag> mi-notifier:latest
docker compose up -d
```

## 9. 常见故障速查

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 日志 `是目录而不是文件` | 还在用"挂单个文件"的旧写法，挂载点被 Docker 建成目录 | 改用目录挂载（compose 已默认），或删掉该目录后重建容器 |
| 改了 config.yaml 没生效 | 改的项 Web 里也有，被 settings 表覆盖；或没重启 | 见第 3 节优先级；`docker compose restart` |
| 改了 config.yaml 的周期没变 | `.env` 里还有 `CHECK_CRON`（旧版示例带的），环境变量优先级更高 | 看 Web 页「当前生效」；删掉/注释 `.env` 那行后 `docker compose up -d` |
| 检测周期改了没变 | 同时填了 cron 和 interval，cron 被忽略；或没重启 | 概览页「检测周期」卡片确认实际生效值 |
| 页面打不开 | 容器没起来 / 端口映射不同 | `docker ps`；看日志里的"已回退到" |
| 页面能开但数据不更新 | 调度器卡死 / token 过期 | `/healthz` + 事件历史里的 `provider_error` |

## 10. 已知限制

- `home_assistant` 数据源与 HA 通知通道**没有在真实 HA 上验证过**（按官方 REST 文档实现）；
  切过去之前先用「数据源 → 测试连接」确认。
- 米家云走社区库，接口非官方，可能随小米调整而失效；失效时会推 `provider_error`，不会静默。
- 备份不加密（含 token、Bark key、config.yaml），放在共享目录里请注意权限设置。
