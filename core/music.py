# -*- coding: utf-8 -*-
"""舞立方曲库查询：官谱 + 商店自制谱。

官谱：GetValidMusicList（950 首）
自制谱：GetGoodsMusic（商店在售，6000+ 首，带作者、标签、价格、点赞）

谱面展示规则（和游戏内商品详情一致）：
  经典谱：[初]基础(14) / [中]进阶(11) / [高]专家(13)
  show+ ：show+传奇(17)
  定数为 0 也要显示；未填的标「未填」。
排序按档位（初/中/高），不按定数——自制谱的定数是作者自填的，
初级定数比高级高是正常现象。
"""
import glob
import json
import threading

import os
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from tinytag import TinyTag

from . import NullLogger
from . import net

try:  # 简繁互搜：没装 zhconv 时退化为原文比较
    from zhconv import convert as _zh_convert
except ImportError:  # pragma: no cover
    _zh_convert = None


# 日文异体字：zhconv 只处理繁简，不管这些日式写法，搜「收容所」会漏掉「収容所」
_JA_VARIANTS = str.maketrans({
    "収": "收", "増": "增", "対": "对", "発": "发", "実": "实", "変": "变",
    "広": "广", "売": "卖", "読": "读", "気": "气", "県": "县", "戦": "战",
    "検": "检", "験": "验", "権": "权", "済": "济", "聴": "听", "仏": "佛",
    "伝": "传", "帰": "归", "闘": "斗", "駅": "驿", "駆": "驱", "雑": "杂",
    "霊": "灵", "騒": "骚", "鶏": "鸡", "齢": "龄", "歴": "历", "塩": "盐",
})


# 西里尔字母 → 拉丁形近字母：用拉丁键盘打俄语曲名（如 haw paccbet）也能搜到 Наш Рассвет
_CYRILLIC_LATIN = str.maketrans({
    "А": "a", "В": "b", "Е": "e", "К": "k", "М": "m", "Н": "h", "О": "o",
    "Р": "p", "С": "c", "Т": "t", "У": "y", "Х": "x", "Ш": "w", "Щ": "w",
    "а": "a", "в": "b", "е": "e", "к": "k", "м": "m", "н": "h", "о": "o",
    "р": "p", "с": "c", "т": "t", "у": "y", "х": "x", "ш": "w", "щ": "w",
})


def _norm_text(text):
    """搜索归一化：简繁统一到简体，日文异体字归一，西里尔字母转拉丁形近字，并忽略大小写。"""
    s = (text or "").strip()
    if _zh_convert is not None:
        try:
            s = _zh_convert(s, "zh-hans")
        except Exception:  # noqa: BLE001
            pass
    s = s.translate(_JA_VARIANTS).translate(_CYRILLIC_LATIN)
    return s.lower()

# 时长缓存的读-改-写要串行，否则并发探测会互相覆盖
_WRITE_LOCK = threading.Lock()
# 自制谱全量拉取约 56 秒，并发请求只让一个真的去拉
_LOAD_LOCK = threading.Lock()
# 官谱刷新用独立锁，避免和自制谱互相卡住
_OFFICIAL_LOCK = threading.Lock()


class LibraryBusy(RuntimeError):
    """曲库正在后台全量拉取，暂时没有可用缓存。"""

BASE = "https://dancedemo.shenghuayule.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
OFFICIAL_TTL = 24 * 3600
USER_TTL = 6 * 3600

HIDDEN_SONG_IDS = {"3461", "672", "833", "4023", "4024", "4025", "6873", "6874", "6875"}

# 曲库视角按账号授权走：不同账号 GetValidMusicList 返回的条数并不一致
# （实测 940 / 1040 / 1042），差的是「该账号的机台能看到的曲目」。
# 实测那 100 首差异曲目 94 首至今仍有人在打，所以刷新要做**并集**，不能只取一个账号。
PREFERRED_LIB_UID = "664422"

SHOW_TYPE = {101: "基础", 102: "进阶", 103: "专家", 104: "大师", 105: "传奇"}
CLASSIC_TIER = {0: "初级", 1: "中级", 2: "高级"}
CLASSIC_RAW = {11: "基础", 12: "进阶", 13: "专家", 14: "大师", 15: "传奇"}


def _tier_short(tier):
    return {"初级": "初", "中级": "中", "高级": "高"}.get(tier, "")


