"""Generate C for a whole NSO module.

Usage: gen.py <name> <nso> <base> <outdir> [--hle hle_symbols.txt] [--simd asm|c] [--dyn-base] [--new-chunk-bounds]

--simd: FP/SIMD/CRC32 as AArch64 inline asm (default on arm64 hosts) or portable C (default elsewhere).
--new-chunk-bounds: cut the files by size and save those cuts to tools/chunk_bounds.py (every file compiles once).
"""
import argparse
import bisect
import os
import platform
import re
import struct
import sys
import time
from collections import Counter

import unicorn as uc
from unicorn import arm64_const as A

from analyze import eh_frame_functions, landing_pads
import chunk_bounds
import lifter
from lifter import CANON, Insn, Lifter, Unsupported, bits, emit_asm_batch, gaddr, hx, sext
from nso import Nso, R_AARCH64_RELATIVE, R_ARM_RELATIVE
from lifter32 import Lifter32

SCRATCH_MEM = 0x7300000000


def sext26(w):
    v = w & 0x03FFFFFF
    return v - 0x04000000 if v & 0x02000000 else v


def fname(a):
    return f'f_{a:x}'


def sanitize(sym):
    return 'hle_' + re.sub(r'[^A-Za-z0-9_]', '_', sym)


class Module:
    def __init__(self, name, path, base, simd='asm'):
        self.name = name
        self.nso = Nso(path)
        self.base = base
        n = self.nso
        self.lo = base + n.text[0]
        self.hi = base + n.text[0] + n.text[1]
        self.words = struct.unpack(f'<{n.text[1] // 4}I', bytes(n.image[n.text[0]:n.text[0] + n.text[1]]))
        # A 32-bit (AArch32) module: tools/lifter32.py, r14 the link register, its own function and table rules
        self.is32 = n.is32
        self.lifter = Lifter32(base) if self.is32 else Lifter(base, simd)
        self.link = 14 if self.is32 else 30
        self.cache = {}
        self.data_words = set()  # (32-bit: switch table words inside a function, never lifted)
        self.stats = Counter()
        self.mu = None

    def in_text(self, a):
        return self.lo <= a < self.hi and a % 4 == 0

    def word(self, a):
        return self.words[(a - self.lo) // 4]

    def lift(self, a):
        ins = self.cache.get(a)
        if ins is None:
            try:
                ins = self.lifter.lift(self.word(a), a)
            except Unsupported as e:
                self.stats['unsupported'] += 1
                ins = Insn('trap', f'rt_udf(c, {gaddr(a)}); /* {e} */')
            self.cache[a] = ins
        return ins

    def boundaries(self):
        n, b = self.nso, self.base
        starts = set()
        if not self.is32:  # (32-bit modules unwind with .ARM.exidx, not .eh_frame: not read yet)
            for a in eh_frame_functions(n):
                starts.add(b + a)
        for name, info, shndx, value, size in n.syms:
            if shndx and (info & 0xF) == 2:
                starts.add(b + value)
        for off, typ, sym, add in n.relocs:
            if typ == (R_ARM_RELATIVE if self.is32 else R_AARCH64_RELATIVE):
                starts.add(b + add)  # (a Thumb function's odd address isn't in_text: Thumb isn't lifted yet)
        starts = sorted(a for a in starts if self.in_text(a))
        return starts

    # ------------------------------------------------------------ jump tables

    def emu(self):
        if self.mu is None:
            mu = uc.Uc(uc.UC_ARCH_ARM64, uc.UC_MODE_ARM)
            n = self.nso
            mu.mem_map(self.base, len(n.image))
            mu.mem_write(self.base, bytes(n.image))
            mu.mem_map(SCRATCH_MEM, 0x100000)
            mu.reg_write(A.UC_ARM64_REG_CPACR_EL1, 0x300000)
            self.mu = mu
        return self.mu

    def jump_table(self, br_pc, entry, end):
        """Resolve `br xN` targets from a bounds-checked jump table, or None."""
        if self.is32:
            return self._jump_table32(br_pc, entry, end)
        r = self._jump_table_fallthrough(br_pc, entry, end)
        if r is None:
            r = self._jump_table_taken(br_pc, entry, end)
        if r is None:
            r = self._jump_table_masked(br_pc, entry, end)
        return r

    def _jump_table32(self, br_pc, entry, end):
        """clang's A32 switch: `cmp rI, #N ; bhi default ; ... ; add rB, pc, #k ; ldr rO, [rB, rI, lsl #2] ;
        add pc, rB, rO`, then the table right after the `add pc`: N + 1 words, each a case's offset from the table's
        start. The setup instructions may be scheduled apart, with others in between. Returns the targets, and marks
        the table's words as data (scan / emit_function skip them)."""
        w = self.word(br_pc)
        if (w & 0xFFF0FFF0) != 0xE080F000:
            return None
        rb, ro = bits(w, 16, 4), bits(w, 0, 4)
        base = br_pc + 4
        ri = None
        for a in range(br_pc - 4, max(entry, br_pc - 4 * 24) - 4, -4):  # back to the setup (straight-line code only)
            aw = self.word(a)
            if ri is None and (aw & 0xFFFFFFF0) == (0xE7900100 | rb << 16 | ro << 12):  # ldr rO, [rB, rI, lsl #2]
                ri = bits(aw, 0, 4)
                continue
            if (aw & 0xFFFFF000) == (0xE28F0000 | rb << 12) and not bits(aw, 8, 4):  # add rB, pc, #k
                if a + 8 + bits(aw, 0, 8) != base:
                    return None
                break
            if self.lift(a).kind != 'op':
                break
        if ri is None:
            return None
        count = None
        for a in range(br_pc - 12, max(entry, br_pc - 4 * 24) - 4, -4):  # the bound: cmp rI, #N then bhi / bhs
            cw, bw = self.word(a), self.word(a + 4)
            if (cw & 0xFFFFF000) == (0xE3500000 | ri << 16) and not bits(cw, 8, 4) and                     (bw & 0xFF000000) in (0x8A000000, 0x2A000000):
                count = bits(cw, 0, 8) + (1 if bw >> 24 == 0x8A else 0)
                break
        targets = []
        if count:
            if count > 4096:
                return None
            for i in range(count):
                off = self.word(base + 4 * i) if self.in_text(base + 4 * i) else None
                if off is None:
                    return None
                t = (base + sext(off, 32)) & 0xFFFFFFFF
                if not (entry <= t < end) or t % 4:
                    return None
                targets.append(t)
        else:
            # The bound is on another register (`lsr r1, r0, #1 ; cmp r1, #N`): the table ends at its first word that
            # isn't a case's offset (code: an ARM instruction word is no small offset), or where the nearest case
            # after it starts (clang lays the cases out after the table)
            first_after = end
            count = 0
            while base + 4 * count < first_after and count < 4096 and self.in_text(base + 4 * count):
                t = (base + sext(self.word(base + 4 * count), 32)) & 0xFFFFFFFF
                if not (entry <= t < end) or t % 4:
                    break
                if t >= base:
                    first_after = min(first_after, t)
                targets.append(t)
                count += 1
            if count < 2:
                return None
        self.data_words.update(range(base, base + 4 * count, 4))
        return sorted(set(targets))

    def _jump_table_masked(self, br_pc, entry, end):
        """Form: and idx, x, #(2^k - 1) ; <address math> ; br - no bounds check, the mask is the bound (DKCR's
        newer compiler: an unrolled hash tail, `and x12, x2, #0xf` picking one of 16 entries)."""
        s = br_pc
        while s - 4 >= entry and br_pc - (s - 4) <= 4 * 16 and self.lift(s - 4).kind in ('op', 'asm'):
            s -= 4
        for a in range(br_pc - 4, s - 4, -4):
            w = self.word(a)
            if (w & 0x7F800000) != 0x12000000 or bits(w, 16, 6):  # AND (imm), immr = 0: a low mask
                continue
            sf, n, imms = bits(w, 31, 1), bits(w, 22, 1), bits(w, 10, 6)
            if n != sf or (not sf and imms >= 31) or imms >= 12:  # (up to 4096 entries)
                continue
            return self._emulate_table(br_pc, entry, end, s, w & 31, 1 << (imms + 1), a + 4)
        return None

    def _index_regs(self, start, at, idx):
        """The index register plus registers holding the same value in start..at: sources it was
        copied/masked from, and copies of those (the table lookup sometimes recomputes the index
        from another copy after the bounds check)."""
        def copy_src(w):
            if (w & 0x7F800000) == 0x12000000:  # AND (imm)
                return bits(w, 5, 5)
            if (w & 0x7FE0FFE0) == 0x2A0003E0:  # MOV (ORR with zr)
                return bits(w, 16, 5)
            if (w & 0x7F800000) in (0x53000000, 0x13000000):  # UBFM/SBFM (uxtb, uxth, sxtw...)
                return bits(w, 5, 5)
            return None
        regs = {idx}
        changed = True
        while changed:
            changed = False
            for a in range(start, at, 4):
                w = self.word(a)
                rd, src = w & 31, copy_src(w)
                if src is None or src >= 31 or rd >= 31:
                    continue
                for x, y in ((rd, src), (src, rd)):
                    if x in regs and y not in regs:
                        regs.add(y)
                        changed = True
        return sorted(regs)

    def _set_index(self, mu, regs, i):
        for r in regs:
            mu.reg_write(A.UC_ARM64_REG_X0 + r if r < 29 else A.UC_ARM64_REG_X29, i)

    def _emulate_table(self, br_pc, entry, end, start, idx, count, set_at):
        """Run start..br for each index value (set at address set_at), collect targets."""
        mu = self.emu()
        rn = bits(self.word(br_pc), 5, 5)

        def step_to(frm, to):
            pc = frm
            for _ in range(64):
                if pc == to:
                    return True
                mu.emu_start(pc, 0, count=1)
                pc = mu.reg_read(A.UC_ARM64_REG_PC)
            return False

        targets = []
        try:
            for i in range(count):
                for r in range(29):
                    mu.reg_write(A.UC_ARM64_REG_X0 + r, SCRATCH_MEM + 0x80000)
                mu.reg_write(A.UC_ARM64_REG_SP, SCRATCH_MEM + 0x80000)
                a2 = entry
                while a2 < start:
                    w2 = self.word(a2)
                    if (w2 & 0x1F000000) == 0x10000000 or (w2 & 0xFF800000) == 0x91000000:
                        mu.emu_start(a2, 0, count=1)
                    a2 += 4
                if set_at != start and not step_to(start, set_at):
                    return None
                self._set_index(mu, [idx], i)
                if not step_to(set_at, br_pc):
                    return None
                t = mu.reg_read(A.UC_ARM64_REG_X0 + rn if rn < 29 else
                                (A.UC_ARM64_REG_X29 if rn == 29 else A.UC_ARM64_REG_X30))
                if not (entry <= t < end) or t % 4:
                    return None
                targets.append(t)
        except uc.UcError:
            return None
        return sorted(set(targets))

    def _jump_table_taken(self, br_pc, entry, end):
        """Form: cmp idx, #N ; b.ls/b.lo table ... table: <address math> ; br"""
        # start of the block holding the br
        s = br_pc
        while s - 4 >= entry and br_pc - (s - 4) <= 4 * 12 and self.lift(s - 4).kind in ('op', 'asm'):
            s -= 4
        for g in range(entry, end, 4):
            w = self.word(g)
            if (w & 0xFF000010) != 0x54000000 or bits(w, 0, 4) not in (9, 3):
                continue
            t = g + sext(bits(w, 5, 19), 19) * 4
            if t != s:
                continue
            cw = self.word(g - 4) if g - 4 >= entry else 0
            if (cw & 0x7F80001F) != 0x7100001F or bits(cw, 22, 1):
                continue
            limit = bits(cw, 10, 12)
            count = limit + 1 if bits(w, 0, 4) == 9 else limit
            if count <= 0 or count > 4096:
                continue
            return self._emulate_table(br_pc, entry, end, s, bits(cw, 5, 5), count, s)
        return None

    def _jump_table_fallthrough(self, br_pc, entry, end):
        rn = bits(self.word(br_pc), 5, 5)
        # find the guarding b.hi / b.hs and its cmp, scanning backwards
        a = br_pc - 4
        guard = cmp = None
        while a >= entry and br_pc - a <= 4 * 16:
            w = self.word(a)
            if (w & 0xFF000010) == 0x54000000 and bits(w, 0, 4) in (8, 2):
                guard = a
                break
            if self.lift(a).kind in ('b', 'bl', 'blr', 'br', 'ret', 'trap'):
                return None
            a -= 4
        if guard is None:
            return None
        a = guard - 4
        while a >= entry and guard - a <= 4 * 8:
            w = self.word(a)
            # SUBS (imm) with Rd = zr, i.e. CMP #imm
            if (w & 0x7F80001F) == 0x7100001F:
                cmp = a
                break
            if self.lift(a).kind != 'op':
                return None
            a -= 4
        if cmp is None:
            return None
        w = self.word(cmp)
        if bits(w, 22, 1):
            return None
        limit = bits(w, 10, 12)
        count = limit + 1 if bits(self.word(guard), 0, 4) == 8 else limit
        if count <= 0 or count > 4096:
            return None
        idx = bits(w, 5, 5)
        # window start: back from cmp to the first control-flow instruction
        start = cmp
        while start - 4 >= entry and cmp - (start - 4) <= 4 * 12 and self.lift(start - 4).kind in ('op', 'asm'):
            start -= 4
        idx_regs = self._index_regs(start, cmp, idx)
        mu = self.emu()
        targets = []

        def step_to(frm, to):
            # single-step: Unicorn's `until` is unreliable mid translation-block
            pc = frm
            for _ in range(64):
                if pc == to:
                    return True
                mu.emu_start(pc, 0, count=1)
                pc = mu.reg_read(A.UC_ARM64_REG_PC)
            return False

        try:
            for i in range(count):
                for r in range(29):
                    mu.reg_write(A.UC_ARM64_REG_X0 + r, SCRATCH_MEM + 0x80000)
                mu.reg_write(A.UC_ARM64_REG_SP, SCRATCH_MEM + 0x80000)
                # replay address materialization (ADRP/ADR/ADD-imm) from the function entry, so table
                # bases computed before loops or branches are known
                a2 = entry
                while a2 < start:
                    w2 = self.word(a2)
                    if (w2 & 0x1F000000) == 0x10000000 or (w2 & 0xFF800000) == 0x91000000:
                        mu.emu_start(a2, 0, count=1)
                    a2 += 4
                if not step_to(start, cmp):
                    return None
                self._set_index(mu, idx_regs, i)
                if not step_to(cmp, br_pc):
                    return None
                t = mu.reg_read(A.UC_ARM64_REG_X0 + rn if rn < 29 else
                                (A.UC_ARM64_REG_X29 if rn == 29 else A.UC_ARM64_REG_X30))
                if not (entry <= t < end) or t % 4:
                    return None
                targets.append(t)
        except uc.UcError:
            return None
        return sorted(set(targets))

    # ------------------------------------------------------------ functions

    def computed_target(self, br_pc, entry):
        """True if the br register comes from address arithmetic (a table) rather than a load."""
        if self.is32:
            w = self.word(br_pc)
            if (w & 0xFFF0FFF0) == 0xE080F000:  # (an `add pc, rB, rO` whose table wasn't read: a jump within the function)
                return True
            if (w & 0xFFFFFFF0) == 0xE12FFF10:  # bx rN with rN from an ADR just before (compiler-rt's __udivsi3 enters
                rn = w & 15                     # its unrolled loop at `adr ip, end ; sub ip, ip, r3, lsl #2 ; ... ; bx ip`)
                for a in range(br_pc - 4, max(entry, br_pc - 4 * 8) - 4, -4):
                    aw = self.word(a)
                    if (aw & 0xFFFFF000) == (0xE28F0000 | rn << 12):
                        return True
                    if self.lift(a).kind != 'op':
                        return False
            return False
        rn = bits(self.word(br_pc), 5, 5)
        a = br_pc - 4
        while a >= entry and br_pc - a <= 4 * 16:
            w = self.word(a)
            if self.lift(a).kind not in ('op', 'asm'):
                return False
            if (w & 31) == rn:
                if (w & 0x1F000000) == 0x0B000000:  # ADD/SUB (shifted or extended register)
                    return True
                if (w & 0x9F000000) == 0x10000000:  # ADR
                    return True
                return False
            a -= 4
        return False

    def scan(self, entry, end):
        """Collect labels and external entries referenced by a function."""
        labels, ext, tables = {entry}, set(), {}
        terminated = False
        for a in range(entry, end, 4):
            if a in self.data_words:
                continue
            ins = self.lift(a)
            if ins.kind in ('b', 'bcond'):
                t = ins.target
                if entry <= t < end:
                    labels.add(t)
                elif self.in_text(t):
                    ext.add(t)
            elif ins.kind == 'bl':
                if self.in_text(ins.target):
                    ext.add(ins.target)
            elif ins.kind == 'br':
                jt = self.jump_table(a, entry, end)
                if jt:
                    tables[a] = jt
                    labels.update(jt)
                    self.stats['jumptables'] += 1
                elif self.computed_target(a, entry):
                    # unresolved table jump: allow jumping to any instruction of the function
                    tables[a] = 'all'
                    self.stats['br_all_labels'] += 1
                else:
                    self.stats['br_dispatch'] += 1
            terminated = ins.kind in ('b', 'br', 'ret', 'trap') and getattr(ins, 'pred', None) is None
        if not terminated and end < self.hi:
            ext.add(end)
        return labels, ext, tables

    def render_single(self, ins, a, jump, refs):
        """C for one lifted instruction (no batching); used for patch variants and 32-bit control transfers."""
        pred = getattr(ins, 'pred', None)
        if pred or (self.is32 and ins.code and ins.kind in ('bl', 'blr', 'br', 'ret')):
            # (32-bit: the statements before the transfer - pop's loads, blx's target - then it, all under its condition)
            ins.pred, code = None, ins.code
            ins.code = ''
            try:
                body = ' '.join(([code] if code else []) + self.render_single(ins, a, jump, refs))
            finally:
                ins.pred, ins.code = pred, code
            return [f'if ({pred}) {{ {body} }}' if pred else body]
        k = ins.kind
        lr = f'c->x[{self.link}]'
        if k == 'asm':
            return [emit_asm_batch([ins.asm])]
        if k in ('op', 'trap'):
            return [ins.code]
        if k == 'b':
            return [jump(ins.target)]
        if k == 'bcond':
            return [f'if ({ins.cond}) {{ {jump(ins.target)} }}']
        if k == 'bl':
            t = ins.target
            if self.in_text(t):
                refs.add(t)
                return [f'{lr} = {gaddr(a + 4)}; {fname(t)}(c);']
            return [f'{lr} = {gaddr(a + 4)}; c->pc = {gaddr(t)}; rt_dispatch(c);']
        if k == 'blr':
            return [f'c->pc = {ins.target}; {lr} = {gaddr(a + 4)}; rt_dispatch(c);']
        if k == 'br':
            return [f'c->pc = {ins.target}; __attribute__((musttail)) return rt_dispatch(c);']
        if k == 'ret':
            return ['return;']
        raise Unsupported(k)

    def emit_function(self, entry, end, labels, tables, hle):
        # C++ exceptions (runtime/cpu.h RtEhFrame): a function's .eh_frame start registers its range in a wrapper
        # (eh_reg); every C function holding landing pads (eh_local) is entered at one with c->eh_resume set
        eh_reg = getattr(self, 'eh_frames', {}).get(entry)
        eh_local = [p for p in getattr(self, 'eh_pads_in', {}).get(entry, ()) if entry <= p < end]
        body = f'{fname(entry)}_b' if eh_reg and entry not in hle else fname(entry)
        out = [f'{"static " if body != fname(entry) else ""}void {body}(Cpu *c) {{']
        if entry in hle:
            out.append(f'    {sanitize(hle[entry])}(c);')
            out.append('}')
            return out
        out.append(f'    FN_ENTER({gaddr(entry)});')
        batch = []
        refs = set()
        if eh_reg or eh_local:
            labels = set(labels) | set(eh_local)
            cases = []
            for p in sorted(set(eh_local) | set(eh_reg[1] if eh_reg else ())):
                if entry <= p < end:
                    cases.append(f'case {case_key(p)}: c->eh_resume = 0; goto L_{p:x};')
                else:  # (the function was split: its C function holding the landing pad goes on)
                    owner = self.eh_pad_owner[p]
                    refs.add(owner)
                    cases.append(f'case {case_key(p)}: __attribute__((musttail)) return {fname(owner)}(c);')
            out.append(f'    if (__builtin_expect(c->eh_resume != 0, 0)) {{ switch ({switch_on("c->pc")}) {{ '
                       f'{" ".join(cases)} default: break; }} rt_eh_lost(c); }}')

        def flush():
            if batch:
                out.append('    ' + emit_asm_batch(batch))
                batch.clear()

        def jump(t):
            if entry <= t < end:
                return f'goto L_{t:x};'
            if not self.in_text(t):
                return f'c->pc = {gaddr(t)}; __attribute__((musttail)) return rt_dispatch(c);'
            refs.add(t)
            return f'__attribute__((musttail)) return {fname(t)}(c);'

        # Functions with jump tables also get the all-instruction fallback: a table whose emulation
        # missed some cases then still reaches the right instruction instead of aborting.
        all_labels = bool(tables)
        if all_labels:
            labels = set(range(entry, end, 4)) - self.data_words
        rando_here = [a for a in range(entry, end, 4) if a - self.base in RANDO_CODE]
        if rando_here:
            labels = set(labels)
            for a in rando_here:
                for w in RANDO_CODE[a - self.base]:
                    v = self.lifter.lift(w, a)
                    if v.kind in ('b', 'bcond') and isinstance(v.target, int) and entry <= v.target < end:
                        labels.add(v.target)
        hooks_here = [a for a in range(entry, end, 4) if a in HOOKS]
        if hooks_here:  # (a hook's jump targets need their labels)
            labels = set(labels)
            for a in hooks_here:
                for t in HOOKS[a][1]:
                    if not entry <= t < end:
                        raise ValueError(f'hook {a:#x}: target {t:#x} is outside its function')
                    labels.add(t)
        last = None
        for a in range(entry, end, 4):
            if a in self.data_words:  # (a switch table's words: data)
                continue
            ins = self.lift(a)
            if a in labels:
                flush()
                out.append(f'L_{a:x}:;')
            if a - self.base in RANDO_CODE:  # randomizer patch site: the active seed picks the instruction
                flush()
                out.append(f'    {{ extern uint32_t rando_word(uint64_t); uint32_t rw = rando_word({gaddr(a)});')
                first = True
                for w in RANDO_CODE[a - self.base]:
                    v = self.lifter.lift(w, a)
                    out.append(f'    {"if" if first else "else if"} (rw == {hx(w)}) {{ ' + ' '.join(self.render_single(v, a, jump, refs)) + ' }')
                    first = False
                out.append('    else { ' + ' '.join(self.render_single(ins, a, jump, refs)) + ' } }')
                last = 'op'
                continue
            if a in HOOKS:  # hook site (tools/patches.py HOOKS): the runtime decides, the instruction stays as it is
                flush()
                word, targets, _ = HOOKS[a]
                w = struct.unpack_from('<I', self.nso.image, a - self.base)[0]
                if w != word:
                    raise ValueError(f'hook {a:#x}: instruction {w:#010x}, expected {word:#010x}')
                body = ' '.join(self.render_single(ins, a, jump, refs))
                jumps = ' '.join(f'else if (h_ == {k + 2}) goto L_{t:x};' for k, t in enumerate(targets))
                out.append(f'    {{ int h_ = rt_hook(c, {gaddr(a)}); if (h_ == 0) {{ {body} }} {jumps} }}'
                           f'  /* {a:#x}: hook (runtime/hle/hooks.c) */')
                last = 'op'
                continue
            if a in PATCHES:  # hand-written replacement for one instruction (tools/patches.py)
                flush()
                out.append('    ' + rebase_patch(PATCHES[a](self, a)))
                last = 'op'
                continue
            k = ins.kind
            if self.is32 and k in ('bl', 'blr', 'br', 'ret') and (ins.code or getattr(ins, 'pred', None))                     and not (k == 'br' and tables.get(a)):
                flush()
                out.append('    ' + ' '.join(self.render_single(ins, a, jump, refs)))
                last = k if getattr(ins, 'pred', None) is None else 'op'
                continue
            if k == 'asm':
                if len(batch) >= 24:
                    flush()
                batch.append(ins.asm)
                try:
                    emit_asm_batch(batch)
                except Unsupported:
                    batch.pop()
                    flush()
                    batch.append(ins.asm)
                last = k
                continue
            flush()
            if k == 'op' or k == 'trap':
                out.append('    ' + ins.code)
            elif k == 'b':
                out.append('    ' + jump(ins.target))
            elif k == 'bcond':
                out.append(f'    if ({ins.cond}) {{ {jump(ins.target)} }}')
            elif k == 'bl':
                t = ins.target
                if self.in_text(t):
                    refs.add(t)
                    out.append(f'    c->x[{self.link}] = {gaddr(a + 4)}; {fname(t)}(c);')
                else:
                    out.append(f'    c->x[{self.link}] = {gaddr(a + 4)}; c->pc = {gaddr(t)}; rt_dispatch(c);')
            elif k == 'blr':
                out.append(f'    c->pc = {ins.target}; c->x[{self.link}] = {gaddr(a + 4)}; rt_dispatch(c);')
            elif k == 'br':
                jt = tables.get(a)
                if self.is32 and ins.code:  # (32-bit: the statements computing c->pc)
                    out.append('    ' + ins.code)
                if jt == 'all':
                    out.append(f'    c->pc = {ins.target}; goto L_dispatch;')
                    continue
                if jt:
                    cases = ' '.join(f'case {case_key(t)}: goto L_{t:x};' for t in jt)
                    out.append(f'    switch ({switch_on(ins.target)}) {{ {cases} default: break; }}')
                    out.append(f'    c->pc = {ins.target}; goto L_dispatch;')
                    continue
                out.append(f'    c->pc = {ins.target}; __attribute__((musttail)) return rt_dispatch(c);')
            elif k == 'ret':
                # libunwind's Registers_arm64::jumpto (... ldp x0, x1, [x0]; mov sp, x16; ret): every register restored
                # for a landing pad up the stack, which a C return can't reach (runtime/cpu.h RtEhFrame)
                if not self.is32 and a - 8 >= entry and self.word(a - 4) == 0x9100021F and self.word(a - 8) == 0xA9400400:
                    out.append('    rt_eh_resume(c);  /* libunwind jumpto: to the landing pad in x30 */')
                    self.stats['eh_jumpto'] += 1
                out.append('    return;')
            last = k
        flush()
        if last not in ('b', 'br', 'ret', 'trap'):
            out.append('    ' + jump(end) if end < self.hi else f'    rt_udf(c, {gaddr(end)});')
        if all_labels:
            out.append('L_dispatch:')
            cases = ' '.join(f'case {case_key(t)}: goto L_{t:x};' for t in range(entry, end, 4)
                             if t not in self.data_words)
            out.append(f'    switch ({switch_on("c->pc")}) {{ {cases} default: break; }}')
            out.append('    __attribute__((musttail)) return rt_dispatch(c);')
        out.append('}')
        if lifter.DYN_BASE and any(GB_USE.search(l) for l in out):
            out.insert(1, '    const uint64_t GB = lasgame_gb;')
        if body != fname(entry):  # the wrapper: the function's record on its host frame, the body run from it
            # (c is read from the frame after a longjmp: registers aren't brought back)
            wrap = [f'void {fname(entry)}(Cpu *c) {{',
                    '    RtEhFrame eh_;',
                    '    Cpu *volatile vc_ = c;',
                    f'    eh_.lo = {gaddr(entry)}; eh_.hi = {gaddr(eh_reg[0])}; eh_.sp = c->sp;',
                    '    eh_.prev = c->eh_top; c->eh_top = &eh_;',
                    '    setjmp(eh_.jb);  /* (rt_eh_resume comes back here: the body goes to the landing pad) */',
                    f'    {body}(vc_);',
                    '    vc_->eh_top = eh_.prev;',
                    '}']
            if lifter.DYN_BASE and any(GB_USE.search(l) for l in wrap):
                wrap.insert(1, '    const uint64_t GB = lasgame_gb;')
            out += wrap
        self._refs = refs
        return out


# tools/patches.py, for the main module only (its sites are main addresses): loaded in main() once the game version
# is known from the NSO's build ID (tools/game_addresses.py; an unknown build ID stops the generator)
HOOKS, PATCHES = {}, {}

# --dyn-base (lifter.gaddr): jump table and dispatch switches compare window offsets, so their case labels stay
# constants; the hand-written patches' code addresses move with the window like the lifted ones.
GB_USE = re.compile(r'\bGB\b')
PATCH_ADDR = re.compile(r'\b0x(7[0-3][0-9a-f]{8})ull\b')


def case_key(t):
    return hx(t - CANON) if lifter.DYN_BASE else hx(t)


def switch_on(expr):
    return f'{expr} - GB' if lifter.DYN_BASE else expr


def rebase_patch(code):
    return PATCH_ADDR.sub(lambda m: gaddr(int(m.group(1), 16)), code) if lifter.DYN_BASE else code

# Instruction sites a runtime choice may swap ({main offset: [the words it may be]}, generated as a switch on
# rando_word): LAS filled this from its randomizer's patch variants; DKCR has none.
RANDO_CODE = {}


def write_if_changed(path, text):
    """Leaves unchanged chunks untouched so make only recompiles what a patch affected."""
    try:
        with open(path) as f:
            if f.read() == text:
                return
    except FileNotFoundError:
        pass
    with open(path, 'w') as f:
        f.write(text)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('name')
    ap.add_argument('nso')
    ap.add_argument('base', type=lambda s: int(s, 0))
    ap.add_argument('outdir')
    ap.add_argument('--hle')
    # --new-chunk-bounds only: how the files are cut by size (with saved cuts, those decide; tools/chunk_bounds.py)
    ap.add_argument('--chunk', type=int, default=1500)  # functions per file at most
    ap.add_argument('--chunk-bytes', type=int, default=1500000)  # and about this much C (even compile times)
    ap.add_argument('--big-fn', type=int, default=100000)  # bytes of C from which a function gets its own file
    ap.add_argument('--new-chunk-bounds', action='store_true',
                    help='cut the files by size and save the cuts for this module build (tools/chunk_bounds.py)')
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--simd', choices=('asm', 'c'),
                    default='asm' if platform.machine().lower() in ('arm64', 'aarch64') else 'c')
    ap.add_argument('--dyn-base', action='store_true',
                    help='Android: guest addresses relative to the window the runtime picks (lifter.gaddr)')
    args = ap.parse_args()
    lifter.DYN_BASE = args.dyn_base

    t0 = time.time()
    m = Module(args.name, args.nso, args.base, args.simd)
    if m.is32:  # (32-bit code keeps the game's own addresses; only M32's base follows the window: a32.h)
        lifter.DYN_BASE = False
    global HOOKS, PATCHES
    lasgame = False
    if args.name == 'main':
        import game_addresses
        try:
            version = game_addresses.select_build_id(m.nso.build_id)
        except game_addresses.UnknownGameVersion as e:
            sys.exit(f'{args.name}: {e}')
        lasgame = version not in ('dkcr', 'lm2hd')
        if lasgame:  # (DKCR and LM2 HD have no code patches yet: tools/patches.py's sites are Link's Awakening's)
            import patches
            HOOKS, PATCHES = patches.HOOKS, patches.PATCHES
        label, build_id = game_addresses.VERSIONS[version]
        print(f'{args.name}: game version {label} (build {build_id[:16]}), address table {version}', file=sys.stderr)
    starts = m.boundaries()
    hle = {}
    if args.hle and os.path.exists(args.hle):
        want = {l.strip() for l in open(args.hle) if l.strip() and not l.startswith('#')}
        for name, info, shndx, value, size in m.nso.syms:
            if shndx and name in want:
                hle[args.base + value] = name

    # Partition text into functions; any branch/call target outside its function becomes a new
    # boundary (splitting the containing function) until a fixpoint is reached.
    start_set = set(starts)
    for i, w in enumerate(m.words if not m.is32 else ()):  # (32-bit: BL targets come from scan())
        if (w & 0xFC000000) == 0x94000000:
            t = m.lo + i * 4 + sext26(w) * 4
            if m.in_text(t):
                start_set.add(t)
    # Code addresses materialized in registers (callbacks, vtables built at runtime): ADR, or
    # ADRP followed shortly by ADD on the same register.
    adrp_regs = {}
    if m.is32:
        # 32-bit position-independent code forms a function's address from a literal and the pc:
        # `ldr rX, [pc, #k] ; ... ; add rY, pc, rX` (the literal: target - (add's address + 8)), or
        # `add rY, pc, #imm` (ADR). Callbacks reached only that way (the SDK's std::call_once targets) are function
        # starts. (An ADR whose register feeds `add pc, rY, ...` soon after is a switch table's base: not one.)
        nw = len(m.words)
        for i, w in enumerate(m.words):
            pc = m.lo + i * 4
            t = None
            if (w & 0xFFFF0FF0) == 0xE08F0000:  # add rd, pc, rm
                rm = w & 15
                for j in range(i - 1, max(i - 17, -1), -1):
                    lw = m.words[j]
                    if (lw & 0xFF7F0000) == 0xE51F0000 and (lw >> 12) & 15 == rm:  # ldr rm, [pc, #+/-k]
                        k = lw & 0xFFF
                        lit = m.lo + j * 4 + 8 + (k if lw & (1 << 23) else -k)
                        if m.lo <= lit < m.base + len(m.nso.image) - 4:
                            v = struct.unpack_from('<I', m.nso.image, lit - m.base)[0]
                            t = (pc + 8 + v) & 0xFFFFFFFF
                        break
                    if f"c->x[{rm}] =" in m.lift(m.lo + j * 4).code:  # rm written by something else (the lifted C says)
                        break
            elif (w & 0xFFFF0000) == 0xE28F0000:  # adr rd, #imm
                rot, imm = ((w >> 8) & 15) * 2, w & 0xFF
                v = ((imm >> rot) | (imm << (32 - rot))) & 0xFFFFFFFF if rot else imm
                rd = (w >> 12) & 15
                if not any((m.words[k] & 0xFFFFF000) == (0xE080F000 | rd << 16) or
                           m.words[k] == (0xE12FFF10 | rd)  # (or `bx rd`: a computed jump within the function)
                           for k in range(i + 1, min(i + 9, nw))):
                    t = pc + 8 + v
            # (a switch table sits right after its `add pc, rB, rO`, however far back the ADR forming its base is:
            # main+0x602798, 30 instructions after its ADR. And an address of data in the code - main+0x20955c, two
            # floats an ADR points at for a vldr - is no function either: a function's first instruction is never
            # conditional, and such data decodes as one (0x45fa0000: ldrbmi). A start there had cut its function in
            # pieces, its switch cases ended up outside it, and the game stopped at the first mission.)
            if t is not None and m.in_text(t) and (m.word(t) >> 28) == 0xE and \
                    not (m.in_text(t - 4) and (m.word(t - 4) & 0xFFF0FFF0) == 0xE080F000):
                start_set.add(t)
    for i, w in enumerate(m.words if not m.is32 else ()):  # (ADR / ADRP: A64 only)
        pc = m.lo + i * 4
        if (w & 0x9F000000) == 0x10000000:  # ADR
            imm = ((w >> 5) & 0x7FFFF) << 2 | ((w >> 29) & 3)
            if imm & (1 << 20):
                imm -= 1 << 21
            # A jump table's base (adr xD, base ; ldrb/ldrh ; add xD, xD, wI, lsl #2 ; br xD, up to 16 words on) isn't a function:
            # DKCR's newer compiler puts the base right after the br (vfprintf's format switch), and a start there
            # cut the function at the table, leaving every case outside it and the table unresolved.
            rd = w & 31
            feeds_br = any((m.words[j] & 0xFFFFFC1F) == 0xD61F0000 and (m.words[j] >> 5) & 31 == rd
                           for j in range(i + 1, min(i + 17, len(m.words))))  # (hash tails: 11 words on)
            if m.in_text(pc + imm) and not feeds_br:
                start_set.add(pc + imm)
        elif (w & 0x9F000000) == 0x90000000:  # ADRP
            imm = ((w >> 5) & 0x7FFFF) << 2 | ((w >> 29) & 3)
            if imm & (1 << 20):
                imm -= 1 << 21
            adrp_regs[w & 31] = ((pc & ~0xFFF) + (imm << 12), i)
        elif (w & 0xFFC00000) == 0x91000000:  # ADD (imm, 64-bit, no shift)
            rn, rd = (w >> 5) & 31, w & 31
            if rn in adrp_regs and i - adrp_regs[rn][1] <= 8:
                t = adrp_regs[rn][0] + ((w >> 10) & 0xFFF)
                if m.in_text(t):
                    start_set.add(t)
    scanned = {}
    rounds = 0
    while True:
        rounds += 1
        order = sorted(start_set)
        new = set()
        for i, a in enumerate(order):
            end = order[i + 1] if i + 1 < len(order) else m.hi
            key = (a, end)
            if key not in scanned:
                scanned[key] = m.scan(a, end)
            new |= scanned[key][1] - start_set
        if not new:
            break
        start_set |= new
    entries = {}
    for i, a in enumerate(order):
        end = order[i + 1] if i + 1 < len(order) else m.hi
        labels, ext, tables = scanned[(a, end)]
        entries[a] = (end, labels, tables)
    print(f'{args.name}: {len(starts)} boundaries, {len(entries)} functions, {rounds} rounds, {dict(m.stats)}, '
          f'{time.time() - t0:.0f}s', file=sys.stderr)

    # C++ exceptions (runtime/cpu.h RtEhFrame): the functions with landing pads, and the C function holding each pad
    all_entries = sorted(entries)
    m.eh_frames, m.eh_pads_in, m.eh_pad_owner = {}, {}, {}
    unregistered = 0
    for s, (e, pads) in (landing_pads(m.nso) if not m.is32 else {}).items():  # (32-bit: EHABI, not read yet)
        s, e, pads = args.base + s, args.base + e, [args.base + p for p in pads]
        if s in entries:
            m.eh_frames[s] = (e, pads)
        else:
            unregistered += 1
        for p in pads:
            owner = all_entries[bisect.bisect_right(all_entries, p) - 1]
            m.eh_pad_owner[p] = owner
            m.eh_pads_in.setdefault(owner, []).append(p)
    split = sum(1 for s, (e, pads) in m.eh_frames.items() if any(m.eh_pad_owner[p] != s for p in pads))
    print(f'{args.name}: C++ exceptions: {len(m.eh_frames)} functions with landing pads '
          f'({sum(len(v[1]) for v in m.eh_frames.values())} pads, {split} split, {unregistered} not a function start)',
          file=sys.stderr)

    os.makedirs(args.outdir, exist_ok=True)
    order = sorted(entries)
    if args.limit:
        order = order[:args.limit]

    def render(a):
        end, labels, tables = entries[a]
        lines = m.emit_function(a, end, labels, tables, hle)
        r = getattr(m, '_refs', set())
        m._refs = set()
        return a, lines, r

    def by_size():
        """Files of at most --chunk functions and about --chunk-bytes of C; a big function gets a file of its own
        (they compile in parallel). Makes the saved cuts; builds use it only for a module without them, since here
        where a cut falls depends on every function before it."""
        ci, pending = 0, None
        while ci < len(order) or pending:
            fns, size = [], 0
            while (pending or ci < len(order)) and len(fns) < args.chunk and size < args.chunk_bytes:
                if pending:
                    f, pending = pending, None
                else:
                    f = render(order[ci])
                    ci += 1
                n = sum(len(l) + 1 for l in f[1])
                if n > args.big_fn and fns:
                    pending = f
                    break
                fns.append(f)
                size += n
                if n > args.big_fn:
                    break
            yield fns

    def by_bounds(starts):
        """File k holds the functions from starts[k] up to starts[k + 1] (the first file also anything before
        starts[0]): a changed function changes only its own file, whatever happens before it."""
        k, fns = 0, []
        for a in order:
            j = max(bisect.bisect_right(starts, a) - 1, 0)
            while j > k:
                yield fns
                fns, k = [], k + 1
            fns.append(render(a))
        while k < len(starts):
            yield fns
            fns, k = [], k + 1

    key = m.nso.build_id[:16]
    saved = None if args.new_chunk_bounds else chunk_bounds.BOUNDS.get(key)
    if saved:
        chunks = by_bounds([args.base + o for o in saved[1]])
    else:
        if not args.new_chunk_bounds:
            print(f'{args.name}: no saved file cuts for build {key}, cutting by size', file=sys.stderr)
        chunks = by_size()
    nchunks = done = 0
    firsts = []
    for fns in chunks:
        body, refs = [], set()
        for a, lines, r in fns:
            body += lines
            refs |= r
        firsts.append(fns[0][0] if fns else None)
        done += len(fns)
        path = os.path.join(args.outdir, f'{args.name}_{nchunks:03d}.c')
        text = ['#include "a32.h"\n' if m.is32 else
                '#include "cpu.h"\n' + ('#include "simd.h"\n' if m.lifter.sc else '')]
        if args.dyn_base:
            text += ['extern __attribute__((visibility("hidden"))) uint64_t lasgame_gb;\n']
        text += [f'void {fname(r)}(Cpu *c);\n' for r in sorted(refs)]
        text += [f'void {sanitize(hle[a])}(Cpu *c);\n' for a in sorted(set(hle) & {a for a, _, _ in fns})]
        text += ['\n'.join(body), '\n']
        write_if_changed(path, ''.join(text))
        nchunks += 1
        # (the start screen's setup reads these for its progress bar: runtime/gamebuild.c)
        print(f'{args.name}: progress {done}/{len(order)} files {nchunks}', file=sys.stderr, flush=True)
    if args.new_chunk_bounds:
        what = args.name + (f' {game_addresses.VERSIONS[version][0]}' if args.name == 'main' else '')
        chunk_bounds.save(key, what, [a - args.base for a in firsts])
        print(f'{args.name}: saved {nchunks} file cuts for build {key} to tools/chunk_bounds.py', file=sys.stderr)
    for fn in os.listdir(args.outdir):  # an earlier run's extra chunks
        mm = re.fullmatch(re.escape(args.name) + r'_(\d{3})\.c', fn)
        if mm and int(mm.group(1)) >= nchunks:
            os.remove(os.path.join(args.outdir, fn))
    import io
    with io.StringIO() as f:
        f.write('#include "cpu.h"\n')
        for a in order:
            f.write(f'void {fname(a)}(Cpu *c);\n')
        f.write(f'const uint64_t {args.name}_fn_addrs[] = {{\n')
        f.write(',\n'.join(hx(a) for a in order))
        f.write('};\n')
        f.write(f'const GuestFn {args.name}_fn_ptrs[] = {{\n')
        f.write(',\n'.join(fname(a) for a in order))
        f.write('};\n')
        f.write(f'const uint64_t {args.name}_fn_count = {len(order)};\n')
        if args.dyn_base:  # (in each module's table, weak: main and sdk share one; the table keeps CANON addresses)
            f.write("// the guest window's start (--dyn-base): the runtime sets it before any game code runs\n")
            f.write(f'__attribute__((weak, visibility("hidden"))) uint64_t lasgame_gb = {hx(CANON)};\n')
            f.write('__attribute__((weak, visibility("default"))) void lasgame_set_guest_base(uint64_t gb) '
                    '{ lasgame_gb = gb; }\n')
        write_if_changed(os.path.join(args.outdir, f'{args.name}_table.c'), f.getvalue())
    if args.name == 'main':  # (what this code was generated from: the Makefile's game code library id, GAMELIB_BUILD_ID)
        write_if_changed(os.path.join(args.outdir, 'main_build_id.txt'), game_addresses.VERSIONS[version][1] + '\n')
    print(f'{args.name}: wrote {nchunks} chunks, {time.time() - t0:.0f}s total', file=sys.stderr)


if __name__ == '__main__':
    main()
