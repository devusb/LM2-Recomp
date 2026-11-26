"""AArch32 (A32) -> C static recompiler, for 32-bit games (Luigi's Mansion 2 HD is one).

The counterpart of lifter.py for the ARM instruction set. It returns the same Insn kinds, so gen.py's function
emission carries over, with three differences gen.py has to know about (Insn.pred, Insn.code before a control
transfer, and r14 as the link register):

- Registers: r0-r15 live in Cpu.x[0..15] as 32-bit values (zero-extended). r13 is sp, r14 lr. A read of r15 is the
  instruction's address + 8, a constant here; a write to it is a branch.
- Memory: guest addresses are 32 bits; host = GUEST32 window base + address (runtime/a32.h M32()).
- Flags: NZCV in Cpu.nzcv bits 31..28, as AArch64's, so cpu.h's COND_* and adds32 / subs32 / adcs32 / sbcs32 are
  shared. Logical ops with S set C from the shifter and leave V alone (a32.h logic_a32).
- Every instruction can be conditional: an 'op' gets its condition inside its code, a branch becomes 'bcond', and
  a conditional call or return carries Insn.pred for gen.py to wrap.

Not yet lifted (Unsupported, so they trap at run time with their address): VFP / Advanced SIMD, saturating and
parallel arithmetic, exception returns, banked registers, and the Thumb instruction set.
"""
from lifter import Unsupported, bits, sext, ones, hx

COND_NAMES = ['eq', 'ne', 'cs', 'cc', 'mi', 'pl', 'vs', 'vc', 'hi', 'ls', 'ge', 'lt', 'gt', 'le', 'al', 'nv']
SP, LR, PC = 13, 14, 15
LINK = LR


class Insn:
    """One lifted instruction (lifter.Insn's fields, plus pred: the condition of a conditional call / return / br,
    and code: statements to run before a control transfer, e.g. the register loads of `pop {r4, pc}`)."""
    __slots__ = ('kind', 'code', 'target', 'cond', 'asm', 'pred')

    def __init__(self, kind, code='', target=None, cond=None, asm=None, pred=None):
        self.kind, self.code, self.target, self.cond, self.asm, self.pred = kind, code, target, cond, asm, pred


def cond_c(cond):
    return f'COND_{COND_NAMES[cond].upper()}(c)'


def u32(v):
    return f'0x{v & 0xFFFFFFFF:x}u'


def ror32(v, r):
    r &= 31
    return ((v >> r) | (v << (32 - r))) & 0xFFFFFFFF if r else v


