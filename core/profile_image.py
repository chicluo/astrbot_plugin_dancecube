"""个人信息卡片图。

排版（自上而下）：
  头像 + 昵称/地区/战队 + 战力值
  第一排统计：积分 / 全连率 / 全国排名 / 金币 / 游玩次数
  第二排统计：天梯段位 / 天梯分 / 音符速度 / 城市 / 战队
  成绩分层：AP / SSS / SS / S / A / 未达标，并按官谱、自制谱分开
  曲风分布 + 通关进度
  战力变化曲线

风格与战力分析图一致，复用 dc_image 的配色和绘制工具。
"""
from .raster import Image, ImageDraw

from .image import (
    C_DIM,
    F_BOLD,
    F_LIGHT,
    M,
    W,
    draw_footer,
    draw_header,
    draw_history,
    draw_stats,
    fmt_int,
    font,
    gradient_bg,
    rounded,
    text,
)

LADDER_NAMES = ["未定级", "一星", "二星", "三星", "星钻", "表神", "里神"]

# 成绩分层：按完成度分档，与「ACC 分布」卡片口径一致
GRADE_BINS = [
    ("AP", lambda a: a >= 99.995, (123, 140, 255)),
    ("SSS", lambda a: 98 <= a < 99.995, (79, 227, 193)),
    ("SS", lambda a: 95 <= a < 98, (110, 200, 230)),
    ("S", lambda a: 90 <= a < 95, (120, 160, 230)),
    ("A", lambda a: 85 <= a < 90, (140, 140, 190)),
    ("未达标", lambda a: a < 85, (120, 120, 140)),
]

def _ladder_name(grade):
    try:
        g = int(grade)
    except (TypeError, ValueError):
        return "-"
    if 0 <= g < len(LADDER_NAMES):
        return LADDER_NAMES[g]
    return "-"


def _short_season(name):
    """「天梯赛S5赛季」→ 'S5'；「娱乐赛季2」→ '2'；取不到数字返回空串。"""
    s = str(name or "")
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        return ""
    return ("S" if ("S" in s or "s" in s) else "") + digits


def _item_by_type(items, item_type, default="-"):
    """按 ItemType 取 ReplyTextItem。

    这个接口用 ItemType 区分含义，ReplyTextItemID 是另一套编号，别混用。
      13 个人胜率 / 9 团队胜率 / 6 通过歌曲 / 5 游玩次数 / 3 游玩年龄
    """
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            if int(it.get("ItemType")) == item_type:
                v = str(it.get("Content") or "").strip()
                return v or default
        except (TypeError, ValueError):
            continue
    return default


def _rate_text(items, item_type):
    """胜率：接口给「39.71%」或「无」，无则显示 -。"""
    v = _item_by_type(items, item_type)
    return v if v.endswith("%") else "-"


def _grade_counts(played):
    """按 GRADE_BINS 统计，返回 {档名: (官谱数, 自制谱数)}。"""
    out = {}
    for name, fn, _c in GRADE_BINS:
        o = sum(1 for s in played if int(s.get("ownerType") or 0) == 1 and fn(s["acc"]))
        u = sum(1 for s in played if int(s.get("ownerType") or 0) != 1 and fn(s["acc"]))
        out[name] = (o, u)
    return out


def _fmt_pair(pair):
    """官谱+自制：两数都非零时写成 342+29，否则只写一个。"""
    o, u = pair
    if o and u:
        return "%d+%d" % (o, u)
    return str(o or u)


def _card(d, y, h, title, sub=""):
    rounded(d, (M, y, W - M, y + h), 20, (255, 255, 255, 16))
    text(d, (M + 22, y + 16), title, font=font(F_BOLD, 25))
    if sub:
        text(d, (W - M - 22, y + 22), sub, font(F_REG, 16), fill=C_DIM, anchor="ra")
    return y + h


def draw_grade_stats(d, y, played, missing="已隐藏"):
    """评级分布，一排 5 框：AP / SSS(不含AP) / SS / S / FC(不含AP)。

    AP 和 FC 是「是否满分/全连」的维度，SSS/SS/S 是完成度维度，两者并列；
    A 及以下不单独占格（统计意义不大），想看细的用 /myrtap30。
    played=None 时整排写 missing（他人隐私「已隐藏」/ 接口不可用「不可用」）。
    """
    if played is None:
        draw_stats(d, y, [(n, missing) for n in
                          ("AP", "SSS(不含AP)", "SS", "S", "FC(不含AP)")])
        return y + 84
    gc = _grade_counts(played)
    no = sum(1 for s in played if int(s.get("ownerType") or 0) == 1 and s.get("grade") == "FC")
    nu = sum(1 for s in played if int(s.get("ownerType") or 0) != 1 and s.get("grade") == "FC")
    boxes = [
        ("AP", _fmt_pair(gc["AP"])),
        ("SSS(不含AP)", _fmt_pair(gc["SSS"])),
        ("SS", _fmt_pair(gc["SS"])),
        ("S", _fmt_pair(gc["S"])),
    ("FC(不含AP)", _fmt_pair((no, nu))),
    ]
    draw_stats(d, y, boxes)
    return y + 84


