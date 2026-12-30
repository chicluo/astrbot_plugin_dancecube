# -*- coding: utf-8 -*-
"""舞立方业务逻辑（框架无关）。

任何 bot 框架接入只需要三步：

1. `DanceCubeService(config, data_dir, bundled_data_dir, notifier, logger)`
2. 把一条用户消息整理成 `RequestContext`（谁、在哪个群、平台、完整文本）
3. `async for reply in service.song(ctx): ...` 把 `Text / Image / File` 发出去

`notifier` 是可选的异步回调，用于登录流程结束后的主动推送：
`await notifier(ctx, [Text(...), Image(...)])`。
"""
import asyncio
import json
import os
import random
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import NullLogger
from . import catalog as dc_catalog
from . import client as dc_client
from . import image as dc_image
from . import login as dc_login
from . import music as dc_music
from . import net
from . import phone_login as dc_phone
from .client import Player
from .export import EXPORT_KINDS, MATCH_KINDS, export_matches, export_scores
from .image_r12 import build_r12
from .phone_store import PhoneStore
from .profile_image import build_info
from .push import PushStore
from .switches import ToggleStore
from .r12 import R12Store, b15_for_rating, b15_sum_of, valid_item
from .safe import safe_error

PLUGIN_NAME = "astrbot_plugin_dancecube"

# 「/曲目 官谱全表」「/曲目 自制谱全表」：直接出 xlsx，不按曲名搜
CATALOG_KEYS = {
    "官谱全表": "official",
    "官谱表": "official",
    "官谱表格": "official",
    "自制谱全表": "user",
    "自制谱表": "user",
    "自制谱表格": "user",
}


# ---------------------------------------------------------------- 消息类型
@dataclass
class Text:
    text: str
    # True = 别攒着等下发，立刻发出去。用于「正在干活，先跟你说一声」这类提示：
    # 攒到下一张图才发的话，提示本身就没意义了。
    flush: bool = False


@dataclass
class Image:
    path: str


@dataclass
class File:
    path: str
    name: str


@dataclass
class RequestContext:
    """一次请求的上下文，由各框架适配器填充。"""

    user_id: str
    group_id: str = ""
    is_group: bool = False
    platform: str = ""
    text: str = ""  # 完整消息文本（含命令前缀），多词歌名要靠它
    origin: str = ""  # 会话标识，用于登录完成后的主动推送
    # 框架原始 event，仅用于「被动回复」：QQ 官方通道对主动消息限制很严，
    # 群聊里主动推送会直接返回「无权限」，能拿到 event 就必须走它回复。
    # core 层只把它原样传给 notifier，不读任何属性，保持框架无关。
    raw: object | None = None


