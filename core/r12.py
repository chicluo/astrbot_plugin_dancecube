# -*- coding: utf-8 -*-
"""R12 滚动池：持久化、初始化、按规则轮动。

规则（2026-12-03 连续滚 537 局验证，n=12、分母 15+12=27）：
  新局 r > 池最低        → 顶掉池内战力最低
  新局 r < 池最低：
      acc ≥ 98（SSS）    → 池不动（评级保护）
      acc < 98           → 顶掉 play_time 最早的那局（FIFO）
  自制谱、acc<70、定数 0 或 20 的局不进池

总战力 = int( (B15_sum + R12_sum) / 27 )
其中 B15_sum 也剔除定数 20（定数 20 只是照常显示在 B15/30/50 列表里，不计战力）。
"""
import json
import os
import time

POOL_N = 12
B15_N = 15
SSS_ACC = 98.0
MIN_ACC = 70.0
# 定数 20 不计战力（官方口径）：图上 B15/30/50 照常显示，但算总战力时剔除。
# 定数 0 是同一条线——compute_rating_exact 本来就返回 0，这里显式挡掉更清楚。
EXCLUDED_LEVELS = (0, 20)


def valid_item(s):
    """一条成绩能不能进战力计算：官谱、ACC≥70、定数不是 0/20、这局打完了。

    「打完了」这一条只有最近游玩（GetLastPlay）能判断——它带判定明细，
    全量成绩（GetMyRankNew）不带，所以全量数据永远是 ``incomplete`` 缺失，
    这里按 False 处理，不影响原有口径。

    为什么要排除中途退出：退出时 ACC 只按已打部分算，打到 80% 退出也能
    有 80%+ 的 ACC，会以「看起来还不错」的姿态混进滚池。实测退出局的
    Combo% 与 ACC 几乎相等（52.4% / 52.36%），而正常打完的局反差很大
    （Combo 33% 但 ACC 98.69%）。
    """
    if int(s.get("ownerType") or 0) != 1:
        return False
    if (s.get("acc") or 0) < MIN_ACC:
        return False
    lv = int(s.get("level") or 0)
    if lv < 1 or lv in EXCLUDED_LEVELS:
        return False
    if s.get("incomplete"):
        return False
    return True


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def rating_exact(level, acc):
    """单曲战力（浮点）。acc 用 0-100 的百分数。"""
    if not level or level < 1 or level > 20:
        return 0.0
    k = max(0.0, 19.0 - level) / 19.0
    b = [(level + 2) * 100, (level + 1) * 100, level * 100, (level - 1) * 100,
         (level - 2 + k) * 100, (level - 3 + 2 * k) * 100,
         (level - 4 + 3 * k) * 100, (level - 5 + 4 * k) * 100]
    if acc >= 100:  base, off = b[0], 0
    elif acc >= 98: base, off = b[1], (acc - 98) / 2 * 100
    elif acc >= 95: base, off = b[2], (acc - 95) / 3 * 100
    elif acc >= 90: base, off = b[3], (acc - 90) / 5 * 100
    elif acc >= 85: base, off = b[4], (acc - 85) / 5 * (b[3] - b[4])
    elif acc >= 80: base, off = b[5], (acc - 80) / 5 * (b[4] - b[5])
    elif acc >= 75: base, off = b[6], (acc - 75) / 5 * (b[5] - b[6])
    elif acc >= 70: base, off = b[7], (acc - 70) / 5 * (b[6] - b[7])
    else: base, off = 0, 0
    return base + off


