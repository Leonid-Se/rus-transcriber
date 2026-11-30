"""Окно «Открыть файл» Windows без tkinter: запасной путь выбора записи.

Частный Python программы (NuGet) идёт без tkinter, а окно выбора записи на локальном экране
(`workflow_page.pick_audio_path`) раньше открывал tkinter. Здесь то же окно через системный диалог
`GetOpenFileNameW` (comdlg32, модуль `ctypes` из стандартной библиотеки). Запуск — отдельным процессом:
`python file_dialog.py` печатает выбранный путь (пусто — отмена); так экран продолжает отвечать.
"""
import ctypes
import sys

AUDIO_TYPES = (("Аудиозаписи", "*.mp3;*.wav;*.m4a;*.aac;*.flac;*.ogg;*.opus;*.wma"), ("Все файлы", "*.*"))
TITLE = "Выберите запись"

OFN_HIDEREADONLY = 0x00000004
OFN_NOCHANGEDIR = 0x00000008
OFN_PATHMUSTEXIST = 0x00000800
OFN_FILEMUSTEXIST = 0x00001000
OFN_EXPLORER = 0x00080000
OFN_ENABLEHOOK = 0x00000020
WM_INITDIALOG = 0x0110
HWND_TOPMOST = -1
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
BUFFER_CHARS = 32768


def filter_chars(types):
    """Фильтр окна: «описание\\0шаблон\\0…\\0\\0»."""
    return "".join(f"{name}\0{pattern}\0" for name, pattern in types) + "\0"


def _wide(text):
    """Строка с нулями внутри как массив wchar (create_unicode_buffer обрезал бы её по первому нулю)."""
    return (ctypes.c_wchar * len(text))(*text)


def _structure():
    from ctypes import wintypes

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", wintypes.DWORD), ("hwndOwner", wintypes.HWND), ("hInstance", wintypes.HINSTANCE),
            ("lpstrFilter", ctypes.c_void_p), ("lpstrCustomFilter", ctypes.c_void_p), ("nMaxCustFilter", wintypes.DWORD),
            ("nFilterIndex", wintypes.DWORD), ("lpstrFile", ctypes.c_void_p), ("nMaxFile", wintypes.DWORD),
            ("lpstrFileTitle", ctypes.c_void_p), ("nMaxFileTitle", wintypes.DWORD), ("lpstrInitialDir", wintypes.LPCWSTR),
            ("lpstrTitle", wintypes.LPCWSTR), ("Flags", wintypes.DWORD), ("nFileOffset", wintypes.WORD),
            ("nFileExtension", wintypes.WORD), ("lpstrDefExt", wintypes.LPCWSTR), ("lCustData", wintypes.LPARAM),
            ("lpfnHook", ctypes.c_void_p), ("lpTemplateName", wintypes.LPCWSTR), ("pvReserved", ctypes.c_void_p),
            ("dwReserved", wintypes.DWORD), ("FlagsEx", wintypes.DWORD),
        ]
    return OPENFILENAMEW, wintypes


def ask_open_filename(title=TITLE, types=AUDIO_TYPES):
    """Путь выбранного файла или пустая строка (отмена, ошибка, не Windows)."""
    if sys.platform != "win32":
        return ""
    OPENFILENAMEW, wintypes = _structure()
    user32 = ctypes.windll.user32
    user32.GetParent.restype = wintypes.HWND
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, wintypes.UINT]
    hook_type = ctypes.WINFUNCTYPE(ctypes.c_size_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    def hook(hwnd, message, wparam, lparam):
        # окно поверх остальных (как -topmost у tkinter): иначе оно может открыться за браузером
        if message == WM_INITDIALOG:
            user32.SetWindowPos(user32.GetParent(hwnd), wintypes.HWND(HWND_TOPMOST), 0, 0, 0, 0,
                                SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
        return 0

    hook_proc = hook_type(hook)
    flt = _wide(filter_chars(types))
    buffer = ctypes.create_unicode_buffer(BUFFER_CHARS)
    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    ofn.lpstrFilter = ctypes.cast(flt, ctypes.c_void_p)
    ofn.nFilterIndex = 1
    ofn.lpstrFile = ctypes.cast(buffer, ctypes.c_void_p)
    ofn.nMaxFile = BUFFER_CHARS
    ofn.lpstrTitle = title
    ofn.Flags = (OFN_EXPLORER | OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR | OFN_HIDEREADONLY |
                 OFN_ENABLEHOOK)
    ofn.lpfnHook = ctypes.cast(hook_proc, ctypes.c_void_p)
    comdlg32 = ctypes.windll.comdlg32
    comdlg32.GetOpenFileNameW.argtypes = [ctypes.POINTER(OPENFILENAMEW)]
    if not comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
        return ""
    return buffer.value


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    print(ask_open_filename())
