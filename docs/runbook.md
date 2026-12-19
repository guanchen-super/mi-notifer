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

```bash
sh dist/backup-on-nas.sh              # 备份一次：DB 快照 + 米家 token + .env + config.yaml
sh dist/backup-on-nas.sh list         # 看现有备份
sh dist/backup-on-nas.sh restore <stamp>   # 恢复（会停容器，需输入 yes）
```

- 备份用 SQLite 的 `backup` API 生成一致性快照，并跑 `PRAGMA integrity_check`；坏快照会直接失败。
- 默认保留最近 7 份，`BACKUP_KEEP=14 sh dist/backup-on-nas.sh` 可改。
- 文件在数据卷的 `backups/` 下，**和数据在同一块盘**：只防误删和库损坏。
  请再用 Hybrid Backup Sync 把 `backups/` 同步到另一块盘或异地。
- 恢复会覆盖 DB、`auth/mijia.json`、`.env`、`config/config.yaml`，并清理 `-wal/-shm`。先停掉正在进行的扫码。

**演练**：每月拿一份旧备份恢复到一个临时目录，确认能打开（`sqlite3 xxx.db "pragma integrity_check"`）。

## 3. 修改配置（config.yaml）

配置文件在宿主机 `/share/Container/mi-notifier/config/config.yaml`，以只读方式挂进容器：

```bash
vi /share/Container/mi-notifier/config/config.yaml
docker compose restart mi-notifier      # 进程启动时才读配置，restart 即可
```

改完先校验，别等容器起不来才发现：

```bash
docker compose run --rm --entrypoint python mi-notifier -m src.main --validate
```

### 检测周期

两种写法二选一，`interval_minutes > 0` 时优先于 `cron`：

```yaml
detection:
  interval_minutes: 10        # 每 10 分钟
  cron: "*/5 * * * *"         # interval_minutes=0 时才用它
```

- 间隔范围 1~1440 分钟；填 0 表示回到 cron。
- 别把周期调到 1 分钟：米家云有频控，5 分钟是相对安全的频率。
- 概览页「检测周期」卡片显示当前生效值；`/healthz` 的 `stale_after_seconds` 也按它推算。

### 配置优先级（很重要）

`Web 页面保存的设置 > config.yaml > 环境变量/.env`。

- 通知设置页能改的项（阈值、冷却、Bark、HA 通知、存活监控…）一旦在 Web 保存过，就进了
  数据库的 `settings` 表，**改 config.yaml 不会覆盖它**。
- 检测周期、时区、数据源地址这类只在 config.yaml 里的项，不受影响。
- 想让某项回到 config.yaml 的值：在 Web 里重新保存成想要的值（没有"清除覆盖"按钮）。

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
2. `python -m pytest tests/test_mijia_compat.py -q` —— 私有方法改名会在这里直接失败；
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
| 启动即退出，日志 `配置路径是目录` | compose 挂了 `config.yaml`，但宿主机没这个文件 | 删掉那个空目录，重跑 `sh dist/deploy-on-nas.sh` 会生成文件 |
| 改了 config.yaml 没生效 | 改的项 Web 里也有，被 settings 表覆盖；或没重启 | 见第 3 节优先级；`docker compose restart` |
| 检测周期改了没变 | 同时填了 cron 和 interval，cron 被忽略；或没重启 | 概览页「检测周期」卡片确认实际生效值 |
| 页面打不开 | 容器没起来 / 端口映射不同 | `docker ps`；看日志里的"已回退到" |
| 页面能开但数据不更新 | 调度器卡死 / token 过期 | `/healthz` + 事件历史里的 `provider_error` |
| CI 一直排队 | Gitea 未启用 Actions 或没有 runner | 配 runner，或忽略（不影响运行） |

## 10. 已知限制

- `home_assistant` 数据源与 HA 通知通道**没有在真实 HA 上验证过**（按官方 REST 文档实现）；
  切过去之前先用「数据源 → 测试连接」确认。
- 米家云走社区库，接口非官方，可能随小米调整而失效；失效时会推 `provider_error`，不会静默。
- 备份不加密（含 token、Bark key、config.yaml），放在 NAS 上请注意共享权限。
