# -*- coding: utf-8 -*-
"""
engine.auth — 用户体系与会话令牌（面向公网部署的安全基线）。

落盘（data/ 根下）：
  users.json        用户表
  .auth_secret      令牌签名密钥（32B 随机，首次启动生成；删除即令全部会话失效）

users.json 结构：
  {"version": 1, "users": [ <user>, ... ]}

<user>：
  uid           稳定用户 ID（形如 u_3f9a2c1b），**同时是数据目录名**，注册后不可变
  username      登录名（唯一，大小写不敏感）
  display_name  展示名
  role          角色 ID，取值由 engine.rbac 定义（内置 admin / manager / analyst / viewer，
                管理员还可自建角色）。权限不在用户身上，而在角色上。
  status        pending | active | disabled | rejected
  pwd_hash/pwd_salt/pwd_iter   PBKDF2-HMAC-SHA256 派生参数
  created_at / updated_at / last_login_at / approved_at / approved_by / note

安全设计：
  1. 密码一律 PBKDF2-HMAC-SHA256（随机 16B salt，默认 260000 次迭代），不存明文、不可逆。
  2. 会话令牌自包含且带签名（HMAC-SHA256）+ 过期时间，服务端无需存 session 表；
     令牌内含 uid，即便用户被停用/删除，校验时也会回查用户状态，立即失效。
  3. 登录失败按「用户名 + 来源 IP」双键限流，超限锁定，抵御暴力破解。
  4. 所有写操作「临时文件 + os.replace」原子替换，进程内锁串行化。

状态机：
  自助注册 ──> unverified ──(邮箱验证码/链接)──> active ──(停用)──> disabled ──(启用)──> active
                    └──(管理员直接开通 / 拒绝)──> active / rejected
  管理员建号 ──> pending ──(管理员批准)──> active
                    └──(拒绝)──> rejected
  只有 active 允许登录；unverified 提示「先去验证邮箱」，pending 提示「待审核」。

邮箱验证相关字段（均落在 user 记录里，验证码/令牌只存 HMAC 哈希）：
  email_verified / email_verified_at
  verify_code_hash / verify_code_exp / verify_code_tries   ← 6 位码，30 分钟，错 5 次作废
  verify_token_hash / verify_token_exp                     ← 链接令牌，24 小时，一次性
  verify_sent_at / verify_sends                            ← 重发冷却 60s + 24h 限发 10 封
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta

from . import rbac, safedel
from .mailer import valid_email

# ---------------------------------------------------------------- 常量

# 角色现在由 engine.rbac 统一管理（可在「设置 → 角色与权限」里增删改）。
# 这里保留 ROLE_ADMIN / ROLE_USER 作为便捷别名，历史上到处引用的 ROLE_ADMIN 必须继续可用。
ROLE_ADMIN = rbac.ROLE_ADMIN
# 兼容旧代码：以前只有 admin / user 两级，user 即现在的默认角色「分析员」
ROLE_USER = rbac.DEFAULT_ROLE


def valid_roles() -> tuple[str, ...]:
    """当前全部合法角色 ID（含管理员自定义的角色）。"""
    return tuple(rbac.role_ids())


def is_valid_role(role_id: str) -> bool:
    return rbac.valid_role(role_id)

ST_PENDING = "pending"      # 已注册，等待管理员审核
ST_UNVERIFIED = "unverified"  # 已注册，等待邮箱验证码 / 验证链接
ST_ACTIVE = "active"        # 正常可用
ST_DISABLED = "disabled"    # 被管理员停用
ST_REJECTED = "rejected"    # 注册被拒
VALID_STATUS = (ST_PENDING, ST_UNVERIFIED, ST_ACTIVE, ST_DISABLED, ST_REJECTED)

STATUS_LABEL = {
    ST_PENDING: "待审核",
    ST_UNVERIFIED: "待验证邮箱",
    ST_ACTIVE: "正常",
    ST_DISABLED: "已停用",
    ST_REJECTED: "已拒绝",
}

# ---- 邮箱验证参数 ----
CODE_TTL_MIN = 30           # 验证码有效期
CODE_MAX_TRIES = 5          # 同一个码最多试几次（防止穷举 6 位数字）
CODE_COOLDOWN = 60          # 重发冷却（秒）
CODE_DAILY_MAX = 10         # 单个账号 24h 内最多发几封
VERIFY_TOKEN_HOURS = 24     # 验证链接有效期（注意别和下面的会话 TOKEN_TTL_HOURS 混）

PWD_ITER = 260_000          # PBKDF2 迭代次数（OWASP 2023 对 SHA256 的建议量级）
TOKEN_TTL_HOURS = 12        # 会话有效期
MAX_FAILS = 5               # 连续失败次数上限
FAIL_WINDOW = 300           # 失败计数滑窗（秒）
LOCK_SECONDS = 300          # 超限锁定（秒）
MIN_PWD_LEN = 8

_LOCK = threading.RLock()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- 密码


def hash_password(password: str, salt_hex: str = "", iterations: int = PWD_ITER) -> tuple[str, str, int]:
    """返回 (hash_hex, salt_hex, iterations)。salt_hex 为空则新生成。"""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return dk.hex(), salt.hex(), iterations


def verify_password(password: str, user: dict) -> bool:
    try:
        it = int(user.get("pwd_iter") or PWD_ITER)
        h, _, _ = hash_password(password, user.get("pwd_salt", ""), it)
        return hmac.compare_digest(h, user.get("pwd_hash", ""))
    except Exception:
        return False


def password_problems(password: str, username: str = "", strict: bool = False) -> list[str]:
    """密码强度校验。strict=True（管理员账号）要求更严。"""
    errs = []
    p = password or ""
    min_len = MIN_PWD_LEN + (2 if strict else 0)
    if len(p) < min_len:
        errs.append(f"密码至少 {min_len} 位")
    if not any(c.isalpha() for c in p):
        errs.append("密码需包含字母")
    if not any(c.isdigit() for c in p):
        errs.append("密码需包含数字")
    if username and p.lower() == (username or "").lower():
        errs.append("密码不能与用户名相同")
    if p.lower() in ("12345678", "password", "admin123", "abcd1234", "qwerty123"):
        errs.append("密码过于常见，请更换")
    return errs


# ---------------------------------------------------------------- 限流


class _RateLimiter:
    """登录失败限流：按 (ip, username) 与 ip 双键计数。进程内内存实现。"""

    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}

    def _prune(self, key: str, now: float) -> list[float]:
        lst = [t for t in self._fails.get(key, []) if now - t < FAIL_WINDOW]
        self._fails[key] = lst
        return lst

    def check(self, ip: str, username: str) -> tuple[bool, int]:
        """返回 (是否允许尝试, 需等待秒数)。"""
        now = time.time()
        with _LOCK:
            waits = []
            for key in (f"ip:{ip}", f"u:{ip}:{(username or '').lower()}"):
                lst = self._prune(key, now)
                if len(lst) >= MAX_FAILS:
                    waits.append(int(FAIL_WINDOW - (now - lst[0])) + 1)
            return (not waits), (max(waits) if waits else 0)

    def fail(self, ip: str, username: str) -> None:
        now = time.time()
        with _LOCK:
            for key in (f"ip:{ip}", f"u:{ip}:{(username or '').lower()}"):
                self._fails.setdefault(key, []).append(now)

    def clear(self, ip: str, username: str) -> None:
        with _LOCK:
            for key in (f"ip:{ip}", f"u:{ip}:{(username or '').lower()}"):
                self._fails.pop(key, None)


# ---------------------------------------------------------------- 主类


class AuthStore:
    def __init__(self, root: str):
        self.root = root
        self.path = os.path.join(root, "users.json")
        self.secret_path = os.path.join(root, ".auth_secret")
        self.limiter = _RateLimiter()
        os.makedirs(root, exist_ok=True)
        self._secret = self._load_secret()

    # ---------------- 底层读写 ----------------
    def _load_secret(self) -> bytes:
        with _LOCK:
            if os.path.exists(self.secret_path):
                try:
                    with open(self.secret_path, "r", encoding="utf-8") as f:
                        s = f.read().strip()
                    if s:
                        return bytes.fromhex(s)
                except Exception:
                    pass
            s = secrets.token_bytes(32)
            with open(self.secret_path, "w", encoding="utf-8") as f:
                f.write(s.hex())
            try:
                os.chmod(self.secret_path, 0o600)
            except OSError:
                pass
            return s

    def _read(self) -> dict:
        with _LOCK:
            if not os.path.exists(self.path):
                return {"version": 1, "users": []}
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                d.setdefault("users", [])
                return d
            except Exception:
                return {"version": 1, "users": []}

    def _write(self, d: dict) -> None:
        with _LOCK:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)

    # ---------------- 查询 ----------------
    def raw_users(self) -> list[dict]:
        return self._read().get("users", [])

    def get(self, uid: str) -> dict | None:
        for u in self.raw_users():
            if u.get("uid") == uid:
                return u
        return None

    def get_by_username(self, username: str) -> dict | None:
        un = (username or "").strip().lower()
        for u in self.raw_users():
            if (u.get("username") or "").lower() == un:
                return u
        return None

    def get_by_email(self, email: str) -> dict | None:
        em = (email or "").strip().lower()
        if not em:
            return None
        for u in self.raw_users():
            if (u.get("email") or "").lower() == em:
                return u
        return None

    def email_taken(self, email: str, exclude_uid: str = "") -> bool:
        u = self.get_by_email(email)
        return bool(u and u.get("uid") != exclude_uid)

    def count(self, role: str | None = None) -> int:
        us = self.raw_users()
        return len([u for u in us if role is None or u.get("role") == role])

    def list_users(self) -> list[dict]:
        """按状态优先级 + 创建时间排序返回（安全视图，不含口令字段）。"""
        order = {ST_PENDING: 0, ST_UNVERIFIED: 1, ST_ACTIVE: 2, ST_DISABLED: 3, ST_REJECTED: 4}
        us = sorted(self.raw_users(),
                    key=lambda u: (order.get(u.get("status", ""), 9), u.get("created_at", "")))
        return [self.public_view(u) for u in us]

    @staticmethod
    def public_view(u: dict) -> dict:
        # 角色可能已被删除（历史数据）→ 展示层也收敛到默认角色，避免前端拿到空标签
        role = rbac.resolve(u.get("role") or "")
        return {
            "uid": u.get("uid"), "username": u.get("username"),
            "display_name": u.get("display_name") or u.get("username"),
            "email": u.get("email", ""), "role": role,
            "role_label": rbac.role_label(role),
            "status": u.get("status", ST_PENDING),
            "status_label": STATUS_LABEL.get(u.get("status", ""), u.get("status", "")),
            "email_verified": bool(u.get("email_verified")),
            "created_at": u.get("created_at", ""), "last_login_at": u.get("last_login_at", ""),
            "approved_at": u.get("approved_at", ""), "note": u.get("note", ""),
            "is_admin": role == ROLE_ADMIN,
        }

    # ---------------- 创建 / 注册 ----------------
    def create_user(self, username: str, password: str, role: str = ROLE_USER,
                    status: str = ST_ACTIVE, display_name: str = "", email: str = "",
                    note: str = "", approved_by: str = "") -> dict:
        username = (username or "").strip()
        if not username:
            raise ValueError("用户名不能为空")
        if len(username) < 3 or len(username) > 32:
            raise ValueError("用户名长度需在 3–32 之间")
        if not all(c.isalnum() or c in "._-" for c in username):
            raise ValueError("用户名只能包含字母、数字、下划线、点、连字符")
        if not is_valid_role(role):
            raise ValueError(f"角色不存在：{role!r}（可用角色见「设置 → 角色与权限」）")
        if status not in VALID_STATUS:
            raise ValueError("status 非法")
        errs = password_problems(password, username, strict=(role == ROLE_ADMIN))
        if errs:
            raise ValueError("；".join(errs))
        with _LOCK:
            d = self._read()
            if any((u.get("username") or "").lower() == username.lower() for u in d["users"]):
                raise ValueError("用户名已被占用")
            ph, salt, it = hash_password(password)
            u = {
                "uid": "u_" + uuid.uuid4().hex[:8],
                "username": username,
                "display_name": display_name or username,
                "email": email or "",
                "role": role,
                "status": status,
                "pwd_hash": ph, "pwd_salt": salt, "pwd_iter": it,
                # 管理员直接建的 active 账号视为已核实（没有邮箱的也一样），
                # 这样历史账号不会被新的"必须邮箱验证"规则挡在门外。
                "email_verified": status == ST_ACTIVE,
                "created_at": now_iso(), "updated_at": now_iso(),
                "last_login_at": "", "approved_at": now_iso() if status == ST_ACTIVE else "",
                "approved_by": approved_by or ("system" if status == ST_ACTIVE else ""),
                "note": note or "",
            }
            d["users"].append(u)
            self._write(d)
            return u

    def register(self, username: str, password: str, display_name: str = "",
                 email: str = "", note: str = "") -> dict:
        """管理员代建 / 旧接口：进入 pending，需管理员审核后方可登录。

        公网自助注册走 `register_email()`（邮箱验证码），状态是 unverified。
        """
        return self.create_user(username, password, role=ROLE_USER, status=ST_PENDING,
                                display_name=display_name, email=email,
                                note=note or "自助注册，待审核")

    # ---------------- 邮箱验证注册 ----------------
    def register_email(self, username: str, password: str, email: str,
                       display_name: str = "") -> dict:
        """自助注册：创建 unverified 账号，等着邮箱验证通过后才启用。

        邮箱唯一性在这里就卡住 —— 否则同一个邮箱能注册无数账号，
        验证链接发给谁都会让其中任意一个生效，等于绕过验证。
        """
        email = (email or "").strip()
        if not valid_email(email):
            raise ValueError("请填写有效的邮箱地址")
        if self.email_taken(email):
            raise ValueError("该邮箱已注册过账号，请直接登录或找回密码")
        return self.create_user(username, password, role=ROLE_USER,
                                status=ST_UNVERIFIED, display_name=display_name,
                                email=email, note="自助注册，待邮箱验证")

    def _secret_hash(self, kind: str, val: str) -> str:
        """验证码 / 验证链接令牌都只存哈希 —— users.json 泄露也拿不到能用的码。"""
        return hmac.new(self._secret, ("%s:%s" % (kind, val)).encode("utf-8"),
                        hashlib.sha256).hexdigest()

    @staticmethod
    def _parse_iso(s: str):
        try:
            return datetime.fromisoformat(s) if s else None
        except Exception:
            return None

    def issue_email_code(self, uid: str, ttl_min: int = CODE_TTL_MIN,
                         cooldown: bool = True) -> tuple[str, str]:
        """生成新的 6 位验证码 + 验证链接令牌，写回用户记录。

        返回 (code, token) 明文 —— 只在这一刻存在于内存里，调用方负责发出去，
        服务端只留哈希。冷却与日限额都在这里判，接口层不必重复。
        """
        u = self.get(uid)
        if not u:
            raise ValueError("用户不存在")

        now = datetime.now()
        last = self._parse_iso(u.get("verify_sent_at") or "")
        if cooldown and last:
            wait = CODE_COOLDOWN - int((now - last).total_seconds())
            if wait > 0:
                raise ValueError("验证码刚发过，请 %d 秒后再试" % wait)

        # 24 小时滑动窗口限发，防有人拿一个邮箱刷爆我们的发信额度
        window = now - timedelta(hours=24)
        sends = []
        for t in (u.get("verify_sends") or []):
            dt = self._parse_iso(t)
            if dt and dt > window:
                sends.append(t)
        if len(sends) >= CODE_DAILY_MAX:
            raise ValueError("该账号 24 小时内已发送 %d 次验证码，请明天再试或联系管理员"
                             % CODE_DAILY_MAX)

        code = "%06d" % secrets.randbelow(1_000_000)
        token = secrets.token_urlsafe(24)
        code_exp = (now + timedelta(minutes=ttl_min)).isoformat(timespec="seconds")
        tok_exp = (now + timedelta(hours=VERIFY_TOKEN_HOURS)).isoformat(timespec="seconds")

        def fn(x):
            x["verify_code_hash"] = self._secret_hash("code", code)
            x["verify_code_exp"] = code_exp
            x["verify_code_tries"] = 0
            x["verify_token_hash"] = self._secret_hash("tok", token)
            x["verify_token_exp"] = tok_exp
            x["verify_sent_at"] = now.isoformat(timespec="seconds")
            x["verify_sends"] = sends + [now.isoformat(timespec="seconds")]
        self._mutate(uid, fn)
        return code, token

    def find_by_verify_token(self, token: str) -> dict | None:
        """按验证链接里的令牌找人。令牌是随机的，比对哈希即可。"""
        token = (token or "").strip()
        if len(token) < 16:
            return None
        h = self._secret_hash("tok", token)
        for u in self.raw_users():
            if u.get("verify_token_hash") and hmac.compare_digest(u["verify_token_hash"], h):
                return u
        return None

    def verify_email(self, uid: str, code: str = "", token: str = "",
                     auto_activate: bool = True) -> tuple[dict | None, str]:
        """校验验证码或验证链接。成功返回 (user, "")，失败返回 (None, 原因)。"""
        u = self.get(uid)
        if not u:
            return None, "账号不存在"
        if u.get("status") == ST_DISABLED:
            return None, "账号已被停用，请联系管理员"
        if u.get("status") == ST_ACTIVE and u.get("email_verified"):
            return u, ""                      # 幂等：重复点链接不报错

        ok, why = False, ""
        if token:
            h = u.get("verify_token_hash") or ""
            if not h or not hmac.compare_digest(h, self._secret_hash("tok", token)):
                why = "验证链接无效或已使用，请重新获取验证码"
            elif (u.get("verify_token_exp") or "") < now_iso():
                why = "验证链接已过期（有效期 %d 小时），请重新获取验证码" % VERIFY_TOKEN_HOURS
            else:
                ok = True
        else:
            code = (code or "").strip()
            tries = int(u.get("verify_code_tries") or 0)
            if not code:
                why = "请输入邮件里的 6 位验证码"
            elif tries >= CODE_MAX_TRIES:
                why = "验证码错误次数过多，请重新获取验证码"
            elif not u.get("verify_code_hash"):
                why = "还没有可用的验证码，请先点「发送验证码」"
            elif (u.get("verify_code_exp") or "") < now_iso():
                why = "验证码已过期（有效期 %d 分钟），请重新获取" % CODE_TTL_MIN
            elif not hmac.compare_digest(u["verify_code_hash"], self._secret_hash("code", code)):
                self._mutate(uid, lambda x: x.__setitem__("verify_code_tries", tries + 1))
                left = CODE_MAX_TRIES - tries - 1
                why = ("验证码不正确，还可以再试 %d 次" % left) if left > 0 else \
                      "验证码错误次数过多，请重新获取验证码"
            else:
                ok = True

        if not ok:
            return None, why

        def fn(x):
            x["email_verified"] = True
            x["email_verified_at"] = now_iso()
            x["status"] = ST_ACTIVE if auto_activate else ST_PENDING
            if auto_activate:
                x["approved_at"] = x.get("approved_at") or now_iso()
                x["approved_by"] = "email"
                x["note"] = "邮箱 %s 已验证，自动启用" % (x.get("email") or "")
            else:
                x["note"] = "邮箱 %s 已验证，待管理员审核" % (x.get("email") or "")
            for k in ("verify_code_hash", "verify_code_exp", "verify_code_tries",
                      "verify_token_hash", "verify_token_exp"):
                x.pop(k, None)
        return self._mutate(uid, fn), ""

    # ---------------- 登录 / 令牌 ----------------
    def authenticate(self, username: str, password: str, ip: str = "") -> tuple[dict | None, str]:
        """返回 (user, 错误信息)。成功时 user 为原始记录（含口令字段，勿直接下发）。"""
        ok, wait = self.limiter.check(ip, username)
        if not ok:
            return None, f"尝试过于频繁，请 {wait} 秒后再试"
        u = self.get_by_username(username)
        if u is None or not verify_password(password, u):
            self.limiter.fail(ip, username)
            return None, "用户名或密码错误"
        st = u.get("status")
        if st == ST_UNVERIFIED:
            # 前端按「邮箱尚未验证」这几个字识别，换成别的话术前端就找不到验证入口了
            return None, "邮箱尚未验证，请先完成邮箱验证（可重发验证码）"
        if st == ST_PENDING:
            return None, "账号待管理员审核，请稍后再试"
        if st == ST_DISABLED:
            return None, "账号已被停用，请联系管理员"
        if st == ST_REJECTED:
            return None, "注册申请未通过审核"
        if st != ST_ACTIVE:
            return None, "账号状态异常，请联系管理员"
        self.limiter.clear(ip, username)
        with _LOCK:
            d = self._read()
            for x in d["users"]:
                if x.get("uid") == u.get("uid"):
                    x["last_login_at"] = now_iso()
                    x["login_count"] = int(x.get("login_count") or 0) + 1
                    u = x
                    break
            self._write(d)
        return u, ""

    def issue_token(self, user: dict, ttl_hours: int = TOKEN_TTL_HOURS) -> str:
        payload = {
            "uid": user.get("uid"),
            "role": user.get("role"),
            "iat": int(time.time()),
            "exp": int((datetime.now() + timedelta(hours=ttl_hours)).timestamp()),
            "jti": secrets.token_hex(8),
        }
        body = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig = _b64e(hmac.new(self._secret, b"v1." + body.encode("ascii"), hashlib.sha256).digest())
        return f"v1.{body}.{sig}"

    def verify_token(self, token: str) -> dict | None:
        """校验令牌并回查用户状态。返回用户原始记录或 None。"""
        uid = self.peek_token(token)
        if not uid:
            return None
        u = self.get(uid)
        # 令牌有效但用户已被停用/拒绝/删除 -> 立即失效
        if not u or u.get("status") != ST_ACTIVE:
            return None
        return u

    def peek_token(self, token: str) -> str:
        """只校验**签名与过期时间**，返回 uid（不检查账号状态）；无效返回 ""。

        给外壳用来区分「登录已过期」与「账号被停用 / 已删除」—— 两者对用户是
        完全不同的话术（该重新登录 vs 该找管理员），但都拒绝访问。
        """
        if not token or token.count(".") != 2:
            return ""
        ver, body, sig = token.split(".")
        if ver != "v1":
            return ""
        expect = _b64e(hmac.new(self._secret, f"v1.{body}".encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(expect, sig):
            return ""
        try:
            payload = json.loads(_b64d(body).decode("utf-8"))
        except Exception:
            return ""
        if int(payload.get("exp") or 0) < int(time.time()):
            return ""
        return str(payload.get("uid") or "")

    # ---------------- 管理操作 ----------------
    def _mutate(self, uid: str, fn) -> dict:
        with _LOCK:
            d = self._read()
            for u in d["users"]:
                if u.get("uid") == uid:
                    fn(u)
                    u["updated_at"] = now_iso()
                    self._write(d)
                    return u
            raise ValueError("用户不存在")

    def set_status(self, uid: str, status: str, actor: str = "") -> dict:
        if status not in VALID_STATUS:
            raise ValueError("status 非法")

        def fn(u):
            u["status"] = status
            if status == ST_ACTIVE and not u.get("approved_at"):
                u["approved_at"] = now_iso()
                u["approved_by"] = actor
        return self._mutate(uid, fn)

    def set_role(self, uid: str, role: str) -> dict:
        if not is_valid_role(role):
            raise ValueError(f"角色不存在：{role!r}")
        return self._mutate(uid, lambda u: u.__setitem__("role", role))

    def count_by_role(self, role: str) -> int:
        return len([u for u in self.raw_users() if u.get("role") == role])

    def uids_by_role(self, role: str) -> list[str]:
        return [u["uid"] for u in self.raw_users() if u.get("role") == role]

    def migrate_roles(self) -> list[str]:
        """把历史角色收敛到当前角色表：未知角色一律落到默认角色。

        涉及两种历史数据：
          · v1 单工具版的 `role: "user"` —— 语义等于现在的「分析员」；
          · 角色被删除后仍留着旧 role 的用户。
        幂等：没有需要改的就什么都不写。
        """
        changed = []
        with _LOCK:
            d = self._read()
            for u in d["users"]:
                cur = u.get("role") or ""
                if not is_valid_role(cur):
                    u["role"] = rbac.resolve(cur)
                    u["updated_at"] = now_iso()
                    changed.append(u.get("uid", ""))
            if changed:
                self._write(d)
        return changed

    def reset_password(self, uid: str, new_password: str) -> dict:
        u0 = self.get(uid)
        if not u0:
            raise ValueError("用户不存在")
        errs = password_problems(new_password, u0.get("username", ""),
                                 strict=(u0.get("role") == ROLE_ADMIN))
        if errs:
            raise ValueError("；".join(errs))
        ph, salt, it = hash_password(new_password)

        def fn(u):
            u["pwd_hash"], u["pwd_salt"], u["pwd_iter"] = ph, salt, it
        return self._mutate(uid, fn)

    def update_profile(self, uid: str, display_name: str | None = None,
                       email: str | None = None, note: str | None = None) -> dict:
        def fn(u):
            if display_name is not None:
                u["display_name"] = display_name
            if email is not None:
                u["email"] = email
            if note is not None:
                u["note"] = note
        return self._mutate(uid, fn)

    def delete_user(self, uid: str) -> dict:
        with _LOCK:
            d = self._read()
            for i, u in enumerate(d["users"]):
                if u.get("uid") == uid:
                    d["users"].pop(i)
                    self._write(d)
                    return u
            raise ValueError("用户不存在")

    # ---------------- 引导 ----------------
    def ensure_bootstrap_admin(self, username: str = "admin",
                               password: str = "") -> tuple[str, str]:
        """首次启动创建管理员。返回 (用户名, 初始密码)；已存在则返回 ("", "")。

        密码来源优先级：环境变量 CROSSRX_ADMIN_PASSWORD > 传入 password > 随机生成。
        随机密码只在控制台打印一次，请立即登录后修改。
        """
        if self.count(ROLE_ADMIN) > 0:
            return "", ""
        pwd = password or os.environ.get("CROSSRX_ADMIN_PASSWORD", "")
        generated = False
        if not pwd:
            pwd = "Crx-" + secrets.token_urlsafe(9)
            generated = True
        self.create_user(username, pwd, role=ROLE_ADMIN, status=ST_ACTIVE,
                         display_name="系统管理员", note="首次启动自动创建")
        return username, (pwd if generated else "(来自 CROSSRX_ADMIN_PASSWORD 环境变量)")

    # ---------------- 引导口令留档 ----------------

    BOOTSTRAP_NOTE = "_bootstrap_admin.txt"

    def bootstrap_note_path(self) -> str:
        return os.path.join(self.root, self.BOOTSTRAP_NOTE)

    def write_bootstrap_note(self, username: str, password: str) -> str:
        """把初始口令落到 data/_bootstrap_admin.txt。

        控制台输出一滚就找不回来了，留档是忘密码时唯一的兜底。
        该文件只含初始口令，管理员改密成功后自动删除；请勿提交到仓库。
        """
        p = self.bootstrap_note_path()
        txt = (
            "CrossRx 初始管理员账号（首次启动自动生成）\n"
            + "-" * 44 + "\n"
            + f"用户名　：{username}\n"
            + f"初始密码：{password}\n"
            + f"生成时间：{now_iso()}\n\n"
            + "登录后请立即改密（右上角「修改密码」）；改密成功后本文件会自动删除。\n"
            + "本文件含明文口令，请勿提交到代码仓库或对外分享。\n"
        )
        with _LOCK:
            with open(p, "w", encoding="utf-8") as f:
                f.write(txt)
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
        return p

    def clear_bootstrap_note(self) -> bool:
        """删除初始口令留档（管理员改密后调用）。返回是否真的删掉了。"""
        p = self.bootstrap_note_path()
        with _LOCK:
            if not os.path.exists(p):
                return False
            return safedel.delete_file_safe(p)


# ---------------------------------------------------------------- 工具


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def client_ip(request) -> str:
    """取真实来源 IP：优先反代头（公网部署常挂 Nginx）。"""
    try:
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return xff.split(",")[0].strip()
        return request.client.host if request.client else ""
    except Exception:
        return ""
