"""Optional reduced scheduling priority for the transcription worker itself."""
import os
import sys


def apply_background_priority(enabled):
    """Lower this process's priority; child processes inherit the scheduling class."""
    if not enabled:
        return
    if sys.platform == 'linux':
        os.nice(10)
    elif os.name == 'nt':
        import ctypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        kernel.SetPriorityClass.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        kernel.SetPriorityClass.restype = ctypes.c_int
        if not kernel.SetPriorityClass(kernel.GetCurrentProcess(), 0x00004000):
            raise OSError(ctypes.get_last_error(), 'SetPriorityClass failed')
    else:
        raise OSError('background priority is unsupported on this platform')
