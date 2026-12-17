// dcgrid.h - DC-only baseline JPEG decoder: one RGB value per 8x8 luma block (the block average), no IDCT.
// Used for cheap screen classification on the console (1280x720 capture -> 160x90 RGB, ~43 KB output, no heap).
// Portable C99 (no libnx dependency) so it can be unit-tested on a PC.
//
//   int dcgrid_decode(const uint8_t* jpg, size_t n, uint8_t* rgb, int max_w, int max_h, int* out_w, int* out_h);
//   rgb receives out_w*out_h*3 bytes (row-major); returns 0 on success, <0 on error (see DCG_E_*).
// Supports: baseline/extended Huffman (SOF0/SOF1), 1 or 3 components, sampling factors 1..2, one interleaved scan,
// restart intervals, byte stuffing. Not supported: progressive, arithmetic coding, 12-bit, multi-scan.
#ifndef DCGRID_H
#define DCGRID_H
#include <stdint.h>
#include <stddef.h>
#include <string.h>

enum { DCG_E_FORMAT = -1, DCG_E_UNSUPPORTED = -2, DCG_E_TRUNCATED = -3, DCG_E_HUFFMAN = -4, DCG_E_SIZE = -5 };

typedef struct { uint16_t maxcode[18]; int16_t valptr[17]; uint16_t mincode[17]; uint8_t vals[256]; uint8_t present; } dcg_huff;
typedef struct { uint8_t id, h, v, tq, td, ta; int pred; } dcg_comp;
typedef struct {
    const uint8_t* p; const uint8_t* end;
    uint32_t bits; int nbits; int marker_hit;
} dcg_bits;

static void dcg_build(dcg_huff* t, const uint8_t* counts, const uint8_t* vals, int nvals) {
    int code = 0, k = 0;
    memcpy(t->vals, vals, (size_t)nvals);
    for (int l = 1; l <= 16; l++) {
        t->valptr[l] = (int16_t)k; t->mincode[l] = (uint16_t)code;
        code += counts[l - 1]; k += counts[l - 1];
        t->maxcode[l] = counts[l - 1] ? (uint16_t)(code - 1) : 0xFFFF;   // 0xFFFF = no codes of this length
        if (!counts[l - 1]) t->mincode[l] = 0xFFFF;
        code <<= 1;
    }
    t->present = 1;
}

static int dcg_fill(dcg_bits* b) {   // keep >= 16 bits; stops at markers (feeds zeros afterwards)
    while (b->nbits <= 24) {
        uint32_t c = 0;
        if (!b->marker_hit && b->p < b->end) {
            c = *b->p;
            if (c == 0xFF) {
                if (b->p + 1 >= b->end) { b->marker_hit = 1; c = 0; }
                else if (b->p[1] == 0x00) { b->p += 2; }
                else { b->marker_hit = 1; c = 0; }   // RSTn / EOI: leave p on the marker
            } else b->p++;
        }
        b->bits |= c << (24 - b->nbits); b->nbits += 8;
    }
    return 0;
}
static inline int dcg_getbits(dcg_bits* b, int n) {
    if (!n) return 0;
    if (b->nbits < n) dcg_fill(b);
    int v = (int)(b->bits >> (32 - n)); b->bits <<= n; b->nbits -= n; return v;
}
static inline int dcg_decode(dcg_bits* b, const dcg_huff* t) {
    if (b->nbits < 16) dcg_fill(b);
    int code = 0;
    for (int l = 1; l <= 16; l++) {
        code = (code << 1) | (int)(b->bits >> 31); b->bits <<= 1; b->nbits--;
        if (t->maxcode[l] != 0xFFFF && code <= t->maxcode[l] && code >= t->mincode[l]) return t->vals[t->valptr[l] + code - t->mincode[l]];
    }
    return -1;
}
static inline int dcg_extend(int v, int s) { return (s && v < (1 << (s - 1))) ? v - (1 << s) + 1 : v; }

static inline uint8_t dcg_clamp(int v) { return (uint8_t)(v < 0 ? 0 : v > 255 ? 255 : v); }

