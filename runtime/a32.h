// Helpers for code recompiled from 32-bit (AArch32) games by tools/lifter32.py. Included after cpu.h.
// Registers r0-r15 are Cpu.x[0..15] holding 32-bit values; flags are Cpu.nzcv as for AArch64 code.
#pragma once
#include "cpu.h"
#include "simd.h"

// The extension registers as one byte array in Cpu.v: Sn at byte 4n, Dn at byte 8n (S2n, S2n+1 its halves),
// Qn = Cpu.v[n]. (_U: the same register's bits.)
#define S_(n) (((saf32 *)c->v)[n])
#define SU_(n) (((sa32 *)c->v)[n])
#define D_(n) (((saf64 *)c->v)[n])
#define DU_(n) (((sa64 *)c->v)[n])

// Guest addresses are 32 bits: the game's 4 GB address space is one host window starting at GUEST32_BASE.
#ifndef GUEST32_BASE
#ifdef LARECOMP_DYN_BASE  // (the window the runtime picked: gen.py's lasgame_gb)
extern uint64_t lasgame_gb;
#define GUEST32_BASE lasgame_gb
#else
#define GUEST32_BASE 0x7000000000ull
#endif
#endif
#define M32(a) (GUEST32_BASE + (uint64_t)(uint32_t)(a))

// Logical ops with S: N and Z from the result, C from the shifter, V unchanged (logicnc_a32: C unchanged too).
static inline uint32_t logic_a32(Cpu *c, uint32_t r, uint32_t carry) {
    c->nzcv = (c->nzcv & 0x10000000u) | MKFLAGS(r >> 31, r == 0, carry & 1, 0);
    return r;
}
static inline uint32_t logicnc_a32(Cpu *c, uint32_t r) {
    c->nzcv = (c->nzcv & 0x30000000u) | MKFLAGS(r >> 31, r == 0, 0, 0);
    return r;
}

// Register-specified shifts (the amount is the low byte of a register: 32 and above shift everything out).
static inline uint32_t a32_shift(uint32_t v, int type, uint32_t s) {
    switch (type) {
    case 0: return s >= 32 ? 0 : v << s;
    case 1: return s >= 32 ? 0 : v >> s;
    case 2: return (uint32_t)((int32_t)v >> (s >= 32 ? 31 : s));
    default: return ROR32(v, s & 31);
    }
}
// The same with the shifter's carry out (an amount of 0 keeps the C flag).
static inline uint32_t a32_shift_c(Cpu *c, uint32_t v, int type, uint32_t s, uint32_t *carry) {
    if (s == 0) { *carry = FLAG_C(c); return v; }
    switch (type) {
    case 0: *carry = s > 32 ? 0 : (v >> (32 - s)) & 1; return s >= 32 ? 0 : v << s;
    case 1: *carry = s > 32 ? 0 : (v >> (s - 1)) & 1; return s >= 32 ? 0 : v >> s;
    case 2: *carry = s >= 32 ? v >> 31 : (v >> (s - 1)) & 1; return (uint32_t)((int32_t)v >> (s >= 32 ? 31 : s));
    default: s &= 31; *carry = s ? (v >> (s - 1)) & 1 : v >> 31; return ROR32(v, s);
    }
}

// SSAT / USAT (the Q flag isn't kept: no game reads it back through MRS that we know of)
static inline uint32_t a32_ssat(int32_t v, int bits) {
    int32_t hi = (int32_t)((1u << (bits - 1)) - 1), lo = -hi - 1;
    return (uint32_t)(v > hi ? hi : v < lo ? lo : v);
}
static inline uint32_t a32_usat(int32_t v, int bits) {
    int64_t hi = ((int64_t)1 << bits) - 1;
    return (uint32_t)(v < 0 ? 0 : v > hi ? hi : v);
}

// ---- Advanced SIMD (NEON), tools/lifter32.py. Registers are named by D number: Qn is D(2n) and D(2n+1), which
// sit next to each other in Cpu.v, so a lane index past a D register's end runs into the next one (a Q op is a
// D op with twice the lanes). NV(T, byte offset) is one element of the register file.
#define NV(T, off) (*(T *)((uint8_t *)c->v + (off)))
SI uint64_t nl_get(Cpu *c, int sz, int dreg, int i) {
    const uint8_t *p = (const uint8_t *)c->v + dreg * 8 + (i << sz);
    switch (sz) {
    case 0: return *p;
    case 1: return *(const sa16 *)p;
    case 2: return *(const sa32 *)p;
    default: return *(const sa64 *)p;
    }
}
SI void nl_set(Cpu *c, int sz, int dreg, int i, uint64_t x) {
    uint8_t *p = (uint8_t *)c->v + dreg * 8 + (i << sz);
    switch (sz) {
    case 0: *p = (uint8_t)x; break;
    case 1: *(sa16 *)p = (uint16_t)x; break;
    case 2: *(sa32 *)p = (uint32_t)x; break;
    default: *(sa64 *)p = x; break;
    }
}

