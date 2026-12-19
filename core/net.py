# -*- coding: utf-8 -*-
"""统一 HTTPS 连接与受限下载。

默认开启证书校验；个别部署环境若真的撞上证书链问题，可把配置项
`insecure_tls` 打开，退回旧行为（关闭校验），日志会提示风险。
"""
import json
import re
import ssl
import threading
import urllib.parse
import urllib.request

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 只允许从这些域下载（官方接口、微信二维码、微信/QQ 头像、OSS 文件）。
# 用正则而不是后缀字符串：避免 evil.aliyuncs.com 这类伪装域被放行。
_ALLOWED_HOST_PATTERNS = (
    r"(?:.+\.)?shenghuayule\.com",
    r"(?:.+\.)?weixin\.qq\.com",
    r"(?:.+\.)?qlogo\.cn",
    r"(?:.+\.)?qpic\.cn",
    r"[a-z0-9-]+\.oss-cn-[a-z0-9-]+\.aliyuncs\.com",
    r"[a-z0-9-]+\.cos\.[a-z0-9-]+\.myqcloud\.com",
)
_ALLOWED_HOST_RE = re.compile(
    "(?:" + "|".join("(?:%s)" % p for p in _ALLOWED_HOST_PATTERNS) + ")"
)

_VERIFY = True

# API 响应体上限：正常接口几十到几百 KB，2MB 足够，超了直接断
MAX_API_BYTES = 2 << 20


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """重定向时重新过一遍白名单。

    默认的 HTTPRedirectHandler 会静默跟随 301/302，而 host_allowed() 只在
    发起前查一次——白名单主机 302 到任意地址都会被放行。这里每一跳都重查，
    并禁止 https 降级成 http。

    只在真的发生重定向时才介入，正常请求零开销。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not host_allowed(newurl):
            raise ValueError("重定向目标不在白名单：%s" % newurl[:80])
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = None


def set_verify_tls(verify):
    global _VERIFY
    _VERIFY = bool(verify)


def ctx():
    """返回 SSLContext；关闭校验时等价于插件旧行为。"""
    c = ssl.create_default_context()
    if not _VERIFY:
        c.check_hostname = False
        c.verify_mode = ssl.CERT_NONE
    return c


# opener 缓存：建一次反复用，避免每个请求都重新组装 handler 链。
# 缓存要跟 `_VERIFY` 绑定——只按「有没有缓存」判断的话，切换 insecure_tls
# 之后仍旧命中旧 opener，context 会静默留在上一个状态。
#
# **必须按线程缓存**（2026-12-20 修）：OpenerDirector 不是线程安全的，
# 并发 open 会互相踩 handler 状态，实测多线程批量查昵称时全部失败、
# 串行调用却正常。线程池里的线程固定复用，每个线程建一个开销可忽略。
_opener_tls = threading.local()


def _opener():
    """取（必要时重建）带白名单重定向校验的 opener，每个线程一份。"""
    op = getattr(_opener_tls, "opener", None)
    if op is None or getattr(_opener_tls, "verify", None) != _VERIFY:
        op = urllib.request.build_opener(
            _GuardedRedirectHandler,
            urllib.request.HTTPSHandler(context=ctx()),
        )
        _opener_tls.opener = op
        _opener_tls.verify = _VERIFY
    return op


def urlopen(req, timeout=30, context=None):
    # context 只能通过 HTTPSHandler 传进去，OpenerDirector.open 不认这个参数。
    # build_opener 会按类型匹配把默认的 HTTPSHandler / HTTPRedirectHandler
    # 换成我们这两个，所以 context 不会被静默丢弃。
    if context is not None:
        # 调用方显式指定 context 时不能走缓存（少见，但要留这个口子）
        opener = urllib.request.build_opener(
            _GuardedRedirectHandler,
            urllib.request.HTTPSHandler(context=context),
        )
        return opener.open(req, timeout=timeout)
    return _opener().open(req, timeout=timeout)


def read_json_body(resp, max_bytes=MAX_API_BYTES):
    """读响应体并解析 JSON，超限即停。

    read(n) 一次拿够 n 字节就返回，不多读——和裸 read() 一样快，
    但上游返回异常大响应时不会把内存吃满。
    """
    raw = resp.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("响应体超过上限 %d KB" % (max_bytes // 1024))
    return json.loads(raw.decode("utf-8", "replace"))


def host_allowed(url):
    """只放行 https + 白名单域名，挡住 file://、内网地址与伪装子域。"""
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if p.scheme != "https" or not p.hostname:
        return False
    return bool(_ALLOWED_HOST_RE.fullmatch(p.hostname.lower()))


def _encode(url):
    """路径里的空格等字符做百分号编码，但保留 +（OSS 的 key 里 + 是字面量）。"""
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit(
        (
            p.scheme,
            p.netloc,
            urllib.parse.quote(p.path, safe="/%+"),
            p.query,
            p.fragment,
        )
    )


def download(url, max_bytes=8 << 20, timeout=30, headers=None):
    """下载到内存；超限或非白名单抛 ValueError。"""
    if not host_allowed(url):
        raise ValueError("不支持的下载地址：%s" % url[:80])
    req = urllib.request.Request(_encode(url), headers=headers or {"User-Agent": UA})
    with urlopen(req, timeout=timeout) as r:
        data = r.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("文件超过上限 %d MB" % (max_bytes // 1024 // 1024))
    return data


def download_file(url, dest, max_bytes=64 << 20, timeout=60, headers=None):
    """流式下载到本地文件，返回字节数；超限或非白名单抛 ValueError。"""
    if not host_allowed(url):
        raise ValueError("不支持的下载地址：%s" % url[:80])
    req = urllib.request.Request(_encode(url), headers=headers or {"User-Agent": UA})
    total = 0
    with urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("文件超过上限 %d MB" % (max_bytes // 1024 // 1024))
            f.write(chunk)
    return total
