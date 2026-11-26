"""NSO loader: decompress segments, build the memory image, parse MOD0/dynamic info."""
import struct
import sys
import lz4.block

DT_NULL, DT_NEEDED, DT_PLTRELSZ, DT_HASH, DT_STRTAB, DT_SYMTAB, DT_RELA, DT_RELASZ = 0, 1, 2, 4, 5, 6, 7, 8
DT_STRSZ, DT_JMPREL, DT_RELACOUNT = 10, 23, 0x6FFFFFF9
DT_RELRSZ, DT_RELR = 35, 36
R_AARCH64_ABS64, R_AARCH64_GLOB_DAT, R_AARCH64_JUMP_SLOT, R_AARCH64_RELATIVE = 257, 1025, 1026, 1027
# Elf32 (AArch32 modules): REL relocations, the addend in the word they patch
DT_REL, DT_RELSZ32, DT_PLTREL = 17, 18, 20
R_ARM_ABS32, R_ARM_GLOB_DAT, R_ARM_JUMP_SLOT, R_ARM_RELATIVE = 2, 21, 22, 23


class Nso:
    def __init__(self, path):
        raw = open(path, 'rb').read()
        assert raw[:4] == b'NSO0', path
        flags = struct.unpack_from('<I', raw, 0xC)[0]
        self.build_id = raw[0x40:0x60].rstrip(b'\0').hex()
        segs = []
        for i in range(3):
            file_off, mem_off, dec_size = struct.unpack_from('<III', raw, 0x10 + i * 0x10)
            comp_size = struct.unpack_from('<I', raw, 0x60 + i * 4)[0]
            data = raw[file_off:file_off + comp_size]
            if flags & (1 << i):
                data = lz4.block.decompress(data, uncompressed_size=dec_size)
            segs.append((mem_off, data))
        self.bss_size = struct.unpack_from('<I', raw, 0x3C)[0]
        self.text = (segs[0][0], len(segs[0][1]))
        self.rodata = (segs[1][0], len(segs[1][1]))
        self.data = (segs[2][0], len(segs[2][1]))
        end = segs[2][0] + len(segs[2][1]) + self.bss_size
        self.size = (end + 0xFFF) & ~0xFFF
        img = bytearray(self.size)
        for off, d in segs:
            img[off:off + len(d)] = d
        self.image = img
        self._parse_mod0()

    def u32(self, off): return struct.unpack_from('<I', self.image, off)[0]
    def u64(self, off): return struct.unpack_from('<Q', self.image, off)[0]

    def _parse_mod0(self):
        mod0 = self.u32(4)
        assert self.image[mod0:mod0 + 4] == b'MOD0'
        rel = lambda i: mod0 + struct.unpack_from('<i', self.image, mod0 + 4 + i * 4)[0]
        self.dynamic, self.bss_start, self.bss_end = rel(0), rel(1), rel(2)
        self.eh_start, self.eh_end, self.module_obj = rel(3), rel(4), rel(5)
        # A 32-bit (AArch32) module has Elf32 dynamic entries, 8 bytes each: read as Elf64 their value lands in the
        # tag's upper half, which an Elf64 tag never has (Luigi's Mansion 2 HD is such a game).
        self.is32 = any(self.u64(self.dynamic + 16 * i) >> 32 for i in range(4))
        if self.is32:
            self._parse_dyn32()
            return
        dyn = {}
        needed = []
        off = self.dynamic
        while True:
            tag, val = self.u64(off), self.u64(off + 8)
            off += 16
            if tag == DT_NULL:
                break
            if tag == DT_NEEDED:
                needed.append(val)
            dyn.setdefault(tag, val)
        self.dyn = dyn
        strtab = dyn.get(DT_STRTAB, 0)
        self.strtab = strtab
        self.needed = [self.cstr(strtab + n) for n in needed]
        # dynsym count from DT_HASH nchain
        self.syms = []
        if DT_HASH in dyn and DT_SYMTAB in dyn:
            nchain = self.u32(dyn[DT_HASH] + 4)
            st = dyn[DT_SYMTAB]
            for i in range(nchain):
                o = st + i * 24
                name, info, other, shndx = struct.unpack_from('<IBBH', self.image, o)
                value, size = struct.unpack_from('<QQ', self.image, o + 8)
                self.syms.append((self.cstr(strtab + name), info, shndx, value, size))
        self.relocs = []
        for base_tag, size_tag in ((DT_RELA, DT_RELASZ), (DT_JMPREL, DT_PLTRELSZ)):
            if base_tag in dyn:
                b, n = dyn[base_tag], dyn[size_tag] // 24
                for i in range(n):
                    r_off, r_info, r_add = struct.unpack_from('<QQq', self.image, b + i * 24)
                    self.relocs.append((r_off, r_info & 0xFFFFFFFF, r_info >> 32, r_add))
        # RELR (DKCR's newer SDK): packed relative relocations, listed as R_RELATIVE with the place's own value as the
        # addend (as runtime/loader.c applies them). Vtables live here, so their functions are found as starts.
        if DT_RELR in dyn:
            b, where = dyn[DT_RELR], None
            for i in range(dyn.get(DT_RELRSZ, 0) // 8):
                e = self.u64(b + i * 8)
                if not e & 1:
                    self.relocs.append((e, R_AARCH64_RELATIVE, 0, self.u64(e)))
                    where = e + 8
                    continue
                bits, j = e >> 1, 0
                while bits:
                    if bits & 1:
                        self.relocs.append((where + j * 8, R_AARCH64_RELATIVE, 0, self.u64(where + j * 8)))
                    bits, j = bits >> 1, j + 1
                where += 63 * 8

    def _parse_dyn32(self):
        """Elf32 dynamic info: symbols (16 bytes each) and REL relocations, whose addend is the word at the place."""
        dyn, needed, off = {}, [], self.dynamic
        while True:
            tag, val = struct.unpack_from('<iI', self.image, off)
            off += 8
            if tag == DT_NULL:
                break
            if tag == DT_NEEDED:
                needed.append(val)
            dyn.setdefault(tag & 0xFFFFFFFF, val)
        self.dyn = dyn
        strtab = dyn.get(DT_STRTAB, 0)
        self.strtab = strtab
        self.needed = [self.cstr(strtab + n) for n in needed]
        self.syms = []
        if DT_HASH in dyn and DT_SYMTAB in dyn:
            nchain = self.u32(dyn[DT_HASH] + 4)
            st = dyn[DT_SYMTAB]
            for i in range(nchain):
                name, value, size, info, other, shndx = struct.unpack_from('<IIIBBH', self.image, st + i * 16)
                self.syms.append((self.cstr(strtab + name), info, shndx, value, size))
        self.relocs = []
        for base_tag, size_tag, ent in ((DT_REL, DT_RELSZ32, 8), (DT_JMPREL, DT_PLTRELSZ, 8),
                                        (DT_RELA, DT_RELASZ, 12)):
            if base_tag in dyn and (base_tag != DT_JMPREL or dyn.get(DT_PLTREL) == DT_REL):
                b, n = dyn[base_tag], dyn.get(size_tag, 0) // ent
                for i in range(n):
                    r_off, r_info = struct.unpack_from('<II', self.image, b + i * ent)
                    add = struct.unpack_from('<i', self.image, b + i * ent + 8)[0] if ent == 12 else self.u32(r_off)
                    self.relocs.append((r_off, r_info & 0xFF, r_info >> 8, add))

    def cstr(self, off):
        end = self.image.index(b'\0', off)
        return self.image[off:end].decode('utf-8', 'replace')

    def imports(self):
        return [s for s in self.syms if s[0] and s[2] == 0]

    def exports(self):
        return [s for s in self.syms if s[0] and s[2] != 0]


if __name__ == '__main__':
    from collections import Counter
    for p in sys.argv[1:]:
        n = Nso(p)
        print(f'== {p}  build {n.build_id[:16]}  image 0x{n.size:x}')
        print(f'  text 0x{n.text[0]:x}+0x{n.text[1]:x}  ro 0x{n.rodata[0]:x}+0x{n.rodata[1]:x}  '
              f'data 0x{n.data[0]:x}+0x{n.data[1]:x}  bss 0x{n.bss_size:x}')
        print(f'  needed {n.needed}  syms {len(n.syms)}  imports {len(n.imports())}  exports {len(n.exports())}')
        print(f'  relocs {dict(Counter(r[1] for r in n.relocs))}')
