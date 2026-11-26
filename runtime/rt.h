// Runtime-internal declarations.
#pragma once
#include <pthread.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdio.h>

#include "cpu.h"
#include "platform.h"

// One write per line: stderr is unbuffered (main.c / platform: crash logs aren't lost), and Windows' CRT then wrote a
// formatted line as dozens of separate WriteFile calls - the 2-second stats line cost ~40 ms, a hitch every 2 s.
static inline void __attribute__((format(printf, 1, 2))) rt_log(const char *fmt, ...) {
    char b[2048];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(b, sizeof b, fmt, ap);
    va_end(ap);
    if (n < 0) return;
    if ((size_t)n < sizeof b) { fwrite(b, 1, (size_t)n, stderr); return; }
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);  // (longer: as before)
    va_end(ap);
}
#define LOG(...) rt_log(__VA_ARGS__)
#define FATAL(...) (rt_fatal_msg(__VA_ARGS__), rt_fatal_trace())  // (runtime/crash_explain.c keeps the line)

// ---- address space layout (guest addresses == host addresses)
// macOS reserves 0x2_0000_0000-0x70_0000_0000, and guest addresses must fit in 39 bits, so the
// guest lives in a 12.5 GB window at 0x70_0000_0000 claimed at startup (see main.c).
// LARECOMP_DYN_BASE (the Android and iOS builds; `make DYN_BASE=1` on the desktop for testing): the window starts
// wherever the process has room, picked at startup (main.c), with the same layout inside it. The game code is then
// generated with gen.py --dyn-base, and the address tables (game_addresses.c, dispatch.c) are moved from GUEST_CANON
// to GUEST_LO.
// iOS packs the layout: an iOS process has 58 GB of address space but only a few free gaps of a few GB each - the
// kernel's reserves sit in the middle, and where differs by device and iOS version - so there the regions fit
// 5.25 GB: the heap the game asks for (GetInfo 6 reports 3.2 GB, so HEAP_MAX stays), the modules and the host's
// guest-visible memory, a GB of thread stacks (the game spreads them over whatever GetInfo 14/15 reports: 38 stacks
// over 965 MB on a desktop run) and 512 MB of alias region (svcMapMemory targets, a few at a time). Only the
// window's start reaches the generated code; the offsets are the runtime's own, so changing them doesn't
// invalidate a built library.
#define GUEST_CANON  0x7000000000ull   // where the window starts by default: the game code's own addresses
#ifdef LARECOMP_DYN_BASE
extern uint64_t g_guest_lo;
#define GUEST_LO     g_guest_lo
#else
#define GUEST_LO     GUEST_CANON
#endif
// (each region's offset from GUEST_LO: constants, so the layout is checked below whether the start is one or not)
#if GUEST32
// A 32-bit game (Luigi's Mansion 2 HD): its whole address space is the window's first 4 GB. GUEST_LO is 4 GB
// aligned, so a guest address is the low 32 bits of its host address (runtime/a32.h M32). The modules sit at the
// bases the game code is generated at (Makefile `gen`); the rest is the 64-bit layout, packed.
// LM2 HD's SDK takes its memory with SetHeapSize (total application memory - in use - 1 MB: 0xc9400000 of the
// 0xcd500000 GetInfo 21 reports), not the alias region as DKCR's: so the SetHeapSize heap is the graphics window
// (HEAP_BASE, imported whole by the renderers), with room for that request, and the alias region is the same range.
#define GUEST_SIZE       0x0100000000ull                 // 4 GB
#define HEAP_MAX         0x00CA000000ull                 // 3.16 GB, 0x20000000-0xEA000000
#define HLE_OFF          0x0008000000ull
#define TLS_OFF          0x0009000000ull
#define HLE_HEAP_OFF     0x000A000000ull
#define GUEST_STACK_OFF  0x0010000000ull
#define HEAP_OFF         0x0020000000ull
#define SETHEAP_SIZE     HEAP_MAX
#define SETHEAP_OFF      HEAP_OFF
#elif PLAT_IOS                                        // (packed: the modules end at +0x5000000, main 29 MB, sdk 13 MB)
#define GUEST_SIZE       0x0150000000ull                 // 5.25 GB
#define HEAP_MAX         0x00D0000000ull                 // 3.25 GB
#define HLE_OFF          0x0008000000ull
#define TLS_OFF          (HLE_OFF + 0x0001000000ull)
#define HLE_HEAP_OFF     (HLE_OFF + 0x0002000000ull)
#define HEAP_OFF         0x0018000000ull
#define GUEST_STACK_OFF  0x00E8000000ull
#define SETHEAP_SIZE     0x0020000000ull                 // 512 MB
#define SETHEAP_OFF      (GUEST_SIZE - SETHEAP_SIZE)      // (at the top, after the stacks)
#else                                                 // (the Switch's own spacing)
#define GUEST_SIZE       0x0640000000ull                 // 25 GB
// 16 GB: DKCR's address space manager spreads its mappings ~2.3x thinner than the memory it uses (1.8 GB over all of a
// 4 GB region by the world map, where an allocation then failed and the game read a null pointer). The Switch gives it
// 64 GB; 16 GB is as far as the shaders' 32-bit word offsets reach (maxwell/translate.c GMR).
#define HEAP_MAX         0x0400000000ull
#define HLE_OFF          0x0080000000ull
#define TLS_OFF          0x0090000000ull
#define HLE_HEAP_OFF     0x0092000000ull
#define HEAP_OFF         0x0240000000ull
#define GUEST_STACK_OFF  0x0200000000ull
#define SETHEAP_SIZE     0x0100000000ull
#define SETHEAP_OFF      0x0100000000ull                 // (between HLE and the stacks)
#endif
#define GUEST_HI         (GUEST_LO + GUEST_SIZE)
// DKCR's main is 110 MB in memory (LAS's was 29 MB), so the modules are spaced wider than LAS's main+64 MB sdk:
// main 0x6e51000 bytes, subsdk0 (the video player) 0x681000, sdk 0xc16000, each with room to spare.
// (The game code is generated at these same bases: Makefile `gen`, runtime/gamebuild.c, tools/sym.py.)
#if GUEST32  // (main 0x3829000 bytes, subsdk0 - NVIDIA's GLSL compiler - 0x966000, subsdk1 - the movie player -
             // 0x596000, sdk 0xc4c000)
