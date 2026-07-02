"""ONC — REST API（Blueprint，挂在 /api 下）

- 公开（无鉴权）：/public/overview、/public/node/<id>(+/history)、/public/task/<id>(+/history)
- 鉴权：/auth/login|logout|me（登录得 session token，Bearer 携带）
- 管理（admin：session admin 角色 或 静态 X-Admin-Token）：nodes/tasks/users/channels/settings 增删改
- 登录可见（任意角色）：/alerts/history
- agent（节点 token，Bearer）：/agent/tasks、/agent/report
"""
import hmac
import os
import time
import urllib.request
from functools import wraps

from flask import Blueprint, g, jsonify, request

import db
import netacl
import webserver

api_bp = Blueprint("api", __name__)

# 版本：运行版本读 /app/VERSION；最新版本从 GitHub main 的 VERSION 拉取（带缓存）
_VERSION_LATEST_URL = "https://raw.githubusercontent.com/wingsrabbit/ONC/main/VERSION"
_latest_cache = {"v": None, "ts": 0.0}


def _running_version():
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "VERSION"), os.path.join(here, "..", "VERSION")):
        try:
            with open(p, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            continue
    return "0.0.0"


def _latest_version():
    now = time.time()
    if _latest_cache["v"] and now - _latest_cache["ts"] < 1800:  # 30 分钟缓存
        return _latest_cache["v"]
    try:
        req = urllib.request.Request(_VERSION_LATEST_URL, headers={"User-Agent": "ONC"})
        with urllib.request.urlopen(req, timeout=5) as r:
            v = r.read().decode("utf-8").strip()
        if v:
            _latest_cache["v"] = v
            _latest_cache["ts"] = now
    except Exception:
        pass  # 拉取失败：返回旧缓存或 None，前端只展示运行版本
    return _latest_cache["v"]
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
REPORT_INTERVAL = int(os.environ.get("REPORT_INTERVAL", "10"))
PROTOCOLS = ("icmp", "tcp", "udp", "http", "dns")


def _public_node(n, admin=False):
    n = dict(n)
    n.pop("token_hash", None)
    if not admin:
        n.pop("agent_allowed_cidrs", None)
        n.pop("agent_ip_allowed", None)
    n["region"] = n.get("label_1") or ""
    n["tags"] = [t for t in (n.get("label_1"), n.get("label_2"), n.get("label_3")) if t]
    return n


def _hidden_ip_name_map():
    """脱敏：返回 {public_ip: name}，仅含 public_hidden=1 的节点（用于把内部目标 IP 换成节点名）。"""
    m = {}
    for n in db.list_nodes():
        if n.get("public_hidden") and n.get("public_ip"):
            m[n["public_ip"]] = n["name"]
    return m


def _mask_addr(addr, hmap):
    """把目标地址里出现的"我方隐藏节点 IP"替换成节点名；对外目标(非我方节点)原样不动。"""
    if addr:
        for ip, name in hmap.items():
            if ip in addr:
                return addr.replace(ip, name)
    return addr


def _int_or(v, default):
    if v is None or v == "":
        return default
    return int(v)


def _num_or_none(v):
    if v is None or v == "":
        return None
    return float(v)


def _clamp_minutes(v):
    try:
        m = int(v) if v is not None else 30
    except (TypeError, ValueError):
        m = 30
    return min(max(m, 1), 1440)


def _bearer():
    auth = request.headers.get("Authorization", "")
    return auth[7:].strip() if auth.startswith("Bearer ") else ""


def _client_ip():
    xff = (request.headers.get("X-Forwarded-For") or "").split(",", 1)[0].strip()
    return xff or request.headers.get("X-Real-IP") or request.remote_addr


def _static_admin_ok():
    return ADMIN_TOKEN and hmac.compare_digest(request.headers.get("X-Admin-Token", ""), ADMIN_TOKEN)


def require_admin(f):
    @wraps(f)
    def w(*a, **k):
        if _static_admin_ok():
            g.user = {"id": "admin-token", "username": "admin", "role": "admin"}
            return f(*a, **k)
        u = db.get_session_user(_bearer())
        if u and u["role"] == "admin":
            g.user = u
            return f(*a, **k)
        return jsonify({"error": "unauthorized"}), 401
    return w


def require_auth(f):
    """任意已登录用户（含 readonly）。"""
    @wraps(f)
    def w(*a, **k):
        if _static_admin_ok():
            g.user = {"id": "admin-token", "username": "admin", "role": "admin"}
            return f(*a, **k)
        u = db.get_session_user(_bearer())
        if u:
            g.user = u
            return f(*a, **k)
        return jsonify({"error": "unauthorized"}), 401
    return w


def require_node(f):
    @wraps(f)
    def w(*a, **k):
        token = _bearer() or request.headers.get("X-Node-Token", "")
        node = db.get_node_by_token(token) if token else None
        if not node:
            return jsonify({"error": "invalid node token"}), 401
        if not node.get("enabled"):
            return jsonify({"error": "node disabled"}), 403
        if netacl.public_ip_matches_allowed(_client_ip(), node.get("agent_allowed_cidrs")) is not True:
            return jsonify({"error": "source IP not allowed for this node"}), 403
        g.node = node
        return f(*a, **k)
    return w


# ----------------------------- 鉴权 -----------------------------
@api_bp.post("/auth/login")
def auth_login():
    b = request.get_json(silent=True) or {}
    u = db.get_user_by_name((b.get("username") or "").strip())
    if not u or not db.verify_password(b.get("password") or "", u["password_hash"]):
        return jsonify({"error": "用户名或密码错误"}), 401
    token = db.create_session(u["id"])
    return jsonify({"token": token, "user": {"username": u["username"], "role": u["role"]}})


@api_bp.post("/auth/logout")
def auth_logout():
    t = _bearer()
    if t:
        db.delete_session(t)
    return jsonify({"ok": True})


@api_bp.get("/auth/me")
@require_auth
def auth_me():
    return jsonify({"user": g.user})


# ----------------------------- 初次安装向导 -----------------------------
@api_bp.get("/setup/status")
def setup_status():
    """是否需要初次安装（库内无任何用户时为 true）。公开，供前端决定显示安装向导 / 登录页。"""
    return jsonify({"needs_setup": db.count_users() == 0})


def _norm_admin_path(v):
    """规整管理后台路径段：仅 ASCII [a-z0-9_-]（转小写、去首尾斜杠），非法 / 保留词返回 None。"""
    if not v:
        return None
    p = str(v).strip().strip("/").lower()
    if not p or len(p) > 32:
        return None
    if not all((c.isascii() and (c.isalnum() or c in "-_")) for c in p):
        return None
    if p in {"node", "probe", "api", "public", "setup", "assets"}:
        return None
    return p


@api_bp.post("/setup")
def setup_init():
    """初次安装：仅在「尚无任何用户」时可用，创建首个管理员 + 可选站点信息，并直接登录。
    已初始化后调用返回 409（防止被重复 / 恶意调用顶替管理员）。"""
    if db.count_users() > 0:
        return jsonify({"error": "系统已完成初始化，无法重复执行"}), 409
    b = request.get_json(silent=True) or {}
    username = (b.get("username") or "").strip()
    password = b.get("password") or ""
    if len(username) < 3:
        return jsonify({"error": "用户名至少 3 个字符"}), 400
    if len(password) < 8:
        return jsonify({"error": "密码至少 8 个字符"}), 400
    site = {}
    if (b.get("site_title") or "").strip():
        site["site_title"] = b["site_title"].strip()
    if (b.get("site_subtitle") or "").strip():
        site["site_subtitle"] = b["site_subtitle"].strip()
    ap = _norm_admin_path(b.get("admin_path"))
    if ap:
        site["admin_path"] = ap
    if site:
        db.update_settings(site)
    uid = db.create_user(username, password, role="admin", created_by="setup")
    token = db.create_session(uid)
    return jsonify({"token": token, "user": {"username": username, "role": "admin"}})


# ----------------------------- 版本 -----------------------------
@api_bp.get("/version")
def version_info():
    """运行版本 + GitHub 最新版本（供前端显示「是否最新」）。"""
    running = _running_version()
    latest = _latest_version()
    return jsonify({
        "running": running,
        "latest": latest,
        "up_to_date": (latest is not None and latest == running),
    })


@api_bp.post("/admin/self-update")
@require_admin
def admin_self_update():
    """本机（中心）一键更新：经挂载的 docker.sock 后台跑 update.sh，完成后容器自重启为新版本。
    需 v1.1+ install 挂载 /var/run/docker.sock 与源码目录，否则容器内无 docker / 源码会失败。"""
    import subprocess
    script = "/opt/onc/src/deploy/update.sh"
    if not os.path.exists(script):
        return jsonify({"error": "未找到 update.sh（需用 v1.1+ install-center.sh 重新部署，挂载源码目录与 docker.sock）"}), 400
    try:
        subprocess.Popen(["bash", "-c", f"bash {script} >> /app/data/self-update.log 2>&1"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as e:
        return jsonify({"error": f"启动更新失败：{e}"}), 500
    return jsonify({"ok": True, "message": "更新已在后台启动，约 30–60 秒后容器自动重启为新版本，请稍候刷新"})


# ----------------------------- 品牌（公开）-----------------------------
@api_bp.get("/branding")
def branding():
    """公开品牌信息（名称 / 副标题 / 字母标 / Logo 图片），供登录 / 安装向导 / 公开页在任意登录状态下取用。"""
    s = db.get_settings()
    return jsonify({
        "name": s.get("site_title") or "网络状态中心",
        "subtitle": s.get("site_subtitle") or "",
        "mark": s.get("brand_mark") or "NC",
        "logo": s.get("brand_logo") or "",
        "admin_path": s.get("admin_path") or "admin",
    })


# ----------------------------- 公开 -----------------------------
@api_bp.get("/public/overview")
def public_overview():
    data = db.get_overview()
    # 脱敏：被标记隐藏的节点 → 屏蔽其 IP；指向这些节点的探测目标用节点名替换（对外目标不变）
    hmap = {}
    for n in data["nodes"]:
        if n.get("public_hidden") and n.get("public_ip"):
            hmap[n["public_ip"]] = n["name"]
        if n.get("public_hidden"):
            n["public_ip"] = None
    if hmap:
        for t in data["tasks"]:
            t["target_address"] = _mask_addr(t.get("target_address"), hmap)
    data["nodes"] = [_public_node(n) for n in data["nodes"]]
    data["site"] = {k: db.get_settings().get(k) for k in ("site_title", "site_subtitle", "brand_mark", "brand_logo")}
    return jsonify(data)


@api_bp.get("/public/node/<nid>")
def public_node_detail(nid):
    n = db.get_node(nid)
    if not n:
        return jsonify({"error": "not found"}), 404
    hmap = _hidden_ip_name_map()
    if n.get("public_hidden"):
        n["public_ip"] = None
    n = _public_node(n)
    n["status"] = db._effective_status(n)
    tasks = db.list_tasks(source_node_id=nid)
    if hmap:
        for t in tasks:
            t["target_address"] = _mask_addr(t.get("target_address"), hmap)
    return jsonify({"node": n, "tasks": tasks})


@api_bp.get("/public/task/<tid>")
def public_task_detail(tid):
    t = db.get_task(tid)
    if not t:
        return jsonify({"error": "not found"}), 404
    t["target_address"] = _mask_addr(t.get("target_address"), _hidden_ip_name_map())
    return jsonify({"task": t})


@api_bp.get("/public/node/<nid>/history")
def public_node_history(nid):
    return jsonify({"history": db.get_node_history(nid, _clamp_minutes(request.args.get("minutes")))})


@api_bp.get("/public/task/<tid>/history")
def public_task_history(tid):
    # ?range=30m|1h|6h|24h|3d|7d|14d|30d → 分桶聚合（均匀点 + 元信息）；否则 ?minutes= 原始点
    rng = request.args.get("range")
    if rng:
        return jsonify(db.get_task_history_bucketed(tid, rng))
    return jsonify({"history": db.get_task_history(tid, _clamp_minutes(request.args.get("minutes")))})


# ----------------------------- 节点（admin）-----------------------------
def _boolish(v, default=False):
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "off", "no")
    return bool(v)


def _agent_cidr_candidate(add=None, update_id=None, update_cidrs=None, update_enabled=None, delete_id=None):
    items = []
    for n in db.list_nodes():
        if n["id"] == delete_id:
            continue
        enabled = _boolish(n.get("enabled"), default=True)
        if n["id"] == update_id and update_enabled is not None:
            enabled = _boolish(update_enabled, default=enabled)
        if not enabled:
            continue
        if n["id"] == update_id and update_cidrs is not None:
            items.append(update_cidrs)
        else:
            items.append(n.get("agent_allowed_cidrs") or "")
    if add:
        items.append(add)
    return netacl.merge_cidr_lists(*items)


def _apply_agent_caddy(candidate_cidrs):
    ok, msg = webserver.apply_settings(db.get_settings(), agent_allowed_cidrs=candidate_cidrs)
    if ok:
        return None
    return jsonify({"error": "Caddy agent allowlist 热重载失败，节点配置未变更: " + (msg or "unknown error")}), 502


@api_bp.post("/nodes")
@require_admin
def admin_create_node():
    b = request.get_json(silent=True) or {}
    name = (b.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    try:
        allowed = netacl.normalize_agent_allowed_cidrs(b.get("agent_allowed_cidrs"), required=True)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    err = _apply_agent_caddy(_agent_cidr_candidate(add=allowed))
    if err:
        return err
    try:
        node = db.create_node(name, b.get("label_1", ""), b.get("label_2", ""), b.get("label_3", ""), allowed)
    except Exception:
        # Restore the previous allowlist if DB insertion failed after Caddy accepted the candidate.
        webserver.apply_settings(db.get_settings())
        raise
    return jsonify(node), 201  # 含一次性 token


@api_bp.get("/nodes")
@require_admin
def admin_list_nodes():
    return jsonify({"nodes": [_public_node(n, admin=True) for n in db.list_nodes()]})


@api_bp.patch("/nodes/<nid>")
@require_admin
def admin_update_node(nid):
    old = db.get_node(nid)
    if not old:
        return jsonify({"error": "not found"}), 404
    b = request.get_json(silent=True) or {}
    if "agent_allowed_cidrs" in b:
        try:
            b["agent_allowed_cidrs"] = netacl.normalize_agent_allowed_cidrs(b.get("agent_allowed_cidrs"), required=True)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
    candidate = _agent_cidr_candidate(
        update_id=nid,
        update_cidrs=b.get("agent_allowed_cidrs", old.get("agent_allowed_cidrs") or ""),
        update_enabled=b.get("enabled"),
    )
    err = _apply_agent_caddy(candidate)
    if err:
        return err
    try:
        db.update_node(nid, **b)
    except Exception:
        webserver.apply_settings(db.get_settings())
        raise
    return jsonify({"ok": True})


@api_bp.delete("/nodes/<nid>")
@require_admin
def admin_delete_node(nid):
    if not db.get_node(nid):
        return jsonify({"error": "not found"}), 404
    err = _apply_agent_caddy(_agent_cidr_candidate(delete_id=nid))
    if err:
        return err
    db.delete_node(nid)
    return jsonify({"ok": True})


@api_bp.post("/nodes/<nid>/token")
@require_admin
def admin_regen_token(nid):
    if not db.get_node(nid):
        return jsonify({"error": "not found"}), 404
    return jsonify({"token": db.regenerate_node_token(nid)})


@api_bp.post("/nodes/<nid>/update")
@require_admin
def admin_node_update(nid):
    """通知某探针在下次拉取任务时自更新（经其挂载的 docker.sock 重建 agent 镜像并重启）。"""
    if not db.get_node(nid):
        return jsonify({"error": "not found"}), 404
    db.set_node_pending_update(nid, 1)
    return jsonify({"ok": True, "message": "已通知该探针更新，约 10–60 秒后拉取到指令即自更新"})


# ----------------------------- 任务（admin）-----------------------------
@api_bp.post("/tasks")
@require_admin
def admin_create_task():
    b = request.get_json(silent=True) or {}
    for f in ("name", "source_node_id", "protocol"):
        if not b.get(f):
            return jsonify({"error": f"{f} required"}), 400
    if b["protocol"] not in PROTOCOLS:
        return jsonify({"error": "protocol must be one of " + "/".join(PROTOCOLS)}), 400
    try:
        tid = db.create_task(
            b["name"], b["source_node_id"], b["protocol"],
            target_address=b.get("target_address"), target_type=b.get("target_type", "external"),
            target_node_id=b.get("target_node_id"), target_port=_int_or(b.get("target_port"), None),
            interval=_int_or(b.get("interval"), 5), timeout=_int_or(b.get("timeout"), 5),
            alert_latency_threshold=_num_or_none(b.get("alert_latency_threshold")),
            alert_loss_threshold=_num_or_none(b.get("alert_loss_threshold")),
            alert_fail_count=_int_or(b.get("alert_fail_count"), None),
            alert_trigger_count=_int_or(b.get("alert_trigger_count"), 3),
            alert_recovery_count=_int_or(b.get("alert_recovery_count"), 3),
            alert_cooldown=_int_or(b.get("alert_cooldown"), 300),
        )
    except (TypeError, ValueError):
        return jsonify({"error": "数值字段格式错误"}), 400
    return jsonify({"id": tid}), 201


@api_bp.get("/tasks")
@require_admin
def admin_list_tasks():
    return jsonify({"tasks": db.list_tasks()})


@api_bp.patch("/tasks/<tid>")
@require_admin
def admin_update_task(tid):
    db.update_task(tid, **(request.get_json(silent=True) or {}))
    return jsonify({"ok": True})


@api_bp.delete("/tasks/<tid>")
@require_admin
def admin_delete_task(tid):
    db.delete_task(tid)
    return jsonify({"ok": True})


# ----------------------------- 用户（admin）-----------------------------
@api_bp.get("/users")
@require_admin
def admin_list_users():
    return jsonify({"users": db.list_users()})


@api_bp.post("/users")
@require_admin
def admin_create_user():
    b = request.get_json(silent=True) or {}
    username = (b.get("username") or "").strip()
    password = b.get("password") or ""
    role = b.get("role", "readonly")
    if not username or not password:
        return jsonify({"error": "username/password required"}), 400
    if role not in ("admin", "readonly"):
        return jsonify({"error": "role must be admin/readonly"}), 400
    if db.get_user_by_name(username):
        return jsonify({"error": "用户名已存在"}), 409
    uid = db.create_user(username, password, role=role, created_by=g.user["username"])
    return jsonify({"id": uid}), 201


@api_bp.delete("/users/<uid>")
@require_admin
def admin_delete_user(uid):
    if not db.delete_user(uid):
        return jsonify({"error": "无法删除（至少保留一个管理员，或用户不存在）"}), 400
    return jsonify({"ok": True})


@api_bp.post("/users/<uid>/reset-password")
@require_admin
def admin_reset_password(uid):
    b = request.get_json(silent=True) or {}
    if not b.get("password"):
        return jsonify({"error": "password required"}), 400
    db.reset_user_password(uid, b["password"])
    return jsonify({"ok": True})


# ----------------------------- 告警渠道（admin）-----------------------------
@api_bp.get("/channels")
@require_admin
def admin_list_channels():
    return jsonify({"channels": db.list_channels()})


@api_bp.post("/channels")
@require_admin
def admin_create_channel():
    b = request.get_json(silent=True) or {}
    if not b.get("name") or not b.get("url"):
        return jsonify({"error": "name/url required"}), 400
    return jsonify({"id": db.create_channel(b["name"], b["url"])}), 201


@api_bp.patch("/channels/<cid>")
@require_admin
def admin_update_channel(cid):
    db.update_channel(cid, **(request.get_json(silent=True) or {}))
    return jsonify({"ok": True})


@api_bp.delete("/channels/<cid>")
@require_admin
def admin_delete_channel(cid):
    db.delete_channel(cid)
    return jsonify({"ok": True})


# ----------------------------- 设置（admin）-----------------------------
@api_bp.get("/settings")
@require_admin
def admin_get_settings():
    return jsonify({"settings": db.get_settings()})


@api_bp.put("/settings")
@require_admin
def admin_put_settings():
    return jsonify({"settings": db.update_settings(request.get_json(silent=True) or {})})


# ----------------------------- Web 前置 / HTTPS（admin）-----------------------------
def _web_config_payload():
    s = db.get_settings()
    return {
        "web_mode": s.get("web_mode", "http"),
        "web_domain": s.get("web_domain", ""),
        "web_email": s.get("web_email", ""),
        "web_http_port": s.get("web_http_port", 80),
        "web_https_port": s.get("web_https_port", 443),
        "has_custom_cert": webserver.has_custom_cert(),
        "agent_port": 8080,
        "access_urls": webserver.access_urls(s, host=(request.host.split(":")[0] if request.host else None)),
    }


@api_bp.get("/web/config")
@require_admin
def admin_get_web_config():
    return jsonify(_web_config_payload())


@api_bp.post("/web/config")
@require_admin
def admin_set_web_config():
    body = request.get_json(silent=True) or {}
    mode = (body.get("web_mode") or "http").strip()
    if mode not in webserver.VALID_MODES:
        return jsonify({"error": "无效的 web_mode"}), 400
    domain = (body.get("web_domain") or "").strip()
    if mode == "https-le" and not domain:
        return jsonify({"error": "Let's Encrypt 模式必须填写域名"}), 400
    if mode == "https-custom" and not webserver.has_custom_cert():
        return jsonify({"error": "请先上传证书（web.crt + web.key）再切换到「上传证书」模式"}), 400
    db.update_settings({
        "web_mode": mode,
        "web_domain": domain,
        "web_email": (body.get("web_email") or "").strip(),
        "web_http_port": _int_or(body.get("web_http_port"), 80),
        "web_https_port": _int_or(body.get("web_https_port"), 443),
    })
    ok, msg = webserver.apply_settings(db.get_settings())
    out = _web_config_payload()
    out["applied"] = ok
    out["message"] = msg or ("已应用并热重载 Caddy" if ok else "热重载失败")
    return jsonify(out), (200 if ok else 502)


@api_bp.post("/web/cert")
@require_admin
def admin_upload_web_cert():
    body = request.get_json(silent=True) or {}
    cert = (body.get("cert") or "").strip()
    key = (body.get("key") or "").strip()
    if "BEGIN CERTIFICATE" not in cert or "PRIVATE KEY" not in key:
        return jsonify({"error": "证书或私钥格式不正确（应为 PEM；私钥需含 PRIVATE KEY）"}), 400
    os.makedirs(webserver.CERT_DIR, exist_ok=True)
    with open(webserver.CERT_PATH, "w", encoding="utf-8") as f:
        f.write(cert + "\n")
    with open(webserver.KEY_PATH, "w", encoding="utf-8") as f:
        f.write(key + "\n")
    try:
        os.chmod(webserver.KEY_PATH, 0o600)
    except OSError:
        pass
    s = db.get_settings()
    applied, msg = True, "证书已保存"
    if (s.get("web_mode") or "") == "https-custom":
        applied, msg = webserver.apply_settings(s)
    return jsonify({"ok": True, "has_custom_cert": True, "applied": applied, "message": msg})


# ----------------------------- 告警历史（登录可见）-----------------------------
@api_bp.get("/alerts/history")
@require_auth
def alerts_history():
    limit = min(max(_int_or(request.args.get("limit"), 100), 1), 500)
    return jsonify({"history": db.list_alert_history(limit)})


# ----------------------------- agent -----------------------------
def _resolve_target(t):
    if t.get("target_type") == "internal" and t.get("target_node_id"):
        tn = db.get_node(t["target_node_id"])
        if tn and (tn.get("public_ip") or tn.get("private_ip")):
            return tn.get("public_ip") or tn.get("private_ip")
    return t.get("target_address")


@api_bp.get("/agent/tasks")
@require_node
def agent_tasks():
    node = g.node
    tasks = db.list_tasks(source_node_id=node["id"])
    out = [{
        "id": t["id"], "name": t["name"], "protocol": t["protocol"],
        "target": _resolve_target(t), "port": t["target_port"],
        "timeout": t["timeout"], "interval": t["interval"], "enabled": bool(t["enabled"]),
    } for t in tasks if t["enabled"]]
    please_update = bool(node.get("pending_update"))
    if please_update:
        db.set_node_pending_update(node["id"], 0)   # 下发一次即清，避免反复更新
    return jsonify({
        "node": {"id": node["id"], "name": node["name"]},
        "report_interval": REPORT_INTERVAL,
        "tasks": out,
        "please_update": please_update,
    })


@api_bp.post("/agent/report")
@require_node
def agent_report():
    node = g.node
    b = request.get_json(silent=True) or {}
    db.record_heartbeat(
        node["id"], resources=b.get("resources"),
        agent_version=b.get("agent_version"),
        public_ip=b.get("public_ip") or _client_ip(),
        private_ip=b.get("private_ip"),
    )
    results = b.get("results") or []
    stored = db.insert_results(node["id"], results)
    # 告警评估（对本次上报涉及的任务）+ 异步 webhook 通知
    if results:
        events = db.evaluate_alerts([r.get("task_id") for r in results if r.get("task_id")])
        db.notify_channels(events)
    return jsonify({"ok": True, "stored": stored})
