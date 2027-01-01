import ctypes
import json
import sys
from ctypes import wintypes
from pathlib import Path
from tempfile import NamedTemporaryFile

from loguru import logger

from .config import PROJECT_DIR

WEB_CREDENTIAL_DIR = PROJECT_DIR / '.cache' / 'web-credentials'
SUPPORTED = sys.platform == 'win32'
NO_UI = 0x1


class DataBlob(ctypes.Structure):
    _fields_ = [('length', wintypes.DWORD), ('data', ctypes.c_void_p)]


def protect_for_user(data: bytes, *, decrypt: bool = False) -> bytes:
    if not SUPPORTED:
        raise OSError('Windows credential protection is unavailable')
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32')
    blob_pointer = ctypes.POINTER(DataBlob)
    function = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    function.argtypes = [
        blob_pointer, ctypes.c_void_p, blob_pointer, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_pointer,
    ]
    function.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data)
    source = DataBlob(len(data), ctypes.addressof(buffer))
    result = DataBlob()
    try:
        if not function(ctypes.byref(source), None, None, None, None, NO_UI, ctypes.byref(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(result.data, result.length)
    finally:
        ctypes.memset(buffer, 0, len(buffer))
        if result.data:
            if decrypt:
                ctypes.memset(result.data, 0, result.length)
            kernel32.LocalFree(result.data)


class WebCredentials:
    def __init__(self, directory: Path = WEB_CREDENTIAL_DIR):
        self.directory = directory

    def load(self, name: str) -> dict:
        path = self.directory / f'{name}.bin'
        try:
            data = json.loads(protect_for_user(path.read_bytes(), decrypt=True))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            logger.warning('无法恢复已保存的网页凭证')
            return {}

    def save(self, name: str, data: dict | None):
        path = self.directory / f'{name}.bin'
        if data is None:
            path.unlink(missing_ok=True)
            return
        encrypted = protect_for_user(json.dumps(data, ensure_ascii=False).encode('utf-8'))
        self.directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.directory, delete=False) as temp:
            temporary = Path(temp.name)
            try:
                temp.write(encrypted)
                temp.close()
                temporary.replace(path)
            finally:
                temp.close()
                temporary.unlink(missing_ok=True)
