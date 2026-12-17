# -*- coding: utf-8 -*-
"""engine.mailer — 注册验证邮件的 SMTP 发送与配置。

配置落盘：`data/mail.json`（管理员在「设置 → 邮箱服务」里填，密码只在服务端）

    {
      "enabled": true,
      "host": "smtp.exmail.qq.com",
      "port": 465,
      "secure": "ssl",              # ssl | starttls | none
      "user": "no-reply@example.com",
      "password": "授权码",
      "from_addr": "",              # 留空则用 user
      "from_name": "英诺唯真生信工具平台",
      "verify_tls": true,           # 自签名证书的内网 SMTP 可关掉
      "auto_activate": true         # 邮箱验证通过后直接启用账号（false = 仍需管理员审核）
    }

**环境变量优先于配置文件**，部署时不必把授权码写进数据目录：
    CROSSRX_SMTP_HOST / CROSSRX_SMTP_PORT / CROSSRX_SMTP_SECURE
    CROSSRX_SMTP_USER / CROSSRX_SMTP_PASS / CROSSRX_SMTP_FROM
    CROSSRX_MAIL_FROM_NAME / CROSSRX_MAIL_AUTO_ACTIVATE
    CROSSRX_MAIL_DEV=1   开发模式：**不真的发信**，把验证码直接回给调用方（仅本机调试）

为什么用标准库 smtplib：注册验证是低频动作，为它引第三方依赖不值当；
纯文本 + 简单 HTML 双段邮件也够用，不依赖模板引擎。

安全约定
--------
* `public_view()` 永远不返回密码，只告诉前端"是否已设置"。
* 配置文件写盘用「临时文件 + os.replace」，并尽量 chmod 600 —— 里面有授权码。
* 错误信息对外只说"认证失败 / 连接失败"，不把服务器原始报错抛给注册用户，
  但会把细节写进服务端日志，便于管理员排查。
"""
from __future__ import annotations

import json
import os
import re
import smtplib
import ssl
from email.header import Header
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

DEFAULTS = {
    "enabled": False,
    "host": "",
    "port": 465,
    "secure": "ssl",
    "user": "",
    "password": "",
    "from_addr": "",
    "from_name": "英诺唯真生信工具平台",
    "verify_tls": True,
    "auto_activate": True,
    # 反馈/建议的接收邮箱，可多个（逗号分隔）。留空 = 发给管理员账号邮箱，再兜底用发件人。
    "feedback_to": "",
}

SECURE_MODES = ("ssl", "starttls", "none")
DEFAULT_PORTS = {"ssl": 465, "starttls": 587, "none": 25}
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")


class MailError(Exception):
    """发信失败（连接 / 认证 / 收件人被拒等），消息可直接展示给管理员。"""


def valid_email(addr: str) -> bool:
    return bool(EMAIL_RE.match((addr or "").strip()))


def _env_bool(name: str) -> bool | None:
    v = os.environ.get(name)
    if v is None or v == "":
        return None
    return v.strip().lower() in ("1", "true", "yes", "on")


