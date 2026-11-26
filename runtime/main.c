// LM2 Recomp entry: load modules, set up the kernel, run nn::init::Start on the main thread.
#include <SDL3/SDL.h>
#include "platform.h"
#if defined(__ANDROID__) || PLAT_IOS
#include <SDL3/SDL_main.h>  // (main() becomes SDL_main: SDL's activity runs it on Android, its UIApplication delegate on iOS)
#endif
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "game_addresses.h"
#include "gamelib.h"
#include "paths.h"
#include "settings.h"
#include "hle.h"
#include "kernel.h"
#include "gamebuild.h"
#include "recorder.h"

const char *g_romfs_dir;

// rtld normally passes these to nn::init::Start: run every module's init/fini arrays.
static void run_array(Cpu *c, uint64_t arr, uint64_t size) {
#if GUEST32  // (32-bit entries: guest addresses, widened by dispatch)
    for (uint64_t i = 0; i < size / 4; i++) {
        uint32_t fn = ((uint32_t *)arr)[i];
        if (fn) guest_call(c, fn);
    }
#else
    for (uint64_t i = 0; i < size / 8; i++) {
        uint64_t fn = ((uint64_t *)arr)[i];
        if (fn) guest_call(c, fn);
    }
#endif
}

// nn::init::Start calls x2 right after nnosInitialize and x3 after nninitStartup, just before
// nnMain: SDK constructors run early, the game's run once nninitStartup has set up its heap.
// rtld runs a module's DT_INIT, which registers it (and its TLS template) with musl via
// __nnmusl_init_dso and then runs its init_array; fall back to the array if there is no DT_INIT.
static void module_init(Cpu *c, Module *m) {
    LOG("init %s (DT_INIT %llx, %llu init_array entries)\n", m->name, m->init, m->init_array_sz / 8);
    if (m->init) guest_call(c, m->init);
    else run_array(c, m->init_array, m->init_array_sz);
#if GUEST32  // (debugging: the main thread's nn::os handle - g_OsBootParamter, and the ThreadType at TLS + 0x1fc)
    uint64_t bp = loader_find_symbol("_ZN2nn2os6detail16g_OsBootParamterE");
    uint32_t th = *(uint32_t *)(uintptr_t)(c->tpidrro + 0x1fc);
    LOG("[boot] after %s: g_OsBootParamter %08x, thread %08x handle %08x\n", m->name, bp ? *(uint32_t *)bp : 0, th,
        th ? *(uint32_t *)(uintptr_t)(GUEST_LO + th + 0xf0) : 0);
#endif
}

static Module *module_named(const char *name) {
    for (int i = 0; i < g_nmodules; i++)
        if (!strcmp(g_modules[i].name, name)) return &g_modules[i];
    FATAL("module %s isn't loaded\n", name);
}
// As rtld: the SDK first, then the other libraries (DKCR's subsdk0, the video player, imports from it).
static void rtld_init_sdk(Cpu *c) {
#if GUEST32  // (debugging the main thread's handle: nnosInitialize keeps it in g_OsBootParamter)
    uint64_t bp = loader_find_symbol("_ZN2nn2os6detail16g_OsBootParamterE");
    if (bp) LOG("[boot] before sdk init: g_OsBootParamter %08x %08x\n", ((uint32_t *)bp)[0], ((uint32_t *)bp)[1]);
#endif
    module_init(c, module_named("sdk"));
#if GUEST32
    if (bp) LOG("[boot] after sdk init: g_OsBootParamter %08x %08x\n", ((uint32_t *)bp)[0], ((uint32_t *)bp)[1]);
#endif
    module_init(c, module_named("subsdk0"));
#if GUEST32
    module_init(c, module_named("subsdk1"));
#endif
}
static void rtld_init_main(Cpu *c) { module_init(c, module_named("main")); }
// DKCR's SDK calls a third function after nnMain returns, before nninitFinalizeSdkModule and nnosQuickExit:
// the modules' finalizers. The game is quit from the host, so there is nothing to run.
static void rtld_fini(Cpu *c) { (void)c; LOG("nnMain returned\n"); }

