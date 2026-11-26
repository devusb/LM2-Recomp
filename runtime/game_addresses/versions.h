// The supported game versions, by the main program's build ID (exefs/main, 0x40..0x53). Each one has its own
// address tables: game_addresses/patches_<key>.h and runtime_<key>.h, with the same names. An unknown build ID is
// refused: there is no fallback table. tools/game_addresses.py reads this same file.
// An X-macro list (no include guard): GA_VERSION(key, label, main build ID) and
// GA_RELEASE(key, label, SHA-256 of exefs/main.npdm).
//
// Luigi's Mansion 2 HD (a 32-bit game: tools/lifter32.py).
// (The Link's Awakening tables, patches_v1_0_*.h and runtime_v1_0_*.h, are no longer used.)

GA_VERSION(lm2hd, "LM2 HD", "A71EC0B9FF4F54CB41A5DE4CF7472D899EDCC561")