def _load_token_entries(plugin_data_dir):
    """返回 [(uid, token, expires)]，主号优先、其次按过期时间从新到旧。

    顺序很重要：`_fetch` 取第一个成功的 token，谁排前面，拉到的就是谁的曲库视角。
    """
    pattern = os.path.join(
        plugin_data_dir, "astrbot_plugin_dancecube", "tokens", "*.json"
    )
    rows = []
    for path in sorted(glob.glob(pattern)):
        try:
            with open(path, encoding="utf-8") as f:
                tok = json.load(f)
            if not tok.get("access_token"):
                continue
            rows.append((
                str(tok.get("userId") or ""),
                tok["access_token"],
                str(tok.get("expires") or ""),
            ))
        except (OSError, ValueError):
            continue

    def _by_expiry(group):
        return sorted(group, key=lambda r: r[2], reverse=True)  # 新过期时间的排前面

    preferred = _by_expiry([r for r in rows if r[0] == PREFERRED_LIB_UID])
    rest = _by_expiry([r for r in rows if r[0] != PREFERRED_LIB_UID])
    return preferred + rest


def _load_tokens(plugin_data_dir):
    """返回所有可用 token，主号优先。"""
    return [tok for _uid, tok, _exp in _load_token_entries(plugin_data_dir)]


def _find_token(plugin_data_dir):
    tokens = _load_tokens(plugin_data_dir)
    return tokens[0] if tokens else None


# 自制谱是按页拉的，pagesize=1000 时单页实测 2.5MB 上下（2B 的曲名、标签、
# 音频直链都在里面）。用 _api 默认的 2MB 上限会直接把每一页都判成超限，
# 自制谱永远刷不进去，所以这里单独放宽到 8MB。
USER_PAGE_MAX_BYTES = 8 << 20


def _api(path, token, params=None, max_bytes=None):
    if not token:
        raise RuntimeError("曲库尚未初始化，请先让任意用户执行 /舞立方登录")
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Authorization": "Bearer " + token}
    )
    with net.urlopen(req, timeout=40) as r:
        return net.read_json_body(r, max_bytes=max_bytes or net.MAX_API_BYTES)


def _atomic_json(path, data):
    """原子写 JSON：先写临时文件再 replace，避免并发读到半截。

    成功返回 True。写缓存失败不该让整次刷新失败（内存里已经是新数据），
    但调用方要能据返回值记一笔——以前这里静默吞掉 OSError，
    「刷新成功但重启回旧数据」这种问题在日志里连个影子都没有。
    """
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _norm_levels(items):
    """统一谱面结构：{tier, raw, level, combo, isShow}。

    MusicLev = -1 的经典谱面官方没标档位、游戏里无法游玩，直接排除；
    show+ 谱面不受此限制。
    """
    out = []
    for it in items or []:
        lev_new = int(it.get("MusicLevNew") or 0)
        old = it.get("MusicLev")
        if old is None:
            old = it.get("MusicLevOld")
        try:
            old = int(old)
        except (TypeError, ValueError):
            old = -1
        level = int(it.get("MusicLevel") or it.get("MusicRank") or 0)
        combo = int(it.get("MusicCombo") or it.get("ComboCount") or 0)

        if lev_new >= 100:
            tier, raw = "show+", SHOW_TYPE.get(lev_new, str(lev_new))
        elif old in CLASSIC_TIER:
            tier, raw = CLASSIC_TIER[old], CLASSIC_RAW.get(lev_new, "经典")
        else:
            # MusicLev = -1（没标档位）。有定数或物量说明是真实谱面，
            # 两个都没有才是占位条目（游戏里玩不到）
            if level <= 0 and combo <= 0:
                continue
            tier, raw = "", CLASSIC_RAW.get(lev_new, "经典")

        out.append(
            {
                "tier": tier,
                "raw": raw,
                "level": level,
                "combo": combo,
                "isShow": lev_new >= 100,
                "levNew": lev_new,
                "order": old if old in (0, 1, 2) else 9,
                "isBad": bool(it.get("IsBad")),
            }
        )
    # 经典按 MusicLevNew（11-15）升序，show+ 排在最后
    return sorted(out, key=lambda x: (x["isShow"], x.get("levNew") or 0))


def level_label(lv):
    """生成 [初]基础(14) / [秀]大师(18) / [S+]传奇(17) 这样的标签。"""
    if lv["isShow"]:
        name = "[S+]%s" % (lv["raw"] or "")
    elif lv["tier"]:
        name = "[%s]%s" % (_tier_short(lv["tier"]), lv["raw"])
    else:
        # 舞立方秀专属，二代机玩不了
        name = "[秀]%s" % (lv["raw"] or "")
    if lv["level"] > 0:
        name += "(%d)" % lv["level"]
    elif lv["level"] == 0:
        name += "(0)"
    else:
        name += "(未填)"
    return name