class R12Store:
    """每个账号一份池，存在 plugin_data/<插件>/r12/<uid>.json。"""

    def __init__(self, base_dir):
        self.dir = os.path.join(base_dir, "r12")
        os.makedirs(self.dir, exist_ok=True)

    def path(self, uid):
        return os.path.join(self.dir, "%s.json" % uid)

    def load(self, uid):
        try:
            with open(self.path(uid), encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("pool"), list):
                return d
        except (OSError, ValueError):
            pass
        return None

    def save(self, uid, data):
        path = self.path(uid)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)

    def history_path(self, uid):
        return os.path.join(self.dir, "history_%s.jsonl" % uid)

    def load_history(self, uid):
        """读离线收集的历史逐局样本（如果有）。"""
        out = []
        try:
            with open(self.history_path(uid), encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        x = json.loads(line)
                    except ValueError:
                        continue
                    if x.get("t") and (x.get("rating") or 0) > 0:
                        out.append(x)
        except OSError:
            return []
        out.sort(key=lambda x: x["t"])
        return out

    def build_from_history(self, uid, b15, history):
        """从空池开始，把历史逐局样本全部滚一遍，得到当前稳态池。"""
        data = {
            "uid": str(uid),
            "created": _now(),
            "updated": _now(),
            "source": "history_roll",
            "b15_sum": round(b15_sum_of(b15), 4),
            "pool": [],
            "last_play": "",
            "events": [],
            "gap": False,
        }
        games = [{
            "name": x.get("name"), "level": x.get("level"),
            "acc": x.get("acc"), "score": x.get("score"),
            "rating_exact": x.get("rating"), "time": x.get("t"),
            # 历史样本只收录官谱，但 roll 里的 valid_item 会检查 ownerType，
            # 漏了这一项整池都会被过滤成空
            "ownerType": 1,
        } for x in history]
        data, _ = self.roll(data, games)
        if games:
            data["last_play"] = games[-1]["time"] or ""
        data["history_len"] = len(games)
        return data

    # ---------------------------------------------------------- 构建
    def build_by_time(self, uid, b15, all_scores, recent):
        """按游玩时间重建池：全量成绩滚到 r30 最早一局，再把 r30 滚进去。

        这个顺序很重要。r30 是「最近打过的 30 局」，它们和更早的成绩之间
        可能隔着几百局的空档；如果直接从全量成绩一路滚到底，池里会混进
        那段时间里的成绩，等于用「当时的我」去填「现在的池」。
        先滚到 r30 的起点、再滚 r30，得到的才是「打完这 30 局之后」的池。
        """
        data = {
            "uid": str(uid),
            "created": _now(),
            "updated": _now(),
            "source": "time_roll",
            "b15_sum": round(b15_sum_of(b15), 4),
            "pool": [],
            "last_play": "",
            "events": [],
            "gap": False,
        }
        # 两批都先按时间升序：roll 假定输入是时序的
        hist = sorted(
            (g for g in (all_scores or []) if valid_item(g)),
            key=lambda x: x.get("time") or "")
        tail = sorted(
            (g for g in (recent or []) if valid_item(g)),
            key=lambda x: x.get("time") or "")

        # r30 最早那一局之前的历史，才配进「初始池」
        cut = tail[0].get("time") if tail else ""
        head = [g for g in hist if (g.get("time") or "") < cut] if cut else hist

        data, _ = self.roll(data, head)
        data, _ = self.roll(data, tail)
        if tail:
            data["last_play"] = tail[-1].get("time") or ""
        elif head:
            data["last_play"] = head[-1].get("time") or ""
        data["history_len"] = len(head) + len(tail)
        return data

    # ---------------------------------------------------------- 轮动
    def roll(self, data, new_games):
        """把 new_games（按 play_time 升序）逐条喂进池，返回 (data, events)。"""
        pool = list(data.get("pool") or [])
        events = []
        for g in new_games:
            if not valid_item(g):
                continue
            acc = float(g.get("acc") or 0)
            r = float(g.get("rating_exact") or g.get("rating") or 0)
            if r <= 0:
                continue
            if not pool:                       # 池空：直接放进去
                pool.append(self._item(g, r))
                continue
            if len(pool) < POOL_N:             # 没满：先填满再谈轮动
                pool.append(self._item(g, r))
                events.append(("fill", g, None))
                continue
            lo = min(pool, key=lambda p: p["rating"])
            if r > lo["rating"]:
                pool.remove(lo)
                pool.append(self._item(g, r))
                events.append(("replace_low", g, lo))
            elif acc >= SSS_ACC:
                events.append(("sss_keep", g, None))
            else:
                old = min(pool, key=lambda p: p.get("play_time") or "")
                pool.remove(old)
                pool.append(self._item(g, r))
                events.append(("replace_old", g, old))
        data["pool"] = pool
        data["updated"] = _now()
        data["events"] = [self._evt(e) for e in events][-20:]
        return data, events

    @staticmethod
    def _item(g, r):
        return {
            "name": g.get("name"), "level": g.get("level"),
            "acc": g.get("acc"), "score": g.get("score"),
            "rating": round(r, 4), "play_time": g.get("time"),
        }

    @staticmethod
    def _evt(e):
        kind, g, old = e
        return {
            "kind": kind, "name": g.get("name"), "level": g.get("level"),
            "acc": g.get("acc"), "rating": round(g.get("rating_exact") or g.get("rating") or 0, 4),
            "time": g.get("time"),
            "old_name": old.get("name") if old else None,
            "old_rating": old.get("rating") if old else None,
        }


def b15_for_rating(player, n=15):
    """取「算总战力用」的 B15：先剔除定数 0/20，再取前 n。

    不能先取 best(15) 再在求和时剔除——那样只删不补，B15 里含定数 20 的号
    有 3 首定数 20 的号会少算 3 首（实测预测从 2099 掉到 1867）。
    图上显示的 B15 仍然用 player.best(15)，含定数 20。
    """
    raw = player.best(max(n * 3, n + 10))
    picked = [x for x in raw if int(x.get("level") or 0) not in EXCLUDED_LEVELS]
    return picked[:n]


def b15_sum_of(b15):
    """B15 合计（算总战力用）。

    B15 列表本身可能含定数 20（图上照常显示），求和时剔除——定数 20 不计战力。
    定数 20 的战力被 compute_rating_exact 算成 2200 级，混进来会把预测抬高 150+。
    """
    return sum(
        (x.get("rating_exact") or x.get("rating") or 0)
        for x in (b15 or [])
        if int(x.get("level") or 0) not in EXCLUDED_LEVELS
    )


def predict_lv(b15_sum, pool_sum, n=None):
    n = n or POOL_N
    return (b15_sum + pool_sum) / (B15_N + n)