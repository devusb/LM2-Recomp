"""Differential test for tools/lifter32.py: lifted C vs Unicorn (ARM, AArch32), one instruction at a time.

Picks distinct instruction words reachable from a 32-bit module's function starts, runs each from a few random
register / flag states in Unicorn and in the lifted C, and compares r0-r14, the flags, the next pc and a memory
buffer the registers point into.

Usage: test_lift32.py <nso> [count] [seed]    (a 32-bit module from the player's own extracted game files)
"""
import os
import random
import struct
import subprocess
import sys
import zlib

import unicorn as uc
from unicorn import arm_const as A

from lifter import Unsupported, bits
from lifter32 import Lifter32
from nso import Nso, R_ARM_RELATIVE

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GMEM_SIZE = 0x40000  # (GMEM, the scratch buffer's guest address, is set past the image in main())
SPECIAL = [0, 1, 2, 31, 32, 33, 0xFF, 0xFFFF, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF, 0xFFFFFFFE, 0x3F800000]

HARNESS = r'''
#include <stdio.h>
#include <stdlib.h>
static unsigned char *g_mem;  /* the guest image at 0, then the scratch buffer at GMEM */
#define GMEM 0x%xu
#define GUEST32_BASE ((uint64_t)(uintptr_t)g_mem)
#include "a32.h"
#define NREC 83
uint64_t rt_ticks(void) { return 0; }
void rt_svc(Cpu *c, uint32_t imm, uint64_t pc) { (void)c; (void)imm; (void)pc; abort(); }
void rt_brk(Cpu *c, uint32_t imm, uint64_t pc) { (void)c; (void)imm; (void)pc; abort(); }
void rt_udf(Cpu *c, uint64_t pc) { (void)c; (void)pc; abort(); }
%s
int main(int argc, char **argv) {
    FILE *f = fopen(argv[1], "rb"), *o = fopen(argv[2], "wb");
    unsigned char *init = malloc(%d);
    g_mem = malloc(GMEM + %d);
    fread(g_mem, 1, GMEM, f);
    fread(init, 1, %d, f);
    uint32_t rec[NREC];
    while (fread(rec, 4, NREC, f) == NREC) {  /* test index, pc, r0-r14, nzcv, d0-d31, fpscr */
        static Cpu cpu; Cpu *c = &cpu;
        memset(c, 0, sizeof *c);
        for (int i = 0; i < 15; i++) c->x[i] = rec[2 + i];
        c->nzcv = rec[17];
        memcpy(c->v, &rec[18], 256);
        c->fpcr = rec[82] & 0x07c00000u;
        c->fpsr = rec[82] & 0xf800009fu;
        c->excl_addr = ~0ull;
        memcpy(g_mem + GMEM, init, %d);
        uint32_t pc = run(rec[0], c, rec[1]);
        uint32_t out[NREC];
        for (int i = 0; i < 15; i++) out[i] = (uint32_t)c->x[i];
        out[15] = pc; out[16] = (uint32_t)c->nzcv;
        uint32_t h = ~0u;  /* CRC-32, as Python's zlib.crc32 */
        for (int i = 0; i < %d; i++) {
            h ^= g_mem[GMEM + i];
            for (int b = 0; b < 8; b++) h = (h >> 1) ^ (0xEDB88320u & -(h & 1));
        }
        out[17] = ~h;
        memcpy(&out[18], c->v, 256);
        out[82] = (uint32_t)((c->fpcr | c->fpsr) & 0xf7c00000u);  /* (cumulative exception flags not kept) */
        fwrite(out, 4, NREC, o);
    }
    fclose(o);
    return 0;
}
'''


def test_body(ins, pc):
    """C running one lifted instruction and returning the next pc."""
    nxt = f'0x{pc + 4:x}u'
    k = ins.kind
    if k == 'op':
        return f'{ins.code} return {nxt};'
    if k == 'b':
        return f'return 0x{ins.target:x}u;'
    if k == 'bcond':
        return f'return ({ins.cond}) ? 0x{ins.target:x}u : {nxt};'
    if k == 'bl':
        body = f'c->x[14] = {nxt}; return 0x{ins.target & ~1:x}u;'
    elif k == 'blr':
        body = f'{ins.code} c->x[14] = {nxt}; return (uint32_t)c->pc & ~1u;'
    elif k == 'ret' and not ins.code:
        body = 'return (uint32_t)c->x[14] & ~1u;'
    else:  # br, or a ret that loads pc
        body = f'{ins.code} return (uint32_t)c->pc & ~1u;'
    if ins.pred:
        return f'if (!({ins.pred})) return {nxt}; {body}'
    return body


def skip(w, ins):
    if ins.kind == 'trap' or 'rt_svc' in ins.code or 'rt_ticks' in ins.code or 'tpidr' in ins.code:
        return True
    if (w & 0x0FF00F10) == 0x0EF00A10 and bits(w, 16, 4) != 1:  # VMRS of the ID registers (host-specific)
        return True
    if (w & 0x0FF00F10) == 0x0EE00A10 and bits(w, 16, 4) != 1:  # VMSR FPEXC
        return True
    if (w & 0x0F900FF0) == 0x01800F90 and bits(w, 8, 2) == 3 and not bits(w, 20, 1):  # STREX* (monitor state)
        return True
    if 'stx' in ins.code or 'fence' in ins.code or 'pld' in ins.code or 'hint' in ins.code:
        return True
    return False


