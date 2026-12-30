"""把舞立方全部成绩导出成 xlsx（自适应列宽）。

文件名固定为「<角色ID>全部成绩.xlsx」，保存到管理员本机目录。
列：序号 / 曲名 / MusicID / 定数 / 难度 / 曲风 / ACC / 分数 / Miss / Combo / 战力 / 评级 / 游玩时间 / 来源 / 排名
"""
import os
import re
from datetime import datetime

# openpyxl 是可选依赖：缺了就只在导出时报错，插件本体照常加载。
try:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
except Exception:  # pragma: no cover - optional dependency may be half-installed
    Workbook = None
    Alignment = Font = PatternFill = None
    get_column_letter = None

from .client import _time_key
from .catalog import NO_OPENPYXL, auto_widths
from .safe import safe_cell

DEFAULT_EXPORT_DIR = ""

HEADERS = [
    "序号", "曲名", "MusicID", "定数", "难度", "曲风", "ACC",
    "分数", "Miss", "Combo", "战力", "评级", "游玩时间", "来源", "排名",
]

HEADER_FILL = PatternFill("solid", fgColor="1F3B4D") if Workbook else None
HEADER_FONT = Font(color="FFFFFF", bold=True) if Workbook else None
CENTER = Alignment(horizontal="center", vertical="center") if Workbook else None
LEFT = Alignment(horizontal="left", vertical="center") if Workbook else None
RIGHT = Alignment(horizontal="right", vertical="center") if Workbook else None