static int dcgrid_decode(const uint8_t* jpg, size_t n, uint8_t* rgb, int max_w, int max_h, int* out_w, int* out_h)
{
    static dcg_huff hdc[4], hac[4];
    uint16_t q[4] = { 1, 1, 1, 1 };   // only the DC quantiser (index 0) matters
    dcg_comp comp[3]; int ncomp = 0, width = 0, height = 0, restart = 0, hmax = 1, vmax = 1;
    memset(hdc, 0, sizeof hdc); memset(hac, 0, sizeof hac); memset(comp, 0, sizeof comp);
    if (n < 4 || jpg[0] != 0xFF || jpg[1] != 0xD8) return DCG_E_FORMAT;
    const uint8_t* p = jpg + 2; const uint8_t* end = jpg + n;
    int scan_order[3] = { 0, 1, 2 }, nscan = 0;
    for (;;) {
        while (p < end && *p != 0xFF) p++;
        while (p < end && *p == 0xFF) p++;
        if (p >= end) return DCG_E_TRUNCATED;
        uint8_t m = *p++;
        if (m == 0xD8 || (m >= 0xD0 && m <= 0xD7) || m == 0x01) continue;
        if (m == 0xD9) return DCG_E_FORMAT;
        if (p + 2 > end) return DCG_E_TRUNCATED;
        int len = (p[0] << 8) | p[1];
        if (len < 2 || p + len > end) return DCG_E_TRUNCATED;
        const uint8_t* s = p + 2; const uint8_t* se = p + len;
        if (m == 0xC0 || m == 0xC1) {
            if (s[0] != 8) return DCG_E_UNSUPPORTED;
            height = (s[1] << 8) | s[2]; width = (s[3] << 8) | s[4]; ncomp = s[5];
            if ((ncomp != 1 && ncomp != 3) || len < 8 + 3 * ncomp) return DCG_E_UNSUPPORTED;
            for (int i = 0; i < ncomp; i++) {
                comp[i].id = s[6 + 3 * i]; comp[i].h = s[7 + 3 * i] >> 4; comp[i].v = s[7 + 3 * i] & 15; comp[i].tq = s[8 + 3 * i] & 3;
                if (comp[i].h < 1 || comp[i].h > 2 || comp[i].v < 1 || comp[i].v > 2) return DCG_E_UNSUPPORTED;
                if (comp[i].h > hmax) hmax = comp[i].h;
                if (comp[i].v > vmax) vmax = comp[i].v;
            }
        } else if (m >= 0xC2 && m <= 0xCF && m != 0xC4 && m != 0xC8 && m != 0xCC) {
            return DCG_E_UNSUPPORTED;   // progressive / lossless / arithmetic
        } else if (m == 0xDB) {
            while (s < se) {
                int pq = s[0] >> 4, tq = s[0] & 3;
                q[tq] = pq ? (uint16_t)((s[1] << 8) | s[2]) : s[1];
                s += 1 + (pq ? 128 : 64);
            }
        } else if (m == 0xC4) {
            while (s + 17 <= se) {
                int tc = s[0] >> 4, th = s[0] & 3, tot = 0;
                for (int i = 0; i < 16; i++) tot += s[1 + i];
                if (tot > 256 || s + 17 + tot > se) return DCG_E_HUFFMAN;
                dcg_build(tc ? &hac[th] : &hdc[th], s + 1, s + 17, tot);
                s += 17 + tot;
            }
        } else if (m == 0xDD) {
            restart = (s[0] << 8) | s[1];
        } else if (m == 0xDA) {
            nscan = s[0];
            if (!ncomp || nscan != ncomp) return DCG_E_UNSUPPORTED;   // one interleaved scan only
            for (int i = 0; i < nscan; i++) {
                int cid = s[1 + 2 * i], k;
                for (k = 0; k < ncomp && comp[k].id != cid; k++) {}
                if (k == ncomp) return DCG_E_FORMAT;
                comp[k].td = s[2 + 2 * i] >> 4; comp[k].ta = s[2 + 2 * i] & 3; scan_order[i] = k;
                if (!hdc[comp[k].td].present || !hac[comp[k].ta].present) return DCG_E_HUFFMAN;
            }
            p = se;
            break;
        }
        p = se;
    }
    // block grid at luma (max sampling) resolution
    int mcux = (width + 8 * hmax - 1) / (8 * hmax), mcuy = (height + 8 * vmax - 1) / (8 * vmax);
    int gw = (width + 7) / 8, gh = (height + 7) / 8;
    if (gw > max_w || gh > max_h) return DCG_E_SIZE;
    memset(rgb, 128, (size_t)gw * gh * 3);   // YCbCr planes interleaved in place, converted at the end
    dcg_bits b; b.p = p; b.end = end; b.bits = 0; b.nbits = 0; b.marker_hit = 0;
    int mcus = mcux * mcuy, todo = restart;
    for (int mi = 0; mi < mcus; mi++) {
        if (restart && todo == 0) {   // expect RSTn: realign, reset predictors
            b.nbits = 0; b.bits = 0;
            while (b.p + 1 < end && !(b.p[0] == 0xFF && b.p[1] >= 0xD0 && b.p[1] <= 0xD7)) b.p++;
            if (b.p + 1 < end) b.p += 2;
            b.marker_hit = 0; todo = restart;
            for (int c = 0; c < ncomp; c++) comp[c].pred = 0;
        }
        int mx = mi % mcux, my = mi / mcux;
        for (int si = 0; si < nscan; si++) {
            dcg_comp* c = &comp[scan_order[si]];
            const dcg_huff* dt = &hdc[c->td]; const dcg_huff* at = &hac[c->ta];
            for (int by = 0; by < c->v; by++) for (int bx = 0; bx < c->h; bx++) {
                int sz = dcg_decode(&b, dt);
                if (sz < 0 || sz > 11) return DCG_E_HUFFMAN;
                c->pred += dcg_extend(dcg_getbits(&b, sz), sz);
                for (int k = 1; k < 64;) {   // skip AC coefficients
                    int rs = dcg_decode(&b, at);
                    if (rs < 0) return DCG_E_HUFFMAN;
                    int r = rs >> 4, s2 = rs & 15;
                    if (!s2) { if (r != 15) break; k += 16; continue; }
                    k += r; dcg_getbits(&b, s2); k++;
                }
                int t8 = c->pred * (int)q[c->tq] + 4;
                int val = (t8 >= 0 ? t8 / 8 : -((-t8 + 7) / 8)) + 128;   // block mean = floor((DC+4)/8) + 128 (same as the Python decoder)
                // this block covers (hmax/h) x (vmax/v) luma-grid cells
                int cw = hmax / c->h, ch = vmax / c->v;
                int gx0 = (mx * c->h + bx) * cw, gy0 = (my * c->v + by) * ch;
                int plane = (int)(c - comp);
                for (int yy = 0; yy < ch; yy++) for (int xx = 0; xx < cw; xx++) {
                    int gx = gx0 + xx, gy = gy0 + yy;
                    if (gx < gw && gy < gh) rgb[((size_t)gy * gw + gx) * 3 + plane] = dcg_clamp(val);
                }
            }
        }
        if (restart) todo--;
    }
    for (size_t i = 0; i < (size_t)gw * gh; i++) {   // YCbCr (JFIF) -> RGB, fixed point 16.16
        uint8_t* px = rgb + i * 3;
        int y = px[0];
        if (ncomp == 1) { px[1] = px[2] = (uint8_t)y; continue; }
        int cb = px[1] - 128, cr = px[2] - 128;
        px[0] = dcg_clamp(y + ((91881 * cr + 32768) >> 16));
        px[1] = dcg_clamp(y - ((22554 * cb + 46802 * cr + 32768) >> 16));
        px[2] = dcg_clamp(y + ((116130 * cb + 32768) >> 16));
    }
    *out_w = gw; *out_h = gh;
    return 0;
}
#endif