// Claim the guest address range before anything else can map there. The host allocator places
// regions at random addresses in the same window; on a collision, re-exec for a fresh layout.
// LARECOMP_REEXEC_FORCE=1 (test): the first process skips the reservation once and starts again, as when the range is
// taken (the new process has LARECOMP_REEXEC set and reserves normally).
#define REEXEC_FORCED "forced by LARECOMP_REEXEC_FORCE"
#ifdef LARECOMP_DYN_BASE
uint64_t g_guest_lo = GUEST_CANON;
// The window's start (rt.h). LARECOMP_GUEST_BASE=<hex> (test) asks for one; otherwise a start other than GUEST_CANON
// first, so a desktop DYN_BASE build always runs the game away from its own addresses. The game was made for a 39-bit
// address space, so the window ends below 2^39; 4 GB aligned keeps ADRP's page offsets the same as the game's.
#ifdef __linux__
// The lowest 4 GB-aligned start above 4 GB whose window fits below 2^39 in a gap of /proc/self/maps (0: none). On
// Android the process is forked from the zygote with its libraries already mapped, and can't re-exec for another
// layout. From LASRecompAndroid by mamcjr (MIT), android/common/guest_window.c.
static uint64_t free_window(uint64_t size) {
    FILE *f = fopen("/proc/self/maps", "r");
    if (!f) return 0;
    uint64_t prev_end = 0x100000000ull, found = 0;
    char line[512];
    for (bool more = true; more && !found;) {
        unsigned long long lo = 1ull << 39, hi = 0;
        more = fgets(line, sizeof line, f) && sscanf(line, "%llx-%llx", &lo, &hi) == 2;
        uint64_t start = (prev_end + 0xFFFFFFFFull) & ~0xFFFFFFFFull;
        if (start + size <= (more ? lo : 1ull << 39) && start + size <= (1ull << 39)) found = start;
        if (more && hi > prev_end) prev_end = hi;
    }
    fclose(f);
    return found;
}
#endif
static bool reserve_dyn_window(void) {
#if PLAT_IOS
    // (the kernel's reserves leave a few gaps that move with every launch: the smallest one the packed window fits,
    //  read off the map - runtime/platform/ios.c. 1 GB aligned rather than 4: the gaps are a few GB, and the game's
    //  own address arithmetic only sees its regions' 1 GB alignment; ADRP's 4 KB page offsets hold at any base)
    uint64_t lo = plat_place_guest(GUEST_SIZE);
    if (lo) g_guest_lo = lo;
    return lo != 0;
#else
    uint64_t want[4] = {0, 0, GUEST_CANON + 0x100000000ull, GUEST_CANON};  // (macOS: room up to ~0x77_2000_0000)
    const char *e = getenv("LARECOMP_GUEST_BASE");
    if (e && *e) want[0] = strtoull(e, NULL, 16);
#ifdef __linux__
    want[1] = free_window(GUEST_SIZE);
#endif
    for (int i = 0; i < 4; i++) {
        uint64_t lo = want[i];
        if (!lo || (lo & 0xFFFFFFFFull) || lo + GUEST_SIZE > (1ull << 39)) continue;
        if (plat_reserve_guest(lo, lo + GUEST_SIZE)) { g_guest_lo = lo; return true; }
    }
    return false;
#endif
}
#endif
static bool g_guest_reserved;  // (iOS: a failure is final, but only the game needs the window - boot() reports it)
__attribute__((constructor(101))) static void reserve_guest_space(void) {
    const char *force = getenv("LARECOMP_REEXEC_FORCE");
    bool forced = force && *force && strcmp(force, "0") && !getenv("LARECOMP_REEXEC");
    if (forced) setenv("LARECOMP_REEXEC_WHY", REEXEC_FORCED, 1);
#ifdef LARECOMP_DYN_BASE
    else if (reserve_dyn_window()) { g_guest_reserved = true; return; }
#else
    else if (plat_reserve_guest(GUEST_LO, GUEST_HI)) { g_guest_reserved = true; return; }
#endif
    else setenv("LARECOMP_REEXEC_WHY", "", 0);  // (the platform may have said what holds the range; else nothing more)
    if (PLAT_IOS) return;  // (no re-exec there: the start screen and the seed generator still run; the game can't)
    const char *tries = getenv("LARECOMP_REEXEC");
    int n = tries ? atoi(tries) : 0;
    if (n >= 20) {
        fprintf(stderr, "FATAL: guest address range %llx-%llx is not free\n", GUEST_LO, GUEST_HI);
        exit(1);
    }
    char buf[16];
    snprintf(buf, sizeof buf, "%d", n + 1);
    setenv("LARECOMP_REEXEC", buf, 1);
    plat_exec(NULL);
    perror("re-exec");
    exit(1);
}