def safe_filename(name):
    """去掉 Windows 文件名非法字符。"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name or "")).strip(" .")
    return name or "unknown"


def _sort_scores(scores):
    """导出排序：定数倒序 → 浮点 ACC 倒序 → 游玩时间倒序。

    时间键用两次排序实现（datetime 没法取负）：先按时间倒序，再用稳定排序按
    定数、浮点 ACC 排，同组内自然保持时间倒序。
    """
    ordered = sorted(scores, key=lambda s: _time_key(s.get("time")), reverse=True)
    return sorted(
        ordered,
        key=lambda s: (
            -int(s.get("level") or 0),
            -float(s.get("float_acc") if s.get("float_acc") is not None
                   else float(s.get("acc") or 0) / 100.0),
        ),
    )


EXPORT_KINDS = {
    "all": "全部成绩",
    "official": "官谱成绩",
    "user": "自制谱成绩",
    "favorites": "收藏成绩",
}

MATCH_KINDS = {
    "ladder": ("天梯赛", 4),
    "quanmin": ("全民星", 3),
    "team": ("战队赛", 1),
}

LADDER_HEADERS = [
    "序号", "开始时间", "结束时间", "曲名", "MusicID", "赛季",
    "结果", "天梯分变化", "结算后总分", "金币", "星券",
]
QUANMIN_HEADERS = [
    "序号", "开始时间", "结束时间", "曲名", "MusicID", "赛季",
    "名次", "分数变化", "赛季内累计", "金币", "星券",
]
TEAM_HEADERS = [
    "序号", "开始时间", "结束时间", "曲名", "MusicID",
    "分数", "对手", "对手ID", "金币", "星券",
]


def export_scores(player, out_dir=DEFAULT_EXPORT_DIR, kind="all", only_ids=None):
    """生成 xlsx，返回 (路径, 行数, 玩家名, 角色ID)。

    kind: all=全部 / official=只官谱 / user=只自制谱 / favorites=只收藏曲目。
    only_ids: 指定曲目 ID 集合（收藏导出用），优先级高于 kind 过滤。
    文件名与 sheet 名按口径区分。
    """
    if not out_dir or not str(out_dir).strip():
        raise RuntimeError("导出目录未指定")
    scores = player.scores() or []
    if only_ids is not None:
        want = {str(x) for x in only_ids}
        scores = [s for s in scores if str(s.get("musicId")) in want]
    elif kind == "official":
        scores = [s for s in scores if int(s.get("ownerType") or 0) == 1]
    elif kind == "user":
        scores = [s for s in scores if int(s.get("ownerType") or 0) != 1]
    if not scores:
        if kind == "favorites":
            raise RuntimeError("收藏里的曲目都没有成绩（可能还没玩过）")
        raise RuntimeError("没有可导出的成绩")

    label = EXPORT_KINDS.get(kind, EXPORT_KINDS["all"])
    info = player.info() or {}
    player_name = info.get("UserName") or "舞立方玩家"
    role_id = str(info.get("UserID") or player.uid or "unknown")

    rows = _sort_scores(scores)

    if Workbook is None:
        raise RuntimeError(NO_OPENPYXL)
    wb = Workbook()
    ws = wb.active
    ws.title = label
    ws.append(HEADERS)

    # 序号用 SUBTOTAL(103, ...) 而不是写死 1/2/3：103 = COUNTA + 忽略隐藏行，
    # 这样在 Excel 里筛选之后序号会自动重排成 1、2、3…，不会留下断号。
    # 统计范围从 B2 扩到当前行，靠「曲名列非空」计数。
    for i, s in enumerate(rows, 2):
        ws.append([
            "=SUBTOTAL(103,$B$2:B%d)" % i,
            safe_cell(s.get("name") or ""),
            s.get("musicId"),
            int(s.get("level") or 0),
            safe_cell(s.get("levelTypeName") or ""),
            safe_cell(s.get("clsName") or ""),
            round(float(s.get("acc") or 0), 2),
            int(s.get("score") or 0),
            int(s.get("miss") or 0),
            int(s.get("combo") or 0),
            int(s.get("rating") or 0),
            safe_cell(s.get("grade") or ""),
            safe_cell(s.get("time") or ""),
            "官谱" if int(s.get("ownerType") or 0) == 1 else "自制谱",
            s.get("ranking"),
        ])

    # 表头样式
    for cell in ws[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = CENTER

    # 列格式
    numeric_cols = {"序号", "定数", "ACC", "分数", "Miss", "Combo", "战力", "排名"}
    for col_idx, header in enumerate(HEADERS, 1):
        letter = get_column_letter(col_idx)
        if header in numeric_cols:
            for cell in ws[letter][1:]:
                cell.alignment = RIGHT
        else:
            for cell in ws[letter][1:]:
                cell.alignment = LEFT

    acc_col = get_column_letter(HEADERS.index("ACC") + 1)
    for cell in ws[acc_col][1:]:
        cell.number_format = '0.00"%"'

    # 自适应列宽：表头 +2、数据 +2（原来是 +5/+3，序号列白得比字还宽）。
    # 序号写的是 =SUBTOTAL(...) 公式，fit_width 会把公式按 0 算，
    # 所以这里给序号列一个下限，别让它窄到看不出是第几行。
    auto_widths(ws, HEADERS, floors={"序号": max(6, len(str(len(rows))) + 4)})

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    ws.row_dimensions[1].height = 22

    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(
        out_dir, "%s%s%s.xlsx" % (safe_filename(role_id), label, stamp)
    )

    wb.save(path)
    return path, len(rows), player_name, role_id


def _points_by_season(records, season_points):
    """每局结算后的总分，按赛季分别算。

    接口只给单局变化（StarPointAdded），拿得到赛季总分（LevelPoint>0）就
    从当前分往回减；拿不到的（S1~S3 这类老赛季接口返回 0）只能退化成
    该赛季从 0 逐局累加，标注为「赛季内累计」而不是真实总分。
    """
    after = {}
    by_season = {}
    for r in records:
        by_season.setdefault(r.get("MatchDefineID"), []).append(r)
    for defid, rows in by_season.items():
        total = int(season_points.get(defid) or 0)
        if total > 0:
            running = total
            for r in reversed(rows):      # rows 已按时间正序
                after[r.get("MatchID")] = running
                running -= int(r.get("StarPointAdded") or 0)
        else:
            running = 0
            for r in rows:
                running += int(r.get("StarPointAdded") or 0)
                after[r.get("MatchID")] = running
    return after


def _season_no(text):
    """「S5」「天梯赛S5赛季」「5」→ '5'；取不出一律空串。"""
    return "".join(ch for ch in str(text or "") if ch.isdigit())


def export_matches(player, out_dir=DEFAULT_EXPORT_DIR, kind="ladder", season=None,
                   target=False):
    """导出对战记录 xlsx，返回 (路径, 行数, 玩家名, 角色ID)。

    kind: ladder=天梯赛 / quanmin=全民星 / team=战队挑战赛。
    天梯有赛季总分可倒推「结算后总分」；全民星没有赛季总分接口，
    总分列退化为「导出范围内累计」；战队赛给分数与对手 ID。
    season: 只导该赛季（如 'S5'），仅对天梯生效，None=全部赛季。
    target=True：导出的是别人。对方赛季总分接口拿不到（GetQuanMinSeasons
    只认登录账号），天梯的「结算后总分」列改标「赛季内累计」。
    """
    if not out_dir or not str(out_dir).strip():
        raise RuntimeError("导出目录未指定")
    label, match_type = MATCH_KINDS.get(kind, MATCH_KINDS["ladder"])
    records = player.matches(match_type) or []
    if not records:
        raise RuntimeError("没有可导出的%s记录（该模式只有部分机台有）" % label)

    info = player.info() or {}
    player_name = info.get("UserName") or "舞立方玩家"
    role_id = str(info.get("UserID") or player.uid or "unknown")
    names = player.library_names() if hasattr(player, "library_names") else {}

    seasons = {}
    for s in (player.quanmin_seasons() or []):
        try:
            seasons[int(s.get("MatchDefineID") or 0)] = s
        except (TypeError, ValueError):
            continue

    # 分赛季：天梯按 MatchName 里的编号匹配（「天梯赛S5赛季」→ 5）
    want_no = _season_no(season) if season else ""
    if want_no:
        keep = {mid for mid, s in seasons.items()
                if _season_no(s.get("MatchName")) == want_no}
        records = [r for r in records if int(r.get("MatchDefineID") or 0) in keep]
        if not records:
            have = "、".join(sorted(
                ("S" + _season_no(s.get("MatchName")))
                for s in seasons.values() if _season_no(s.get("MatchName"))))
            raise RuntimeError("没有 S%s 赛季的对战记录（已有：%s）"
                               % (want_no, have or "无"))
    records.sort(key=lambda r: str(r.get("BeginTime") or ""))

    defines = {}
    if kind == "quanmin" and hasattr(player, "match_defines"):
        for d in (player.match_defines() or []):
            try:
                defines[int(d.get("MatchDefineID") or 0)] = d
            except (TypeError, ValueError):
                continue
    spans = {}
    if kind == "quanmin":
        for r in records:
            key = r.get("MatchDefineID")
            day = str(r.get("BeginTime") or "")[:10]
            if not day:
                continue
            lo, hi = spans.get(key, (day, day))
            spans[key] = (min(lo, day), max(hi, day))

    is_ladder = kind == "ladder"
    is_ranked = kind in ("ladder", "quanmin")
    if kind == "quanmin":
        headers = QUANMIN_HEADERS
    elif is_ladder:
        headers = ([("赛季内累计" if h == "结算后总分" else h) for h in LADDER_HEADERS]
                   if target else LADDER_HEADERS)
    else:
        headers = TEAM_HEADERS
    season_points = {} if target else {
        k: v.get("LevelPoint") for k, v in seasons.items()}
    after = _points_by_season(records, season_points)
    # 战队赛对手昵称：接口不带，逐个查（并发），没有批量接口
    rival_names = {}
    if not is_ranked and hasattr(player, "user_names"):
        try:
            rival_names = player.user_names(
                [r.get("BeChallengerID") for r in records]) or {}
        except Exception:  # noqa: BLE001
            rival_names = {}

    if Workbook is None:
        raise RuntimeError(NO_OPENPYXL)
    wb = Workbook()
    ws = wb.active
    ws.title = label
    ws.append(headers)

    # 写表按时间倒序（最新在上），与 app 里「天梯赛对战」列表一致；
    # after 的倒推仍用正序 records 算，别跟着反。
    for i, r in enumerate(reversed(records), 2):
        sid = str(r.get("SongID") or "")
        base = [
            "=SUBTOTAL(103,$B$2:B%d)" % i,
            safe_cell(r.get("BeginTime") or ""),
            safe_cell(r.get("EndTime") or ""),
            safe_cell(names.get(sid) or "(已下架)"),
            sid,
        ]
        if is_ranked:
            meta = (seasons.get(r.get("MatchDefineID"))
                    or defines.get(r.get("MatchDefineID")) or {})
            rank = r.get("Rank")
            if kind == "quanmin":
                sp = spans.get(r.get("MatchDefineID"))
                season_text = (meta.get("DateRange")
                               or ("%s~%s" % sp if sp else "id=%s" % r.get("MatchDefineID")))
                base += [
                    safe_cell(season_text),
                    rank,
                    int(r.get("StarPointAdded") or 0),
                    after.get(r.get("MatchID")),
                    int(r.get("GoldAdded") or 0),
                    int(r.get("StarCoinAdded") or 0),
                ]
            else:
                season_text = meta.get("MatchName") or "S%s" % r.get("MatchDefineID")
                result_text = "胜" if rank == 1 else ("负" if rank == 2 else "")
                base += [
                    safe_cell(season_text),
                    result_text,
                    int(r.get("StarPointAdded") or 0),
                    after.get(r.get("MatchID")),
                    int(r.get("GoldAdded") or 0),
                    int(r.get("StarCoinAdded") or 0),
                ]
        else:
            rid = str(r.get("BeChallengerID") or "")
            base += [
                int(r.get("Score") or 0),
                safe_cell(rival_names.get(rid) or ""),
                rid,
                int(r.get("GoldAdded") or 0),
                int(r.get("StarCoinAdded") or 0),
            ]
        ws.append(base)

    for cell in ws[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = CENTER

    numeric = {"序号", "定数", "ACC", "分数", "金币", "星券",
               "天梯分变化", "分数变化", "结算后总分", "赛季内累计",
               "名次", "MusicID", "对手ID"}
    for col_idx, header in enumerate(headers, 1):
        letter = get_column_letter(col_idx)
        align = RIGHT if header in numeric else LEFT
        for cell in ws[letter][1:]:
            cell.alignment = align

    if is_ranked:
        delta_header = "分数变化" if kind == "quanmin" else "天梯分变化"
        delta_col = get_column_letter(headers.index(delta_header) + 1)
        for cell in ws[delta_col][1:]:
            cell.number_format = "+0;-0;0"
            if isinstance(cell.value, int) and cell.value:
                cell.font = Font(color="C00000" if cell.value < 0 else "007A33", bold=True)

    auto_widths(ws, headers, floors={"序号": max(6, len(str(len(records))) + 4)})
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    ws.row_dimensions[1].height = 22

    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = "_S%s" % want_no if want_no else ""
    path = os.path.join(
        out_dir, "%s%s%s_%s.xlsx" % (safe_filename(role_id), label, suffix, stamp)
    )
    wb.save(path)
    return path, len(records), player_name, role_id
