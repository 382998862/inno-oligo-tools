# -*- coding: utf-8 -*-
"""学习文档：内置 markdown（`tools/<tid>/guide.md`）+ 管理员在线编辑的 HTML 覆盖层。

为什么要覆盖层
--------------
内置文档随代码走：改工具参数就得改 `guide.md`，跟着部署一起上。但管理员想在线
改一段说明、补一句注意事项时，如果直接写回 `tools/`，**下次部署会被整目录覆盖**，
等于白改。所以在线编辑的内容一律落到 `data/guides/<tid>.html`：

    渲染优先级： data/guides/<tid>.html  >  tools/<tid>/guide.md

`data/` 属于运行环境，部署不覆盖；想回到官方内置版本，删掉覆盖文件即可
（接口 `DELETE /api/admin/guides/{tid}`，日志里记为「恢复内置文档」）。

为什么存 HTML 而不是 markdown
----------------------------
用户要的是**富文本所见即所得**：编辑时看到什么，发出去就是什么。markdown 往返转换
（HTML→md→HTML）一定会丢格式，表格和嵌套列表首当其冲。存 HTML 最直接。

代价是渲染端直接输出 HTML —— 所以**必须服务端清洗**（见 `sanitize_html`）：
只留白名单标签/属性，`<script>`、事件属性、`javascript:` 一律剔除。管理员可信，
但粘贴网页内容时带进来的东西不可信。
"""
from __future__ import annotations

import html as _html
import json
import os
import re
import time
from html.parser import HTMLParser

GUIDE_FILE = "guide.md"
MANIFEST_FILE = "tool.json"
MAX_BYTES = 300 * 1024