// ------------------------------------------------------------------ boot / in-place reboot
// Switching seeds (or vanilla) and going back to the start screen reboot the game inside this process: the window,
// GPU device, settings and shader caches stay. rt_request_reboot (menu, any thread) makes ui_run return on the
// main thread, which then: stops every guest thread (kernel_stop_threads: each unwinds at its next svc / HLE call /
// wait), resets the renderer (textures, address-keyed caches) and all per-boot host state (RT_ON_RESET hooks:
// services, HLE features, seed data, audio), empties the kernel, wipes guest memory, and boots again.
static _Atomic int g_reboot;
void rt_request_reboot(int kind) {
    LOG("[reboot] requested (%s)\n", kind == RT_REBOOT_TITLE ? "start screen" : "boot");
    g_reboot = kind;
}
int rt_reboot_requested(void) { return g_reboot; }

// LARECOMP_REBOOT_AT=<frame>:<game | title>[,...] (test): at that presented frame, reboot the game in place, or go
// back to the start screen (with LARECOMP_LAUNCHER_AUTOPLAY it plays the saved choice).
// Frames count on across reboots. Called by the presenter every frame.
void reboot_test_frame(uint64_t frame) {
    static const char *next;
    static int init;
    if (!init) { init = 1; next = getenv("LARECOMP_REBOOT_AT"); }
    long at;
    char what[128];
    if (!next || !*next || sscanf(next, "%ld:%127[^,]", &at, what) != 2 || (long)frame < at) return;
    next = strchr(next, ',');
    if (next) next++;
    if (!strcmp(what, "title")) { rt_request_reboot(RT_REBOOT_TITLE); return; }
    rt_request_reboot(RT_REBOOT_GAME);
}

#ifdef __APPLE__
extern const ResetFn __start_resets[] __asm__("section$start$__DATA$__rt_reset");
extern const ResetFn __stop_resets[] __asm__("section$end$__DATA$__rt_reset");
#elif defined(__linux__)
extern const ResetFn __start_resets[], __stop_resets[];  // (ELF: defined by the linker)
#else
// PE/COFF: .rst$a < .rst$m (entries, hle.h) < .rst$z (the linker sorts by the text after '$')
__attribute__((section(".rst$a"), used)) static const ResetFn __start_resets[1];
__attribute__((section(".rst$z"), used)) static const ResetFn __stop_resets[1];
#endif

void backend_reset(void);             // renderer: GPU idle, game textures and address-keyed caches dropped
void backend_guest_memory_reset(void);  // renderer: guest memory was replaced (re-wrap the heap)
void backend_clear_window(void);      // a black frame while the game is down
void backend_quit(void);              // quitting: the render thread stopped, the GPU idle, caches kept (before exit())

static void reboot_idle(void) {  // (main thread, while guest threads stop) keep the window alive
    SDL_Event e;
    while (SDL_PollEvent(&e))
        if (e.type == SDL_EVENT_QUIT) { LOG("window closed\n"); recorder_stop(); backend_quit(); exit(0); }  // (a recording is finished first: an MP4 cut off has no index)
}

static void teardown(void) {
    recorder_stop();  // (a reboot or "Title screen": the video so far is saved)
    uint64_t t0 = plat_now_ns();
    kernel_stop_threads(reboot_idle);
#ifdef __ANDROID__
    { extern void audio_stop_all(void); audio_stop_all(); }  // (before backend_reset unmaps a placed heap: audio.c)
#endif
    backend_clear_window();
    backend_reset();
    const ResetFn *start = __start_resets, *stop = __stop_resets;
    __asm__("" : "+r"(start), "+r"(stop));  // separate objects: keep the compiler from reasoning about them
    int n = 0;
    for (const ResetFn *p = start; p < stop; p++)
        if (*p) { (*p)(); n++; }
    kernel_reset();
    if (!plat_reset_guest(GUEST_LO, GUEST_HI)) FATAL("cannot reset guest memory\n");
    backend_guest_memory_reset();
    g_nmodules = 0;
    g_reboot = RT_REBOOT_NONE;
    LOG("[reboot] game torn down in %llums (%d reset hooks)\n", (unsigned long long)((plat_now_ns() - t0) / 1000000), n);
}

