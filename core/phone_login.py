# -*- coding: utf-8 -*-
"""舞立方官方接口 —— 手机号登录（图形验证码 → 短信验证码 → token）。

流程（2026-12-21 实测）：

  1. GET  /Dance/api/Common/GetGraphCode?phone=<11位>
        -> base64 编码的 GIF（62x21），字符集是十六进制 `0-9a-f`、固定 5 位
  2. GET  /Dance/api/Common/GetSMSCode?phone=<>&graphCode=<>
        -> 200 空 body = 已发送；400 {"Message":"验证码错误"} = 图形码不对（**不会发短信**）
  3. POST /Dance/token (form)
        -> {access_token, userId, ...}

第 3 步的参数形状没能靠逆向完全钉死（APP 的 bundle 里只有 `username` /
`smsCode` / `phone` 这几个键，`grant_type` 之类不在其中），所以这里把
两种形状都试一遍，谁能换到 token 就用谁。

与二维码登录的区别：二维码登录只要发起者有个微信号扫码，手机号登录要
玩家自己的手机号收短信。两者产出的 token 一样用。
"""
import base64
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import net

BASE = "https://dancedemo.shenghuayule.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 图形验证码的字符集与长度（80 张采样确认：只有 0-9 和 a-f，固定 5 位）
GRAPH_CHARSET = "0123456789abcdef"
GRAPH_LEN = 5

# 号码一律不外露：回显文案、异常文本、日志都过 scrub。
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")


def scrub(text):
    """把文本里的 11 位号码抹成 `[号码]`；连打码形式都不给。"""
    return _PHONE_RE.sub("[号码]", str(text or ""))


# 直接回复验证码：图形码是十六进制串，短信码是纯数字。两个共用一个回复入口，
# 靠登录状态判断当前等的是哪一种。
_QUICK_GRAPH_RE = re.compile(r"[0-9a-fA-F]{4,8}")
_QUICK_SMS_RE = re.compile(r"\d{4,8}")


def strip_code_prefix(text):
    """去掉直接回复时可能带上的命令斜杠与首尾空白。"""
    text = str(text or "").strip()
    if text[:1] in ("/", "／"):
        text = text[1:].lstrip()
    return text


def quick_code_stage(state, text):
    """登录等待中，这条消息能不能当验证码直接吃下。

    返回 ``"graph"`` / ``"sms"`` / ``""``（不认领）。``/图形验证码``、
    ``/短信验证码`` 两条指令保留着，这里只是多给一个省掉指令名的入口，
    所以认领范围刻意收窄：

    - 整条消息必须就是验证码本身，带空格或夹别的字一律不认，
      免得把 ``/mydc`` 这类指令吃掉；
    - 图形码只认十六进制串，短信码只认纯数字；
    - 已发短信（``sms_deadline`` 有值）时只认短信码，没发过才认图形码。
    """
    if not state:
        return ""
    code = strip_code_prefix(text)
    if not code or any(ch.isspace() for ch in code):
        return ""
    if state.get("sms_deadline"):
        return "sms" if _QUICK_SMS_RE.fullmatch(code) else ""
    return "graph" if _QUICK_GRAPH_RE.fullmatch(code) else ""


def _http(url, data=None, timeout=25):
    headers = {"User-Agent": UA}
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with net.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(net.MAX_API_BYTES + 1)
    except urllib.error.HTTPError as e:
        return e.code, e.read(net.MAX_API_BYTES + 1)
    except Exception as e:  # noqa: BLE001
        # 异常文本可能带出请求 URL（里面有手机号），先抹一遍再交出去
        return 0, scrub("%s: %s" % (type(e).__name__, e)).encode()


def _message(raw):
    """把服务端的 {"Message": "..."} 摘出来，拿不到就给原文前 120 字。"""
    hints = {
        "invalid_grant": "短信验证码不对或已过期",
        "unsupported_grant_type": "登录参数不被接受",
        # 实测：client_credentials 下 client_id 必须是服务端「登记过」的
        # （二维码 ID / 微信 openid / 手机号）。手机号没登记多半是这个号
        # 没在舞立方绑过账号，不是参数写法的问题。
        "unauthorized_client": "这个手机号没有被认可为登录凭证"
                              "（多半是还没在舞立方绑定账号）",
    }
    try:
        d = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(d, dict):
            for k in ("Message", "message", "error_description", "error"):
                v = d.get(k)
                if v:
                    return scrub(hints.get(str(v), str(v)))
    except ValueError:
        pass
    return scrub(raw.decode("utf-8", "replace")[:120].strip()) or "服务端未返回原因"


def valid_phone(phone):
    """大陆 11 位手机号。只做形状校验，真实性交给服务端。"""
    s = str(phone or "").strip()
    return s.isdigit() and len(s) == 11 and s[0] == "1"


def mask_phone(phone):
    """日志/文案里用的脱敏形式：138****8000。"""
    s = str(phone or "")
    return s[:3] + "****" + s[-4:] if valid_phone(s) else "***"


def request_graph(phone):
    """取图形验证码，返回 GIF 字节。"""
    if not valid_phone(phone):
        raise RuntimeError("手机号格式不对，要 11 位大陆手机号")
    st, raw = _http(
        BASE + "/Dance/api/Common/GetGraphCode?phone=" + urllib.parse.quote(str(phone))
    )
    if st != 200:
        raise RuntimeError("获取图形验证码失败：%s" % _message(raw))
    try:
        b64 = json.loads(raw.decode("utf-8", "replace"))
        img = base64.b64decode(b64)
    except (ValueError, TypeError):
        raise RuntimeError("图形验证码返回格式异常")
    if len(img) < 200:
        raise RuntimeError("图形验证码图片过短（%d 字节）" % len(img))
    return img


