# -*- coding: utf-8 -*-
"""纯 Python 的 baseline JPEG 解码，够用来解游戏账号头像。

为什么自己写：绘图的 raster 模块不想拉 Pillow，但头像（`HeadimgURL`）指向的是
微信头像 CDN（qlogo.cn），一律 JPEG。少这一块就等于所有玩家都变成首字母圆圈。

范围：baseline / extended sequential（SOF0/SOF1）、Huffman、任意采样因子
（4:4:4 / 4:2:2 / 4:2:0 / 4:1:1）、灰度与 YCbCr。progressive（SOF2）不支持，
遇到返回 None 由调用方退回首字母头像——头像都是缩略图，实际不会走到。

输出 RGBA bytearray，和 core/raster.png_decode 的形状一致。
"""
import struct

__all__ = ["jpeg_decode", "is_jpeg"]

_SOF0, _SOF1 = 0xC0, 0xC1
_SOF2 = 0xC2
_SOS, _DQT, _DHT, _DRI = 0xDA, 0xDB, 0xC4, 0xDD

# 反量化 + IDCT 用到的余弦表，_C[u][x]
_C = [[0.0] * 8 for _ in range(8)]


def _init_tables():
    import math
    for u in range(8):
        cu = 0.35355339059327373 if u == 0 else 0.5
        for x in range(8):
            _C[u][x] = cu * math.cos((2 * x + 1) * u * math.pi / 16.0)


_init_tables()


def is_jpeg(data):
    return len(data) > 3 and data[:2] == b"\xff\xd8"


def jpeg_size(data):
    """只读 SOF 拿尺寸，不解码。用来决定值不值得走快速解码。"""
    pos = 2
    n = len(data)
    while pos < n - 1:
        if data[pos] != 0xFF:
            pos += 1
            continue
        m = data[pos + 1]
        pos += 2
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            continue
        if m == 0xD9:
            break
        if pos + 2 > n:
            break
        ln = struct.unpack(">H", data[pos:pos + 2])[0]
        if m in (_SOF0, _SOF1, _SOF2):
            seg = data[pos + 2:pos + ln]
            if len(seg) >= 5:
                h, w = struct.unpack(">HH", seg[1:5])
                return w, h
        pos += ln
    return None


class _BitReader:
    """熵编码段读位。

    JPEG 允许在压缩数据里插「重启标记」（RST0-RST7，配合 DRI 段），目的是让
    解码器能从中途恢复。标记出现的位置由 MCU 间隔决定，**必须由解码循环在
    MCU 边界处主动对齐并跳过**——读位器自己吞掉它就会导致后续位流整体错位，
    表现为「上半张正常、下半张纯灰」。

    这里跟踪每个读入字节的源位置（marks），align() 时把预读但没用到的字节
    精确回退，再让调用方去跳过标记。
    """

    __slots__ = ("d", "p", "acc", "n", "marks", "eof")

    def __init__(self, data, pos):
        self.d = data
        self.p = pos
        self.acc = 0
        self.n = 0
        self.marks = []
        self.eof = False

    def _fill(self):
        d = self.d
        if self.p >= len(d):
            self.eof = True
            self.acc = (self.acc << 8) | 0xFF
            self.n += 8
            return
        start = self.p
        b = d[self.p]
        self.p += 1
        if b == 0xFF:
            nxt = d[self.p] if self.p < len(d) else 0
            if nxt == 0x00:
                self.p += 1              # 字节填充，0xFF 是有效数据
            else:
                # 撞上标记（RST 或 EOI）。数据到头了，把位置退回到 FF 之前，
                # 交给 align() + 调用方处理，绝不能在这里吞掉它。
                self.p = start
                self.eof = True
                self.acc = (self.acc << 8) | 0xFF
                self.n += 8
                return
        self.acc = ((self.acc << 8) | b) & 0xFFFFFFFF
        self.n += 8
        self.marks.append(start)

    def bits(self, n):
        while self.n < n:
            if self.eof:
                return 0
            self._fill()
        self.n -= n
        v = (self.acc >> self.n) & ((1 << n) - 1)
        return v

    def huff(self, table):
        fast = table[1] if isinstance(table, tuple) else None
        table = table[0] if isinstance(table, tuple) else table
        if fast is not None:
            while self.n < 8 and not self.eof:
                self._fill()
            if self.n < 8:
                return 0
            hit = fast.get((self.acc >> (self.n - 8)) & 0xFF)
            if hit is not None:
                self.n -= hit[1]
                return hit[0]
        code = 0
        for ln in range(1, 17):
            code = (code << 1) | self.bits(1)
            hit = table.get((ln, code))
            if hit is not None:
                return hit
        return 0

    def align(self):
        """丢到字节边界，并把预读但没用到的整字节退回源位置。"""
        self.n -= self.n % 8
        back = self.n // 8
        for _ in range(back):
            if self.marks:
                self.p = self.marks.pop()
            else:
                break
        self.acc = 0
        self.n = 0
        self.eof = False