class Lifter32:
    def __init__(self, base, simd='c'):
        self.base = base

    # ------------------------------------------------------------ register access

    def rd(self, r, pc):
        """C for reading register r (r15 reads the instruction's address + 8)."""
        if r == PC:
            return u32(pc + 8)
        return f'(uint32_t)c->x[{r}]'

    @staticmethod
    def wr(r, expr):
        if r == PC:
            raise Unsupported('write to pc')
        return f'c->x[{r}] = (uint32_t)({expr});'

    # ------------------------------------------------------------ entry

    def lift(self, w, pc):
        cond = bits(w, 28, 4)
        try:
            if cond == 0xF:
                ins = self.uncond(w, pc)
            else:
                ins = self.dispatch(w, pc)
        except Unsupported:
            raise
        if cond >= 14 or cond == 0xF:
            return ins
        return self.conditional(ins, cond)

    def conditional(self, ins, cond):
        c = cond_c(cond)
        if ins.kind == 'op':
            ins.code = f'if ({c}) {{ {ins.code} }}'
            return ins
        if ins.kind == 'b':
            return Insn('bcond', target=ins.target, cond=c)
        if ins.kind == 'trap':  # (a conditional udf / bkpt: only when taken)
            ins.code = f'if ({c}) {{ {ins.code} }}'
            ins.kind = 'op'
            return ins
        ins.pred = c
        return ins

    def dispatch(self, w, pc):
        op1 = bits(w, 25, 3)
        if op1 == 0:
            return self.dp_misc(w, pc)
        if op1 == 1:
            return self.dp_imm_misc(w, pc)
        if op1 == 2:
            return self.ldst_word(w, pc, reg=False)
        if op1 == 3:
            if bits(w, 4, 1):
                return self.media(w, pc)
            return self.ldst_word(w, pc, reg=True)
        if op1 == 4:
            return self.ldm_stm(w, pc)
        if op1 == 5:
            t = (pc + 8 + (sext(bits(w, 0, 24), 24) << 2)) & 0xFFFFFFFF
            return Insn('bl' if bits(w, 24, 1) else 'b', target=t)
        return self.coproc(w, pc)

    # ------------------------------------------------------------ shifter operand

    def shift_imm(self, v, typ, amt, carry=False):
        """(value expr, carry expr or None for unchanged) for `v, <typ> #amt` (DecodeImmShift)."""
        if typ == 0:
            if amt == 0:
                return v, None
            return f'({v} << {amt})', (f'(({v} >> {32 - amt}) & 1)' if carry else None)
        if typ == 1:
            if amt == 0:  # LSR #32
                return '0u', (f'({v} >> 31)' if carry else None)
            return f'({v} >> {amt})', (f'(({v} >> {amt - 1}) & 1)' if carry else None)
        if typ == 2:
            n = amt or 32
            val = f'(uint32_t)((int32_t){v} >> {min(n, 31)})'
            return val, (f'(({v} >> {n - 1}) & 1)' if carry else None)
        if amt == 0:  # RRX
            return f'((FLAG_C(c) << 31) | ({v} >> 1))', (f'({v} & 1)' if carry else None)
        return f'ROR32({v}, {amt})', (f'(({v} >> {amt - 1}) & 1)' if carry else None)

    def operand2(self, w, pc, carry):
        """Data-processing operand 2: (prelude statements, value expr, carry expr or None)."""
        if bits(w, 25, 1):  # modified immediate
            rot, imm8 = bits(w, 8, 4) * 2, bits(w, 0, 8)
            v = ror32(imm8, rot)
            return '', u32(v), (('1u' if v >> 31 else '0u') if carry and rot else None)
        rm = bits(w, 0, 4)
        vm = self.rd(rm, pc)
        typ = bits(w, 5, 2)
        if not bits(w, 4, 1):
            val, cy = self.shift_imm(vm, typ, bits(w, 7, 5), carry)
            return '', val, cy
        rs = bits(w, 8, 4)
        if PC in (rm, rs):
            raise Unsupported('register-shifted pc')
        s = f'(uint32_t)c->x[{rs}] & 0xff'
        if carry:
            return (f'uint32_t sc_; uint32_t op2_ = a32_shift_c(c, {vm}, {typ}, {s}, &sc_);',
                    'op2_', 'sc_')
        return f'uint32_t op2_ = a32_shift({vm}, {typ}, {s});', 'op2_', None

    # ------------------------------------------------------------ data processing

    def data_proc(self, w, pc):
        opc, S, rn, rdn = bits(w, 21, 4), bits(w, 20, 1), bits(w, 16, 4), bits(w, 12, 4)
        logical = opc in (0, 1, 8, 9, 12, 13, 14, 15)
        pre, b, cy = self.operand2(w, pc, carry=bool(S and logical))
        a = self.rd(rn, pc)
        if S and rdn == PC and opc not in (8, 9, 10, 11):
            raise Unsupported('exception return (S with pc)')
        expr = {
            0: f'{a} & {b}', 1: f'{a} ^ {b}', 2: f'{a} - {b}', 3: f'{b} - {a}', 4: f'{a} + {b}',
            5: f'adc32(c, {a}, {b})', 6: f'sbc32(c, {a}, {b})', 7: f'sbc32(c, {b}, {a})',
            8: f'{a} & {b}', 9: f'{a} ^ {b}', 10: None, 11: None,
            12: f'{a} | {b}', 13: b, 14: f'{a} & ~{b}', 15: f'~{b}',
        }[opc]
        if S:
            if logical:
                fl = f'logic_a32(c, {expr}, {cy})' if cy else f'logicnc_a32(c, {expr})'
            else:
                fl = {2: f'subs32(c, {a}, {b})', 3: f'subs32(c, {b}, {a})', 4: f'adds32(c, {a}, {b})',
                      5: f'adcs32(c, {a}, {b})', 6: f'sbcs32(c, {a}, {b})', 7: f'sbcs32(c, {b}, {a})',
                      10: f'subs32(c, {a}, {b})', 11: f'adds32(c, {a}, {b})'}[opc]
            expr = fl
        elif opc in (8, 9, 10, 11):  # (without S these encodings are the misc space, decoded before this)
            raise Unsupported('dp test without S')
        if opc in (8, 9, 10, 11):  # TST TEQ CMP CMN: flags only
            return Insn('op', self.block(pre, f'(void){expr};'))
        if rdn == PC:
            return self.write_pc(pre, expr, w)
        if opc == 4 and rn == PC and not pre and bits(w, 25, 1) and not S:  # ADR (add)
            return Insn('op', self.wr(rdn, u32(pc + 8 + ror32(bits(w, 0, 8), bits(w, 8, 4) * 2))))
        if opc == 2 and rn == PC and not pre and bits(w, 25, 1) and not S:  # ADR (sub)
            return Insn('op', self.wr(rdn, u32(pc + 8 - ror32(bits(w, 0, 8), bits(w, 8, 4) * 2))))
        return Insn('op', self.block(pre, self.wr(rdn, expr)))

    @staticmethod
    def block(pre, stmt):
        return f'{{ {pre} {stmt} }}' if pre else stmt

    def write_pc(self, pre, expr, w):
        """A data-processing write to pc: `mov pc, lr` returns, anything else is an indirect branch."""
        if expr == '(uint32_t)c->x[14]' and not pre:
            return Insn('ret')
        return Insn('br', code=self.block(pre, f'c->pc = (uint32_t)({expr});'), target='c->pc')

    def dp_misc(self, w, pc):
        op = bits(w, 20, 5)
        if bits(w, 4, 1) and bits(w, 7, 1):
            if bits(w, 5, 2) == 0:
                if bits(w, 24, 1) == 0:
                    return self.multiply(w, pc)
                return self.sync(w, pc)
            return self.extra_ldst(w, pc)
        if (op & 0b11001) == 0b10000:  # misc (MRS, MSR, BX, CLZ, BLX, BKPT, Q*) and halfword multiplies
            if bits(w, 7, 1):  # (bit 4 is 0 here: SMLAxy, SMLAWy, SMULWy, SMLALxy, SMULxy)
                return self.halfword_mul(w, pc)
            return self.misc(w, pc)
        return self.data_proc(w, pc)

    def dp_imm_misc(self, w, pc):
        op = bits(w, 20, 5)
        if op == 0b10000:  # MOVW
            return Insn('op', self.wr(bits(w, 12, 4), u32((bits(w, 16, 4) << 12) | bits(w, 0, 12))))
        if op == 0b10100:  # MOVT
            rd = bits(w, 12, 4)
            imm = (bits(w, 16, 4) << 12) | bits(w, 0, 12)
            return Insn('op', self.wr(rd, f'((uint32_t)c->x[{rd}] & 0xffffu) | {u32(imm << 16)}'))
        if op in (0b10010, 0b10110):  # MSR (imm), hints
            if op == 0b10010 and bits(w, 16, 4) == 0:
                return Insn('op', '/* hint */')
            if op == 0b10010 and bits(w, 18, 2) == 2:  # MSR APSR_nzcvq, #imm
                v = ror32(bits(w, 0, 8), bits(w, 8, 4) * 2)
                return Insn('op', f'c->nzcv = {u32(v & 0xF0000000)};')
            raise Unsupported('msr imm')
        return self.data_proc(w, pc)

    # ------------------------------------------------------------ miscellaneous

    def misc(self, w, pc):
        op2, op = bits(w, 4, 3), bits(w, 21, 2)
        rd, rm = bits(w, 12, 4), bits(w, 0, 4)
        if op2 == 0:
            if bits(w, 9, 1):
                raise Unsupported('banked mrs/msr')
            if op & 1 == 0:  # MRS rd, APSR
                if bits(w, 22, 1):
                    raise Unsupported('mrs spsr')
                return Insn('op', self.wr(rd, '(uint32_t)c->nzcv'))
            if op == 1 and bits(w, 18, 2) == 2 and not bits(w, 16, 2):  # MSR APSR_nzcvq, rm
                return Insn('op', f'c->nzcv = (uint32_t)c->x[{rm}] & 0xf0000000u;')
            raise Unsupported('msr reg')
        if op2 == 1:
            if op == 1:  # BX
                if rm == LR:
                    return Insn('ret')
                return Insn('br', code=f'c->pc = (uint32_t)c->x[{rm}];', target='c->pc')
            if op == 3:  # CLZ
                return Insn('op', self.wr(rd, f'clz32({self.rd(rm, pc)})'))
        if op2 == 3 and op == 1:  # BLX (register)
            return Insn('blr', code=f'c->pc = (uint32_t)c->x[{rm}];', target='c->pc')
        if op2 == 7 and op == 1:  # BKPT
            return Insn('trap', f'rt_brk(c, {(bits(w, 8, 12) << 4) | rm}, {u32(pc)});')
        if op2 == 7 and op == 3:  # SMC
            raise Unsupported('smc')
        if op2 == 5:
            raise Unsupported('saturating add/sub')
        raise Unsupported(f'misc {w:08x}')

    def halfword_mul(self, w, pc):
        op = bits(w, 21, 2)
        rd, ra, rm, rn = bits(w, 16, 4), bits(w, 12, 4), bits(w, 8, 4), bits(w, 0, 4)
        x, y = bits(w, 5, 1), bits(w, 6, 1)
        hn = f'(int32_t)(int16_t)({self.rd(rn, pc)} >> {16 * x})'
        hm = f'(int32_t)(int16_t)({self.rd(rm, pc)} >> {16 * y})'
        if op == 0:  # SMLAxy (Q flag ignored)
            return Insn('op', self.wr(rd, f'(uint32_t)({hn} * {hm}) + {self.rd(ra, pc)}'))
        if op == 1:
            p = f'(uint32_t)(((int64_t)(int32_t){self.rd(rn, pc)} * {hm}) >> 16)'
            if x:  # SMULWy
                return Insn('op', self.wr(rd, p))
            return Insn('op', self.wr(rd, f'{p} + {self.rd(ra, pc)}'))  # SMLAWy
        if op == 2:  # SMLALxy: RdHi = rd, RdLo = ra
            return Insn('op', '{ ' + f'uint64_t acc = ((uint64_t)(uint32_t)c->x[{rd}] << 32 | (uint32_t)c->x[{ra}]) '
                        f'+ (uint64_t)(int64_t)({hn} * {hm}); ' + self.wr(ra, 'acc') + ' ' +
                        self.wr(rd, 'acc >> 32') + ' }')
        return Insn('op', self.wr(rd, f'(uint32_t)({hn} * {hm})'))  # SMULxy

    # ------------------------------------------------------------ multiply

    def multiply(self, w, pc):
        op, S = bits(w, 21, 3), bits(w, 20, 1)
        rd, ra, rm, rn = bits(w, 16, 4), bits(w, 12, 4), bits(w, 8, 4), bits(w, 0, 4)
        n, m = self.rd(rn, pc), self.rd(rm, pc)
        if op in (0, 1, 3):
            expr = {0: f'{n} * {m}', 1: f'{n} * {m} + {self.rd(ra, pc)}',
                    3: f'{self.rd(ra, pc)} - {n} * {m}'}[op]
            if op == 3 and S:
                raise Unsupported('mls S')
            if S:
                return Insn('op', '{ ' + f'uint32_t r_ = {expr}; ' + self.wr(rd, 'r_') +
                            ' c->nzcv = (c->nzcv & 0x30000000u) | MKFLAGS(r_ >> 31, r_ == 0, 0, 0); }')
            return Insn('op', self.wr(rd, expr))
        if op == 2:  # UMAAL
            lo, hi = ra, rd
            return Insn('op', '{ ' + f'uint64_t r_ = (uint64_t){n} * {m} + (uint32_t)c->x[{lo}] + '
                        f'(uint32_t)c->x[{hi}]; ' + self.wr(lo, 'r_') + ' ' + self.wr(hi, 'r_ >> 32') + ' }')
        if op >= 4:  # UMULL UMLAL SMULL SMLAL: RdLo = ra (12), RdHi = rd (16)
            signed, acc = op & 2, op & 1
            prod = f'(uint64_t)((int64_t)(int32_t){n} * (int64_t)(int32_t){m})' if signed else \
                f'(uint64_t){n} * (uint64_t){m}'
            if acc:
                prod = f'{prod} + ((uint64_t)(uint32_t)c->x[{rd}] << 32 | (uint32_t)c->x[{ra}])'
            flags = (' c->nzcv = (c->nzcv & 0x30000000u) | MKFLAGS(r_ >> 63, r_ == 0, 0, 0);' if S else '')
            return Insn('op', '{ ' + f'uint64_t r_ = {prod}; ' + self.wr(ra, 'r_') + ' ' +
                        self.wr(rd, 'r_ >> 32') + flags + ' }')
        raise Unsupported('multiply')

    # ------------------------------------------------------------ synchronization

    def sync(self, w, pc):
        rn, rt, rt2 = bits(w, 16, 4), bits(w, 12, 4), bits(w, 0, 4)
        op = bits(w, 20, 4)
        if bits(w, 23, 1) == 0:
            raise Unsupported('swp')
        size = bits(w, 21, 2)  # 0 word, 1 doubleword, 2 byte, 3 halfword
        L = bits(w, 20, 1)
        kind = bits(w, 8, 2)  # 3: ldrex/strex, 2: ldaex/stlex, 0: lda/stl
        nbits = {0: 32, 1: 64, 2: 8, 3: 16}[size]
        a = f'M32((uint32_t)c->x[{rn}])'
        if kind == 0:
            if size == 1:
                raise Unsupported('lda doubleword')
            if L:
                return Insn('op', self.wr(rt, f'lda{nbits}({a})'))
            return Insn('op', f'stl{nbits}({a}, (uint32_t)c->x[{rt2}]);')
        if kind == 1:
            raise Unsupported('sync kind 1')
        if L:
            if size == 1:  # LDREXD rt, rt+1
                return Insn('op', '{ ' + f'uint64_t v_ = ldx64(c, {a}); ' + self.wr(rt, 'v_') + ' ' +
                            self.wr(rt + 1, 'v_ >> 32') + ' }')
            return Insn('op', self.wr(rt, f'ldx{nbits}(c, {a})'))
        # STREX rd, rt, [rn]: rd = bits 12..15, rt = bits 0..3
        rd = rt
        if size == 1:
            v = f'((uint64_t)(uint32_t)c->x[{rt2 + 1}] << 32 | (uint32_t)c->x[{rt2}])'
        else:
            v = f'(uint32_t)c->x[{rt2}]'
        fence = ' __atomic_thread_fence(__ATOMIC_SEQ_CST);' if kind == 2 else ''
        return Insn('op', '{ ' + f'uint32_t st_ = stx{nbits}(c, {a}, {v});{fence} ' + self.wr(rd, 'st_') + ' }')

    # ------------------------------------------------------------ loads / stores

    def addr_mode(self, rn, off_expr, U, P, W, pc):
        """(ea statement, writeback statement or '') for the P/U/W addressing modes."""
        base = self.rd(rn, pc)
        sign = '+' if U else '-'
        off = f'{base} {sign} {off_expr}' if off_expr != '0u' else base
        if P:
            ea = f'uint32_t ea = {off};'
            wb = self.wr(rn, 'ea') if W else ''
        else:
            ea = f'uint32_t ea = {base};'
            wb = self.wr(rn, f'ea {sign} {off_expr}') if off_expr != '0u' else ''
        if wb and rn == PC:
            raise Unsupported('writeback to pc')
        return ea, wb

    def load_store(self, w, pc, rt, rn, off_expr, U, P, W, L, nbits, signed=False):
        ea, wb = self.addr_mode(rn, off_expr, U, P, W, pc)
        if not L:
            v = self.rd(rt, pc) if rt != PC else u32(pc + 8)
            return Insn('op', f'{{ {ea} ST{nbits}(M32(ea), {v}); {wb} }}')
        if nbits == 32:
            ld = 'LD32(M32(ea))'
        elif signed:
            ld = f'(uint32_t)(int32_t)(int{nbits}_t)LD{nbits}(M32(ea))'
        else:
            ld = f'LD{nbits}(M32(ea))'
        if rt == PC:
            # `ldr pc, [sp], #4` is `pop {pc}`: a return; anything else (a table, a pointer) an indirect branch
            if rn == SP and not P and U and off_expr == '0x4u':
                return Insn('ret', code=f'{{ {ea} uint32_t v_ = {ld}; {wb} c->pc = v_; }}')
            return Insn('br', code=f'{{ {ea} uint32_t v_ = {ld}; {wb} c->pc = v_; }}', target='c->pc')
        # writeback before the register load, so a load into rn wins
        return Insn('op', f'{{ {ea} uint32_t v_ = {ld}; {wb} {self.wr(rt, "v_")} }}')

    def ldst_word(self, w, pc, reg):
        P, U, B, W, L = (bits(w, 24, 1), bits(w, 23, 1), bits(w, 22, 1), bits(w, 21, 1), bits(w, 20, 1))
        rn, rt = bits(w, 16, 4), bits(w, 12, 4)
        if not P and W:  # LDRT / STRT (unprivileged): the same for a user program
            W = 0
        if reg:
            val, _ = self.shift_imm(self.rd(bits(w, 0, 4), pc), bits(w, 5, 2), bits(w, 7, 5))
            off = f'({val})'
        else:
            imm = bits(w, 0, 12)
            if rn == PC and P and not W:  # literal: the address is a constant
                a = (pc + 8 + (imm if U else -imm)) & 0xFFFFFFFF
                if rt == PC:
                    return Insn('br', code=f'c->pc = LD32(M32({u32(a)}));', target='c->pc')
                ld = f'LD{8 if B else 32}(M32({u32(a)}))'
                if L:
                    return Insn('op', self.wr(rt, ld))
            off = u32(imm)
        return self.load_store(w, pc, rt, rn, off, U, P, W, L, 8 if B else 32)

    def extra_ldst(self, w, pc):
        P, U, I, W, L = (bits(w, 24, 1), bits(w, 23, 1), bits(w, 22, 1), bits(w, 21, 1), bits(w, 20, 1))
        rn, rt, op2 = bits(w, 16, 4), bits(w, 12, 4), bits(w, 5, 2)
        if not P and W:
            raise Unsupported('ldrht/strht')
        off = u32((bits(w, 8, 4) << 4) | bits(w, 0, 4)) if I else f'(uint32_t)c->x[{bits(w, 0, 4)}]'
        if op2 == 1:  # STRH / LDRH
            return self.load_store(w, pc, rt, rn, off, U, P, W, L, 16)
        if L:  # LDRSB (2) / LDRSH (3)
            return self.load_store(w, pc, rt, rn, off, U, P, W, L, 8 if op2 == 2 else 16, signed=True)
        if rt & 1 or rt == 14:
            raise Unsupported('ldrd/strd odd rt')
        ea, wb = self.addr_mode(rn, off, U, P, W, pc)
        if op2 == 2:  # LDRD
            return Insn('op', f'{{ {ea} uint32_t a_ = LD32(M32(ea)), b_ = LD32(M32(ea + 4)); {wb} '
                              f'{self.wr(rt, "a_")} {self.wr(rt + 1, "b_")} }}')
        return Insn('op', f'{{ {ea} ST32(M32(ea), {self.rd(rt, pc)}); ST32(M32(ea + 4), {self.rd(rt + 1, pc)}); '
                          f'{wb} }}')  # STRD

    def ldm_stm(self, w, pc):
        P, U, S, W, L = (bits(w, 24, 1), bits(w, 23, 1), bits(w, 22, 1), bits(w, 21, 1), bits(w, 20, 1))
        rn, regs = bits(w, 16, 4), [r for r in range(16) if w >> r & 1]
        if S:
            raise Unsupported('ldm/stm user registers')
        if not regs or rn == PC:
            raise Unsupported('ldm/stm form')
        n = len(regs)
        # lowest register at the lowest address: IA starts at rn, IB rn+4, DA rn-4n+4, DB rn-4n
        start = {(0, 1): '0', (1, 1): '4', (0, 0): f'-{4 * n - 4}', (1, 0): f'-{4 * n}'}[(P, U)]
        base = f'(uint32_t)c->x[{rn}]'
        lines = [f'uint32_t ea = {base} + (uint32_t)({start});']
        new_base = f'{base} + {4 * n}u' if U else f'{base} - {4 * n}u'
        if L:
            for i, r in enumerate(regs):
                lines.append(f'uint32_t v{r}_ = LD32(M32(ea + {4 * i}));')
            if W and rn not in regs:
                lines.append(self.wr(rn, new_base))
            for r in regs:
                if r != PC:
                    lines.append(self.wr(r, f'v{r}_'))
            if PC in regs:
                lines.append('c->pc = v15_;')
                code = '{ ' + ' '.join(lines) + ' }'
                if rn == SP and W and P == 0 and U == 1:  # pop {..., pc}
                    return Insn('ret', code=code)
                return Insn('br', code=code, target='c->pc')
            return Insn('op', '{ ' + ' '.join(lines) + ' }')
        for i, r in enumerate(regs):
            lines.append(f'ST32(M32(ea + {4 * i}), {self.rd(r, pc) if r != PC else u32(pc + 8)});')
        if W:
            lines.insert(1, f'uint32_t nb_ = {new_base};')
            lines.append(self.wr(rn, 'nb_'))
        return Insn('op', '{ ' + ' '.join(lines) + ' }')

    # ------------------------------------------------------------ media

    def media(self, w, pc):
        op1, op2 = bits(w, 20, 5), bits(w, 5, 3)
        rd, rn, rm, ra = bits(w, 12, 4), bits(w, 16, 4), bits(w, 0, 4), bits(w, 12, 4)
        if op1 >> 3 == 0:
            raise Unsupported('parallel add/sub')
        if op1 >> 3 == 1:  # packing, unpacking, saturation, reversal
            return self.pack(w, pc)
        if op1 >> 3 == 2:  # signed multiplies (SMMUL, SMLAD, SDIV, UDIV...)
            rd16, ra12, rm8, rn0 = bits(w, 16, 4), bits(w, 12, 4), bits(w, 8, 4), bits(w, 0, 4)
            n, m = self.rd(rn0, pc), self.rd(rm8, pc)
            if op1 == 0b10001 and op2 == 0:
                return Insn('op', self.wr(rd16, f'sdiv32({n}, {m})'))
            if op1 == 0b10011 and op2 == 0:
                return Insn('op', self.wr(rd16, f'udiv32({n}, {m})'))
            if op1 == 0b10101 and op2 >> 1 == 0:  # SMMUL / SMMLA (R: round)
                r = ' + 0x80000000ll' if op2 & 1 else ''
                acc = '' if ra12 == 15 else f'((int64_t)(int32_t){self.rd(ra12, pc)} << 32) + '
                return Insn('op', self.wr(rd16, f'(uint32_t)(({acc}(int64_t)(int32_t){n} * (int32_t){m}{r}) >> 32)'))
            if op1 == 0b10101 and op2 >> 1 == 3:  # SMMLS
                r = ' + 0x80000000ll' if op2 & 1 else ''
                return Insn('op', self.wr(rd16, f'(uint32_t)((((int64_t)(int32_t){self.rd(ra12, pc)} << 32) - '
                                                f'(int64_t)(int32_t){n} * (int32_t){m}{r}) >> 32)'))
            raise Unsupported('signed multiply media')
        if op1 == 0b11000 and op2 == 0:
            raise Unsupported('usad8')
        if op1 >> 1 in (0b1101, 0b1111) and op2 & 3 == 2:  # SBFX / UBFX
            lsb, wm1 = bits(w, 7, 5), bits(w, 16, 5)
            v = self.rd(rm, pc)
            if op1 >> 1 == 0b1111:
                return Insn('op', self.wr(rd, f'({v} >> {lsb}) & {u32(ones(wm1 + 1))}'))
            width = wm1 + 1
            if lsb + width > 32:
                raise Unsupported('sbfx past bit 31')
            return Insn('op', self.wr(rd, f'(uint32_t)((int32_t)({v} << {32 - lsb - width}) >> {32 - width})'))
        if op1 >> 1 == 0b1110 and op2 & 3 == 0:  # BFC / BFI
            lsb, msb = bits(w, 7, 5), bits(w, 16, 5)
            if msb < lsb:
                raise Unsupported('bfi msb < lsb')
            mask = ones(msb - lsb + 1) << lsb
            d = self.rd(rd, pc)
            if rm == 15:
                return Insn('op', self.wr(rd, f'{d} & {u32(~mask)}'))
            return Insn('op', self.wr(rd, f'({d} & {u32(~mask)}) | (({self.rd(rm, pc)} << {lsb}) & {u32(mask)})'))
        if op1 == 0b11111 and op2 == 7:  # UDF
            return Insn('trap', f'rt_udf(c, {u32(pc)});')
        raise Unsupported(f'media {w:08x}')

    def pack(self, w, pc):
        op1, op2 = bits(w, 20, 3), bits(w, 5, 3)
        rd, rn, rm = bits(w, 12, 4), bits(w, 16, 4), bits(w, 0, 4)
        m = self.rd(rm, pc)
        if op1 == 0 and op2 & 1 == 0:  # PKHBT / PKHTB
            imm, tb = bits(w, 7, 5), bits(w, 6, 1)
            n = self.rd(rn, pc)
            if tb:
                sh = f'(uint32_t)((int32_t){m} >> {imm or 31})'
                return Insn('op', self.wr(rd, f'({n} & 0xffff0000u) | ({sh} & 0xffffu)'))
            return Insn('op', self.wr(rd, f'({n} & 0xffffu) | (({m} << {imm}) & 0xffff0000u)'))
        if op2 == 3:  # extends (with add when rn != 15), rotation in bits 10..11
            rot = bits(w, 10, 2) * 8
            v = f'ROR32({m}, {rot})' if rot else m
            ext = {0b010: f'(uint32_t)(int32_t)(int8_t){v}', 0b011: f'(uint32_t)(int32_t)(int16_t){v}',
                   0b110: f'(uint32_t)(uint8_t){v}', 0b111: f'(uint32_t)(uint16_t){v}'}.get(op1)
            if ext is None and op1 in (0b000, 0b100):  # SXTB16 / UXTB16 (SXTAB16 / UXTAB16 with rn): bytes 0 and 2 to halves
                if op1 == 0b100:
                    lo, hi = f'({v} & 0xffu)', f'(({v} >> 16) & 0xffu)'
                else:
                    lo, hi = f'(uint32_t)(int32_t)(int8_t){v}', f'(uint32_t)(int32_t)(int8_t)({v} >> 16)'
                if rn != 15:
                    n = self.rd(rn, pc)
                    lo, hi = f'({n} + {lo})', f'(({n} >> 16) + {hi})'
                return Insn('op', self.wr(rd, f'(({lo}) & 0xffffu) | ((({hi}) & 0xffffu) << 16)'))
            if ext is None:
                raise Unsupported('extend 16')
            if rn == 15:
                return Insn('op', self.wr(rd, ext))
            return Insn('op', self.wr(rd, f'{self.rd(rn, pc)} + {ext}'))
        if op1 == 0b011 and op2 == 1:
            return Insn('op', self.wr(rd, f'__builtin_bswap32({m})'))  # REV
        if op1 == 0b011 and op2 == 5:
            return Insn('op', self.wr(rd, f'rev16_32({m})'))  # REV16
        if op1 == 0b111 and op2 == 1:
            return Insn('op', self.wr(rd, f'rbit32({m})'))  # RBIT
        if op1 == 0b111 and op2 == 5:  # REVSH
            return Insn('op', self.wr(rd, f'(uint32_t)(int32_t)(int16_t)__builtin_bswap16((uint16_t){m})'))
        if op1 == 0 and op2 == 5:
            raise Unsupported('sel')
        if op1 & 0b010 and op2 & 1 == 0:  # SSAT / USAT
            sat, imm, sh = bits(w, 16, 5), bits(w, 7, 5), bits(w, 6, 1)
            if sh:
                v = f'(int32_t){m} >> {imm or 31}'
            else:
                v = f'(int32_t)({m} << {imm})'
            if op1 & 0b100:  # USAT
                return Insn('op', self.wr(rd, f'a32_usat({v}, {sat})'))
            return Insn('op', self.wr(rd, f'a32_ssat({v}, {sat + 1})'))
        raise Unsupported(f'pack {w:08x}')

    # ------------------------------------------------------------ coprocessor / svc

    def coproc(self, w, pc):
        if bits(w, 24, 4) == 0xF:
            return Insn('op', f'rt_svc(c, {bits(w, 0, 24)}, {u32(pc)});')
        cp = bits(w, 8, 4)
        if cp in (10, 11):
            return self.vfp(w, pc)
        if cp == 15 and bits(w, 24, 2) == 2 and bits(w, 4, 1):  # MRC / MCR p15
            L, opc1, crn, rt, opc2, crm = (bits(w, 20, 1), bits(w, 21, 3), bits(w, 16, 4), bits(w, 12, 4),
                                            bits(w, 5, 3), bits(w, 0, 4))
            key = (opc1, crn, crm, opc2)
            if L:
                src = {(0, 13, 0, 3): '(uint32_t)c->tpidrro', (0, 13, 0, 2): '(uint32_t)c->tpidr',
                       (0, 14, 0, 0): '19200000u'}.get(key)
                if src is None:
                    raise Unsupported(f'mrc {key}')
                return Insn('op', self.wr(rt, src))
            if key == (0, 13, 0, 2):
                return Insn('op', f'c->tpidr = (uint32_t)c->x[{rt}];')
            if key == (0, 7, 10, 5) or key[1] == 7:  # barriers / cache maintenance by CP15
                return Insn('op', '__atomic_thread_fence(__ATOMIC_SEQ_CST);')
            raise Unsupported(f'mcr {key}')
        if cp == 15 and bits(w, 21, 7) == 0b1100010 and bits(w, 20, 1):  # MRRC p15 (counters)
            opc1, crm, rt, rt2 = bits(w, 4, 4), bits(w, 0, 4), bits(w, 12, 4), bits(w, 16, 4)
            if crm == 14 and opc1 in (0, 1):  # CNTPCT / CNTVCT
                return Insn('op', '{ uint64_t t_ = rt_ticks(); ' + self.wr(rt, 't_') + ' ' +
                            self.wr(rt2, 't_ >> 32') + ' }')
        raise Unsupported(f'coproc {w:08x}')

    # ------------------------------------------------------------ unconditional space

    def uncond(self, w, pc):
        if bits(w, 25, 3) == 0b101:  # BLX (immediate): to Thumb code
            t = (pc + 8 + (sext(bits(w, 0, 24), 24) << 2) + (bits(w, 24, 1) << 1)) & 0xFFFFFFFF
            return Insn('bl', target=t | 1)
        if (w & 0xFFFFFFF0) == 0xF57FF050 or (w & 0xFFFFFFF0) == 0xF57FF040:  # DMB / DSB
            return Insn('op', '__atomic_thread_fence(__ATOMIC_SEQ_CST);')
        if (w & 0xFFFFFFF0) == 0xF57FF060:  # ISB
            return Insn('op', '/* isb */')
        if w == 0xF57FF01F:  # CLREX
            return Insn('op', 'c->excl_addr = ~0ull;')
        if (w & 0xFD70F000) == 0xF550F000 or (w & 0xFD30F000) == 0xF510F000 or (w & 0xFF70F000) == 0xF450F000:
            return Insn('op', '/* pld / pli */')
        if bits(w, 25, 3) == 0b001:
            return self.neon_dp(w)
        if bits(w, 24, 4) == 0b0100 and not bits(w, 20, 1):
            return self.neon_ldst(w, pc)
        if bits(w, 24, 4) == 0b1110 and bits(w, 9, 3) == 0b101 and not bits(w, 4, 1):
            return self.vfp_v8(w, pc)
        raise Unsupported(f'uncond {w:08x}')

    # ------------------------------------------------------------ VFP (floating point)
    # The extension registers live in Cpu.v as one byte array: Dn at byte 8n, Sn at byte 4n (S2n / S2n+1 are Dn's
    # low / high halves), Qn = Cpu.v[n]. a32.h names them S_(n), D_(n) (and SU_ / DU_ for their bits). The arithmetic
    # goes through simd.h's ARM-exact helpers (NaN rules, FZ, rounding mode from Cpu.fpcr: FPSCR's control bits sit
    # where FPCR's do); FPSCR's NZCV (VCMP's result) is kept in Cpu.fpsr bits 31..28, as AArch64's FPSR keeps it.

    @staticmethod
    def vreg(w, hi_pos, lo_bit, dbl):
        """Register number from a 4-bit field at hi_pos and its extra bit: D:Vd for doubles, Vd:D for singles."""
        v, x = bits(w, hi_pos, 4), bits(w, lo_bit, 1)
        return (x << 4) | v if dbl else (v << 1) | x

    @staticmethod
    def fr(n, dbl):
        return f'D_({n})' if dbl else f'S_({n})'

    def vfp(self, w, pc):
        op = bits(w, 25, 3)
        if op == 0b110:
            if bits(w, 21, 4) == 0b0010:  # 64-bit transfers (VMOV two core registers <-> two singles / a double)
                return self.vfp_mov64(w, pc)
            return self.vfp_ldst(w, pc)
        if op == 0b111 and bits(w, 24, 1) == 0:
            if bits(w, 4, 1):
                return self.vfp_xfer(w, pc)
            return self.vfp_dp(w, pc)
        raise Unsupported(f'vfp {w:08x}')

    def vfp_ldst(self, w, pc):
        P, U, Wb, L = bits(w, 24, 1), bits(w, 23, 1), bits(w, 21, 1), bits(w, 20, 1)
        rn, dbl, imm8 = bits(w, 16, 4), bits(w, 8, 1), bits(w, 0, 8)
        d = self.vreg(w, 12, 22, dbl)
        size = 8 if dbl else 4
        if P and not Wb:  # VLDR / VSTR
            off = imm8 * 4
            if rn == PC:
                a = ((pc + 8) & ~3) + (off if U else -off)
                ea = u32(a)
            else:
                ea = f'(uint32_t)c->x[{rn}] {"+" if U else "-"} {off}u'
            reg = f'DU_({d})' if dbl else f'SU_({d})'
            if L:
                return Insn('op', f'{reg} = LD{size * 8}(M32({ea}));')
            return Insn('op', f'ST{size * 8}(M32({ea}), {reg});')
        # VLDM / VSTM / VPUSH / VPOP: IA (P=0, U=1) or DB with writeback (P=1, U=0, W=1)
        if P == U or (P and not Wb):
            raise Unsupported('vldm form')
        if rn == PC:
            raise Unsupported('vldm pc')
        n = imm8 // 2 if dbl else imm8  # (an odd imm8 with doubles is FLDMX / FSTMX: the extra word is skipped)
        if not n or d + n > (32 if dbl else 32):
            raise Unsupported('vldm count')
        base = f'(uint32_t)c->x[{rn}]'
        lines = [f'uint32_t ea = {base}' + (f' - {imm8 * 4}u;' if not U else ';')]
        for i in range(n):
            reg = f'DU_({d + i})' if dbl else f'SU_({d + i})'
            a = f'M32(ea + {i * size})'
            lines.append(f'{reg} = LD{size * 8}({a});' if L else f'ST{size * 8}({a}, {reg});')
        if Wb:
            lines.append(self.wr(rn, f'{base} {"+" if U else "-"} {imm8 * 4}u'))
        return Insn('op', '{ ' + ' '.join(lines) + ' }')

    def vfp_mov64(self, w, pc):
        L, rt2, rt, dbl = bits(w, 20, 1), bits(w, 16, 4), bits(w, 12, 4), bits(w, 8, 1)
        if PC in (rt, rt2):
            raise Unsupported('vmov64 pc')
        if dbl:
            m = self.vreg(w, 0, 5, True)
            if L:
                return Insn('op', '{ ' + f'uint64_t v_ = DU_({m}); ' + self.wr(rt, 'v_') + ' ' +
                            self.wr(rt2, 'v_ >> 32') + ' }')
            return Insn('op', f'DU_({m}) = (uint64_t)(uint32_t)c->x[{rt2}] << 32 | (uint32_t)c->x[{rt}];')
        m = self.vreg(w, 0, 5, False)
        if m == 31:
            raise Unsupported('vmov64 s31')
        if L:
            return Insn('op', '{ ' + f'uint32_t a_ = SU_({m}), b_ = SU_({m + 1}); ' + self.wr(rt, 'a_') + ' ' +
                        self.wr(rt2, 'b_') + ' }')
        return Insn('op', f'SU_({m}) = (uint32_t)c->x[{rt}]; SU_({m + 1}) = (uint32_t)c->x[{rt2}];')

    def vfp_xfer(self, w, pc):
        L, C, op = bits(w, 20, 1), bits(w, 8, 1), bits(w, 21, 3)
        rt = bits(w, 12, 4)
        if not C and op == 0:  # VMOV core <-> single
            n = self.vreg(w, 16, 7, False)
            if L:
                return Insn('op', self.wr(rt, f'SU_({n})'))
            return Insn('op', f'SU_({n}) = {self.rd(rt, pc)};')
        if not C and op == 7:  # VMRS / VMSR
            reg = bits(w, 16, 4)
            if L:
                if reg == 1:  # FPSCR
                    if rt == PC:  # VMRS APSR_nzcv, FPSCR
                        return Insn('op', 'c->nzcv = (uint32_t)c->fpsr & 0xf0000000u;')
                    return Insn('op', self.wr(rt, '(uint32_t)(c->fpcr | c->fpsr)'))
                val = {0: '0x41034000u', 6: '0x10110222u', 7: '0x11111111u', 8: '0x40000000u',
                       5: '0x02122222u'}.get(reg)  # FPSID, MVFR1, MVFR0, FPEXC (EN), MVFR2
                if val is None:
                    raise Unsupported('vmrs reg')
                return Insn('op', self.wr(rt, val))
            if reg == 1:
                return Insn('op', f'{{ uint32_t v_ = {self.rd(rt, pc)}; c->fpcr = v_ & 0x07c00000u; '
                                  f'c->fpsr = v_ & 0xf800009fu; }}')
            if reg == 8:
                return Insn('op', '/* vmsr fpexc */')
            raise Unsupported('vmsr reg')
        if C and not L and not bits(w, 23, 1):  # VMOV core -> scalar (a lane of Dd)
            dn = self.vreg(w, 16, 7, True)
            opc = (bits(w, 21, 2) << 2) | bits(w, 5, 2)
            if opc & 0b1000:
                return Insn('op', f'((uint8_t *)c->v)[{dn * 8 + (opc & 7)}] = (uint8_t){self.rd(rt, pc)};')
            if opc & 0b1:
                return Insn('op', f'((sa16 *)c->v)[{dn * 4 + ((opc >> 1) & 3)}] = (uint16_t){self.rd(rt, pc)};')
            if opc & 0b11 == 0:
                return Insn('op', f'SU_({dn * 2 + ((opc >> 2) & 1)}) = {self.rd(rt, pc)};')
            raise Unsupported('vmov scalar')
        if C and L:  # VMOV scalar -> core
            dn = self.vreg(w, 16, 7, True)
            U = bits(w, 23, 1)
            opc = (bits(w, 21, 2) << 2) | bits(w, 5, 2)
            if opc & 0b1000:
                v = f'((uint8_t *)c->v)[{dn * 8 + (opc & 7)}]'
                return Insn('op', self.wr(rt, v if U else f'(uint32_t)(int32_t)(int8_t){v}'))
            if opc & 0b1:
                v = f'((sa16 *)c->v)[{dn * 4 + ((opc >> 1) & 3)}]'
                return Insn('op', self.wr(rt, v if U else f'(uint32_t)(int32_t)(int16_t){v}'))
            if opc & 0b11 == 0 and not U:
                return Insn('op', self.wr(rt, f'SU_({dn * 2 + ((opc >> 2) & 1)})'))
            raise Unsupported('vmov scalar to core')
        if C and not L and bits(w, 23, 1):  # VDUP (core register)
            dn = self.vreg(w, 16, 7, True)
            Q, b, e = bits(w, 21, 1), bits(w, 22, 1), bits(w, 5, 1)
            v = self.rd(rt, pc)
            word = {(0, 0): v, (0, 1): f'((uint32_t)(uint16_t){v} * 0x10001u)',
                    (1, 0): f'((uint32_t)(uint8_t){v} * 0x01010101u)'}.get((b, e))
            if word is None:
                raise Unsupported('vdup size')
            n = 2 if Q else 1
            if Q and dn & 1:
                raise Unsupported('vdup odd q')
            return Insn('op', '{ ' + f'uint64_t v_ = (uint64_t){word} * 0x100000001ull; ' +
                        ' '.join(f'DU_({dn + i}) = v_;' for i in range(n)) + ' }')
        raise Unsupported(f'vfp xfer {w:08x}')

    def vfp_dp(self, w, pc):
        dbl = bits(w, 8, 1)
        sfx = 'd' if dbl else 's'
        T = 'double' if dbl else 'float'
        opc1 = (bits(w, 23, 1) << 2) | bits(w, 20, 2)
        op6 = bits(w, 6, 1)
        d, n, m = self.vreg(w, 12, 22, dbl), self.vreg(w, 16, 7, dbl), self.vreg(w, 0, 5, dbl)
        D, N, M = self.fr(d, dbl), self.fr(n, dbl), self.fr(m, dbl)
        opf = f'op_{sfx}'
        neg = f'neg_{sfx}'
        if opc1 == 0:  # VMLA / VMLS: d +/- (n * m), two roundings
            p = f'{opf}(c, FOP_MUL, {N}, {M}, 0)'
            return Insn('op', f'{D} = {opf}(c, FOP_ADD, {D}, {neg + "(" + p + ")" if op6 else p}, 0);')
        if opc1 == 1:  # VNMLS (op 0): -d + n*m ; VNMLA (op 1): -d - n*m
            p = f'{opf}(c, FOP_MUL, {N}, {M}, 0)'
            return Insn('op', f'{D} = {opf}(c, FOP_ADD, {neg}({D}), {neg + "(" + p + ")" if op6 else p}, 0);')
        if opc1 == 2:  # VMUL / VNMUL
            p = f'{opf}(c, FOP_MUL, {N}, {M}, 0)'
            return Insn('op', f'{D} = {neg + "(" + p + ")" if op6 else p};')
        if opc1 == 3:  # VADD / VSUB
            return Insn('op', f'{D} = {opf}(c, {"FOP_SUB" if op6 else "FOP_ADD"}, {N}, {M}, 0);')
        if opc1 == 4 and not op6:  # VDIV
            return Insn('op', f'{D} = {opf}(c, FOP_DIV, {N}, {M}, 0);')
        if opc1 == 5:  # VFNMS (op 0): -d + n*m ; VFNMA (op 1): -d - n*m (fused)
            nn = f'{neg}({N})' if op6 else N
            return Insn('op', f'{D} = {opf}(c, FOP_MADD, {neg}({D}), {nn}, {M});')
        if opc1 == 6:  # VFMA (op 0): d + n*m ; VFMS (op 1): d - n*m (fused)
            nn = f'{neg}({N})' if op6 else N
            return Insn('op', f'{D} = {opf}(c, FOP_MADD, {D}, {nn}, {M});')
        if opc1 != 7:
            raise Unsupported('vfp dp opc1')
        opc2, opc3 = bits(w, 16, 4), bits(w, 6, 2)
        if not op6:  # VMOV (immediate): VFPExpandImm
            imm8 = (bits(w, 16, 4) << 4) | bits(w, 0, 4)
            sign, b6, low = imm8 >> 7, (imm8 >> 6) & 1, imm8 & 0x3F
            if dbl:
                v = (sign << 63) | ((b6 ^ 1) << 62) | ((0xFF if b6 else 0) << 54) | (low << 48)
                return Insn('op', f'DU_({d}) = 0x{v:x}ull;')
            v = (sign << 31) | ((b6 ^ 1) << 30) | ((0x1F if b6 else 0) << 25) | (low << 19)
            return Insn('op', f'SU_({d}) = 0x{v:x}u;')
        if opc2 == 0:
            if opc3 == 1:  # VMOV (register)
                return Insn('op', f'{D} = {M};' if not dbl else f'DU_({d}) = DU_({m});')
            return Insn('op', f'DU_({d}) = DU_({m}) & ~(1ull << 63);' if dbl else
                        f'SU_({d}) = SU_({m}) & ~(1u << 31);')  # VABS
        if opc2 == 1:
            if opc3 == 1:  # VNEG
                return Insn('op', f'DU_({d}) = DU_({m}) ^ (1ull << 63);' if dbl else
                            f'SU_({d}) = SU_({m}) ^ (1u << 31);')
            return Insn('op', f'{D} = {opf}(c, FOP_SQRT, {M}, 0, 0);')  # VSQRT
        if opc2 in (4, 5):  # VCMP / VCMPE (5: with zero)
            b = f'({T})0' if opc2 == 5 else M
            return Insn('op', f'c->fpsr = (c->fpsr & 0x0fffffffu) | cmp_{sfx}(c, {D}, {b});')
        if opc2 == 7 and opc3 == 3:  # VCVT between double and single (the destination is the other precision)
            if dbl:
                return Insn('op', f'S_({self.vreg(w, 12, 22, False)}) = simd_d2s(c, {M});')
            return Insn('op', f'D_({self.vreg(w, 12, 22, True)}) = simd_s2d(c, {M});')
        if opc2 in (6, 7) and opc3 in (1, 3):  # VRINTR (6, op 0) / VRINTZ (6, op 1) / VRINTX (7, op 0)
            rm = {(6, 1): 6, (6, 3): 3, (7, 1): 5}.get((opc2, opc3))
            if rm is None:
                raise Unsupported('vrint')
            return Insn('op', f'{D} = frint_{sfx}(c, {M}, {rm});')
        if opc2 == 8:  # VCVT integer (in Sm) -> FP
            sm = self.vreg(w, 0, 5, False)
            signed = bits(w, 7, 1)
            v = f'(uint64_t)(int64_t)(int32_t)SU_({sm})' if signed else f'(uint64_t)SU_({sm})'
            return Insn('op', f'{D} = fromint_{sfx}(c, {v}, 64, {0 if signed else 1}, 0);')
        if opc2 in (12, 13):  # VCVT FP -> integer (in Sd): 12 unsigned, 13 signed; op bit 7: toward zero
            sd = self.vreg(w, 12, 22, False)
            rm = '3' if bits(w, 7, 1) else '(int)((c->fpcr >> 22) & 3)'
            return Insn('op', f'SU_({sd}) = (uint32_t)toint_{sfx}(c, {M}, {rm}, 0, 32, {1 if opc2 == 12 else 0});')
        if opc2 in (10, 11, 14, 15):  # VCVT between FP and fixed point, in place
            to_fixed, uns, sx = bits(w, 18, 1), bits(w, 16, 1), bits(w, 7, 1)
            size = 32 if sx else 16
            fbits = size - ((bits(w, 0, 4) << 1) | bits(w, 5, 1))
            if fbits < 0:
                raise Unsupported('vcvt fixed fbits')
            reg = f'DU_({d})' if dbl else f'SU_({d})'
            if to_fixed:
                r = f'toint_{sfx}(c, {D}, 3, {fbits}, {size}, {uns})'
                r = f'(uint64_t)(int64_t)(int{size}_t){r}' if not uns else f'(uint64_t)(uint{size}_t){r}'
                return Insn('op', f'{reg} = {"(uint32_t)" if not dbl else ""}{r};')
            src = f'(uint{size}_t){reg}' if uns else f'(int64_t)(int{size}_t){reg}'
            return Insn('op', f'{D} = fromint_{sfx}(c, (uint64_t){src}, 64, {uns}, {fbits});')
        raise Unsupported(f'vfp dp {w:08x}')

    def vfp_v8(self, w, pc):
        """ARMv8's unconditional FP instructions: VSEL, VMAXNM / VMINNM, VRINTA/N/P/M, VCVTA/N/P/M."""
        dbl = bits(w, 8, 1)
        sfx = 'd' if dbl else 's'
        d, n, m = self.vreg(w, 12, 22, dbl), self.vreg(w, 16, 7, dbl), self.vreg(w, 0, 5, dbl)
        D, N, M = self.fr(d, dbl), self.fr(n, dbl), self.fr(m, dbl)
        if not bits(w, 23, 1):  # VSEL: eq, vs, ge, gt
            cc = {0: 'COND_EQ(c)', 1: 'COND_VS(c)', 2: 'COND_GE(c)', 3: 'COND_GT(c)'}[bits(w, 20, 2)]
            return Insn('op', f'{D} = {cc} ? {N} : {M};')
        if bits(w, 20, 2) == 0:  # VMAXNM / VMINNM
            op = 'FOP_MINNM' if bits(w, 6, 1) else 'FOP_MAXNM'
            return Insn('op', f'{D} = minmax_{sfx}(c, {op}, fz_{sfx}(c, {N}), fz_{sfx}(c, {M}));')
        if bits(w, 20, 2) == 3 and bits(w, 18, 2) == 2 and bits(w, 6, 2) == 1:  # VRINTA/N/P/M
            rm = {0: 4, 1: 0, 2: 1, 3: 2}[bits(w, 16, 2)]
            return Insn('op', f'{D} = frint_{sfx}(c, {M}, {rm});')
        if bits(w, 20, 2) == 3 and bits(w, 18, 2) == 3 and bits(w, 6, 1):  # VCVTA/N/P/M (to Sd)
            rm = {0: 4, 1: 0, 2: 1, 3: 2}[bits(w, 16, 2)]
            sd = self.vreg(w, 12, 22, False)
            uns = 0 if bits(w, 7, 1) else 1
            return Insn('op', f'SU_({sd}) = (uint32_t)toint_{sfx}(c, {M}, {rm}, 0, 32, {uns});')
        raise Unsupported(f'vfp v8 {w:08x}')

    # ------------------------------------------------------------ Advanced SIMD (NEON)
    # Registers by D number (Qn = D2n:D2n+1, adjacent in Cpu.v): a Q op is a D op over twice the lanes. The C
    # helpers are in runtime/a32.h: n_gen (integer lanes, simd.h's lop()), nf_gen (f32 lanes in the standard FPSCR
    # mode), n_perm, n_tbl, n_bperm, n_pair, n_addlp; loads and stores are written out here.

    @staticmethod
    def nregs(w):
        """(d, n, m) as D register numbers: D:Vd, N:Vn, M:Vm."""
        return ((bits(w, 22, 1) << 4) | bits(w, 12, 4), (bits(w, 7, 1) << 4) | bits(w, 16, 4),
                (bits(w, 5, 1) << 4) | bits(w, 0, 4))

    @staticmethod
    def ngen(op, sz, ne, d, szd, n, szn, m=-1, szm=0, bidx=-1, bimm=0):
        return f'n_gen(c, {op}, {sz}, {ne}, {d}, {szd}, {n}, {szn}, {m}, {szm}, {bidx}, {hx(bimm)});'

    @staticmethod
    def qcheck(Q, *regs):
        if Q and any(r & 1 for r in regs):
            raise Unsupported('neon odd q register')

    @staticmethod
    def bitwise(Q, d, expr):
        """expr(i): C over DU_ registers for D register i of the 1 or 2 written; all read before any is written."""
        out = [f'uint64_t r{i}_ = {expr(i)};' for i in range(1 + Q)]
        return Insn('op', '{ ' + ' '.join(out) + ' ' + ' '.join(f'DU_({d + i}) = r{i}_;' for i in range(1 + Q)) + ' }')

    def neon_dp(self, w):
        U, A, B, C = bits(w, 24, 1), bits(w, 19, 5), bits(w, 8, 4), bits(w, 4, 4)
        if not A >> 4:
            return self.neon_3same(w)
        if (A & 0b10111) == 0b10000 and C & 0b1001 == 0b0001:
            return self.neon_modimm(w)
        if C & 1:
            return self.neon_shift(w)
        if (A & 0b10110) != 0b10110 and C & 0b0101 == 0:
            return self.neon_3diff(w)
        if (A & 0b10110) != 0b10110 and C & 0b0101 == 0b0100:
            return self.neon_scalar(w)
        if (A & 0b10110) == 0b10110:
            if not U:
                return self.neon_ext(w)
            if B >> 3 == 0:
                return self.neon_misc(w)
            if B >> 2 == 0b10:
                return self.neon_tbl(w)
            if B == 0b1100 and C & 0b1001 == 0:
                return self.neon_dup_scalar(w)
        raise Unsupported(f'neon dp {w:08x}')

    def neon_3same(self, w):
        U, sz, opc, Bb, Q = bits(w, 24, 1), bits(w, 20, 2), bits(w, 8, 4), bits(w, 4, 1), bits(w, 6, 1)
        d, n, m = self.nregs(w)
        self.qcheck(Q, d, n, m)
        ne = (8 << Q) >> sz
        u = ' | LOP_U' if U else ''
        if opc == 1 and Bb:  # bitwise
            if not U:
                op = {0: lambda i: f'DU_({n + i}) & DU_({m + i})', 1: lambda i: f'DU_({n + i}) & ~DU_({m + i})',
                      2: lambda i: f'DU_({n + i}) | DU_({m + i})', 3: lambda i: f'DU_({n + i}) | ~DU_({m + i})'}[sz]
            else:
                op = {0: lambda i: f'DU_({n + i}) ^ DU_({m + i})',
                      1: lambda i: f'(DU_({d + i}) & DU_({n + i})) | (~DU_({d + i}) & DU_({m + i}))',
                      2: lambda i: f'(DU_({n + i}) & DU_({m + i})) | (DU_({d + i}) & ~DU_({m + i}))',
                      3: lambda i: f'(DU_({d + i}) & DU_({m + i})) | (DU_({n + i}) & ~DU_({m + i}))'}[sz]
            return self.bitwise(Q, d, op)
        if opc >= 12 or opc == 11 and Bb and U or opc == 13:
            return self.neon_3same_fp(w, d, n, m, Q)
        if sz == 3 and not (opc in (0, 2) and Bb or opc in (4, 5) or opc == 8 and not Bb):
            raise Unsupported('neon 3same 64-bit lanes')
        same = lambda op: Insn('op', self.ngen(op, sz, ne, d, sz, n, sz, m, sz))
        shift = lambda op: Insn('op', self.ngen(op, sz, ne, d, sz, m, sz, n, sz))  # (value in m, shift in n)
        key = (opc, Bb)
        table = {
            (0, 0): f'LOP_HADD{u}', (0, 1): 'LOP_UQADD' if U else 'LOP_SQADD', (1, 0): f'LOP_RHADD{u}',
            (2, 0): f'LOP_HSUB{u}', (2, 1): 'LOP_UQSUB' if U else 'LOP_SQSUB', (3, 0): f'N_CGT{u}',
            (3, 1): f'N_CGE{u}', (6, 0): f'N_MAX{u}', (6, 1): f'N_MIN{u}', (7, 0): f'LOP_ABD{u}',
            (7, 1): f'LOP_ABA{u}', (8, 0): 'N_SUB' if U else 'N_ADD', (8, 1): 'N_CEQ' if U else 'N_TST',
            (9, 0): 'N_MLS' if U else 'N_MLA', (11, 0): 'LOP_SQRDMULH' if U else 'LOP_SQDMULH',
        }
        if key in table:
            return same(table[key])
        shifts = {(4, 0): f'LOP_SHL{u}', (4, 1): f'LOP_QSHL{u}', (5, 0): f'LOP_RSHL{u}', (5, 1): f'LOP_QRSHL{u}'}
        if key in shifts:
            return shift(shifts[key])
        if key == (9, 1):
            if U and sz:
                raise Unsupported('vmul.p size')
            return same('LOP_PMUL' if U else 'N_MUL')
        if opc == 10:  # VPMAX / VPMIN (D only)
            if Q:
                raise Unsupported('vpmax q')
            return Insn('op', f'n_pair(c, {"N_MIN" if Bb else "N_MAX"}{u}, {sz}, {ne}, {d}, {n}, {m});')
        if key == (11, 1) and not U:  # VPADD (integer)
            if Q:
                raise Unsupported('vpadd q')
            return Insn('op', f'n_pair(c, N_ADD, {sz}, {ne}, {d}, {n}, {m});')
        raise Unsupported(f'neon 3same {w:08x}')

    def neon_3same_fp(self, w, d, n, m, Q):
        U, opc, Bb, op, szb = bits(w, 24, 1), bits(w, 8, 4), bits(w, 4, 1), bits(w, 21, 1), bits(w, 20, 1)
        if szb:
            raise Unsupported('neon f16')
        ne = 2 << Q
        key = (opc, Bb, U, op)
        f = {(12, 1, 0, 0): 'NF_FMA', (12, 1, 0, 1): 'NF_FMS',
             (13, 0, 0, 0): 'NF_ADD', (13, 0, 0, 1): 'NF_SUB', (13, 0, 1, 1): 'NF_ABD',
             (13, 1, 0, 0): 'NF_MLA', (13, 1, 0, 1): 'NF_MLS', (13, 1, 1, 0): 'NF_MUL',
             (14, 0, 0, 0): 'NF_CEQ', (14, 0, 1, 0): 'NF_CGE', (14, 0, 1, 1): 'NF_CGT',
             (14, 1, 1, 0): 'NF_ACGE', (14, 1, 1, 1): 'NF_ACGT',
             (15, 0, 0, 0): 'NF_MAX', (15, 0, 0, 1): 'NF_MIN',
             (15, 1, 0, 0): 'NF_RECPS', (15, 1, 0, 1): 'NF_RSQRTS',
             (15, 1, 1, 0): 'NF_MAXNM', (15, 1, 1, 1): 'NF_MINNM'}.get(key)
        if f:
            return Insn('op', f'nf_gen(c, {f}, {ne}, {d}, {n}, {m}, -1, 0);')
        pair = {(13, 0, 1, 0): 'NF_ADD', (15, 0, 1, 0): 'NF_MAX', (15, 0, 1, 1): 'NF_MIN'}.get(key)
        if pair and not Q:
            return Insn('op', f'nf_pair(c, {pair}, {d}, {n}, {m});')
        raise Unsupported(f'neon 3same fp {w:08x}')

    def neon_modimm(self, w):
        from simd_c import simd_expand_imm
        Q, op, cmode = bits(w, 6, 1), bits(w, 5, 1), bits(w, 8, 4)
        imm8 = (bits(w, 24, 1) << 7) | (bits(w, 16, 3) << 4) | bits(w, 0, 4)
        d = self.nregs(w)[0]
        self.qcheck(Q, d)
        if op and cmode == 0b1111:
            raise Unsupported('neon modimm undefined')
        imm = simd_expand_imm(op, cmode, imm8)
        orr = cmode < 12 and cmode & 1
        if not orr:
            v = imm if not op or cmode == 0b1110 else ~imm & ones(64)  # VMOV / VMVN
            return Insn('op', ' '.join(f'DU_({d + i}) = {hx(v)};' for i in range(1 + Q)))
        if op:  # VBIC
            return Insn('op', ' '.join(f'DU_({d + i}) &= {hx(~imm & ones(64))};' for i in range(1 + Q)))
        return Insn('op', ' '.join(f'DU_({d + i}) |= {hx(imm)};' for i in range(1 + Q)))  # VORR

    def neon_shift(self, w):
        U, imm6, opc, L, Q = bits(w, 24, 1), bits(w, 16, 6), bits(w, 8, 4), bits(w, 7, 1), bits(w, 6, 1)
        d, _, m = self.nregs(w)
        if L:
            sz, es = 3, 64
        else:
            sz = {1: 0, 2: 1, 3: 2}.get(imm6.bit_length() - 3)
            if sz is None:
                raise Unsupported('neon shift size')
            es = 8 << sz
        right = 2 * es - imm6 if not L else 64 - imm6  # (for the right shifts)
        left = imm6 - es if not L else imm6
        u = ' | LOP_U' if U else ''
        if opc <= 7:
            self.qcheck(Q, d, m)
            ne = (8 << Q) >> sz
            sh = lambda op, amt: Insn('op', self.ngen(op, sz, ne, d, sz, m, sz, bimm=amt))
            if opc == 0: return sh(f'LOP_SHRI{u}', right)
            if opc == 1: return sh(f'LOP_SRAI{u}', right)
            if opc == 2: return sh(f'LOP_RSHRI{u}', right)
            if opc == 3: return sh(f'LOP_RSRAI{u}', right)
            if opc == 4 and U: return sh('LOP_SRI', right)
            if opc == 5: return sh('LOP_SLI' if U else 'LOP_SHLI', left)
            if opc == 6 and U: return sh('LOP_QSHLUI', left)
            if opc == 7: return sh(f'LOP_QSHLI{u}', left)
            raise Unsupported('neon shift')
        if L:
            raise Unsupported('neon shift L')
        if opc in (8, 9):  # narrowing: sz = the result's lane size, m a Q register
            self.qcheck(1, m)
            op = {(8, 0, 0): 'LOP_SHRN', (8, 0, 1): 'LOP_RSHRN', (8, 1, 0): 'LOP_QSHRUN', (8, 1, 1): 'LOP_QRSHRUN',
                  (9, 0, 0): 'LOP_QSHRN', (9, 0, 1): 'LOP_QRSHRN', (9, 1, 0): 'LOP_QSHRN | LOP_U',
                  (9, 1, 1): 'LOP_QRSHRN | LOP_U'}[(opc, U, Q)]
            return Insn('op', self.ngen(op, sz, 8 >> sz, d, sz, m, sz + 1, bimm=es - (imm6 - es)))
        if opc == 10 and not Q:  # VSHLL / VMOVL: d a Q register
            self.qcheck(1, d)
            return Insn('op', self.ngen(f'LOP_SHLLI{u}', sz, 8 >> sz, d, sz + 1, m, sz, bimm=left))
        if opc in (14, 15) and L == 0 and imm6 >> 5:  # VCVT between f32 and fixed point
            self.qcheck(Q, d, m)
            fbits = 64 - imm6
            op = ('NF_TOU' if U else 'NF_TOS') if opc & 1 else ('NF_FROMU' if U else 'NF_FROMS')
            return Insn('op', f'nf_gen(c, {op}, {2 << Q}, {d}, {m}, -1, -1, {fbits});')
        raise Unsupported(f'neon shift {w:08x}')

    def neon_3diff(self, w):
        U, sz, opc = bits(w, 24, 1), bits(w, 20, 2), bits(w, 8, 4)
        d, n, m = self.nregs(w)
        u = ' | LOP_U' if U else ''
        ne = 8 >> sz
        if opc in (4, 6):  # VADDHN / VRADDHN / VSUBHN / VRSUBHN: n, m Q, d D (sz: the result's lane size)
            self.qcheck(1, n, m)
            op = {(4, 0): 'LOP_ADDHN', (4, 1): 'LOP_RADDHN', (6, 0): 'LOP_SUBHN', (6, 1): 'LOP_RSUBHN'}[(opc, U)]
            return Insn('op', self.ngen(op, sz, ne, d, sz, n, sz + 1, m, sz + 1))
        self.qcheck(1, d)
        if opc in (1, 3):  # VADDW / VSUBW: n is Q
            self.qcheck(1, n)
            return Insn('op', self.ngen(f'{"LOP_SUBW" if opc == 3 else "LOP_ADDW"}{u}', sz, ne, d, sz + 1, n,
                                        sz + 1, m, sz))
        op = {0: f'LOP_ADDL{u}', 2: f'LOP_SUBL{u}', 5: f'LOP_ABAL{u}', 7: f'LOP_ABDL{u}', 8: f'LOP_MLAL{u}',
              10: f'LOP_MLSL{u}', 12: f'LOP_MULL{u}', 9: 'LOP_SQDMLAL', 11: 'LOP_SQDMLSL', 13: 'LOP_SQDMULL',
              14: 'LOP_PMULL'}.get(opc)
        if op is None or (opc in (9, 11, 13) and U) or (opc == 14 and (U or sz)):
            raise Unsupported(f'neon 3diff {w:08x}')
        return Insn('op', self.ngen(op, sz, ne, d, sz + 1, n, sz, m, sz))

    def neon_scalar(self, w):
        Qu, sz, opc = bits(w, 24, 1), bits(w, 20, 2), bits(w, 8, 4)
        d, n, _ = self.nregs(w)
        if sz == 1:
            m, idx = bits(w, 0, 3), (bits(w, 5, 1) << 1) | bits(w, 3, 1)
        elif sz == 2:
            m, idx = bits(w, 0, 4), bits(w, 5, 1)
        else:
            raise Unsupported('neon scalar size')
        if opc in (0, 1, 4, 5, 8, 9, 12, 13):  # same-size forms: bit 24 is Q
            Q = Qu
            self.qcheck(Q, d, n)
            ne = (8 << Q) >> sz
            if opc in (1, 5, 9):
                if sz != 2:
                    raise Unsupported('neon scalar f16')
                op = {1: 'NF_MLA', 5: 'NF_MLS', 9: 'NF_MUL'}[opc]
                return Insn('op', f'nf_gen(c, {op}, {ne}, {d}, {n}, {m}, {idx}, 0);')
            op = {0: 'N_MLA', 4: 'N_MLS', 8: 'N_MUL', 12: 'LOP_SQDMULH', 13: 'LOP_SQRDMULH'}[opc]
            return Insn('op', self.ngen(op, sz, ne, d, sz, n, sz, m, sz, bidx=idx))
        u = ' | LOP_U' if Qu else ''  # long forms: bit 24 is U
        self.qcheck(1, d)
        op = {2: f'LOP_MLAL{u}', 6: f'LOP_MLSL{u}', 10: f'LOP_MULL{u}', 3: 'LOP_SQDMLAL', 7: 'LOP_SQDMLSL',
              11: 'LOP_SQDMULL'}.get(opc)
        if op is None or (opc in (3, 7, 11) and Qu):
            raise Unsupported(f'neon scalar {w:08x}')
        return Insn('op', self.ngen(op, sz, 8 >> sz, d, sz + 1, n, sz, m, sz, bidx=idx))

    def neon_ext(self, w):
        Q, imm4 = bits(w, 6, 1), bits(w, 8, 4)
        d, n, m = self.nregs(w)
        self.qcheck(Q, d, n, m)
        nb = 8 << Q
        if imm4 >= nb:
            raise Unsupported('vext imm')
        p = ', '.join(str(imm4 + i) for i in range(nb))
        return Insn('op', f'{{ static const uint8_t p_[] = {{{p}}}; n_bperm(c, {nb}, {d}, {n}, {m}, p_); }}')

    def neon_tbl(self, w):
        d, n, m = self.nregs(w)
        ln, X = bits(w, 8, 2) + 1, bits(w, 6, 1)
        if n + ln > 32:
            raise Unsupported('vtbl wraps')
        return Insn('op', f'n_tbl(c, {ln}, {X}, {d}, {n}, {m});')

    def neon_dup_scalar(self, w):
        Q, imm4 = bits(w, 6, 1), bits(w, 16, 4)
        d, _, m = self.nregs(w)
        self.qcheck(Q, d)
        if imm4 & 1:
            sz, idx = 0, imm4 >> 1
        elif imm4 & 2:
            sz, idx = 1, imm4 >> 2
        elif imm4 & 4:
            sz, idx = 2, imm4 >> 3
        else:
            raise Unsupported('vdup scalar size')
        return Insn('op', self.ngen('N_DUP', sz, (8 << Q) >> sz, d, sz, m, sz, m, sz, bidx=idx))

    def neon_misc(self, w):
        sz, opc1, B4, Q = bits(w, 18, 2), bits(w, 16, 2), bits(w, 7, 4), bits(w, 6, 1)
        d, _, m = self.nregs(w)
        ne = (8 << Q) >> sz
        nb = 8 << Q
        same = lambda op: Insn('op', self.ngen(op, sz, ne, d, sz, m, sz))
        if opc1 == 0:
            self.qcheck(Q, d, m)
            if B4 <= 2:  # VREV64 / VREV32 / VREV16: reverse the sz lanes within groups of 64 / 32 / 16 bits
                group, es = 8 >> B4, 1 << sz
                if es >= group:
                    raise Unsupported('vrev size')
                p = []
                for i in range(nb):
                    g, o = divmod(i, group)
                    lane, b = divmod(o, es)
                    p.append(g * group + (group // es - 1 - lane) * es + b)
                return Insn('op', f'{{ static const uint8_t p_[] = {{{", ".join(map(str, p))}}}; '
                                  f'n_bperm(c, {nb}, {d}, {m}, {m}, p_); }}')
            if B4 >> 1 in (2, 6):  # VPADDL / VPADAL (bit 7: unsigned)
                if sz == 3:
                    raise Unsupported('vpaddl size')
                return Insn('op', f'n_addlp(c, {B4 & 1}, {1 if B4 >> 1 == 6 else 0}, {sz}, {ne // 2}, {d}, {m});')
            op = {8: 'LOP_CLS', 9: 'LOP_CLZ', 10: 'LOP_CNT', 14: 'LOP_SQABS', 15: 'LOP_SQNEG'}.get(B4)
            if op:
                return same(op)
            if B4 == 11:  # VMVN
                return self.bitwise(Q, d, lambda i: f'~DU_({m + i})')
        if opc1 == 1:
            self.qcheck(Q, d, m)
            F, op3 = bits(w, 10, 1), bits(w, 7, 3)
            if F:
                if sz != 2:
                    raise Unsupported('neon misc f16')
                f = {0: 'NF_CGT', 1: 'NF_CGE', 2: 'NF_CEQ', 3: 'NF_CLE', 4: 'NF_CLT', 6: 'NF_ABS', 7: 'NF_NEG'}.get(op3)
                if f is None:
                    raise Unsupported('neon misc f')
                return Insn('op', f'nf_gen(c, {f}, {2 << Q}, {d}, {m}, -1, -1, 0);')  # (b = 0: compares with #0)
            op = {0: 'N_CGT', 1: 'N_CGE', 2: 'N_CEQ', 3: 'N_CLE', 4: 'N_CLT', 6: 'LOP_ABS', 7: 'LOP_NEG'}.get(op3)
            if op is None:
                raise Unsupported('neon misc')
            return Insn('op', self.ngen(op, sz, ne, d, sz, m, sz))  # (b = 0 when m < 0)
        if opc1 == 2:
            if B4 == 0:  # VSWP
                self.qcheck(Q, d, m)
                return Insn('op', '{ ' + ' '.join(f'uint64_t t{i}_ = DU_({d + i}); DU_({d + i}) = DU_({m + i}); '
                                                  f'DU_({m + i}) = t{i}_;' for i in range(1 + Q)) + ' }')
            if B4 in (1, 2, 3):  # VTRN / VUZP / VZIP
                self.qcheck(Q, d, m)
                return Insn('op', f'n_perm(c, {({1: 2, 2: 1, 3: 0})[B4]}, {sz}, {nb}, {d}, {m});')
            if B4 in (4, 5):  # VMOVN / VQMOVUN / VQMOVN (m is Q, d D; sz: the source's lane size)
                self.qcheck(1, m)
                op = {(4, 0): 'LOP_XTN', (4, 1): 'LOP_SQXTUN', (5, 0): 'LOP_SQXTN', (5, 1): 'LOP_UQXTN'}[(B4, Q)]
                return Insn('op', self.ngen(op, sz, 8 >> sz, d, sz, m, sz + 1))
            if B4 == 6 and not Q:  # VSHLL (by the lane size)
                self.qcheck(1, d)
                return Insn('op', self.ngen('LOP_SHLL', sz, 8 >> sz, d, sz + 1, m, sz))
        if opc1 == 3:
            self.qcheck(Q, d, m)
            if sz != 2:
                raise Unsupported('neon misc size')
            if B4 >> 2 == 2:  # VRECPE / VRSQRTE (bit 8: float)
                F, rs = bits(w, 8, 1), bits(w, 7, 1)
                if F:
                    return Insn('op', f'nf_gen(c, {"NF_RSQRTE" if rs else "NF_RECPE"}, {2 << Q}, {d}, {m}, -1, -1, 0);')
                return same('LOP_URSQRTE' if rs else 'LOP_URECPE')
            if B4 >> 2 == 3:  # VCVT between f32 and integer (bits 8..7)
                op = ['NF_FROMS', 'NF_FROMU', 'NF_TOS', 'NF_TOU'][bits(w, 7, 2)]
                return Insn('op', f'nf_gen(c, {op}, {2 << Q}, {d}, {m}, -1, -1, 0);')
        raise Unsupported(f'neon misc {w:08x}')

    # ------------------------------------------------------------ NEON element / structure loads and stores

    def neon_ldst(self, w, pc):
        A, L, rn, rm = bits(w, 23, 1), bits(w, 21, 1), bits(w, 16, 4), bits(w, 0, 4)
        d = (bits(w, 22, 1) << 4) | bits(w, 12, 4)
        typ = bits(w, 8, 4)
        if rn == PC:
            raise Unsupported('vld pc')
        T = {0: 'uint8_t', 1: 'sa16', 2: 'sa32', 3: 'sa64'}
        lines = [f'uint32_t ea = (uint32_t)c->x[{rn}];']
        if not A:  # multiple structures
            sz = bits(w, 6, 2)
            form = {0b0111: (1, 1, 1), 0b1010: (1, 2, 1), 0b0110: (1, 3, 1), 0b0010: (1, 4, 1),
                    0b1000: (2, 1, 1), 0b1001: (2, 1, 2), 0b0011: (2, 2, 2),
                    0b0100: (3, 1, 1), 0b0101: (3, 1, 2), 0b0000: (4, 1, 1), 0b0001: (4, 1, 2)}.get(typ)
            if form is None:
                raise Unsupported('vld multiple type')
            nst, regs, inc = form
            es = 1 << sz
            if nst == 1:  # VLD1 / VST1: whole D registers
                if d + regs > 32:
                    raise Unsupported('vld1 regs')
                for r in range(regs):
                    a = f'M32(ea + {8 * r})'
                    lines.append(f'DU_({d + r}) = LD64({a});' if L else f'ST64({a}, DU_({d + r}));')
                total = 8 * regs
            else:  # VLD2/3/4: element e of registers d + r + k*inc (k < nst) in turn, for each block r
                if sz == 3:
                    raise Unsupported('vld2-4 64-bit')
                if d + regs - 1 + (nst - 1) * inc > 31:
                    raise Unsupported('vldn regs')
                off = 0
                for r in range(regs):
                    for e in range(8 // es):
                        for k in range(nst):
                            el = f'NV({T[sz]}, {(d + r + k * inc) * 8 + e * es})'
                            a = f'M32(ea + {off})'
                            lines.append(f'{el} = LD{8 * es}({a});' if L else f'ST{8 * es}({a}, {el});')
                            off += es
                total = off
        else:
            sz = bits(w, 10, 2)
            nst = bits(w, 8, 2) + 1
            if sz == 3:  # to all lanes (loads only)
                if not L:
                    raise Unsupported('vst all lanes')
                sz2, Tb = bits(w, 6, 2), bits(w, 5, 1)
                if sz2 == 3:
                    raise Unsupported('vld all lanes size')
                es = 1 << sz2
                regs_k = [d + i for i in range(1 + Tb)] if nst == 1 else [d + k * (1 + Tb) for k in range(nst)]
                if max(regs_k) > 31:
                    raise Unsupported('vld all lanes regs')
                rep = {1: 0x0101010101010101, 2: 0x0001000100010001, 4: 0x0000000100000001}[es]
                for k in range(nst):
                    lines.append(f'uint64_t v{k}_ = (uint64_t)LD{8 * es}(M32(ea + {k * es})) * {hx(rep)};')
                lines += [f'DU_({r}) = v{0 if nst == 1 else k}_;' for k, r in enumerate(regs_k)]
                total = nst * es
            else:  # one lane
                ia = bits(w, 4, 4)
                es = 1 << sz
                idx = ia >> (sz + 1)
                inc = 2 if sz and (ia >> sz) & 1 and nst > 1 else 1
                if d + (nst - 1) * inc > 31:
                    raise Unsupported('vld lane regs')
                for k in range(nst):
                    el = f'NV({T[sz]}, {(d + k * inc) * 8 + idx * es})'
                    a = f'M32(ea + {k * es})'
                    lines.append(f'{el} = LD{8 * es}({a});' if L else f'ST{8 * es}({a}, {el});')
                total = nst * es
        if rm == 13:
            lines.append(self.wr(rn, f'ea + {total}u'))
        elif rm != 15:
            lines.append(self.wr(rn, f'ea + (uint32_t)c->x[{rm}]'))
        return Insn('op', '{ ' + ' '.join(lines) + ' }')
