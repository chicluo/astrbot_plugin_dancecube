# -*- coding: utf-8 -*-
"""零依赖位图与绘图内核，提供 PIL 的一个兼容子集。

为什么要它：Pillow 是 C 扩展依赖，市场扫描器会因为 Pillow 的 CVE 报插件风险
（见 HANDOVER 17.8）。那类告警大多与本插件无关，但既然只需要「画个 PNG」这点
能力，就没必要背一个 C 扩展——用 `zlib` + 手写 TrueType 解析就够了。

覆盖范围（只做插件真正用到的）：
  Image.new / open / convert / crop / resize / paste / putalpha /
  alpha_composite / filter / save
  ImageDraw.Draw: text / textlength / rectangle / rounded_rectangle /
  ellipse / line / polygon / arc / pieslice
  ImageFont.truetype / load_default
  ImageFilter.GaussianBlur
  Image.LANCZOS / BILINEAR / NEAREST

不支持、也不要用的：JPEG 解码、通道分离、色彩管理、任何动画格式。
头像下载回来若是 JPEG，`Image.open` 会返回 None，由调用方退回首字母圆形。
"""
import re
import struct
import zlib

__all__ = ["Image", "ImageDraw", "ImageFont", "ImageFilter", "is_supported"]

# alpha 通道里的连续段：全不透明 或 半透明（0 直接跳过）。
# alpha_composite 用它把整段不透明像素一次性切片复制，只有半透明段才逐像素混合。
_ALPHA_RUNS = re.compile(rb"\xff+|[^\x00\xff]+")


# ==================================================================== PNG
_SIG = b"\x89PNG\r\n\x1a\n"


def _chunk(typ, data):
    return (struct.pack(">I", len(data)) + typ + data
            + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))


def png_encode(w, h, rgba):
    """RGBA 字节 → PNG。每行前加 filter type 0，交给 zlib 压缩。"""
    stride = w * 4
    rows = bytearray()
    for y in range(h):
        rows.append(0)
        rows += rgba[y * stride:(y + 1) * stride]
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return (_SIG + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(bytes(rows), 6))
            + _chunk(b"IEND", b""))


def _paeth(a, b, c):
    p = a + b - c
    pa = p - a if p >= a else a - p
    pb = p - b if p >= b else b - p
    pc = p - c if p >= c else c - p
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def png_decode(data):
    """PNG → (w, h, rgba bytearray)。只支持 8 位、非隔行、RGBA/RGB/灰度/调色板。"""
    if data[:8] != _SIG:
        return None
    pos = 8
    w = h = depth = ctype = None
    idat = bytearray()
    palette = None
    trns = None
    n = len(data)
    while pos + 8 <= n:
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body[:13])
            if depth != 8 or interlace:
                return None
        elif typ == b"PLTE":
            palette = body
        elif typ == b"tRNS":
            trns = body
        elif typ == b"IDAT":
            idat += body
        elif typ == b"IEND":
            break
    if not w or ctype is None:
        return None
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if not channels:
        return None
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return None
    bpp = channels
    stride = w * bpp
    prev = bytearray(stride)
    out = bytearray(w * h * 4)
    p = 0
    for y in range(h):
        if p >= len(raw):
            break
        ft = raw[p]
        p += 1
        line = bytearray(raw[p:p + stride])
        p += stride
        if len(line) < stride:
            line += bytearray(stride - len(line))
        if ft == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ft == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ft == 3:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ft == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                c = prev[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + _paeth(a, prev[i], c)) & 0xFF
        prev = line
        o = y * w * 4
        if ctype == 6:
            out[o:o + w * 4] = line
        elif ctype == 2:
            for x in range(w):
                s = x * 3
                d = o + x * 4
                out[d] = line[s]
                out[d + 1] = line[s + 1]
                out[d + 2] = line[s + 2]
                out[d + 3] = 255
        elif ctype == 0:
            for x in range(w):
                v = line[x]
                d = o + x * 4
                out[d] = out[d + 1] = out[d + 2] = v
                out[d + 3] = 255
        elif ctype == 4:
            for x in range(w):
                v = line[x * 2]
                d = o + x * 4
                out[d] = out[d + 1] = out[d + 2] = v
                out[d + 3] = line[x * 2 + 1]
        else:  # 调色板
            if not palette:
                return None
            for x in range(w):
                idx = line[x]
                s = idx * 3
                d = o + x * 4
                if s + 2 < len(palette):
                    out[d] = palette[s]
                    out[d + 1] = palette[s + 1]
                    out[d + 2] = palette[s + 2]
                out[d + 3] = trns[idx] if (trns and idx < len(trns)) else 255
    return w, h, out


def is_supported(data):
    """这段字节是不是我们能解开的图片（现在只有 PNG）。"""
    return data[:8] == _SIG


