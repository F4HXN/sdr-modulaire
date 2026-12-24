/* SDR-Modulaire.exe : lance python\pythonw.exe sur app\lanceur.py, sans fenêtre de console. */
#include <windows.h>
#include <wchar.h>

int WINAPI wWinMain(HINSTANCE h, HINSTANCE p, LPWSTR args, int n)
{
    static wchar_t dossier[32768], commande[65536];
    STARTUPINFOW si = { sizeof si };
    PROCESS_INFORMATION pi;
    (void)h; (void)p; (void)n;
    GetModuleFileNameW(NULL, dossier, 32767);
    *wcsrchr(dossier, L'\\') = 0;
    _snwprintf(commande, 65535, L"\"%ls\\python\\pythonw.exe\" -I -X utf8 \"%ls\\app\\lanceur.py\" %ls", dossier, dossier, args);
    if (!CreateProcessW(NULL, commande, NULL, NULL, FALSE, 0, NULL, NULL, &si, &pi)) {
        MessageBoxW(NULL, L"SDR Modulaire ne démarre pas : fichiers manquants. Relancez l'installateur.", L"SDR Modulaire", MB_ICONERROR);
        return 1;
    }
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return 0;
}
