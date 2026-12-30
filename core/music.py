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
import functools
import glob
import json
import threading

import os
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# tinytag 是可选依赖：缺了只是探测不出时长/码率，不该让整个插件加载失败。
try:
    from tinytag import TinyTag
except Exception:  # pragma: no cover - optional dependency may be half-installed
    TinyTag = None

from . import NullLogger
from . import net

try:  # 简繁互搜：没装 opencc 时退化为原文比较
    from opencc import OpenCC as _OpenCC
except Exception:  # pragma: no cover - optional dependency may be half-installed
    _OpenCC = None


# OpenCC 的转换器不保证线程安全，按线程各建一个
_CC_LOCAL = threading.local()


def _to_simplified(text):
    """繁体 → 简体。t2s 只转字形、不转台港地区用词，和原 zhconv 的 zh-hans 同一档。"""
    if _OpenCC is None:
        return text
    cc = getattr(_CC_LOCAL, "cc", None)
    if cc is None:
        try:
            cc = _CC_LOCAL.cc = _OpenCC("t2s")
        except Exception:  # noqa: BLE001  转换表坏了就当没装，别每次重试
            _CC_LOCAL.cc = False
            return text
    if not cc:  # pragma: no cover
        return text
    return cc.convert(text)


# 日文新字体与异体字：t2s 只转标准繁体，不认这些写法，搜「收容所」会漏掉「収容所」
_JA_VARIANTS = str.maketrans({
    "収": "收", "増": "增", "対": "对", "発": "发", "実": "实", "変": "变",
    "広": "广", "売": "卖", "読": "读", "気": "气", "県": "县", "戦": "战",
    "検": "检", "験": "验", "権": "权", "済": "济", "聴": "听", "仏": "佛",
    "伝": "传", "帰": "归", "闘": "斗", "駅": "驿", "駆": "驱", "雑": "杂",
    "霊": "灵", "騒": "骚", "鶏": "鸡", "齢": "龄", "歴": "历", "塩": "盐",
    # t2s 不转、原来靠 zhconv 顺带转掉的几个
    "氷": "冰", "窓": "窗", "廻": "回", "兎": "兔",
})


# 西里尔字母 → 拉丁形近字母：用拉丁键盘打俄语曲名（如 haw paccbet）也能搜到 Наш Рассвет
_CYRILLIC_LATIN = str.maketrans({
    "А": "a", "В": "b", "Е": "e", "К": "k", "М": "m", "Н": "h", "О": "o",
    "Р": "p", "С": "c", "Т": "t", "У": "y", "Х": "x", "Ш": "w", "Щ": "w",
    "а": "a", "в": "b", "е": "e", "к": "k", "м": "m", "н": "h", "о": "o",
    "р": "p", "с": "c", "т": "t", "у": "y", "х": "x", "ш": "w", "щ": "w",
})


@functools.lru_cache(maxsize=16384)
def _norm_text(text):
    """搜索归一化：简繁统一到简体，日文异体字归一，西里尔字母转拉丁形近字，并忽略大小写。

    纯函数，结果缓存——曲库检索每次都把整库名字过一遍，同一首会被反复归一化。
    """
    s = (text or "").strip()
    if _OpenCC is not None:
        try:
            s = _to_simplified(s)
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

HIDDEN_SONG_IDS = {"3461", "672", "833", "4023", "4024", "4025", "6873", "6874", "6875"}

# 排行榜的 musicIndex 是**曲风分类**，不是分页。实测每个分类里的曲子曲风唯一，
# 所以按分类翻页能顺手把 MusicCategoryNew 反推出来，省掉一次要 token 的并集。
#   1 = 最新（混排，别用来推曲风）  2 = 国语  3 = 粤语（官方已全下架，返回空）
#   4 = 韩文                        5 = 欧美  6 = 其他  7 = 空
# 注意 musicIndex 的编号和 MusicCategoryNew 不是同一套：这里 4 是韩文，
# 而 MusicCategoryNew 的 4 是欧美。别混用。
RANKING_INDEX_GENRE = {2: 1, 4: 3, 5: 4, 6: 6}
# 默认按这四类翻；曲风齐全，代价比 musicIndex=0 多 2 页
RANKING_GENRE_INDEXES = (2, 4, 5, 6)

# 曲库视角按账号授权走：不同账号 GetValidMusicList 返回的条数并不一致
# （实测 940 / 1040 / 1042），差的是「该账号的机台能看到的曲目」。
# 实测那 100 首差异曲目 94 首至今仍有人在打，所以刷新要做**并集**，不能只取一个账号。
#
# 早先这里硬编码过一个「主号 ID」来排 token 顺序，那是把部署者的账号写进了
# 公开代码。现在改成按配置里 library_uids 的顺序排——谁被点名谁优先。

SHOW_TYPE = {101: "基础", 102: "进阶", 103: "专家", 104: "大师", 105: "传奇"}
CLASSIC_TIER = {0: "初级", 1: "中级", 2: "高级"}
CLASSIC_RAW = {11: "基础", 12: "进阶", 13: "专家", 14: "大师", 15: "传奇"}
# 曲库记录的 categoryNew 是 MusicCategoryNew 那套编号：1 国语 / 2 粤语 /
# 3 韩文 / 4 欧美 / 6 其他。和成绩接口的 musicIndex 分类不是一套。
GENRE_NAMES = {1: "国语", 2: "粤语", 3: "韩文", 4: "欧美", 6: "其他"}


def _tier_short(tier):
    return {"初级": "初", "中级": "中", "高级": "高"}.get(tier, "")


