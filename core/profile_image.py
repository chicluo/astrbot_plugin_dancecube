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
from PIL import Image, ImageDraw

from .image import (
    C_ACCENT,
    C_ACCENT2,
    C_DIM,
    C_MUTED,
    C_TEXT,
    F_BOLD,
    F_LIGHT,
    F_REG,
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

GENRE_ORDER = [("国语", (255, 165, 110)), ("欧美", (123, 140, 255)),
               ("韩文", (79, 227, 193)), ("其他", (160, 160, 180))]


def _ladder_name(grade):
    try:
        g = int(grade)
    except (TypeError, ValueError):
        return "-"
    if 0 <= g < len(LADDER_NAMES):
        return LADDER_NAMES[g]
    return "-"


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
        text(d, (W - M - 22, y + 22), sub, font(F_LIGHT, 16), fill=C_DIM, anchor="ra")
    return y + h


def draw_grade_stats(d, y, played):
    """评级分布，一排 5 框：AP / FC / SSS / SS / S。

    AP 和 FC 是「是否满分/全连」的维度，SSS/SS/S 是完成度维度，两者并列；
    A 及以下不单独占格（统计意义不大），想看细的用 /myrtap30。
    """
    gc = _grade_counts(played)
    no = sum(1 for s in played if int(s.get("ownerType") or 0) == 1 and s.get("grade") == "FC")
    nu = sum(1 for s in played if int(s.get("ownerType") or 0) != 1 and s.get("grade") == "FC")
    boxes = [
        ("AP", _fmt_pair(gc["AP"])),
        ("FC", _fmt_pair((no, nu))),
        ("SSS", _fmt_pair(gc["SSS"])),
        ("SS", _fmt_pair(gc["SS"])),
        ("S", _fmt_pair(gc["S"])),
    ]
    draw_stats(d, y, boxes)
    return y + 84


def build_info(player, catalog_total=None):
    """生成个人信息卡片（PIL.Image）。"""
    info = player.info()
    acc = player.account() or {}
    raw_items = player.stats_items() or []
    items_list = [i for i in raw_items if isinstance(i, dict)]
    hist = player.history() or []
    try:
        grade, point = player.ladder()
    except Exception:  # noqa: BLE001
        grade, point = None, None

    played = player.scores() or []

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
            ("积分", fmt_int(info.get("MusicScore"))),
            ("全连率", "%.2f%%" % (float(info.get("ComboPercent") or 0) / 100)),
            ("全国排名", fmt_int(info.get("RankNation"))),
            ("金币", fmt_int(acc.get("Gold"))),
            # ReplyTextItemID=5 是官方「游玩次数」的固定项，接口只给 ID + 数值
            ("游玩次数", _item_by_type(items_list, 5)),
        ],
    )
    draw_stats(
        d, y2,
        [
            ("天梯段位", _ladder_name(grade)),
            ("天梯分", fmt_int(point) if point is not None else "-"),
            ("拼机胜率", _rate_text(items_list, 13)),
            ("战队赛胜率", _rate_text(items_list, 9)),
            ("通过歌曲", _item_by_type(items_list, 6)),
        ],
    )

    draw_grade_stats(d, y3, played)
    draw_history(d, y5, hist_h, hist)

    draw_footer(d, H)
    return Image.alpha_composite(img.convert("RGBA"), ov).convert("RGB")