static void boot(const char *root) {
    if (!g_guest_reserved)
        FATAL("guest address range %llx-%llx is not free: this device lays its address space out differently (the [vm] lines above)\n",
              GUEST_LO, GUEST_HI);
    char exefs[1024], romfs[1024], npdm_path[1024];
    snprintf(exefs, sizeof exefs, "%s/exefs", root);
    snprintf(romfs, sizeof romfs, "%s/romfs", root);
    snprintf(npdm_path, sizeof npdm_path, "%s/main.npdm", exefs);
    if (!g_romfs_dir) g_romfs_dir = strdup(romfs);

#ifdef __linux__
    {   // the window and graphics device first (normally made by the start screen or ui_run), so the guest heap can be
        // the driver's memory before any game thread runs (runtime/nvn/vulkan/exec.c backend_guest_heap_prepare)
        extern void ui_window_init(void);
        extern void backend_guest_heap_prepare(void);
        ui_window_init();
        backend_guest_heap_prepare();
    }
#endif
    char why[512];
    if (!game_version_select(root, why, sizeof why)) FATAL("%s\n", why);  // (the address table: game_addresses.h)
    if (!gamelib_load(root, why, sizeof why)) FATAL("%s\n", why);
    loader_load(exefs);
    {
        // rtld points this sdk variable at its own slot for the manual symbol lookup hook; nn::ro::Initialize (DKCR's
        // Unity calls it, LAS never did) stores its hook through it. The loader binds symbols itself and rtld
        // doesn't run, so it gets a slot of our own: the hook is stored and never called.
        uint64_t p = loader_find_symbol("_ZN2nn2ro6detail36g_pLookupGlobalManualFunctionPointerE");
#if GUEST32
        if (p && !*(uint32_t *)p) *(uint32_t *)p = (uint32_t)(uintptr_t)hle_alloc(8);
#else
        if (p && !*(uint64_t *)p) *(uint64_t *)p = (uint64_t)(uintptr_t)hle_alloc(8);
#endif
    }
    { extern void settings_load(void); settings_load(); }
    kernel_init();
    dispatch_init();

    uint32_t stack_size = 0x100000;
    int prio = 44;
    FILE *f = fopen(npdm_path, "rb");
    if (f) {
        uint8_t meta[0x80];
        if (fread(meta, 1, sizeof meta, f) == sizeof meta && !memcmp(meta, "META", 4)) {
            prio = meta[0xE];
            stack_size = *(uint32_t *)(meta + 0x1C);
            extern uint64_t g_system_resource_size;  // (kernel.c: GetInfo 16)
            g_system_resource_size = *(uint32_t *)(meta + 0x14);
        }
        fclose(f);
    }
    LOG("main thread: prio %d, stack 0x%x\n", prio, stack_size);

    // DKCR's newer SDK: nn::init::Start(thread_handle, args_region, init_sdk, init_main, fini) - it calls init_sdk
    // after nnosInitialize, init_main after nninitStartup (the game's constructors need its heap), fini after nnMain.
#if GUEST32  // (the 32-bit SDK's: unsigned int handle / args region)
    uint64_t start = loader_find_symbol("_ZN2nn4init5StartEjjPFvvES2_S2_");
#else
    uint64_t start = loader_find_symbol("_ZN2nn4init5StartEmmPFvvES2_S2_");
#endif
    if (!start) FATAL("nn::init::Start not found\n");
    uint64_t init_sdk = hle_register("<rtld_init_sdk>", rtld_init_sdk);
    uint64_t init_main = hle_register("<rtld_init_main>", rtld_init_main);
    uint64_t fini = hle_register("<rtld_fini>", rtld_fini);
    KThread *t = kernel_create_main_thread(start, stack_size, prio);
    kernel_run_main(t, t->handle, 0, init_sdk, init_main, fini);
}