def build_info(player, catalog_total=None):
    """生成个人信息卡片（core.raster.Image）。

    player 可以是本账号的 Player，也可以是 /查看 用的他人适配器（OtherPlayer）。
    看不到的原因分两种：接口只认本人 → 「不可用」；对方设了隐私 → 「已隐藏」。
    """
    info = player.info() or {}
    acc = player.account()               # None = 不可用（接口只给本人）
    raw_items = player.stats_items()     # None = 不可用
    items_list = [i for i in (raw_items or []) if isinstance(i, dict)]
    hist = player.history()              # None = 不可用
    try:
        ladder = player.ladder()
    except Exception:  # noqa: BLE001
        ladder = None
    grade, point = ladder if ladder is not None else (None, None)

    played = player.scores()             # None = 隐私「已隐藏」/ 接口失败「不可用」
    hidden = "已隐藏"
    unavailable = "不可用"
    private = bool(info.get("IsPrivate"))
    other_view = bool(getattr(player, "other_view", False))
    # 资料字段只有隐私账号才会缺，其余缺失按接口不可用处理
    info_missing = hidden if private else unavailable

    # 他人视图的替代口径（OtherPlayer 才有；自己直接走 ReplyTextItem/GetQuanMinSeasons）
    def _opt_text(name):
        fn = getattr(player, name, None)
        if not callable(fn):
            return None
        try:
            return fn()
        except Exception:  # noqa: BLE001
            return None

    ladder_point_text = _opt_text("ladder_point_text")
    team_win_text = _opt_text("team_win_text")
    passed_text = _opt_text("passed_text")
    season_short = ""
    season_fn = getattr(player, "ladder_season_name", None)
    if callable(season_fn):
        try:
            season_short = _short_season(season_fn())
        except Exception:  # noqa: BLE001
            season_short = ""
    season_tag = "(%s)" % season_short if season_short else ""

    stat_h = 84
    gap = 16
    y1 = 196
    y2 = y1 + stat_h + gap
    y3 = y2 + stat_h + gap          # 评级一排
    y5 = y3 + stat_h + gap
    hist_h = 286
    H = y5 + hist_h + 86

    img = gradient_bg(W, H)
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)

    draw_header(img, d, info)

    draw_stats(
        d, y1,
        [
            ("积分", info_missing if info.get("MusicScore") is None
             else fmt_int(info.get("MusicScore"))),
            ("全连率", info_missing if info.get("ComboPercent") is None
             else "%.2f%%" % (float(info.get("ComboPercent") or 0) / 100)),
            ("全国排名", info_missing if info.get("RankNation") is None
             else fmt_int(info.get("RankNation"))),
            ("金币", unavailable if acc is None else fmt_int(acc.get("Gold"))),
            # ReplyTextItemID=5 是官方「游玩次数」的固定项，接口只给 ID + 数值
            ("游玩次数", unavailable if raw_items is None
             else _item_by_type(items_list, 5)),
        ],
    )
    draw_stats(
        d, y2,
        [
            ("天梯段位" + season_tag,
             unavailable if ladder is None else _ladder_name(grade)),
            ("天梯分" + season_tag, ladder_point_text if ladder_point_text is not None
             else (info_missing if other_view
                   else (unavailable if ladder is None
                         else (fmt_int(point) if point is not None else "-")))),
            ("拼机胜率", unavailable if raw_items is None
             else _rate_text(items_list, 13)),
            ("战队赛胜率", team_win_text if team_win_text is not None
             else (info_missing if other_view
                   else (unavailable if raw_items is None
                         else _rate_text(items_list, 9)))),
            ("通过歌曲", passed_text if passed_text is not None
             else (info_missing if other_view
                   else (unavailable if raw_items is None
                         else _item_by_type(items_list, 6)))),
        ],
    )

    draw_grade_stats(d, y3, played,
                     hidden if private else unavailable)
    if hist is None:
        rounded(d, (M, y5, W - M, y5 + hist_h), 20, (255, 255, 255, 16))
        text(d, (M + 22, y5 + 16), "战力变化", font=font(F_BOLD, 25))
        text(d, (W // 2, y5 + hist_h // 2), unavailable,
             font=font(F_LIGHT, 22), fill=C_DIM, anchor="mm")
    else:
        draw_history(d, y5, hist_h, hist)

    draw_footer(d, H)
    return Image.alpha_composite(img.convert("RGBA"), ov).convert("RGB")