def _parse_dqt(seg, qt):
    p = 0
    while p < len(seg):
        pq, tq = seg[p] >> 4, seg[p] & 15
        p += 1
        if pq:
            vals = list(struct.unpack(">64H", seg[p:p + 128]))
            p += 128
        else:
            vals = list(seg[p:p + 64])
            p += 64
        qt[tq] = vals


def _parse_dht(seg, ht):
    p = 0
    while p < len(seg):
        tc, th = seg[p] >> 4, seg[p] & 15
        p += 1
        counts = list(seg[p:p + 16])
        p += 16
        total = sum(counts)
        symbols = list(seg[p:p + total])
        p += total
        table = {}
        code = 0
        k = 0
        for ln in range(1, 17):
            for _ in range(counts[ln - 1]):
                table[(ln, code)] = symbols[k]
                k += 1
                code += 1
            code <<= 1
        # 8 位查表：绝大多数码长 ≤8，一次查表代替逐位比较
        fast = {}
        for (ln, cd), sym in table.items():
            if ln <= 8:
                shift = 8 - ln
                base = cd << shift
                for k2 in range(1 << shift):
                    fast[base | k2] = (sym, ln)
        ht[(tc, th)] = (table, fast)


def _zigzag():
    # _ZIG[k] = 第 k 个 zigzag 位置对应的自然顺序索引
    return [
        0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5,
        12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6, 7, 14, 21, 28,
        35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51,
        58, 59, 52, 45, 38, 31, 39, 46, 53, 60, 61, 54, 47, 55, 62, 63,
    ]


_ZIG = _zigzag()


def _idct_2d(blk):
    """8x8 反余弦变换。blk 是自然顺序的 64 个系数，返回 64 个像素（float）。"""
    out = [0.0] * 64
    C = _C
    for y in range(8):
        base = y * 8
        row = blk[base:base + 8]
        if not (row[1] or row[2] or row[3] or row[4] or row[5] or row[6] or row[7]):
            # 单步变换的 DC 系数是 C(0)/2 = 1/(2√2)；两次相乘才是总的 1/8
            dc = row[0] * 0.35355339059327373
            for x in range(8):
                out[base + x] = dc
            continue
        for x in range(8):
            s = 0.0
            cx = C[0][x]
            s += C[0][x] * row[0]
            for u in range(1, 8):
                if row[u]:
                    s += C[u][x] * row[u]
            out[base + x] = s
    tmp = [0.0] * 64
    for x in range(8):
        col = [out[y * 8 + x] for y in range(8)]
        if not (col[1] or col[2] or col[3] or col[4] or col[5] or col[6] or col[7]):
            dc = col[0] * 0.35355339059327373
            for y in range(8):
                tmp[y * 8 + x] = dc
            continue
        for y in range(8):
            s = 0.0
            for v in range(1, 8):
                if col[v]:
                    s += C[v][y] * col[v]
            s += C[0][y] * col[0]
            tmp[y * 8 + x] = s
    return tmp


def jpeg_decode(data, dc_only=False):
    """JPEG 字节 → (w, h, rgba)。不支持 progressive，遇到返回 None。

    dc_only=True 时跳过 AC 系数和 IDCT，每块只填平均值：省掉绝大部分浮点运算，
    代价是块内变纯色。只适合「反正要缩得很小」的头像。
    """
    if not is_jpeg(data):
        return None
    pos = 2
    qt = {}
    ht = {}
    frame = None
    restart = 0
    while pos < len(data) - 1:
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        pos += 2
        if marker == 0xD8 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xD9:
            break
        if pos + 2 > len(data):
            break
        ln = struct.unpack(">H", data[pos:pos + 2])[0]
        seg = data[pos + 2:pos + ln]
        pos += ln
        if marker == _DQT:
            _parse_dqt(seg, qt)
        elif marker == _DHT:
            _parse_dht(seg, ht)
        elif marker == _DRI:
            restart = struct.unpack(">H", seg[:2])[0] if len(seg) >= 2 else 0
        elif marker in (_SOF0, _SOF1):
            frame = _parse_sof(seg)
        elif marker == _SOF2:
            return None  # progressive 不支持
        elif marker == _SOS:
            if frame is None:
                return None
            return _decode_scan(data, pos, frame, qt, ht, restart, seg, dc_only)
    return None


