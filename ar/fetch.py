"""ar fetch <网址>：只读地打开一个公开网页，打印正文。给没有打开网页工具的 agent（Gemini 命令行）用。

只发 GET，不带任何个人信息；拒绝本机和内网地址（跳转后的地址也查）。"""
from __future__ import annotations

import html
import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

from .common import ARError

MAX_BYTES, MAX_CHARS = 8_000_000, 60_000


def check(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    if u.scheme not in {"http", "https"} or not u.hostname or u.username:
        raise ARError("只能打开 http / https 的公开网页")
    try:
        addrs = {i[4][0] for i in socket.getaddrinfo(u.hostname, None)}
    except OSError as e:
        raise ARError(f"网址解析不了：{e}")
    if urllib.request.getproxies().get(u.scheme) is None and any(not ipaddress.ip_address(a.split("%")[0]).is_global for a in addrs) \
            or u.hostname == "localhost" or _literal_private(u.hostname):
        raise ARError("不能访问本机或内网地址")
    return url


def _literal_private(host: str) -> bool:
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, check(newurl))


def text_of(page: str) -> str:
    page = re.sub(r"(?is)<(script|style|noscript|svg|head)\b.*?</\1>|<!--.*?-->", " ", page)
    page = re.sub(r"(?i)</?(p|div|br|li|tr|h[1-6]|section|table|dt|dd)\b[^>]*>", "\n", page)
    page = html.unescape(re.sub(r"<[^>]+>", " ", page))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t\xa0]+", " ", page)).strip()


def fetch(url: str) -> str:
    op = urllib.request.build_opener(_Redirect)
    req = urllib.request.Request(check(url), headers={"User-Agent": "Mozilla/5.0 (compatible; research-reader)"})
    try:
        with op.open(req, timeout=40) as r:
            kind, data, final = r.headers.get_content_type(), r.read(MAX_BYTES), r.geturl()
            cs = r.headers.get_content_charset() or "utf-8"
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ARError(f"打不开：{e}")
    if not (kind.startswith("text/") or kind.endswith(("json", "xml"))):
        raise ARError(f"这是 {kind}，不是网页。arXiv 论文请改开 https://arxiv.org/html/<编号> 或 /abs/<编号>")
    t = data.decode(cs, "replace")
    t = text_of(t) if "html" in kind else t
    return f"网址：{final}\n\n{t[:MAX_CHARS]}" + ("\n\n（太长，后面截断了）" if len(t) > MAX_CHARS else "")


def _cmd(a):
    print(fetch(a.url))


def register(sub):
    s = sub.add_parser("fetch", help="只读打开一个公开网页，打印正文")
    s.add_argument("url")
    s.set_defaults(func=_cmd)
