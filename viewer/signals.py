"""Windows 内核事件：进程死亡不会遗留 Python 条件锁。"""
import ctypes
import math
import os
import uuid


class WindowsEvent:
    def __init__(self, name=None):
        self.name = name or "Local\\EtherCAT-Viewer-"+uuid.uuid4().hex
        kernel = self.kernel = ctypes.WinDLL("kernel32",use_last_error=True)
        kernel.CreateEventW.argtypes = [ctypes.c_void_p,ctypes.c_int,ctypes.c_int,ctypes.c_wchar_p]
        kernel.CreateEventW.restype = ctypes.c_void_p
        for method in ("SetEvent","ResetEvent","CloseHandle"):
            getattr(kernel,method).argtypes = [ctypes.c_void_p]
            getattr(kernel,method).restype = ctypes.c_int
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p,ctypes.c_ulong]
        kernel.WaitForSingleObject.restype = ctypes.c_ulong
        self.handle = kernel.CreateEventW(None,True,False,self.name)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def __getstate__(self):
        return self.name

    def __setstate__(self, name):
        self.__init__(name)

    def set(self):
        if not self.kernel.SetEvent(self.handle):raise ctypes.WinError(ctypes.get_last_error())

    def clear(self):
        if not self.kernel.ResetEvent(self.handle):raise ctypes.WinError(ctypes.get_last_error())

    def is_set(self):
        return self.wait(0)

    def wait(self, timeout=None):
        milliseconds = 0xffffffff if timeout is None else min(0xfffffffe,max(0,math.ceil(timeout*1000)))
        status = self.kernel.WaitForSingleObject(self.handle,milliseconds)
        if status == 0:return True
        if status == 258:return False
        raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        if getattr(self,"handle",None):
            self.kernel.CloseHandle(self.handle)
            self.handle = None

    def __del__(self):
        self.close()


def process_event(context):
    return WindowsEvent() if os.name == "nt" else context.Event()