# ================================================================ TrueType
class _Font:
    """TrueType/OpenType(TrueType 轮廓) 解析。只读需要的表。"""

    def __init__(self, path, index=0):
        with open(path, "rb") as fh:
            self.d = fh.read()
        d = self.d
        if d[:4] == b"ttcf":
            n = struct.unpack(">I", d[8:12])[0]
            offs = struct.unpack(">%dI" % n, d[12:12 + 4 * n])
            base = offs[min(index, n - 1)]
        else:
            base = 0
        ntab = struct.unpack(">H", d[base + 4:base + 6])[0]
        self.t = {}
        for i in range(ntab):
            r = base + 12 + i * 16
            self.t[d[r:r + 4].decode("latin-1")] = struct.unpack(">II", d[r + 8:r + 16])

        head = self.t["head"][0]
        self.upem = struct.unpack(">H", d[head + 18:head + 20])[0]
        self.loc_fmt = struct.unpack(">h", d[head + 50:head + 52])[0]
        maxp = self.t["maxp"][0]
        self.n_glyphs = struct.unpack(">H", d[maxp + 4:maxp + 6])[0]
        hhea = self.t["hhea"][0]
        self.ascender = struct.unpack(">h", d[hhea + 4:hhea + 6])[0]
        self.descender = struct.unpack(">h", d[hhea + 6:hhea + 8])[0]
        self.n_hmetrics = struct.unpack(">H", d[hhea + 34:hhea + 36])[0]
        self._loca = self._parse_loca()
        self._cmap = self._parse_cmap()
        self.cache = {}

    def _parse_loca(self):
        off = self.t["loca"][0]
        n = self.n_glyphs + 1
        d = self.d
        if self.loc_fmt == 0:
            return [v * 2 for v in struct.unpack(">%dH" % n, d[off:off + 2 * n])]
        return list(struct.unpack(">%dI" % n, d[off:off + 4 * n]))

    def _parse_cmap(self):
        off = self.t["cmap"][0]
        d = self.d
        n = struct.unpack(">H", d[off + 2:off + 4])[0]
        best = None
        for i in range(n):
            r = off + 4 + i * 8
            pid, eid, sub = struct.unpack(">HHI", d[r:r + 8])
            sub += off  # 子表 offset 相对 cmap 表起点
            if (pid, eid) in ((3, 10), (0, 4), (0, 6)):
                best = sub
                break
            if (pid, eid) in ((3, 1), (0, 3)) and best is None:
                best = sub
        if best is None:
            return {}
        fmt = struct.unpack(">H", d[best:best + 2])[0]
        m = {}
        if fmt == 4:
            seg_x2 = struct.unpack(">H", d[best + 6:best + 8])[0]
            seg = seg_x2 // 2
            ends = struct.unpack(">%dH" % seg, d[best + 14:best + 14 + seg_x2])
            p = best + 16 + seg_x2
            starts = struct.unpack(">%dH" % seg, d[p:p + seg_x2])
            deltas = struct.unpack(">%dh" % seg, d[p + seg_x2:p + 2 * seg_x2])
            ro = p + 2 * seg_x2
            ranges = struct.unpack(">%dH" % seg, d[ro:ro + seg_x2])
            for k in range(seg):
                for c in range(starts[k], ends[k] + 1):
                    if ranges[k] == 0:
                        g = (c + deltas[k]) & 0xFFFF
                    else:
                        gp = ro + 2 * k + ranges[k] + 2 * (c - starts[k])
                        g = struct.unpack(">H", d[gp:gp + 2])[0]
                        if g:
                            g = (g + deltas[k]) & 0xFFFF
                    if g:
                        m[c] = g
        elif fmt == 12:
            ng = struct.unpack(">I", d[best + 12:best + 16])[0]
            for i in range(ng):
                p = best + 16 + i * 12
                s, e, gid = struct.unpack(">III", d[p:p + 12])
                for c in range(s, min(e, 0x10FFFF) + 1):
                    m[c] = gid + (c - s)
        return m

    def gid(self, ch):
        return self._cmap.get(ord(ch), 0)

    def advance(self, gid):
        off = self.t["hmtx"][0]
        i = min(gid, self.n_hmetrics - 1)
        return struct.unpack(">H", self.d[off + i * 4:off + i * 4 + 2])[0]

    def contours(self, gid, depth=0):
        """[[(x, y, on_curve), ...], ...]，坐标是 em 内部单位（y 向上）。"""
        if gid >= len(self._loca) - 1 or depth > 5:
            return []
        start, end = self._loca[gid], self._loca[gid + 1]
        if start == end:
            return []
        go = self.t["glyf"][0]
        return self._glyph(go + start, go + end, depth)

    def _glyph(self, p, end, depth):
        d = self.d
        ncont = struct.unpack(">h", d[p:p + 2])[0]
        if ncont >= 0:
            return self._simple(p, ncont)
        return self._composite(p, end, depth)

    def _simple(self, p, ncont):
        d = self.d
        if ncont == 0:
            return []
        p += 10
        endpts = struct.unpack(">%dH" % ncont, d[p:p + 2 * ncont])
        p += 2 * ncont
        npts = endpts[-1] + 1
        p += 2 + struct.unpack(">H", d[p:p + 2])[0]

        flags = []
        while len(flags) < npts:
            f = d[p]
            p += 1
            flags.append(f)
            if f & 8:
                flags.extend([f] * d[p])
                p += 1

        xs = []
        v = 0
        for f in flags:
            if f & 2:
                dv = d[p]
                p += 1
                v += dv if (f & 16) else -dv
            elif not (f & 16):
                v += struct.unpack(">h", d[p:p + 2])[0]
                p += 2
            xs.append(v)
        ys = []
        v = 0
        for f in flags:
            if f & 4:
                dv = d[p]
                p += 1
                v += dv if (f & 32) else -dv
            elif not (f & 32):
                v += struct.unpack(">h", d[p:p + 2])[0]
                p += 2
            ys.append(v)

        out = []
        s = 0
        for e in endpts:
            out.append([(xs[i], ys[i], bool(flags[i] & 1)) for i in range(s, e + 1)])
            s = e + 1
        return out

    def _composite(self, p, end, depth):
        d = self.d
        p += 10
        out = []
        while p < end:
            flags, gid = struct.unpack(">HH", d[p:p + 4])
            p += 4
            if flags & 1:
                a1, a2 = struct.unpack(">hh", d[p:p + 4])
                p += 4
            else:
                a1 = struct.unpack(">b", d[p:p + 1])[0]
                a2 = struct.unpack(">b", d[p + 1:p + 2])[0]
                p += 2
            if flags & 2:  # ARGS_ARE_XY_VALUES
                for cont in self.contours(gid, depth + 1):
                    out.append([(x + a1, y + a2, on) for (x, y, on) in cont])
            else:
                out.extend(self.contours(gid, depth + 1))
            if flags & 8:
                p += 2
            elif flags & 0x40:
                p += 4
            elif flags & 0x80:
                p += 8
            if not (flags & 0x20):
                break
        return out