def _load_token_entries(plugin_data_dir, preferred_uids=None):
    """返回 [(uid, token, expires)]，配置里点名的账号优先，其余按过期时间从新到旧。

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

    pref = [str(u).strip() for u in (preferred_uids or []) if str(u).strip()]
    if not pref:
        return _by_expiry(rows)
    # 按配置顺序分组：排前面的账号先被用到
    ordered = []
    for uid in pref:
        ordered.extend(_by_expiry([r for r in rows if r[0] == uid]))
    used = {r[0] for r in ordered}
    ordered.extend(_by_expiry([r for r in rows if r[0] not in used]))
    return ordered


def _load_tokens(plugin_data_dir, preferred_uids=None):
    """返回所有可用 token，配置里点名的账号优先。"""
    return [tok for _uid, tok, _exp in
            _load_token_entries(plugin_data_dir, preferred_uids)]


# 自制谱是按页拉的，pagesize=1000 时单页实测 2.5MB 上下（2B 的曲名、标签、
# 音频直链都在里面）。用 _api 默认的 2MB 上限会直接把每一页都判成超限，
# 自制谱永远刷不进去，所以这里单独放宽到 8MB。
USER_PAGE_MAX_BYTES = 8 << 20

# 自制谱列表接口不返回曲风，但支持 language 参数按曲风筛选（和
# MusicCategoryNew 同一套编号：1 国语 / 2 粤语 / 3 韩语 / 4 欧美 / 6 其他）。
# 2026-12-20 实测五类合并 6127 首，与不带筛选的 RecordCount 一致，无重复无遗漏。
USER_LANG_CATEGORIES = (1, 2, 3, 4, 6)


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
        # 官谱没有谱师字段：GetValidMusicList 不给，排行榜的 UserName 是
        # 该难度**榜一玩家**（每次有人 AP 就会变），不是谱师，不能拿来充数
        "ownerName": "",
        "tags": [],
        # 曲风：1 国语 / 3 韩文 / 4 欧美 / 6 其他
        "categoryNew": song.get("MusicCategoryNew"),
    }


def _norm_user(item, category=None):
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
        # 曲风：列表接口不给，由 language 筛选请求反推（见 _fetch_user）
        "categoryNew": category,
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
        if TinyTag is None:
            return None, "没装 tinytag，探测不了音频时长（pip install tinytag）"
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
        # 官谱补充表（段位考试谱、个别机台独占曲），懒加载
        self._extra = None
        # 排行榜最近一次全量返回的 MusicID 集合（懒加载）：只有这里面的
        # 曲子才允许从补充表里剪掉，独占曲永远不在里面，所以删不到。
        self._ranking_ids = None
        # 上次扫成绩的指纹（条数 + 最新时间）：一样就不再重扫，
        # 避免用户反复查分时每次都在后台遍历几千条
        self._learned_sig = None
        self.last_busy = False
        # 最近一次曲库刷新失败的原因；success 时清空（定时任务日志用）
        self.last_error = ""
        # 最近一次官谱成功用的是哪条路：排行榜（无 token）还是账号并集（要 token）
        self.last_official_source = ""
        # 排行榜不提供物量，从旧缓存补回了多少条（0 说明缓存是空的或是首次）
        self.last_combo_filled = 0
        # 旧缓存也补不上、额外拉个人视角补回来的物量条数
        self.last_combo_from_union = 0
        # 同上，但补的是曲风（排行榜不返回 MusicCategoryNew）
        self.last_genre_from_union = 0
        # 旧缓存里有、这次数据源没拿到的曲目数（保留下来，不让条数缩水）
        self.last_kept_extra = 0
        # 排行榜翻了多少页，出问题时便于判断是接口变了还是网络断了
        self.last_ranking_pages = 0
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
        tokens = _load_tokens(self.plugin_data_dir, self.library_uids)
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
        entries = _load_token_entries(self.plugin_data_dir, self.library_uids)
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

    def _fetch_official_ranking(self, indexes=(0,)):
        """翻页拉排行榜拿全量官谱（**不需要 token**）。

        `GetValidMusicList` 是按账号授权返回的，单账号只有 940~1042 首，
        要凑全量就得让部署者配多个账号。排行榜这条路完全绕开登录态。

        **两个入口，内容完全等价，区别只在曲风**（2026-12-18 实测）：

        - ``indexes=(2,4,5,6)``：按曲风分类翻四遍，共 55 页 / 1050 首 /
          约 58 秒。每个分类**里的曲子曲风唯一**，直接由 ``musicIndex``
          反推 ``MusicCategoryNew``，不用 token 也不用事后补。
        - ``indexes=(0,)``：全量翻一遍，53 页 / 1050 首 / 约 60 秒。
          带目录和封面，但**没有曲风**，只能靠账号并集补。

        两者逐字段比对过：ID 集合、曲名、定数、难度档、封面 URL **全部一致**，
        唯一的差别就是前者自带曲风。所以默认走分类那条，失败才退回全量。

        两条路都**没有** ``MusicCombo``（物量）——这是排行榜的硬缺口，
        任何 ``musicIndex`` 都不返回，只能靠账号并集补。

        接口还会返回 ``Cover``（封面直链），但**我们不用**，所以不往下传——
        存了只会让 1MB 的缓存文件白胖一圈。

        代价是五十多个请求、约一分钟，所以只给定时刷新和 ``/立即推送 全量`` 用；
        首次没有缓存时仍然走快的 ``GetValidMusicList``，不然第一次搜索要干等一分钟。
        """
        base = "/Dance/api/User/GetMusicRankingNew"
        merged = {}
        pages_total = 0
        for mi in indexes:
            page = 1
            while page <= 80:                  # 单分类最多 20 页，留余量防死循环
                # **不能带 Authorization**：带上就退回账号视角了——实测同一个
                # 接口带 token 只有 940 首（47 页），裸请求才是全量 1050 首。
                # 这条链路的价值就在于完全不依赖登录态，别再用 self._fetch。
                url = BASE + base + "?" + urllib.parse.urlencode(
                    {"musicIndex": mi, "page": page, "pagesize": 50})
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with net.urlopen(req, timeout=40) as r:
                    d = net.read_json_body(r)
                items = (d or {}).get("List") or []
                if not items:
                    break
                for x in items:
                    mid = str(x.get("MusicID") or "")
                    if not mid or mid in merged:
                        continue
                    levels = []
                    for it in x.get("MusicDataItemList") or []:
                        # 只取定数。接口里的 UserName 是**该难度榜一玩家**，
                        # 每有人 AP 就会变，不是谱师，所以一个字段都不留。
                        levels.append({
                            # 排行榜用 MusicLev / MusicLevOld，我们的标准格式用
                            # MusicLevNew / MusicLev；MusicLevel 是定数，两边一致
                            "MusicLev": it.get("MusicLevOld"),
                            "MusicLevNew": it.get("MusicLev"),
                            "MusicLevel": it.get("MusicLevel"),
                            # 物量排行榜不给，留空由旧缓存补
                            "MusicCombo": 0,
                        })
                    song = {
                        # 只留真正会被读取的：曲名 + 定数。封面、榜一玩家
                        # （接口里的 UserName）、Accredit 全部丢掉——它们只在
                        # 传输层出现，不进缓存。
                        "MusicID": x.get("MusicID"),
                        "Name": x.get("Name"),
                        "MusicItemList": levels,
                    }
                    # 分类翻页时曲风直接由 musicIndex 反推；全量翻页没有这个信息
                    cat = RANKING_INDEX_GENRE.get(mi)
                    if cat is not None:
                        song["MusicCategoryNew"] = cat
                    merged[mid] = song
                page += 1
                time.sleep(0.15)               # 五十多页别打太急
            pages_total += page - 1
        self.last_ranking_pages = pages_total
        return list(merged.values())

    def _merge_official_extra(self, fresh):
        """把旧缓存和新数据双向补齐，返回 (合并结果, 补回物量条数)。

        两条数据源各缺一块，谁覆盖谁都会掉数据：
        - 排行榜：全量 1040 首 + 封面，但**没有**物量和曲风
        - 账号并集：只有该账号能看到的 940 首，**没有**封面

        所以不能简单地「新的覆盖旧的」：那样定时任务刷完 1040 首，用户发一次
        `/立即推送` 就会被打回 940 首。

        做法：同 ID 以新数据为准，缺的字段从旧缓存补；旧缓存里有、新数据
        没拿到的曲子也保留——它们仍是有效曲目，只是这条数据源看不到。
        """
        try:
            with open(self._official_path(), encoding="utf-8") as f:
                old = {str(x.get("MusicID") or ""): x for x in json.load(f)}
        except (OSError, ValueError):
            return fresh, 0
        filled = 0
        seen = set()
        for song in fresh:
            mid = str(song.get("MusicID") or "")
            seen.add(mid)
            prev = old.get(mid)
            if prev is None:
                continue
            # 曲风：两条路只有并集那条带
            if song.get("MusicCategoryNew") is None and prev.get("MusicCategoryNew") is not None:
                song["MusicCategoryNew"] = prev.get("MusicCategoryNew")
            prev_combo = {}
            for it in prev.get("MusicItemList") or []:
                key = (it.get("MusicLevNew"), it.get("MusicLevel"))
                if it.get("MusicCombo"):
                    prev_combo[key] = it["MusicCombo"]
            for it in song.get("MusicItemList") or []:
                key = (it.get("MusicLevNew"), it.get("MusicLevel"))
                if not it.get("MusicCombo") and prev_combo.get(key):
                    it["MusicCombo"] = prev_combo[key]
                    filled += 1
                # 旧缓存里新数据没拿到的曲子：保留，别因为换了数据源就把它们删掉
        kept = 0
        for mid, prev in old.items():
            if mid and mid not in seen:
                fresh.append(prev)
                kept += 1
        self.last_kept_extra = kept
        return fresh, filled

    # ---------------------------------------------------------- 官谱
    def _official_path(self):
        return str(self.cache_path)

    def _extra_path(self):
        """官谱补充表：主曲库拿不到、但实际存在的谱面。

        两类来源：
        - 玩家成绩里有、曲库里查不到的官谱（典型是 **段位考试谱**，
          `GetValidMusicList` 和排行榜都不返回它们，只能从成绩反推）
        - 指定账号的机台解锁、但主曲库没收录的曲子（`Accredit=5` 那类，
          只有个别账号能看到）

        存成一个独立小文件，不动主曲库，免得每次全量刷新把它冲掉。
        """
        return str(self.cache_path).replace(".json", "_extra.json")

    def _user_path(self):
        return str(self.cache_path).replace(".json", "_user.json")

    def _ranking_path(self):
        """排行榜最近一次全量返回的 MusicID 列表。

        用途只有一个：判断补充表里某条是不是「官方稳定收录的」。
        排行榜是全量 1040 首、**不依赖登录态**，它返回了就说明公开可查；
        账号并集独有的曲子（`Accredit=5` 那类）不在里面，token 一失效
        就查不到，所以绝不能按「主曲库有」来删。
        """
        return str(self.cache_path).replace(".json", "_ranking.json")

    def load_ranking_ids(self):
        """读排行榜 ID 集合；没跑过排行榜时返回空集（此时一律不剪枝）。"""
        if self._ranking_ids is not None:
            return self._ranking_ids
        try:
            with open(self._ranking_path(), encoding="utf-8") as f:
                raw = json.load(f)
            self._ranking_ids = {str(x) for x in raw if str(x).strip()}
        except (OSError, ValueError, TypeError):
            self._ranking_ids = set()
        return self._ranking_ids

    def _save_ranking_ids(self):
        return _atomic_json(self._ranking_path(),
                            sorted(self._ranking_ids or (), key=str))

    # 供外部读取缓存快照（不做加载、不发请求）
    def official_path(self):
        return self._official_path()

    def user_path(self):
        return self._user_path()

    def load_extra(self):
        """读补充表：{MusicID: {"name": 曲名, "levels": [{level, levNew}], "from": 来源}}。"""
        if self._extra is not None:
            return self._extra
        try:
            with open(self._extra_path(), encoding="utf-8") as f:
                raw = json.load(f)
            self._extra = {str(k): v for k, v in (raw or {}).items()
                           if isinstance(v, dict) and v.get("name")}
        except (OSError, ValueError):
            self._extra = {}
        return self._extra

    def _save_extra(self):
        return _atomic_json(self._extra_path(), self._extra or {})

    def _primary_ids(self):
        """主曲库的 MusicID 集合（**不含补充表**）。

        判断「这条要不要补」必须拿主曲库比：`load_official()` 返回的是
        合并过补充表的结果，用它比的话，已经在补充表里的条目会被当成
        「已知」跳过，导致账号视角更全的难度数据补不进来。
        """
        if self._official is None:
            try:
                self.load_official()
            except Exception:  # noqa: BLE001
                return set()
        return {str(x.get("musicId")) for x in (self._official or [])}

    def learn_from_scores(self, scores):
        """扫一遍玩家成绩，把「官谱但曲库没有」的谱面登记进补充表。

        **只认 ownerType==1**：自制谱本来就不在官谱曲库里，登记进来没意义。
        定数取成绩里记录的 MusicRank，曲名取接口给的 Name。

        段位考试谱就是这么进来的——它在任何曲库接口里都不存在，
        但玩家打过就会出现在成绩里，顺带把定数和曲名带出来。

        物量也能反推，而且**任何成绩都能用**，不限于 AP/FC：

            物量 = round(分数 ÷ ACC)

        实测 10 首已知物量的谱面，`分数/ACC` 与真实物量比值全部精确等于
        1.000；段位曲里同一首打两次推出的值也一致。原理是每个音符分值固定，
        总分与物量成正比、再乘准确率，所以除一下就把物量还原出来了。

        兜底：万一 score/ACC 缺失，评级是 AP/FC 时 combo 也等于物量。

        **重复调用会直接跳过**：用「成绩条数 + 最新游玩时间」做指纹，
        用户反复查分时只要没有新成绩，这里一个循环都不跑。
        段位曲是历史数据，成绩不变就不可能有新的缺失谱面。

        后台线程调用，返回这次新登记了多少条。
        """
        scores = scores or []
        # 指纹：条数 + 最新时间。两者都没变就说明没有新成绩，
        # 没必要再遍历两千条。段位曲不会凭空出现，成绩不变就无需重扫。
        try:
            latest = max((str(s.get("time") or "")) for s in scores) if scores else ""
        except ValueError:
            latest = ""
        sig = (len(scores), latest)
        if sig == self._learned_sig:
            return 0
        known = self._primary_ids()
        extra = self.load_extra()
        added = 0
        updated = False
        for s in scores or []:
            if int(s.get("ownerType") or 0) != 1:
                continue
            mid = str(s.get("musicId") or "")
            name = (s.get("name") or "").strip()
            if not mid or not name or mid in known:
                continue
            lv = int(s.get("level") or 0)
            if lv <= 0 or lv == 20:
                continue
            ent = extra.get(mid)
            if ent is None:
                ent = {"name": name, "levels": [], "from": "成绩反推"}
                extra[mid] = ent
                added += 1
            if name and not ent.get("name"):
                ent["name"] = name
            # 物量 = 分数 / ACC（任何成绩都成立）；取不到再用 AP/FC 的连击数兜底
            combo = 0
            try:
                score = float(s.get("score") or 0)
                acc = float(s.get("acc") or 0)
            except (TypeError, ValueError):
                score = acc = 0.0
            if score > 0 and acc > 0:
                combo = int(round(score / acc))
            if combo <= 0 and (s.get("grade") or "") in ("AP", "FC"):
                combo = int(s.get("combo") or 0)
            lvls = ent.setdefault("levels", [])
            # 成绩里带着 levelType(MusicLevNew) 和 diff(MusicLevOld)，
            # 直接存下来，展示时才能分出 [初]/[中]/[高]/[秀]/[S+]。
            # 早先这里只存定数、levOld 一律填 -1，结果整批被当成秀谱。
            try:
                lev_new = int(s.get("levelType") or 0)
            except (TypeError, ValueError):
                lev_new = 0
            try:
                lev_old = int(s.get("diff"))
            except (TypeError, ValueError):
                lev_old = -1
            # 唯一键必须是 (定数, levNew)，不能只用定数：
            # 同一首曲子的两个难度可能定数完全相同（实测某段位谱的
            # [高]传奇 和 [中]大师 都是定数 17），只按定数去重会把
            # 第二个难度当成「已存在」，难度永远补不进来。
            cur = next((x for x in lvls
                        if int(x.get("level") or 0) == lv
                        and int(x.get("levNew") or 0) == lev_new), None)
            if cur is None:
                lvls.append({"level": lv, "levNew": lev_new,
                             "levOld": lev_old, "combo": combo})
                updated = True
            else:
                updated = True
                if combo > int(cur.get("combo") or 0):
                    cur["combo"] = combo
                if not cur.get("levNew") and lev_new:
                    cur["levNew"] = lev_new
                if cur.get("levOld", -1) < 0 and lev_old >= 0:
                    cur["levOld"] = lev_old
        # 扫描成功才更新指纹：中途异常的话下次还要重来
        self._learned_sig = sig
        # added 为 0 时也可能更新了已有条目的物量/难度，同样要落盘
        if added or updated:
            self._extra = extra
            self._save_extra()
        return added

    def learn_from_recent(self, recents, owner_map=None):
        """从最近游玩（GetLastPlay）采集曲库缺失的官谱。

        为什么需要这条路：全量成绩（GetMyRankNew）会漏掉「当前可打、
        但曲库还没收录」的新曲。实测有曲子「最近游玩里有、全量成绩 0 条、
        排行榜和个人视角也都没有」的情况。

        为什么这条路安全——下架曲不会出现在最近游玩里，玩家已经打不了它。
        实测某首下架曲最后一次游玩是三个月前，而最近 30 局全是当天的记录，
        里面根本没有它。
        所以「最近游玩里有」本身就证明这首当前可打，属于新曲而非下架曲。

        判定官谱的依据：不在主曲库、**也不在自制谱库**。自制谱当前能打就
        该在自制谱库里，两边都查不到才认为是官谱。

        **已知漏判（2026-12-15 实测踩到）**：自制谱下架后，**买过它的玩家
        照样能打**——谱面还在机台里，只是商店列表不再返回。这种曲子在主曲库
        和自制谱库都查不到，会被当成「新官谱」登记进来，曲名跟着入档，而
        玩家自制谱的曲名属于个人数据，不能进公开仓库。

        挡它的办法是 ``owner_map``：全量成绩里还留着这些局的 ``ownerType``，
        自制谱是 2、官谱是 1。调用方传 ``{music_id: ownerType}`` 进来，
        查得到且不是 1 就跳过。查不到（真的没打过）没法判断，只能放行——
        真新曲本来就该走这条路。

        物量用「分数 ÷ ACC」反推，多次记录取最大值——完整局推得的是真物量，
        中途退出推得偏小，取最大能自然收敛到正确值。

        返回新登记条数。
        """
        known = self._primary_ids()
        try:
            custom = {str(x.get("musicId")) for x in self.load_user()}
        except Exception:  # noqa: BLE001
            custom = set()
        extra = self.load_extra()
        added = 0
        changed = False
        for r in recents or []:
            mid = str(r.get("MusicID") or "")
            name = (r.get("MusicName") or "").strip()
            if not mid or not name or mid in known or mid in custom:
                continue
            # 成绩里还有这局 → 能直接问出它是官谱还是自制谱
            ot = (owner_map or {}).get(mid)
            if ot is not None and int(ot) != 1:
                continue
            lev_new = int(r.get("MusicLev") or 0)
            lv = int(r.get("MusicLevel") or 0)
            # 定数 0 是无效条目、20 是不计入战力的特殊定数，都不是真谱面
            if lv < 1 or lv == 20 or lev_new <= 0:
                continue
            # 物量 = 分数 / ACC（ACC 是 0-100 的百分数）
            try:
                score = float(r.get("PlayerScore") or 0)
                acc = float(r.get("PlayerPercent") or 0) / 100.0
            except (TypeError, ValueError):
                score = acc = 0.0
            combo = int(round(score / acc)) if score > 0 and acc > 0 else 0
            try:
                lev_old = int(r.get("MusicLevOld"))
            except (TypeError, ValueError):
                lev_old = -1
            ent = extra.get(mid)
            if ent is None:
                ent = {"name": name, "levels": [], "from": "最近游玩"}
                extra[mid] = ent
                added += 1
                changed = True
            lvls = ent.setdefault("levels", [])
            # 同 learn_from_scores：必须按 (定数, levNew) 去重，
            # 只按定数会把「同定数不同难度」合并掉
            cur = next((x for x in lvls
                        if int(x.get("level") or 0) == lv
                        and int(x.get("levNew") or 0) == lev_new), None)
            if cur is None:
                lvls.append({"level": lv, "levNew": lev_new,
                             "levOld": lev_old, "combo": combo})
                changed = True
            elif combo > int(cur.get("combo") or 0):
                cur["combo"] = combo
                changed = True
        if changed:
            self._extra = extra
            self._save_extra()
        return added

    def learn_from_view(self, songs):
        """把「某个账号能看到、主曲库没有」的曲子登记进补充表。

        `Accredit=5` 这类独占曲只有个别机台解锁，
        主曲库（排行榜/并集）都不含，但它们是真存在的官谱，
        难度、定数和**物量**都能从这个账号的 `GetValidMusicList` 里完整拿到。

        返回新登记条数。
        """
        known = self._primary_ids()
        extra = self.load_extra()
        added = 0
        updated = False
        for song in songs or []:
            mid = str(song.get("MusicID") or "")
            name = (song.get("Name") or "").strip()
            if not mid or not name or mid in known:
                continue
            levels = []
            for it in song.get("MusicItemList") or []:
                try:
                    lv = int(it.get("MusicLevel") or 0)
                    lev_new = int(it.get("MusicLevNew") or 0)
                    lev_old = int(it.get("MusicLev"))
                    combo = int(it.get("MusicCombo") or 0)
                except (TypeError, ValueError):
                    continue
                if lv <= 0:
                    continue
                # MusicLevNew 为 -1 的是占位条目，跳过
                if lev_new <= 0:
                    continue
                levels.append({"level": lv, "levNew": lev_new,
                               "levOld": lev_old, "combo": combo})
            if not levels:
                continue
            old = extra.get(mid)
            if old is None:
                added += 1
            else:
                # 已有条目：账号视角的信息比成绩反推全（含 show+ 三档），
                # 覆盖就算更新，必须落盘，否则下次启动又回到旧的残缺数据
                updated = True
                if not all(it.get("combo") for it in levels):
                    # 新拿到的缺物量，用旧的补
                    prev = {(int(x.get("level") or 0), int(x.get("levNew") or 0)): x
                            for x in (old.get("levels") or [])}
                    for it in levels:
                        if not it.get("combo"):
                            p = prev.get((it["level"], it["levNew"]))
                            if p:
                                it["combo"] = p.get("combo") or 0
            extra[mid] = {"name": name, "levels": levels, "from": "账号视角"}
        # added=0 时也可能是升级了已有条目（4 档 → 6 档），同样要保存
        if added or updated:
            self._extra = extra
            self._save_extra()
        return added

    def learn_from_view_uid(self, uid):
        """按账号 ID 拉一次它的曲库视角，把主曲库没有的曲子登记进补充表。

        只从**部署者点名的**账号拉：扫码登录的用户不该被拿去补公共曲库。
        返回新登记条数；账号没登录或不是曲库账号时返回 0。
        """
        uid = str(uid or "").strip()
        if not uid:
            return 0
        if self.library_uids and uid not in self.library_uids:
            # 没在 library_uids 里就不碰，避免误用普通用户的凭证
            self.last_error = "补充账号 %s 不在 library_uids 里" % uid
            return 0
        tok = None
        for entry_uid, entry_tok, _exp in _load_token_entries(
                self.plugin_data_dir, self.library_uids):
            if entry_uid == uid:
                tok = entry_tok
                break
        if not tok:
            self.last_error = "补充账号 %s 未登录或凭证已过期" % uid
            return 0
        data = _api("/Dance/MusicData/GetValidMusicList", tok)
        if not isinstance(data, list) or len(data) < 500:
            self.last_error = "补充账号 %s 的曲库返回异常" % uid
            return 0
        # 成功了就清掉上次的失败原因，否则多号轮询时最后一条错误会一直挂着，
        # 让人误以为这次也没补上
        self.last_error = ""
        return self.learn_from_view(data)

    def _detect_delisted(self, ranking_ids):
        """刷新排行榜后，把「旧主库有、新排行榜没有」的曲目标成下架。

        只在本地有旧快照时有效（首次刷新拿不到旧表就跳过）；早就下架、
        从没进过缓存的老曲探不到，只能靠封面反推这类手动来源。
        标记写进补充表（`delisted: true`），不删主库——旧缓存里保留它们
        本来就是防排行榜残缺时丢数据的兜底。
        """
        if not ranking_ids:
            return 0
        old = self._official
        if old is None:
            try:
                with open(self._official_path(), encoding="utf-8") as f:
                    old = json.load(f)
            except (OSError, ValueError):
                old = []
        gone = []
        for song in old or []:
            mid = str(song.get("MusicID") or "")
            if mid and mid not in ranking_ids:
                gone.append(song)
        if not gone:
            return 0
        extra = self.load_extra()
        added = 0
        for song in gone:
            mid = str(song.get("MusicID") or "")
            ent = extra.get(mid)
            if ent is None:
                levels = []
                for it in song.get("MusicItemList") or []:
                    lv = int(it.get("MusicLevel") or 0)
                    if not lv or lv == 20:
                        continue
                    levels.append({
                        "level": lv,
                        "levNew": int(it.get("MusicLevNew") or 0),
                        "levOld": it.get("MusicLev") if it.get("MusicLev") is not None else -1,
                        "combo": int(it.get("MusicCombo") or 0),
                    })
                extra[mid] = {
                    "name": song.get("Name") or "",
                    "levels": levels,
                    "from": "下架检测",
                    "delisted": True,
                    # 旧主库里有曲风就一起带下来，别丢
                    "categoryNew": song.get("MusicCategoryNew"),
                }
                added += 1
            elif not ent.get("delisted"):
                ent["delisted"] = True
                added += 1
        if added:
            self._extra = extra
            self._save_extra()
        return added

    def _merge_extra_into(self, records):
        """把补充表并进查询结果（只读，不改缓存文件）。

        **主曲库和补充表不是优先级竞争，是互补关系**：

        - 排行榜提供全量目录（曲名、定数、难度档），但没有物量和曲风
        - 个人视角（GetValidMusicList）有物量和曲风，但只有该账号能看到的那些
        - 两者都覆盖不到的——段位考试谱、已下架曲、机台独占曲——才进补充表

        所以这里只做两件事：补充表里有、主曲库没有的曲子追加进来；主曲库
        某条缺物量时用补充表补一下（极少见，主要给新歌兜底）。其余字段
        一律以主曲库为准，不覆盖。

        补字段时对单条做拷贝，不污染 `self._official` 内存缓存。
        """
        extra = self.load_extra()
        if not extra:
            return records
        pos = {str(r.get("musicId")): i for i, r in enumerate(records)}
        for mid, ent in extra.items():
            i = pos.get(mid)
            if i is not None:
                # 主曲库已有：只在缺物量时借补充表的值，其余不动
                cur = records[i]
                lv_by_key = {(it.get("level"), it.get("levNew")): it
                             for it in (ent.get("levels") or [])}
                new_levels = None
                for lv in cur.get("levels") or []:
                    if lv.get("combo"):
                        continue
                    e = lv_by_key.get((lv.get("level"), lv.get("levNew")))
                    if not (e and e.get("combo")):
                        continue
                    if new_levels is None:
                        new_levels = list(cur.get("levels") or [])
                    k = new_levels.index(lv)
                    filled = dict(lv)
                    filled["combo"] = e["combo"]
                    new_levels[k] = filled
                if new_levels is not None:
                    patched = dict(cur)
                    patched["levels"] = new_levels
                    records[i] = patched
                continue
            records.append({
                "source": "official",
                "name": ent.get("name") or "?",
                "musicId": int(mid) if mid.isdigit() else mid,
                "levels": _norm_levels([
                    {"MusicLevel": it.get("level"),
                     "MusicLevNew": it.get("levNew") or 0,
                     # levOld 决定显示 [初]/[中]/[高]（0/1/2）还是 [秀]（-1）；
                     # 早先这里一律填 -1，导致补充谱面全被当成秀谱
                     "MusicLev": it.get("levOld", -1),
                     # 物量：账号视角拿到的有完整值；段位曲用 分数/ACC 反推
                     "MusicCombo": it.get("combo") or 0}
                    for it in (ent.get("levels") or [])
                ]),
                "price": None,
                "like": None,
                "ownerId": None,
                "ownerName": "",
                # 两种性质完全不同，标签必须分开：
                #   补充曲目 —— 从账号视角拿的，**整个曲目**的难度和物量都是真的（6 档全）
                #   补充谱面 —— 从成绩/最近游玩反推的，**只有打过的那一个难度**，其余难度未知
                "tags": (["下架曲"] if ent.get("delisted")
                         else (["补充曲目"] if ent.get("from") == "账号视角" else ["补充谱面"])),
                # 让上层知道这条记录覆盖了几个难度，方便提示「其余难度未知」
                "extra_scope": ("song" if (ent.get("from") == "账号视角"
                                            or ent.get("from") == "下架检测") else "chart"),
                "categoryNew": ent.get("categoryNew"),
            })
        return records

    def prune_extra(self):
        """清理补充表：**排行榜也收录了**、且主曲库字段齐全的条目才删。

        补充表是兜底，不是第二份曲库。某首曲子后来重新上架、排行榜收进去了，
        留在补充表里就是纯冗余——查询时白跑一轮比对，还容易让人误以为
        它仍然是「缺失曲目」。

        **判断依据必须是「排行榜全量返回过」，不能只看「主曲库有」**
        （2026-12-15 修）：主曲库是排行榜 + 账号并集的合并结果，
        `Accredit=5` 那类机台独占曲（China-O / China-X）只有账号视角能看到，
        排行榜永远不返回。按「主曲库有」删会把它们清掉，而账号 token 一失效、
        刷新退回排行榜（1040 首），这两首就彻底查不到了——补充表是它们
        唯一的兜底。

        保留三种情况：
        - 排行榜没收录（独占曲、段位考试谱、已下架曲）
        - 主曲库没有这首（仍靠补充表提供）
        - 主曲库有、但某个谱面缺物量（留着补字段）

        拿不到排行榜 ID 表时**一律不删**：宁可留冗余，也不能删错。

        返回删除条数。调用点在官谱刷新成功之后。
        """
        extra = self.load_extra()
        if not extra:
            return 0
        primary = {str(x.get("MusicID") or ""): x for x in (self._official or [])}
        if not primary:
            return 0
        ranking = self.load_ranking_ids()
        if not ranking:
            return 0
        removed = 0
        for mid in list(extra):
            if mid not in ranking:
                continue        # 排行榜都不返回它，删了就真没了
            cur = primary.get(mid)
            if cur is None:
                continue
            levels = cur.get("MusicItemList") or []
            if not levels:
                continue
            # 主曲库还有谱面缺物量 → 留着，查询时会用它补
            if any(not it.get("MusicCombo") for it in levels
                   if int(it.get("MusicLevel") or 0) > 0):
                continue
            del extra[mid]
            removed += 1
        if removed:
            self._extra = extra
            self._save_extra()
        return removed

    def load_official(self):
        """有缓存就直接用，不管多旧——过期数据交给定时任务刷新。

        这样长时间没查曲目后第一次搜索也不会卡在接口请求上。
        返回时把补充表里曲库没有的曲目（段位考试谱、个别机台独占曲）并进来，
        补的是查询口径，不改缓存文件本身：所以每次都返回 `_official` 的副本，
        不然合并结果会越堆越多。
        """
        if self._official is None:
            path = self._official_path()
            loaded = None
            if os.path.exists(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        loaded = [_norm_official(x) for x in json.load(f)]
                except (OSError, ValueError):
                    loaded = None
            if loaded is None:
                if not self.refresh_official(fast=True):
                    raise RuntimeError("官谱接口返回异常")
                loaded = self._official or []
            self._official = loaded
        return self._merge_extra_into(list(self._official))

    def _count_combo_gaps(self, songs):
        """数一下还有多少个谱面缺物量（定数 > 0 才算真实谱面）。"""
        n = 0
        for song in songs or []:
            for it in song.get("MusicItemList") or []:
                if int(it.get("MusicLevel") or 0) > 0 and not it.get("MusicCombo"):
                    n += 1
        return n

    def _count_genre_gaps(self, songs):
        """数一下有多少首缺曲风。

        排行榜只给曲名和定数，**不带 MusicCategoryNew**；新歌第一次上榜时
        旧缓存里也没有它，合并完就是空的。曲风空着不算错（导出时留白），
        但能补就补——账号并集带这个字段。
        """
        return sum(1 for s in (songs or [])
                   if s.get("MusicCategoryNew") is None)

    def _fill_combo_from_union(self, songs):
        """用账号并集补物量（排行榜不返回 MusicCombo，个人视角才返回）。

        顺带补曲风：`MusicCategoryNew` 排行榜同样不返回，缺的成因和物量
        一模一样（新歌首登榜、历史缓存里没有）。既然并集已经拉下来了，
        两个字段一起补，省掉第二次请求。

        为什么必须单独补：排行榜翻页拿到的 1040 首里**一个物量都没有**，
        全靠 `_merge_official_extra` 从旧缓存捞。但旧缓存也是排行榜刷的话
        就是空的——新歌第一次上榜时必然缺口，光靠历史缓存补不上。

        只在真有缺口时才拉并集（需要 token、约 2 秒），没缺口一次请求都不发。
        返回补到的字段条数（物量谱面数 + 曲风曲目数）。
        """
        need = self._count_combo_gaps(songs)
        genre_need = self._count_genre_gaps(songs)
        if not need and not genre_need:
            return 0
        try:
            union = self._fetch_official_union()
        except Exception as e:  # noqa: BLE001
            self.last_error = "补物量/曲风时拉账号并集失败：%s" % e
            self.logger.debug("[dancecube] 补物量/曲风失败：%s", e)
            return 0
        table = {}
        genres = {}
        for song in union or []:
            mid = str(song.get("MusicID") or "")
            cat = song.get("MusicCategoryNew")
            if mid and cat is not None:
                genres[mid] = cat
            for it in song.get("MusicItemList") or []:
                combo = int(it.get("MusicCombo") or 0)
                if not mid or combo <= 0:
                    continue
                table[(mid, it.get("MusicLevNew"), it.get("MusicLevel"))] = combo
        if not table and not genres:
            return 0
        filled = 0
        genre_filled = 0
        for song in songs:
            mid = str(song.get("MusicID") or "")
            if song.get("MusicCategoryNew") is None and mid in genres:
                song["MusicCategoryNew"] = genres[mid]
                genre_filled += 1
            for it in song.get("MusicItemList") or []:
                if it.get("MusicCombo") or int(it.get("MusicLevel") or 0) <= 0:
                    continue
                c = table.get((mid, it.get("MusicLevNew"), it.get("MusicLevel")))
                if c:
                    it["MusicCombo"] = c
                    filled += 1
        self.last_combo_from_union = filled
        self.last_genre_from_union = genre_filled
        return filled + genre_filled

    def refresh_official(self, fast=False):
        """强制重拉官谱并写盘，成功返回 True（定时任务用）。

        数据源按「快慢 + 覆盖度」分三档，**前面的失败才走后面的**：

        1. ``fast=True``：``GetValidMusicList`` 并集（约 2 秒），**要 token**。
           首次没有缓存时用它，避免第一次搜索干等一分钟。
        2. 默认·首选：排行榜**按曲风分类**翻页（2/4/5/6 共 55 页约 60 秒），
           **不需要 token**，全量 1050 首 + 封面 + **曲风**。物量仍然缺，
           由 ``_fill_combo_from_union`` 用账号并集补。
        3. 默认·兜底：分类翻页失败 → 排行榜全量翻页（``musicIndex=0``，
           53 页约 60 秒）。目录/封面/定数与第 2 档逐字段一致，只少了曲风，
           那就连曲风也一起靠并集补。

        三档都失败才退回 ``GetValidMusicList`` 并集；全挂才算刷新失败。
        """
        if not _OFFICIAL_LOCK.acquire(blocking=False):
            self.last_error = "上一次官谱刷新还没结束"
            return False  # 已有线程在拉
        songs = None
        source = ""
        ranking_ids = None
        try:
            if not fast:
                # 首选：按曲风分类翻，自带 MusicCategoryNew
                try:
                    songs = self._fetch_official_ranking(RANKING_GENRE_INDEXES)
                    source = "曲风分类"
                    # 先记下排行榜这一版的全量 ID，供 prune_extra 判断
                    # 「哪些曲子是公开稳定可查的」。必须在合并旧缓存之前取：
                    # 合并后的列表会混进账号并集独有的曲子。
                    ranking_ids = {str(x.get("MusicID")) for x in songs
                                   if str(x.get("MusicID") or "").strip()}
                except Exception as e:  # noqa: BLE001
                    self.last_error = "曲风分类拉取失败，回退全量排行榜：%s" % e
                    songs = None
                # 兜底一：全量排行榜，曲风靠并集补
                if not songs:
                    try:
                        songs = self._fetch_official_ranking((0,))
                        source = "排行榜"
                        ranking_ids = {str(x.get("MusicID")) for x in songs
                                       if str(x.get("MusicID") or "").strip()}
                    except Exception as e:  # noqa: BLE001
                        self.last_error = "排行榜也失败，回退账号并集：%s" % e
                        songs = None
            if not songs:
                songs = self._fetch_official_union()
                source = "账号并集"
        except Exception as e:  # noqa: BLE001
            self.last_error = "官谱拉取异常：%s" % e
            return False
        finally:
            _OFFICIAL_LOCK.release()
        if not isinstance(songs, list) or len(songs) < 500:
            got = len(songs) if isinstance(songs, list) else "非列表"
            self.last_error = "官谱数据残缺（%s 条），不覆盖缓存" % got
            return False  # 接口异常返回残缺数据时不要覆盖好缓存
        # 合并：排行榜和个人视角是互补的（一个给目录、一个给物量/曲风），
        # 谁都不能直接把对方的数据抹掉
        songs, filled = self._merge_official_extra(songs)
        self.last_combo_filled = filled
        # 合并完还有缺口说明旧缓存里也没有（新歌首次上榜），这时才去拉个人视角。
        # 排行榜**任何** musicIndex 都不带 MusicCombo，所以物量缺口基本恒存在；
        # 曲风在「曲风分类」那条路上自带，只有退回全量排行榜/账号并集时才可能缺。
        # 两个条件都要查：只补物量不补曲风的话，兜底路径下新歌曲风会一直空着。
        if self._count_combo_gaps(songs) or self._count_genre_gaps(songs):
            self._fill_combo_from_union(songs)
        # 曲库视角按账号授权走，条数会跳（实测 940 / 1040 / 1042）。
        # 并集那条路条数只会稳步增长；排行榜那条是固定全量。
        if ranking_ids:
            # 覆盖 self._official 之前检测：旧主库有、新排行榜没有 = 下架
            try:
                self._detect_delisted(ranking_ids)
            except Exception:  # noqa: BLE001
                pass
        self._official = [_norm_official(x) for x in songs]
        errors = []
        if ranking_ids:
            # 落盘：重启后仍能安全剪枝，不用等下一次排行榜翻页
            self._ranking_ids = ranking_ids
            if not self._save_ranking_ids():
                errors.append("排行榜 ID 表写入失败")
        # 补充表是兜底：主曲库已经收进去的条目就没必要留着
        self.prune_extra()
        # 写盘失败不影响本次结果（内存已是新数据），但得留痕，否则重启回旧数据没法解释
        if not _atomic_json(self._official_path(), songs):
            errors.append("官谱缓存写入失败")
        self.last_error = "；".join(errors)
        self.last_official_source = source
        return True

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
        """按曲风分类翻页拉取自制谱（调用方负责加锁）。

        列表接口不返回曲风，但支持 ``language`` 参数按曲风筛选。五类各翻
        一遍，曲风由请求参数反推，音乐库就有了自制谱的曲风。
        """
        items, seen = [], set()
        for lang in USER_LANG_CATEGORIES:
            page, got, total = 1, 0, 0
            while page <= 30:
                d = self._fetch(
                    "/Dance/api/Goods/GetGoodsMusic",
                    {"page": page, "pagesize": 1000, "orderby": 3,
                     "ordertype": 2, "language": lang},
                    max_bytes=USER_PAGE_MAX_BYTES,
                )
                lst = (d or {}).get("List") or []
                if not lst:
                    break
                for x in lst:
                    mid = str(x.get("MusicID") or "")
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    items.append(_norm_user(x, lang))
                got += len(lst)
                total = int((d or {}).get("RecordCount") or 0)
                # RecordCount 缺失或为 0 时继续翻，直到拿到空页为止
                if total > 0 and got >= total:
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
        genre = GENRE_NAMES.get(record.get("categoryNew"))
        if genre:
            lines.append("  曲风：%s" % genre)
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
        is_official = record.get("source") == "official"
        if not is_official and (owner_id or owner_name):
            lines.append("  作者：【%s】%s" % (owner_id or "-", owner_name or ""))
        tags = record.get("tags") or []
        if tags:
            label = " / ".join(tags)
            # 补充谱面只有打过的那个难度，不明说的话容易被当成「这曲只有一档」
            if record.get("extra_scope") == "chart":
                label += "（仅记录已游玩难度，其余未知）"
            lines.append("  标签：%s" % label)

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
