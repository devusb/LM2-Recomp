// NVN entry points: every NVN function is looked up by name and bound to a host stub.
#include <stdlib.h>
#include <string.h>

#include "../hle.h"

#if GUEST32
// A 32-bit game calls NVN with AArch32 arguments; runtime/nvn reads AArch64's. Each NVN name is bound through
// hle_register32 (runtime/dispatch.c) with its signature (nvn/nvn_sig32.h, from tools/nvn_sig32.py).
#include "../nvn/nvn_sig32.h"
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
    return hle_register32(name, fn, e[1]);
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