#define MAIN_BASE        (GUEST_LO + 0x0000200000ull)
#define SUBSDK0_BASE     (GUEST_LO + 0x0004000000ull)
#define SUBSDK1_BASE     (GUEST_LO + 0x0005000000ull)
#define SDK_BASE         (GUEST_LO + 0x0006000000ull)
#define MODULES_END_OFF  0x0007000000ull
#else
#define MAIN_BASE        (GUEST_LO + 0x0000000000ull)
#define SUBSDK0_BASE     (GUEST_LO + 0x0007000000ull)
#define SDK_BASE         (GUEST_LO + 0x0008000000ull)
#define MODULES_END_OFF  0x0009000000ull                 // (sdk's end, rounded up)
#endif
_Static_assert(MODULES_END_OFF <= HLE_OFF, "the game modules run into HLE (the iOS layout predates DKCR)");
#define HLE_BASE         (GUEST_LO + HLE_OFF)            // fake addresses for host-implemented functions
#define HLE_SIZE         0x0000100000ull
#define TLS_BASE         (GUEST_LO + TLS_OFF)
#define TLS_SIZE         0x0000100000ull
#define HLE_HEAP         (GUEST_LO + HLE_HEAP_OFF)       // guest-visible memory owned by host code
#define HLE_HEAP_SIZE    (GUEST32 ? 0x0006000000ull : 0x000E000000ull)
// The game's graphics memory lives in one window the renderers import whole (HEAP_BASE / HEAP_MAX: "the heap" in
// runtime/nvn, kernel_heap_size its extent). LAS took its memory from SetHeapSize; DKCR's SDK never calls it and
// maps physical memory into the alias region instead (nn::os's address space manager: svcMapPhysicalMemory), where
// its NVN memory pools - vertex buffers, the GPU skinning's output - were outside the import: compute stores dropped,
// skinned meshes drawn from stale memory over the menu's scene. So the alias region is that window, and the
// SetHeapSize heap (unused by DKCR) sits where the alias region was.
#define HEAP_BASE        (GUEST_LO + HEAP_OFF)
#define ALIAS_OFF        HEAP_OFF
#define ALIAS_SIZE       HEAP_MAX
#define ALIAS_BASE       (GUEST_LO + ALIAS_OFF)          // alias region (svcMapMemory / svcMapPhysicalMemory targets)
#define SETHEAP_BASE     (GUEST_LO + SETHEAP_OFF)        // SetHeapSize's heap
#define GUEST_STACK_BASE (GUEST_LO + GUEST_STACK_OFF)
// (no region over another; the stacks' end: kernel.h, which has their size)
_Static_assert(HLE_OFF + HLE_SIZE <= TLS_OFF && TLS_OFF + TLS_SIZE <= HLE_HEAP_OFF && HLE_HEAP_OFF + HLE_HEAP_SIZE <= HEAP_OFF,
               "the HLE regions overlap");
