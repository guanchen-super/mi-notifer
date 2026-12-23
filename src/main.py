"""mi-notifier 主入口

用法：
  python -m src.main                  # 定时检测 + Web 后台（Docker 默认）
  python -m src.main --once           # 立即执行一次检测，输出报告，不推送
  python -m src.main --check          # 检测一次，打印报告与脱敏配置
  python -m src.main --login          # 米家云扫码登录（命令行）
  python -m src.main --validate       # 仅校验配置
  python -m src.main --no-web         # 只跑检测调度器，不启动 Web
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import config as cfgmod
from .app_context import AppContext
from .schedule import build_check_trigger, schedule_summary

log = logging.getLogger("mi-notifier")


# 打印原始字段前必须脱敏：token 能直接控制设备，uid/mac/位置属于隐私。
_SENSITIVE_KEYS = {
    "token", "passtoken", "uid", "mac", "localip", "bssid", "ssid",
    "longitude", "latitude", "internet_ip",
}


def _mask_device(raw: dict) -> dict:
    """复制一份设备原始字段并脱敏，用于 --dump-devices 排查。"""
    if not isinstance(raw, dict):
        return {}
    masked: dict = {}
    for key, value in raw.items():
        if str(key).lower() in _SENSITIVE_KEYS and value:
            masked[key] = "***"
        elif isinstance(value, dict):
            masked[key] = _mask_device(value)
        else:
            masked[key] = value
    return masked


def doctor(ctx: AppContext, cfg: dict, config_path: Optional[str],
           online: bool = False) -> int:
    """部署自检：不写库、不推送，只把常见问题摆出来。

    面向"装完之后打不开 / 收不到通知"的场景：逐项给出 ✓ / ! / ✗ 与处理建议，
    避免每次都去翻容器日志。
    """
    import socket
    import sqlite3

    from . import config as cfgmod
    from .notifiers.bark import validate_bark_key

    ok = True

    def say(symbol: str, text: str) -> None:
        print(f"{symbol} {text}")

    def fail(text: str) -> None:
        nonlocal ok
        ok = False
        say("✗", text)

    # 1. 配置文件：先确认改的是不是同一个文件
    try:
        path = cfgmod.resolve_config_path(config_path)
        stamp = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        say("✓", f"配置文件：{path}（修改于 {stamp}）")
        if path.name == "config.example.yaml":
            say("!", "正在使用示例配置，改动不会保存；建议创建 config.yaml")
    except Exception as exc:
        fail(f"配置文件：{exc}")

    # 2. 配置校验
    snap = ctx.runtime.snapshot()
    fatal = cfgmod.validate_fatal(snap)
    advisory = cfgmod.validate_advisory(snap)
    for err in fatal:
        fail(f"配置错误：{err}")
    for err in advisory:
        say("!", f"配置提示：{err}")
    if not fatal:
        say("✓", "配置校验：通过")

    # 3. 数据目录可写
    report_cfg = snap.get("report") or {}
    db_path = Path(str(report_cfg.get("db_path") or "/data/mi-notifier.db"))
    try:
        probe = db_path.parent / ".doctor-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        say("✓", f"数据目录：{db_path.parent} 可写")
    except Exception as exc:
        fail(f"数据目录不可写：{db_path.parent}（{exc}）；容器内需 UID 1000 可写")

    # 4. 数据库完整性
    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path))
            try:
                status = conn.execute("PRAGMA quick_check").fetchone()[0]
                events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            finally:
                conn.close()
            if status == "ok":
                say("✓", f"数据库：{db_path.name}（quick_check ok，事件 {events} 条）")
            else:
                fail(f"数据库校验失败：{status}")
        except Exception as exc:
            fail(f"数据库不可读：{exc}")
    else:
        say("!", f"数据库尚未创建：{db_path}（首次检测后生成）")

    # 5. 米家认证
    active = str((snap.get("provider") or {}).get("active") or "")
    info = ctx.login_service.token_info()
    auth_file = Path(str(((snap.get("provider") or {}).get("mijia_cloud") or {})
                         .get("auth_file") or "/data/auth/mijia.json"))
    if info.get("has_token"):
        days = info.get("days_left")
        say("✓", f"米家认证：已保存（剩余 {days} 天）" if days is not None else "米家认证：已保存")
        if days is not None and days <= 7:
            say("!", "token 即将过期，到「扫码登录」重新扫码")
        if os.name != "nt" and auth_file.exists():
            mode = auth_file.stat().st_mode & 0o777
            if mode & 0o077:
                say("!", f"认证文件权限过宽：{oct(mode)}，建议 chmod 600")
    elif active == "mijia_cloud":
        fail(f"米家认证：{info.get('error') or '尚未登录'}，请到「扫码登录」扫码")
    else:
        say("!", "米家认证：尚未登录（当前数据源是 HA，可忽略）")

    # 6. Bark
    bark = (snap.get("notify") or {}).get("bark") or {}
    if bark.get("enabled"):
        problem = validate_bark_key(str(bark.get("key") or ""))
        if problem:
            fail(f"Bark：{problem}")
        else:
            say("✓", "Bark：key 格式正确（发送测试通知可确认送达）")
    else:
        say("!", "Bark：未启用，不会推送任何通知")

    # 7. HA：明确标注未实测
    ha = (snap.get("provider") or {}).get("home_assistant") or {}
    if active == "home_assistant":
        if not str(ha.get("url") or "").strip() or not str(ha.get("token") or "").strip():
            fail("HA 数据源：地址或令牌为空")
        else:
            say("!", "HA 数据源：已配置（该通道未在真实 HA 上实测，先点「测试连接」）")
    ha_notify = (snap.get("notify") or {}).get("home_assistant") or {}
    if ha_notify.get("enabled"):
        say("!", "HA 通知：已启用（未在真实 HA 上实测）")

    # 8. 端口
    port = _default_web_port()
    sock = socket.socket()
    try:
        sock.bind(("0.0.0.0", port))
        say("✓", f"Web 端口：{port} 可绑定")
    except OSError as exc:
        say("!", f"Web 端口 {port} 无法绑定：{exc}（非 root 绑 80 依赖 compose 的 sysctls）")
    finally:
        sock.close()

    # 9. 真实拉取（可选）
    if online:
        from .providers import build_provider

        try:
            result = build_provider(snap).fetch()
        except Exception as exc:
            fail(f"数据源连接：{type(exc).__name__}: {exc}")
        else:
            if not result.ok:
                fail(f"数据源连接：{result.error}")
            else:
                rooms = sum(1 for d in result.devices if str(d.room or "").strip())
                say("✓", f"数据源连接：{result.total} 台设备，{rooms} 台有房间归属")
                if result.total and not rooms:
                    say("!", "房间接口没有返回 did 映射，分组会退回档案里的值")

    print()
    print("自检通过。" if ok else "发现问题，按上面的 ✗ 处理；更多见 docs/faq.md")
    return 0 if ok else 1


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def start_scheduler(ctx: AppContext, cfg: dict) -> BackgroundScheduler:
    def job() -> None:
        try:
            ctx.run_check(notify=True)
        except Exception as exc:
            log.exception("检测任务执行异常：%s", exc)

    trigger, schedule_raw = build_check_trigger(cfg["detection"])
    tz = cfg["detection"].get("timezone", "Asia/Shanghai")
    ctx.schedule_raw = schedule_raw
    ctx.schedule_text = schedule_raw

    # 相邻两次触发的间隔交给 AppContext：/healthz 用它判断"多久没检测算调度器卡死"。
    # 取不到（时区数据缺失等）就留空，health_view 会退回保守的 10 分钟阈值。
    ctx.expected_period_seconds, ctx.schedule_text = schedule_summary(trigger, tz, schedule_raw)
    if ctx.schedule_text != schedule_raw:
        log.info("检测周期：%s（%s）", ctx.schedule_text, schedule_raw)
    else:
        log.info("检测周期：%s", ctx.schedule_text)

    def refresh_job() -> None:
        try:
            ctx.auto_refresh_token()
        except Exception as exc:
            log.exception("自动续期任务异常：%s", exc)

    def consumable_job() -> None:
        try:
            ctx.check_consumables(scheduled=True)
        except Exception as exc:
            log.exception("耗材检查任务异常：%s", exc)

    def push_flush_job() -> None:
        """每分钟冲刷一次推送队列：屏蔽时段结束后发最新报告、到点发独立阈值报告。"""
        try:
            ctx.push_gate.tick()
        except Exception as exc:
            log.exception("推送队列检查异常：%s", exc)

    from .push_gate import DEFAULT_THRESHOLD_REPORT_TIME, format_hhmm

    hhmm = format_hhmm(
        ctx.runtime.get("notify.push.threshold_report_time", DEFAULT_THRESHOLD_REPORT_TIME)
    ) or DEFAULT_THRESHOLD_REPORT_TIME
    cons_hour, cons_minute = (int(x) for x in hhmm.split(":"))

    scheduler = BackgroundScheduler(timezone=tz)
    # 暴露给 AppContext：Web 改检测周期时用它热替换任务，不必重启容器
    ctx.scheduler = scheduler
    scheduler.add_job(job, trigger=trigger, id="check", max_instances=1, coalesce=True)
    # 每天凌晨检查一次米家 token 有效期：剩 7 天内尝试免扫码续期，
    # 失败则推一条提醒（同一天只推一次）。米家 token 过期后检测会全线失败。
    scheduler.add_job(
        refresh_job,
        trigger=CronTrigger.from_crontab("0 4 * * *", timezone=tz),
        id="refresh_token", max_instances=1, coalesce=True,
    )
    # 耗材/电池预警按界面设定的时间运行（默认 09:00）：该接口按家庭遍历，
    # 米家有频控，只能低频调用，不能挂到 5 分钟一轮的检测上。
    scheduler.add_job(
        consumable_job,
        trigger=CronTrigger(hour=cons_hour, minute=cons_minute, timezone=tz),
        id="check_consumables", max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        push_flush_job,
        trigger=CronTrigger.from_crontab("* * * * *", timezone=tz),
        id="push_flush", max_instances=1, coalesce=True,
    )
    scheduler.start()
    # 启动时也先跑一遍，避免部署完要等一整天；但这些任务都要打外部 API
    # （米家云/HA），串行执行最坏能拖 40s 以上。原来它们在 app.run 之前同步跑，
    # 这段时间 Web 端口根本没在监听，浏览器直接连接被拒。改到后台线程顺序执行，
    # 端口立刻可用，检测结果随后由页面轮询/刷新看到。
    def _bootstrap() -> None:
        for name, fn in (("自动续期", refresh_job), ("耗材检查", consumable_job),
                         ("推送队列检查", push_flush_job), ("首次检测", job)):
            try:
                fn()
            except Exception as exc:  # 三个任务内部已各自捕获，这里兜底
                log.exception("启动任务「%s」异常：%s", name, exc)

    threading.Thread(target=_bootstrap, name="bootstrap", daemon=True).start()
    return scheduler


def _default_web_port() -> int:
    """WEB_PORT 环境变量坏值不应让进程直接崩溃"""
    try:
        return int(os.environ.get("WEB_PORT", "") or 80)
    except ValueError:
        return 80


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="米家设备在线检测、报告与通知服务")
    parser.add_argument("--config", help="配置文件路径")
    parser.add_argument("--once", action="store_true", help="立即检测一次（不推送、不推进状态）")
    parser.add_argument("--check", action="store_true", help="检测一次并打印报告与脱敏配置")
    parser.add_argument("--dump-devices", action="store_true",
                        help="打印数据源返回的原始设备字段（敏感值已脱敏）")
    parser.add_argument("--doctor", action="store_true",
                        help="自检：配置/权限/数据库/端口/凭证，把常见问题一次指出来")
    parser.add_argument("--online", action="store_true",
                        help="配合 --doctor：额外发起一次真实拉取（会请求米家云）")
    parser.add_argument("--login", action="store_true", help="米家云扫码登录（命令行）")
    parser.add_argument("--validate", action="store_true", help="仅校验配置")
    parser.add_argument("--no-web", action="store_true", help="不启动 Web 后台")
    parser.add_argument("--web-port", type=int, default=_default_web_port(),
                        help="Web 后台端口（默认 80，可用 WEB_PORT 环境变量覆盖）")
    parser.add_argument("--web-host", default="0.0.0.0", help="Web 监听地址（默认 0.0.0.0）")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    try:
        cfg = cfgmod.load_config(args.config)
    except (FileNotFoundError, RuntimeError) as exc:
        # 配置路径是目录（bind mount 把文件挂成了目录）这类问题，
        # 直接给一句可操作的提示，不要甩一屏 traceback
        print(f"配置加载失败：{exc}", file=sys.stderr)
        return 2
    setup_logging(cfg.get("log_level", "INFO"))
    # "改了配置没生效"最常见的原因是改错了文件：启动时把实际读取的路径和
    # 修改时间写进日志，配合 docker compose restart 就能确认改动是否被读到。
    try:
        cfg_file = cfgmod.resolve_config_path(args.config)
        stamp = datetime.fromtimestamp(cfg_file.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        log.info("使用配置文件：%s（修改于 %s）", cfg_file, stamp)
        if cfg_file.name == "config.example.yaml":
            # 没挂载/没创建时用的回退值：能启动，但用户的修改不会落在这里
            log.warning(
                "未找到 config.yaml，正在使用示例配置；改动不会保存，"
                "建议创建 %s（或运行 dist/deploy-on-nas.sh）",
                args.config or cfgmod.DEFAULT_CONFIG_PATH,
            )
    except Exception as exc:  # 日志用，不能因此影响启动
        log.debug("无法读取配置文件元信息：%s", exc)
    ctx = AppContext(args.config, base_cfg=cfg)  # 复用已加载配置，避免重复读盘

    if args.validate:
        # 校验的是"生效配置"（含 Web 覆盖与环境变量），不是原始文件；
        # 与启动口径一致：致命项失败，提示项只警告。
        snap = ctx.runtime.snapshot()
        fatal = cfgmod.validate_fatal(snap)
        advisory = cfgmod.validate_advisory(snap)
        for err in advisory:
            log.warning("配置提示：%s", err)
        if fatal:
            for err in fatal:
                log.error("配置错误：%s", err)
            return 2
        print("配置校验通过" + (f"（{len(advisory)} 条提示，不影响启动）" if advisory else ""))
        return 0

    if args.doctor:
        # 放在致命配置检查之前：自检要把所有问题一次列全，而不是第一项就退出
        return doctor(ctx, cfg, args.config, args.online)

    # 致命配置错误拒绝启动：带着错误参数跑，告警结论就是错的。
    # Bark/耗材这类"能启动但功能不完整"的问题只记日志——首次部署 key 还没填
    # 是常态，不能因此连 Web 后台都进不去。
    # --login 只碰认证文件，与检测参数无关，不受这条约束。
    if not args.login:
        snap = ctx.runtime.snapshot()
        fatal = cfgmod.validate_fatal(snap)
        for err in fatal + cfgmod.validate_advisory(snap):
            log.error("配置错误：%s", err)
        if fatal:
            print("配置有误，已拒绝启动（修正后重试；可用 --validate 预检）：", file=sys.stderr)
            for err in fatal:
                print(f"  - {err}", file=sys.stderr)
            return 2

    if args.login:
        # 命令行模式直接走库的终端二维码流程，不依赖未启动的 Web 后台
        auth_file = str(ctx.runtime.get(
            "provider.mijia_cloud.auth_file", "/data/auth/mijia.json"
        ))
        try:
            from mijiaAPI import mijiaAPI

            api = mijiaAPI(auth_file)
            api.login()  # 库会在终端打印二维码并等待扫码
            print("登录完成，认证信息已保存到", auth_file)
            return 0
        except Exception as exc:
            print(f"登录失败：{type(exc).__name__}: {exc}")
            return 1

    if args.dump_devices:
        from .providers import build_provider

        try:
            result = build_provider(ctx.runtime.snapshot()).fetch()
        except Exception as exc:
            print(f"拉取失败：{type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        if not result.ok:
            print(f"拉取失败：{result.error}", file=sys.stderr)
            return 1
        print(json.dumps([_mask_device(d.raw) for d in result.devices],
                         ensure_ascii=False, indent=2))
        print(f"\n共 {result.total} 台设备；token/uid/mac 等敏感字段已脱敏")
        return 0

    if args.once or args.check:
        if args.check:
            print("=== 当前配置（已脱敏）===")
            print(json.dumps(ctx.settings_view(), ensure_ascii=False, indent=2))
            print("=== 检测结果 ===")
        # dry_run：一次性手动检测只是预览，不推进离线计数/通知标记，
        # 否则跑过 --once 后定时检测会因标记已通知而吞掉真实告警。
        ctx.run_check(notify=False, dry_run=True)
        print(ctx.last_report)
        return 0

    # 默认：定时检测 + Web 后台
    scheduler = start_scheduler(ctx, ctx.runtime.snapshot())
    log.info("调度器已启动，数据源=%s", ctx.runtime.active_provider())

    if not args.no_web:
        from .web.app import create_app

        app = create_app(ctx)
        log.info("Web 后台已启动：http://%s:%d", args.web_host, args.web_port)
        try:
            try:
                app.run(host=args.web_host, port=args.web_port,
                        threaded=True, use_reloader=False)
            except PermissionError:
                # 容器以 UID 1000 运行，默认不能绑定 80 这类 <1024 端口。
                # 需要 compose 里的 sysctls 放开非特权端口下限（见 docker-compose.yml）；
                # 万一没生效，回退到 8080 让服务先可用，并明确告诉用户原因。
                fallback = 8080 if args.web_port != 8080 else 8000
                log.error(
                    "无法绑定端口 %d：非 root 进程不能使用 <1024 端口。"
                    "已回退到 %d。若要使用 80，请确认 compose 中 "
                    "sysctls: net.ipv4.ip_unprivileged_port_start=0 已生效",
                    args.web_port, fallback,
                )
                app.run(host=args.web_host, port=fallback,
                        threaded=True, use_reloader=False)
        finally:
            scheduler.shutdown(wait=False)
    else:
        try:
            while True:
                time.sleep(60)
        except (KeyboardInterrupt, SystemExit):
            pass
        scheduler.shutdown(wait=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
