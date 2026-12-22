#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#include <windows.h>
#include <wchar.h>

static void show_error(const wchar_t *msg) {
    MessageBoxW(NULL, msg, L"MaaDeltaForce 启动失败", MB_OK | MB_ICONERROR);
}

static int file_exists(const wchar_t *path) {
    DWORD attr = GetFileAttributesW(path);
    return (attr != INVALID_FILE_ATTRIBUTES) && !(attr & FILE_ATTRIBUTE_DIRECTORY);
}

int WINAPI wWinMain(HINSTANCE hInstance, HINSTANCE hPrevInstance, PWSTR lpCmdLine, int nCmdShow) {
    (void)hInstance;
    (void)hPrevInstance;
    (void)nCmdShow;

    wchar_t exe_path[MAX_PATH * 4];
    DWORD len = GetModuleFileNameW(NULL, exe_path, (DWORD)(sizeof(exe_path) / sizeof(exe_path[0])));
    if (len == 0 || len >= (sizeof(exe_path) / sizeof(exe_path[0]))) {
        show_error(L"无法获取程序所在路径。");
        return 1;
    }

    // 截断文件名，保留程序根目录
    wchar_t *last_slash = wcsrchr(exe_path, L'\\');
    if (!last_slash) {
        show_error(L"无法解析程序根目录。");
        return 1;
    }
    *last_slash = L'\0';

    wchar_t python_exe[MAX_PATH * 4];
    wchar_t gui_script[MAX_PATH * 4];
    swprintf(python_exe, sizeof(python_exe) / sizeof(python_exe[0]), L"%ls\\runtime\\pythonw.exe", exe_path);
    swprintf(gui_script, sizeof(gui_script) / sizeof(gui_script[0]), L"%ls\\gui_app.py", exe_path);

    if (!file_exists(python_exe)) {
        // 兼容开发目录或缺少 pythonw.exe 时回退 python.exe
        swprintf(python_exe, sizeof(python_exe) / sizeof(python_exe[0]), L"%ls\\runtime\\python.exe", exe_path);
        if (!file_exists(python_exe)) {
            show_error(L"未找到内置运行环境 runtime\\pythonw.exe。\n请确认已完整解压便携包后再启动。");
            return 2;
        }
    }

    if (!file_exists(gui_script)) {
        show_error(L"未找到主程序脚本 gui_app.py。\n请确认文件完整且未被杀毒软件误隔离。");
        return 3;
    }

    // 隔离宿主机环境变量，避免系统已装 Python 干扰内置嵌入式运行时
    SetEnvironmentVariableW(L"PYTHONHOME", NULL);
    SetEnvironmentVariableW(L"PYTHONPATH", NULL);
    SetEnvironmentVariableW(L"PYTHONUTF8", L"1");
    SetEnvironmentVariableW(L"PYTHONIOENCODING", L"utf-8");
    SetEnvironmentVariableW(L"PYTHONUNBUFFERED", L"1");

    // 构造命令行: "<exe_dir>\runtime\pythonw.exe" -X utf8 "<exe_dir>\gui_app.py" <args>
    wchar_t cmd_line[MAX_PATH * 8];
    if (lpCmdLine && lpCmdLine[0] != L'\0') {
        swprintf(
            cmd_line,
            sizeof(cmd_line) / sizeof(cmd_line[0]),
            L"\"%ls\" -X utf8 \"%ls\" %ls",
            python_exe,
            gui_script,
            lpCmdLine
        );
    } else {
        swprintf(
            cmd_line,
            sizeof(cmd_line) / sizeof(cmd_line[0]),
            L"\"%ls\" -X utf8 \"%ls\"",
            python_exe,
            gui_script
        );
    }

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    ZeroMemory(&pi, sizeof(pi));
    si.cb = sizeof(si);

    BOOL ok = CreateProcessW(
        python_exe,
        cmd_line,
        NULL,
        NULL,
        FALSE,
        0,
        NULL,
        exe_path,
        &si,
        &pi
    );

    if (!ok) {
        wchar_t err_buf[512];
        swprintf(
            err_buf,
            sizeof(err_buf) / sizeof(err_buf[0]),
            L"拉起内置 Python 运行时失败（错误码: %lu）。",
            (unsigned long)GetLastError()
        );
        show_error(err_buf);
        return 4;
    }

    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return 0;
}
