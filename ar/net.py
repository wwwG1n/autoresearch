"""启动各家模型的命令时，默认走这台电脑的系统代理，不直连。

命令行工具只认环境变量，不会自己去读系统设置；从桌面客户端里启动时往往没有这些变量，所以由框架读出来传给它们。"""
from __future__ import annotations

import os
import socket
import urllib.parse
import urllib.request

LOCAL = ("localhost", "127.0.0.1", "::1")


def _system() -> dict:
    """系统设置里的代理：Windows 看注册表，Mac 看网络设置；别的系统没有统一的地方，只看环境变量。"""
    f = getattr(urllib.request, "getproxies_registry", None) or getattr(urllib.request, "getproxies_macosx_sysconf", None)
    try:
        return f() if f else {}
    except (OSError, ValueError):
        return {}


def proxies() -> dict:
    """{"http": 地址, "https": 地址}，没有就是空的。环境变量里写明了的优先（那是用户专门指定的），缺的用系统设置补。"""
    found = {**_system(), **urllib.request.getproxies_environment()}
    http, https = found.get("http"), found.get("https")
    return {k: v for k, v in (("http", http or https), ("https", https or http)) if v}


def proxy_vars() -> dict:
    """要交给子进程的环境变量。访问本机的不走代理。"""
    p = proxies()
    if not p:
        return {}
    skip = [x.strip() for x in (os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "").split(",") if x.strip()]
    out = {"HTTP_PROXY": p["http"], "HTTPS_PROXY": p["https"], "NO_PROXY": ",".join(skip + [x for x in LOCAL if x not in skip])}
    return out if os.name == "nt" else {**out, **{k.lower(): v for k, v in out.items()}}     # Windows 的变量名不分大小写


def env(**more) -> dict:
    return {**os.environ, **proxy_vars(), **more}


def check(connect=socket.create_connection) -> tuple[bool, str]:
    """(正常, 说明)。只看代理端口开没开，不访问外网。"""
    url = proxies().get("https")
    if not url:
        return False, "没有检测到系统代理，调用模型时会直接连。平时要靠代理才能用的，请先打开代理软件的「系统代理」（只开了 SOCKS 或自动配置脚本的认不出来）"
    u = urllib.parse.urlsplit(url if "://" in url else "http://" + url)
    where = f"{u.hostname}:{u.port or 80}"                    # 不显示地址里可能带的账号密码
    try:
        connect((u.hostname, u.port or 80), 3).close()
    except (OSError, ValueError):
        return False, f"系统代理 {where} 连不上，代理软件可能没开；这时调用模型会失败"
    return True, f"{where}，调用各家模型都走它"