# ------------------------------------------------------------------ OCR
# 模型加载很贵（几百 MB 内存、首次约 1-3 秒），进程内只建一次。
_ocr = None
_ocr_tried = False
_ocr_error = ""


def _get_ocr():
    """建 OCR 引擎；优先 ddddocr（专门打验证码），没有再退 rapidocr。

    返回 (kind, engine)；都不可用时返回 (None, 原因)。
    线程安全不必操心：调用方在 `asyncio.to_thread` 里跑，最坏重复建一次，
    有 `_ocr_tried` 挡着不会反复重试。
    """
    global _ocr, _ocr_tried, _ocr_error
    if _ocr_tried:
        return (_ocr, _ocr_error)
    _ocr_tried = True
    try:
        import ddddocr  # noqa: F401

        eng = ddddocr.DdddOcr(show_ad=False)
        # 锁死字符集：默认字符集里有中文和 O/o/i/l，形近字一混就错；
        # 实测默认与限定结果 40/40 一致，限定只是保险。
        try:
            eng.set_ranges(GRAPH_CHARSET)
        except Exception:  # noqa: BLE001
            pass
        _ocr, _ocr_error = eng, ""
        return (_ocr, "")
    except Exception as e:  # noqa: BLE001
        _ocr_error = "ddddocr 不可用（%s）" % (type(e).__name__)
    try:
        from rapidocr_onnxruntime import RapidOCR

        _ocr = ("rapidocr", RapidOCR())
        _ocr_error = ""
    except Exception as e:  # noqa: BLE001
        _ocr = None
        _ocr_error += "；rapidocr 不可用（%s）" % type(e).__name__
    return (_ocr, _ocr_error)


def recognize_graph(img):
    """识别图形验证码；识别不出来返回空串（调用方转人工）。

    两条硬约束：
    - 长度必须是 5，少一位就是漏字（实测 80 张里 6 张漏末位），
      与其拿错码去试白费一次图形码，不如直接要人输。
    - 结果必须落在字符集里，出现别的字符一律判失败。
    """
    eng, err = _get_ocr()
    if not eng:
        return ""
    try:
        if isinstance(eng, tuple) and eng[0] == "rapidocr":
            out = eng[1](img)
            rows = out[0] if isinstance(out, tuple) else out
            text = "".join(r[1] for r in (rows or []))
        else:
            text = eng.classification(img)
    except Exception:  # noqa: BLE001
        return ""
    text = "".join(str(text or "").split()).lower()
    if len(text) != GRAPH_LEN:
        return ""
    if any(c not in GRAPH_CHARSET for c in text):
        return ""
    return text


def ocr_status():
    """返回 (可用, 说明)，给指令里提示用。"""
    eng, err = _get_ocr()
    if not eng:
        return (False, err or "OCR 不可用")
    kind = eng[0] if isinstance(eng, tuple) else "ddddocr"
    return (True, kind)


# ------------------------------------------------------------------ 短信 / 登录


def send_sms(phone, graph_code):
    """用图形码换一条短信；图形码错时服务端不会真发短信。"""
    if not valid_phone(phone):
        raise RuntimeError("手机号格式不对，要 11 位大陆手机号")
    code = str(graph_code or "").strip()
    if not code:
        raise RuntimeError("图形验证码不能为空")
    st, raw = _http(
        BASE + "/Dance/api/Common/GetSMSCode"
        + "?phone=" + urllib.parse.quote(str(phone))
        + "&graphCode=" + urllib.parse.quote(code)
    )
    if st == 200:
        return
    raise RuntimeError(_message(raw))


def login_by_sms(phone, sms_code):
    """手机号 + 短信验证码换 token。

    形状来自 APP 的 bundle（`pages/telLogin` 的 `getToken`，混淆解码后）：

        {client_type: gClientType.phone,
         grant_type: gGrantType.client,
         client_id:   手机号,
         client_secret: 短信验证码}

    也就是说手机号登录是 **client_credentials 那一套**，号码当 client_id、
    短信码当 client_secret，和二维码登录（client_id=二维码 ID）同构。
    后面几种是兜底：万一服务端改了 `client_type` 的取值也不至于立刻挂。
    """
    code = str(sms_code or "").strip()
    if not code:
        raise RuntimeError("短信验证码不能为空")
    ph = str(phone)
    shapes = (
        {"client_type": "phone", "grant_type": "client_credentials",
         "client_id": ph, "client_secret": code},
        {"client_type": "app", "grant_type": "client_credentials",
         "client_id": ph, "client_secret": code},
        {"client_type": "phone", "grant_type": "password",
         "client_id": ph, "client_secret": code},
        {"grant_type": "password", "username": ph, "password": code},
    )
    last = ""
    for data in shapes:
        st, raw = _http(BASE + "/Dance/token", data=data)
        if st == 200:
            try:
                tok = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                last = "token 返回不是 JSON"
                continue
            if isinstance(tok, dict) and tok.get("access_token"):
                tok["_obtained_at"] = int(time.time())
                tok["_client_type"] = "phone"
                return tok
            last = _message(raw)
            continue
        last = _message(raw)
    raise RuntimeError(last or "登录失败")