# ------------------------------------------------------------ 多边形光栅化
def _flatten(contours, steps=10):
    """二次贝塞尔轮廓 → 多边形顶点列表。"""
    polys = []
    for cont in contours:
        n = len(cont)
        if n < 2:
            continue
        i0 = 0
        if not cont[0][2]:
            for i in range(n):
                if cont[i][2]:
                    i0 = i
                    break
        pts = [(cont[i0][0], cont[i0][1])]
        cur = pts[0]
        i = i0 + 1
        seen = 0
        while seen < n:
            p = cont[i % n]
            seen += 1
            i += 1
            if p[2]:
                pts.append((p[0], p[1]))
                cur = (p[0], p[1])
                continue
            nxt = cont[i % n]
            if nxt[2]:
                ctrl = (p[0], p[1])
                endp = (nxt[0], nxt[1])
                i += 1
                seen += 1
            else:
                ctrl = (p[0], p[1])
                endp = ((p[0] + nxt[0]) / 2.0, (p[1] + nxt[1]) / 2.0)
            for s in range(1, steps + 1):
                t = s / float(steps)
                mt = 1.0 - t
                pts.append((mt * mt * cur[0] + 2 * mt * t * ctrl[0] + t * t * endp[0],
                            mt * mt * cur[1] + 2 * mt * t * ctrl[1] + t * t * endp[1]))
            cur = endp
        polys.append(pts)
    return polys


def _raster(polys, w, h, ss=4):
    """多边形集合 → alpha(bytearray, w*h)。

    垂直方向 ss 个子扫描线 + 水平方向精确面积覆盖，精度相当于 ss×256 级灰度。
    纯 ss×ss 超采样只有 16 级，小字号会明显发灰——这是改成面积覆盖的原因。
    """
    acc = [0.0] * (w * h)
    edges = []
    for pts in polys:
        m = len(pts)
        for i in range(m):
            x0, y0 = pts[i]
            x1, y1 = pts[(i + 1) % m]
            if y0 != y1:
                edges.append((x0, y0, x1, y1))
    if not edges:
        return bytearray(w * h)
    edges.sort(key=lambda e: min(e[1], e[3]))
    ne = len(edges)
    ei = 0
    active = []
    ymin = max(0, int(min(min(e[1], e[3]) for e in edges)))
    ymax = min(h, int(max(max(e[1], e[3]) for e in edges)) + 1)
    inv = 1.0 / ss
    for y in range(ymin, ymax):
        while ei < ne and min(edges[ei][1], edges[ei][3]) <= y + 1:
            active.append(edges[ei])
            ei += 1
        if active:
            active = [e for e in active if max(e[1], e[3]) > y]
        if not active:
            continue
        row = y * w
        for sub in range(ss):
            yc = y + (sub + 0.5) * inv
            xs = []
            for (x0, y0, x1, y1) in active:
                if (y0 <= yc < y1) or (y1 <= yc < y0):
                    xs.append(x0 + (yc - y0) / (y1 - y0) * (x1 - x0))
            if len(xs) < 2:
                continue
            xs.sort()
            for k in range(0, len(xs) - 1, 2):
                a = xs[k]
                b = xs[k + 1]
                if b <= a:
                    continue
                ia = int(a)
                ib = int(b)
                if ia == ib:
                    if 0 <= ia < w:
                        acc[row + ia] += (b - a) * inv
                    continue
                if 0 <= ia < w:
                    acc[row + ia] += (ia + 1 - a) * inv
                lo = max(0, ia + 1)
                hi = min(w, ib)
                if hi > lo:
                    seg = acc[row + lo:row + hi]
                    acc[row + lo:row + hi] = [v + inv for v in seg]
                if 0 <= ib < w:
                    acc[row + ib] += (b - ib) * inv
    out = bytearray(w * h)
    for i, v in enumerate(acc):
        if v > 0.0:
            out[i] = 255 if v >= 1.0 else int(v * 255.0 + 0.5)
    return out


def _bbox(polys):
    xs = [p[0] for poly in polys for p in poly]
    ys = [p[1] for poly in polys for p in poly]
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


# ================================================================ 字体接口
_font_cache = {}

_GAMMA_CACHE = {}


def _gamma_lut(g):
    """alpha 映射表：把中间灰度往两头推，笔画更实。"""
    k = round(g, 3)
    v = _GAMMA_CACHE.get(k)
    if v is None:
        v = _GAMMA_CACHE[k] = bytes(
            255 if i >= 255 else min(255, int(255.0 * ((i / 255.0) ** k) + 0.5))
            for i in range(256))
    return v


def _load_font(path, index=0):
    key = (path, index)
    f = _font_cache.get(key)
    if f is None:
        try:
            f = _font_cache[key] = _Font(path, index)
        except Exception:  # noqa: BLE001
            _font_cache[key] = False
            f = False
    return f or None


class ImageFont:
    """一个字号下的字体对象。字形位图按字符缓存，同字号复用。"""

    def __init__(self, font, size, gamma=None, curve_steps=16):
        self._f = font
        self.size = size
        self._scale = size / float(font.upem)
        self.ascent = int(font.ascender * self._scale + 0.5)
        self.descent = int(-font.descender * self._scale + 0.5)
        self._cache = {}
        self._curve_steps = curve_steps
        # gamma 补偿默认关闭。曾经为"小字发灰"补到 0.55~0.7，实测反而让笔画
        # 整体变粗、粗细不均——因为它是把半透明边缘提亮，等于给每个字加了一圈
        # 外扩。真正让笔画变实的是精确面积覆盖（见 _raster），gamma 只是掩盖。
        # 只有极小字号（≤14px）才补一点点，那里笔画确实不满一个像素。
        g = (max(0.85, min(1.0, size / 14.0)) if size <= 14 else 1.0) \
            if gamma is None else gamma
        self._lut = None if g >= 1.0 else _gamma_lut(g)

    @classmethod
    def truetype(cls, path, size, index=0):
        f = _load_font(path, index)
        if f is None:
            return None
        return cls(f, size)

    @classmethod
    def load_default(cls, size=10):
        return _default_font(size)

    # -------------------------------------------------------- 单字位图
    def _glyph(self, ch):
        c = self._cache.get(ch)
        if c is not None:
            return c
        f = self._f
        gid = f.gid(ch)
        if not gid:
            self._cache[ch] = (None, 0, 0, 0, 0, int(f.advance(0) * self._scale + 0.5))
            return self._cache[ch]
        adv = int(f.advance(gid) * self._scale + 0.5)
        polys = _flatten(f.contours(gid), self._curve_steps)
        if not polys:
            self._cache[ch] = (None, 0, 0, 0, 0, adv)
            return self._cache[ch]
        sc = self._scale
        polys = [[(x * sc, -y * sc) for (x, y) in p] for p in polys]
        bb = _bbox(polys)
        x0 = int(bb[0]) - 1
        y0 = int(bb[1]) - 1
        x1 = int(bb[2]) + 2
        y1 = int(bb[3]) + 2
        bw = max(1, x1 - x0)
        bh = max(1, y1 - y0)
        local = [[(x - x0, y - y0) for (x, y) in p] for p in polys]
        bmp = _raster(local, bw, bh)
        if self._lut is not None:
            bmp = bytearray(bmp.translate(self._lut))
        # (位图, 宽, 高, 相对笔位的 x, 相对基线的 y, 步进)
        self._cache[ch] = (bmp, bw, bh, x0, y0, adv)
        return self._cache[ch]

    # -------------------------------------------------------- 度量
    def getlength(self, s):
        f = self._f
        total = 0
        for ch in s:
            total += int(f.advance(f.gid(ch)) * self._scale + 0.5)
        return total

    def getbbox(self, s):
        return (0, -self.ascent, self.getlength(s), self.descent)


