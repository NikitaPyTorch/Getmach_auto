import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from main import GetmatchError


class DataBlob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]


def windows_crypt(data: bytes, *, decrypt: bool = False) -> bytes:
    if os.name != 'nt':
        raise GetmatchError('Защищённое хранилище сессий этой версии требует Windows.')
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    source_buffer = ctypes.create_string_buffer(data)
    source = DataBlob(len(data), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = DataBlob()
    if decrypt:
        operation = crypt.CryptUnprotectData
        operation.argtypes = [ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                              ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob)]
        description = None
    else:
        operation = crypt.CryptProtectData
        operation.argtypes = [ctypes.POINTER(DataBlob), wintypes.LPCWSTR, ctypes.c_void_p,
                              ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob)]
        description = 'GetmatchAssistant session'
    operation.restype = wintypes.BOOL
    # DPAPI binds the encrypted data to the current Windows user. UI prompts are disabled.
    if not operation(ctypes.byref(source), description, None, None, None, 1, ctypes.byref(output)):
        raise GetmatchError('Не удалось прочитать или сохранить сессию Windows. Обнови вход кандидата.')
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        kernel.LocalFree(ctypes.cast(output.data, ctypes.c_void_p))


def save_session(folder: Path, state: dict) -> None:
    data = windows_crypt(json.dumps(state, ensure_ascii=False).encode('utf-8'))
    folder.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=folder, suffix='.tmp', delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(folder / 'session.dpapi')
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_session(folder: Path) -> dict | None:
    path = folder / 'session.dpapi'
    if not path.exists():
        return None
    try:
        state = json.loads(windows_crypt(path.read_bytes(), decrypt=True))
        if not isinstance(state, dict) or not isinstance(state.get('cookies'), list):
            raise ValueError
        return state
    except (ValueError, OSError, GetmatchError):
        raise GetmatchError('Не удалось восстановить сохранённую сессию. '
                            'Кандидат сохранён. Выбери его и нажми «Обновить вход».') from None
