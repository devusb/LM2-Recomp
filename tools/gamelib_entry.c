// Entry of the game code library (runtime/gamelib.h), compiled into it with the generated code: the function
// tables, found by name when the app loads the library. Everything else in it stays hidden.
#include "gamelib.h"

extern const uint64_t main_fn_addrs[], subsdk0_fn_addrs[], sdk_fn_addrs[];
extern const uint64_t main_fn_count, subsdk0_fn_count, sdk_fn_count;
extern const GuestFn main_fn_ptrs[], subsdk0_fn_ptrs[], sdk_fn_ptrs[];
#if GUEST32  // (LM2 HD's fourth module, the movie player)
extern const uint64_t subsdk1_fn_addrs[], subsdk1_fn_count;
extern const GuestFn subsdk1_fn_ptrs[];
#define SUBSDK1_TABLES subsdk1_fn_addrs, subsdk1_fn_ptrs, &subsdk1_fn_count
#else
#define SUBSDK1_TABLES NULL, NULL, NULL
#endif

GAMELIB_EXPORT const GameLibTables *lasgame_tables(void) {
    static const GameLibTables t = {GAMELIB_ABI,      GAMELIB_ID,       main_fn_addrs,     sdk_fn_addrs,
                                    main_fn_ptrs,     sdk_fn_ptrs,      &main_fn_count,    &sdk_fn_count,
                                    subsdk0_fn_addrs, subsdk0_fn_ptrs,  &subsdk0_fn_count, SUBSDK1_TABLES};
    return &t;
}
