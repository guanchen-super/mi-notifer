"""Web 后台：密码登录、设备配置、数据源切换、扫码、Bark、报告与历史"""
from __future__ import annotations

import copy
import logging
import os
import secrets
import time
from collections import defaultdict
from datetime import datetime, timedelta
from functools import wraps

from flask import (
    Flask,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from ..app_context import AppContext, CheckBusy, CheckThrottled
from ..models import Event, event_label
from ..notifiers import build_notifiers
from ..notifiers.bark import validate_bark_key, validate_bark_server
from ..profiles import canonical_name, strip_noise
from ..providers import build_provider
from ..push_gate import (
    DEFAULT_CONSUMABLE_THRESHOLD,
    consumable_key,
    format_hhmm,
    parse_hhmm,
)

SECRET_KEY_SETTING = "web_secret_key"
SETUP_TOKEN_SETTING = "web_setup_token"

log = logging.getLogger(__name__)

# 登录失败限速：同一来源 IP 在窗口内连续失败后短暂锁定，防止内网暴力破解
_LOGIN_FAILS: dict[str, list[float]] = defaultdict(list)
_LOGIN_WINDOW = 300  # 秒
_LOGIN_MAX_FAILS = 5

HISTORY_PAGE_SIZE = 50


def _sparkline(series: list[dict], width: float = 100.0, height: float = 30.0) -> dict:
    """把在线率序列转成 SVG 折线坐标（坐标系 0..width × 0..height）。

    不引外部图表库：CSP 里 script-src 是 'self'，为一个折线放开外部脚本源
    不值得，而且页面本来就离线可用。
    """
    if len(series) < 2:
        return {"points": "", "area": "", "min": 0.0, "max": 1.0,
                "actual_min": 0.0, "actual_max": 0.0,
                "first": 0.0, "last": 0.0, "ok": False}
    ratios = [float(s.get("ratio") or 0.0) for s in series]
    lo, hi = min(ratios), max(ratios)
    # 波动很小时把 y 轴压到至少 10% 的跨度，否则一条几乎水平的线
    # 会被放大成剧烈震荡，看着像大面积掉线。
    if hi - lo < 0.1:
        mid = (hi + lo) / 2
        lo, hi = max(0.0, mid - 0.05), min(1.0, mid + 0.05)
        if hi - lo < 1e-6:
            lo, hi = 0.0, 1.0
    step = width / (len(ratios) - 1)
    # 上下各留 0.6 的边距：全在线时折线会正好压在画布上边缘，
    # 描边一半被裁掉，看起来像断线
    pad = 0.6
    inner = height - pad * 2
    pts = [
        f"{i * step:.2f},{height - pad - (r - lo) / (hi - lo) * inner:.2f}"
        for i, r in enumerate(ratios)
    ]
    points = " ".join(pts)
    return {
        "points": points,
        "area": f"0,{height} {points} {width:.2f},{height}",
        "min": lo, "max": hi,
        "actual_min": min(ratios), "actual_max": max(ratios),
        "first": ratios[0], "last": ratios[-1],
        "ok": True,
    }


OTHER_ROOM = "其他"


def _room_of_device(dev) -> str:
    """设备所属房间：云端房间优先，缺失时回退分组，仍无则统一归入「其他」。"""
    return (str(getattr(dev, "room", "") or "").strip()
            or str((getattr(dev, "raw", None) or {}).get("group") or "").strip()
            or OTHER_ROOM)


def _room_of_consumable(item, did_room: dict[str, str]) -> str:
    """耗材所属房间：优先拉取时的房间，缺失时按 did 回查，仍无则归入「其他」。"""
    return (str(getattr(item, "room", "") or "").strip()
            or str(did_room.get(getattr(item, "did", ""), "") or "").strip()
            or OTHER_ROOM)


def _room_tabs(items, room_of, selected: str) -> tuple[list[tuple[str, int]], str]:
    """按动态房间数据生成页签列表 [(房间, 数量)]，「其他」排最后。"""
    counts: dict[str, int] = {}
    for item in items:
        room = str(room_of(item) or "").strip() or OTHER_ROOM
        counts[room] = counts.get(room, 0) + 1
    tabs = sorted(counts.items(), key=lambda kv: (kv[0] == OTHER_ROOM, kv[0]))
    if selected and selected not in counts:
        selected = ""
    return tabs, selected


def create_app(ctx: AppContext) -> Flask:
    app = Flask(__name__, template_folder="templates")
    secret = ctx.storage.get_setting(SECRET_KEY_SETTING)
    if not secret:
        secret = secrets.token_hex(32)
        ctx.storage.set_setting(SECRET_KEY_SETTING, secret)
    app.secret_key = secret
    # 会话 Cookie 加固：禁止 JS 读取、仅同站请求携带（配合下方 CSRF Token 双重防护）
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
    # 反向代理部署（NAS 上很常见）时 request.remote_addr 会统一变成代理 IP，
    # 登录失败限速就会把所有人算成同一来源：一个人连错 5 次即锁死全部用户。
    # 显式声明 WEB_TRUST_PROXY=1 表示前面有可信反代会注入 X-Forwarded-For。
    # 默认关闭：直接暴露端口时信任该头会让攻击者伪造 IP 绕过限速。
    if os.environ.get("WEB_TRUST_PROXY", "").strip().lower() in ("1", "true", "yes", "on"):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    @app.after_request
    def _security_headers(resp):
        # 页面大量使用内联 <style>/<script>，script-src 只能放行 unsafe-inline；
        # 但外部脚本源、框架嵌套、MIME 嗅探、引用来源与跨站表单一律禁止。
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: https:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; "
            "base-uri 'self'; form-action 'self'"
        )
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # Flask 3 已弃用 JSON_AS_ASCII，改用 json 提供器
    try:
        app.json.ensure_ascii = False
    except AttributeError:  # 兼容旧版 Flask
        app.config["JSON_AS_ASCII"] = False

    # 事件类型的中文名：页面与推送共用一份映射，避免两边文案不一致
    app.jinja_env.globals["event_label"] = event_label

    # ---------- CSRF 防护 ----------
    # 会话内一次性 Token：页面渲染时注入（meta/隐藏域/fetch 头），POST 必须回传。
    # SameSite=Lax 之外的第二道防线，防止局域网内恶意页面跨站提交表单。
    def _ensure_csrf_token() -> str:
        token = session.get("_csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["_csrf_token"] = token
        return str(token)

    @app.context_processor
    def _inject_csrf():
        return {"csrf_token": _ensure_csrf_token}

    @app.before_request
    def _csrf_protect():
        if request.method != "POST":
            return None
        expected = session.get("_csrf_token")
        sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
        if not expected or not sent or not secrets.compare_digest(str(expected), str(sent)):
            return jsonify({"ok": False, "message": "请求校验失败（CSRF），请刷新页面后重试"}), 403
        return None

    def _rotate_session(username: str) -> None:
        """登录成功后丢弃旧会话并换发 CSRF Token，防止会话固定。

        必须在 before_request 的 CSRF 校验之后调用：校验用旧 token，
        换发的新 token 由后续渲染的页面注入。
        """
        session.clear()
        session["user"] = username
        session["_csrf_token"] = secrets.token_urlsafe(32)

    # 首次设置密码需要一个一次性令牌，防止局域网内被抢先设置密码。
    # 令牌打印到启动日志（docker compose logs 可见），也允许 WEB_SETUP_TOKEN 环境变量指定。
    setup_token = os.environ.get("WEB_SETUP_TOKEN", "").strip()
    if not setup_token:
        setup_token = ctx.storage.get_setting(SETUP_TOKEN_SETTING)
    if not setup_token:
        setup_token = secrets.token_urlsafe(9)
        ctx.storage.set_setting(SETUP_TOKEN_SETTING, setup_token)
    app.config["SETUP_TOKEN"] = setup_token
    if not ctx.storage.has_any_user():
        # 仅在尚未设置密码时打印，避免每次启动都暴露令牌
        log.warning("首次设置后台密码需要初始化令牌 WEB_SETUP_TOKEN=%s（也可在 .env 中自定义）", setup_token)

    def _prune_login_fails() -> None:
        """清理窗口外的失败记录，避免 _LOGIN_FAILS 随来源 IP 无限增长"""
        now = time.time()
        for ip in list(_LOGIN_FAILS):
            hits = [t for t in _LOGIN_FAILS[ip] if now - t < _LOGIN_WINDOW]
            if hits:
                _LOGIN_FAILS[ip] = hits
            else:
                _LOGIN_FAILS.pop(ip, None)

    def login_blocked() -> bool:
        _prune_login_fails()
        ip = request.remote_addr or "unknown"
        return len(_LOGIN_FAILS.get(ip, [])) >= _LOGIN_MAX_FAILS

    def note_login_failure() -> None:
        _prune_login_fails()
        _LOGIN_FAILS[request.remote_addr or "unknown"].append(time.time())


    def login_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not session.get("user"):
                # 接口必须返回 401 JSON：若像页面一样 302 到 /login，fetch 会自动
                # 跟随重定向拿到登录页 HTML，前端 r.json() 抛错，只能提示"请求失败"，
                # 用户看到的是"服务挂了"，实际只是会话过期。
                if request.path.startswith("/api/"):
                    return jsonify({
                        "ok": False,
                        "need_login": True,
                        "message": "登录已失效，请重新登录",
                    }), 401
                return redirect(url_for("login"))
            return fn(*args, **kwargs)

        return wrapper

    # ---------- 健康检查 ----------
    @app.route("/healthz")
    def healthz():
        """容器 HEALTHCHECK 用：端口活着，且调度器还在产出检测结果。

        不要求登录（容器内环回访问），只暴露时间戳与布尔/计数，不含任何配置。
        调度线程卡死时这里会在两个检测周期后返回 503，docker ps 直接可见。
        """
        info = ctx.health_view()
        return jsonify(info), (200 if info["ok"] else 503)

    # ---------- 登录 ----------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        need_setup = not ctx.storage.has_any_user()
        error = ""
        notice = ""
        if request.method == "GET":
            # 改密码后 / 会话过期后都会被前端带到这里，给一句明确的原因
            if request.args.get("changed"):
                notice = "密码已修改，请用新密码重新登录"
            elif request.args.get("expired"):
                notice = "登录已过期，请重新登录"
        if request.method == "POST":
            if login_blocked():
                error = "尝试次数过多，请稍后再试"
                return render_template("login.html", need_setup=need_setup,
                                       error=error, notice=notice), 429
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            if need_setup:
                token = request.form.get("setup_token", "").strip()
                if not secrets.compare_digest(token, str(app.config["SETUP_TOKEN"])):
                    note_login_failure()
                    error = "初始化令牌不正确，请查看容器启动日志中的 WEB_SETUP_TOKEN"
                elif len(username) < 1 or len(password) < 8:
                    note_login_failure()
                    error = "用户名不能为空，密码至少 8 位"
                else:
                    ctx.storage.save_user(username, generate_password_hash(password))
                    _rotate_session(username)
                    _LOGIN_FAILS.pop(request.remote_addr or "unknown", None)
                    return redirect(url_for("index"))
            else:
                user = ctx.storage.get_user(username)
                if user and check_password_hash(user["password_hash"], password):
                    _rotate_session(username)
                    _LOGIN_FAILS.pop(request.remote_addr or "unknown", None)
                    return redirect(url_for("index"))
                note_login_failure()
                error = "用户名或密码错误"
        return render_template("login.html", need_setup=need_setup,
                               error=error, notice=notice)

    @app.route("/logout", methods=["POST"])
    def logout():
        session.pop("user", None)
        return redirect(url_for("login"))

    @app.route("/account", methods=["GET", "POST"])
    @login_required
    def account():
        """修改后台密码。

        首次启动设置密码之后，原来没有任何入口能改（只能删库重建），
        这里补上，并在改完强制重新登录——旧会话可能已经在别处泄露。
        """
        error = ""
        if request.method == "POST":
            username = str(session.get("user") or "")
            old = request.form.get("old_password", "")
            new = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")
            row = ctx.storage.get_user(username)
            if not row or not check_password_hash(row["password_hash"], old):
                error = "原密码不正确"
            elif len(new) < 8:
                error = "新密码至少 8 位"
            elif new != confirm:
                error = "两次输入的新密码不一致"
            elif new == old:
                error = "新密码不能与原密码相同"
            else:
                ctx.storage.save_user(username, generate_password_hash(new))
                session.clear()
                return redirect(url_for("login", changed=1))
        return render_template("account.html", user=session.get("user"), error=error)

    # ---------- 仪表盘 ----------
    @app.route("/")
    @login_required
    def index():
        active = ctx.runtime.active_provider()
        checks = ctx.storage.recent_checks(active, limit=12)
        events = ctx.storage.recent_events(limit=10)
        token = ctx.login_service.token_info()
        # 趋势窗口：白名单取值，非法值一律回退 24 小时
        hours = {"24": 24, "72": 72, "168": 168}.get(request.args.get("trend", "24"), 24)
        series = ctx.storage.check_series(active, hours=hours, points=48)
        consumables, consumables_at = ctx.consumables_view()
        did_room = ctx.device_room_map()
        room = str(request.args.get("room", "") or "").strip()
        room_tabs, room = _room_tabs(
            consumables, lambda c: _room_of_consumable(c, did_room), room
        )
        shown_consumables = [
            c for c in consumables
            if not room or _room_of_consumable(c, did_room) == room
        ]
        return render_template(
            "index.html",
            user=session.get("user"),
            active=active,
            checks=checks,
            events=events,
            token=token,
            is_checking=ctx.is_checking,
            trend_hours=hours,
            trend_points=len(series),
            spark=_sparkline(series),
            consumables=shown_consumables,
            consumables_total=len(consumables),
            consumable_rooms=room_tabs,
            room=room,
            consumables_at=consumables_at,
            health=ctx.health_view(),
            schedule=ctx.schedule_text,
            schedule_raw=ctx.schedule_raw,
        )

    # ---------- 设备配置 ----------
    @app.route("/devices")
    @login_required
    def devices():
        active = ctx.runtime.active_provider()
        force = request.args.get("refresh") == "1"
        # 标签页走服务端参数：刷新、保存后都能停在原来的页签，也便于直接收藏。
        tab = request.args.get("tab", "devices")
        if tab not in ("devices", "profiles"):
            tab = "devices"
        cached_devices, fetch_error = ctx.devices_view(force_refresh=force)
        devices_copy = copy.deepcopy(cached_devices)
        devices_copy, report = ctx.resolver.apply(devices_copy)
        room = str(request.args.get("room", "") or "").strip()
        room_tabs, room = _room_tabs(devices_copy, _room_of_device, room)
        devices_total = len(devices_copy)
        if room:
            devices_copy = [d for d in devices_copy if _room_of_device(d) == room]
        profiles = ctx.storage.all_profiles()
        # 档案 -> 关联设备数：档案和设备是 N:1，分开成两个页签后必须给出对应关系，
        # 否则用户会以为"档案页里的行"就是设备本身。
        alias_counts: dict[str, int] = {}
        for row in ctx.storage.all_name_aliases():
            key = str(row.get("canonical_key") or "")
            if key:
                alias_counts[key] = alias_counts.get(key, 0) + 1
        # 配置弹窗直接按档案 key 取全量字段，避免把 8 个值塞进 data-* 属性
        profiles_map = {
            p.canonical_key: {
                "display_name": p.display_name,
                "group": p.group,
                "ignored": p.ignored,
                "offline_threshold": p.offline_threshold,
                "muted": p.muted,
                "muted_until": p.muted_until,
                "raw_name": p.raw_name,
            }
            for p in profiles
        }
        return render_template(
            "devices.html",
            user=session.get("user"),
            devices=devices_copy,
            match_report=report,
            profiles=profiles,
            profiles_map=profiles_map,
            alias_counts=alias_counts,
            active=active,
            tab=tab,
            room=room,
            room_tabs=room_tabs,
            devices_total=devices_total,
            error=fetch_error,
            # 有房间信息时分组只读（以云端为准），没有时沿用档案分组
            rooms_available=any(str(getattr(d, "room", "") or "").strip()
                                for d in devices_copy),
            show_lan_ip=bool(ctx.runtime.get("ui.show_lan_ip", False)),
        )

    @app.route("/api/profile/save", methods=["POST"])
    @login_required
    def api_profile_save():
        raw_key = request.form.get("key", "").strip()
        display = request.form.get("display_name", "").strip()
        ignored = request.form.get("ignored") == "on"
        muted = request.form.get("muted") == "on"
        threshold_raw = request.form.get("offline_threshold", "").strip()
        threshold = None
        if threshold_raw:
            # isdigit() 不可靠："²".isdigit() 为 True 但 int() 会抛 ValueError 500
            try:
                parsed = int(threshold_raw, 10)
            except ValueError:
                return jsonify({"ok": False, "message": "单设备阈值必须是正整数"}), 400
            if parsed < 1:
                return jsonify({"ok": False, "message": "单设备阈值必须不小于 1"}), 400
            threshold = parsed
        raw_name = request.form.get("raw_name", "").strip()
        # 档案主键必须与匹配逻辑使用同一规范化规则，否则保存后永远匹配不上
        key = canonical_name(raw_key)
        if not key:
            return jsonify({"ok": False, "message": "设备标识不能为空或全为符号"}), 400
        existing_profile = {p.canonical_key: p for p in ctx.storage.all_profiles()}.get(key)
        # 分组由云端房间决定，弹窗不再提交它：没传就保留原值，
        # 否则每次改别名都会把同步来的分组清空。
        if "group" in request.form:
            group = request.form["group"].strip()
        else:
            group = existing_profile.group if existing_profile else ""
        # 临时静音：留空 = 保持原值（否则每次保存档案都会把维护窗口清掉），
        # 0 = 取消，正数 = 从现在起多少分钟。
        mute_raw = request.form.get("mute_minutes", "").strip()
        muted_until = None
        if mute_raw:
            try:
                minutes = int(mute_raw, 10)
            except ValueError:
                return jsonify({"ok": False, "message": "临时静音时长必须是整数分钟"}), 400
            if minutes < 0 or minutes > 10080:
                return jsonify({"ok": False, "message": "临时静音时长必须在 0 ~ 10080 分钟之间"}), 400
            if minutes > 0:
                muted_until = (datetime.now() + timedelta(minutes=minutes)).isoformat(
                    timespec="seconds")
        else:
            muted_until = existing_profile.muted_until if existing_profile else None
        ctx.storage.save_profile(key, display or raw_name or raw_key or key,
                                 group, ignored, threshold, muted, raw_name, muted_until)
        return jsonify({"ok": True, "message": "档案已保存"})

    @app.route("/api/profile/delete", methods=["POST"])
    @login_required
    def api_profile_delete():
        # 与保存走同一套规范化：设备页「配置」按钮回填的可能是原始设备名，
        # 不规范化就删不掉（接口仍返回 ok，用户以为删了）。
        key = canonical_name(request.form.get("key", ""))
        if not key:
            return jsonify({"ok": False, "message": "设备标识不能为空或全为符号"}), 400
        ctx.storage.delete_profile(key)
        return jsonify({"ok": True, "message": "档案已删除"})

    @app.route("/api/profile/batch", methods=["POST"])
    @login_required
    def api_profile_batch():
        """批量改档案的 5 个字段：分组、阈值、忽略、静音、临时静音。

        只写请求里明确给出的项——没传的字段保持原值。批量操作最怕"以为改了
        但没改"和"以为没动却被清空"，所以忽略/静音用 keep/on/off 三态，
        分组和阈值另给"清空"开关，并把"设备 -> 档案"的合并结果如实返回。
        """
        keys: list[str] = []
        for raw in request.form.getlist("key"):
            key = canonical_name(raw)
            if key and key not in keys:
                keys.append(key)
        if not keys:
            return jsonify({"ok": False, "message": "请先勾选要配置的设备"}), 400
        if len(keys) > 300:
            return jsonify({"ok": False, "message": "一次最多配置 300 个档案"}), 400

        changes: dict[str, object] = {}
        group = request.form.get("group", "").strip()
        if group:
            changes["group_name"] = group
        if request.form.get("group_clear") == "on":
            changes["group_name"] = ""

        threshold_raw = request.form.get("offline_threshold", "").strip()
        if threshold_raw:
            try:
                threshold = int(threshold_raw, 10)
            except ValueError:
                return jsonify({"ok": False, "message": "单设备阈值必须是正整数"}), 400
            if threshold < 1:
                return jsonify({"ok": False, "message": "单设备阈值必须不小于 1"}), 400
            changes["offline_threshold"] = threshold
        if request.form.get("threshold_clear") == "on":
            changes["offline_threshold"] = None

        for field in ("ignored", "muted"):
            mode = request.form.get(field, "keep")
            if mode == "on":
                changes[field] = 1
            elif mode == "off":
                changes[field] = 0
            elif mode != "keep":
                return jsonify({"ok": False, "message": "忽略/静音取值无效"}), 400

        mute_raw = request.form.get("mute_minutes", "").strip()
        if mute_raw:
            try:
                minutes = int(mute_raw, 10)
            except ValueError:
                return jsonify({"ok": False, "message": "临时静音时长必须是整数分钟"}), 400
            if minutes < 0 or minutes > 10080:
                return jsonify({
                    "ok": False, "message": "临时静音时长必须在 0 ~ 10080 分钟之间",
                }), 400
            changes["muted_until"] = (
                (datetime.now() + timedelta(minutes=minutes)).isoformat(timespec="seconds")
                if minutes > 0 else None
            )

        if not changes:
            return jsonify({"ok": False, "message": "没有选择要修改的项"}), 400

        existing = {p.canonical_key for p in ctx.storage.all_profiles()}
        known = [k for k in keys if k in existing]
        skipped = len(keys) - len(known)
        if not known:
            return jsonify({
                "ok": False,
                "message": "所选设备都还没有档案，请先「一键关联待关联」或在设备上点「配置」新建",
            }), 400
        updated = ctx.storage.update_profiles(known, changes)
        log.info("批量更新档案 %d 个（请求 %d 个，跳过 %d 个），字段：%s",
                 updated, len(keys), skipped, "、".join(sorted(changes)))
        message = f"已更新 {updated} 个档案"
        if skipped:
            message += f"，{skipped} 个尚未关联已跳过"
        return jsonify({
            "ok": True, "updated": updated, "skipped": skipped, "message": message,
        })

    @app.route("/api/profile/alias", methods=["POST"])
    @login_required
    def api_profile_alias():
        active = ctx.runtime.active_provider()
        did = request.form.get("did", "").strip()
        name = request.form.get("name", "").strip()
        # 与保存/删除走同一套规范化，否则关联指向一个永远匹配不上的档案
        key = canonical_name(request.form.get("key", ""))
        if not did or not key:
            return jsonify({"ok": False, "message": "参数不完整或档案标识无效"}), 400
        if key not in {p.canonical_key for p in ctx.storage.all_profiles()}:
            return jsonify({"ok": False, "message": "档案不存在，请先新建档案"}), 400
        ctx.storage.save_name_alias(active, did, name, key)
        return jsonify({"ok": True, "message": "已关联，后续自动套用该档案"})

    @app.route("/api/profile/new", methods=["POST"])
    @login_required
    def api_profile_new():
        """从设备名新建档案并立即关联

        设备页那个按钮提交的是整张档案表单（字段是 display_name / raw_name），
        不是单独的 name —— 只读 name 会让这个按钮恒返回「设备名不能为空」。
        """
        active = ctx.runtime.active_provider()
        did = request.form.get("did", "").strip()
        name = (request.form.get("display_name") or request.form.get("raw_name")
                or request.form.get("name") or "").strip()
        if not name:
            return jsonify({"ok": False, "message": "设备名不能为空"}), 400
        key = canonical_name(name)
        if not key:
            return jsonify({"ok": False, "message": "设备名规范化后为空，请换一个名称"}), 400
        ctx.storage.save_profile(key, name, "", False, None, False, name)
        if did:
            ctx.storage.save_name_alias(active, did, name, key)
        return jsonify({"ok": True, "key": key, "message": "已新建档案并关联"})

    @app.route("/api/profile/auto-link", methods=["POST"])
    @login_required
    def api_profile_auto_link():
        """把「待关联」设备一次性建档案并关联。

        设备一多，逐台点「配置」很不现实；而且同名设备（"客厅灯" 与
        "客厅灯 亮度"）手工建两个档案会把离线计数拆散。这里优先复用
        已存在的主名档案（strip_noise 结果），没有再新建。
        """
        active = ctx.runtime.active_provider()
        devices, err = ctx.devices_view(force_refresh=False)
        if not devices:
            return jsonify({
                "ok": False,
                "message": err or "设备列表为空，请先执行一次检测或在设备页点「立即刷新」",
            }), 400
        devices_copy = copy.deepcopy(devices)
        _, report = ctx.resolver.apply(devices_copy)
        profiles = {p.canonical_key for p in ctx.storage.all_profiles()}
        linked = created = 0
        for item in report:
            if item.get("match") != "unmatched" or not item.get("did"):
                continue
            name = str(item.get("name") or "")
            key = canonical_name(name)
            if not key:
                continue
            main = strip_noise(name)
            if main in profiles:
                key = main  # 复用同主名档案，避免拆散计数
            elif key not in profiles:
                ctx.storage.save_profile(key, name, "", False, None, False, name)
                profiles.add(key)
                created += 1
            ctx.storage.save_name_alias(active, str(item["did"]), name, key)
            linked += 1
        if not linked:
            return jsonify({"ok": True, "linked": 0, "created": 0, "message": "没有待关联设备"})
        return jsonify({
            "ok": True, "linked": linked, "created": created,
            "message": f"已关联 {linked} 台设备，其中新建档案 {created} 个",
        })

    # ---------- 数据源切换 ----------
    @app.route("/datasource", methods=["GET", "POST"])
    @login_required
    def datasource():
        active = ctx.runtime.active_provider()
        if request.method == "POST":
            target = request.form.get("provider", "").strip()
            if target not in ("mijia_cloud", "home_assistant"):
                return render_template("datasource.html", user=session.get("user"),
                                       active=active, cfg=ctx.runtime.snapshot(),
                                       error="未知数据源")
            ha_url = request.form.get("ha_url", "").strip()
            ha_token = request.form.get("ha_token", "").strip()
            clear = request.form.get("ha_clear") == "on"
            # 地址格式先校验再落库：填成 "192.168.1.10:8123" 也能存进去，
            # 之后每次检测都失败在 requests 的 "Invalid URL"，用户很难看出原因。
            if ha_url and not ha_url.lower().startswith(("http://", "https://")):
                return render_template(
                    "datasource.html", user=session.get("user"), active=active,
                    cfg=ctx.runtime.snapshot(),
                    error="HA 地址必须以 http:// 或 https:// 开头，例如 http://192.168.1.10:8123",
                )
            ctx.runtime.set("provider", target)
            # 输入框留空 = 保持原值（令牌不回显，没法"看起来是空的就删掉"），
            # 想删掉已保存的地址/令牌必须显式勾选「清空」。
            if ha_url:
                ctx.runtime.set("ha_url", ha_url.rstrip("/"))
            elif clear:
                ctx.runtime.set("ha_url", "")
            if ha_token:
                ctx.runtime.set("ha_token", ha_token)
            elif clear:
                ctx.runtime.set("ha_token", "")
            ctx.sync_config_file(["provider", "ha_url", "ha_token"])
            ctx.refresh_login_service()
            ctx.invalidate_devices_cache()  # 切数据源后旧设备列表不能再展示
            active = target
        cfg = ctx.runtime.snapshot()
        return render_template(
            "datasource.html",
            user=session.get("user"),
            active=active,
            cfg=cfg,
            error="",
            message="已切换，下一次检测起生效" if request.method == "POST" else "",
        )

    @app.route("/api/datasource/test", methods=["POST"])
    @login_required
    def api_datasource_test():
        """用表单里的值试连一次：不落库、不切换当前数据源。

        现在只有 Bark 有「发送测试通知」；HA 填错地址/令牌要等下一轮检测
        才暴露，米家 token 状态也只在扫码页显示。
        """
        target = request.form.get("provider", "").strip()
        if target not in ("mijia_cloud", "home_assistant"):
            return jsonify({"ok": False, "message": "未知数据源"}), 400
        cfg = ctx.runtime.snapshot()
        cfg.setdefault("provider", {})["active"] = target
        ha = cfg["provider"].setdefault("home_assistant", {})
        if request.form.get("ha_clear") == "on":
            ha["url"] = ""
            ha["token"] = ""
        ha_url = request.form.get("ha_url", "").strip()
        ha_token = request.form.get("ha_token", "").strip()
        if ha_url:
            if not ha_url.lower().startswith(("http://", "https://")):
                return jsonify({
                    "ok": False,
                    "message": "HA 地址必须以 http:// 或 https:// 开头",
                }), 400
            ha["url"] = ha_url.rstrip("/")
        if ha_token:
            ha["token"] = ha_token

        if target == "mijia_cloud":
            info = ctx.login_service.token_info()
            if not info.get("has_token"):
                return jsonify({
                    "ok": False,
                    "message": "米家云尚未登录或认证文件损坏，请先到「扫码登录」扫码",
                }), 400
        elif not str(ha.get("url") or "").strip():
            return jsonify({"ok": False, "message": "HA 地址为空，请先填写"}), 400
        elif not str(ha.get("token") or "").strip():
            return jsonify({"ok": False, "message": "HA 令牌为空，请先填写"}), 400

        # 试连只发一次请求：默认重试两次会把等待时间放大到 20 秒以上
        cfg["provider"].setdefault("mijia_cloud", {})["retries"] = 1
        ha["retries"] = 1
        try:
            result = build_provider(cfg).fetch()
        except Exception as exc:
            return jsonify({
                "ok": False,
                "message": f"连接失败：{type(exc).__name__}: {exc}",
            }), 502
        if not result.ok:
            return jsonify({"ok": False, "message": result.error or "连接失败"}), 502
        return jsonify({
            "ok": True,
            "message": f"连接成功：读到 {result.total} 台设备/实体",
        })

    # ---------- 扫码 ----------
    @app.route("/login-mijia")
    @login_required
    def login_mijia():
        return render_template("login_mijia.html", user=session.get("user"),
                               status=ctx.login_service.status())

    @app.route("/api/login/start", methods=["POST"])
    @login_required
    def api_login_start():
        result = ctx.login_service.start()
        return jsonify(result)

    @app.route("/api/login/status")
    @login_required
    def api_login_status():
        return jsonify(ctx.login_service.status())

    @app.route("/api/login/refresh", methods=["POST"])
    @login_required
    def api_login_refresh():
        return jsonify(ctx.login_service.refresh_token())

    # ---------- Bark 配置 ----------
    @app.route("/notify", methods=["GET", "POST"])
    @login_required
    def notify():
        message = ""
        if request.method == "POST":
            errors: list[str] = []
            pending: list[tuple] = []
            # checkbox 未勾选时浏览器不提交该字段，必须显式写 False，
            # 否则取消勾选永远保存不上。
            pending.append(("bark_enabled", request.form.get("bark_enabled") == "on"))
            pending.append(("heartbeat_enabled", request.form.get("heartbeat_enabled") == "on"))
            pending.append(("consumable_enabled", request.form.get("consumable_enabled") == "on"))
            pending.append(("ha_notify_enabled", request.form.get("ha_notify_enabled") == "on"))
            pending.append(("show_lan_ip", request.form.get("show_lan_ip") == "on"))
            pending.append(("suppress_gateway_children",
                            request.form.get("suppress_gateway_children") == "on"))
            # 服务地址要校验协议头，并统一去掉末尾斜杠（拼接 key 时会多出 //）
            if "bark_server" in request.form:
                server = request.form["bark_server"].strip()
                problem = validate_bark_server(server)
                if problem:
                    errors.append(problem)
                else:
                    pending.append(("bark_server", server.rstrip("/")))
            if "bark_group" in request.form:
                pending.append(("bark_group", request.form["bark_group"].strip()))
            # Bark key 是敏感信息：页面不回显，留空表示保持原值，避免误清空。
            # 非空时必须先过格式校验——上次那个 400 就是 .env 里留着占位文案，
            # 页面照样提示"已保存"，直到检测推送失败才发现。
            bark_key = request.form.get("bark_key", "").strip()
            if bark_key:
                problem = validate_bark_key(bark_key)
                if problem:
                    errors.append(problem)
                else:
                    pending.append(("bark_key", bark_key))
            elif request.form.get("bark_enabled") == "on" and not ctx.runtime.get("notify.bark.key"):
                # 勾了启用但从来没填过 key：Bark 实际不会发出任何通知，
                # 页面却显示"已保存"，用户会以为告警正常。
                errors.append("已启用 Bark 但还没有填写 key，请先填入设备 key")

            # HA 通知：服务名是唯一必填项，地址与令牌复用「数据源」页的配置
            if "ha_notify_service" in request.form:
                service = request.form["ha_notify_service"].strip()
                if request.form.get("ha_notify_enabled") == "on" and not service:
                    errors.append("已启用 HA 通知但服务名为空，请填写如 mobile_app_iphone")
                else:
                    pending.append(("ha_notify_service", service))

            # 外部存活监控：留空=关闭；非空必须是 http(s)
            if "deadman_url" in request.form:
                deadman = request.form["deadman_url"].strip()
                if deadman and not deadman.lower().startswith(("http://", "https://")):
                    errors.append("存活监控地址必须以 http:// 或 https:// 开头")
                else:
                    pending.append(("deadman_url", deadman.rstrip("/")))

            # 检测周期：留空 = 清除 Web 覆盖，回到 config.yaml（cron 或 interval）
            interval_submitted = "check_interval_minutes" in request.form
            clear_interval = False
            if interval_submitted:
                raw_interval = request.form["check_interval_minutes"].strip()
                if not raw_interval:
                    clear_interval = True
                else:
                    try:
                        minutes = int(raw_interval)
                    except ValueError:
                        errors.append("检测间隔必须是整数分钟")
                    else:
                        if not 1 <= minutes <= 1440:
                            errors.append("检测间隔必须在 1 ~ 1440 分钟之间")
                        else:
                            pending.append(("check_interval_minutes", minutes))

            def _num(key: str, label: str, cast, lo: float, hi: float) -> None:
                """数值项校验：坏值直接报错，不再静默存进 settings 表"""
                if key not in request.form:
                    return
                raw = request.form.get(key, "").strip()
                if not raw:
                    errors.append(f"{label}不能为空")
                    return
                try:
                    value = cast(raw)
                except (ValueError, TypeError):
                    errors.append(f"{label}格式不正确")
                    return
                if not lo <= value <= hi:
                    errors.append(f"{label}必须在 {lo} ~ {hi} 之间")
                    return
                pending.append((key, value))

            _num("offline_threshold", "连续离线次数阈值", int, 1, 100)
            _num("recovery_cooldown_minutes", "恢复后冷却期", int, 0, 1440)
            _num("cloud_failure_ratio", "云端故障离线比例", float, 0.1, 1.0)
            _num("cloud_failure_min_devices", "云端故障抑制最少设备数", int, 1, 1000)
            _num("heartbeat_hours", "心跳间隔", float, 1, 720)
            _num("consumable_threshold", "耗材剩余百分比阈值", int, 1, 100)

            # 全部校验通过才落盘。原实现先写开关、再校验数值，
            # 数值填错时页面提示"保存失败"，但开关其实已经被改掉了。
            if errors:
                message = "；".join(errors)
            else:
                for key, value in pending:
                    ctx.runtime.set(key, value)
                extra = None
                if interval_submitted:
                    if clear_interval:
                        ctx.runtime.clear("check_interval_minutes")
                        extra = {"detection.interval_minutes": 0}
                    text = ctx.reschedule_check(ctx.runtime.snapshot()["detection"])
                    where = "已生效" if ctx.scheduler is not None else "重启后生效"
                    message = f"配置已保存，检测周期：{text}（{where}）"
                else:
                    message = "配置已保存，下一次检测起生效"
                ctx.sync_config_file([k for k, _ in pending], extra=extra)
        cfg = ctx.runtime.snapshot()
        # 环境变量优先级高于 config.yaml：把正在覆盖的项摆出来，
        # 否则"改了配置文件没生效"永远是个谜。
        env_schedule = {
            key: os.environ[key]
            for key in ("CHECK_CRON", "CHECK_INTERVAL_MINUTES")
            if os.environ.get(key)
        }
        return render_template(
            "notify.html",
            user=session.get("user"),
            cfg=cfg,
            message=message,
            schedule_text=ctx.schedule_text,
            schedule_raw=ctx.schedule_raw,
            env_schedule=env_schedule,
        )

    @app.route("/api/notify/test", methods=["POST"])
    @login_required
    def api_notify_test():
        """给所有已启用的渠道发一条测试通知，失败原因原样回显。

        Bark 的 400（key 无效 / 设备不存在）原因只写在响应体里，
        HA 的 401/404 同理；原来只能去翻容器日志，排障成本很高。
        """
        cfg = ctx.runtime.snapshot()
        notify_cfg = cfg.get("notify") or {}
        bark_cfg = notify_cfg.get("bark") or {}
        ha_cfg = notify_cfg.get("home_assistant") or {}
        if not bark_cfg.get("enabled") and not ha_cfg.get("enabled"):
            return jsonify({
                "ok": False,
                "message": "未启用任何推送渠道：先在「通知设置」里勾选 Bark 或 HA 通知并保存",
            }), 400

        problems: list[str] = []
        if bark_cfg.get("enabled"):
            problem = validate_bark_key(str(bark_cfg.get("key") or ""))
            if problem:
                problems.append(problem)
        if ha_cfg.get("enabled"):
            ha_provider = (cfg.get("provider") or {}).get("home_assistant") or {}
            if not str(ha_provider.get("url") or "").strip():
                problems.append("HA 通知已启用，但 HA 地址为空（到「数据源」页填写）")
            if not str(ha_cfg.get("service") or "").strip():
                problems.append("HA 通知已启用，但通知服务名为空（如 mobile_app_iphone）")
        if problems:
            return jsonify({"ok": False, "message": "；".join(problems)}), 400

        event = Event(kind="heartbeat", title="mi-notifier 测试通知",
                      message="收到这条说明通知渠道配置正确，可忽略。")
        labels = {"bark": "Bark", "home_assistant": "HA 通知"}
        sent: list[str] = []
        failed: list[str] = []
        for notifier in build_notifiers(cfg):
            if not notifier.should_send(event):
                continue
            name = labels.get(getattr(notifier, "name", ""), getattr(notifier, "name", "?"))
            if notifier.send(event):
                sent.append(name)
            else:
                failed.append(f"{name}：{getattr(notifier, 'last_error', '') or '未知原因'}")
        if sent and not failed:
            return jsonify({
                "ok": True,
                "message": f"已通过 {'、'.join(sent)} 发送，请查看通知",
            })
        if sent:
            return jsonify({
                "ok": False,
                "message": f"部分成功（{'、'.join(sent)}）；失败：{'；'.join(failed)}",
            }), 502
        return jsonify({
            "ok": False,
            "message": "发送失败：" + ("；".join(failed) or "没有可用的渠道"),
        }), 502

    # ---------- 推送与耗材提醒设置 ----------
    @app.route("/push-settings", methods=["GET", "POST"])
    @login_required
    def push_settings():
        """一键总开关、屏蔽时段、单独阈值报告时间与每项耗材的阈值开关。"""
        message = ""
        error = False
        if request.method == "POST":
            errors: list[str] = []
            pending: list[tuple[str, str]] = []
            master = request.form.get("push_enabled") == "on"
            # 屏蔽时段仅在推送总开关开启时可配置
            if master:
                q_start = request.form.get("quiet_start", "").strip()
                q_end = request.form.get("quiet_end", "").strip()
                s, e = parse_hhmm(q_start), parse_hhmm(q_end)
                if (q_start or q_end) and (s is None or e is None):
                    errors.append("屏蔽时段起止时间必须同时填写且为 HH:MM 格式")
                elif s is not None and s == e:
                    errors.append("屏蔽时段起止时间不能相同")
                else:
                    pending.append(("push_quiet_start", format_hhmm(q_start)))
                    pending.append(("push_quiet_end", format_hhmm(q_end)))
            t_raw = request.form.get("threshold_report_time", "").strip()
            if t_raw and parse_hhmm(t_raw) is None:
                errors.append("单独阈值报告推送时间必须是 HH:MM 格式")
            else:
                pending.append(("threshold_report_time", format_hhmm(t_raw)))

            try:
                rows_count = max(0, min(500, int(request.form.get("consumable_rows", "0"))))
            except ValueError:
                rows_count = 0
            updates: list[tuple] = []
            for i in range(rows_count):
                p = f"c_{i}_"
                did = request.form.get(p + "did", "").strip()
                device = request.form.get(p + "device", "").strip()
                name = request.form.get(p + "name", "").strip()
                key = request.form.get(p + "key", "").strip()
                room_val = request.form.get(p + "room", "").strip()
                if not (did or device or name or key or room_val):
                    continue
                if not name:
                    errors.append(f"第 {i + 1} 行耗材名称不能为空")
                    continue
                raw_th = request.form.get(p + "threshold", "").strip()
                try:
                    threshold = int(raw_th, 10)
                except ValueError:
                    errors.append(f"「{name}」的阈值必须是 1 ~ 100 的整数")
                    continue
                if not 1 <= threshold <= 100:
                    errors.append(f"「{name}」的阈值必须在 1 ~ 100 之间")
                    continue
                updates.append((
                    key or f"{did}|{name}", did, device, name,
                    request.form.get(p + "enabled") == "on",
                    threshold,
                    request.form.get(p + "in_report") == "on",
                    room_val,
                ))

            if errors:
                message = "；".join(errors)
                error = True
            else:
                ctx.push_gate.set_enabled(master)
                for key, value in pending:
                    ctx.runtime.set(key, value)
                for row in updates:
                    ctx.storage.save_consumable_config(*row)
                ctx.sync_config_file(
                    ["push_enabled"] + [k for k, _ in pending],
                    # 只提交当前房间页签的行，回写时用合并后的全量配置，避免丢掉其他房间
                    consumable_items=list(ctx.consumable_configs().values()),
                )
                ctx.reschedule_push_jobs()
                message = (
                    "配置已保存，下一次检测起生效" if master else
                    "推送已关闭：所有报告一律丢弃；重新开启后将从初始状态重新开始记录，不补推关闭期间的报告"
                )

        st = ctx.push_gate.settings()
        saved = ctx.consumable_configs()
        cached, _ = ctx.consumables_view()
        did_room = ctx.device_room_map()
        rows_map: dict[str, dict] = {}
        for c in cached:
            key = consumable_key(c)
            rows_map[key] = {
                "key": key, "did": c.did, "device": c.device, "name": c.name,
                "enabled": True, "threshold": DEFAULT_CONSUMABLE_THRESHOLD,
                "in_report": True, "room": _room_of_consumable(c, did_room),
            }
        for key, conf in saved.items():
            row = rows_map.get(key, {
                "key": key, "did": conf["did"] or "", "device": conf["device"] or "",
                "name": conf["name"] or "", "enabled": True,
                "threshold": DEFAULT_CONSUMABLE_THRESHOLD, "in_report": True,
                "room": str(conf.get("room") or "") or OTHER_ROOM,
            })
            row.update({
                "enabled": bool(conf["enabled"]),
                "threshold": int(conf["threshold"]),
                "in_report": bool(conf["in_report"]),
            })
            if not row["room"] and conf.get("room"):
                row["room"] = str(conf["room"])
            rows_map[key] = row
        consumables = sorted(rows_map.values(),
                             key=lambda r: (str(r["room"]), str(r["device"]), str(r["name"])))
        room = str(request.args.get("room", "") or "").strip()
        room_tabs, room = _room_tabs(consumables, lambda r: r["room"], room)
        shown = [r for r in consumables if not room or r["room"] == room]
        return render_template(
            "push_settings.html",
            user=session.get("user"),
            settings=st,
            consumables=shown,
            consumables_total=len(consumables),
            room_tabs=room_tabs,
            room=room,
            message=message,
            error=error,
        )

    # ---------- 报告与历史 ----------
    @app.route("/history")
    @login_required
    def history():
        """事件历史：可按类型、关键字、时间范围筛选。

        推送失败补发、抖动冷却这些机制都靠 events 表，但原来除了首页最近
        10 条和报告页之外没有入口，"告警到底送到没有"根本查不到。
        """
        kind = request.args.get("kind", "").strip()
        keyword = request.args.get("q", "").strip()[:60]
        try:
            days = int(request.args.get("days", "7"))
        except (TypeError, ValueError):
            days = 7
        if days not in (1, 7, 30, 90):
            days = 7
        try:
            page = int(request.args.get("page", "1"))
        except (TypeError, ValueError):
            page = 1
        page = max(1, page)

        def load(target: int) -> tuple[list, int]:
            return ctx.storage.query_events(
                kind=kind, keyword=keyword, days=days, page=target,
                page_size=HISTORY_PAGE_SIZE,
            )

        rows, total = load(page)
        pages = max(1, (total + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE)
        if page > pages:
            # 删库或翻到越界页时回到最后一页，而不是给一张空表
            page = pages
            rows, total = load(page)
        active = ctx.runtime.active_provider()
        series = ctx.storage.check_series(active, hours=min(days * 24, 168), points=60)
        return render_template(
            "history.html",
            user=session.get("user"),
            rows=rows,
            total=total,
            kinds=ctx.storage.event_kinds(days=days),
            kind=kind,
            keyword=keyword,
            days=days,
            page=page,
            pages=pages,
            spark=_sparkline(series),
            trend_points=len(series),
        )

    @app.route("/report")
    @login_required
    def report():
        # 报告页改为结构化渲染：直接把 Markdown 原文塞进 <pre> 时，表格和
        # ## 标题全是未渲染的符号，看不出重点。原文仍保留在折叠区供复制。
        result = ctx.last_result
        provider = result.provider if result else ctx.runtime.active_provider()
        return render_template(
            "report.html",
            user=session.get("user"),
            report=ctx.last_report,
            events=ctx.last_events,
            result=result,
            checks=ctx.storage.recent_checks(provider, limit=12),
        )

    @app.route("/api/check/run", methods=["POST"])
    @login_required
    def api_check_run():
        try:
            # dry_run：手动检测只是预览，不推进离线计数、不置已通知标记、
            # 不写历史，否则定时检测会因标记已通知而永远不再推送（吞告警）。
            # 服务端另有 30 秒节流：前端只禁用按钮，挡不住脚本/多标签连点。
            result, events, text = ctx.run_manual_check()
            return jsonify({
                "ok": True,
                "total": result.total,
                "online": result.online_count,
                "offline": len(result.offline_devices),
                "error": result.error,
                "report": text,
            })
        except CheckThrottled as exc:
            return jsonify({"ok": False, "message": str(exc)}), 429
        except CheckBusy as exc:
            return jsonify({"ok": False, "message": str(exc)}), 409

    return app
