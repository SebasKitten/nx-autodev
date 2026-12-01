"""DC-only baseline JPEG decoder (pure Python): one RGB value per 8x8 luma block, no IDCT.

Same algorithm as the sysmodule's dcgrid.h. Used as a fallback when the sysmodule has no `screenGrid`
(stock sys-botbase): decode a `pixelPeek` JPEG on the PC. ~1-3 s per 1280x720 frame in CPython.

    from jpegdc import decode
    w, h, rgb = decode(jpeg_bytes)      # rgb: bytes, w*h*3, row-major (160x90 for 1280x720)
"""
import struct


class JpegError(ValueError):
    pass


def _build(counts, vals):
    """16-bit lookup: lut[peek16] = (length << 8) | symbol, 0 = invalid."""
    lut = [0] * 65536
    code = k = 0
    for length in range(1, 17):
        for _ in range(counts[length - 1]):
            sym = vals[k]
            k += 1
            base = code << (16 - length)
            span = 1 << (16 - length)
            v = (length << 8) | sym
            for i in range(base, base + span):
                lut[i] = v
            code += 1
        code <<= 1
    return lut


def _unstuff(data, pos):
    """Entropy-coded segment from pos: returns (bytes with FF00 -> FF, list of byte offsets where RSTn markers were)."""
    out = bytearray()
    rst = []
    n = len(data)
    i = pos
    while i < n:
        j = data.find(b"\xff", i)
        if j < 0:
            out += data[i:]
            break
        out += data[i:j]
        if j + 1 >= n:
            break
        nb = data[j + 1]
        if nb == 0x00:
            out.append(0xFF)
            i = j + 2
        elif 0xD0 <= nb <= 0xD7:
            rst.append(len(out))
            i = j + 2
        elif nb == 0xFF:
            i = j + 1
        else:
            break  # EOI or other marker
    return bytes(out), rst