class Mailer:
    def __init__(self, root: str):
        self.root = root
        self.path = os.path.join(root, "mail.json")
        os.makedirs(root, exist_ok=True)

    # ---------------- 配置 ----------------
    def _file_cfg(self) -> dict:
        if not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def cfg(self) -> dict:
        """文件配置 + 环境变量覆盖后的**生效配置**。"""
        c = dict(DEFAULTS)
        c.update({k: v for k, v in self._file_cfg().items() if k in DEFAULTS})

        env_map = {
            "host": "CROSSRX_SMTP_HOST", "user": "CROSSRX_SMTP_USER",
            "password": "CROSSRX_SMTP_PASS", "from_name": "CROSSRX_MAIL_FROM_NAME",
        }
        for k, env in env_map.items():
            v = os.environ.get(env)
            if v:
                c[k] = v
        v = os.environ.get("CROSSRX_SMTP_PORT")
        if v and v.isdigit():
            c["port"] = int(v)
        v = os.environ.get("CROSSRX_SMTP_SECURE")
        if v in SECURE_MODES:
            c["secure"] = v
        v = os.environ.get("CROSSRX_FEEDBACK_TO")
        if v:
            c["feedback_to"] = v
        v = os.environ.get("CROSSRX_SMTP_FROM")
        if v:
            c["from_addr"] = v
        b = _env_bool("CROSSRX_MAIL_AUTO_ACTIVATE")
        if b is not None:
            c["auto_activate"] = b
        if os.environ.get("CROSSRX_SMTP_HOST"):
            c["enabled"] = True          # 有环境变量就视为启用，避免漏勾
        if not c.get("from_addr"):
            c["from_addr"] = c.get("user") or ""
        try:
            c["port"] = int(c.get("port") or DEFAULT_PORTS.get(c["secure"], 465))
        except (TypeError, ValueError):
            c["port"] = DEFAULT_PORTS.get(c["secure"], 465)
        if c.get("secure") not in SECURE_MODES:
            c["secure"] = "ssl"
        c["verify_tls"] = bool(c.get("verify_tls", True))
        c["auto_activate"] = bool(c.get("auto_activate", True))
        c["enabled"] = bool(c.get("enabled"))
        return c

    def save(self, patch: dict) -> dict:
        """保存配置。只接受白名单字段；password 传空字符串表示"不改"。"""
        cur = self.cfg()
        allow = ("enabled", "host", "port", "secure", "user", "password",
                 "from_addr", "from_name", "verify_tls", "auto_activate", "feedback_to")
        for k in allow:
            if k not in patch:
                continue
            v = patch[k]
            if k == "password" and v == "":
                continue                      # 前端留空 = 保持原授权码
            if k in ("enabled", "verify_tls", "auto_activate"):
                cur[k] = bool(v)
            elif k == "port":
                try:
                    cur[k] = int(v)
                except (TypeError, ValueError):
                    raise ValueError("端口必须是数字")
            else:
                cur[k] = str(v or "").strip()

        if cur["enabled"]:
            if not cur["host"]:
                raise ValueError("启用邮箱服务前请填写 SMTP 服务器地址")
            if not (1 <= int(cur["port"]) <= 65535):
                raise ValueError("端口需在 1–65535 之间")
            if not valid_email(cur["from_addr"]):
                raise ValueError("发件人地址不是有效邮箱（留空时会用 SMTP 账号，请确认账号也是邮箱）")
        if cur["secure"] not in SECURE_MODES:
            raise ValueError("加密方式只能是 ssl / starttls / none")
        if cur.get("feedback_to"):
            bad = [x.strip() for x in cur["feedback_to"].replace(";", ",").split(",")
                   if x.strip() and not valid_email(x.strip())]
            if bad:
                raise ValueError("反馈接收邮箱里有不合法的地址：%s" % "、".join(bad))

        out = {k: cur[k] for k in DEFAULTS}
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return out

    def public_view(self) -> dict:
        """给前端的视图：不含密码，只说明是否已设置。"""
        c = self.cfg()
        return {
            "enabled": c["enabled"], "host": c["host"], "port": c["port"],
            "secure": c["secure"], "user": c["user"],
            "from_addr": c["from_addr"], "from_name": c["from_name"],
            "verify_tls": c["verify_tls"], "auto_activate": c["auto_activate"],
            "feedback_to": c["feedback_to"],
            "password_set": bool(c.get("password")),
            "dev": self.dev_mode(),
            "ready": self.ready(),
            "hint": self.hint(),
        }

    def hint(self) -> str:
        """一句人话，告诉管理员现在能不能发信、还差什么。"""
        if self.dev_mode():
            return "开发模式：不会真的发信，验证码直接显示在页面上（仅限本机调试）"
        c = self.cfg()
        if not c["enabled"]:
            return "未启用：注册会提示「邮箱服务未配置」"
        miss = []
        if not c["host"]:
            miss.append("SMTP 服务器")
        if not valid_email(c["from_addr"]):
            miss.append("发件人地址")
        # 内网 SMTP 常常允许匿名投递，所以「没填账号」不算缺项；
        # 填了账号却没填授权码才是真的发不出去。
        if c["user"] and not c["password"]:
            miss.append("授权码")
        if miss:
            return "还不能发信，请补充：" + "、".join(miss)
        return "已就绪：验证邮件将从 %s 发出" % c["from_addr"]

    def dev_mode(self) -> bool:
        return bool(os.environ.get("CROSSRX_MAIL_DEV"))

    def ready(self) -> bool:
        if self.dev_mode():
            return True
        c = self.cfg()
        return bool(c["enabled"] and c["host"] and valid_email(c["from_addr"])
                    and (not c["user"] or c["password"]))

    # ---------------- 发送 ----------------
    def _smtp(self, c: dict):
        ctx = ssl.create_default_context()
        if not c["verify_tls"]:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        timeout = 20
        if c["secure"] == "ssl":
            s = smtplib.SMTP_SSL(c["host"], c["port"], timeout=timeout, context=ctx)
        else:
            s = smtplib.SMTP(c["host"], c["port"], timeout=timeout)
            s.ehlo()
            if c["secure"] == "starttls":
                s.starttls(context=ctx)
                s.ehlo()
        if c["user"]:
            s.login(c["user"], c["password"])
        return s

    def send(self, to: str, subject: str, text: str, html: str = "") -> dict:
        """发一封邮件。返回 {"mode": "smtp"|"dev"}；失败抛 MailError。"""
        to = (to or "").strip()
        if not valid_email(to):
            raise MailError("收件人邮箱格式不对：%s" % (to or "（空）"))
        if self.dev_mode():
            print("[邮件·开发模式] to=%s subject=%s\n%s" % (to, subject, text))
            return {"mode": "dev"}

        c = self.cfg()
        if not self.ready():
            raise MailError(self.hint())

        msg = EmailMessage()
        # 用 EmailMessage 的默认 policy 时，头字段直接赋 str 即可，
        # 中文由库自动做 RFC 2047 编码；手工塞 Header 对象反而会抛
        # TypeError: 'Header' object is not subscriptable。
        msg["Subject"] = subject
        msg["From"] = formataddr((c["from_name"] or "", c["from_addr"]))
        msg["To"] = to
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=(c["from_addr"].split("@")[-1] or "localhost"))
        msg.set_content(text, charset="utf-8")
        if html:
            msg.add_alternative(html, subtype="html", charset="utf-8")

        try:
            s = self._smtp(c)
            try:
                s.send_message(msg)
            finally:
                try:
                    s.quit()
                except Exception:
                    pass
        except smtplib.SMTPAuthenticationError as e:
            raise MailError("邮箱服务认证失败，请检查 SMTP 账号与授权码（不是登录密码）") from e
        except smtplib.SMTPRecipientsRefused as e:
            raise MailError("收件人被邮件服务器拒绝：%s" % to) from e
        except (smtplib.SMTPException, ssl.SSLError, OSError) as e:
            raise MailError("连接邮件服务器失败：%s" % str(e)[:160]) from e
        return {"mode": "smtp"}

    # ---------------- 业务模板 ----------------
    def send_verify(self, to: str, username: str, code: str, link: str,
                    ttl_min: int = 30) -> dict:
        site = self.cfg()["from_name"] or "英诺唯真生信工具平台"
        subject = "【%s】注册验证码：%s" % (site, code)
        text = (
            "%s 注册验证\n"
            "--------------------------------\n"
            "账号：%s\n"
            "验证码：%s（%d 分钟内有效）\n\n"
            "方式一：回到注册页面输入上面的验证码。\n"
            "方式二：直接点开下面的链接完成验证：\n%s\n\n"
            "验证通过后即可用该账号登录。\n"
            "如果这不是你本人的操作，请忽略本邮件，账号不会启用。\n"
        ) % (site, username, code, ttl_min, link)
        html = """\
<div style="font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;
            max-width:520px;margin:0 auto;padding:28px 24px;color:#1a2233">
  <div style="font-size:13px;color:#7b8798;letter-spacing:.08em">%s</div>
  <h2 style="margin:10px 0 18px;font-size:20px">注册验证</h2>
  <p style="line-height:1.8;color:#41506b">账号 <b>%s</b> 正在注册，请在 <b>%d 分钟</b>内完成验证：</p>
  <div style="margin:18px 0;padding:16px;text-align:center;background:#f2f7ff;
              border:1px solid #dbe8ff;border-radius:12px">
    <div style="font-size:12px;color:#7b8798;margin-bottom:6px">验证码</div>
    <div style="font:700 30px/1.2 ui-monospace,Consolas,monospace;
                letter-spacing:.32em;color:#1557d6">%s</div>
  </div>
  <p style="margin:20px 0 8px;color:#41506b">或直接点下面的按钮完成验证：</p>
  <p style="margin:0 0 20px">
    <a href="%s" style="display:inline-block;padding:11px 22px;background:#1557d6;
       color:#fff;text-decoration:none;border-radius:10px;font-size:14px">一键验证并登录</a>
  </p>
  <p style="font-size:12px;color:#8a94a6;line-height:1.8">
    按钮点不开时，把下面这条链接复制到浏览器：<br>
    <span style="word-break:break-all;color:#41506b">%s</span>
  </p>
  <p style="font-size:12px;color:#8a94a6;margin-top:18px">
    如果这不是你本人的操作，请忽略本邮件，账号不会启用。
  </p>
</div>""" % (site, username, ttl_min, code, link, link)
        return self.send(to, subject, text, html)

    def send_test(self, to: str) -> dict:
        site = self.cfg()["from_name"] or "英诺唯真生信工具平台"
        text = ("这是一封测试邮件，说明 %s 的 SMTP 配置可用。\n"
                "收到它就可以去注册页/登录页试真实流程了。\n" % site)
        html = ("<p style=\"font-family:sans-serif\">这是一封测试邮件，说明 <b>%s</b> "
                "的 SMTP 配置可用。</p>" % site)
        return self.send(to, "【%s】邮箱服务测试" % site, text, html)