# ---------------------------------------------------------- 内置兜底字体
_DEFAULT_PATHS = [
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
]


def _default_font(size):
    for p in _DEFAULT_PATHS:
        try:
            f = _load_font(p)
        except Exception:  # noqa: BLE001
            continue
        if f is not None:
            return ImageFont(f, size)
    return _BoxFont(size)


class _BoxFont:
    """一个字体都找不到时，画空心方块占位，别让调用方崩。"""

    def __init__(self, size):
        self.size = size
        self.ascent = size
        self.descent = int(size * 0.25)

    def getlength(self, s):
        return len(s) * self.size

    def getbbox(self, s):
        return (0, -self.ascent, self.getlength(s), self.descent)

    def _glyph(self, ch):
        return None


# ================================================================ 位图
NEAREST = 0
BILINEAR = 1
LANCZOS = 2


def _c4(c):
    """颜色 → (r, g, b, a)。支持 int / 3 元组 / 4 元组 / None。"""
    if c is None:
        return None
    if isinstance(c, int):
        return (c & 0xFF, c & 0xFF, c & 0xFF, 255)
    t = tuple(c)
    if len(t) >= 4:
        return (int(t[0]) & 0xFF, int(t[1]) & 0xFF, int(t[2]) & 0xFF, int(t[3]) & 0xFF)
    if len(t) == 3:
        return (int(t[0]) & 0xFF, int(t[1]) & 0xFF, int(t[2]) & 0xFF, 255)
    v = int(t[0]) & 0xFF
    return (v, v, v, 255)