// The log's first line after the log's own: this build and the machine, for bug reports. Nothing that identifies the
// player (platform.h plat_system_info). Once per session: a restart of this process (the start screen re-executing
// itself for the game) appends to the same log and inherits LASRECOMP_INFO_LOGGED.
static void log_startup_info(void) {
    if (getenv("LASRECOMP_INFO_LOGGED")) return;
    setenv("LASRECOMP_INFO_LOGGED", "1", 1);
    extern const char *larecomp_version(void);  // runtime/ui/launcher.mm
    PlatSysInfo si = {0};
    plat_system_info(&si);
    char cores[96] = "";
    if (si.cores > 0) {
        int n = snprintf(cores, sizeof cores, " %d cores", si.cores);
        if (si.cores_detail[0]) n += snprintf(cores + n, sizeof cores - n, " (%s)", si.cores_detail);
        if (si.threads > si.cores) snprintf(cores + n, sizeof cores - n, " / %d threads", si.threads);
    } else if (si.threads > 0) snprintf(cores, sizeof cores, " %d threads", si.threads);
    unsigned long long tenths = (si.ram * 10 + (1ull << 29)) >> 30;  // (GB to a tenth; whole when it is: 64 GB, 14.5 GB)
    char ram[32] = "RAM unknown";
    if (si.ram && tenths % 10) snprintf(ram, sizeof ram, "%llu.%llu GB RAM", tenths / 10, tenths % 10);
    else if (si.ram) snprintf(ram, sizeof ram, "%llu GB RAM", tenths / 10);
    fprintf(stderr, "[info] LM2 Recomp %s, %s, %s%s, %s%s%s\n", larecomp_version(), si.os[0] ? si.os : "unknown OS",
            si.cpu[0] ? si.cpu : "unknown CPU", cores, ram, si.package ? ", " : "", si.package ? si.package : "");
}

#ifdef __APPLE__
#include <TargetConditionals.h>
// The Metal HUD setting (Video tab): Apple's HUD library loads only when MTL_HUD_ENABLED=1 is set as the process starts
// (macOS 27: setting it later in the process, or the layer's developerHUDProperties alone, do nothing), so with the
// setting on the app starts itself again with it, before the session log opens. From then on the setting shows and
// hides the HUD at once (runtime/nvn/metal.m ui_metal_hud_apply); with it off at launch, turning it on needs a restart.
static void metal_hud_relaunch(void) {
    if (getenv("MTL_HUD_ENABLED")) return;  // (set: by us, or by hand)
    char path[1100], dir[900];
    const char *e = getenv("LARECOMP_SETTINGS");
    if (e && *e) snprintf(path, sizeof path, "%s", e);
    else if (rt_data_root_early(dir, sizeof dir)) snprintf(path, sizeof path, "%s/lm2recomp.ini", dir);
    else snprintf(path, sizeof path, "lm2recomp.ini");  // (dev mode: the starting directory)
    FILE *f = fopen(path, "r");
    if (!f) {  // (not renamed yet: settings.c renames larecomp.ini on its first read, after this)
        char *slash = strrchr(path, '/');
        snprintf(slash ? slash + 1 : path, sizeof path - (size_t)(slash ? slash + 1 - path : 0), "larecomp.ini");
        f = fopen(path, "r");
    }
    if (!f) return;
    char line[256];
    bool on = false;
    while (fgets(line, sizeof line, f)) {
        int v;
        if (sscanf(line, " metal_hud = %d", &v) == 1) on = v != 0;
    }
    fclose(f);
    if (!on) return;
    setenv("MTL_HUD_ENABLED", "1", 1);
    setenv("LARECOMP_METAL_HUD", "1", 1);  // (ui_metal_hud_apply: the HUD was loaded for the setting)
#if TARGET_OS_IPHONE
    return;  // (no restart to do: Metal reads it when SDL_main creates the device, later than this)
#endif
    plat_exec(NULL);
    perror("metal hud re-exec");  // (failed: the game starts without the HUD)
}
#endif