def _norm_official(song):
    return {
        "source": "official",
        "name": song.get("Name") or "?",
        "musicId": song.get("MusicID"),
        "levels": _norm_levels(song.get("MusicItemList")),
        "price": None,
        "like": None,
        "ownerId": None,
        "ownerName": "",
        "tags": [],
        # 曲风：1 国语 / 3 韩文 / 4 欧美 / 6 其他
        "categoryNew": song.get("MusicCategoryNew"),
    }


def _norm_user(item):
    return {
        "source": "user",
        "name": item.get("GoodsName") or "?",
        "musicId": item.get("MusicID"),
        "levels": _norm_levels(item.get("LevelList")),
        "price": item.get("PriceSale"),
        "like": item.get("LikeCount"),
        "ownerId": item.get("OwnerID"),
        "ownerName": item.get("OwnerName") or "",
        "tags": item.get("TagList") or [],
        "hasShow": bool(item.get("HasShow")),
        "intro": item.get("GoodsIntro") or "",
        "audioUrl": item.get("AudioUrl") or "",
    }


def _brief(exc, limit=120):
    """异常压成一行短文本：日志和补全汇总都要用，太长会刷屏。"""
    s = "%s: %s" % (type(exc).__name__, exc)
    s = " ".join(s.split())
    return s[:limit] + ("…" if len(s) > limit else "")


def _probe_audio(url):
    """下载音频读一次时长与体积（按需兜底，约 1 秒）。只允许白名单域名，上限 64MB。

    返回 ``((时长秒, 文件字节数), "")``；失败返回 ``(None, 失败原因)``。
    体积是算码率的唯一来源，所以和时长一起返回，别只拿时长。
    失败原因会进补全汇总和日志——以前这里直接吞异常，出问题只能看到一个
    光秃秃的「失败」，排查全靠猜。
    """
    import tempfile

    # net 只放行 https（安全策略）；个别 AudioUrl 写的是 http，同域升级即可
    if url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    # tinytag 按扩展名挑解析器，临时文件要带上原扩展名
    suffix = os.path.splitext(urllib.parse.urlsplit(url).path)[1].lower()
    if suffix not in (".mp3", ".m4a", ".mp4", ".ogg", ".flac", ".wav", ".wma"):
        suffix = ".mp3"
    fd, path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    try:
        net.download_file(url, path, max_bytes=64 << 20, timeout=60)
        size = os.path.getsize(path)
        tag = TinyTag.get(path)
        if tag is None or not tag.duration:
            return None, "音频解析不出时长（直链失效或格式不支持）"
        return (round(float(tag.duration), 1), size), ""
    except Exception as e:  # noqa: BLE001
        return None, _brief(e)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


