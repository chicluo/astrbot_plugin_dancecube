# -*- coding: utf-8 -*-
"""R12 池推算图（/myrtr12）——公式、轮动规则、12 条池内曲目、预测 vs 官方。"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from .raster import Image, ImageDraw  # noqa: E402

from . import image as _im  # noqa: E402
from .r12 import POOL_N, B15_N, b15_for_rating, b15_sum_of, predict_lv  # noqa: E402

W = _im.W
M = _im.M
C_ACCENT = _im.C_ACCENT
C_ACCENT2 = _im.C_ACCENT2
C_TEXT = _im.C_TEXT
C_MUTED = _im.C_MUTED
C_DIM = _im.C_DIM
F_BOLD = _im.F_BOLD
F_REG = _im.F_REG
F_LIGHT = _im.F_LIGHT


def _card(d, y, h):
    _im.rounded(d, (M, y, W - M, y + h), 20, (255, 255, 255, 16))


def draw_formula_card(d, y, b15_sum, pool_sum, pred, official, gap=False):
    h = 286
    _card(d, y, h)
    title = "战力推算 · R12 滚动池"
    title_font = _im.font(F_BOLD, 25)
    _im.text(d, (M + 24, y + 16), title, font=title_font)
    tw = d.textlength(title, font=title_font)
    bx = M + 24 + tw + 14
    _im.rounded(d, (bx, y + 19, bx + 52, y + 43), 7, (255, 165, 110, 46))
    _im.text(d, (bx + 26, y + 31), "BETA", font=_im.font(F_BOLD, 14),
             fill=(255, 165, 110), anchor="mm")
    _im.text(d, (W - M - 24, y + 22), "池 %d / %d" % (POOL_N, POOL_N),
             font=_im.font(F_LIGHT, 16), fill=C_DIM, anchor="ra")

    fy = y + 56
    _im.text(d, (M + 24, fy), "LvRatio = int( ( B15_sum + R12_sum ) / %d )" % (B15_N + POOL_N),
             font=_im.font(F_BOLD, 21), fill=C_ACCENT)
    _im.text(d, (M + 24, fy + 34),
             "B15_sum = %.2f    R12_sum = %.2f    预测 %d    官方 %d    差 %+d"
             % (b15_sum, pool_sum, int(pred), official, int(pred) - official),
             font=_im.font(F_REG, 18), fill=C_MUTED)

    ry = fy + 72
    _im.text(d, (M + 24, ry), "轮动规则", font=_im.font(F_BOLD, 18), fill=C_TEXT)
    rules = [
        ("新局战力 > 池最低", "顶掉池内战力最低的那局", C_ACCENT),
        ("新局战力 < 池最低，且 ACC < 98", "顶掉游玩时间最早的那局（FIFO）", (255, 165, 110)),
        ("新局战力 < 池最低，且 ACC ≥ 98", "池不动（SSS 评级保护）", C_ACCENT2),
    ]
    for i, (cond, act, col) in enumerate(rules):
        yy = ry + 28 + i * 26
        _im.text(d, (M + 34, yy), "·", font=_im.font(F_BOLD, 18), fill=col)
        _im.text(d, (M + 52, yy), cond, font=_im.font(F_REG, 17), fill=C_MUTED)
        _im.text(d, (M + 392, yy), "→", font=_im.font(F_REG, 17), fill=C_DIM)
        _im.text(d, (M + 416, yy), act, font=_im.font(F_REG, 17), fill=col)

    if gap:
        note = ("注意：距上次出图已超过 30 局，中间可能有局没滚进池子，"
                "预测会偏低 —— 多出几次图即可校准。")
        note_col = (255, 165, 110)
    else:
        note = "※ 每出一次战力分析图都会把新打的局滚进池子；持续使用结果会越来越准。"
        note_col = C_ACCENT2
    _im.text(d, (M + 24, y + h - 32), note,
             font=_im.font(F_LIGHT, 16), fill=note_col)
    return y + h


def draw_pool_table(d, y, pool, official):
    row_h = 40
    h = 74 + POOL_N * row_h + 16
    _card(d, y, h)
    _im.text(d, (M + 24, y + 16), "R12 池内曲目", font=_im.font(F_BOLD, 25))
    _im.text(d, (W - M - 24, y + 22), "战力降序 · 只统计官谱、ACC≥70",
             font=_im.font(F_LIGHT, 16), fill=C_DIM, anchor="ra")

    # 表头
    hy = y + 56
    hf = _im.font(F_LIGHT, 15)
    for x, s, anc in ((M + 24, "序号", "lm"), (M + 76, "曲目名", "lm"),
                      (M + 420, "定数", "lm"), (M + 486, "ACC", "lm"),
                      (M + 620, "单曲战力", "lm"), (M + 760, "游玩时间", "lm")):
        _im.text(d, (x, hy), s, font=hf, fill=C_DIM, anchor=anc)

    row_f = _im.font(F_REG, 19)
    num_f = _im.font(F_BOLD, 18)
    lv_f = _im.font(F_BOLD, 17)
    acc_f = _im.font(F_REG, 18)
    rat_f = _im.font(F_BOLD, 20)
    tm_f = _im.font(F_LIGHT, 16)

    items = sorted(pool, key=lambda p: -p.get("rating", 0))
    # 池里 play_time 最早的那局 —— FIFO 下就是下一个被顶掉的对象，用暖色标出来
    oldest = min((it.get("play_time") or "" for it in items), default="")
    y0 = y + 76
    for i in range(POOL_N):
        cy = y0 + i * row_h
        mid = cy + row_h // 2 - 1
        if i % 2 == 1:
            _im.rounded(d, (M + 16, cy, W - M - 16, cy + row_h), 8, (255, 255, 255, 8))
        if i >= len(items):
            _im.text(d, (M + 24, mid), "%02d" % (i + 1), font=num_f, fill=C_DIM, anchor="lm")
            _im.text(d, (M + 76, mid), "（空位，继续打歌即可填充）", font=row_f,
                     fill=C_DIM, anchor="lm")
            continue
        it = items[i]
        _im.text(d, (M + 24, mid), "%02d" % (i + 1), font=num_f,
                 fill=C_ACCENT if i < 3 else C_DIM, anchor="lm")

        name = it.get("name") or ""
        maxw = 330
        if d.textlength(name, font=row_f) > maxw:
            while name and d.textlength(name + "…", font=row_f) > maxw:
                name = name[:-1]
            name += "…"
        _im.text(d, (M + 76, mid), name, font=row_f, fill=C_TEXT, anchor="lm")

        lx = M + 420
        _im.rounded(d, (lx, mid - 12, lx + 46, mid + 12), 8, (79, 227, 193, 38))
        _im.text(d, (lx + 23, mid), "Lv%d" % (it.get("level") or 0), font=lv_f,
                 fill=C_ACCENT, anchor="mm")

        _im.text(d, (M + 486, mid), "%.2f%%" % (it.get("acc") or 0), font=acc_f,
                 fill=C_TEXT, anchor="lm")
        _im.text(d, (M + 620, mid), "%.2f" % (it.get("rating") or 0), font=rat_f,
                 fill=C_ACCENT, anchor="lm")
        pt = (it.get("play_time") or "")[:16]
        is_oldest = bool(oldest) and it.get("play_time") == oldest
        _im.text(d, (M + 760, mid), pt, font=tm_f,
                 fill=(255, 165, 110) if is_oldest else C_MUTED, anchor="lm")

    if oldest:
        _im.text(d, (W - M - 24, y + h - 24),
                 "橙色时间 = 池内最旧，下一个被顶掉的就是它（低分非 SSS 时）",
                 font=_im.font(F_LIGHT, 14), fill=C_DIM, anchor="ra")

    return y + h


def draw_summary(d, y, pool, b15_sum, pred, official):
    h = 92
    _card(d, y, h)
    pool_sum = sum(p.get("rating", 0) for p in pool)
    avg = pool_sum / len(pool) if pool else 0
    _im.text(d, (M + 24, y + 18), "池合计", font=_im.font(F_LIGHT, 17), fill=C_DIM)
    _im.text(d, (M + 24, y + 44), "%.2f" % pool_sum, font=_im.font(F_BOLD, 24), fill=C_ACCENT)
    _im.text(d, (M + 220, y + 18), "池平均", font=_im.font(F_LIGHT, 17), fill=C_DIM)
    _im.text(d, (M + 220, y + 44), "%.2f" % avg, font=_im.font(F_BOLD, 24), fill=C_ACCENT)
    _im.text(d, (M + 420, y + 18), "池内最低", font=_im.font(F_LIGHT, 17), fill=C_DIM)
    lo = min((p.get("rating", 0) for p in pool), default=0)
    _im.text(d, (M + 420, y + 44), "%.2f" % lo, font=_im.font(F_BOLD, 24), fill=(255, 165, 110))
    _im.text(d, (M + 620, y + 18), "距官方", font=_im.font(F_LIGHT, 17), fill=C_DIM)
    diff = int(pred) - official
    _im.text(d, (M + 620, y + 44), "%+d" % diff, font=_im.font(F_BOLD, 24),
             fill=C_ACCENT if diff == 0 else (255, 165, 110))
    _im.text(d, (M + 760, y + 18), "预测 / 官方", font=_im.font(F_LIGHT, 17), fill=C_DIM)
    _im.text(d, (M + 760, y + 44), "%d / %d" % (int(pred), official),
             font=_im.font(F_BOLD, 24), fill=C_TEXT)
    return y + h


def build_r12(player, pool_data):
    """生成 R12 推算图。"""
    info = player.info() or {}
    pool = pool_data.get("pool") or []
    b15 = b15_for_rating(player, 15)   # 剔除定数 20 后重新取前 15，只用于算总和
    b15_sum = b15_sum_of(b15)
    pool_sum = sum(p.get("rating", 0) for p in pool)
    pred = predict_lv(b15_sum, pool_sum)
    official = int(info.get("LvRatio") or 0)

    y = 214
    formula_h = 286
    table_h = 74 + POOL_N * 40 + 16
    summary_h = 92
    H = y + formula_h + 16 + table_h + 16 + summary_h + 96

    img = _im.gradient_bg(W, H)
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)

    _im.draw_header(img, d, info)
    yy = y
    yy = draw_formula_card(d, yy, b15_sum, pool_sum, pred, official,
                           gap=bool(pool_data.get("gap")))
    yy = draw_pool_table(d, yy + 16, pool, official)
    yy = draw_summary(d, yy + 16, pool, b15_sum, pred, official)
    _im.draw_footer(d, H, "R12 推算")

    return Image.alpha_composite(img.convert("RGBA"), ov).convert("RGB")