def _parse_sof(seg):
    h, w = struct.unpack(">HH", seg[1:5])
    nc = seg[5]
    comps = []
    p = 6
    for _ in range(nc):
        cid = seg[p]
        hv = seg[p + 1]
        tq = seg[p + 2]
        comps.append({"id": cid, "h": hv >> 4, "v": hv & 15, "tq": tq})
        p += 3
    hmax = max(c["h"] for c in comps) or 1
    vmax = max(c["v"] for c in comps) or 1
    for c in comps:
        # 该分量的块列数/行数。极窄图（宽或高只有 1 像素）会让 ceil 算成 0，
        # 后面索引就崩；至少留 1 块。
        c["bw"] = max(1, -(-(w * c["h"] // hmax) // 8))
        c["bh"] = max(1, -(-(h * c["v"] // vmax) // 8))
        c["pw"] = c["bw"] * 8                      # 补齐后像素尺寸
        c["ph"] = c["bh"] * 8
        c["plane"] = [0] * (c["pw"] * c["ph"])
    return {"w": w, "h": h, "comps": comps, "hmax": hmax, "vmax": vmax}


def _decode_scan(data, pos, frame, qt, ht, restart, sos, dc_only=False):
    ns = sos[0]
    scomps = []
    p = 1
    for _ in range(ns):
        cs = sos[p]
        td = sos[p + 1] >> 4
        ta = sos[p + 1] & 15
        scomps.append((cs, td, ta))
        p += 2
    comps = frame["comps"]
    by_id = {c["id"]: c for c in comps}
    order = [by_id[cs] for cs, _, _ in scomps]
    tabs = {}
    for cs, td, ta in scomps:
        tabs[cs] = (ht.get((0, td)), ht.get((1, ta)))

    br = _BitReader(data, pos)
    w, h = frame["w"], frame["h"]
    hmax, vmax = frame["hmax"], frame["vmax"]
    mcu_w = 8 * (order[0]["h"] if len(order) > 1 else 1)
    mcu_h = 8 * (order[0]["v"] if len(order) > 1 else 1)
    if len(order) > 1:
        mcu_w = 8 * hmax
        mcu_h = 8 * vmax
    mcux = -(-w // mcu_w)
    mcuy = -(-h // mcu_h)

    preds = {c["id"]: 0 for c in comps}
    rst = restart * 1 if restart else 0
    n = 0
    for my in range(mcuy):
        for mx in range(mcux):
            if rst and n and n % rst == 0:
                br.align()
                # align() 已把预读的整字节退回，这里 p 应当正对着 RST 标记。
                # 万一是别的标记（损坏数据），顺着往前找到下一个 RST。
                while br.p < len(data) - 1:
                    if data[br.p] == 0xFF and 0xD0 <= data[br.p + 1] <= 0xD7:
                        br.p += 2
                        break
                    br.p += 1
                br.marks.clear()
                for k in preds:
                    preds[k] = 0
            n += 1
            for c in order:
                dct, act = tabs[c["id"]]
                if dct is None or act is None:
                    continue
                q = qt.get(c["tq"])
                cw = c["h"] if len(order) > 1 else 1
                ch = c["v"] if len(order) > 1 else 1
                for by in range(ch):
                    for bx in range(cw):
                        blk = _decode_block(br, dct, act, q, preds, c["id"], dc_only)
                        # 图像尺寸不是 MCU 整数倍时，最后一个 MCU 里的补齐块要丢掉
                        gx = mx * cw + bx
                        gy = my * ch + by
                        if gx < c["bw"] and gy < c["bh"]:
                            _place(c, gx, gy, blk, dc_only)
    return _to_rgba(frame)


def _decode_block(br, dct, act, q, preds, cid, dc_only=False):
    blk = [0] * 64
    t = br.huff(dct)
    diff = _receive(br, t)
    preds[cid] += diff
    q0 = q[0] if q else 1
    blk[0] = preds[cid] * q0
    k = 1
    while k < 64:
        rs = br.huff(act)
        r = rs >> 4
        s = rs & 15
        if s == 0:
            if r == 15:
                k += 16
                continue
            break
        k += r
        if k > 63:
            break
        v = _receive(br, s)
        if not dc_only:
            blk[_ZIG[k]] = v * (q[k] if q else 1)
        k += 1
    return blk


def _receive(br, s):
    if s == 0:
        return 0
    v = br.bits(s)
    if v < (1 << (s - 1)):
        v -= (1 << s) - 1
    return v


def _place(comp, bx, by, blk, dc_only=False):
    pw = comp["pw"]
    plane = comp["plane"]
    ox = bx * 8
    oy = by * 8
    if dc_only:
        v = int(blk[0] * 0.125 + 128.5)
        if v < 0:
            v = 0
        elif v > 255:
            v = 255
        row = [v] * 8
        for y in range(8):
            base = (oy + y) * pw + ox
            plane[base:base + 8] = row
        return
    px = _idct_2d(blk)
    for y in range(8):
        base = (oy + y) * pw + ox
        for x in range(8):
            v = int(px[y * 8 + x] + 128.5)
            if v < 0:
                v = 0
            elif v > 255:
                v = 255
            plane[base + x] = v


def _to_rgba(frame):
    w, h = frame["w"], frame["h"]
    comps = frame["comps"]
    hmax, vmax = frame["hmax"], frame["vmax"]
    out = bytearray(w * h * 4)
    if len(comps) == 1:
        c = comps[0]
        pw = c["pw"]
        plane = c["plane"]
        for y in range(h):
            sy = y * c["v"] // vmax
            row = sy * pw
            o = y * w * 4
            for x in range(w):
                v = plane[row + x * c["h"] // hmax]
                d = o + x * 4
                out[d] = out[d + 1] = out[d + 2] = v
                out[d + 3] = 255
        return w, h, out
    yc, cb, cr = comps[0], comps[1], comps[2]
    yp = yc["plane"]
    yw = yc["pw"]
    fx = yc["h"] // (cb["h"] or 1)
    fy = yc["v"] // (cb["v"] or 1)
    cbp, cbw = _chroma_up(cb["plane"], cb["pw"], cb["ph"], fx, fy)
    crp, _ = _chroma_up(cr["plane"], cr["pw"], cr["ph"], fx, fy)
    for y in range(h):
        yrow = (y * yc["v"] // vmax) * yw
        crow = y * cbw
        o = y * w * 4
        for x in range(w):
            yv = yp[yrow + x * yc["h"] // hmax]
            cx = x if cbw >= x + 1 else cbw - 1
            cbv = cbp[crow + cx] - 128
            crv = crp[crow + cx] - 128
            r = yv + 1.402 * crv
            g = yv - 0.344136 * cbv - 0.714136 * crv
            b = yv + 1.772 * cbv
            d = o + x * 4
            out[d] = 0 if r < 0 else (255 if r > 255 else int(r))
            out[d + 1] = 0 if g < 0 else (255 if g > 255 else int(g))
            out[d + 2] = 0 if b < 0 else (255 if b > 255 else int(b))
            out[d + 3] = 255
    return w, h, out


def _up2_h(plane, w, h):
    """水平 2 倍上采样，libjpeg 的三角滤波：端点 3/4 本位 + 1/4 邻位。"""
    outw = w * 2
    out = [0] * (outw * h)
    for y in range(h):
        r = y * w
        o = y * outw
        prev = plane[r]
        for x in range(w):
            v = plane[r + x]
            nxt = plane[r + x + 1] if x + 1 < w else v
            out[o + 2 * x] = (3 * v + prev + 2) >> 2
            out[o + 2 * x + 1] = (3 * v + nxt + 2) >> 2
            prev = v
    return out, outw


def _up2_v(plane, w, h):
    outh = h * 2
    out = [0] * (w * outh)
    for x in range(w):
        prev = plane[x]
        for y in range(h):
            v = plane[y * w + x]
            nxt = plane[(y + 1) * w + x] if y + 1 < h else v
            out[(2 * y) * w + x] = (3 * v + prev + 2) >> 2
            out[(2 * y + 1) * w + x] = (3 * v + nxt + 2) >> 2
            prev = v
    return out, outh


def _chroma_up(plane, w, h, fx, fy):
    """色度上采样到亮度分辨率。fx/fy 为 2 时用三角滤波，其余用最近邻。"""
    if fx == 2:
        plane, w = _up2_h(plane, w, h)
    elif fx > 1:
        nw = w * fx
        out = [0] * (nw * h)
        for y in range(h):
            for x in range(nw):
                out[y * nw + x] = plane[y * w + x // fx]
        plane, w = out, nw
    if fy == 2:
        plane, h = _up2_v(plane, w, h)
    elif fy > 1:
        nh = h * fy
        out = [0] * (w * nh)
        for y in range(nh):
            src = (y // fy) * w
            out[y * w:(y + 1) * w] = plane[src:src + w]
        plane, h = out, nh
    return plane, w
