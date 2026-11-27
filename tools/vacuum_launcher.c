// vacuum.exe: the play folder's double-click launcher (tools/windows_play_folder.sh). The folder holds only it;
// everything else (lm2recomp.exe, the game code, DLLs, saves and settings) is in files/ beside it. It starts
// files\lm2recomp.exe - the game code (lm2game.dll) links to the exe by that name, so the exe can't be renamed.
#include <windows.h>

int WINAPI WinMain(HINSTANCE inst, HINSTANCE prev, LPSTR cmd, int show) {
    (void)inst, (void)prev, (void)cmd, (void)show;
    wchar_t path[MAX_PATH + 32];
    DWORD n = GetModuleFileNameW(NULL, path, MAX_PATH);
    if (!n || n >= MAX_PATH) return 1;
    wchar_t *slash = wcsrchr(path, L'\\');
    if (!slash) return 1;
    wcscpy(slash + 1, L"files\\");
    SetCurrentDirectoryW(path);
    wcscat(path, L"lm2recomp.exe");
    STARTUPINFOW si = {sizeof si};
    PROCESS_INFORMATION pi;
    if (!CreateProcessW(path, NULL, NULL, NULL, FALSE, 0, NULL, NULL, &si, &pi)) {
        MessageBoxW(NULL, L"files\\lm2recomp.exe was not found next to vacuum.exe.", L"LM2 Recomp", MB_ICONERROR);
        return 1;
    }
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return 0;
}