// ---- first start (a release: no game code ships, it is built from the player's own files): the game code built with
// a window that shows how far it is (runtime/gamebuild.c - 30 to 60 minutes once (40 on a 6-core Ryzen 5 5500); again after an update of the app or
// of the game files). The start screen used to do this, but it still knows only Link's Awakening's files.
static SDL_Window *fs_win;
static SDL_Renderer *fs_ren;
static bool fs_quit;
static void fs_draw(double f, const char *step) {
    SDL_Event e;
    while (SDL_PollEvent(&e))
        if (e.type == SDL_EVENT_QUIT || e.type == SDL_EVENT_WINDOW_CLOSE_REQUESTED) fs_quit = true;
    if (!fs_ren) return;
    int w = 0, h = 0;
    SDL_GetRenderOutputSize(fs_ren, &w, &h);
    SDL_SetRenderDrawColor(fs_ren, 24, 28, 38, 255);
    SDL_RenderClear(fs_ren);
    float s = 2.0f, cw = SDL_DEBUG_TEXT_FONT_CHARACTER_SIZE * s;
    SDL_SetRenderScale(fs_ren, s, s);
    SDL_SetRenderDrawColor(fs_ren, 255, 214, 90, 255);
    const char *title = "LM2 Recomp - first start";
    SDL_RenderDebugText(fs_ren, (w / s - SDL_strlen(title) * cw / s) / 2, 40 / s, title);
    SDL_SetRenderDrawColor(fs_ren, 230, 230, 230, 255);
    const char *a = "Building the game code from your game files.";
    const char *b = "This happens once and can take 30 to 60 minutes.";
    SDL_RenderDebugText(fs_ren, (w / s - SDL_strlen(a) * cw / s) / 2, 90 / s, a);
    SDL_RenderDebugText(fs_ren, (w / s - SDL_strlen(b) * cw / s) / 2, 115 / s, b);
    SDL_SetRenderScale(fs_ren, 1, 1);
    SDL_FRect back = {40, (float)h - 110, (float)w - 80, 28}, bar = back;
    bar.w = back.w * (float)(f < 0 ? 0 : f > 1 ? 1 : f);
    SDL_SetRenderDrawColor(fs_ren, 60, 66, 82, 255);
    SDL_RenderFillRect(fs_ren, &back);
    SDL_SetRenderDrawColor(fs_ren, 90, 190, 90, 255);
    SDL_RenderFillRect(fs_ren, &bar);
    char line[256];
    SDL_snprintf(line, sizeof line, "%s %d%%", step ? step : "", (int)(f * 100));
    SDL_SetRenderDrawColor(fs_ren, 200, 200, 200, 255);
    SDL_RenderDebugText(fs_ren, 40, (float)h - 60, line);
    SDL_RenderPresent(fs_ren);
}
static bool fs_cancelled(void) { return fs_quit; }

static void first_start_build(const char *root) {
    if (!SDL_InitSubSystem(SDL_INIT_VIDEO)) return;
    fs_win = SDL_CreateWindow("LM2 Recomp", 760, 300, 0);
    fs_ren = fs_win ? SDL_CreateRenderer(fs_win, NULL) : NULL;
    if (fs_ren) SDL_SetRenderVSync(fs_ren, 1);
    fs_draw(0, "Starting...");
    GameBuildOpts o = {.progress = fs_draw, .jobs = SDL_GetNumLogicalCPUCores(), .cancelled = fs_cancelled};
    char why[512] = "";
    LOG("[main] first start: building the game code from %s\n", root);
    bool ok = gamebuild_run(root, &o, why, sizeof why);
    if (fs_ren) SDL_DestroyRenderer(fs_ren);
    if (fs_win) SDL_DestroyWindow(fs_win);
    fs_ren = NULL, fs_win = NULL;
    if (fs_quit) { LOG("[main] first start: closed while building (it resumes next time)\n"); exit(0); }
    if (!ok) {
        LOG("[main] first start: the game code couldn't be built: %s\n", why);
        char msg[700];
        SDL_snprintf(msg, sizeof msg, "The game code couldn't be built:\n%s\n\nDetails are in lm2recomp.log next to the program.", why);
        SDL_ShowSimpleMessageBox(SDL_MESSAGEBOX_ERROR, "LM2 Recomp", msg, NULL);
        exit(1);
    }
}