# ---------------------------------------------------------------- 小工具
def as_bool(value, default=False):
    """配置可能被手改成字符串，bool("false") 是 True，必须显式解析。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("1", "true", "yes", "on", "y")


def safe_id(value) -> str:
    """QQ/openid 只保留安全字符，避免拼路径时被 ../ 之类带出去。"""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(value or "user"))


class _MergedConfig:
    """只读配置视图：底层默认配置 + 按会话覆盖的少量键。

    只实现 .get()，够 service 层用；不继承框架的 AstrBotConfig，
    这样 core/ 依然不依赖 AstrBot（换框架时这段照用）。
    """

    __slots__ = ("_base", "_override")

    def __init__(self, base, override):
        self._base = base
        self._override = override

    def get(self, key, default=None):
        if key in self._override:
            value = self._override[key]
            return default if value is None else value
        try:
            return self._base.get(key, default)
        except AttributeError:
            return default

    def __getitem__(self, key):
        value = self.get(key, _MISSING)
        if value is _MISSING:
            raise KeyError(key)
        return value

    def __contains__(self, key):
        return key in self._override or key in self._base

    def keys(self):
        out = set()
        try:
            out.update(self._base.keys())
        except (AttributeError, TypeError):
            pass
        out.update(self._override.keys())
        return out


_MISSING = object()


def _harden_nt(path, is_dir):
    """Windows 上收紧凭据文件的 NTFS 权限。

    背景：token 文件存的是用户凭证，但 `os.chmod` 在 Windows 上只改只读位、
    动不了 ACL。

    为什么不用 icacls：路径要交给命令行解析，多一层注入面；而且插件市场
    的静态扫描把「调用外部子进程」一律判高风险（PYT002），不看上下文。
    这里直接走 advapi32，路径原样传给 API，没有命令行解析这一层。

    做法：先按「当前用户 / SYSTEM / Administrators 三个主体完全控制」建一个
    新 ACL，再把 DACL 标记为 protected 一并写回——两步必须一起做。
    只标记 protected 而不设显式 ACE 的话，结果是「没有权限项」，
    NTFS 会把它解释成 Everyone 完全控制，比原来更糟。

    任何异常都吞掉——权限收紧失败不该影响插件运行。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]

        SE_FILE_OBJECT = 1
        DACL_SECURITY_INFORMATION = 0x00000004
        PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
        GRANT_ACCESS = 1
        TRUSTEE_IS_SID = 0
        TRUSTEE_IS_UNKNOWN = 0
        FILE_ALL_ACCESS = 0x1F01FF
        # 目录要继承给子项；文件不继承
        inherit = 0x03 if is_dir else 0x00

        class TRUSTEE_W(ctypes.Structure):
            _fields_ = [
                ("pMultipleTrustee", ctypes.c_void_p),
                ("MultipleTrusteeOperation", ctypes.c_int),
                ("TrusteeForm", ctypes.c_int),
                ("TrusteeType", ctypes.c_int),
                ("ptstrName", ctypes.c_void_p),
            ]

        class EXPLICIT_ACCESS_W(ctypes.Structure):
            _fields_ = [
                ("grfAccessPermissions", wintypes.DWORD),
                ("grfAccessMode", wintypes.DWORD),
                ("grfInheritance", wintypes.DWORD),
                ("Trustee", TRUSTEE_W),
            ]

        # 把用户名/SID 字符串转成 SID 指针
        advapi32.ConvertStringSidToSidW.argtypes = [
            ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p)]
        advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL

        # Well-known SIDs：SYSTEM=S-1-5-18，Administrators=S-1-5-32-544
        sid_strings = ["S-1-5-18", "S-1-5-32-544"]

        # 当前用户：先取 token 里的 User SID
        try:
            token = ctypes.c_void_p()
            advapi32.OpenProcessToken.argtypes = [
                ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
            advapi32.OpenProcessToken.restype = wintypes.BOOL
            if advapi32.OpenProcessToken(
                    kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
                buf = ctypes.create_string_buffer(1024)
                size = wintypes.DWORD(1024)
                advapi32.GetTokenInformation.argtypes = [
                    ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
                # TokenUser = 1
                if advapi32.GetTokenInformation(
                        token, 1, buf, 1024, ctypes.byref(size)):
                    sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
                    strbuf = ctypes.c_wchar_p()
                    advapi32.ConvertSidToStringSidW.argtypes = [
                        ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
                    if advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(strbuf)):
                        sid_strings.insert(0, strbuf.value)
                        kernel32.LocalFree(strbuf)
                kernel32.CloseHandle(token)
        except Exception:  # noqa: BLE001
            pass

        sids = []
        for s in sid_strings:
            p = ctypes.c_void_p()
            if advapi32.ConvertStringSidToSidW(s, ctypes.byref(p)) and p:
                sids.append(p)
        if not sids:
            return

        entries = (EXPLICIT_ACCESS_W * len(sids))()
        for i, sid in enumerate(sids):
            entries[i].grfAccessPermissions = FILE_ALL_ACCESS
            entries[i].grfAccessMode = GRANT_ACCESS
            entries[i].grfInheritance = inherit
            entries[i].Trustee.pMultipleTrustee = None
            entries[i].Trustee.MultipleTrusteeOperation = 0
            entries[i].Trustee.TrusteeForm = TRUSTEE_IS_SID
            entries[i].Trustee.TrusteeType = TRUSTEE_IS_UNKNOWN
            entries[i].Trustee.ptstrName = ctypes.cast(sid, ctypes.c_void_p)

        new_acl = ctypes.c_void_p()
        advapi32.SetEntriesInAclW.argtypes = [
            ctypes.c_ulong, ctypes.POINTER(EXPLICIT_ACCESS_W),
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        rc = advapi32.SetEntriesInAclW(
            len(sids), entries, None, ctypes.byref(new_acl))

        if rc == 0 and new_acl:
            advapi32.SetNamedSecurityInfoW.argtypes = [
                ctypes.c_wchar_p, ctypes.c_int, wintypes.DWORD,
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
            advapi32.SetNamedSecurityInfoW(
                str(path), SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                None, None, new_acl, None)
            kernel32.LocalFree(new_acl)
        for sid in sids:
            kernel32.LocalFree(sid)
    except Exception:  # noqa: BLE001
        pass


def harden_dir(path):
    if os.name == "nt":
        _harden_nt(path, True)
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def harden_file(path):
    if os.name == "nt":
        _harden_nt(path, False)
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def file_send_hint(err):
    """发送文件失败时，把常见原因翻成人话。"""
    s = str(err)
    low = s.lower()
    if "too large" in low or "file_size" in low or "size limit" in low or "超过" in s:
        return "文件超过接口大小限制（单文件硬上限 200MB）。"
    if "429" in s or "rate" in low or "qps" in low or "频率" in s:
        return "发送太频繁被限流，过几分钟再试。"
    if "file_info" in low or "expired" in low:
        return "上传凭证过期，重发一次指令即可。"
    if "401" in s or "token" in low or "凭证" in s:
        return "机器人平台凭证异常，请管理员检查配置。"
    return "可能是网络波动或接口临时异常，稍后再试即可。"


# 同时进行的导出任务上限。一次导出要拉几百到几千局记录、逐个查对手昵称，
# 堆多了既撞官方接口限速，内存也吃不消；超出的排队等。
EXPORT_CONCURRENCY = 2

# 文件上传本身有延迟，说明再单发一条就会和文件错开时间，所以并进过程提示里
XLSX_NOTE = "（手机QQ 内表格无筛选功能，请下载后用其他应用打开）"


class DanceCubeService:
    """把命令逻辑从框架里拆出来，所有方法只依赖 RequestContext。"""

    def __init__(self, config, data_dir, bundled_data_dir=None,
                 notifier=None, logger=None):
        self.config = config
        self.logger = logger or NullLogger()
        self.notifier = notifier
        self.data_dir = Path(data_dir)
        self.tokens_dir = self.data_dir / "tokens"
        self.tmp_dir = self.data_dir / "tmp"
        self.tokens_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        harden_dir(self.tokens_dir)
        # 让 Player 的曲库缓存直接用同一份快照，避免两套缓存
        dc_client.set_music_library_path(self.data_dir / "music" / "music_library.json")
        # 头像解码很贵（一张 1280×1280 的 JPEG 要 5 秒），缓存成品
        dc_image.set_avatar_cache_dir(self.data_dir / "avatar")
        self._pending: dict[str, asyncio.Task] = {}
        self._last_call: dict[str, float] = {}
        # 导出限流：Semaphore 懒建（要在事件循环里），running 只用于提示排队
        self._export_sem = None
        self._export_running = 0
        self._catalog_lock = asyncio.Lock()
        self._mlib = None
        self._warned_openid = False
        self._token_warned: set[str] = set()
        self._sched_task = None
        self._push = PushStore(str(self.data_dir / "push_targets.json"), logger=self.logger)
        # 「查询他人」开关：按会话（群/私聊）独立，/查看 开|关|状态 管理
        self._view_store = ToggleStore(str(self.data_dir / "other_query.json"),
                                       logger=self.logger)
        self._r12 = None
        # 手机号登录：记过的手机号 + 进行中的流程（只在内存里，5 分钟就清）
        self._phone_store = PhoneStore(str(self.data_dir / "phone.json"),
                                       logger=self.logger)
        self._phone_pending: dict[str, dict] = {}
        # 后台任务句柄（自制谱补刷等），持有强引用防止被 GC 提前回收
        self._bg_tasks: set[asyncio.Task] = set()
        # 正在后台建 R12 池的 uid，用来挡住重复触发
        self._r12_building: set[str] = set()
        self._ensure_music_cache(bundled_data_dir)
        self._check_config()

    # ------------------------------------------------------------ 配置
    def _cfg(self, ctx=None):
        """按会话取配置：命中 ``per_platform`` 里的规则就用那一份，否则用默认。

        用途是多机器人分工——例如 A 机器人只服务某些群、B 机器人放开全部。
        规则写在插件配置的 ``per_platform`` 里，形如::

            {"per_platform": [
                {"prefix": "default_<实例id甲>", "config": {"allowed_groups": ["*"]}},
                {"prefix": "default_<实例id乙>", "config": {"allowed_groups": ["C0A..."]}}
            ]}

        ``prefix`` 匹配会话标识（``platform:type:session``）的开头，从上往下
        第一个命中的生效；``config`` 里的键覆盖默认值，没写的键沿用默认。
        """
        if ctx is None:
            return self.config
        origin = getattr(ctx, "origin", "") or ""
        if not origin:
            return self.config
        try:
            rules = self.config.get("per_platform") or []
        except AttributeError:
            return self.config
        if not isinstance(rules, list):
            return self.config
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            prefix = str(rule.get("prefix") or "").strip()
            if not prefix or not origin.startswith(prefix):
                continue
            override = rule.get("config")
            if not isinstance(override, dict):
                return self.config
            # 浅合并不是 ConfigView：调用方只用 .get()，这里返回包装对象即可
            return _MergedConfig(self.config, override)
        return self.config

    def _check_config(self):
        groups = [str(g).strip() for g in (self.config.get("allowed_groups") or [])]
        if "*" in groups:
            self.logger.warning(
                "[dancecube] allowed_groups 含 *，所有群都能使用登录入口，请确认这是本意"
            )
        if as_bool(self.config.get("login_admin_only"), False) and not str(
            self.config.get("owner_qq") or ""
        ).strip():
            self.logger.warning(
                "[dancecube] login_admin_only=true 但 owner_qq 为空，所有人都会被拒绝登录"
            )
        insecure = as_bool(self.config.get("insecure_tls"), False)
        net.set_verify_tls(not insecure)
        if insecure:
            self.logger.warning(
                "[dancecube] 已关闭 TLS 证书校验（insecure_tls=true），token 可能被中间人截获"
            )

    def _warn_openid(self):
        if self._warned_openid:
            return
        self._warned_openid = True
        self.logger.warning(
            "[dancecube] allowed_groups 里填的是数字群号，但 qq_official 平台拿到的是 "
            "group_openid，永远匹配不上；请改填 openid，或用 * 放开全部群"
        )

    # ------------------------------------------------------------ 权限
    def _platform_ok(self, ctx: RequestContext) -> bool:
        """按机器人实例过滤：配了 bound_platform 时只响应那一个实例。

        AstrBot 的会话标识形如 ``default_<实例id>:GroupMessage:xxx``，
        冒号前就是平台实例 id。多个机器人共用插件时靠它隔离，
        否则同一个指令会在所有机器人上同时应答。
        """
        bound = str(self._cfg(ctx).get("bound_platform") or "").strip()
        if not bound:
            return True
        return (ctx.origin or "").startswith(bound + ":")

    def other_query_allowed(self, ctx):
        """当前会话是否开启了查询他人（每个群/私聊独立）。"""
        return self._view_store.is_enabled(ctx.origin)

    @staticmethod
    def _other_query_hint(ctx):
        if ctx.is_group:
            return "当前会话未开启查询他人，主控可用「/查看 开」开启。"
        return "当前会话未开启查询他人，发「/查看 开」开启。"

    def allowed(self, ctx: RequestContext) -> bool:
        if not self._platform_ok(ctx):
            return False
        cfg = self._cfg(ctx)
        owner = str(cfg.get("owner_qq") or "").strip()
        if owner and ctx.user_id == owner:
            return True  # 机器人主人不受群白名单限制
        if not ctx.is_group:
            return as_bool(cfg.get("allow_private"), True)
        groups = {
            str(g).strip()
            for g in (cfg.get("allowed_groups") or [])
            if str(g).strip()
        }
        if "*" in groups:
            return True
        if ctx.group_id and ctx.group_id in groups:
            return True
        if ctx.group_id and ctx.platform == "qq_official" and any(
            g.isdigit() for g in groups
        ):
            self._warn_openid()
        return False

    # ------------------------------------------------------------ 凭证
    def _token_path(self, uid: str) -> Path:
        return self.tokens_dir / ("%s.json" % safe_id(uid))

    def load_token(self, uid: str):
        path = self._token_path(uid)
        if not path.exists():
            return None
        try:
            tok = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            # 损坏时按「未登录」处理，用户只看到要重新登录；同一个文件只告警一次，
            # 免得每来一条查询就刷一行日志
            if path.name not in self._token_warned:
                self._token_warned.add(path.name)
                self.logger.warning(
                    "[dancecube] 登录凭证损坏，已按未登录处理（%s）：%s", path.name, safe_error(e)
                )
            return None
        return tok if tok.get("access_token") else None

    def save_token(self, uid: str, tok: dict) -> None:
        path = self._token_path(uid)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(tok, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        harden_file(path)

    def drop_token(self, uid: str) -> bool:
        path = self._token_path(uid)
        if path.exists():
            path.unlink()
            return True
        return False

    # ------------------------------------------------------------ 临时文件
    def _tmp_path(self, prefix: str, uid: str) -> Path:
        return self.tmp_dir / ("%s_%s_%d.png" % (prefix, safe_id(uid), int(time.time() * 1000)))

    def _clean_tmp(self, keep_seconds: int = 3600) -> None:
        deadline = time.time() - keep_seconds
        for p in self.tmp_dir.glob("*.png"):
            try:
                if p.stat().st_mtime < deadline:
                    p.unlink()
            except OSError:
                pass

    def _cooldown_wait(self, uid: str, seconds: int = 30, kind: str = "query", cfg=None) -> int:
        # 主人不设冷却（测试时不想等）
        owner = str((cfg or self.config).get("owner_qq") or "").strip()
        if owner and uid == owner:
            return 0
        key = "%s:%s" % (kind, uid)
        now = time.time()
        last = self._last_call.get(key, 0.0)
        if now - last < seconds:
            return max(1, int(seconds - (now - last)))
        self._last_call[key] = now
        return 0

    # ------------------------------------------------------------ 公共查询
    async def _player(self, ctx: RequestContext):
        wait = self._cooldown_wait(ctx.user_id, cfg=self._cfg(ctx))
        if wait:
            return None, "操作太频繁，请 %d 秒后再试。" % wait
        tok = self.load_token(ctx.user_id)
        if not tok:
            return None, ("你还没有登录舞立方。\n"
                          "请发送 /舞立方登录 扫码，或用 /手机号登录。")
        try:
            player = Player(tok)
            status, info = await asyncio.to_thread(player.info_raw)
        except Exception as e:  # noqa: BLE001
            return None, "连接舞立方失败：%s" % safe_error(e)
        if isinstance(info, dict) and info.get("UserID"):
            return player, ""
        # 只有明确的认证失败才删 token；网络抖动保留凭证
        if status in (401, 403):
            self.drop_token(ctx.user_id)
            # 只清 token，记住的手机号留着——用户没主动退出，直接 /手机号登录 就能回来
            return None, ("你的登录凭证已失效，请重新发送 /舞立方登录 扫码，"
                          "或用 /手机号登录。")
        if status == 0:
            return None, "连接舞立方失败（网络超时），请稍后再试。"
        return None, "舞立方接口返回异常（HTTP %s），请稍后再试。" % status

    async def _avatar_heavy(self, player: Player) -> bool:
        """头像需要现解就返回 True——调用方据此决定要不要先说一声。

        登录场景下这句提示要跟「登录成功」合并说，不然用户会以为登录没成。
        """
        try:
            info = player.info()
            url = info.get("HeadimgURL") if isinstance(info, dict) else None
        except Exception:  # noqa: BLE001
            return False
        if not url:
            return False
        return await asyncio.to_thread(dc_image.prefetch_avatar, url,
                                       dc_image.AVATAR_SIZE)

    async def _render_hint(self, player: Player) -> str:
        """出图前的提示文案。实测从下指令到收到图有十秒左右，得先说一声。

        头像要现解就说得更具体，否则用通用说法。
        """
        if await self._avatar_heavy(player):
            return "头像首次解码中，正在生成图片…"
        return "正在生成图片，请稍等。"

    async def _render(self, player: Player, mode: str, uid: str,
                      newest: bool = False) -> Path:
        if mode == "info":
            img = await asyncio.to_thread(build_info, player)
        else:
            img = await asyncio.to_thread(dc_image.build, player, mode,
                                          newest=newest)
        out = self._tmp_path(mode, uid)
        await asyncio.to_thread(img.save, str(out), "PNG")
        await asyncio.to_thread(self._clean_tmp)
        return out

    async def _notify(self, ctx: RequestContext, replies):
        """登录/补全结束后主动补发结果。

        优先让 notifier 用原始 event 走被动回复（QQ 官方通道对主动消息的限制
        是「群聊里必须带上行 msg_id」，过期即无权限）；拿不到 event 时才退回
        按会话标识主动推送。
        """
        if self.notifier is None:
            self.logger.info("[dancecube] 没有配置 notifier，跳过主动推送：%r", replies)
            return
        try:
            await self.notifier(ctx, list(replies))
        except Exception as e:  # noqa: BLE001
            self.logger.warning("登录结果主动推送失败：%s", e)

    # ------------------------------------------------------------ 登录 / 退出
    async def _login_scene_head(self, uid: str) -> str:
        old_tok = self.load_token(uid)
        if not old_tok:
            return "👤 新玩家登录：扫码后绑定你的舞立方账号。\n"
        try:
            old_player = Player(old_tok)
            old_info = (
                await asyncio.wait_for(
                    asyncio.to_thread(old_player.info), timeout=8
                )
                or {}
            )
            old_name = old_info.get("UserName")
            old_id = old_info.get("UserID")
            if old_name:
                return (
                    "🔄 切换账号：你当前已登录「%s」（角色 ID %s），"
                    "本次扫码会换成新账号。\n" % (old_name, old_id)
                )
        except (Exception, SystemExit):  # noqa: BLE001
            pass
        return "🔄 切换账号：检测到你已有登录凭证（可能已失效），本次扫码会重新绑定。\n"

    async def login(self, ctx: RequestContext):
        if not self.allowed(ctx):
            return
        uid = ctx.user_id
        cfg = self._cfg(ctx)
        if as_bool(cfg.get("login_admin_only"), False):
            owner = str(cfg.get("owner_qq") or "").strip()
            if not owner:
                yield Text(
                    "管理员开了「仅管理员可登录」却没配 owner_qq，现在谁都登不了；请联系管理员补配置。"
                )
                return
            if uid != owner:
                yield Text("管理员开启了「仅管理员可登录」，请联系管理员。")
                return
        wait = self._cooldown_wait(uid, seconds=10, kind="login", cfg=cfg)
        if wait:
            yield Text("登录操作太频繁，请 %d 秒后再试。" % wait)
            return
        running = self._pending.get(uid)
        if running and not running.done():
            yield Text("你已有一次登录流程正在进行中，请先扫码或等待二维码过期。")
            return

        head = await self._login_scene_head(uid)
        try:
            png, meta = await asyncio.to_thread(dc_login.request_qr)
        except Exception as e:  # noqa: BLE001
            yield Text("获取二维码失败：%s" % safe_error(e))
            return

        self._clean_tmp()
        qr_path = self._tmp_path("qr", uid)
        qr_path.write_bytes(png)
        timeout = int(cfg.get("qr_timeout_seconds", 120) or 120)

        # 先挂轮询任务，再发二维码：消费方提前结束迭代也不影响登录
        self._pending[uid] = asyncio.create_task(
            self._wait_login(ctx, uid, meta["id"], timeout)
        )

        yield Text(
            head
            + "请使用微信扫描下方二维码完成舞立方登录。\n"
            "⚠️ 非本人请勿扫码：扫码即授权本次指令的发起者使用你的账号。\n"
            "二维码只属于 %s，有效期 %d 秒。" % (uid, timeout)
        )
        yield Image(str(qr_path))

    async def _wait_login(self, ctx: RequestContext, uid: str, qr_id: str, timeout: int):
        try:
            # 先让二维码消息发出去，避免极端“秒扫”时成功消息排在二维码之前
            await asyncio.sleep(1.0)
            tok = await asyncio.to_thread(dc_login.poll_token, qr_id, timeout)
            if not tok:
                await self._notify(ctx, [Text("二维码已过期，请重新发送 /舞立方登录。")])
                return
            self.save_token(uid, tok)

            try:
                player = Player(tok)
                info = await asyncio.to_thread(player.info)
                info = info if isinstance(info, dict) else {}
                name = info.get("UserName") or "舞立方玩家"
                role_id = info.get("UserID") or "-"
                self.logger.info(
                    "账号绑定：发起者 %s · 角色 %s（%s）· 平台 %s",
                    uid, name, role_id, ctx.platform or "unknown",
                )
                heavy = await self._avatar_heavy(player)
                # 先单独说一声：出图要几秒到十几秒，别让人干等
                await self._notify(ctx, [Text(
                    "✅ 登录成功！已绑定角色：%s（ID %s）。\n" % (name, role_id)
                    + ("头像首次解码中，正在生成个人信息图…" if heavy
                       else "正在生成个人信息图，请稍等…"))])
                img_path = await self._render(player, "info", uid)
                # 新绑定的号先把 R12 初始池建好，后面 /myrtr12 直接有数据
                try:
                    await asyncio.to_thread(self._r12_update, player)
                except Exception as e:  # noqa: BLE001
                    self.logger.warning("[dancecube] R12 初始池建立失败：%s", safe_error(e))
                replies = [Image(str(img_path))]
            except Exception as e:  # noqa: BLE001
                replies = [Text("✅ 登录成功，但个人信息生成失败：%s" % safe_error(e))]
            await self._notify(ctx, replies)
        except Exception as e:  # noqa: BLE001
            await self._notify(ctx, [Text("登录流程出错：%s" % safe_error(e))])
        finally:
            self._pending.pop(uid, None)

    async def quit(self, ctx: RequestContext):
        if not self.allowed(ctx):
            return
        # 主动退出 = 用户不想留痕迹：token 和记住的手机号一起清。
        # 注意别和 `_player` 里的「token 失效」混为一谈——那种情况只删 token，
        # 手机号留着让人能直接 /手机号登录 回来。
        dropped = self.drop_token(ctx.user_id)
        forgotten = self._phone_store.drop(ctx.user_id)
        if dropped:
            yield Text("退出成功" + ("，已一并清除记住的手机号。" if forgotten else ""))
        elif forgotten:
            yield Text("您未登录，已清除记住的手机号。")
        else:
            yield Text("您未登录，无需退出")

    # ------------------------------------------------------------ 手机号登录
    # 状态只放内存，5 分钟清一次。手机号成功登录后才落盘（phone.json），
    # 方便下次不带参数直接复用。
    PHONE_TTL = 300

    def _phone_state(self, uid):
        """取进行中的流程；过期就丢掉。"""
        st = self._phone_pending.get(uid)
        if not st:
            return None
        if st.get("deadline", 0) < time.time():
            self._phone_pending.pop(uid, None)
            return None
        return st

    def _phone_sweep(self):
        """随手清掉过期流程，免得字典一直涨。"""
        now = time.time()
        for uid in [k for k, v in self._phone_pending.items()
                    if (v or {}).get("deadline", 0) < now]:
            self._phone_pending.pop(uid, None)

    @staticmethod
    def _phone_hint():
        """短信已发出去的提示。不写号码——群里也照发，少泄露一点是一点。"""
        return ("短信已发送，5 分钟内直接回复那条码即可"
                "（群里 @ 我或带 /，私聊可省）；"
                "也可以发「/短信验证码 <收到的码>」。")

    def code_stage(self, ctx: RequestContext, text) -> str:
        """这条消息是不是「直接回复的验证码」；返回 "graph" / "sms" / ""。"""
        if not self.allowed(ctx):
            return ""
        return dc_phone.quick_code_stage(self._phone_state(ctx.user_id), text)

    async def quick_code(self, ctx: RequestContext, text, stage: str = ""):
        """直接回复验证码：按当前进度当作图形码或短信码处理。

        指令入口（``/图形验证码``、``/短信验证码``）照旧保留——流程中断后还能
        凭指令续上；这里只是省掉「记指令名」这一步。
        """
        if not self.allowed(ctx):
            return
        stage = stage or dc_phone.quick_code_stage(
            self._phone_state(ctx.user_id), text)
        code = dc_phone.strip_code_prefix(text)
        if not stage or not code:
            return
        if stage == "sms":
            async for reply in self.sms_code(ctx, code):
                yield reply
            return
        async for reply in self.graph_code(ctx, code):
            yield reply

    async def phone_login(self, ctx: RequestContext, arg: str = ""):
        """`/手机号登录 [手机号]`：没带号码就复用上次登录用的那个。

        首次（本地还没记过号码）只允许私聊，避免手机号在群里被看光、
        也避免有人拿别人的号码发短信；记过之后群聊也能直接复用。
        """
        if not self.allowed(ctx):
            return
        uid = ctx.user_id
        self._phone_sweep()
        phone = self._parse_phone(arg)
        remembered = self._phone_store.get(uid)
        if not phone and str(arg or "").strip():
            yield Text("手机号格式不对，要 11 位大陆手机号（可带 +86 / 空格 / 横杠）。")
            return
        if not phone:
            phone = remembered
            if not phone:
                yield Text(
                    "用法：/手机号登录 <11 位手机号>（首次）。\n"
                    "登录成功后会记住这个号，之后直接发 /手机号登录 就行。")
                return
        if not dc_phone.valid_phone(phone):
            yield Text("手机号格式不对，要 11 位大陆手机号。")
            return
        if not remembered and ctx.is_group:
            yield Text(
                "首次用手机号登录请在私聊里发：/手机号登录 <11 位手机号>\n"
                "登录成功后会记住这个号码，之后在群里直接发 /手机号登录 就能复用。")
            return
        cfg = self._cfg(ctx)
        if as_bool(cfg.get("login_admin_only"), False):
            owner = str(cfg.get("owner_qq") or "").strip()
            if not owner:
                yield Text("管理员开了「仅管理员可登录」却没配 owner_qq，现在谁都登不了；"
                           "请联系管理员补配置。")
                return
            if uid != owner:
                yield Text("管理员开启了「仅管理员可登录」，请联系管理员。")
                return
        running = self._pending.get(uid)
        if running and not running.done():
            yield Text("你已有一次扫码登录正在进行中，等它结束或先发 /舞立方退出。")
            return
        wait = self._cooldown_wait(uid, seconds=10, kind="login", cfg=self._cfg(ctx))
        if wait:
            yield Text("登录操作太频繁，请 %d 秒后再试。" % wait)
            return

        st = {"phone": phone, "deadline": time.time() + self.PHONE_TTL,
              "sms_deadline": 0.0}
        # OCR 不是百发百中（实测 83%，漏的几乎都是末位少一位），漏了就换个码
        # 重来——比让用户对着 62x21 的图打字快。最多 3 张，仍不行转人工。
        img, code, last_err = None, "", ""
        for _attempt in range(3):
            try:
                img = await asyncio.to_thread(dc_phone.request_graph, phone)
            except Exception as e:  # noqa: BLE001
                last_err = safe_error(e)
                break
            code = await asyncio.to_thread(dc_phone.recognize_graph, img)
            if code:
                break
        if img is None:
            yield Text("获取图形验证码失败：%s" % last_err)
            return
        self._phone_pending[uid] = st
        if code:
            try:
                await asyncio.to_thread(dc_phone.send_sms, phone, code)
            except Exception as e:  # noqa: BLE001
                # 自动识别出的码被服务端判错：别再猜，把图给人看
                last_err = safe_error(e)
                code = ""
            else:
                st["sms_deadline"] = time.time() + self.PHONE_TTL
                yield Text("📱 " + self._phone_hint())
                return

        path = self._phone_save_graph(uid, img)
        ok, why = dc_phone.ocr_status()
        if not ok:
            tip = "（本机 OCR 不可用：%s）" % why
        elif last_err:
            tip = "（自动识别没通过：%s）" % last_err
        else:
            tip = ""
        yield Text("请输入图片里的图形验证码%s\n"
                   "直接回复这几位字符即可（群里 @ 我或带 /，私聊可省）；"
                   "也可以发「/图形验证码 <码>」；5 分钟内有效。" % tip)
        yield Image(str(path))

    async def graph_code(self, ctx: RequestContext, arg: str = ""):
        """`/图形验证码 <码>`：手动补输入，然后发短信。"""
        if not self.allowed(ctx):
            return
        uid = ctx.user_id
        st = self._phone_state(uid)
        if not st:
            yield Text("没有进行中的登录，先发 /手机号登录。")
            return
        code = "".join(str(arg or "").split()).lower()
        if not code:
            yield Text("用法：/图形验证码 <图片里的 5 位字符>")
            return
        phone = st["phone"]
        try:
            await asyncio.to_thread(dc_phone.send_sms, phone, code)
        except Exception as e:  # noqa: BLE001
            # 图形码错：换一张新的，省的再发一次 /手机号登录
            try:
                img = await asyncio.to_thread(dc_phone.request_graph, phone)
            except Exception:  # noqa: BLE001
                self._phone_pending.pop(uid, None)
                yield Text("验证码没通过（%s），重新获取图形码也失败了，请稍后再试。"
                           % safe_error(e))
                return
            st["deadline"] = time.time() + self.PHONE_TTL
            yield Text("验证码没通过（%s），已换一张，再看一次图。" % safe_error(e))
            yield Image(str(self._phone_save_graph(uid, img)))
            return
        st["sms_deadline"] = time.time() + self.PHONE_TTL
        yield Text("📱 " + self._phone_hint())

    async def sms_code(self, ctx: RequestContext, arg: str = ""):
        """`/短信验证码 <码>`：换 token 并落盘。"""
        if not self.allowed(ctx):
            return
        uid = ctx.user_id
        st = self._phone_state(uid)
        if not st:
            yield Text("没有进行中的登录，先发 /手机号登录。")
            return
        if not st.get("sms_deadline"):
            yield Text("还没发短信，先发 /手机号登录（或 /图形验证码）。")
            return
        if st["sms_deadline"] < time.time():
            self._phone_pending.pop(uid, None)
            yield Text("短信验证码已过 5 分钟有效期，请重新发 /手机号登录。")
            return
        code = "".join(str(arg or "").split())
        if not code:
            yield Text("用法：/短信验证码 <收到的数字码>")
            return
        phone = st["phone"]
        try:
            tok = await asyncio.to_thread(dc_phone.login_by_sms, phone, code)
        except Exception as e:  # noqa: BLE001
            yield Text("登录失败：%s" % safe_error(e))
            return
        self._phone_pending.pop(uid, None)
        self.save_token(uid, tok)
        self._phone_store.set(uid, phone)
        try:
            harden_file(self.data_dir / "phone.json")
        except Exception:  # noqa: BLE001
            pass
        async for reply in self._after_login(ctx, uid, tok):
            yield reply

    def _parse_phone(self, arg):
        """从参数里抠 11 位手机号（容忍空格、横杠、+86）。"""
        text = re.sub(r"[\s\-()]", "", str(arg or ""))
        m = re.search(r"(?:\+?86)?(1[3-9]\d{9})", text)
        return m.group(1) if m else ""

    def _phone_save_graph(self, uid, img):
        self._clean_tmp()
        path = self._tmp_path("graph", uid)
        path.write_bytes(img)
        return path

    async def _after_login(self, ctx: RequestContext, uid: str, tok):
        """登录成功后的统一收尾：出个人信息图、建 R12 池。"""
        try:
            player = Player(tok)
            info = await asyncio.to_thread(player.info)
            info = info if isinstance(info, dict) else {}
            name = info.get("UserName") or "舞立方玩家"
            role_id = info.get("UserID") or "-"
            self.logger.info(
                "账号绑定：发起者 %s · 角色 %s（%s）· 平台 %s · 方式 手机号",
                uid, name, role_id, ctx.platform or "unknown")
            heavy = await self._avatar_heavy(player)
            yield Text(
                "✅ 登录成功！已绑定角色：%s（ID %s）。\n" % (name, role_id)
                + ("头像首次解码中，正在生成个人信息图…" if heavy
                   else "正在生成个人信息图，请稍等…"), flush=True)
            img_path = await self._render(player, "info", uid)
            try:
                await asyncio.to_thread(self._r12_update, player)
            except Exception as e:  # noqa: BLE001
                self.logger.warning("[dancecube] R12 初始池建立失败：%s", safe_error(e))
            yield Image(str(img_path))
        except Exception as e:  # noqa: BLE001
            yield Text("✅ 登录成功，但个人信息生成失败：%s" % safe_error(e))

    # ------------------------------------------------------------ 查询
    async def info_card(self, ctx: RequestContext):
        if not self.allowed(ctx):
            return
        player, err = await self._player(ctx)
        if not player:
            yield Text(err)
            return
        try:
            yield Text(await self._render_hint(player), flush=True)
            path = await self._render(player, "info", ctx.user_id)
            yield Image(str(path))
        except Exception as e:  # noqa: BLE001
            yield Text("查询失败：%s" % safe_error(e))

    async def view(self, ctx: RequestContext, arg: str = ""):
        """查看他人信息（/查看 <对方ID>）；/查看 开|关|状态 管理当前会话开关。

        能拿到的公开资料/成绩正常显示；金币、统计项、天梯分、历史曲线
        这些只能查自己的接口拿不到，图上写「已隐藏」。
        """
        if not self.allowed(ctx):
            return
        target = (arg or "").strip()
        if not target:
            full = (ctx.text or "").strip()
            for prefix in ("/", "／"):
                if full.startswith(prefix):
                    full = full[len(prefix):]
                    break
            for cmd in ("查看", "查看信息"):
                if full.startswith(cmd):
                    target = full[len(cmd):].strip()
                    break
        target = target.strip()
        low = target.lower()
        group = bool(ctx.is_group)
        where = "本群" if group else "你"
        if low in ("开", "on", "开启", "打开"):
            if group and not self._is_owner(ctx):
                yield Text("只有主控可以给本群开启查询他人；私聊里可以直接开。")
                return
            if not ctx.origin:
                yield Text("拿不到会话标识，开启失败。")
                return
            self._view_store.set_enabled(ctx.origin, True)
            yield Text("%s已开启查询他人。" % where)
            return
        if low in ("关", "off", "关闭"):
            if group and not self._is_owner(ctx):
                yield Text("只有主控可以关闭本群的查询他人；私聊里可以直接关。")
                return
            if not ctx.origin:
                yield Text("拿不到会话标识，操作失败。")
                return
            if self._view_store.set_enabled(ctx.origin, False):
                yield Text("已关闭查询他人。")
            else:
                yield Text("这里本来就没开查询他人。")
            return
        if low in ("状态", "status"):
            if self.other_query_allowed(ctx):
                yield Text("%s已开启查询他人。" % where)
            else:
                hint = ("主控可用「/查看 开」开启。" if group
                        else "发「/查看 开」就能开。")
                yield Text("%s未开启查询他人。%s" % (where, hint))
            return
        if not target:
            yield Text("用法：/查看 <对方ID>（/查看 开|关|状态 管理本会话开关）")
            return
        target = target.lstrip("#＃").strip()
        if not target.isdigit():
            yield Text("用法：/查看 <对方ID>（/查看 开|关|状态 管理本会话开关）")
            return
        # 查自己：直接走 /mydc 的完整卡片（不受“查询他人”开关限制）
        tok = self.load_token(ctx.user_id)
        if tok and str(tok.get("userId") or "") == target:
            async for reply in self.info_card(ctx):
                yield reply
            return
        if not self.other_query_allowed(ctx):
            yield Text(self._other_query_hint(ctx))
            return
        player, err = await self._player(ctx)
        if not player:
            yield Text(err)
            return
        try:
            other = dc_client.OtherPlayer(player.api, target)
            info = await asyncio.to_thread(other.info)
            if not info.get("UserID"):
                yield Text("没有找到 ID 为 %s 的玩家。" % target)
                return
            yield Text(await self._render_hint(other), flush=True)
            path = await self._render(other, "info", ctx.user_id)
            yield Image(str(path))
        except Exception as e:  # noqa: BLE001
            yield Text("查询失败：%s" % safe_error(e))

    async def ratio(self, ctx: RequestContext, mode: str):
        if not self.allowed(ctx):
            return
        target = self._export_target(ctx, "")
        # 末尾 ID 就是自己 → 数据全按「查自己」走（游玩次数、战力变化都在），
        # 只是 both 模式的最近游玩那段换成 N15；也不受「查询他人」开关限制
        tok = self.load_token(ctx.user_id)
        own_uid = str((tok or {}).get("userId") or "")
        is_self = bool(target and own_uid and target == own_uid)
        if target and not is_self and not self.other_query_allowed(ctx):
            yield Text(self._other_query_hint(ctx))
            return
        if target and not is_self and mode == "r12":
            # R12 池是拿本人逐局流水滚出来的，他人没有池，也不该共用
            yield Text("r12靠本账号的历史成绩建池，他人不可用。")
            return
        player, err = await self._player(ctx)
        if not player:
            yield Text(err)
            return
        newest = is_self
        if target and not is_self:
            other = dc_client.TargetPlayer(player.api.token, target)
            info = await asyncio.to_thread(other.info)
            if info.get("IsPrivate"):
                yield Text("生成失败，该玩家已隐藏。")
                return
            if not info.get("UserID"):
                yield Text("生成失败，没有找到 ID 为 %s 的玩家。" % target)
                return
            player = other
        try:
            if mode == "r12":
                store = self._r12_store()
                uid = str(player.uid)
                if store.load(uid) is None:
                    # 首次建池要拉全量成绩 + r30，几百到几千条记录滚一遍，
                    # 实测最坏 6 秒左右。丢后台算，别让用户干等——
                    # 算完再发指令就能直接出图。
                    if uid in self._r12_building:
                        yield Text("R12 池正在计算中，请约 10 秒后再试。")
                        return
                    task = asyncio.create_task(self._r12_build_bg(player))
                    self._r12_building.add(uid)
                    self._bg_tasks.add(task)
                    task.add_done_callback(self._bg_tasks.discard)
                    task.add_done_callback(lambda _t: self._r12_building.discard(uid))
                    yield Text("首次使用需要按你的历史成绩建立 R12 池，"
                               "正在计算中，请约 10 秒后再试。")
                    return
                pool = await asyncio.to_thread(self._r12_update, player)
                yield Text("正在生成图片，请稍等。", flush=True)
                img = await asyncio.to_thread(build_r12, player, pool)
                out = self._tmp_path("r12", ctx.user_id)
                await asyncio.to_thread(img.save, str(out), "PNG")
                await asyncio.to_thread(self._clean_tmp)
                # 采样要发同步 HTTPS，丢线程池，别堵事件循环
                await asyncio.to_thread(self._snapshot_ratio, player, "r12")
                yield Image(str(out))
                return
            yield Text(await self._render_hint(player), flush=True)
            path = await self._render(player, mode, ctx.user_id, newest=newest)
            if not target or is_self:
                # 别人的号不写战力快照；末尾填自己 ID 的仍算自己的号
                await asyncio.to_thread(self._snapshot_ratio, player, mode)
            yield Image(str(path))
        except Exception as e:  # noqa: BLE001
            yield Text("生成战力分析图失败：%s" % safe_error(e))

    def _r12_store(self):
        if self._r12 is None:
            from .r12 import R12Store
            self._r12 = R12Store(str(self.data_dir))
        return self._r12

    async def _r12_build_bg(self, player):
        """后台建首次池，成功后落盘；失败只记日志，下次再触发会重来。"""
        uid = str(player.uid)
        try:
            data = await asyncio.to_thread(self._r12_build, player)
            await asyncio.to_thread(self._r12_store().save, uid, data)
            self.logger.info(
                "[dancecube] R12 池已建立（%s）：uid=%s 滚动 %d 局 -> 池 %d 条",
                data.get("source"), uid, data.get("history_len") or 0,
                len(data.get("pool") or []))
        except Exception as e:  # noqa: BLE001
            self.logger.warning("[dancecube] R12 建池失败（uid=%s）：%s",
                                uid, safe_error(e))
        # 必须丢线程：`_learn_extra_bg` 里会遍历两千多条成绩、缓存没命中时
        # 还要发 5 个 GetMyRankNew（最坏一两秒）。这里原本是直接同步调用，
        # 而 `_r12_build_bg` 是 create_task 起的协程，等于把整段活干在事件循环
        # 里——2026-12-16 那几次 Event loop lag（56s/92s/170s）虽不能全归给它，
        # 但这类同步调用是同一类问题，别留。
        await asyncio.to_thread(self._learn_extra_bg, player)

    def _spawn_learn(self, player):
        """把补充表登记丢到后台跑，出错只记 debug。

        `player.scores()` 有内存缓存，导出后调这里不会重复请求网络；
        成绩指纹没变时 `learn_from_scores` 会立刻返回。
        """
        try:
            task = asyncio.create_task(
                asyncio.to_thread(self._learn_extra_bg, player))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except Exception as e:  # noqa: BLE001
            self.logger.debug("[dancecube] 补充表任务启动失败：%s", safe_error(e))

    def _learn_extra_bg(self, player):
        """后台：把「官谱但曲库查不到」的谱面记进补充表。

        两条数据源互补，缺一条就会漏东西：

        - **全量成绩**（GetMyRankNew）：覆盖历史，能捞到已下架的官谱。
          段位考试谱、已下架的官谱这种就是从这里来的。
        - **最近游玩**（GetLastPlay）：覆盖新曲。曲库还没收录、但玩家已经在打的
          曲子只出现在这里——实测有曲子全量成绩 0 条、排行榜和个人视角都没有，
          只有最近游玩里有。

        注意 GetLastPlay 没有 OwnerType，也没法靠它判断下架曲（下架后玩家
        打不了，压根不会出现在最近游玩里），所以两路必须都跑。

        全程在后台线程跑，失败只记 debug——补不上顶多搜不到，不影响查分。
        """
        uid = str(player.uid)
        try:
            lib = self._music_lib()
            scores = player.scores() or []
            added = lib.learn_from_scores(scores)
            # recent_songs 内部会复用已缓存的 scores，不额外发请求。
            # owner_map 用全量成绩的 musicId → ownerType：GetLastPlay 自己不带
            # OwnerType，但下架的自制谱只要玩家买过、成绩里就还留着这局的
            # ownerType(2)，靠它把这类曲子挡在补充表外（详见 learn_from_recent）。
            owner_map = {str(s.get("musicId")): s.get("ownerType")
                         for s in scores}
            added += lib.learn_from_recent(player.recent() or [], owner_map)
            if added:
                self.logger.info(
                    "[dancecube] 补充表新增 %d 个缺失官谱谱面（来自 uid=%s）",
                    added, uid)
        except Exception as e:  # noqa: BLE001
            self.logger.debug("[dancecube] 补充表登记失败（uid=%s）：%s",
                              uid, safe_error(e))

    async def _supplement_from_scores(self, lib):
        """后台：用部署者自己的号扫一遍成绩，把曲库缺失的官谱补进补充表。

        为什么必须单独做这一步：`_learn_extra_bg` 只在「首次建池」和
        「补空档」时才会跑，池建好之后日常查分走增量、根本不碰全量成绩，
        段位考试谱就永远补不进来（某首下架曲就是这么漏掉的）。

        走这条路的曲子有两类，都是排行榜拿不到的：
        - 段位考试谱（S3/S4 段位XX）
        - 已下架的官谱（老玩家有成绩，但排行榜里已经没了）

        **只扫 library_uids 里的账号**（部署者自己的号），不碰扫码用户。
        """
        uids = [str(u).strip() for u in (self._cfg(None).get("library_uids") or [])
                if str(u).strip()]
        if not uids:
            one = str(self._cfg(None).get("supplement_uid") or "").strip()
            uids = [one] if one else []
        if not uids:
            return
        total = 0
        for uid in uids[:3]:        # 段位曲就那么几首，扫三个号足够覆盖
            tok = self.load_token(uid)
            if not tok:
                continue
            try:
                player = Player(tok)
                scores = await asyncio.to_thread(player.scores)
                total += await asyncio.to_thread(lib.learn_from_scores, scores)
                # 新曲只出现在最近游玩里，全量成绩要等官方后台收录，
                # 所以这里同时扫一遍 GetLastPlay
                recents = await asyncio.to_thread(player.recent)
                total += await asyncio.to_thread(lib.learn_from_recent, recents)
            except Exception as e:  # noqa: BLE001
                self.logger.debug("[dancecube] 补充表扫 uid=%s 失败：%s",
                                  uid, safe_error(e))
        if total:
            self.logger.info(
                "[dancecube] 补充表新增 %d 个缺失官谱谱面（扫了 %d 个号）",
                total, min(len(uids), 3))

    async def _supplement_from_view(self, lib):
        """后台：用指定账号的曲库视角补主曲库没有的曲子。

        `Accredit=5` 这类独占曲只有个别机台解锁，
        排行榜和并集都不含它们，但确实是官谱，难度和定数都能从这个账号
        的 `GetValidMusicList` 完整拿到。

        `supplement_uid` 支持填多个（逗号/空格分隔），会逐个拉取。
        建议填两个以上：这类授权是**账号级**的，号一旦过期或掉授权，
        单填一个就补不上了。实测多个账号能看到同一批独占曲。
        每次拉取只是 1 个请求，多填几个几乎不增加开销。
        """
        raw = str(self._cfg(None).get("supplement_uid") or "")
        uids = [x for x in re.split(r"[,，\s]+", raw) if x.strip()]
        if not uids:
            return
        for uid in uids:
            try:
                added = await asyncio.to_thread(lib.learn_from_view_uid, uid)
                if added:
                    self.logger.info(
                        "[dancecube] 补充表新增 %d 首独占曲（来自账号 %s）",
                        added, uid)
            except Exception as e:  # noqa: BLE001
                self.logger.warning("[dancecube] 账号视角补充失败（uid=%s）：%s",
                                    uid, safe_error(e))

    def _r12_build(self, player):
        """首次建池：优先离线历史样本，否则按「滚到 r30 起点 → 再滚 r30」。"""
        store = self._r12_store()
        uid = str(player.uid)
        b15 = b15_for_rating(player, 15)
        history = store.load_history(uid)
        if history:
            data = store.build_from_history(uid, b15, history)
        else:
            data = store.build_by_time(
                uid, b15,
                player.scores() or [],
                player.recent_songs() or [])
        data["b15_sum"] = round(b15_sum_of(b15), 4)
        return data

    def _r12_update(self, player):
        """把上次出图之后新打的局滚进 R12 池，返回最新池数据。

        正常情况下池由 `_r12_build_bg` 事先建好；这里保留一段兜底，
        防止竞态下走到「池不存在」时直接崩掉。
        """
        store = self._r12_store()
        uid = str(player.uid)
        # 算总战力用「剔除定数 20 后重新取前 15」；player.best(15) 那份含定数 20，
        # 只用于图上显示，不进 b15_sum。
        b15 = b15_for_rating(player, 15)
        recent = player.recent_songs() or []
        b15_sum = round(b15_sum_of(b15), 4)
        data = store.load(uid)
        if data is None:
            data = self._r12_build(player)
            data["b15_sum"] = b15_sum
            store.save(uid, data)
            self.logger.info("[dancecube] R12 池即时建立（%s）：uid=%s 池 %d 条",
                             data.get("source"), uid, len(data.get("pool") or []))
            return data

        # 老版本建的池里可能还留着定数 20/0 的曲目——那时还没这条口径。
        # 加载时清一次，别等它们慢慢被 FIFO 顶出去。
        pool_now = data.get("pool") or []
        kept = [p for p in pool_now if int(p.get("level") or 0) not in (0, 20)]
        if len(kept) != len(pool_now):
            data["pool"] = kept
            store.save(uid, data)
            self.logger.info(
                "[dancecube] R12 池清理旧定数 20/0：uid=%s 移除 %d 条",
                uid, len(pool_now) - len(kept))

        last = data.get("last_play") or ""
        new = [x for x in recent if (x.get("time") or "") > last]
        new.sort(key=lambda x: x.get("time") or "")
        # 最近 30 局覆盖不到上次进度，说明中间有漏。
        earliest = min((x.get("time") or "" for x in recent), default="")
        has_gap = bool(last and earliest and earliest > last)
        data["gap"] = has_gap
        if has_gap:
            # r30 最早那一局比上次进度还晚 → 中间这段没人补。
            # r30 只回最近 30 局，够不着那段；但全量成绩里有每首歌
            # 打出最高分那次的游玩时间，用它把空档补上，别让池子凭空跳过
            # 几百局（那会让池一直停在旧状态）。
            filler = self._r12_fill_gap(player, last, earliest)
            if filler:
                data, _ = store.roll(data, filler)
                # 补完先落盘：下面 `if new` 不成立时（r30 一条都没新增）
                # 也得让补空档的结果留下，否则下次又要重补一遍
                data["b15_sum"] = b15_sum
                store.save(uid, data)
                self.logger.info(
                    "[dancecube] R12 补空档：uid=%s %s ~ %s 共 %d 局",
                    uid, last, earliest, len(filler))
        if new:
            data, events = store.roll(data, new)
            data["last_play"] = max((x.get("time") or "" for x in recent), default=last)
            data["b15_sum"] = b15_sum
            store.save(uid, data)
            self.logger.info("[dancecube] R12 池滚动：uid=%s 新增 %d 局，池 %d 条",
                             uid, len(new), len(data.get("pool") or []))
        return data

    def _r12_fill_gap(self, player, since, until):
        """取出 (since, until) 之间能补进池的局，按时间升序。

        用全量成绩来补：它只保留每首歌最高分那次的游玩时间，所以这里拿到的
        是「这段时间里打出的最好成绩」，不是完整回放——但比直接跳过这段
        空档强得多，至少池不会停在几百局之前的状态。

        `until` 取 r30 最早那一局的时间，且用严格小于，避免和随后滚入的
        r30 重复计入同一局。
        """
        try:
            scores = player.scores() or []
        except Exception as e:  # noqa: BLE001
            self.logger.warning("[dancecube] 补空档时拉全量成绩失败：%s", safe_error(e))
            return []
        # 既然全量成绩已经在这儿了，顺手登记曲库缺失的官谱谱面。
        # 两路都要：全量成绩盖历史（段位谱、下架曲），最近游玩盖新曲
        # （曲库还没收录但已经在打的）。recent() 有缓存，不会多发请求。
        try:
            lib = self._music_lib()
            added = lib.learn_from_scores(scores)
            added += lib.learn_from_recent(player.recent() or [])
            if added:
                self.logger.info(
                    "[dancecube] 补充表新增 %d 个缺失官谱谱面（来自 uid=%s）",
                    added, player.uid)
        except Exception as e:  # noqa: BLE001
            self.logger.debug("[dancecube] 补充表登记失败：%s", safe_error(e))
        out = [
            g for g in scores
            if valid_item(g)
            and since < (g.get("time") or "") < until
        ]
        out.sort(key=lambda x: x.get("time") or "")
        return out

    def _snapshot_ratio(self, player, mode):
        """【推算战力公式用，不影响任何用户可见的功能】

        每次出图 / 导表时，把当时的 B15/B30 与最近 30 局追加到
        `plugin_data/<插件>/ratio_snapshots.jsonl`，作为反推官方总战力
        LvRatio 合成公式的训练样本。写失败只记一条 warning，绝不打断出图。

        2026-12-02 起样本扩到 B30 + R30：
        - `b30` 战力前 30 首（官谱），`b15` 保留为 b30 的前 15，兼容旧分析脚本
        - `recent` 最近 30 局，带 `musicId` / `ownerType`，可直接筛掉自制谱
        - 每条都带 `time`（该谱面/该局的游玩时间），快照本身带 `day`
        """
        try:
            info = player.info() or {}
            b30 = player.best(30)
            b15 = b30[:15]
            recent = player.recent_songs() or []
            recent_rows = []
            for x in recent:
                recent_rows.append({
                    "time": x.get("time"),
                    "name": x.get("name"),
                    "musicId": x.get("musicId"),
                    "ownerType": x.get("ownerType"),
                    "level": x.get("level"),
                    "acc": x.get("acc"),
                    "float_acc": x.get("float_acc"),
                    "rating": x.get("rating"),
                    "rating_exact": round(x.get("rating_exact") or 0.0, 4),
                })
            ratings = [r["rating"] for r in recent_rows if (r["rating"] or 0) > 0]
            top30 = sorted(ratings, reverse=True)[:30]
            today = datetime.now().strftime("%Y-%m-%d")
            snapshot = {
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "day": today,
                "mode": mode,
                "uid": str(info.get("UserID") or player.uid),
                "lv_ratio": int(info.get("LvRatio") or 0),
                "b15_avg": round(sum(s["rating_exact"] for s in b15) / len(b15), 4) if b15 else 0,
                "b30_avg": round(sum(s["rating_exact"] for s in b30) / len(b30), 4) if b30 else 0,
                "r30_top_avg": round(sum(top30) / len(top30), 4) if top30 else 0,
                "b30": [
                    {
                        "name": s.get("name"),
                        "musicId": s.get("musicId"),
                        "level": s.get("level"),
                        "acc": s.get("acc"),
                        "float_acc": s.get("float_acc"),
                        "rating": s.get("rating"),
                        "rating_exact": round(s.get("rating_exact") or 0.0, 4),
                        "time": s.get("time"),
                    }
                    for s in b30
                ],
                "b15": [
                    {
                        "name": s.get("name"),
                        "level": s.get("level"),
                        "acc": s.get("acc"),
                        "rating": s.get("rating"),
                        "time": s.get("time"),
                    }
                    for s in b15
                ],
                "recent": recent_rows,
            }
            with open(self.data_dir / "ratio_snapshots.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(snapshot, ensure_ascii=False) + "\n")
        except Exception as e:  # noqa: BLE001
            self.logger.warning("战力快照写入失败：%s", safe_error(e))

    async def song(self, ctx: RequestContext, arg: str = ""):
        """查曲目或出全表；优先用完整消息文本剥命令，arg 只做兜底。"""
        if not self.allowed(ctx):
            return
        name = ""
        full = (ctx.text or "").strip()
        if full:
            for prefix in ("/", "／"):
                if full.startswith(prefix):
                    full = full[len(prefix):]
                    break
            for cmd in ("曲目", "查歌", "song", "音乐"):
                if full.startswith(cmd):
                    full = full[len(cmd):].strip()
                    break
            name = full
        if not name:
            name = (arg or "").strip()
        name = re.sub(r"[\s\u3000\u00a0]+", " ", name).strip()
        self.logger.info("曲目查询参数: %r", name)
        if not name:
            yield Text(
                "用法：/曲目 <曲名或ID>\n例如：/曲目 Calavera\n"
                "拉全表：/曲目 官谱全表 、/曲目 自制谱全表"
            )
            return
        kind = CATALOG_KEYS.get(name)
        if kind:
            async for reply in self._send_catalog(kind):
                yield reply
            return
        lib = self._music_lib()
        # 全量补全期间单曲查询会触发探测、和补全线程抢同一把写锁，先拦住
        if lib.probe_busy():
            yield Text(
                "曲库音频正在全量拉取中（%s），请过段时间再查。\n"
                "发 /曲库补全 状态 可看进度。" % lib.probe_status_text()
            )
            return
        try:
            hits = await asyncio.to_thread(lib.find, name, 50)
        except Exception as e:  # noqa: BLE001
            yield Text("曲库查询失败：%s" % safe_error(e))
            return
        if not hits:
            if getattr(lib, "last_busy", False):
                yield Text("曲库正在全量拉取中，请过 3 分钟再试。")
                return
            yield Text("曲库里没有找到含\u300c%s\u300d的曲子。" % name)
            return
        if len(hits) == 1:
            record = await asyncio.to_thread(lib.probe_duration, hits[0])
            yield Text(lib.format(record))
            return
        show = hits[:10]
        lines = []
        for h in show:
            tag = "自制谱" if h.get("source") == "user" else "官谱"
            lines.append("%s（%s · ID %s）" % (h.get("name") or "?", tag, h.get("musicId")))
        raw = getattr(lib, "last_raw_total", len(hits))
        if raw != len(hits):
            head = "共 %d 首（去重后 %d 首），显示前 %d：" % (raw, len(hits), len(show))
        else:
            head = "共 %d 首，显示前 %d：" % (raw, len(show))
        yield Text("%s\n%s\n\n用 /曲目 <ID> 精确查询。" % (head, "\n".join(lines)))

    # ------------------------------------------------------------ 曲库全表
    def _catalog_dir(self) -> Path:
        d = self.tmp_dir / "catalog"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return d

    def _catalog_ttl(self, cfg=None) -> int:
        try:
            minutes = int((cfg or self.config).get("catalog_ttl_minutes", 30) or 30)
        except (TypeError, ValueError):
            minutes = 30
        return max(1, minutes) * 60

    def _catalog_age(self, path):
        try:
            st = path.stat()
            if st.st_size > 0:
                return time.time() - st.st_mtime
        except OSError:
            pass
        return None

    def _build_catalog(self, kind):
        lib = self._music_lib()
        path = self._catalog_dir() / ("%s.xlsx" % kind)
        if kind == "official":
            _, rows, songs = dc_catalog.build_official(lib, str(path))
            return path, rows, songs
        _, rows = dc_catalog.build_user(lib, str(path))
        return path, rows, None

    async def _send_catalog(self, kind: str):
        label = "官谱全表" if kind == "official" else "自制谱全表"
        path = self._catalog_dir() / ("%s.xlsx" % kind)

        age_sec = self._catalog_age(path)
        if age_sec is not None and age_sec < self._catalog_ttl():
            yield Text("%s（%d 分钟前生成，直接复用）" % (label, int(age_sec // 60)))
        else:
            yield Text("正在生成%s，请稍候…" % label, flush=True)
            rows = songs = None
            err = None
            async with self._catalog_lock:
                age_sec = self._catalog_age(path)
                if age_sec is None or age_sec >= self._catalog_ttl():
                    try:
                        path, rows, songs = await asyncio.to_thread(
                            self._build_catalog, kind
                        )
                    except Exception as e:  # noqa: BLE001
                        err = e
            if err is not None:
                yield Text("生成%s失败：%s" % (label, safe_error(err)))
                return
            if rows is None:
                yield Text("%s（刚有人生成好，直接复用）\n%s" % (label, XLSX_NOTE))
            else:
                extra = "，%d 首曲目" % songs if songs else ""
                yield Text("%s已生成：%d 行%s\n%s" % (label, rows, extra, XLSX_NOTE))
            shown = "%s_%s.xlsx" % (label, time.strftime("%Y%m%d"))
            yield File(str(path), shown)

    # ------------------------------------------------------------ 导出成绩
    @staticmethod
    def _export_kind(ctx, arg):
        """从消息里解析导出范围：官谱 / 自制谱 / 天梯 / 战队 / 全部。"""
        text = (ctx.text or "").strip()
        for prefix in ("/", "／"):
            if text.startswith(prefix):
                text = text[len(prefix):]
                break
        for cmd in ("导出成绩", "dcxlsx", "成绩导出"):
            if text.startswith(cmd):
                text = text[len(cmd):].strip()
                break
        text = text or (arg or "").strip()
        if "全民星" in text:
            return "quanmin"
        if "天梯" in text:
            return "ladder"
        if "战队" in text:
            return "team"
        if "官谱" in text:
            return "official"
        if "自制" in text:
            return "user"
        return "all"

    @staticmethod
    def _export_season(ctx, arg):
        """解析分赛季参数：「天梯S5」「S5」「天梯 5」→ 'S5'；没写返回空串。"""
        text = "%s %s" % (ctx.text or "", arg or "")
        m = re.search(r"[Ss]\s*(\d{1,2})(?!\d)", text)
        if m:
            return "S" + m.group(1)
        # 只写数字时必须紧跟「天梯」，免得把别的数字当赛季
        m = re.search(r"天梯\s*(\d{1,2})(?!\d)", text)
        return "S" + m.group(1) if m else ""

    @staticmethod
    def _export_target(ctx, arg):
        """从消息里取对方 ID：独立的 >=5 位数字（赛季 S5 这类不算）。"""
        text = "%s %s" % (ctx.text or "", arg or "")
        hits = re.findall(r"(?<![0-9A-Za-z])(\d{5,})(?![0-9])", text)
        return hits[-1] if hits else ""

    async def export(self, ctx: RequestContext, arg: str = ""):
        if not self.allowed(ctx):
            return
        kind = self._export_kind(ctx, arg)
        season = self._export_season(ctx, arg) if kind == "ladder" else ""
        target = self._export_target(ctx, arg)
        if target and not self.other_query_allowed(ctx):
            yield Text(self._other_query_hint(ctx))
            return
        if kind in MATCH_KINDS:
            label, _t = MATCH_KINDS[kind]
        else:
            label = EXPORT_KINDS.get(kind, EXPORT_KINDS["all"])
        if season:
            label = "%s_%s" % (label, season)
        if self._export_sem is None:
            self._export_sem = asyncio.Semaphore(EXPORT_CONCURRENCY)
        # 排队时先说一声，别让人以为卡住了（acquire 之前没有 await，判断是原子的）
        if self._export_running >= EXPORT_CONCURRENCY:
            yield Text("当前已有 %d 个导出在跑，你的任务已排队，前面的结束后自动开始…"
                       % self._export_running)
        async with self._export_sem:
            self._export_running += 1
            try:
                async for item in self._export_run(ctx, kind, season, label, target):
                    yield item
            finally:
                self._export_running -= 1

    async def _export_run(self, ctx, kind, season, label, target=""):
        """真正干活的部分，已经拿到并发名额。"""
        player, err = await self._player(ctx)
        if not player:
            yield Text(err)
            return
        if target:
            other = dc_client.TargetPlayer(player.api.token, target)
            try:
                info = await asyncio.to_thread(other.info)
            except Exception as e:  # noqa: BLE001
                yield Text("导出失败：%s" % safe_error(e))
                return
            if info.get("IsPrivate"):
                yield Text("导出失败，该玩家已隐藏。")
                return
            if not info.get("UserID"):
                yield Text("导出失败，没有找到 ID 为 %s 的玩家。" % target)
                return
            player = other
            yield Text("正在拉取玩家 %s 的%s并生成 xlsx，请稍候…\n%s"
                       % (target, label, XLSX_NOTE), flush=True)
        else:
            yield Text("正在拉取%s并生成 xlsx，请稍候…\n%s" % (label, XLSX_NOTE),
                       flush=True)
        out_dir = self._export_dir()
        try:
            if kind in MATCH_KINDS:
                path, n, name, role_id = await asyncio.to_thread(
                    export_matches, player, out_dir, kind, season, bool(target)
                )
            else:
                path, n, name, role_id = await asyncio.to_thread(
                    export_scores, player, out_dir, kind
                )
        except Exception as e:  # noqa: BLE001
            yield Text("导出失败：%s" % safe_error(e))
            return
        self.logger.info("成绩导出：%s（角色 %s，%s）%d 条 -> %s", name, role_id, label, n, path)
        if target:
            # 别人的号：不往补充表里登记、也不写战力快照
            yield File(str(path), Path(path).name)
            return
        if kind in MATCH_KINDS:
            # 顺手扫一遍这个号的成绩/最近游玩，把段位曲、下架曲补进补充表；
            # 后台线程跑，不阻塞本次导出（下次导出就能用上新补的曲名）。
            self._spawn_learn(player)
            yield File(str(path), Path(path).name)
            return
        # 导出时全量成绩已在 player 里缓存，这里再取一次不发请求（Player.scores
        # 有内存缓存），顺手把曲库缺失的官谱记进补充表：段位考试谱、已下架曲
        # 都只能从成绩里捞。指纹没变时内部会直接跳过。
        self._spawn_learn(player)
        # 采样要发同步 HTTPS，丢线程池，别堵事件循环
        await asyncio.to_thread(self._snapshot_ratio, player, "export")
        yield File(str(path), Path(path).name, )

    # ------------------------------------------------------------ 收藏
    @staticmethod
    def _favorite_text(ctx, arg):
        """从消息里取「动作 + 参数」：「/收藏 增加 123」→ '增加 123'。"""
        text = (ctx.text or "").strip()
        for prefix in ("/", "／"):
            if text.startswith(prefix):
                text = text[len(prefix):]
                break
        for cmd in ("收藏", "favorite", "我的收藏"):
            if text.startswith(cmd):
                text = text[len(cmd):].strip()
                break
        return text or (arg or "").strip()

    @staticmethod
    def _favorite_action(text):
        """动作归一：add / del / export / ''（认不出）。"""
        low = (text or "").strip()
        if re.search(r"增加|添加|新增|加", low):
            return "add"
        if re.search(r"删除|移除|删", low):
            return "del"
        if re.search(r"导出|成绩|表格", low):
            return "export"
        return ""

    def _fav_name(self, player, music_id):
        try:
            return player.library_names().get(str(music_id)) or "ID %s" % music_id
        except Exception:  # noqa: BLE001
            return "ID %s" % music_id

    async def favorite(self, ctx: RequestContext, arg: str = ""):
        if not self.allowed(ctx):
            return
        text = self._favorite_text(ctx, arg)
        action = self._favorite_action(text)
        player, err = await self._player(ctx)
        if not player:
            yield Text(err)
            return
        if action in ("add", "del"):
            m = re.search(r"\d+", text)
            if not m:
                yield Text("用法：/收藏 增加 <曲目ID>　/收藏 删除 <曲目ID>　/收藏 导出")
                return
            music_id = m.group(0)
            if action == "add":
                async for item in self._favorite_add(player, music_id):
                    yield item
            else:
                async for item in self._favorite_del(player, music_id):
                    yield item
            return
        if action == "export":
            async for item in self._favorite_export(player):
                yield item
            return
        yield Text("用法：/收藏 增加 <曲目ID>　/收藏 删除 <曲目ID>　/收藏 导出")

    async def _favorite_add(self, player, music_id):
        # 加之前必须查账号视角：收藏接口自己不校验可见性，
        # 不拦的话能把看不见的曲目（自制谱、未解锁、已下架）塞进收藏。
        try:
            visible = await asyncio.to_thread(player.visible_music_ids)
        except Exception as e:  # noqa: BLE001
            yield Text("拉取账号可见曲库失败：%s" % safe_error(e))
            return
        if not visible:
            yield Text("拉取账号可见曲库失败，稍后再试。")
            return
        if str(music_id) not in visible:
            yield Text("这首曲目不在该账号的可见曲库里（可能是自制谱、未解锁或已下架），不能加收藏。")
            return
        st, d = await asyncio.to_thread(player.add_favorite, music_id)
        name = self._fav_name(player, music_id)
        if st == 200:
            yield Text("已加入收藏：%s" % name)
        elif st == 400:
            yield Text("这首曲目已经在收藏里了：%s" % name)
        else:
            yield Text("添加失败：%s" % safe_error(str(d)))

    async def _favorite_del(self, player, music_id):
        # 服务端对「删不存在的」也返回成功，先查一遍列表才能给出准话
        try:
            favs = await asyncio.to_thread(player.favorites)
        except Exception as e:  # noqa: BLE001
            yield Text("拉取收藏列表失败：%s" % safe_error(e))
            return
        if str(music_id) not in {x["musicId"] for x in favs}:
            yield Text("这首曲目本来就不在收藏里：%s"
                       % self._fav_name(player, music_id))
            return
        st, d = await asyncio.to_thread(player.del_favorite, music_id)
        name = self._fav_name(player, music_id)
        if st == 200:
            yield Text("已从收藏移除：%s" % name)
        elif st == 400:
            yield Text("这首曲目本来就不在收藏里：%s" % name)
        else:
            yield Text("移除失败：%s" % safe_error(str(d)))

    async def _favorite_export(self, player):
        try:
            favs = await asyncio.to_thread(player.favorites)
        except Exception as e:  # noqa: BLE001
            yield Text("拉取收藏列表失败：%s" % safe_error(e))
            return
        ids = [x["musicId"] for x in favs]
        if not ids:
            yield Text("收藏列表是空的，先用 /收藏 增加 <曲目ID> 加几首。")
            return
        # 这句原来缩进在 `if not ids:` 块里、且写在 `return` 之后，
        # 属于永远执行不到的死代码——收藏导出因此一直没有过程提示
        # （1.3.0 引入，2026-12-29 发现）。
        yield Text("正在导出 %d 首收藏曲目的成绩，请稍候…\n%s"
                   % (len(ids), XLSX_NOTE), flush=True)
        out_dir = self._export_dir()
        try:
            path, n, name, role_id = await asyncio.to_thread(
                export_scores, player, out_dir, "favorites", ids
            )
        except Exception as e:  # noqa: BLE001
            yield Text("导出失败：%s" % safe_error(e))
            return
        self.logger.info("收藏导出：%s（角色 %s）%d 条 -> %s",
                         name, role_id, n, path)
        yield File(str(path), Path(path).name)

    # ------------------------------------------------------------ 谱面推送
    def _export_dir(self, cfg=None) -> str:
        """导出目录固定在插件数据目录内；配置的路径越界时忽略。"""
        base = self.data_dir.resolve()
        raw = str((cfg or self.config).get("export_dir") or "").strip()
        if raw:
            try:
                p = Path(raw).expanduser().resolve()
                if os.path.commonpath([str(p), str(base)]) == str(base):
                    p.mkdir(parents=True, exist_ok=True)
                    return str(p)
            except (ValueError, OSError):
                pass
            self.logger.warning(
                "[dancecube] export_dir 不在插件数据目录内，已忽略：%s", raw
            )
        out = base / "export"
        out.mkdir(parents=True, exist_ok=True)
        return str(out)

    def _is_owner(self, ctx: RequestContext) -> bool:
        owner = str(self._cfg(ctx).get("owner_qq") or "").strip()
        return bool(owner) and ctx.user_id == owner

    async def backfill(self, ctx: RequestContext, arg: str = ""):
        """曲库音频全量补全：批量探测缺时长/码率的自制谱（官谱没有 audioUrl，补不了）。"""
        if not self.allowed(ctx):
            return
        if not self._is_owner(ctx):
            yield Text("只有主控可以触发曲库补全。")
            return
        lib = self._music_lib()
        sub = (arg or "").strip().lower()
        if sub in ("状态", "status"):
            yield Text("曲库补全：" + lib.probe_status_text())
            return
        if sub in ("停止", "stop"):
            if not lib.probe_busy():
                yield Text("当前没有在跑的全量拉取。")
                return
            lib.stop_probe()
            yield Text("已请求停止，当前这首跑完就退出。")
            return
        if lib.probe_busy():
            yield Text("已经在跑了：" + lib.probe_status_text())
            return
        yield Text(
            "已开始全量拉取（后台跑，不占聊天）。\n"
            "拉取期间单曲查询会提示稍后再试，进度用 /曲库补全 状态 查。"
        )
        asyncio.create_task(self._run_backfill(ctx))

    async def _run_backfill(self, ctx: RequestContext):
        """后台跑批量探测，结束后把结果推回原会话。"""
        lib = self._music_lib()
        try:
            done, failed, total = await asyncio.to_thread(lib.probe_all_missing)
        except Exception as e:  # noqa: BLE001
            self.logger.warning("曲库补全异常：%s", e)
            await self._notify(ctx, [Text("曲库补全失败：%s" % safe_error(e))])
            return
        if done < 0:
            return
        fails = lib.probe_fail_summary()
        if failed:
            self.logger.warning(
                "[dancecube] 曲库补全完成 %d/%d，失败 %d：%s",
                done, total, failed, fails or "原因未记录",
            )
        else:
            self.logger.info("[dancecube] 曲库补全完成 %d/%d，全部成功", done, total)
        text = "曲库补全完成：%d/%d，失败 %d。补到的时长/码率直接写回缓存。" % (done, total, failed)
        if fails:
            text += "\n失败原因：" + fails
        await self._notify(ctx, [Text(text)])

    async def push_toggle(self, ctx: RequestContext, arg: str = ""):
        """打开/关闭/查看当前会话的谱面更新推送。

        权限按场景分：群聊要有权限才开（一个人能把整个群塞满推送），
        私聊谁都能开自己的——只影响他自己，没有理由拦。
        """
        low = (arg or "").strip().lower()
        group = bool(ctx.is_group)
        where = "本群" if group else "你"
        if not self.allowed(ctx):
            return
        if low in ("开", "on", "开启", "打开", "订阅"):
            if group and not self._is_owner(ctx):
                yield Text("只有主控可以给本群开启谱面推送；私聊里可以直接开。")
                return
            if not ctx.origin:
                yield Text("拿不到会话标识，开启失败。")
                return
            self._push.set_enabled(ctx.origin, True)
            yield Text(
                "%s已开启谱面更新推送：每天 10:05–10:25 检测到更新就发送到这里。" % where
            )
            return
        if low in ("关", "off", "关闭", "退订"):
            if group and not self._is_owner(ctx):
                yield Text("只有主控可以关闭本群的谱面推送；私聊里可以直接关。")
                return
            if self._push.set_enabled(ctx.origin, False):
                yield Text("已关闭谱面更新推送。")
            else:
                yield Text("这里本来就没开推送。")
            return
        if self._push.is_enabled(ctx.origin):
            yield Text("%s已开启谱面更新推送（每天 10:05–10:25，有更新才发）。" % where)
        else:
            hint = (
                "主控可用「/曲目推送 开」开启。"
                if group
                else "发「/曲目推送 开」就能开。"
            )
            yield Text("%s未开启谱面更新推送。%s" % (where, hint))

    async def push_now(self, ctx: RequestContext, arg: str = ""):
        """手动触发一次「刷新曲库 → 推送变更」，只有主控能用。

        三档刷新强度，按「要不要等」分开：

        - 无参：官谱快路径（账号并集，约 2 秒），自制谱丢后台补刷
        - `全量`：官谱走排行榜翻页（约 73 秒），带回封面；自制谱仍丢后台
        - `全部`：官谱快路径 + 自制谱**前台**刷完（约 55 秒）

        `全量` 和 `全部` 管的是两件不同的事，别混。两种官谱刷新都会和旧缓存
        双向合并，所以**不会**把已有的封面抹掉，条数也不会从 1040 缩回 940。

        当前会话的推送内容走 yield（被动回复），不走 notifier：`_emit` 是
        「攒一条文本、等下一条到来才发」，而 notifier 是独立通道、立刻发出，
        会让推送内容抢在「正在刷新…」前面到达。
        """
        if not self.allowed(ctx):
            return
        if not self._is_owner(ctx):
            yield Text("只有主控可以手动推送曲库更新。")
            return
        with_user = (arg or "").strip() in ("全部", "all", "含自制谱")
        full = (arg or "").strip() in ("全量", "full", "含封面")
        if full and not with_user:
            yield Text("正在全量刷新官谱（排行榜翻页，约 70 秒），请稍等…",
                       flush=True)
        else:
            yield Text("正在刷新官谱并检查变更…" if not with_user
                       else "正在刷新官谱与自制谱并检查变更（自制谱较慢，请稍等）…",
                       flush=True)
        lib = self._music_lib()
        try:
            old = await asyncio.to_thread(self._snapshot, lib)
            # 官谱有三档刷新强度，按「要不要等」来选：
            #   /立即推送        → 快路径（账号并集，2 秒）
            #   /立即推送 全量   → 排行榜翻页（73 秒），带回封面
            #   /立即推送 全部   → 快路径官谱 + 前台刷自制谱（55 秒）
            # 注意「全部」只刷自制谱，不跑排行榜——那是另一件事，别混。
            ok = await asyncio.to_thread(lib.refresh_official, not full)
            if not ok:
                yield Text("官谱刷新失败：%s" % (getattr(lib, "last_error", "") or "原因未知"))
                return
            if with_user:
                ok = await asyncio.to_thread(lib.refresh_user)
                if not ok:
                    yield Text("自制谱刷新失败：%s"
                               % (getattr(lib, "last_error", "") or "原因未知"))
                    return
            new = await asyncio.to_thread(self._snapshot, lib)
            self._record_changes(old, new)
        except Exception as e:  # noqa: BLE001
            yield Text("刷新失败：%s" % safe_error(e))
            return
        if not self._push.peek_pending():
            yield Text("曲库没有变化，不推送。")
            return
        ok, text = await self._push_pending(exclude_umo=ctx.origin, want_text=True)
        if text:
            yield Text(text)
        if ok:
            yield Text("曲库更新已推送。")
        else:
            yield Text("推送失败，变更已保留，定时任务稍后会自动重试。")
        if not with_user:
            # 自制谱慢（翻页 + 限速），普通模式和「全量」都丢后台补刷，
            # 别让这条指令继续等；只有「全部」是前台等它跑完。
            self._refresh_user_bg()

    def _refresh_user_bg(self):
        """后台补刷自制谱；有变更就沿用正常推送通道再发一条。

        刷新期间 `_LOAD_LOCK` 被占，但 `load_user` 在拿不到锁时会退回旧缓存
        （不报错、不阻塞），对查询的影响只是「晚半分钟看到新曲」。
        """

        async def run():
            lib = self._music_lib()
            try:
                old = await asyncio.to_thread(self._snapshot, lib)
                ok = await asyncio.to_thread(lib.refresh_user)
                if not ok:
                    self.logger.warning("[dancecube] 自制谱后台刷新失败：%s",
                                        getattr(lib, "last_error", "") or "原因未知")
                    return
                new = await asyncio.to_thread(self._snapshot, lib)
                self._record_changes(old, new)
                if not self._push.peek_pending():
                    return
                if await self._push_pending():
                    self.logger.info("[dancecube] 自制谱变更已补推")
            except Exception as e:  # noqa: BLE001
                self.logger.warning("[dancecube] 自制谱后台刷新异常：%s", safe_error(e))

        task = asyncio.create_task(run())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    # ------------------------------------------------------------ 生命周期
    def _ensure_music_cache(self, bundled_dir):
        if not bundled_dir:
            return
        bundled = Path(bundled_dir)
        dest = self.data_dir / "music"
        if not bundled.is_dir():
            return
        try:
            dest.mkdir(parents=True, exist_ok=True)
            for src in bundled.glob("*.json"):
                target = dest / src.name
                if not target.exists():
                    shutil.copy(src, target)  # 用 copy 不用 copy2：让 mtime 变成此刻
        except OSError as e:
            # 首次安装拷不进内置曲库，之后只能靠网络刷新，日志得留一笔
            self.logger.warning("[dancecube] 内置曲库复制失败（%s）：%s", dest, safe_error(e))

    def _music_lib(self):
        if self._mlib is None:
            self._mlib = dc_music.MusicLib(
                str(self.data_dir / "music" / "music_library.json"),
                str(self.data_dir.parent),
                logger=self.logger,
                # 只让部署者点名的账号参与拉曲库；没配就只用第一个
                library_uids=self._cfg().get("library_uids") or [],
            )
        return self._mlib

    # ------------------------------------------------------------ 定时刷新
    def start(self):
        """启动曲库定时刷新（需要运行中的事件循环，插件初始化时调用）。"""
        if self._sched_task is not None and not self._sched_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.logger.warning("[dancecube] 没有运行中的事件循环，跳过定时刷新")
            return
        self._sched_task = loop.create_task(self._scheduler_loop())
        self.logger.info(
            "[dancecube] 曲库定时刷新已启动（10:05-10:25 随机时刻刷新检测，检测完立即推送）")

    async def _scheduler_loop(self):
        """每天 10:05-10:25 随机时刻刷新检测一次，检测完**立即**推送。

        2026-12-15 改：原先拆成「07:30-08:00 刷新 + 08:30-09:00 推送」两个窗口，
        中间隔半小时。现在合成一次——随机时刻一到就刷新，刷完立刻推，
        用户不用在第二个窗口再等。

        不能用「睡到 10:xx 一次长 sleep」：中间只要重启一次，长 sleep 就被
        CancelledError 掐断，当天的检测会整段丢掉（2026-11-27 重启三次，
        08:00 没推）。进度落在 push_targets.json 里，重启后能接着做。

        两段进度各管一件事，所以刷新完崩溃、重启后仍会补推：
        - `refreshed`：今天已经刷过（变更已写进 pending）
        - `pushed`：今天的变更已经推完

        空闲时每 5 分钟醒一次就够——只有一个时间窗，1 分钟的精度毫无意义，
        反而让整点附近白转几百圈；临近窗口（±10 分钟）再加密到 30 秒，
        保证窗口开启后不会等太久。
        """
        # 刷新窗口 10:05-10:25，每天随机一次
        run_at = None
        while True:
            sleep_s = 300
            try:
                now = datetime.now()
                today = now.strftime("%Y-%m-%d")
                prog = self._push.get_progress()

                # 1) 今天该跑了吗（10:05-10:25 随机）
                if run_at is None or run_at.date() != now.date():
                    base = now.replace(hour=10, minute=5, second=0, microsecond=0)
                    run_at = base + timedelta(minutes=random.randint(0, 20))
                    if run_at <= now and prog["refreshed"] != today:
                        # 已经过了随机时刻，但今天还没刷 → 立刻补
                        run_at = now

                # 2) 到点先刷新检测
                if prog["refreshed"] != today and now >= run_at:
                    await self._refresh_libraries()
                    self._push.set_progress("refreshed", today)
                    prog = self._push.get_progress()

                # 3) 检测完立即推送，不等第二个窗口。
                #    条件写成「今天已刷新」而不是「到了 push_at」：这样刷新完
                #    刚好重启也不会漏推，下一次醒来直接补上。
                if prog["refreshed"] == today and prog["pushed"] != today:
                    # 只有真的推出去了才记进度；全部失败时 _push_pending 会保留
                    # pending，下一轮自动重试
                    if await self._push_pending():
                        self._push.set_progress("pushed", today)
                        self.logger.info("[dancecube] 今日曲库更新已推送")
                    else:
                        # 留个痕：否则「框架静默 skip」和「根本没跑」在日志里分不清
                        self.logger.info(
                            "[dancecube] 今日曲库推送未完成，最快 %d 秒后重试", 30)

                # 还没到点，按「离窗口还有多久」决定醒来间隔：
                # 10 分钟内 → 30 秒；否则 5 分钟
                if prog["refreshed"] != today and run_at:
                    left = (run_at - now).total_seconds()
                    if 0 <= left <= 600:
                        sleep_s = 30
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.logger.warning("[dancecube] 定时任务异常：%s", e)

            await asyncio.sleep(sleep_s)

    async def _refresh_with_backoff(self, lib, fn, label):
        """失败后退避重试：1、2、4、8、16 分钟，总预算 30 分钟。

        原来是固定 sleep 30 分钟重试，两个问题：
        - 第一次失败就要干等半小时，期间推送被这条协程挡住
        - 半小时后又失败一次，当天基本没机会了

        指数退避既能在「偶发网络抖动」时几秒内恢复，又不会在
        「接口真的挂了」时把日志刷爆（总预算封顶）。
        """
        delays = [60, 120, 240, 480, 960]
        ok = await asyncio.to_thread(fn)
        for i, wait in enumerate(delays, 1):
            if ok:
                return True
            self.logger.warning(
                "[dancecube] %s刷新失败（第 %d 次），%d 分钟后再试（%s）",
                label, i, wait // 60, getattr(lib, "last_error", "") or "原因未知")
            await asyncio.sleep(wait)
            ok = await asyncio.to_thread(fn)
        if not ok:
            self.logger.error(
                "[dancecube] %s刷新连续失败 %d 次，今天的曲库停在旧数据（%s）",
                label, len(delays) + 1,
                getattr(lib, "last_error", "") or "原因未知")
        return ok

    async def _refresh_libraries(self):
        """官谱先刷、再刷自制谱；刷新前后各拍一次快照，差异记入 pending。

        两种谱面互相独立：官谱失败不该连累自制谱，反之亦然。
        """
        lib = self._music_lib()
        old = await asyncio.to_thread(self._snapshot, lib)

        ok = await self._refresh_with_backoff(lib, lib.refresh_official, "官谱")
        if ok:
            # 三条路，日志要能分清走的是哪条：
            #   曲风分类 —— 排行榜按 2/4/5/6 翻，自带曲风，免 token（首选）
            #   排行榜   —— musicIndex=0 全量，曲风要并集补（兜底）
            #   账号并集 —— 要 token，只有账号视角能看到的那部分（最后手段）
            src = getattr(lib, "last_official_source", "") or "未知"
            if src in ("曲风分类", "排行榜"):
                self.logger.info(
                    "[dancecube] 官谱已定时刷新（%s：%d 页全量，"
                    "补回物量 %d + 曲风 %d）",
                    src, getattr(lib, "last_ranking_pages", 0),
                    getattr(lib, "last_combo_filled", 0),
                    getattr(lib, "last_genre_from_union", 0))
            else:
                self.logger.info("[dancecube] 官谱已定时刷新（%s：%d 个账号）",
                                 src, getattr(lib, "last_union_accounts", 0))
            # 主曲库刷完再补两路：指定账号的独占曲（Accredit=5 那种），
            # 以及玩家成绩里发现的段位考试谱/下架曲
            await self._supplement_from_view(lib)
            await self._supplement_from_scores(lib)

        ok = await self._refresh_with_backoff(lib, lib.refresh_user, "自制谱")
        if ok:
            self.logger.info("[dancecube] 自制谱已定时刷新")

        # 哪怕有一个失败了，也要把成功的部分记下来，否则今天的变更白丢
        new = await asyncio.to_thread(self._snapshot, lib)
        self._record_changes(old, new)

    def _snapshot(self, lib) -> dict:
        """直接读缓存文件得到 {MusicID: 曲名}，不触发加载或请求。"""
        out = {}
        for key, path in (("official", lib.official_path()), ("user", lib.user_path())):
            items = {}
            try:
                with open(path, encoding="utf-8") as f:
                    for x in json.load(f):
                        if not isinstance(x, dict):
                            continue
                        mid = str(x.get("MusicID") or x.get("musicId") or "")
                        if mid:
                            items[mid] = str(x.get("Name") or x.get("name") or mid)
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as e:
                # 快照读不到就检测不出变更，推送会变成「今天没更新」——得留下原因
                self.logger.warning(
                    "[dancecube] 曲库快照读取失败（%s）：%s", Path(path).name, safe_error(e)
                )
            out[key] = items
        return out

    def _record_changes(self, old, new):
        changes = {}
        for key in ("official", "user"):
            o, n = old.get(key) or {}, new.get(key) or {}
            changes[key + "_new"] = [n[k] for k in n if k not in o]
            changes[key + "_gone"] = [o[k] for k in o if k not in n]
        if not any(changes.values()):
            return
        changes["date"] = datetime.now().strftime("%Y-%m-%d")
        self._push.save_pending(changes)
        self.logger.info(
            "[dancecube] 曲库变更：官谱 +%d/-%d，自制谱 +%d/-%d（检测完立即推送）",
            len(changes["official_new"]),
            len(changes["official_gone"]),
            len(changes["user_new"]),
            len(changes["user_gone"]),
        )

    @staticmethod
    def _format_changes(pending) -> str:
        date = str(pending.get("date") or "")[5:] or datetime.now().strftime("%m-%d")
        lines = ["【舞立方 · 曲库更新 %s】" % date]
        for key, label in (
            ("official_new", "官谱新增"),
            ("official_gone", "官谱下架"),
            ("user_new", "自制谱新增"),
            ("user_gone", "自制谱下架"),
        ):
            items = pending.get(key) or []
            if items:
                lines.append("%s %d 首：%s" % (label, len(items), "、".join(items)))
        # 全表指令跟着「哪一类真的变了」走：只有自制谱动过就别让人去翻官谱。
        # 两类都变 → 各占一行，群聊里缩进不可靠，不硬对齐。
        changed = [
            name for name, key in (("官谱", "official"), ("自制谱", "user"))
            if pending.get(key + "_new") or pending.get(key + "_gone")
        ]
        if len(changed) == 1:
            lines.append("完整列表：/曲目 %s全表" % changed[0])
        elif len(changed) == 2:
            for name in changed:
                lines.append("%s完整列表：/曲目 %s全表" % (name, name))
        return "\n".join(lines)

    async def _push_pending(self, exclude_umo: str = "", want_text: bool = False):
        """把当天的曲库变更推给所有已开启的会话，推完即清。

        返回 True 表示可以记「今天推过了」；返回 False 表示还该重试
        （没配置 notifier、没有订阅目标、或者全部会话都失败）。
        `want_text=True` 时返回 `(ok, text)`，text 是格式化好的变更内容，
        供调用方走被动回复，避免和 notifier 抢顺序。

        已知限制（qq_official 平台，2026-11-27 实测）：
        框架的 `send_by_session` 对群聊要求「会话 scene 已缓存 + 有 msg_id」，
        而这个缓存原本只在收到群消息时才填充。AstrBot 4.29.4 起
        `remember_session_scene()` 是公开方法，`main.py` 的 `_ensure_push_scene`
        会在推送前把它补上，所以重启后群里没人说话也能推；补不上时
        调度循环仍会每分钟重试一次。
        """
        def _ret(ok, text=""):
            return (ok, text) if want_text else ok

        if not self.notifier:
            self.logger.warning("[dancecube] 没有配置 notifier，曲库更新无法推送")
            return _ret(False)
        # 先看有没有内容，别白跑一趟 take_pending（它会把 pending 清掉）
        pending = self._push.peek_pending()
        if not pending:
            return _ret(True)  # 没内容也算「今天这件事做完了」
        targets = self._push.enabled_targets()
        if not targets:
            # 没人订阅：不清 pending，等有人开了再推
            self.logger.info("[dancecube] 有曲库变更但没有已开启的会话，暂不推送")
            return _ret(True)

        pending = self._push.take_pending()
        if not pending:
            return _ret(True)
        text = self._format_changes(pending)
        sent = 0
        failed = 0
        skipped = 0
        me = (exclude_umo or "").strip()
        for t in targets:
            umo = str(t.get("umo") or "").strip()
            if not umo:
                continue
            if me and umo == me:
                skipped += 1   # 当前会话由调用方自己回，不算失败
                continue
            try:
                await self.notifier(RequestContext(user_id="", origin=umo), [Text(text)])
                sent += 1
            except Exception as e:  # noqa: BLE001
                failed += 1
                self.logger.warning("[dancecube] 推送失败（%s）：%s", umo, safe_error(e))
        # 用「真的发出去了几个」判断，不能用 len(targets)：那是目标数，不是成功数，
        # 部分失败也会报「推送到 N 个会话」；umo 为空的目标更是既不发也不算失败。
        if not sent and not skipped:
            # 一个都没出去：保留变更，下次再试，避免一口气全丢
            self._push.save_pending(pending)
            self.logger.warning(
                "[dancecube] 全部推送失败（%d 个目标），变更保留到下次重试", failed
            )
            return _ret(False)
        if failed:
            self.logger.info(
                "[dancecube] 曲库更新已推送到 %d 个会话（%d 个失败）", sent, failed
            )
        else:
            self.logger.info("[dancecube] 曲库更新已推送到 %d 个会话", sent)
        return _ret(True, text)

    def terminate(self):
        if self._sched_task is not None:
            try:
                self._sched_task.cancel()
            except Exception:  # noqa: BLE001
                pass
            self._sched_task = None
        for task in list(self._pending.values()):
            try:
                task.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._pending.clear()
        for task in list(self._bg_tasks):
            try:
                task.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._bg_tasks.clear()
