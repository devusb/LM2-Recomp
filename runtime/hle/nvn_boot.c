// NVN entry points: every NVN function is looked up by name and bound to a host stub.
#include <stdlib.h>
#include <string.h>

#include "../hle.h"

#if GUEST32
// A 32-bit game calls NVN with AArch32 arguments (AAPCS hard-float: r0-r3 then the stack, a 64-bit value in an
// aligned register pair or 8-aligned stack slot, floats in s0-s15). runtime/nvn reads AArch64's x0-x7 / v0-v7, so each
// NVN name is bound to nvn32_call, which moves the arguments over by the function's signature (nvn/nvn_sig32.h, from
// tools/nvn_sig32.py), calls the AArch64 implementation, and puts the result back where AArch32 returns it - with
// every other register as the caller left it.
#include "../nvn/nvn_sig32.h"
HostFn hle_lookup_impl_any(const char *name);
static struct { HostFn fn; const char *sig; const char *name; } nvn32[HLE_SIZE / 16];

static void nvn32_call(Cpu *c) {
    uint64_t pc = c->pc | GUEST_LO;
    unsigned slot = (unsigned)((pc - HLE_BASE) / 16);
    const char *sig = nvn32[slot].sig;
    uint64_t r[16];
    __uint128_t v[8];
    memcpy(r, c->x, sizeof r);
    memcpy(v, c->v, sizeof v);
    uint64_t x[8] = {0};
    float f[8] = {0};
    int nx = 0, nf = 0, ncrn = 0;
    uint32_t sp = (uint32_t)r[13], nsaa = 0;
    const uint32_t *s32 = (const uint32_t *)c->v;  // (s0-s15)
    for (const char *k = sig + 2; *k && nx < 8; k++) {
        uint64_t a;
        if (*k == 'f') { if (nf < 8) f[nf] = ((const float *)s32)[nf]; nf++; continue; }
        if (*k == 'l') {
            ncrn += ncrn & 1;
            if (ncrn <= 2) { a = (uint32_t)r[ncrn] | (uint64_t)(uint32_t)r[ncrn + 1] << 32; ncrn += 2; }
            else {
                ncrn = 4;
                nsaa = (nsaa + 7) & ~7u;
                a = *(uint64_t *)(uintptr_t)(GUEST_LO + sp + nsaa);
                nsaa += 8;
            }
        } else if (ncrn < 4) {
            a = (uint32_t)r[ncrn++];
        } else {
            a = *(uint32_t *)(uintptr_t)(GUEST_LO + sp + nsaa);
            nsaa += 4;
        }
        x[nx++] = *k == 'p' && a ? GUEST_LO + (uint32_t)a : a;
    }
    memcpy(c->x, x, sizeof x);
    for (int i = 0; i < 8; i++) c->v[i] = 0;
    for (int i = 0; i < nf && i < 8; i++) memcpy(&c->v[i], &f[i], 4);
    nvn32[slot].fn(c);
    uint64_t res = c->x[0];
    float fres;
    memcpy(&fres, &c->v[0], 4);
    memcpy(c->x, r, sizeof r);
    memcpy(c->v, v, sizeof v);
    switch (sig[0]) {
    case 'l': c->x[0] = (uint32_t)res; c->x[1] = res >> 32; break;
    case 'f': memcpy(&c->v[0], &fres, 4); break;
    case 'v': break;
    default: c->x[0] = (uint32_t)res; break;  // (i, and p: a host address's low half is the game's)
    }
}

static int sig_cmp(const void *k, const void *e) { return strcmp((const char *)k, *(const char *const *)e); }
static uint64_t nvn_proc(const char *name) {
    if (!name || !*name) return 0;
    HostFn own = hle_lookup_impl(name);  // (written for both ABIs: nvnBootstrapLoader / nvnDeviceGetProcAddress)
    if (own) return hle_register(name, own);
    const char *const *e = bsearch(name, nvn_sig32, sizeof nvn_sig32 / sizeof *nvn_sig32, sizeof *nvn_sig32, sig_cmp);
    HostFn fn = hle_lookup_impl_any(name);
    if (!e || !fn) {
        static int nlog;
        if (nlog++ < 64) LOG("[nvn32] %s: %s\n", name, fn ? "no 32-bit signature" : "not implemented");
        return hle_register(name, NULL);
    }
    uint64_t a = hle_register(name, nvn32_call);
    unsigned slot = (unsigned)((a - HLE_BASE) / 16);
    nvn32[slot].fn = fn;
    nvn32[slot].sig = e[1];
    nvn32[slot].name = e[0];
    return a;
}
#else
static uint64_t nvn_proc(const char *name) {
    if (!name || !*name) return 0;
    return hle_register(name, hle_lookup_impl(name));
}
#endif

// void* nvnBootstrapLoader(const char*)
HLE_FUNC32("nvnBootstrapLoader", nvn_bootstrap_loader) { GRET(nvn_proc((const char *)GPTR(0))); }

// void* nvnDeviceGetProcAddress(const NVNdevice*, const char*)
HLE_FUNC32("nvnDeviceGetProcAddress", nvn_device_get_proc_address) { GRET(nvn_proc((const char *)GPTR(1))); }
