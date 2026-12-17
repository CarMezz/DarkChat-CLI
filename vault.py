"""Шифрование секретов (ключи API, токен бота) в config.json через Windows DPAPI.
Без сторонних библиотек: только ctypes. Расшифровать может лишь та же учётная
запись Windows на этом же ПК. Вне Windows секреты остаются как есть."""
import base64
import os

PREFIX = "dpapi:"
_ENTROPY = b"DarkChat/v1"
last_error = ""

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.c_void_p)]


def available():
    return os.name == "nt"


def is_protected(value):
    return isinstance(value, str) and value.startswith(PREFIX)


def _crypt(data, encrypt):
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    fn = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(_BLOB), ctypes.c_void_p, ctypes.POINTER(_BLOB),
                   ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_BLOB)]
    fn.restype = wintypes.BOOL

    def blob(raw):
        buf = ctypes.create_string_buffer(raw, len(raw))
        return _BLOB(len(raw), ctypes.addressof(buf)), buf

    src, keep1 = blob(data)
    ent, keep2 = blob(_ENTROPY)
    out = _BLOB()
    if not fn(ctypes.byref(src), None, ctypes.byref(ent), None, None, 0, ctypes.byref(out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def protect(text):
    """Строка -> 'dpapi:...'. Если шифрование невозможно, возвращает текст как есть."""
    global last_error
    if not text or is_protected(text) or not available():
        return text
    try:
        return PREFIX + base64.b64encode(_crypt(text.encode("utf-8"), True)).decode("ascii")
    except Exception as ex:
        last_error = str(ex)
        return text


def unprotect(text):
    """'dpapi:...' -> строка; None, если расшифровать не удалось."""
    if not is_protected(text):
        return text
    if not available():
        return None
    try:
        return _crypt(base64.b64decode(text[len(PREFIX):], validate=True), False).decode("utf-8")
    except Exception:
        return None


def status():
    if not available():
        return ("Шифрование ключей работает только в Windows (DPAPI). "
                "Здесь ключи лежат в config.json открытым текстом.")
    msg = ("Ключи API, токен Telegram-бота и пароли SSH лежат в config.json в зашифрованном виде (Windows DPAPI).\n"
           "Расшифровать их может только твоя учётная запись Windows на этом ПК: "
           "скопированный на другой ПК config.json ключей не раскроет, их придётся ввести заново "
           "(/key, /tg token, /ssh add).\n"
           "Это защита файла на диске. Программа, запущенная от твоего же пользователя, "
           "ключи получить всё равно может.")
    if last_error:
        msg += f"\nОшибка шифрования: {last_error}"
    return msg
