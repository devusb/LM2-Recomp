// Registration of host implementations for guest symbols.
#pragma once
#include <stdlib.h>
// Environment lookups that run every frame / per call: looked up once per call site (the variables don't change
// while the game runs). ENV("LARECOMP_X") -> const char * or NULL.
#define ENV(name) ({ static const char *env_v_; static int env_i_; if (!env_i_) { env_v_ = getenv(name); env_i_ = 1; } env_v_; })

#include "rt.h"

// abi32: the function reads its arguments through GARG / GPTR / GPUT below, so it serves a 32-bit game too (GUEST32
// builds bind only those; the rest read AArch64's x0.. directly).
typedef struct { const char *name; HostFn fn; int abi32; } HleImplEntry;

// HLE_FUNC("mangled_symbol", c_function) binds a guest import to a host function.
#define HLE_CAT2(a, b) a##b
#define HLE_CAT(a, b) HLE_CAT2(a, b)
#ifdef __APPLE__
#define HLE_SECTION "__DATA,__hle_impls"
#elif defined(__linux__)
#define HLE_SECTION "hle_impls"  // ELF: the linker defines __start_ / __stop_ for C-identifier section names
#else
#define HLE_SECTION ".hle$m"  // between the .hle$a / .hle$z markers in runtime/dispatch.c
#endif
#define HLE_FUNC(sym, fn)                                                                   \
    static void fn(Cpu *c);                                                                 \
    __attribute__((used, section(HLE_SECTION))) static const HleImplEntry                   \
        HLE_CAT(hle_entry_, __LINE__) = {sym, fn, 0};                                       \
    static void fn(Cpu *c)
// The same for a function written for both ABIs (GARG / GPTR / GPUT). A 32-bit name that differs (size_t is `j`
// there, `m` in AArch64's) gets a second entry with HLE_ALIAS32(sym32, fn).
#define HLE_FUNC32(sym, fn)                                                                 \
    static void fn(Cpu *c);                                                                 \
    __attribute__((used, section(HLE_SECTION))) static const HleImplEntry                   \
        HLE_CAT(hle_entry_, __LINE__) = {sym, fn, 1};                                       \
    static void fn(Cpu *c)
#define HLE_ALIAS32(sym, fn)                                                                \
    __attribute__((used, section(HLE_SECTION))) static const HleImplEntry                   \
        HLE_CAT(hle_entry_, __LINE__) = {sym, fn, 1}

// The host function registered for a name, whichever ABI it reads (runtime/dispatch.c).
HostFn hle_lookup_impl_any(const char *name);
#if GUEST32
// A host function written for AArch64 arguments, bound for a 32-bit game by its signature (runtime/dispatch.c).
uint64_t hle_register32(const char *name, HostFn fn, const char *sig);
// A 32-bit name in runtime/hle/hle_sig32.h: its signature, and the host function's name in *impl (NULL: none).
const char *hle_sig32_lookup(const char *name, const char **impl);
#endif

// Arguments and results of a host function for either guest ABI. AArch64: x0-x7. AArch32 (GUEST32, AAPCS): r0-r3,
// then the stack (4-byte slots from sp); pointers are 32-bit guest addresses (rt.h: host = GUEST_LO + address).
// (Only 32-bit-or-smaller arguments here: a 64-bit one takes an aligned register pair in AArch32.)
static inline uint64_t garg(Cpu *c, int i) {
#if GUEST32
    if (i < 4) return (uint32_t)c->x[i];
    return *(uint32_t *)(uintptr_t)(GUEST_LO + (uint32_t)c->x[13] + 4 * (i - 4));
#else
    return c->x[i];
#endif
}
static inline void *gptr_of(uint64_t a) {
#if GUEST32
    return a ? (void *)(uintptr_t)(GUEST_LO + (uint32_t)a) : NULL;
#else
    return (void *)(uintptr_t)a;
#endif
}
#define GARG(i) garg(c, i)
#define GPTR(i) gptr_of(garg(c, i))
// A pointer-sized value stored into guest memory at host address p (a host address v is stored as the game sees it)
static inline void gput(void *p, uint64_t v) {
#if GUEST32
    *(uint32_t *)p = (uint32_t)v;
#else
    *(uint64_t *)p = v;
#endif
}
#define GPUT(p, v) gput((void *)(p), (uint64_t)(v))
#define GRET(v) (c->x[0] = GUEST32 ? (uint32_t)(v) : (uint64_t)(v))

// Per-boot host state. RT_ON_RESET(fn) { ... } runs when the game is torn down for an in-place reboot (switching
// seeds / vanilla, back to the start screen: runtime/main.c), after every guest thread has stopped and before
// guest memory is wiped: drop guest pointers, kernel handles, seed data and lazily-initialised state, so the next
// boot starts as from a fresh process. (Settings, the window, the GPU device and ENV() lookups stay.)
typedef void (*ResetFn)(void);
#ifdef __APPLE__
#define RESET_SECTION "__DATA,__rt_reset"
#elif defined(__linux__)
#define RESET_SECTION "resets"
#else
#define RESET_SECTION ".rst$m"  // between the .rst$a / .rst$z markers in runtime/main.c
#endif
#define RT_ON_RESET(fn)                                                                     \
    static void fn(void);                                                                   \
    __attribute__((used, section(RESET_SECTION))) static const ResetFn                      \
        HLE_CAT(reset_entry_, __LINE__) = fn;                                               \
    static void fn(void)

#define RES_OK 0u
#define MAKE_RESULT(module, desc) ((uint32_t)(module) | ((uint32_t)(desc) << 9))