int main(int argc, char **argv) {
#ifdef __APPLE__
    metal_hud_relaunch();
#endif
#if LARECOMP_IOSEXPORT
    for (int i = 1; i < argc; i++)  // (a command-line run: its lines to the terminal as well as the log)
        if (!strcmp(argv[i], "--build-ios")) { plat_cli_begin(); break; }
#endif
    plat_init();
#ifdef LARECOMP_DYN_BASE
    LOG("[boot] guest window %llx-%llx (moving: rt.h)\n", (unsigned long long)GUEST_LO, (unsigned long long)GUEST_HI);
#endif
    log_startup_info();
    if (getenv("LARECOMP_REEXEC")) {  // (reserve_guest_space started this process again)
        const char *why = getenv("LARECOMP_REEXEC_WHY"), *n = getenv("LARECOMP_REEXEC");
        if (!why) LOG("[boot] started again (try %s) (LARECOMP_REEXEC set by the caller)\n", n);
        else if (!strcmp(why, REEXEC_FORCED)) LOG("[boot] started again (try %s): %s\n", n, why);
        else LOG("[boot] started again (try %s): the guest address range was in use%s%s\n", n, *why ? ": " : "", why);
    }
#ifdef _WIN32
    setvbuf(stderr, NULL, _IONBF, 0);  // the Windows CRT treats _IOLBF as full buffering
#else
    setvbuf(stderr, NULL, _IOLBF, 0);
#endif
    const char *root = "extracted";  // (in the data root)
    // LARECOMP_NO_LAUNCHER=1 (tools/game_slot.sh sets it for every test run): never the start screen - it can
    // delete game files, and a test's extracted/ may be a link to someone else's. Where it would come up (a forced
    // start screen, "Title screen" in game) the app exits instead. =0: off (start screen tests, scratch data root).
    const char *nl = getenv("LARECOMP_NO_LAUNCHER");
    bool no_launcher = nl && *nl && strcmp(nl, "0");
    bool skip_launcher = no_launcher || getenv("LARECOMP_INPUT");  // tests boot straight in
    if (getenv("LARECOMP_FORCE_LAUNCHER")) skip_launcher = false;  // (test: the start screen, then the scripted input)
    static char arg_root[4096], arg_kit[4096];  // (>= PATH_MAX: Bionic's fortified realpath checks it)
    bool build_ios = false;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--play")) skip_launcher = true;
        else if (!strcmp(argv[i], "--build-ios")) {  // <kit.laskit> [game files]: the iOS app, then exit
            build_ios = true;
            if (i + 1 < argc && !realpath(argv[++i], arg_kit)) snprintf(arg_kit, sizeof arg_kit, "%s", argv[i]);
        }
        else if (argv[i][0] != '-' && !realpath(argv[i], arg_root)) root = argv[i];  // (relative to where we started)
        else if (argv[i][0] != '-') root = arg_root;
    }
    rt_paths_init();  // the data root becomes the working directory (runtime/paths.h)
#if LARECOMP_IOSEXPORT
    if (build_ios) {  // (the iOS export without the start screen: runtime/iosexport.c)
        extern bool iosexport_run_cli(const char *kit, const char *game_dir);
        return iosexport_run_cli(arg_kit, root) ? 0 : 1;
    }
#else
    if (build_ios) { fprintf(stderr, "the iOS export isn't in this build of LM2 Recomp\n"); return 1; }
#endif
    // The release's instructions: exefs/ and romfs/ next to lm2recomp.exe (the data folder) - or in extracted/ as before
    if (!strcmp(root, "extracted") && access("extracted/exefs/main", 0) != 0 && access("exefs/main", 0) == 0) root = ".";
    if (!game_version_of(root) && !skip_launcher && !getenv("LARECOMP_FORCE_LAUNCHER") && gamebuild_available()) {
        SDL_ShowSimpleMessageBox(SDL_MESSAGEBOX_INFORMATION, "LM2 Recomp",
                                 "Put your own Donkey Kong Country Returns HD game files next to lm2recomp.exe:\n"
                                 "the exefs and romfs folders. Then start LM2 Recomp again.", NULL);
        return 0;
    }
    if (game_version_of(root) && !gamelib_present(root) && gamebuild_available()) first_start_build(root);
    // Workaround: the start screen still sets up and checks Link's Awakening's files (its file list, its versions) and
    // turns DKCR's away, so with DKCR's files already in the game folder it is passed over and the game starts - a
    // double-click on the exe plays. LARECOMP_FORCE_LAUNCHER=1 still shows it.
    const GameVersion *gv = game_version_of(root);
    bool lm2_files = gv && !strcmp(gv->key, "lm2hd") && !getenv("LARECOMP_FORCE_LAUNCHER");
    if (lm2_files) skip_launcher = true;
    for (bool title = !skip_launcher;;) {
        if (title && lm2_files) title = false;  // ("Title screen" in game: the game again, as above)
        if (title && no_launcher) {
            fprintf(stderr, "[main] LARECOMP_NO_LAUNCHER is set: not showing the start screen - exiting\n");
            exit(3);
        }
        if (title) {  // start screen (runtime/ui/launcher.mm): game files setup, seed choice, settings
            extern void launcher_run(const char *root);
            launcher_run(root);
        }
        boot(root);
        int kind = ui_run();  // window and input on the main thread; returns when a reboot is requested
        teardown();
        title = kind == RT_REBOOT_TITLE;
    }
}