class Image:
    """RGBA 位图。data 是 bytearray，(w*h*4)。"""

    # 对齐 PIL：采样常量挂在 Image 上
    NEAREST = NEAREST
    BILINEAR = BILINEAR
    LANCZOS = LANCZOS

    def __init__(self, w, h, data=None):
        self.width = int(w)
        self.height = int(h)
        self.data = data if data is not None else bytearray(self.width * self.height * 4)
        self.mode = "RGBA"

    # ------------------------------------------------------------ 构造
    @classmethod
    def new(cls, mode, size, color=0):
        w, h = int(size[0]), int(size[1])
        if mode == "L":
            # 约定：L 模式的灰度值同时写进四个通道，这样贴遮罩、convert、擦除
            # 读取哪一路都一致，不用给 Image 再加一套单通道存储
            v = (color & 0xFF) if isinstance(color, int) else (
                int(tuple(color)[0]) & 0xFF if color else 0)
            col = (v, v, v, v)
        else:
            col = _c4(color) or (0, 0, 0, 0)
        data = bytearray(bytes(col) * (w * h))
        im = cls(w, h, data)
        im.mode = "L" if mode == "L" else "RGBA"
        return im

    @classmethod
    def open(cls, fp, fast=False):
        """认 PNG 和 baseline JPEG；其它格式返回 None，由调用方退回首字母头像。

        fast=True 时 JPEG 走只解 DC 的快速路径（块内变纯色），适合之后还要大幅缩小。
        """
        try:
            if hasattr(fp, "read"):
                raw = fp.read()
            else:
                with open(fp, "rb") as fh:
                    raw = fh.read()
        except Exception:  # noqa: BLE001
            return None
        from .jpeg import is_jpeg, jpeg_decode
        if is_jpeg(raw):
            got = jpeg_decode(raw, dc_only=fast)
        else:
            got = png_decode(raw)
        if got is None:
            return None
        w, h, data = got
        return cls(w, h, data)

    @property
    def size(self):
        return (self.width, self.height)

    def copy(self):
        return Image(self.width, self.height, bytearray(self.data))

    def load(self):
        return None

    # ------------------------------------------------------------ 转换
    def convert(self, mode):
        if mode in ("RGBA", "RGB"):
            if mode == "RGB":
                d = self.data
                n = self.width * self.height
                out = bytearray(n * 4)
                out[0::4] = d[0::4]
                out[1::4] = d[1::4]
                out[2::4] = d[2::4]
                out[3::4] = b"\xff" * n
                return Image(self.width, self.height, out)
            return self
        if mode == "L":
            n = self.width * self.height
            d = self.data
            out = bytearray(n * 4)
            for i in range(n):
                v = d[i * 4 + 3]
                out[i * 4] = out[i * 4 + 1] = out[i * 4 + 2] = out[i * 4 + 3] = v
            im = Image(self.width, self.height, out)
            im.mode = "L"
            return im
        return self

    def crop(self, box):
        l, t, r, b = [int(v) for v in box]
        l = max(0, l)
        t = max(0, t)
        r = min(self.width, r)
        b = min(self.height, b)
        w = max(0, r - l)
        h = max(0, b - t)
        out = bytearray(w * h * 4)
        src = self.data
        sw = self.width
        for y in range(h):
            s = ((t + y) * sw + l) * 4
            out[y * w * 4:(y + 1) * w * 4] = src[s:s + w * 4]
        return Image(w, h, out)

    def resize(self, size, resample=LANCZOS):
        nw, nh = int(size[0]), int(size[1])
        ow, oh = self.width, self.height
        if nw == ow and nh == oh:
            return self.copy()
        if nw <= 0 or nh <= 0:
            return Image(max(1, nw), max(1, nh))
        src = self.data
        out = bytearray(nw * nh * 4)
        if resample == NEAREST or (nw > ow * 2 or nh > oh * 2):
            for y in range(nh):
                sy = min(oh - 1, y * oh // nh)
                for x in range(nw):
                    sx = min(ow - 1, x * ow // nw)
                    s = (sy * ow + sx) * 4
                    d = (y * nw + x) * 4
                    out[d:d + 4] = src[s:s + 4]
            return Image(nw, nh, out)
        # 缩小用面积平均，放大用双线性
        if nw < ow or nh < oh:
            for y in range(nh):
                sy0 = y * oh // nh
                sy1 = max(sy0 + 1, (y + 1) * oh // nh)
                dy = (y * nw) * 4
                for x in range(nw):
                    sx0 = x * ow // nw
                    sx1 = max(sx0 + 1, (x + 1) * ow // nw)
                    r = g = b = a = 0
                    cnt = 0
                    for sy in range(sy0, sy1):
                        base = sy * ow
                        for sx in range(sx0, sx1):
                            s = (base + sx) * 4
                            r += src[s]
                            g += src[s + 1]
                            b += src[s + 2]
                            a += src[s + 3]
                            cnt += 1
                    d = dy + x * 4
                    out[d] = r // cnt
                    out[d + 1] = g // cnt
                    out[d + 2] = b // cnt
                    out[d + 3] = a // cnt
        else:
            xr = [(x * ow // nw) for x in range(nw)]
            yr = [(y * oh // nh) for y in range(nh)]
            for y in range(nh):
                sy = yr[y]
                for x in range(nw):
                    sx = xr[x]
                    s = (sy * ow + sx) * 4
                    d = (y * nw + x) * 4
                    out[d:d + 4] = src[s:s + 4]
        return Image(nw, nh, out)

    # ------------------------------------------------------------ 合成
    def paste(self, im, box=None, mask=None):
        if box is None:
            x0, y0 = 0, 0
        elif isinstance(box, (tuple, list)):
            x0, y0 = int(box[0]), int(box[1])
        else:
            x0, y0 = int(box), int(box)
        sw, sh = im.width, im.height
        tw, th = self.width, self.height
        src = im.data
        dst = self.data
        mdata = mask.data if mask is not None else None
        # PIL 允许把整张 RGBA 图当 mask 传（取它的 alpha）；L 模式取灰度
        m_alpha = mask is not None and getattr(mask, "mode", "L") != "L"
        mw = mask.width if mask is not None else sw
        mh = mask.height if mask is not None else sh
        for y in range(sh):
            ty = y0 + y
            if ty < 0 or ty >= th:
                continue
            for x in range(sw):
                tx = x0 + x
                if tx < 0 or tx >= tw:
                    continue
                s = (y * sw + x) * 4
                d = (ty * tw + tx) * 4
                if mdata is not None:
                    if x >= mw or y >= mh:
                        continue
                    mi = (y * mw + x) * 4
                    ma = mdata[mi + 3] if m_alpha else mdata[mi]
                    if ma == 0:
                        continue
                    if ma == 255:
                        dst[d:d + 4] = src[s:s + 4]
                        continue
                    for c in range(4):
                        dst[d + c] = (dst[d + c] * (255 - ma) + src[s + c] * ma) // 255
                else:
                    dst[d:d + 4] = src[s:s + 4]

    def putalpha(self, mask):
        """把 mask 的灰度写进 alpha 通道。"""
        w, h = self.width, self.height
        d = self.data
        if isinstance(mask, Image):
            m = mask.data
            for i in range(min(len(m) // 4, w * h)):
                d[i * 4 + 3] = m[i * 4]  # L 模式四个通道同值，取哪一路都行
            return
        for i in range(min(len(mask), w * h)):
            d[i * 4 + 3] = mask[i]

    @classmethod
    def alpha_composite(cls, im1, im2):
        w = min(im1.width, im2.width)
        h = min(im1.height, im2.height)
        a = im1.data
        b = im2.data
        out = bytearray(a)
        bw = im2.width
        for y in range(h):
            s = y * bw * 4
            ow = y * w * 4
            # 只扫源图前 w 列的 alpha；透明段直接被正则跳过
            alpha = b[s + 3:s + w * 4:4]
            for match in _ALPHA_RUNS.finditer(alpha):
                lo, hi = match.span()
                src = s + lo * 4
                dst = ow + lo * 4
                end = hi - lo
                if alpha[lo] == 255:
                    # 整段不透明：连 RGB+A 一起搬，比逐像素快得多
                    out[dst:dst + end * 4] = b[src:src + end * 4]
                    continue
                # 半透明段：逐像素混合，公式与原实现完全一致
                for x in range(end):
                    j = src + x * 4
                    k = dst + x * 4
                    sa = b[j + 3]
                    ia = 255 - sa
                    out[k] = (out[k] * ia + b[j] * sa) // 255
                    out[k + 1] = (out[k + 1] * ia + b[j + 1] * sa) // 255
                    out[k + 2] = (out[k + 2] * ia + b[j + 2] * sa) // 255
                    da = out[k + 3]
                    out[k + 3] = da + sa - da * sa // 255
        return cls(w, h, out)

    def filter(self, f):
        if isinstance(f, ImageFilter.GaussianBlur):
            return _blur_image(self, f.radius)
        return self

    def save(self, fp, format=None):
        if hasattr(fp, "write"):
            fp.write(png_encode(self.width, self.height, self.data))
        else:
            with open(fp, "wb") as fh:
                fh.write(png_encode(self.width, self.height, self.data))

    def getpixel(self, xy):
        x, y = int(xy[0]), int(xy[1])
        if 0 <= x < self.width and 0 <= y < self.height:
            i = (y * self.width + x) * 4
            return tuple(self.data[i:i + 4])
        return (0, 0, 0, 0)

    def putpixel(self, xy, color):
        x, y = int(xy[0]), int(xy[1])
        if 0 <= x < self.width and 0 <= y < self.height:
            i = (y * self.width + x) * 4
            self.data[i:i + 4] = bytes(_c4(color))


# ================================================================ 模糊
def _gauss_kernel(radius):
    sigma = radius / 3.0
    n = max(1, int(sigma * 3))
    k = []
    total = 0.0
    for i in range(-n, n + 1):
        v = 2.718281828459045 ** (-(i * i) / (2 * sigma * sigma))
        k.append(v)
        total += v
    return [v / total for v in k], n


def _blur_1d(data, w, h, kernel, n, horizontal):
    out = bytearray(len(data))
    for y in range(h):
        for x in range(w):
            r = g = b = a = 0.0
            for ki in range(-n, n + 1):
                if horizontal:
                    sx = x + ki
                    if sx < 0:
                        sx = 0
                    elif sx >= w:
                        sx = w - 1
                    s = (y * w + sx) * 4
                else:
                    sy = y + ki
                    if sy < 0:
                        sy = 0
                    elif sy >= h:
                        sy = h - 1
                    s = (sy * w + x) * 4
                kv = kernel[ki + n]
                r += data[s] * kv
                g += data[s + 1] * kv
                b += data[s + 2] * kv
                a += data[s + 3] * kv
            d = (y * w + x) * 4
            out[d] = int(r)
            out[d + 1] = int(g)
            out[d + 2] = int(b)
            out[d + 3] = int(a)
    return out


def _blur_image(im, radius):
    radius = float(radius)
    if radius < 0.5:
        return im.copy()
    w, h = im.width, im.height
    # 大半径先降采样，模糊完再放大——模糊本身丢高频，降采样几乎无损
    # 但放大是最近邻，降采样倍数就等于色块边长：32 倍时能明显看出方格。
    # 压到 8 倍（8px 块）肉眼基本看不出，再往下压卷积核就要 61 宽，反而慢 5 秒。
    shrink = 1
    while (radius / shrink > 6 and shrink < 8
           and w // (shrink * 2) >= 8 and h // (shrink * 2) >= 8):
        shrink *= 2
    if shrink == 1:
        small = im
    else:
        # 这里只做抽样：后面还有大半径高斯，面积平均的收益看不出来，但贵几十倍
        small = _sample_down(im, max(1, w // shrink), max(1, h // shrink))
    sw, sh = small.width, small.height
    kernel, n = _gauss_kernel(radius / shrink)
    d = _blur_1d(small.data, sw, sh, kernel, n, True)
    d = _blur_1d(d, sw, sh, kernel, n, False)
    out = Image(sw, sh, d)
    if shrink > 1:
        out = _upsample(out, w, h)
    return out


def _sample_down(im, nw, nh):
    """两步盒式降采样：先横后竖。抽样会保留高频噪声，放大后成块状，
    所以这里老实做面积平均——每步都走 C 层 sum，比逐像素快得多。"""
    ow, oh = im.width, im.height
    src = im.data
    xr = []
    for x in range(nw):
        sx0 = (x * ow) // nw
        sx1 = max(sx0 + 1, ((x + 1) * ow) // nw)
        xr.append((sx0 * 4, sx1 * 4, sx1 - sx0))
    mid = bytearray(nw * oh * 4)
    for y in range(oh):
        srow = y * ow * 4
        drow = y * nw * 4
        for x in range(nw):
            a, b, n = xr[x]
            seg = src[srow + a:srow + b]
            d = drow + x * 4
            mid[d] = sum(seg[0::4]) // n
            mid[d + 1] = sum(seg[1::4]) // n
            mid[d + 2] = sum(seg[2::4]) // n
            mid[d + 3] = sum(seg[3::4]) // n
    if nh == oh:
        return Image(nw, oh, mid)
    yr = []
    for y in range(nh):
        sy0 = (y * oh) // nh
        sy1 = max(sy0 + 1, ((y + 1) * oh) // nh)
        yr.append((sy0, sy1, sy1 - sy0))
    out = bytearray(nw * nh * 4)
    for y in range(nh):
        sy0, sy1, n = yr[y]
        drow = y * nw * 4
        for x in range(nw):
            r = g = b = al = 0
            for sy in range(sy0, sy1):
                s = (sy * nw + x) * 4
                r += mid[s]
                g += mid[s + 1]
                b += mid[s + 2]
                al += mid[s + 3]
            d = drow + x * 4
            out[d] = r // n
            out[d + 1] = g // n
            out[d + 2] = b // n
            out[d + 3] = al // n
    return Image(nw, nh, out)


def _upsample(im, nw, nh):
    """最近邻放大，但先把源行横向展开再按行复制，避免逐像素循环。"""
    ow, oh = im.width, im.height
    src = im.data
    out = bytearray(nw * nh * 4)
    xmap = [min(ow - 1, (x * ow) // nw) for x in range(nw)]
    last = -1
    rowbuf = None
    for y in range(nh):
        sy = min(oh - 1, (y * oh) // nh)
        if sy != last:
            last = sy
            srow = sy * ow
            rowbuf = bytearray(nw * 4)
            for x in range(nw):
                s = (srow + xmap[x]) * 4
                rowbuf[x * 4:x * 4 + 4] = src[s:s + 4]
        out[y * nw * 4:(y + 1) * nw * 4] = rowbuf
    return Image(nw, nh, out)


class ImageFilter:
    class GaussianBlur:
        def __init__(self, radius=2):
            self.radius = radius


# ================================================================ 绘制
_PI2 = 6.283185307179586


def _points(xy):
    """PIL 的坐标既可以是 [(x, y), ...]，也可以是平铺的 [x, y, x, y, ...]，两种都收。"""
    if not xy:
        return []
    first = xy[0]
    if isinstance(first, (tuple, list)):
        return [(float(p[0]), float(p[1])) for p in xy]
    flat = list(xy)
    return [(float(flat[i]), float(flat[i + 1])) for i in range(0, len(flat) - 1, 2)]


def _paint(im, bmp, bw, bh, x0, y0, color):
    """把 alpha 遮罩按颜色混进图像。"""
    r, g, b, ca = color
    W, H = im.width, im.height
    d = im.data
    for yy in range(bh):
        ty = y0 + yy
        if ty < 0 or ty >= H:
            continue
        srow = yy * bw
        # 整行全空就跳过：字形位图有大量空白行
        if not any(bmp[srow:srow + bw]):
            continue
        for xx in range(bw):
            av = bmp[srow + xx]
            if not av:
                continue
            tx = x0 + xx
            if tx < 0 or tx >= W:
                continue
            if ca != 255:
                av = av * ca // 255
                if not av:
                    continue
            i = (ty * W + tx) * 4
            if av == 255:
                d[i] = r
                d[i + 1] = g
                d[i + 2] = b
                d[i + 3] = 255
            else:
                ia = 255 - av
                d[i] = (d[i] * ia + r * av) // 255
                d[i + 1] = (d[i + 1] * ia + g * av) // 255
                d[i + 2] = (d[i + 2] * ia + b * av) // 255
                da = d[i + 3]
                d[i + 3] = min(255, da + av - da * av // 255)


def _fill_spans(im, spans, color):
    """按行区间填充凸形状。纯色/透明底的整段用切片写，比逐像素快两个数量级。"""
    r, g, b, a = color
    W, H = im.width, im.height
    d = im.data
    solid = bytes((r, g, b, a))
    for (y, xs0, xs1) in spans:
        if y < 0 or y >= H:
            continue
        i0 = int(xs0)
        i1 = int(xs1)
        if i0 < 0:
            i0 = 0
        if i1 > W:
            i1 = W
        if i1 <= i0:
            continue
        base = y * W * 4
        if a == 255:
            # 不透明填充就是覆盖，不需要看下面原本是什么
            d[base + i0 * 4:base + i1 * 4] = solid * (i1 - i0)
            continue
        # 半透明：目标是空的就整段写，否则逐像素混
        seg = d[base + i0 * 4:base + i1 * 4]
        if not any(seg[3::4]):
            d[base + i0 * 4:base + i1 * 4] = solid * (i1 - i0)
            continue
        ia = 255 - a
        for x in range(i0, i1):
            i = base + x * 4
            d[i] = (d[i] * ia + r * a) // 255
            d[i + 1] = (d[i + 1] * ia + g * a) // 255
            d[i + 2] = (d[i + 2] * ia + b * a) // 255
            da = d[i + 3]
            d[i + 3] = da + a - da * a // 255


def _spans_ellipse(box):
    import math
    l, t, r, b = [float(v) for v in box]
    cx = (l + r) / 2.0
    cy = (t + b) / 2.0
    rx = (r - l) / 2.0
    ry = (b - t) / 2.0
    spans = []
    if rx <= 0 or ry <= 0:
        return spans
    for y in range(max(0, int(math.floor(t))), int(math.ceil(b))):
        dy = (y + 0.5) - cy
        if abs(dy) >= ry:
            continue
        k = 1.0 - (dy * dy) / (ry * ry)
        dx = rx * math.sqrt(k)
        spans.append((y, cx - dx, cx + dx))
    return spans


def _spans_round_rect(box, radius):
    import math
    l, t, r, b = [float(v) for v in box]
    rad = min(float(radius), (r - l) / 2.0, (b - t) / 2.0)
    spans = []
    for y in range(max(0, int(math.floor(t))), int(math.ceil(b))):
        yc = y + 0.5
        if rad > 0 and yc < t + rad:
            dy = (t + rad) - yc
            dx = math.sqrt(max(0.0, rad * rad - dy * dy))
            x0, x1 = l + rad - dx, r - rad + dx
        elif rad > 0 and yc > b - rad:
            dy = yc - (b - rad)
            dx = math.sqrt(max(0.0, rad * rad - dy * dy))
            x0, x1 = l + rad - dx, r - rad + dx
        else:
            x0, x1 = l, r
        spans.append((y, x0, x1))
    return spans


def _fill_polys(im, polys, color):
    if not polys or color is None or color[3] == 0:
        return
    bb = _bbox(polys)
    if bb is None:
        return
    x0 = max(0, int(bb[0]) - 1)
    y0 = max(0, int(bb[1]) - 1)
    x1 = min(im.width, int(bb[2]) + 2)
    y1 = min(im.height, int(bb[3]) + 2)
    if x1 <= x0 or y1 <= y0:
        return
    local = [[(x - x0, y - y0) for (x, y) in p] for p in polys]
    area = (x1 - x0) * (y1 - y0)
    ss = 1 if area > 120000 else (2 if area > 20000 else 4)
    bmp = _raster(local, x1 - x0, y1 - y0, ss)
    _paint(im, bmp, x1 - x0, y1 - y0, x0, y0, color)


def _ellipse_poly(box, steps=72):
    l, t, r, b = [float(v) for v in box]
    cx = (l + r) / 2.0
    cy = (t + b) / 2.0
    rx = (r - l) / 2.0
    ry = (b - t) / 2.0
    return [(cx + rx * _cos(_PI2 * i / steps), cy + ry * _sin(_PI2 * i / steps))
            for i in range(steps)]


def _cos(a):
    import math
    return math.cos(a)


def _sin(a):
    import math
    return math.sin(a)


def _round_rect_poly(box, radius, steps=10):
    l, t, r, b = [float(v) for v in box]
    rad = min(float(radius), (r - l) / 2.0, (b - t) / 2.0)
    if rad <= 0:
        return [[(l, t), (r, t), (r, b), (l, b)]]
    import math
    pts = []
    corners = (
        (r - rad, t + rad, -_PI2 / 4),   # 右上
        (r - rad, b - rad, 0.0),         # 右下
        (l + rad, b - rad, _PI2 / 4),    # 左下
        (l + rad, t + rad, _PI2 / 2),    # 左上
    )
    for (cx, cy, a0) in corners:
        for i in range(steps + 1):
            a = a0 + (_PI2 / 4) * i / steps
            pts.append((cx + rad * math.cos(a), cy + rad * math.sin(a)))
    return [pts]


class ImageDraw:
    def __init__(self, im):
        self.im = im
        self.font = None

    @staticmethod
    def Draw(im):
        """对齐 PIL 的 ImageDraw.Draw(im) 用法。"""
        return ImageDraw(im)

    # ---------------------------------------------------------- 文字
    def textlength(self, s, font=None):
        f = font or self.font
        if f is None:
            return 0
        return f.getlength(s)

    def textbbox(self, xy, s, font=None, anchor="la"):
        f = font or self.font
        w = f.getlength(s) if f else 0
        asc = getattr(f, "ascent", 0) if f else 0
        desc = getattr(f, "descent", 0) if f else 0
        ax, ay = self._anchor_off(anchor, w, asc, desc)
        x = xy[0] + ax
        y = xy[1] + ay
        return (x, y, x + w, y + asc + desc)

    @staticmethod
    def _anchor_off(anchor, w, asc, desc):
        anchor = anchor or "la"
        hx = anchor[0] if len(anchor) > 0 else "l"
        hy = anchor[1] if len(anchor) > 1 else "a"
        dx = 0
        if hx == "m":
            dx = -w // 2
        elif hx == "r":
            dx = -w
        hgt = asc + desc
        dy = 0
        if hy == "m":
            dy = -hgt // 2
        elif hy == "b":
            dy = -hgt
        return dx, dy

    def text(self, xy, s, font=None, fill=None, anchor="la"):
        f = font or self.font
        if not s or f is None:
            return
        color = _c4(fill)
        if color is None or color[3] == 0:
            return
        s = str(s)
        w = f.getlength(s)
        asc = getattr(f, "ascent", getattr(f, "size", 0))
        desc = getattr(f, "descent", 0)
        ax, ay = self._anchor_off(anchor, w, asc, desc)
        pen = xy[0] + ax
        base = xy[1] + ay + asc  # 基线 y
        im = self.im
        for ch in s:
            g = f._glyph(ch) if hasattr(f, "_glyph") else None
            if g is None:
                n = f.getlength(ch) if hasattr(f, "getlength") else f.size
                pen += n
                continue
            bmp, bw, bh, ox, oy, adv = g
            if bmp is not None:
                # 用 round 而不是 int：int 一律截断，等于整体左移半像素，边界会糊
                _paint(im, bmp, bw, bh, round(pen) + ox, round(base) + oy, color)
            pen += adv

    # ---------------------------------------------------------- 形状
    def polygon(self, xy, fill=None, outline=None, width=1):
        pts = _points(xy)
        if len(pts) >= 3:
            _fill_polys(self.im, [pts], _c4(fill))
        if outline is not None and len(pts) >= 2:
            self.line(list(pts) + [pts[0]], fill=outline, width=width)

    def rectangle(self, box, fill=None, outline=None, width=1):
        l, t, r, b = [float(v) for v in box]
        col = _c4(fill)
        if col is not None:
            import math
            spans = [(y, l, r) for y in range(int(math.floor(t)), int(math.ceil(b)))]
            _fill_spans(self.im, spans, col)
        if outline is not None:
            self.line([(l, t), (r, t), (r, b), (l, b), (l, t)], fill=outline, width=width)

    def rounded_rectangle(self, box, radius=0, fill=None, outline=None, width=1):
        col = _c4(fill)
        if col is not None:
            _fill_spans(self.im, _spans_round_rect(box, radius), col)
        if outline is not None:
            polys = _round_rect_poly(box, radius)
            self.line(polys[0] + [polys[0][0]], fill=outline, width=width)

    def ellipse(self, box, fill=None, outline=None, width=1):
        col = _c4(fill)
        if col is not None:
            _fill_spans(self.im, _spans_ellipse(box), col)
        if outline is not None:
            poly = _ellipse_poly(box, 96)
            self.line(poly + [poly[0]], fill=outline, width=width)

    def line(self, xy, fill=None, width=1, joint=None):
        col = _c4(fill)
        if col is None:
            return
        wd = max(1.0, float(width))
        half = wd / 2.0
        pts = _points(xy)
        if len(pts) < 2:
            return
        import math
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]
            x1, y1 = pts[i + 1]
            dx = x1 - x0
            dy = y1 - y0
            # 轴对齐的线直接按行填，别走多边形光栅化（表格线、战力条全是这种）
            if abs(dy) <= 0.01:
                xa = min(x0, x1)
                xb = max(x0, x1)
                spans = [(yy, xa, xb) for yy in range(int(math.floor(y0 - half + 0.5)),
                                                       int(math.floor(y0 + half + 0.5)))]
                _fill_spans(self.im, spans, col)
                continue
            if abs(dx) <= 0.01:
                xa = x0 - half
                xb = x0 + half
                ya = min(y0, y1)
                yb = max(y0, y1)
                spans = [(yy, xa, xb) for yy in range(int(math.floor(ya)),
                                                       int(math.ceil(yb)))]
                _fill_spans(self.im, spans, col)
                continue
            ln = (dx * dx + dy * dy) ** 0.5
            if ln < 1e-9:
                continue
            nx = -dy / ln * half
            ny = dx / ln * half
            quad = [(x0 + nx, y0 + ny), (x1 + nx, y1 + ny),
                    (x1 - nx, y1 - ny), (x0 - nx, y0 - ny)]
            _fill_polys(self.im, [quad], col)

    def arc(self, box, start, end, fill=None, width=1):
        poly = _ellipse_poly(box, 96)
        a0 = start % 360
        a1 = end % 360
        pts = []
        for p in poly:
            l, t, r, b = [float(v) for v in box]
            cx = (l + r) / 2.0
            cy = (t + b) / 2.0
            import math
            ang = math.degrees(math.atan2(p[1] - cy, p[0] - cx)) % 360
            if a0 <= a1:
                ok = a0 <= ang <= a1
            else:
                ok = ang >= a0 or ang <= a1
            if ok:
                pts.append(p)
        if len(pts) >= 2:
            self.line(pts, fill=fill, width=width)

    def pieslice(self, box, start, end, fill=None, outline=None, width=1):
        l, t, r, b = [float(v) for v in box]
        cx = (l + r) / 2.0
        cy = (t + b) / 2.0
        import math
        pts = [(cx, cy)]
        n = 64
        for i in range(n + 1):
            a = math.radians(start + (end - start) * i / n)
            pts.append((cx + (r - l) / 2.0 * math.cos(a), cy + (b - t) / 2.0 * math.sin(a)))
        _fill_polys(self.im, [pts], _c4(fill))