def is_fp(w):
    """VFP: coprocessor 10 / 11 encodings, and ARMv8's unconditional ones (VSEL, VMAXNM, VRINT*, VCVT*)."""
    return bits(w, 9, 3) == 0b101 and bits(w, 25, 3) in (0b110, 0b111)


def is_neon(w):
    return w >> 25 == 0b1111001 or (w >> 24 == 0xF4 and not bits(w, 20, 1))


def reachable(n):
    lo, hi = n.text[0], n.text[0] + n.text[1]
    words = struct.unpack(f'<{(hi - lo) // 4}I', bytes(n.image[lo:hi]))
    L = Lifter32(0)
    starts = {v for name, info, sh, v, sz in n.syms if sh and info & 0xF == 2 and not v & 1}
    starts |= {a for off, t, s, a in n.relocs if t == R_ARM_RELATIVE and lo <= a < hi and not a & 3}
    seen, work = {}, list(starts)
    while work:
        a = work.pop()
        while lo <= a < hi and a not in seen:
            try:
                ins = L.lift(words[a // 4], a)
            except Unsupported:
                seen[a] = None
                a += 4
                continue
            seen[a] = ins
            if ins.kind in ('b', 'bcond', 'bl') and not ins.target & 3 and lo <= ins.target < hi:
                work.append(ins.target)
            if ins.kind in ('b', 'br', 'ret', 'trap') and ins.pred is None:
                break
            a += 4
    return words, seen


def main():
    path = sys.argv[1]
    count = int(sys.argv[2]) if len(sys.argv) > 2 else 4000
    only = os.environ.get('LIFT32_ONLY')  # (LIFT32_ONLY=fp / neon: only VFP / only NEON instructions)
    r = random.Random(int(sys.argv[3]) if len(sys.argv) > 3 else 1)
    n = Nso(path)
    if not n.is32:
        sys.exit(f'{path}: not a 32-bit module')
    words, seen = reachable(n)
    addrs = [a for a, ins in seen.items() if ins is not None]
    r.shuffle(addrs)
    picks, used = [], set()
    for a in addrs:
        w, ins = words[a // 4], seen[a]
        if w in used or skip(w, ins):
            continue
        if only == 'fp' and not is_fp(w) or only == 'neon' and not is_neon(w):
            continue
        used.add(w)
        picks.append((w, a, test_body(ins, a)))
        if len(picks) >= count:
            break

    mu = uc.Uc(uc.UC_ARCH_ARM, uc.UC_MODE_ARM)
    mu.ctl_set_cpu_model(A.UC_CPU_ARM_MAX)
    mu.reg_write(A.UC_ARM_REG_C1_C0_2, mu.reg_read(A.UC_ARM_REG_C1_C0_2) | (0xF << 20))  # CPACR: cp10 / cp11 on
    mu.reg_write(A.UC_ARM_REG_FPEXC, 0x40000000)  # FPEXC.EN
    global GMEM, GMEM_MID
    GMEM = (len(n.image) + 0xFFFF) & ~0xFFFF
    GMEM_MID = GMEM + 0x20000
    image = bytes(n.image) + bytes(GMEM - len(n.image))
    mu.mem_map(0, GMEM, uc.UC_PROT_READ | uc.UC_PROT_EXEC)  # (read-only: a store into it is skipped, not kept)
    mu.mem_write(0, image)
    mu.mem_map(GMEM, GMEM_SIZE)
    init = bytes(r.getrandbits(8) for _ in range(4096)) * (GMEM_SIZE // 4096)

    def rand_reg():
        k = r.random()
        if k < 0.5:
            return GMEM_MID + r.randrange(-0x100, 0x100, 4)
        if k < 0.7:
            return r.choice(SPECIAL)
        if k < 0.85:
            return r.getrandbits(6)
        return r.getrandbits(32)

    def rand_d():
        k = r.random()
        if k < 0.35:
            return struct.unpack('<Q', struct.pack('<2f', r.uniform(-100, 100), r.uniform(-1e4, 1e4)))[0]
        if k < 0.6:
            return struct.unpack('<Q', struct.pack('<d', r.uniform(-1e6, 1e6)))[0]
        if k < 0.8:  # special singles / doubles: zeros, infinities, NaNs (quiet and signalling), denormals, 1.0
            sp = [0, 0x80000000, 0x7F800000, 0xFF800000, 0x7FC00000, 0x7F800001, 0x00000001, 0x80400000, 0x3F800000,
                  0x4F000000, 0xCF000000]
            dp = [0, 1 << 63, 0x7FF0000000000000, 0x7FF8000000000000, 0x7FF0000000000001, 1, 0x3FF0000000000000,
                  0x41E0000000000000, 0xC1E0000000000000, 0x0008000000000000]
            return r.choice(dp) if r.random() < 0.5 else r.choice(sp) | (r.choice(sp) << 32)
        return r.getrandbits(64)

    cases, expect = [], []
    for k, (w, pc, body) in enumerate(picks):
        for _ in range(4):
            regs = [rand_reg() for _ in range(15)]
            regs[13] = GMEM_MID + r.randrange(-0x80, 0x80, 8)
            nzcv = r.getrandbits(4) << 28
            dregs = [rand_d() for _ in range(32)]
            k_ = r.random()
            fpscr = (r.getrandbits(4) << 28) | (0 if k_ < 0.6 else r.choice([1 << 24, 1 << 25, 3 << 24, 1 << 22,
                                                                         2 << 22, 3 << 22, (1 << 24) | (2 << 22)]))
            mu.mem_write(GMEM, init)
            for i in range(13):
                mu.reg_write(A.UC_ARM_REG_R0 + i, regs[i])
            mu.reg_write(A.UC_ARM_REG_SP, regs[13])
            mu.reg_write(A.UC_ARM_REG_LR, regs[14])
            cpsr = mu.reg_read(A.UC_ARM_REG_CPSR)
            mu.reg_write(A.UC_ARM_REG_CPSR, (cpsr & 0x0FFFFFDF) | nzcv)  # ARM state, these flags
            for i in range(32):
                mu.reg_write(A.UC_ARM_REG_D0 + i, dregs[i])
            mu.reg_write(A.UC_ARM_REG_FPSCR, fpscr)
            try:
                mu.emu_start(pc, 0xFFFFFFF0, count=1)
            except uc.UcError:
                continue
            out = [mu.reg_read(A.UC_ARM_REG_R0 + i) for i in range(13)]
            out += [mu.reg_read(A.UC_ARM_REG_SP), mu.reg_read(A.UC_ARM_REG_LR)]
            out += [mu.reg_read(A.UC_ARM_REG_PC) & ~1, mu.reg_read(A.UC_ARM_REG_CPSR) & 0xF0000000]
            out.append(zlib.crc32(bytes(mu.mem_read(GMEM, GMEM_SIZE))))
            for i in range(32):
                dv = mu.reg_read(A.UC_ARM_REG_D0 + i)
                out += [dv & 0xFFFFFFFF, dv >> 32]
            out.append(mu.reg_read(A.UC_ARM_REG_FPSCR) & 0xF7C00000)
            cases.append((k, pc, regs, nzcv, dregs, fpscr))
            expect.append(out)

    work = os.path.join(ROOT, 'build', 'test_lift32')
    os.makedirs(work, exist_ok=True)
    fns = '\n'.join(f'static uint32_t t{k}(Cpu *c) {{ {body} }} /* {w:08x} @ {pc:x} */'
                    for k, (w, pc, body) in enumerate(picks))
    table = 'static uint32_t (*const tests[])(Cpu *) = {' + ','.join(f't{k}' for k in range(len(picks))) + '};\n'
    run = 'static uint32_t run(uint32_t k, Cpu *c, uint32_t pc) { (void)pc; return tests[k](c); }'
    src = HARNESS % (GMEM, fns + '\n' + table + run, GMEM_SIZE, GMEM_SIZE, GMEM_SIZE, GMEM_SIZE, GMEM_SIZE)
    with open(os.path.join(work, 'tests.c'), 'w') as f:
        f.write(src)
    exe = os.path.join(work, 'harness.exe' if os.name == 'nt' else 'harness')
    subprocess.check_call(['clang', '-O1', '-w', '-fno-strict-aliasing', '-I', os.path.join(ROOT, 'runtime'),
                           '-o', exe, os.path.join(work, 'tests.c')])
    with open(os.path.join(work, 'cases.bin'), 'wb') as f:
        f.write(image)
        f.write(init)
        for k, pc, regs, nzcv, dregs, fpscr in cases:
            f.write(struct.pack('<18I', k, pc, *regs, nzcv))
            f.write(struct.pack('<32QI', *dregs, fpscr))
    subprocess.check_call([exe, os.path.join(work, 'cases.bin'), os.path.join(work, 'out.bin')])
    data = open(os.path.join(work, 'out.bin'), 'rb').read()
    got = [list(struct.unpack_from('<83I', data, i * 332)) for i in range(len(data) // 332)]

    names = [f'r{i}' for i in range(13)] + ['sp', 'lr', 'pc', 'nzcv', 'mem']
    names += [f's{i}' for i in range(64)] + ['fpscr']
    bad = {}
    for (k, pc, regs, nzcv, dregs, fpscr), e, g in zip(cases, expect, got):
        if e != g:
            diff = [f'{names[i]} {e[i]:#x}/{g[i]:#x}' for i in range(83) if e[i] != g[i]]
            diff.append(f'(fpscr in {fpscr:#x})')
            bad.setdefault(picks[k][0], (pc, diff))
    print(f'{len(picks)} instructions, {len(cases)} cases, {len(bad)} instructions differ (unicorn/lifted)')
    for w, (pc, diff) in list(bad.items())[:40]:
        print(f'  {w:08x} @ {pc:#x}: {", ".join(diff)}')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