// Lane ops simd.h's lop() doesn't have (plain C there); the others go to lop(). LOP_U marks unsigned.
enum { N_ADD = 128, N_SUB, N_MUL, N_MLA, N_MLS, N_MAX, N_MIN, N_CGT, N_CGE, N_CEQ, N_TST, N_MOV, N_DUP, N_CLE,
       N_CLT };
SI uint64_t nop(int op, int sz, uint64_t a, uint64_t b, uint64_t d) {
    int u = op >> 8;
    int64_t sa = lsx(a, sz), sb = lsx(b, sz);
    switch (op & 255) {
    case N_ADD: return a + b;
    case N_SUB: return a - b;
    case N_MUL: return a * b;
    case N_MLA: return d + a * b;
    case N_MLS: return d - a * b;
    case N_MAX: return u ? (a > b ? a : b) : (uint64_t)(sa > sb ? sa : sb);
    case N_MIN: return u ? (a < b ? a : b) : (uint64_t)(sa < sb ? sa : sb);
    case N_CGT: return (u ? a > b : sa > sb) ? ~0ull : 0;
    case N_CGE: return (u ? a >= b : sa >= sb) ? ~0ull : 0;
    case N_CEQ: return (a & lmask(sz)) == (b & lmask(sz)) ? ~0ull : 0;
    case N_TST: return (a & b & lmask(sz)) ? ~0ull : 0;
    case N_MOV: return a;
    case N_DUP: return b;
    case N_CLE: return sa <= sb ? ~0ull : 0;  /* (VCLE / VCLT #0: signed) */
    case N_CLT: return sa < sb ? ~0ull : 0;
    }
    return lop(op, sz, a, b, d);
}
// ne result lanes (size szd) into D register d; a = lane i of n (size szn); b = lane i of m (size szm), or lane
// bidx of m (a scalar), or bimm when m < 0; the accumulator is d's old lane. Every source lane is read before d
// is written (d may be a source).
SI void n_gen(Cpu *c, int op, int sz, int ne, int d, int szd, int n, int szn, int m, int szm, int bidx,
              uint64_t bimm) {
    uint64_t r[16];
    for (int i = 0; i < ne; i++) {
        uint64_t b = m < 0 ? bimm : nl_get(c, szm, m, bidx >= 0 ? bidx : i);
        r[i] = nop(op, sz, nl_get(c, szn, n, i), b, nl_get(c, szd, d, i));
    }
    for (int i = 0; i < ne; i++) nl_set(c, szd, d, i, r[i]);
}
// Pairwise (VPADD / VPMAX / VPMIN, integer, D registers only): lanes of n then m, two at a time.
SI void n_pair(Cpu *c, int op, int sz, int ne, int d, int n, int m) {
    uint64_t r[8];
    for (int i = 0; i < ne; i++) {
        int src = i < ne / 2 ? n : m, j = (i % (ne / 2)) * 2;
        r[i] = nop(op, sz, nl_get(c, sz, src, j), nl_get(c, sz, src, j + 1), 0);
    }
    for (int i = 0; i < ne; i++) nl_set(c, sz, d, i, r[i]);
}
// VPADDL / VPADAL: adjacent lanes of n added into ne lanes twice as wide (acc: onto d's)
SI void n_addlp(Cpu *c, int u, int acc, int sz, int ne, int d, int n) {
    uint64_t r[8];
    for (int i = 0; i < ne; i++) {
        uint64_t x = nl_get(c, sz, n, 2 * i), y = nl_get(c, sz, n, 2 * i + 1);
        r[i] = (u ? x + y : (uint64_t)(lsx(x, sz) + lsx(y, sz))) + (acc ? nl_get(c, sz + 1, d, i) : 0);
    }
    for (int i = 0; i < ne; i++) nl_set(c, sz + 1, d, i, r[i]);
}

// Float lanes (f32 only in AArch32 NEON). NEON arithmetic ignores FPSCR's modes: it always runs with the
// "standard FPSCR value" - flush to zero, default NaN, round to nearest.
enum { NF_ADD, NF_SUB, NF_MUL, NF_ABD, NF_MLA, NF_MLS, NF_FMA, NF_FMS, NF_MAX, NF_MIN, NF_MAXNM, NF_MINNM,
       NF_RECPS, NF_RSQRTS, NF_CEQ, NF_CGE, NF_CGT, NF_ACGE, NF_ACGT, NF_ABS, NF_NEG, NF_RECPE, NF_RSQRTE,
       NF_TOS, NF_TOU, NF_FROMS, NF_FROMU, NF_RINT, NF_CLE, NF_CLT };
