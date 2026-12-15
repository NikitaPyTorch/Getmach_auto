import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography.fernet import Fernet, InvalidToken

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


def session_cipher() -> Fernet:
    try:
        return Fernet(os.getenv('GETMATCH_SESSION_KEY', '').strip())
    except ValueError:
        raise GetmatchError('Укажите действительный ключ Fernet в GETMATCH_SESSION_KEY.') from None


def validate_session_config() -> None:
    if os.name != 'nt':
        session_cipher()


def session_path(folder: Path) -> Path:
    return folder / ('session.dpapi' if os.name == 'nt' else 'session.fernet')


def save_session(folder: Path, state: dict) -> None:
    raw = json.dumps(state, ensure_ascii=False).encode('utf-8')
    data = windows_crypt(raw) if os.name == 'nt' else session_cipher().encrypt(raw)
    folder.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=folder, suffix='.tmp', delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(session_path(folder))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_session(folder: Path) -> dict | None:
    path = session_path(folder)
    if not path.exists():
        if os.name != 'nt' and (folder / 'session.dpapi').exists():
            raise GetmatchError('Эта сессия сохранена в Windows. Выбери кандидата и нажми «Обновить вход».')
        return None
    try:
        data = path.read_bytes()
        raw = windows_crypt(data, decrypt=True) if os.name == 'nt' else session_cipher().decrypt(data)
        state = json.loads(raw)
        if not isinstance(state, dict) or not isinstance(state.get('cookies'), list):
            raise ValueError
        return state
    except (ValueError, OSError, GetmatchError, InvalidToken):
        raise GetmatchError('Не удалось восстановить сохранённую сессию. '
                            'Кандидат сохранён. Выбери его и нажми «Обновить вход».') from None