_Static_assert(SETHEAP_OFF >= HLE_HEAP_OFF + HLE_HEAP_SIZE || SETHEAP_OFF + SETHEAP_SIZE <= HLE_OFF,
               "the SetHeapSize heap runs into HLE");
_Static_assert(GUEST32 || SETHEAP_OFF >= HEAP_OFF + HEAP_MAX || SETHEAP_OFF + SETHEAP_SIZE <= HEAP_OFF,
               "the SetHeapSize heap runs into the alias region");
_Static_assert(HEAP_OFF + HEAP_MAX <= GUEST_STACK_OFF || GUEST_STACK_OFF + (GUEST32 ? 0x0010000000ull : 0x0040000000ull) <= HEAP_OFF,
               "the heap runs into the stacks");
_Static_assert(SETHEAP_OFF + SETHEAP_SIZE <= GUEST_SIZE && HEAP_OFF + HEAP_MAX <= GUEST_SIZE, "past the window's end");

// ---- loader.c
typedef struct Module {
    const char *name;
    uint64_t base, size;
    uint64_t text_off, text_size, ro_off, ro_size, data_off, data_size;
    uint64_t dynamic, init, fini, init_array, init_array_sz, fini_array, fini_array_sz;
    uint64_t symtab, strtab, nsyms;
} Module;

extern Module g_modules[4];
extern int g_nmodules;
void loader_load(const char *exefs_dir);  // (again after a reboot: modules are reloaded into wiped memory)
uint64_t loader_find_symbol(const char *name);
const char *loader_symbol_at(uint64_t addr, uint64_t *offset);

// ---- dispatch.c
typedef void (*HostFn)(Cpu *c);
void dispatch_init(void);
GuestFn dispatch_lookup(uint64_t addr);
uint64_t hle_register(const char *name, HostFn fn);  // returns fake guest address
HostFn hle_lookup_impl(const char *name);
void hle_override(uint64_t guest_addr, HostFn fn, const char *name);
void rt_fatal_trace(void) __attribute__((noreturn));
// runtime/crash_explain.c: the fatal line / crash spot, and the player's explanation of it (the crash dialog)
void rt_fatal_msg(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
void rt_crash_fault(const char *what, uint64_t fa, uint64_t pc);
void rt_crash_explain(char *out, size_t n, const char *log_path);
extern int rt_romfs_files;
extern uint64_t rt_romfs_bytes;  // (their sizes summed; game_romfs_bytes() is the right total)
extern int rt_romfs_missing;     // the game's files not there by their own name and size (game_romfs_check_end)
void crash_handler_install(void);  // per thread (alternate signal stack)

// ---- kernel.c
typedef struct KThread KThread;
void kernel_init(void);
void kernel_stop_threads(void (*idle)(void));  // reboot: unwind every guest thread and join it (idle: called while waiting)
void kernel_reset(void);                       // reboot: empty handle table, memory map, thread list
KThread *kernel_create_main_thread(uint64_t entry, uint64_t stack_size, int prio);
void kernel_run_main(KThread *t, uint64_t x0, uint64_t x1, uint64_t x2, uint64_t x3, uint64_t x4);
uint32_t kernel_current_thread_handle(void);
Cpu *kernel_current_cpu(void);

// ---- ipc.c
typedef struct Service Service;
int ipc_handle_request(Cpu *c, uint32_t handle);
uint32_t ipc_connect_named_port(const char *name);

// ---- in-place reboot (main.c): switch seeds or go back to the start screen without leaving the process
enum { RT_REBOOT_NONE, RT_REBOOT_GAME, RT_REBOOT_TITLE };  // GAME: boot again at once (new seed); TITLE: start screen
void rt_request_reboot(int kind);  // any thread; the window loop (ui_run) returns it and main() carries it out
int rt_reboot_requested(void);
extern volatile int g_rt_unwind;   // set while guest threads are being stopped (kernel.c)
void rt_unwind_point(void);        // guest threads: unwind to thread_main if a reboot is stopping them

// ---- ui (runtime/nvn/metal.m)
int ui_run(void);  // window loop; returns the reboot kind requested (the window stays open)

// ---- helpers
void guest_call(Cpu *c, uint64_t addr);   // call guest function at addr (saves/restores x30)
uint64_t guest_sym(const char *name);     // cached loader_find_symbol, fatal if missing
void *hle_alloc(uint64_t size);           // zeroed guest-visible memory (never freed)
extern const char *g_romfs_dir;