class MusicLib:
    def __init__(self, cache_path, plugin_data_dir, logger=None, library_uids=None):
        self.cache_path = cache_path
        self.plugin_data_dir = plugin_data_dir
        self.logger = logger or NullLogger()
        # 只允许这些 uid 的账号参与拉曲库。为空时退化为「第一个可用账号」。
        # 绝不能默默拿所有登录用户的 token 去刷公共曲库——用户扫码是为了查自己的
        # 成绩，不该在不知情的情况下替部署者承担接口调用。
        self.library_uids = [str(u).strip() for u in (library_uids or []) if str(u).strip()]
        self._official = None
        self._user = None
        self._duration = None
        self._size = None
        self.last_busy = False
        # 最近一次曲库刷新失败的原因；success 时清空（定时任务日志用）
        self.last_error = ""
        # 最近一次曲库加载失败的原因（查询路径用；和刷新失败分开记，别互相覆盖）
        self.last_load_error = ""
        self._load_errors = {}  # where → 最近一次原因，用来去重
        self._load_warn_at = {}  # where → 上次告警时间戳
        # 音频全量补全：一次只允许一个批量任务，期间的查询由 service 层拦截
        self._probe_lock = threading.Lock()
        self._probe_stop = False
        self._probe_total = 0
        self._probe_done = 0
        self._probe_failed = 0
        self._probe_errors = {}  # 失败原因 → 次数，补全日志用
        self._probe_summary = ""
        # 最近一次音频探测失败的原因（单曲查询和补全都往里写）
        self.last_probe_error = ""

    def load_duration(self):
        """曲目时长表（musicId → 秒），官谱和自制谱合并。"""
        if self._duration is not None:
            return self._duration
        import os as _os

        base = _os.path.dirname(str(self.cache_path))
        merged = {}
        for name in ("music_duration.json", "music_duration_user.json"):
            try:
                with open(_os.path.join(base, name), encoding="utf-8") as f:
                    merged.update(json.load(f))
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as e:
                # 文件在但读不出来：以前静默当空表，表现出来只是「时长全没了」
                self.logger.warning("[dancecube] 时长表读取失败（%s）：%s", name, _brief(e))
                continue
        self._duration = merged
        return self._duration

    def load_bitrate(self):
        """音频文件大小表（musicId → 字节），用来算比特率。"""
        if getattr(self, "_size", None) is not None:
            return self._size
        import os as _os

        p = _os.path.join(_os.path.dirname(str(self.cache_path)), "music_bitrate.json")
        try:
            with open(p, encoding="utf-8") as f:
                self._size = json.load(f)
        except FileNotFoundError:
            self._size = {}
        except (OSError, ValueError) as e:
            # 同样别静默：损坏时页面会突然全没码率，日志里得留一句话
            self.logger.warning("[dancecube] 码率表读取失败（music_bitrate.json）：%s", _brief(e))
            self._size = {}
        return self._size

    def probe_duration(self, record):
        """缺时长或码率时现拉音频算一次，并写回缓存。

        探测失败不抛异常（补全要跑几千首，一首炸了不能中断整批），
        但失败原因一定写进 ``last_probe_error``，由调用方汇总进日志。
        """
        mid = str(record.get("musicId") or "")
        if not mid:
            return record
        sizes = self.load_bitrate()
        if record.get("duration") and mid in sizes:
            return record
        url = record.get("audioUrl") or ""
        if not url:
            try:
                d = self._fetch("/Dance/api/MusicData/GetGoodsInfo", {"musicId": mid})
                for it in d.get("ListFile") or []:
                    if int(it.get("FileType") or 0) == 2 and it.get("Url"):
                        url = it["Url"]
                        break
            except Exception as e:  # noqa: BLE001
                self.last_probe_error = "取音频地址失败（%s）" % _brief(e)
                self.logger.debug("[dancecube] %s 取音频地址失败：%s", mid, _brief(e))
                return record
        if not url:
            self.last_probe_error = "接口没给出音频地址"
            self.logger.debug("[dancecube] %s 接口没给出音频地址", mid)
            return record
        result, reason = _probe_audio(url)
        if not result:
            self.last_probe_error = reason
            self.logger.debug("[dancecube] %s 音频探测失败：%s", mid, reason)
            return record
        dur, size = result
        if not dur:
            self.last_probe_error = "音频解析出 0 秒"
            return record
        record["duration"] = dur
        if size:
            record["size"] = size
            record["kbps"] = round(size * 8 / dur / 1000)
        self._save_probe(mid, dur, size)
        self.last_probe_error = ""
        return record

    def _save_probe(self, mid, dur, size):
        """把探测结果并进 music_duration_user.json / music_bitrate.json（各自读-改-写）。"""
        base = os.path.dirname(str(self.cache_path))
        with _WRITE_LOCK:
            for name, value in (("music_duration_user.json", dur), ("music_bitrate.json", size)):
                if not value:
                    continue
                p = os.path.join(base, name)
                try:
                    data = {}
                    if os.path.exists(p):
                        with open(p, encoding="utf-8") as f:
                            data = json.load(f)
                    data[str(mid)] = value
                    ok = _atomic_json(p, data)
                except (OSError, ValueError) as e:
                    self.logger.warning("[dancecube] 探测结果写回失败（%s）：%s", name, _brief(e))
                    continue
                if not ok:
                    # 下载成功写盘却失败：内存里补到了时长，重启就没了，最容易漏报
                    self.logger.warning("[dancecube] 探测结果写盘失败（%s）：%s", name, mid)
        self._duration = None  # 下次重新加载
        self._size = None

    # ---------------------------------------------------------- 音频全量补全
    def probe_busy(self):
        """是否正在跑音频全量补全。"""
        return self._probe_lock.locked()

    def stop_probe(self):
        """请求停止；当前这一首跑完就退出。"""
        self._probe_stop = True

    def probe_status_text(self):
        if not self._probe_lock.locked():
            return self._probe_summary or "空闲"
        text = "进行中 %d/%d（失败 %d）" % (
            self._probe_done, self._probe_total, self._probe_failed)
        if self.last_probe_error:
            text += "\n最近失败：%s" % self.last_probe_error
        return text

    def probe_fail_summary(self, limit=3):
        """失败原因聚合（按次数排序），补全日志用；没有失败时返回空串。"""
        if not self._probe_errors:
            return ""
        top = sorted(self._probe_errors.items(), key=lambda kv: -kv[1])[:limit]
        return "；".join("%s ×%d" % (k, n) for k, n in top)

    def probe_all_missing(self, gap=0.2):
        """批量探测缺时长/码率的自制谱（官谱没有 audioUrl，补不了）。

        返回 ``(完成, 失败, 总数)``；已有任务在跑时返回 ``(-1, 0, 0)``。
        失败按「这首最后没拿到时长」判定——``probe_duration`` 内部吞异常返回
        原记录，所以不能靠它抛不抛异常来数，以前那样数出来永远是 0。
        """
        if not self._probe_lock.acquire(blocking=False):
            return -1, 0, 0
        self._probe_stop = False
        try:
            items = self.load_user()
            dur = self.load_duration()
            size = self.load_bitrate()
            targets = []
            for r in items:
                mid = str(r.get("musicId") or "")
                if not mid or not r.get("audioUrl"):
                    continue
                if dur.get(mid) is None or size.get(mid) is None:
                    targets.append(r)
            self._probe_total = len(targets)
            self._probe_done = 0
            self._probe_failed = 0
            self._probe_errors = {}
            for r in targets:
                if self._probe_stop:
                    break
                self.last_probe_error = ""
                try:
                    self.probe_duration(r)
                except Exception as e:  # noqa: BLE001
                    self.last_probe_error = _brief(e)
                if not r.get("duration"):
                    self._probe_failed += 1
                    reason = self.last_probe_error or "未知原因"
                    self._probe_errors[reason] = self._probe_errors.get(reason, 0) + 1
                self._probe_done += 1
                if gap:
                    time.sleep(gap)
            self._probe_summary = "上次：完成 %d/%d，失败 %d" % (
                self._probe_done, self._probe_total, self._probe_failed)
            fails = self.probe_fail_summary()
            if fails:
                self._probe_summary += "\n失败原因：%s" % fails
            return self._probe_done, self._probe_failed, self._probe_total
        finally:
            self._probe_stop = False
            self._probe_lock.release()

    def _attach_duration(self, records):
        dur = self.load_duration()
        size = self.load_bitrate()
        for r in records:
            mid = str(r.get("musicId"))
            d = dur.get(mid)
            r["duration"] = d
            b = size.get(mid)
            if d and b:
                r["kbps"] = round(b * 8 / d / 1000)
        return records

    def _fetch(self, path, params=None, max_bytes=None):
        """依次尝试所有已登录用户 token，避免单个凭证失效就把曲库查死。

        max_bytes 只对「响应体天生很大」的接口放宽（自制谱单页 2.5MB），
        其余仍走 net.MAX_API_BYTES。
        """
        tokens = _load_tokens(self.plugin_data_dir)
        if not tokens:
            raise RuntimeError("曲库尚未初始化，请先让任意用户执行 /舞立方登录")
        last_err = None
        for tok in tokens:
            try:
                return _api(path, tok, params, max_bytes=max_bytes)
            except Exception as e:  # noqa: BLE001
                last_err = e
                continue
        raise last_err if last_err else RuntimeError("曲库请求失败")

    def _fetch_official_union(self):
        """并发拉「允许用于曲库」的账号，按 MusicID 取并集。

        每个账号的 GetValidMusicList 其实是「该账号的机台能看到的曲目」，
        不同账号差得不少（实测 940 / 1040 / 1042）。只取一个账号会少掉别人
        有的那部分——那 100 首里 94 首至今仍有人在打，并不是下架曲。

        但参与拉取的账号**只能是部署者在配置里点名的**：扫码登录的用户是来查
        自己成绩的，不该在不知情时被拿去刷公共曲库。没配 `library_uids` 时
        只用第一个可用账号（等价于部署者自己的号）。
        """
        entries = _load_token_entries(self.plugin_data_dir)
        if not entries:
            raise RuntimeError("曲库尚未初始化，请先让任意用户执行 /舞立方登录")

        if self.library_uids:
            picked = [e for e in entries if e[0] in self.library_uids]
            if not picked:
                raise RuntimeError(
                    "配置里指定的曲库账号都没登录：%s"
                    % "、".join(self.library_uids)
                )
        else:
            picked = entries[:1]      # 默认只用第一个（部署者自己的号）

        def one(entry):
            _uid, tok, _exp = entry
            try:
                data = _api("/Dance/MusicData/GetValidMusicList", tok)
                return data if isinstance(data, list) and len(data) > 500 else None
            except Exception:  # noqa: BLE001
                return None

        merged = {}
        ok = 0
        with ThreadPoolExecutor(max_workers=min(4, len(picked))) as pool:
            for data in pool.map(one, picked):
                if not data:
                    continue
                ok += 1
                for x in data:
                    mid = str(x.get("MusicID") or "")
                    if mid and mid not in merged:
                        merged[mid] = x
        if not ok:
            raise RuntimeError("曲库账号的官谱请求都失败了")
        self.last_union_accounts = ok
        return list(merged.values())

    # ---------------------------------------------------------- 官谱
    def _official_path(self):
        return str(self.cache_path)

    def _user_path(self):
        return str(self.cache_path).replace(".json", "_user.json")

    # 供外部读取缓存快照（不做加载、不发请求）
    def official_path(self):
        return self._official_path()

    def user_path(self):
        return self._user_path()

    def load_official(self):
        """有缓存就直接用，不管多旧——过期数据交给定时任务刷新。

        这样长时间没查曲目后第一次搜索也不会卡在接口请求上。
        """
        if self._official is not None:
            return self._official
        path = self._official_path()
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self._official = [_norm_official(x) for x in json.load(f)]
                return self._official
            except (OSError, ValueError):
                pass
        if not self.refresh_official():
            raise RuntimeError("官谱接口返回异常")
        return self._official

    def refresh_official(self):
        """强制重拉官谱并写盘，成功返回 True（定时任务用）。"""
        if not _OFFICIAL_LOCK.acquire(blocking=False):
            self.last_error = "上一次官谱刷新还没结束"
            return False  # 已有线程在拉
        try:
            songs = self._fetch_official_union()
        except Exception as e:  # noqa: BLE001
            self.last_error = "官谱拉取异常：%s" % e
            return False
        finally:
            _OFFICIAL_LOCK.release()
        if not isinstance(songs, list) or len(songs) < 500:
            got = len(songs) if isinstance(songs, list) else "非列表"
            self.last_error = "官谱数据残缺（%s 条），不覆盖缓存" % got
            return False  # 接口异常返回残缺数据时不要覆盖好缓存
        # 曲库视角按账号授权走，条数会跳（实测 940 / 1040 / 1042）。
        # 现在改成拉所有账号的并集，条数只会稳步增长，不再出现「换账号就暴涨」。
        self._official = [_norm_official(x) for x in songs]
        # 写盘失败不影响本次结果（内存已是新数据），但得留痕，否则重启回旧数据没法解释
        self.last_error = "" if _atomic_json(self._official_path(), songs) else "官谱缓存写入失败"
        return True

    def busy(self):
        """是否有线程正在全量拉取。"""
        return _LOAD_LOCK.locked() or _OFFICIAL_LOCK.locked()

    # ---------------------------------------------------------- 自制谱
    def load_user(self, force=False):
        """有缓存就直接用；正在拉取时用旧缓存或抛 LibraryBusy，不阻塞查询。"""
        if self._user is not None and not force:
            return self._user
        path = self._user_path()
        if not _LOAD_LOCK.acquire(blocking=False):
            # 别的线程正在全量拉取：能用旧缓存就用，没有就告诉调用方稍后再试
            self.last_busy = True
            if os.path.exists(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        self._user = json.load(f)
                    return self._user
                except (OSError, ValueError):
                    pass
            raise LibraryBusy("自制谱正在拉取")
        try:
            if self._user is not None and not force:
                return self._user
            if not force and os.path.exists(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        self._user = json.load(f)
                    return self._user
                except (OSError, ValueError):
                    pass
            self.last_busy = True
            if not self._fetch_user(path):
                raise RuntimeError("自制谱接口拉取失败")
            return self._user
        finally:
            _LOAD_LOCK.release()

    def refresh_user(self):
        """强制重拉自制谱并写盘，成功返回 True（定时任务用）。"""
        with _LOAD_LOCK:
            return self._fetch_user(self._user_path())

    def _fetch_user(self, path):
        """翻页拉取自制谱（调用方负责加锁）。"""
        items, page, total = [], 1, 0
        while page <= 30:
            d = self._fetch(
                "/Dance/api/Goods/GetGoodsMusic",
                {"page": page, "pagesize": 1000, "orderby": 3, "ordertype": 2},
                max_bytes=USER_PAGE_MAX_BYTES,
            )
            lst = (d or {}).get("List") or []
            if not lst:
                break
            items.extend(_norm_user(x) for x in lst)
            total = int((d or {}).get("RecordCount") or 0)
            # RecordCount 缺失或为 0 时继续翻，直到拿到空页为止
            if total > 0 and len(items) >= total:
                break
            page += 1
            time.sleep(0.3)
        if not items or len(items) < 1000:
            self.last_error = "自制谱数据残缺（%d 条），不覆盖缓存" % len(items)
            return False  # 翻页异常拿到的残缺数据不要覆盖好缓存
        self._user = items
        self.last_error = "" if _atomic_json(path, items) else "自制谱缓存写入失败"
        return True

    # ---------------------------------------------------------- 检索
    def _note_load_error(self, where, exc):
        """曲库加载失败留痕：同一处同一原因 5 分钟内只告警一次，免得查询刷屏。"""
        msg = _brief(exc)
        self.last_load_error = msg
        now = time.time()
        if self._load_errors.get(where) != msg or now - self._load_warn_at.get(where, 0) > 300:
            self._load_errors[where] = msg
            self._load_warn_at[where] = now
            self.logger.warning("[dancecube] %s失败：%s", where, msg)

    def _search(self, records, keyword):
        low = _norm_text(keyword)
        exact, prefix, contains = [], [], []
        for r in records:
            name = (r.get("name") or "").strip()
            if not name:
                continue
            nlow = _norm_text(name)
            if nlow == low:
                exact.append(r)
            elif nlow.startswith(low):
                prefix.append(r)
            elif low in nlow:
                contains.append(r)
        return exact + prefix + contains

    def find(self, text, limit=5):
        text = (text or "").strip().lstrip("#")
        if not text:
            return []
        if text.isdigit():
            mid = int(text)
            for loader in (self.load_official, self.load_user):
                try:
                    hits = [r for r in loader() if int(r.get("musicId") or 0) == mid]
                except LibraryBusy:
                    hits = []
                except Exception as e:  # noqa: BLE001
                    self._note_load_error("按 ID 查曲库", e)
                    hits = []
                if hits:
                    self.last_raw_total = len(hits)
                    return self._attach_duration([self.enrich_user(r) for r in hits[:limit]])
        self.last_busy = False
        out = []
        try:
            out.extend(self._search(self.load_official(), text))
        except LibraryBusy:
            self.last_busy = True
        except Exception as e:  # noqa: BLE001
            self._note_load_error("搜索官谱", e)
        try:
            # 官谱和自制谱都查：同名时两条都返回，让用户自己挑
            out.extend(self._search(self.load_user(), text))
        except LibraryBusy:
            self.last_busy = True
        except Exception as e:  # noqa: BLE001
            self._note_load_error("搜索自制谱", e)
        self.last_raw_total = len(out)
        # 总数超过 10 才去重：同名同来源只保留点赞最高的一条
        if len(out) > 10:
            best = {}
            order = []
            for r in out:
                key = ((r.get("name") or "").lower(), r.get("source"))
                if key not in best:
                    best[key] = r
                    order.append(key)
                elif (r.get("like") or 0) > (best[key].get("like") or 0):
                    best[key] = r
            out = [best[k] for k in order]
        return self._attach_duration([self.enrich_user(r) for r in out[:limit]])

    def find_in_question(self, question):
        q = (question or "").strip()
        if not q:
            return None
        qlow = q.lower()
        for loader in (self.load_official, self.load_user):
            try:
                records = loader()
            except LibraryBusy:
                continue
            except Exception as e:  # noqa: BLE001
                self._note_load_error("匹配问题里的曲名", e)
                continue
            best = None
            for r in records:
                name = (r.get("name") or "").strip()
                if len(name) >= 2 and name.lower() in qlow:
                    if best is None or len(name) > len(best.get("name") or ""):
                        best = r
            if best is not None:
                return self._attach_duration([self.enrich_user(best)])[0]
        for token in re.findall(r"(?<![\d.])#?(\d{1,6})(?![\d.])", q):
            mid = int(token)
            for loader in (self.load_official, self.load_user):
                try:
                    for r in loader():
                        if int(r.get("musicId") or 0) == mid:
                            return self._attach_duration([self.enrich_user(r)])[0]
                except LibraryBusy:
                    continue
                except Exception as e:  # noqa: BLE001
                    self._note_load_error("匹配问题里的曲 ID", e)
                    continue
        return None

    # ---------------------------------------------------------- 补充 show+
    def enrich_user(self, record):
        """用 GetGoodsInfo 补 show+ 谱面（列表接口只给经典三档）。"""
        if record.get("source") != "user":
            return record
        mid = record.get("musicId")
        if not mid:
            return record
        if not record.get("hasShow"):
            return record
        try:
            d = self._fetch("/Dance/api/MusicData/GetGoodsInfo", {"musicId": mid})
        except Exception as e:  # noqa: BLE001
            # show+ 是可选补充，失败就退回列表里的经典三档；记 debug 便于发现接口整体挂了
            self.logger.debug("[dancecube] %s 补 show+ 谱面失败：%s", mid, _brief(e))
            return record
        if not isinstance(d, dict):  # 接口异常时可能返回 list，别 .get 崩掉这次查询
            return record

        levels = list(record.get("levels") or [])
        have_show = any(lv.get("isShow") for lv in levels)
        if not have_show:
            for it in d.get("LevelList") or []:
                try:
                    lv_new = int(it.get("MusicLevNew") or 0)
                    level = int(it.get("MusicLevel") or 0)
                except (TypeError, ValueError):
                    continue
                if lv_new < 100 or level < 0:
                    continue
                levels.append(
                    {
                        "tier": "show+",
                        "raw": SHOW_TYPE.get(lv_new, str(lv_new)),
                        "level": level,
                        "combo": 0,
                        "isShow": True,
                        "order": 9,
                    }
                )
            levels.sort(key=lambda x: x["isShow"])
            record["levels"] = levels

        if d.get("BPM"):
            record["bpm"] = d.get("BPM")
        if d.get("GoodsIntro"):
            record["intro"] = d.get("GoodsIntro")
        return record

    # ---------------------------------------------------------- 格式化
    @staticmethod
    def format(record):
        tag = "自制谱" if record.get("source") == "user" else "官谱"
        levels = record.get("levels") or []
        has_bad = any(lv.get("isBad") for lv in levels)
        title = "🎵 %s（%s · 音乐 ID %s）" % (
            record.get("name") or "?",
            tag,
            record.get("musicId"),
        )
        if has_bad:
            title += "\n  ⚠️ 存在异常谱面，游戏内购买时会提示"
        lines = [title]
        dur = record.get("duration")
        if dur:
            label = "%d:%02d" % (int(dur) // 60, int(dur) % 60)
            if record.get("source") == "user":
                kbps = record.get("kbps")
                extra = " · %d kbps" % kbps if kbps else ""
                lines.append("  音频时长 %s%s" % (label, extra))
            else:
                lines.append("  时长 %s" % label)
        elif record.get("source") == "official":
            # 只有这几首是商店隐藏曲（未购买前无音频），其余官谱缺时长就是数据没有
            if str(record.get("musicId")) in HIDDEN_SONG_IDS:
                lines.append("  时长：商店隐藏歌曲，无法拉取")
            else:
                lines.append("  时长：<无法获取>")
        owner_id = record.get("ownerId")
        owner_name = record.get("ownerName")
        if owner_id or owner_name:
            lines.append("  作者：【%s】%s" % (owner_id or "-", owner_name or ""))
        tags = record.get("tags") or []
        if tags:
            lines.append("  标签：%s" % " / ".join(tags))

        for lv in levels:
            # 定数未填（-1）的谱面按不存在处理，不展示
            if lv.get("level") is not None and lv["level"] < 0 and not lv.get("isShow"):
                continue
            label = level_label(lv)
            if lv.get("isBad"):
                label = "⚠️ " + label
            combo = " · 物量 %d" % lv["combo"] if lv["combo"] > 0 else ""
            lines.append("  %s%s" % (label, combo))
        if not levels:
            lines.append("  暂无谱面数据")

        extra = []
        if record.get("price") is not None:
            extra.append("%s 金币" % int(record["price"]))
        if record.get("like") is not None:
            extra.append("%d 赞" % int(record["like"]))
        if extra:
            lines.append("  " + " · ".join(extra))
        return "\n".join(lines)