# 白名单：够写技术文档即可，不做排版自由发挥
ALLOWED = {
    "p", "div", "br", "h2", "h3", "h4",
    "ul", "ol", "li",
    "strong", "b", "em", "i", "u", "s", "code", "pre",
    "blockquote", "a", "hr",
    "table", "thead", "tbody", "tr", "th", "td",
}
VOID = {"br", "hr"}
DROP_WITH_CONTENT = {"script", "style", "iframe", "object", "embed", "noscript"}
ALLOWED_ATTR = {
    "a": {"href"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan"},
}
SAFE_HREF = re.compile(r"^(https?:|mailto:|#|/)")


class _Sanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[str] = []
        self.skip = 0

    # ---- 属性过滤
    def _attrs(self, tag: str, attrs) -> str:
        allow = ALLOWED_ATTR.get(tag) or set()
        parts = []
        for k, v in attrs:
            k = (k or "").lower()
            if k not in allow:
                continue
            v = (v or "").strip()
            if k == "href":
                if not SAFE_HREF.match(v):
                    continue
            elif k in ("colspan", "rowspan"):
                if not v.isdigit() or not (1 <= int(v) <= 50):
                    continue
            parts.append(' %s="%s"' % (k, _html.escape(v, quote=True)))
        return "".join(parts)

    # ---- 事件
    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in DROP_WITH_CONTENT:
            self.skip += 1
            return
        if self.skip or tag not in ALLOWED:
            return
        if tag in VOID:
            self.out.append("<%s>" % tag)
            return
        self.out.append("<%s%s>" % (tag, self._attrs(tag, attrs)))
        self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if tag in DROP_WITH_CONTENT or self.skip or tag not in ALLOWED:
            return
        if tag in VOID:
            self.out.append("<%s>" % tag)
        else:
            self.out.append("<%s%s></%s>" % (tag, self._attrs(tag, attrs), tag))

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in DROP_WITH_CONTENT:
            if self.skip:
                self.skip -= 1
            return
        if self.skip or tag in VOID or tag not in self.stack:
            return
        while self.stack:
            t = self.stack.pop()
            self.out.append("</%s>" % t)
            if t == tag:
                break

    def handle_data(self, data):
        if self.skip:
            return
        self.out.append(_html.escape(data, quote=False))


def sanitize_html(raw: str) -> str:
    """把任意 HTML 洗成白名单子集。解析失败时退化为纯文本，绝不原样透传。"""
    s = str(raw or "")
    if len(s.encode("utf-8", "ignore")) > MAX_BYTES:
        s = s.encode("utf-8", "ignore")[:MAX_BYTES].decode("utf-8", "ignore")
    p = _Sanitizer()
    try:
        p.feed(s)
        p.close()
    except Exception:  # noqa: BLE001 - 解析器异常时宁可给纯文本
        return "<p>%s</p>" % _html.escape(re.sub(r"<[^>]+>", "", s), quote=False)
    while p.stack:
        p.out.append("</%s>" % p.stack.pop())
    return "".join(p.out).strip()


_TAG_RE = re.compile(r"<[^>]+>")
_H23_RE = re.compile(r"<h([23])[^>]*>(.*?)</h\1>", re.S | re.I)
_BLOCK = re.compile(r"</(p|div|li|h[1-6]|tr|pre|blockquote)>", re.I)


def html_sections(s: str) -> list[str]:
    out = []
    for m in _H23_RE.finditer(s):
        txt = _html.unescape(_TAG_RE.sub("", m.group(2))).strip()
        if txt:
            out.append(txt)
    return out


def html_text(s: str) -> str:
    """粗略取纯文本（用于摘要与搜索），保留段落间空格。"""
    t = _BLOCK.sub(" ", s or "")
    t = _TAG_RE.sub("", t)
    return re.sub(r"\s+", " ", _html.unescape(t)).strip()


class GuideStore:
    def __init__(self, tools_dir: str, data_dir: str | None = None) -> None:
        self.tools_dir = tools_dir
        # 覆盖层目录：默认放在 data/guides，部署不会覆盖
        self.overlay_dir = os.path.join(data_dir, "guides") if data_dir else ""
        self._cache: dict[str, tuple] = {}

    # ------------------------------------------------------------ 内部
    def _manifest(self, tid: str) -> dict:
        p = os.path.join(self.tools_dir, tid, MANIFEST_FILE)
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:  # noqa: BLE001 - 清单坏了也不该让文档页 500
            return {}

    def _overlay_path(self, tid: str) -> str:
        return os.path.join(self.overlay_dir, tid + ".html") if self.overlay_dir else ""

    def _read(self, tid: str) -> dict | None:
        """返回 {kind: 'html'|'md', ...}；两者都没有则 None。"""
        man = self._manifest(tid)
        base = {
            "tid": tid,
            "name": str(man.get("short_name") or man.get("name") or tid),
            "full_name": str(man.get("name") or tid),
            "icon": str(man.get("icon") or "🧩"),
            "version": str(man.get("version") or ""),
            "summary": str(man.get("description") or ""),
            "tags": [str(x) for x in (man.get("tags") or [])][:8],
        }

        # 1) 在线编辑过的版本优先
        ov = self._overlay_path(tid)
        if ov:
            try:
                st = os.stat(ov)
                key = ("html", st.st_mtime, st.st_size)
                hit = self._cache.get(tid)
                if hit and hit[0] == key:
                    return hit[1]
                with open(ov, "r", encoding="utf-8", errors="replace") as f:
                    body = f.read(MAX_BYTES)
                doc = {**base, "kind": "html", "html": body, "markdown": "",
                       "custom": True, "sections": html_sections(body),
                       "chars": len(re.sub(r"\s", "", html_text(body))),
                       "updated_at": time.strftime("%Y-%m-%d", time.localtime(st.st_mtime))}
                self._cache[tid] = (key, doc)
                return doc
            except FileNotFoundError:
                pass
            except Exception:  # noqa: BLE001 - 覆盖文件坏了就退回内置
                pass

        # 2) 内置 markdown
        path = os.path.join(self.tools_dir, tid, GUIDE_FILE)
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = ("md", st.st_mtime, st.st_size)
        hit = self._cache.get(tid)
        if hit and hit[0] == key:
            return hit[1]
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                md = f.read(MAX_BYTES)
        except Exception:  # noqa: BLE001
            return None
        doc = {**base, "kind": "md", "markdown": md, "html": "",
               "custom": False,
               "sections": [m.group(1).strip() for m in re.finditer(r"^##\s+(.+)$", md, re.M)],
               "chars": len(re.sub(r"\s", "", md)),
               "updated_at": time.strftime("%Y-%m-%d", time.localtime(st.st_mtime))}
        self._cache[tid] = (key, doc)
        return doc

    # ------------------------------------------------------------ 对外
    def scan(self) -> list[dict]:
        out: list[dict] = []
        try:
            names = sorted(os.listdir(self.tools_dir))
        except OSError:
            return out
        for tid in names:
            if tid.startswith((".", "_")):
                continue
            if not os.path.isdir(os.path.join(self.tools_dir, tid)):
                continue
            doc = self._read(tid)
            if not doc:
                continue
            out.append({k: doc[k] for k in ("tid", "name", "full_name", "icon", "summary",
                                            "version", "tags", "chars", "sections",
                                            "updated_at", "custom")})
        return out

    def get(self, tid: str) -> dict | None:
        if not re.match(r"^[A-Za-z0-9_-]+$", tid or ""):
            return None
        return self._read(tid)

    def builtin_exists(self, tid: str) -> bool:
        return os.path.isfile(os.path.join(self.tools_dir, tid, GUIDE_FILE))

    # ------------------------------------------------------------ 写（仅管理员）
    def save(self, tid: str, raw_html: str) -> dict:
        if not re.match(r"^[A-Za-z0-9_-]+$", tid or ""):
            raise ValueError("工具 ID 非法")
        if not os.path.isdir(os.path.join(self.tools_dir, tid)):
            raise ValueError("工具不存在：%s" % tid)
        if not self.overlay_dir:
            raise ValueError("未配置文档覆盖目录")
        clean = sanitize_html(raw_html)
        if not html_text(clean).strip():
            raise ValueError("文档内容不能为空")
        os.makedirs(self.overlay_dir, exist_ok=True)
        path = self._overlay_path(tid)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(clean)
        os.replace(tmp, path)
        self._cache.pop(tid, None)
        doc = self._read(tid) or {}
        return {"tid": tid, "chars": doc.get("chars") or 0,
                "sections": doc.get("sections") or [], "updated_at": doc.get("updated_at")}

    def reset(self, tid: str) -> dict:
        if not re.match(r"^[A-Za-z0-9_-]+$", tid or ""):
            raise ValueError("工具 ID 非法")
        path = self._overlay_path(tid)
        removed = False
        if path and os.path.exists(path):
            os.remove(path)
            removed = True
        self._cache.pop(tid, None)
        return {"tid": tid, "removed": removed, "builtin": self.builtin_exists(tid)}