#define NF_STD (FPCR_DN | FPCR_FZ)
SI uint32_t nfop(Cpu *c, int op, uint32_t ua, uint32_t ub, uint32_t ud, int imm) {
    float a = fv_s(ua), b = fv_s(ub), d = fv_s(ud);
    switch (op) {
    case NF_ADD: return fb_s(op_s(c, FOP_ADD, a, b, 0));
    case NF_SUB: return fb_s(op_s(c, FOP_SUB, a, b, 0));
    case NF_MUL: return fb_s(op_s(c, FOP_MUL, a, b, 0));
    case NF_ABD: return fb_s(op_s(c, FOP_ABD, a, b, 0));
    case NF_MLA: return fb_s(op_s(c, FOP_ADD, d, op_s(c, FOP_MUL, a, b, 0), 0));
    case NF_MLS: return fb_s(op_s(c, FOP_ADD, d, neg_s(op_s(c, FOP_MUL, a, b, 0)), 0));
    case NF_FMA: return fb_s(op_s(c, FOP_MADD, d, a, b));
    case NF_FMS: return fb_s(op_s(c, FOP_MADD, d, neg_s(a), b));
    case NF_MAX: return fb_s(minmax_s(c, FOP_MAX, fz_s(c, a), fz_s(c, b)));
    case NF_MIN: return fb_s(minmax_s(c, FOP_MIN, fz_s(c, a), fz_s(c, b)));
    case NF_MAXNM: return fb_s(minmax_s(c, FOP_MAXNM, fz_s(c, a), fz_s(c, b)));
    case NF_MINNM: return fb_s(minmax_s(c, FOP_MINNM, fz_s(c, a), fz_s(c, b)));
    // VRECPS / VRSQRTS are AArch32's FPRecipStep / FPRSqrtStep: the product rounded first, then 2 - p or
    // (3 - p) / 2 (AArch64's FRECPS / FRSQRTS are fused: one rounding)
    case NF_RECPS: case NF_RSQRTS: {
        int rs = op == NF_RSQRTS;
        a = fz_s(c, a), b = fz_s(c, b);
        uint32_t x = fb_s(a), y = fb_s(b);
        if (isnan_s(x) || isnan_s(y)) return fb_s(nan2_s(c, a, b));
        if ((isinf_s(x) && iszero_s(y)) || (iszero_s(x) && isinf_s(y))) return rs ? 0x3fc00000u : 0x40000000u;
        float r = op_s(c, FOP_SUB, rs ? 3.0f : 2.0f, op_s(c, FOP_MUL, a, b, 0), 0);
        return fb_s(rs ? fz_s(c, r * 0.5f) : r);  // (halving is exact; a tiny result is flushed)
    }
    case NF_CEQ: a = fz_s(c, a), b = fz_s(c, b); return a == b ? ~0u : 0;
    case NF_CGE: a = fz_s(c, a), b = fz_s(c, b); return a >= b ? ~0u : 0;
    case NF_CGT: a = fz_s(c, a), b = fz_s(c, b); return a > b ? ~0u : 0;
    case NF_ACGE: a = fz_s(c, a), b = fz_s(c, b); return __builtin_fabsf(a) >= __builtin_fabsf(b) ? ~0u : 0;
    case NF_ACGT: a = fz_s(c, a), b = fz_s(c, b); return __builtin_fabsf(a) > __builtin_fabsf(b) ? ~0u : 0;
    case NF_CLE: a = fz_s(c, a), b = fz_s(c, b); return a <= b ? ~0u : 0;
    case NF_CLT: a = fz_s(c, a), b = fz_s(c, b); return a < b ? ~0u : 0;
    case NF_ABS: return ua & 0x7fffffffu;
    case NF_NEG: return ua ^ 0x80000000u;
    case NF_RECPE: return fb_s(recpe_s(c, a));
    case NF_RSQRTE: return fb_s(rsqrte_s(c, a));
    case NF_TOS: return (uint32_t)toint_s(c, a, 3, imm, 32, 0);
    case NF_TOU: return (uint32_t)toint_s(c, a, 3, imm, 32, 1);
    case NF_FROMS: return fb_s(fromint_s(c, (uint64_t)(int64_t)(int32_t)ua, 64, 0, imm));
    case NF_FROMU: return fb_s(fromint_s(c, (uint64_t)ua, 64, 1, imm));
    case NF_RINT: return fb_s(frint_s(c, a, imm));
    }
    return 0;
}
// ne f32 lanes: d[i] = op(n[i], m[i] or m[bidx], d[i]); imm: fixed-point bits / rounding mode.
SI void nf_gen(Cpu *c, int op, int ne, int d, int n, int m, int bidx, int imm) {
    uint32_t r[4];
    uint64_t f = c->fpcr;
    c->fpcr = NF_STD;
    for (int i = 0; i < ne; i++) {
        uint32_t b = m < 0 ? 0 : (uint32_t)nl_get(c, 2, m, bidx >= 0 ? bidx : i);
        r[i] = nfop(c, op, (uint32_t)nl_get(c, 2, n, i), b, (uint32_t)nl_get(c, 2, d, i), imm);
    }
    c->fpcr = f;
    for (int i = 0; i < ne; i++) nl_set(c, 2, d, i, r[i]);
}
// VPADD / VPMAX / VPMIN (f32, D registers): d = {op(n0, n1), op(m0, m1)}
SI void nf_pair(Cpu *c, int op, int d, int n, int m) {
    uint64_t f = c->fpcr;
    c->fpcr = NF_STD;
    uint32_t r0 = nfop(c, op, (uint32_t)nl_get(c, 2, n, 0), (uint32_t)nl_get(c, 2, n, 1), 0, 0);
    uint32_t r1 = nfop(c, op, (uint32_t)nl_get(c, 2, m, 0), (uint32_t)nl_get(c, 2, m, 1), 0, 0);
    c->fpcr = f;
    nl_set(c, 2, d, 0, r0);
    nl_set(c, 2, d, 1, r1);
}
// VZIP / VUZP / VTRN (op 0 / 1 / 2) on nb bytes (8: D, 16: Q) of registers d and m; both are written.
SI void n_perm(Cpu *c, int op, int sz, int nb, int d, int m) {
    int ne = nb >> sz;
    uint64_t x[16], y[16], rx[16], ry[16];
    for (int i = 0; i < ne; i++) x[i] = nl_get(c, sz, d, i), y[i] = nl_get(c, sz, m, i);
    for (int i = 0; i < ne; i++) {
        if (op == 0) {  // zip: d = x0 y0 x1 y1 ... (the lower halves), m = the same of the upper halves
            rx[i] = i & 1 ? y[i / 2] : x[i / 2];
            ry[i] = i & 1 ? y[ne / 2 + i / 2] : x[ne / 2 + i / 2];
        } else if (op == 1) {  // unzip: d = the even lanes of x:y, m = the odd ones
            int k = 2 * i;
            rx[i] = k < ne ? x[k] : y[k - ne];
            ry[i] = k + 1 < ne ? x[k + 1] : y[k + 1 - ne];
        } else {  // transpose: d = x0 y0 x2 y2 ..., m = x1 y1 x3 y3 ...
            rx[i] = i & 1 ? y[i - 1] : x[i];
            ry[i] = i & 1 ? y[i] : x[i + 1];
        }
    }
    for (int i = 0; i < ne; i++) nl_set(c, sz, d, i, rx[i]), nl_set(c, sz, m, i, ry[i]);
}
// VTBL / VTBX: the table is len D registers from n, the indices are m's bytes; past the table: 0 (VTBL) or kept
SI void n_tbl(Cpu *c, int len, int x, int d, int n, int m) {
    uint8_t t[32], r[8];
    for (int i = 0; i < len * 8; i++) t[i] = (uint8_t)nl_get(c, 0, n, i);
    for (int i = 0; i < 8; i++) {
        uint8_t k = (uint8_t)nl_get(c, 0, m, i);
        r[i] = k < len * 8 ? t[k] : x ? (uint8_t)nl_get(c, 0, d, i) : 0;
    }
    for (int i = 0; i < 8; i++) nl_set(c, 0, d, i, r[i]);
}
// Byte permutes (VREV, VEXT, VDUP scalar): result byte i of nb = byte p[i] of n:m (p[i] >= nb: from m).
SI void n_bperm(Cpu *c, int nb, int d, int n, int m, const uint8_t *p) {
    uint8_t s[32], r[16];
    for (int i = 0; i < nb; i++) s[i] = (uint8_t)nl_get(c, 0, n, i), s[nb + i] = (uint8_t)nl_get(c, 0, m, i);
    for (int i = 0; i < nb; i++) r[i] = s[p[i]];
    for (int i = 0; i < nb; i++) nl_set(c, 0, d, i, r[i]);
}