def decode(data):
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        raise JpegError("not a JPEG")
    q = [1, 1, 1, 1]
    hdc, hac = {}, {}
    comps = []
    width = height = restart = 0
    pos = 2
    n = len(data)
    order = []
    while True:
        while pos < n and data[pos] != 0xFF:
            pos += 1
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            raise JpegError("truncated")
        m = data[pos]
        pos += 1
        if m == 0xD8 or 0xD0 <= m <= 0xD7 or m == 0x01:
            continue
        if m == 0xD9:
            raise JpegError("no scan")
        (ln,) = struct.unpack(">H", data[pos:pos + 2])
        seg = data[pos + 2:pos + ln]
        if m in (0xC0, 0xC1):
            if seg[0] != 8:
                raise JpegError("unsupported precision")
            height, width = struct.unpack(">HH", seg[1:5])
            nc = seg[5]
            if nc not in (1, 3):
                raise JpegError("unsupported component count")
            for i in range(nc):
                cid, hv, tq = seg[6 + 3 * i], seg[7 + 3 * i], seg[8 + 3 * i]
                comps.append({"id": cid, "h": hv >> 4, "v": hv & 15, "tq": tq & 3, "pred": 0})
        elif 0xC2 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
            raise JpegError("progressive/arithmetic JPEG not supported")
        elif m == 0xDB:
            s = 0
            while s < len(seg):
                pq, tq = seg[s] >> 4, seg[s] & 3
                q[tq] = struct.unpack(">H", seg[s + 1:s + 3])[0] if pq else seg[s + 1]
                s += 1 + (128 if pq else 64)
        elif m == 0xC4:
            s = 0
            while s + 17 <= len(seg):
                tc, th = seg[s] >> 4, seg[s] & 3
                counts = list(seg[s + 1:s + 17])
                tot = sum(counts)
                (hac if tc else hdc)[th] = _build(counts, list(seg[s + 17:s + 17 + tot]))
                s += 17 + tot
        elif m == 0xDD:
            (restart,) = struct.unpack(">H", seg[:2])
        elif m == 0xDA:
            ns = seg[0]
            if ns != len(comps):
                raise JpegError("multi-scan JPEG not supported")
            for i in range(ns):
                cid, t = seg[1 + 2 * i], seg[2 + 2 * i]
                c = next(c for c in comps if c["id"] == cid)
                c["dc"], c["ac"] = hdc[t >> 4], hac[t & 15]
                order.append(c)
            pos += ln
            break
        pos += ln
    hmax = max(c["h"] for c in comps)
    vmax = max(c["v"] for c in comps)
    mcux = (width + 8 * hmax - 1) // (8 * hmax)
    mcuy = (height + 8 * vmax - 1) // (8 * vmax)
    gw, gh = (width + 7) // 8, (height + 7) // 8
    planes = [bytearray([128]) * (gw * gh) for _ in range(3)]
    ent, rst = _unstuff(data, pos)
    ent += b"\x00\x00\x00\x00"
    # bit reader state (local variables for speed)
    acc = 0
    nb = 0
    bp = 0
    todo = restart
    rst_i = 0
    for mi in range(mcux * mcuy):
        if restart and todo == 0:
            if rst_i < len(rst):
                bp = rst[rst_i]
                rst_i += 1
            acc = nb = 0
            todo = restart
            for c in comps:
                c["pred"] = 0
        mx, my = mi % mcux, mi // mcux
        for ci, c in enumerate(order):
            dlut, alut = c["dc"], c["ac"]
            ch_, cv = c["h"], c["v"]
            cw, chh = hmax // ch_, vmax // cv
            plane = planes[comps.index(c)]
            for by in range(cv):
                for bx in range(ch_):
                    if nb < 16:
                        acc = (acc << 16) | (ent[bp] << 8) | ent[bp + 1]
                        bp += 2
                        nb += 16
                    e = dlut[(acc >> (nb - 16)) & 0xFFFF]
                    if not e:
                        raise JpegError("bad huffman code")
                    nb -= e >> 8
                    s = e & 0xFF
                    if s:
                        if nb < s:
                            acc = (acc << 16) | (ent[bp] << 8) | ent[bp + 1]
                            bp += 2
                            nb += 16
                        v = (acc >> (nb - s)) & ((1 << s) - 1)
                        nb -= s
                        if v < (1 << (s - 1)):
                            v -= (1 << s) - 1
                        c["pred"] += v
                    k = 1
                    while k < 64:
                        if nb < 16:
                            acc = (acc << 16) | (ent[bp] << 8) | ent[bp + 1]
                            bp += 2
                            nb += 16
                        e = alut[(acc >> (nb - 16)) & 0xFFFF]
                        if not e:
                            raise JpegError("bad huffman code")
                        nb -= e >> 8
                        rs = e & 0xFF
                        s = rs & 15
                        if not s:
                            if rs != 0xF0:
                                break
                            k += 16
                            continue
                        if nb < s:
                            acc = (acc << 16) | (ent[bp] << 8) | ent[bp + 1]
                            bp += 2
                            nb += 16
                        nb -= s
                        k += (rs >> 4) + 1
                    acc &= (1 << nb) - 1 if nb else 0
                    val = (c["pred"] * q[c["tq"]] + 4) // 8 + 128
                    val = 0 if val < 0 else 255 if val > 255 else val
                    gx0, gy0 = (mx * ch_ + bx) * cw, (my * cv + by) * chh
                    for yy in range(chh):
                        gy = gy0 + yy
                        if gy >= gh:
                            continue
                        row = gy * gw
                        for xx in range(cw):
                            gx = gx0 + xx
                            if gx < gw:
                                plane[row + gx] = val
        if restart:
            todo -= 1
    out = bytearray(gw * gh * 3)
    Y, Cb, Cr = planes
    gray = len(comps) == 1
    for i in range(gw * gh):
        y = Y[i]
        if gray:
            r = g = b = y
        else:
            cb, cr = Cb[i] - 128, Cr[i] - 128
            r = y + ((91881 * cr + 32768) >> 16)
            g = y - ((22554 * cb + 46802 * cr + 32768) >> 16)
            b = y + ((116130 * cb + 32768) >> 16)
        out[3 * i] = 0 if r < 0 else 255 if r > 255 else r
        out[3 * i + 1] = 0 if g < 0 else 255 if g > 255 else g
        out[3 * i + 2] = 0 if b < 0 else 255 if b > 255 else b
    return gw, gh, bytes(out)


if __name__ == "__main__":
    import sys
    import time
    t = time.perf_counter()
    w, h, rgb = decode(open(sys.argv[1], "rb").read())
    print(w, h, "%.0f ms" % ((time.perf_counter() - t) * 1000))
    if len(sys.argv) > 2:
        open(sys.argv[2], "wb").write(rgb)
