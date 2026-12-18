"""Web 后台：密码登录、设备配置、数据源切换、扫码、Bark、报告与历史"""
from __future__ import annotations

import copy
import logging
import os
import secrets
import time
from collections import defaultdict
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

from ..app_context import AppContext
from ..models import Event, event_label
from ..notifiers.bark import BarkNotifier, validate_bark_key, validate_bark_server
from ..profiles import canonical_name, strip_noise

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
            consumables=consumables,
            consumables_at=consumables_at,
        )

    # ---------- 设备配置 ----------
    @app.route("/devices")
    @login_required
    def devices():
        active = ctx.runtime.active_provider()
        force = request.args.get("refresh") == "1"
        cached_devices, fetch_error = ctx.devices_view(force_refresh=force)
        devices_copy = copy.deepcopy(cached_devices)
        devices_copy, report = ctx.resolver.apply(devices_copy)
        profiles = ctx.storage.all_profiles()
        aliases = ctx.storage.all_name_aliases(active)
        return render_template(
            "devices.html",
            user=session.get("user"),
            devices=devices_copy,
            match_report=report,
            profiles=profiles,
            aliases=aliases,
            active=active,
            error=fetch_error,
        )

    @app.route("/api/profile/save", methods=["POST"])
    @login_required
    def api_profile_save():
        raw_key = request.form.get("key", "").strip()
        display = request.form.get("display_name", "").strip()
        group = request.form.get("group", "").strip()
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
        ctx.storage.save_profile(key, display or raw_name or raw_key or key,
                                 group, ignored, threshold, muted, raw_name)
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
                message = "配置已保存，下一次检测起生效"
        cfg = ctx.runtime.snapshot()
        return render_template("notify.html", user=session.get("user"), cfg=cfg, message=message)

    @app.route("/api/notify/test", methods=["POST"])
    @login_required
    def api_notify_test():
        """立即发送一条测试通知，并把 Bark 的失败原因原样回显。

        Bark 的 400（key 无效 / 设备不存在）原因只写在响应体里，
        原来只能去翻容器日志，排障成本很高。
        """
        bark_cfg = (ctx.runtime.snapshot().get("notify") or {}).get("bark") or {}
        if not bark_cfg.get("enabled"):
            return jsonify({"ok": False, "message": "Bark 推送未启用：先勾选「启用 Bark 推送」并保存"}), 400
        problem = validate_bark_key(str(bark_cfg.get("key") or ""))
        if problem:
            return jsonify({"ok": False, "message": problem}), 400
        notifier = BarkNotifier(bark_cfg)
        event = Event(kind="heartbeat", title="miNotifier 测试通知",
                      message="收到这条说明 Bark 配置正确，可忽略。")
        if notifier.send(event):
            return jsonify({
                "ok": True,
                "message": f"已发送（{notifier.server}，分组 {notifier.group}），请查看手机通知",
            })
        return jsonify({
            "ok": False,
            "message": "发送失败：" + (notifier.last_error or "未知原因，请查看容器日志"),
        }), 502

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
        return render_template(
            "report.html",
            user=session.get("user"),
            report=ctx.last_report,
            events=ctx.last_events,
        )

    @app.route("/api/check/run", methods=["POST"])
    @login_required
    def api_check_run():
        try:
            # dry_run：手动检测只是预览，不推进离线计数、不置已通知标记、
            # 不写历史，否则定时检测会因标记已通知而永远不再推送（吞告警）。
            result, events, text = ctx.run_check(notify=False, dry_run=True)
            return jsonify({
                "ok": True,
                "total": result.total,
                "online": result.online_count,
                "offline": len(result.offline_devices),
                "error": result.error,
                "report": text,
            })
        except RuntimeError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 409

    return app
