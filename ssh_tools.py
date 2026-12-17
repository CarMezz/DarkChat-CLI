"""Работа с удалёнными файлами и командами по SSH/SFTP для DarkChat CLI.

Используется в двух режимах:
1. Напрямую пользователем через команды /ssh ... в терминале.
2. Как встроенный MCP-сервер (builtin: "ssh") при /tools on — работает без Node.js
   и без пакета mcp.

Основной транспорт — paramiko (SFTP + SSH exec, пул соединений, пароль, ключи,
~/.ssh/config, ssh-agent, проверка ключей хостов). Если paramiko не установлен,
автоматически используется системный клиент ssh/scp (для входа по ключу/агенту).
"""
import base64
import difflib
import fnmatch
import getpass
import hashlib
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

MAX_READ_BYTES = 512 * 1024       # макс. байт при чтении файла целиком
TAIL_CHUNK_BYTES = 256 * 1024     # буфер с конца файла для tail
MAX_CMD_BYTES = 128 * 1024        # макс. байт stdout/stderr команды
MAX_GREP_FILE_BYTES = 256 * 1024  # макс. размер файла при SFTP-фоллбеке grep
MAX_TREE_DEPTH = 5
MAX_TREE_ENTRIES = 500

DEFAULT_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".tox", ".idea",
}

FORBIDDEN_DELETE = {
    "/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib64",
    "/opt", "/proc", "/root", "/run", "/sbin", "/srv", "/sys", "/tmp",
    "/usr", "/var",
}


class SshError(RuntimeError):
    """Понятная пользователю ошибка SSH/SFTP."""


def has_paramiko():
    try:
        import paramiko  # noqa: F401
        return True
    except ImportError:
        return False


def has_ssh_cli():
    return shutil.which("ssh") is not None


def backend_name():
    if has_paramiko():
        return "paramiko"
    if has_ssh_cli():
        return "ssh-cli"
    return "none"


def fmt_size(n):
    n = int(n or 0)
    if n < 1024:
        return f"{n} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024.0
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}".replace(".0 ", " ")
    return f"{n} B"


def fmt_mode(mode):
    try:
        return stat.filemode(int(mode))
    except Exception:
        return "----------"


def fmt_mtime(ts):
    if ts is None:
        return "                "
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except Exception:
        return "                "


def is_binary(data):
    return b"\x00" in data[:4096]


def parse_target(spec):
    """Разбирает [user@]host[:port] (включая IPv6 [::1]:2222) -> (user, host, port|None)."""
    s = str(spec or "").strip()
    if not s:
        return "", "", None
    user = ""
    if "@" in s:
        user, s = s.rsplit("@", 1)
    port = None
    host = s
    if s.startswith("["):
        end = s.find("]")
        if end != -1:
            host = s[1:end]
            rest = s[end + 1:]
            if rest.startswith(":") and rest[1:].isdigit():
                port = int(rest[1:])
    elif s.count(":") == 1:
        h, p = s.rsplit(":", 1)
        if p.isdigit():
            host, port = h, int(p)
    return user.strip(), host.strip(), port


def parse_host_path(spec, known_hosts):
    """'prod:/etc/nginx' -> ('prod', '/etc/nginx') только если 'prod' есть в known_hosts."""
    s = str(spec or "")
    if ":" in s:
        prefix, rest = s.split(":", 1)
        if prefix in known_hosts:
            return prefix, rest
    return None, s


def parse_line_range(spec):
    """'10-50' | '10:50' | '10-' | '-50' | '15' -> (start_line, end_line)."""
    s = str(spec or "").strip()
    if not s:
        return None, None
    sep = "-" if "-" in s else (":" if ":" in s else None)
    if sep is None:
        if s.isdigit() and int(s) >= 1:
            n = int(s)
            return n, n
        raise SshError(f"Неверный диапазон строк: «{spec}». Пример: 1-80")
    a, b = s.split(sep, 1)
    a, b = a.strip(), b.strip()
    start = int(a) if a.isdigit() and int(a) >= 1 else (None if not a else -1)
    end = int(b) if b.isdigit() and int(b) >= 1 else (None if not b else -1)
    if start == -1 or end == -1:
        raise SshError(f"Неверный диапазон строк: «{spec}». Пример: 1-80")
    if start and end and end < start:
        start, end = end, start
    return start, end


def resolve_remote_path(path, cwd, home):
    p = str(path or "").strip()
    base = cwd or home or "/"
    if not p or p == ".":
        return posixpath.normpath(base)
    if p == "~":
        return posixpath.normpath(home or "/")
    if p.startswith("~/"):
        return posixpath.normpath(posixpath.join(home or "/", p[2:]))
    if p.startswith("/"):
        return posixpath.normpath(p)
    return posixpath.normpath(posixpath.join(base, p))


def _default_ssh_config_path():
    return Path.home() / ".ssh" / "config"


def parse_ssh_config(path=None):
    """Читает ~/.ssh/config -> [(patterns, opts_dict), ...]."""
    p = Path(path) if path else _default_ssh_config_path()
    if not p.exists():
        return []
    blocks = []
    cur_pats, cur_opts = None, {}
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line and (line.find("=") < line.find(" ") or " " not in line):
            k, v = line.split("=", 1)
        else:
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            k, v = parts
        k = k.strip().lower()
        v = v.strip().strip('"')
        if k == "host":
            if cur_pats is not None:
                blocks.append((cur_pats, cur_opts))
            cur_pats = v.split()
            cur_opts = {}
        elif cur_pats is not None:
            if k == "identityfile":
                cur_opts.setdefault(k, []).append(v)
            else:
                cur_opts.setdefault(k, v)
    if cur_pats is not None:
        blocks.append((cur_pats, cur_opts))
    return blocks


def lookup_ssh_config(alias, path=None):
    """Возвращает объединённые параметры из ~/.ssh/config для указанного хоста (first match wins)."""
    merged = {}
    identities = []
    for pats, opts in parse_ssh_config(path):
        matched = False
        negated = False
        for pat in pats:
            if pat.startswith("!"):
                if fnmatch.fnmatch(alias, pat[1:]):
                    negated = True
            elif fnmatch.fnmatch(alias, pat):
                matched = True
        if matched and not negated:
            for k, v in opts.items():
                if k == "identityfile":
                    identities.extend(v)
                else:
                    merged.setdefault(k, v)
    if identities:
        merged["identityfile"] = identities
    return merged


def list_ssh_config_hosts(path=None):
    """Конкретные (без wildcards) хосты из ~/.ssh/config для импорта."""
    names = []
    for pats, _opts in parse_ssh_config(path):
        for pat in pats:
            if not pat.startswith("!") and not any(ch in pat for ch in "*?"):
                if pat not in names:
                    names.append(pat)
    out = {}
    for name in names:
        opts = lookup_ssh_config(name, path)
        ident = ""
        if opts.get("identityfile"):
            ident = opts["identityfile"][0]
        port = 22
        if str(opts.get("port", "")).isdigit():
            port = int(opts["port"])
        out[name] = {
            "host": opts.get("hostname", name),
            "port": port,
            "user": opts.get("user", ""),
            "key": ident,
        }
    return out


def _key_fingerprint(key):
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _safe_chmod_600(path):
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _make_tofu_policy(known_hosts_path, confirm_cb):
    import paramiko

    class _TofuPolicy(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client, hostname, key):
            fp = _key_fingerprint(key)
            ktype = key.get_name()
            if confirm_cb is None:
                raise SshError(
                    f"Неизвестный SSH-хост {hostname} ({ktype} {fp}). "
                    "Сначала проверь подключение командой /ssh test."
                )
            if not confirm_cb(hostname, ktype, fp):
                raise SshError(f"Ключ хоста {hostname} отклонён.")
            client.get_host_keys().add(hostname, ktype, key)
            try:
                kh = Path(known_hosts_path)
                kh.parent.mkdir(parents=True, exist_ok=True)
                saved = paramiko.HostKeys()
                if kh.exists():
                    try:
                        saved.load(str(kh))
                    except Exception:
                        pass
                saved.add(hostname, ktype, key)
                saved.save(str(kh))
                _safe_chmod_600(kh)
            except OSError:
                pass

    return _TofuPolicy()


class _ParamikoSession:
    """Постоянное SSH+SFTP соединение через paramiko."""

    kind = "paramiko"

    def __init__(self, client, sftp, home):
        self.client = client
        self.sftp = sftp
        self.home = home
        self.lock = threading.RLock()

    @classmethod
    def connect(cls, host_cfg, known_hosts_path, confirm_host_key=None,
                runtime_password="", prompt_password=None, host_alias=""):
        import paramiko

        raw_host = str(host_cfg.get("host") or "").strip()
        if not raw_host:
            raise SshError("У SSH-профиля не указан адрес хоста.")

        scfg = lookup_ssh_config(raw_host)
        hostname = scfg.get("hostname") or raw_host
        port = int(host_cfg.get("port") or scfg.get("port") or 22)
        user = (host_cfg.get("user") or scfg.get("user")
                or getpass.getuser() or "root")

        key_path = str(host_cfg.get("key") or "").strip()
        if not key_path and scfg.get("identityfile"):
            for cand in scfg["identityfile"]:
                exp = os.path.expanduser(cand)
                if os.path.exists(exp):
                    key_path = exp
                    break
        elif key_path:
            key_path = os.path.expanduser(key_path)
            if not os.path.exists(key_path):
                raise SshError(f"Файл SSH-ключа не найден: {key_path}")

        password = host_cfg.get("password") or runtime_password or None
        passphrase = host_cfg.get("passphrase") or None

        def _try_connect(pw):
            client = paramiko.SSHClient()
            for kh in (Path.home() / ".ssh" / "known_hosts", Path(known_hosts_path)):
                if kh.exists():
                    try:
                        client.load_host_keys(str(kh))
                    except Exception:
                        pass
            client.set_missing_host_key_policy(_make_tofu_policy(known_hosts_path, confirm_host_key))
            sock = None
            proxy_cmd = scfg.get("proxycommand")
            if proxy_cmd and proxy_cmd.lower() != "none":
                cmd = (proxy_cmd.replace("%h", hostname)
                       .replace("%p", str(port))
                       .replace("%r", user))
                sock = paramiko.ProxyCommand(cmd)
            kwargs = {
                "hostname": hostname,
                "port": port,
                "username": user,
                "timeout": 15,
                "banner_timeout": 15,
                "auth_timeout": 20,
                "allow_agent": True,
                "look_for_keys": True,
            }
            if key_path:
                kwargs["key_filename"] = key_path
            if passphrase:
                kwargs["passphrase"] = passphrase
            if pw:
                kwargs["password"] = pw
            if sock is not None:
                kwargs["sock"] = sock
            try:
                client.connect(**kwargs)
            except Exception:
                client.close()
                raise
            return client

        used_password = password
        try:
            client = _try_connect(password)
        except paramiko.BadHostKeyException as ex:
            raise SshError(
                f"ВНИМАНИЕ: ключ хоста {ex.hostname} изменился! Возможна атака MITM "
                f"или переустановка сервера.\nПроверь ~/.ssh/known_hosts и {known_hosts_path}."
            ) from ex
        except paramiko.AuthenticationException as ex:
            if not password and prompt_password is not None:
                entered = prompt_password(host_alias or hostname, f"{user}@{hostname}:{port}")
                if entered:
                    used_password = entered
                    try:
                        client = _try_connect(entered)
                    except paramiko.AuthenticationException as ex2:
                        raise SshError(f"Ошибка авторизации на {user}@{hostname}:{port}: {ex2}") from ex2
                else:
                    raise SshError(f"Авторизация на {user}@{hostname}:{port} отменена.") from ex
            else:
                raise SshError(f"Ошибка авторизации на {user}@{hostname}:{port}: {ex}") from ex
        except SshError:
            raise
        except Exception as ex:
            raise SshError(f"Не удалось подключиться к {user}@{hostname}:{port}: {ex}") from ex

        try:
            transport = client.get_transport()
            if transport is not None:
                transport.set_keepalive(30)
            sftp = client.open_sftp()
            try:
                home = sftp.normalize(".")
            except Exception:
                home = "/"
            sess = cls(client, sftp, home)
            sess._runtime_password = used_password if used_password and not host_cfg.get("password") else ""
            return sess
        except Exception as ex:
            client.close()
            raise SshError(f"Подключение SSH открыто, но не удалось запустить SFTP: {ex}") from ex

    def is_alive(self):
        with self.lock:
            try:
                t = self.client.get_transport()
                if t is None or not t.is_active():
                    return False
                ch = self.sftp.get_channel()
                return ch is not None and not ch.closed
            except Exception:
                return False

    def close(self):
        with self.lock:
            try:
                self.sftp.close()
            except Exception:
                pass
            try:
                self.client.close()
            except Exception:
                pass

    def stat(self, rpath, follow_symlinks=True):
        with self.lock:
            return self.sftp.stat(rpath) if follow_symlinks else self.sftp.lstat(rpath)

    def readlink(self, rpath):
        with self.lock:
            return self.sftp.readlink(rpath)

    def listdir_attr(self, rpath):
        with self.lock:
            return self.sftp.listdir_attr(rpath)

    def read_bytes(self, rpath, max_bytes=MAX_READ_BYTES, from_end=False):
        with self.lock:
            st = self.sftp.stat(rpath)
            if stat.S_ISDIR(st.st_mode):
                raise SshError(f"«{rpath}» — это каталог, а не файл. Используй list_dir.")
            size = int(st.st_size or 0)
            truncated = False
            with self.sftp.open(rpath, "rb") as f:
                if from_end and size > max_bytes:
                    f.seek(size - max_bytes)
                    data = f.read(max_bytes)
                    truncated = True
                else:
                    data = f.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        data = data[:max_bytes]
                        truncated = True
            return data, size, truncated

    def write_bytes(self, rpath, data, append=False):
        with self.lock:
            mode = "ab" if append else "wb"
            with self.sftp.open(rpath, mode) as f:
                f.write(data)

    def mkdir_p(self, rpath):
        with self.lock:
            rpath = posixpath.normpath(rpath)
            if rpath in ("", "/", "."):
                return
            parts = []
            cur = rpath
            while cur not in ("", "/", "."):
                try:
                    st = self.sftp.stat(cur)
                    if not stat.S_ISDIR(st.st_mode):
                        raise SshError(f"Путь «{cur}» уже существует и не является каталогом.")
                    break
                except OSError:
                    parts.append(cur)
                    parent = posixpath.dirname(cur)
                    if parent == cur:
                        break
                    cur = parent
            for d in reversed(parts):
                self.sftp.mkdir(d)

    def rename(self, src, dst):
        with self.lock:
            try:
                self.sftp.posix_rename(src, dst)
            except Exception:
                self.sftp.rename(src, dst)

    def remove_file(self, rpath):
        with self.lock:
            self.sftp.remove(rpath)

    def rmdir(self, rpath):
        with self.lock:
            self.sftp.rmdir(rpath)

    def download(self, rpath, local_path):
        with self.lock:
            self.sftp.get(rpath, str(local_path))

    def upload(self, local_path, rpath):
        with self.lock:
            self.sftp.put(str(local_path), rpath)

    def exec_raw(self, command, timeout=30, max_bytes=MAX_CMD_BYTES):
        with self.lock:
            transport = self.client.get_transport()
            if transport is None or not transport.is_active():
                raise SshError("SSH-соединение разорвано.")
            chan = transport.open_session(timeout=15)
            chan.exec_command(command)
            deadline = time.monotonic() + max(1, int(timeout))
            out_buf, err_buf = bytearray(), bytearray()
            truncated = False
            try:
                while True:
                    did = False
                    while chan.recv_ready():
                        did = True
                        chunk = chan.recv(8192)
                        if not chunk:
                            break
                        if len(out_buf) < max_bytes:
                            out_buf.extend(chunk[:max_bytes - len(out_buf)])
                        else:
                            truncated = True
                    while chan.recv_stderr_ready():
                        did = True
                        chunk = chan.recv_stderr(8192)
                        if not chunk:
                            break
                        if len(err_buf) < max_bytes:
                            err_buf.extend(chunk[:max_bytes - len(err_buf)])
                        else:
                            truncated = True
                    if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                        break
                    if time.monotonic() > deadline:
                        raise SshError(f"Таймаут выполнения команды ({timeout}с).")
                    if not did:
                        time.sleep(0.03)
                code = chan.recv_exit_status()
            finally:
                chan.close()
            return (
                code,
                out_buf.decode("utf-8", errors="replace"),
                err_buf.decode("utf-8", errors="replace"),
                truncated,
            )


class _CliSession:
    """Резервный бэкенд через системные ssh/scp (когда paramiko не установлен)."""

    kind = "ssh-cli"

    def __init__(self, host_cfg, home):
        self.host_cfg = dict(host_cfg)
        self.home = home
        self.lock = threading.RLock()
        self._runtime_password = ""

    @classmethod
    def connect(cls, host_cfg, known_hosts_path=None, **_ignored):
        if not has_ssh_cli():
            raise SshError("Не найден ни paramiko (pip install paramiko), ни системный клиент ssh.")
        if host_cfg.get("password"):
            raise SshError(
                "Для входа по паролю установи paramiko: pip install paramiko\n"
                "(системный ssh поддерживает вход по ключам и ~/.ssh/config)."
            )
        sess = cls(host_cfg, "/")
        code, out, err, _ = sess.exec_raw("pwd", timeout=15)
        if code != 0:
            raise SshError(f"Ошибка подключения ssh: {(err or out).strip() or f'код {code}'}")
        sess.home = out.strip().splitlines()[-1] if out.strip() else "/"
        return sess

    def _target(self):
        host = str(self.host_cfg.get("host") or "").strip()
        user = str(self.host_cfg.get("user") or "").strip()
        return f"{user}@{host}" if user else host

    def _base_args(self, scp=False):
        cmd = ["scp" if scp else "ssh",
               "-o", "BatchMode=yes",
               "-o", "ConnectTimeout=15",
               "-o", "StrictHostKeyChecking=accept-new"]
        port = self.host_cfg.get("port")
        if port and int(port) != 22:
            cmd += ["-P" if scp else "-p", str(int(port))]
        key = str(self.host_cfg.get("key") or "").strip()
        if key:
            cmd += ["-i", os.path.expanduser(key)]
        return cmd

    def is_alive(self):
        return True

    def close(self):
        pass

    def exec_raw(self, command, timeout=30, max_bytes=MAX_CMD_BYTES, stdin_bytes=None):
        with self.lock:
            args = self._base_args(scp=False) + [self._target(), command]
            try:
                p = subprocess.run(
                    args, input=stdin_bytes, capture_output=True,
                    timeout=max(1, int(timeout)),
                )
            except subprocess.TimeoutExpired as ex:
                raise SshError(f"Таймаут выполнения команды ({timeout}с).") from ex
            except OSError as ex:
                raise SshError(f"Не удалось запустить ssh: {ex}") from ex
            out_b, err_b = p.stdout or b"", p.stderr or b""
            trunc = len(out_b) > max_bytes or len(err_b) > max_bytes
            return (
                p.returncode,
                out_b[:max_bytes].decode("utf-8", errors="replace"),
                err_b[:max_bytes].decode("utf-8", errors="replace"),
                trunc,
            )

    def _exec_bytes(self, command, timeout=30):
        with self.lock:
            args = self._base_args(scp=False) + [self._target(), command]
            try:
                p = subprocess.run(args, capture_output=True, timeout=max(1, int(timeout)))
            except subprocess.TimeoutExpired as ex:
                raise SshError(f"Таймаут чтения ({timeout}с).") from ex
            return p.returncode, p.stdout or b"", (p.stderr or b"").decode("utf-8", errors="replace")

    def stat(self, rpath, follow_symlinks=True):
        flag = "-L " if follow_symlinks else ""
        q = shlex.quote(rpath)
        cmd = (
            f"stat {flag}-c '%f|%s|%Y|%u|%g' {q} 2>/dev/null "
            f"|| stat {flag}-f '%Xp|%z|%m|%u|%g' {q}"
        )
        code, out, err, _ = self.exec_raw(cmd, timeout=15)
        if code != 0 or "|" not in out:
            raise FileNotFoundError(err.strip() or rpath)
        parts = out.strip().splitlines()[0].split("|")
        return SimpleNamespace(
            st_mode=int(parts[0], 16),
            st_size=int(parts[1]),
            st_mtime=int(parts[2]),
            st_uid=int(parts[3]),
            st_gid=int(parts[4]),
        )

    def readlink(self, rpath):
        code, out, err, _ = self.exec_raw(f"readlink {shlex.quote(rpath)}", timeout=10)
        if code != 0:
            raise OSError(err.strip() or rpath)
        return out.strip()

    def listdir_attr(self, rpath):
        q = shlex.quote(rpath)
        # Используем python3 на сервере для точного листинга (пробелы/юникод), иначе fallback на ls
        py_script = (
            "import os, sys, json; p = sys.argv[1]; "
            "out = []; "
            "for n in os.listdir(p): "
            " st = os.lstat(os.path.join(p, n)); "
            " out.append([n, st.st_mode, st.st_size, int(st.st_mtime)]); "
            "print(json.dumps(out))"
        )
        code, out, err, _ = self.exec_raw(
            f"python3 -c {shlex.quote(py_script)} {q}", timeout=20
        )
        if code == 0 and out.strip().startswith("["):
            import json
            rows = json.loads(out)
            return [
                SimpleNamespace(filename=r[0], st_mode=r[1], st_size=r[2], st_mtime=r[3])
                for r in rows
            ]
        # Fallback на ls -la
        code, out, err, _ = self.exec_raw(f"LC_ALL=C ls -la -- {q}", timeout=20)
        if code != 0:
            raise OSError(err.strip() or f"Не удалось прочитать каталог: {rpath}")
        items = []
        for line in out.splitlines():
            if not line or line.startswith("total "):
                continue
            parts = line.split(None, 8)
            if len(parts) < 9:
                continue
            perm, size_s, name = parts[0], parts[4], parts[8]
            if name in (".", ".."):
                continue
            if " -> " in name and perm.startswith("l"):
                name = name.split(" -> ", 1)[0]
            mode = _perm_str_to_mode(perm)
            items.append(SimpleNamespace(
                filename=name, st_mode=mode,
                st_size=int(size_s) if size_s.isdigit() else 0,
                st_mtime=None,
            ))
        return items

    def read_bytes(self, rpath, max_bytes=MAX_READ_BYTES, from_end=False):
        st = self.stat(rpath)
        if stat.S_ISDIR(st.st_mode):
            raise SshError(f"«{rpath}» — это каталог, а не файл. Используй list_dir.")
        size = int(st.st_size or 0)
        q = shlex.quote(rpath)
        if from_end and size > max_bytes:
            cmd = f"tail -c {int(max_bytes)} -- {q}"
            truncated = True
        else:
            cmd = f"head -c {int(max_bytes) + 1} -- {q}"
            truncated = False
        code, data, err = self._exec_bytes(cmd, timeout=30)
        if code != 0:
            raise OSError(err.strip() or f"Не удалось прочитать: {rpath}")
        if not from_end and len(data) > max_bytes:
            data = data[:max_bytes]
            truncated = True
        return data, size, truncated

    def write_bytes(self, rpath, data, append=False):
        op = ">>" if append else ">"
        code, _out, err, _ = self.exec_raw(
            f"cat {op} {shlex.quote(rpath)}", timeout=30, stdin_bytes=data
        )
        if code != 0:
            raise OSError(err.strip() or f"Не удалось записать: {rpath}")

    def mkdir_p(self, rpath):
        code, _out, err, _ = self.exec_raw(f"mkdir -p -- {shlex.quote(rpath)}", timeout=15)
        if code != 0:
            raise OSError(err.strip() or rpath)

    def rename(self, src, dst):
        code, _out, err, _ = self.exec_raw(
            f"mv -- {shlex.quote(src)} {shlex.quote(dst)}", timeout=15
        )
        if code != 0:
            raise OSError(err.strip() or src)

    def remove_file(self, rpath):
        code, _out, err, _ = self.exec_raw(f"rm -f -- {shlex.quote(rpath)}", timeout=15)
        if code != 0:
            raise OSError(err.strip() or rpath)

    def rmdir(self, rpath):
        code, _out, err, _ = self.exec_raw(f"rmdir -- {shlex.quote(rpath)}", timeout=15)
        if code != 0:
            raise OSError(err.strip() or rpath)

    def download(self, rpath, local_path):
        args = self._base_args(scp=False) + [self._target(), f"cat -- {shlex.quote(rpath)}"]
        with open(local_path, "wb") as f:
            p = subprocess.run(args, stdout=f, stderr=subprocess.PIPE, timeout=300)
        if p.returncode != 0:
            try:
                os.remove(local_path)
            except OSError:
                pass
            raise SshError((p.stderr or b"").decode("utf-8", errors="replace").strip() or "Ошибка скачивания")

    def upload(self, local_path, rpath):
        args = self._base_args(scp=False) + [self._target(), f"cat > {shlex.quote(rpath)}"]
        with open(local_path, "rb") as f:
            p = subprocess.run(args, stdin=f, stderr=subprocess.PIPE, timeout=300)
        if p.returncode != 0:
            raise SshError((p.stderr or b"").decode("utf-8", errors="replace").strip() or "Ошибка загрузки")


def _perm_str_to_mode(perm):
    if not perm or len(perm) < 10:
        return stat.S_IFREG | 0o644
    ft = {"d": stat.S_IFDIR, "l": stat.S_IFLNK, "-": stat.S_IFREG}.get(perm[0], stat.S_IFREG)
    bits = 0
    for i, ch in enumerate(perm[1:10]):
        if ch in ("r", "w", "x", "s", "t"):
            bits |= 1 << (8 - i)
    return ft | bits


class SshManager:
    """Менеджер SSH-профилей, пула соединений и файловых/удалённых операций."""

    def __init__(self, cfg, save_cfg=None, known_hosts_path=None,
                 confirm_host_key=None, prompt_password=None):
        self.cfg = cfg
        self._save_cfg = save_cfg
        self.known_hosts_path = Path(known_hosts_path) if known_hosts_path else (
            Path.home() / ".ssh" / "darkchat_known_hosts"
        )
        self._confirm_host_key = confirm_host_key
        self._prompt_password = prompt_password
        self._sessions = {}           # name -> _ParamikoSession | _CliSession
        self._cwds = {}               # name -> remote cwd
        self._runtime_passwords = {}  # name -> password (только в памяти на сессию)
        self._lock = threading.RLock()

    def _save(self):
        if self._save_cfg is not None:
            self._save_cfg(self.cfg)

    def hosts(self):
        h = self.cfg.get("ssh_hosts")
        if not isinstance(h, dict):
            h = {}
            self.cfg["ssh_hosts"] = h
        return h

    def active_name(self):
        h = self.hosts()
        cur = self.cfg.get("ssh_host") or ""
        if cur in h:
            return cur
        return next(iter(h), "")

    def resolve_host(self, name=None):
        h = self.hosts()
        if not h:
            raise SshError(
                "SSH-серверы не настроены. Добавь сервер командой: "
                "/ssh add имя user@host"
            )
        key = str(name or "").strip()
        if not key:
            key = self.active_name()
        if key not in h:
            found = next((k for k in h if k.lower() == key.lower()), None)
            if not found:
                avail = ", ".join(h)
                raise SshError(f"SSH-профиль «{key}» не найден. Доступны: {avail}")
            key = found
        return key, h[key]

    def add_host(self, name, host, port=22, user="", key="", password="",
                 passphrase="", root="", readonly=False):
        name = str(name or "").strip()
        if not name or any(ch.isspace() or ch in ":/\\" for ch in name):
            raise SshError("Имя профиля не должно содержать пробелы, ':', '/' или '\\'.")
        host = str(host or "").strip()
        if not host:
            raise SshError("Укажи адрес хоста.")
        port = int(port or 22)
        if not (1 <= port <= 65535):
            raise SshError("Порт должен быть от 1 до 65535.")
        entry = {
            "host": host,
            "port": port,
            "user": str(user or "").strip(),
            "key": str(key or "").strip(),
            "password": str(password or ""),
            "passphrase": str(passphrase or ""),
            "root": str(root or "").strip(),
            "readonly": bool(readonly),
        }
        self.disconnect(name)
        self.hosts()[name] = entry
        if entry["root"]:
            self._cwds[name] = entry["root"]
        else:
            self._cwds.pop(name, None)
        self.cfg["ssh_host"] = name
        self._save()
        return entry

    def del_host(self, name):
        key, _ = self.resolve_host(name)
        self.disconnect(key)
        self._cwds.pop(key, None)
        self._runtime_passwords.pop(key, None)
        del self.hosts()[key]
        if self.cfg.get("ssh_host") == key:
            self.cfg["ssh_host"] = next(iter(self.hosts()), "")
        self._save()
        return key

    def set_active(self, name):
        key, _ = self.resolve_host(name)
        self.cfg["ssh_host"] = key
        self._save()
        return key

    def set_readonly(self, name, value):
        key, entry = self.resolve_host(name)
        entry["readonly"] = bool(value)
        self._save()
        return key

    def is_connected(self, name):
        with self._lock:
            s = self._sessions.get(name)
            return bool(s and s.is_alive())

    def disconnect(self, name=None):
        with self._lock:
            if name is None or name == "all":
                for s in list(self._sessions.values()):
                    s.close()
                self._sessions.clear()
                return
            s = self._sessions.pop(name, None)
            if s is not None:
                s.close()

    def close_all(self):
        self.disconnect("all")

    def _connect_fresh(self, name, host_cfg):
        if has_paramiko():
            sess = _ParamikoSession.connect(
                host_cfg,
                known_hosts_path=self.known_hosts_path,
                confirm_host_key=self._confirm_host_key,
                runtime_password=self._runtime_passwords.get(name, ""),
                prompt_password=self._prompt_password,
                host_alias=name,
            )
            if getattr(sess, "_runtime_password", ""):
                self._runtime_passwords[name] = sess._runtime_password
            return sess
        return _CliSession.connect(host_cfg, known_hosts_path=self.known_hosts_path)

    def _get_session(self, host=None):
        name, host_cfg = self.resolve_host(host)
        with self._lock:
            sess = self._sessions.get(name)
            if sess is not None and sess.is_alive():
                return name, host_cfg, sess, True
            if sess is not None:
                sess.close()
                self._sessions.pop(name, None)
        sess = self._connect_fresh(name, host_cfg)
        with self._lock:
            self._sessions[name] = sess
            if name not in self._cwds:
                root = str(host_cfg.get("root") or "").strip()
                self._cwds[name] = resolve_remote_path(root, sess.home, sess.home) if root else sess.home
        return name, host_cfg, sess, False

    def _run(self, host, fn, *, retry_on_drop=True, mutating=False):
        name, host_cfg, sess, reused = self._get_session(host)
        if mutating and host_cfg.get("readonly"):
            raise SshError(
                f"Сервер «{name}» открыт в режиме только чтения (readonly). "
                f"Отключить: /ssh ro {name} off"
            )
        try:
            return fn(name, host_cfg, sess)
        except Exception as ex:
            if reused and retry_on_drop and not sess.is_alive():
                self.disconnect(name)
                name, host_cfg, sess, _ = self._get_session(name)
                return fn(name, host_cfg, sess)
            if isinstance(ex, SshError):
                raise
            raise SshError(f"SSH [{name}]: {ex}") from ex

    def _rpath(self, name, sess, path):
        cwd = self._cwds.get(name) or sess.home or "/"
        return resolve_remote_path(path, cwd, sess.home)

    def get_cwd(self, host=None):
        name, host_cfg = self.resolve_host(host)
        if name in self._cwds:
            return name, self._cwds[name]
        return name, (host_cfg.get("root") or "~")

    # ---------- обзор и диагностика ----------
    def list_hosts_text(self):
        h = self.hosts()
        if not h:
            return (
                f"SSH-серверы не настроены (бэкенд: {backend_name()}).\n"
                "Добавить: /ssh add имя user@host  или  /ssh import"
            )
        active = self.active_name()
        lines = [f"SSH-серверы (бэкенд: {backend_name()}):"]
        for name, cfg in h.items():
            mark = "*" if name == active else " "
            user = cfg.get("user") or "(авто)"
            port = cfg.get("port") or 22
            addr = f"{user}@{cfg.get('host', '?')}:{port}"
            flags = []
            if self.is_connected(name):
                flags.append("подключён")
            if cfg.get("readonly"):
                flags.append("только чтение")
            if cfg.get("key"):
                flags.append(f"ключ:{Path(cfg['key']).name}")
            elif cfg.get("password"):
                flags.append("пароль")
            cwd = self._cwds.get(name) or cfg.get("root") or "~"
            fl = f"  [{', '.join(flags)}]" if flags else ""
            lines.append(f" {mark} {name:<12} {addr:<28} dir:{cwd}{fl}")
        return "\n".join(lines)

    def test_connection(self, host=None):
        t0 = time.monotonic()

        def _op(name, _cfg, sess):
            dt = int((time.monotonic() - t0) * 1000)
            cwd = self._cwds.get(name) or sess.home
            info = ""
            try:
                code, out, _err, _ = sess.exec_raw("uname -srn", timeout=10)
                if code == 0 and out.strip():
                    info = f" | {out.strip()}"
            except Exception:
                pass
            return f"OK [{name}] ({sess.kind}, {dt} мс) | home: {sess.home} | cwd: {cwd}{info}"

        return self._run(host, _op)

    def cd(self, path, host=None):
        def _op(name, _cfg, sess):
            rpath = self._rpath(name, sess, path)
            try:
                st = sess.stat(rpath, follow_symlinks=True)
            except OSError as ex:
                raise SshError(f"Каталог не найден: {rpath} ({ex})") from ex
            if not stat.S_ISDIR(st.st_mode):
                raise SshError(f"Не каталог: {rpath}")
            self._cwds[name] = rpath
            return f"[{name}] {rpath}"

        return self._run(host, _op)

    # ---------- чтение и просмотр ----------
    def list_dir(self, path="", host=None, show_hidden=False, limit=200):
        limit = max(1, min(int(limit or 200), 1000))

        def _op(name, _cfg, sess):
            rpath = self._rpath(name, sess, path)
            try:
                attrs = sess.listdir_attr(rpath)
            except OSError as ex:
                raise SshError(f"Не удалось открыть каталог «{rpath}»: {ex}") from ex
            items = []
            hidden_count = 0
            for a in attrs:
                fn = a.filename
                if not show_hidden and fn.startswith("."):
                    hidden_count += 1
                    continue
                is_dir = stat.S_ISDIR(a.st_mode)
                is_lnk = stat.S_ISLNK(a.st_mode)
                items.append((0 if is_dir else 1, fn.lower(), fn, a, is_dir, is_lnk))
            items.sort(key=lambda x: (x[0], x[1]))
            total = len(items)
            shown = items[:limit]
            hdr = f"[{name}:{rpath}] элементов: {total}"
            if hidden_count:
                hdr += f" (скрытых: {hidden_count}, show_hidden=true чтобы показать)"
            lines = [hdr]
            for _, _, fn, a, is_dir, is_lnk in shown:
                mode_s = fmt_mode(a.st_mode)
                size_s = "<DIR>" if is_dir else fmt_size(a.st_size)
                mt_s = fmt_mtime(a.st_mtime)
                suffix = "/" if is_dir else ""
                if is_lnk:
                    try:
                        target = sess.readlink(posixpath.join(rpath, fn))
                        suffix = f" -> {target}"
                    except Exception:
                        suffix = "@"
                lines.append(f"  {mode_s}  {size_s:>9}  {mt_s}  {fn}{suffix}")
            if total > limit:
                lines.append(f"  ... и ещё {total - limit} (увеличь limit)")
            return "\n".join(lines)

        return self._run(host, _op)

    def tree(self, path="", host=None, max_depth=2, max_entries=100, show_hidden=False):
        max_depth = max(1, min(int(max_depth or 2), MAX_TREE_DEPTH))
        max_entries = max(1, min(int(max_entries or 100), MAX_TREE_ENTRIES))

        def _op(name, _cfg, sess):
            root = self._rpath(name, sess, path)
            try:
                st = sess.stat(root)
            except OSError as ex:
                raise SshError(f"Путь не найден: {root} ({ex})") from ex
            if not stat.S_ISDIR(st.st_mode):
                raise SshError(f"«{root}» — не каталог.")
            lines = [f"[{name}:{root}]"]
            state = {"count": 0, "truncated": False}

            def walk(cur, prefix, depth):
                if state["count"] >= max_entries:
                    state["truncated"] = True
                    return
                try:
                    attrs = sess.listdir_attr(cur)
                except OSError as ex:
                    lines.append(f"{prefix}[нет доступа: {ex}]")
                    return
                entries = []
                for a in attrs:
                    fn = a.filename
                    if not show_hidden and fn.startswith("."):
                        continue
                    is_dir = stat.S_ISDIR(a.st_mode)
                    is_lnk = stat.S_ISLNK(a.st_mode)
                    entries.append((0 if is_dir else 1, fn.lower(), fn, a, is_dir, is_lnk))
                entries.sort(key=lambda x: (x[0], x[1]))
                for idx, (_, _, fn, a, is_dir, is_lnk) in enumerate(entries):
                    if state["count"] >= max_entries:
                        state["truncated"] = True
                        return
                    state["count"] += 1
                    last = idx == len(entries) - 1
                    branch = "└── " if last else "├── "
                    child_prefix = prefix + ("    " if last else "│   ")
                    if is_dir and not is_lnk:
                        if fn in DEFAULT_SKIP_DIRS and not show_hidden:
                            lines.append(f"{prefix}{branch}{fn}/  [пропущено]")
                        else:
                            lines.append(f"{prefix}{branch}{fn}/")
                            if depth < max_depth:
                                walk(posixpath.join(cur, fn), child_prefix, depth + 1)
                    else:
                        extra = "@" if is_lnk else f" ({fmt_size(a.st_size)})"
                        lines.append(f"{prefix}{branch}{fn}{extra}")

            walk(root, "", 1)
            if state["truncated"]:
                lines.append(f"... [обрезано на {max_entries} элементах]")
            return "\n".join(lines)

        return self._run(host, _op)

    def read_file_raw(self, path, host=None, start_line=None, end_line=None,
                      tail_lines=None, encoding="utf-8"):
        def _op(name, _cfg, sess):
            rpath = self._rpath(name, sess, path)
            use_tail = tail_lines is not None and int(tail_lines) > 0
            try:
                data, size, trunc_bytes = sess.read_bytes(
                    rpath,
                    max_bytes=TAIL_CHUNK_BYTES if use_tail else MAX_READ_BYTES,
                    from_end=use_tail,
                )
            except SshError:
                raise
            except OSError as ex:
                raise SshError(f"Не удалось прочитать «{rpath}»: {ex}") from ex
            if is_binary(data):
                raise SshError(
                    f"Файл «{rpath}» бинарный ({fmt_size(size)}). "
                    "Для скачивания используй download_file / /ssh get."
                )
            text = data.decode(encoding or "utf-8", errors="replace")
            all_lines = text.splitlines()
            total = len(all_lines)
            if use_tail:
                n = int(tail_lines)
                if trunc_bytes and all_lines:
                    # Первая строка чанка с конца может быть обрезана посередине
                    all_lines = all_lines[1:]
                picked = all_lines[-n:]
                first_no = max(1, len(all_lines) - len(picked) + 1) if not trunc_bytes else None
            else:
                s = max(1, int(start_line)) if start_line else 1
                e = min(total, int(end_line)) if end_line else total
                if s > total and total > 0:
                    picked = []
                else:
                    picked = all_lines[s - 1:e]
                first_no = s
            return {
                "host": name,
                "path": rpath,
                "size": size,
                "lines": picked,
                "first_line": first_no,
                "total_lines": total,
                "truncated_bytes": trunc_bytes,
                "tail": use_tail,
            }

        return self._run(host, _op)

    def read_file(self, path, host=None, start_line=None, end_line=None,
                  tail_lines=None, encoding="utf-8", max_chars=None):
        info = self.read_file_raw(
            path, host=host, start_line=start_line, end_line=end_line,
            tail_lines=tail_lines, encoding=encoding,
        )
        lines = info["lines"]
        first_no = info["first_line"]
        total = info["total_lines"]
        size_s = fmt_size(info["size"])

        if info["tail"]:
            hdr = f"[{info['host']}:{info['path']} | последние {len(lines)} строк, размер {size_s}]"
        else:
            last_no = (first_no + len(lines) - 1) if lines else first_no
            more = "+" if info["truncated_bytes"] else ""
            hdr = (f"[{info['host']}:{info['path']} | строки {first_no}-{last_no} "
                   f"из {total}{more}, размер {size_s}]")

        if not lines:
            return hdr + "\n(пусто)"

        out_lines = [hdr]
        chars = len(hdr)
        shown_count = 0
        for i, ln in enumerate(lines):
            if first_no is not None:
                row = f"{first_no + i:>5} | {ln}"
            else:
                row = f"  {ln}"
            if max_chars and chars + len(row) + 1 > max_chars and shown_count > 0:
                if first_no is not None:
                    nxt = first_no + i
                    out_lines.append(
                        f"... [обрезано; продолжение: read_file с start_line={nxt}]"
                    )
                else:
                    out_lines.append("... [обрезано]")
                break
            out_lines.append(row)
            chars += len(row) + 1
            shown_count += 1
        else:
            if info["truncated_bytes"] and not info["tail"]:
                out_lines.append(
                    f"... [файл больше {fmt_size(MAX_READ_BYTES)}; используй tail_lines или /ssh get]"
                )
        return "\n".join(out_lines)

    def file_info(self, path, host=None):
        def _op(name, _cfg, sess):
            rpath = self._rpath(name, sess, path)
            try:
                lst = sess.stat(rpath, follow_symlinks=False)
            except OSError as ex:
                raise SshError(f"Путь не найден: {rpath} ({ex})") from ex
            is_lnk = stat.S_ISLNK(lst.st_mode)
            target = ""
            if is_lnk:
                try:
                    target = sess.readlink(rpath)
                except Exception:
                    target = "?"
            if stat.S_ISDIR(lst.st_mode):
                kind = "каталог"
            elif is_lnk:
                kind = f"симлинк -> {target}"
            elif stat.S_ISREG(lst.st_mode):
                kind = "файл"
            else:
                kind = "специальный файл"
            octal = oct(stat.S_IMODE(lst.st_mode))
            lines = [
                f"[{name}:{rpath}]",
                f"  тип:       {kind}",
                f"  размер:    {fmt_size(lst.st_size)} ({lst.st_size} байт)",
                f"  права:     {fmt_mode(lst.st_mode)} ({octal})",
                f"  изменён:   {fmt_mtime(lst.st_mtime)}",
            ]
            uid = getattr(lst, "st_uid", None)
            gid = getattr(lst, "st_gid", None)
            if uid is not None or gid is not None:
                lines.append(f"  владелец:  uid={uid} gid={gid}")
            return "\n".join(lines)

        return self._run(host, _op)

    def find_files(self, pattern, path="", host=None, file_type="", max_results=100):
        pat = str(pattern or "*").strip() or "*"
        max_results = max(1, min(int(max_results or 100), 500))
        ft = str(file_type or "").strip().lower()

        def _op(name, _cfg, sess):
            root = self._rpath(name, sess, path)
            # Быстрый путь: find на сервере
            prune = " -o ".join(f"-name {shlex.quote(d)}" for d in sorted(DEFAULT_SKIP_DIRS))
            type_flag = " -type f" if ft in ("f", "file") else (" -type d" if ft in ("d", "dir") else "")
            cmd = (
                f"find {shlex.quote(root)} "
                f"\\( {prune} \\) -prune -o "
                f"{type_flag} -iname {shlex.quote(pat)} -print 2>/dev/null"
            )
            try:
                code, out, _err, _ = sess.exec_raw(cmd, timeout=25)
                if code in (0, 1) and (out.strip() or code == 0):
                    found = [ln for ln in out.splitlines() if ln.strip()]
                    if found:
                        shown = found[:max_results]
                        hdr = f"[{name}:{root}] найдено: {len(found)} (шаблон: {pat})"
                        tail = [f"... и ещё {len(found) - max_results}"] if len(found) > max_results else []
                        return "\n".join([hdr] + ["  " + f for f in shown] + tail)
                    return f"[{name}:{root}] ничего не найдено по шаблону «{pat}»."
            except Exception:
                pass

            # SFTP-фоллбек (если на сервере нет shell / find)
            matches = []
            pat_l = pat.lower()

            def walk(cur, depth):
                if len(matches) >= max_results or depth > 8:
                    return
                try:
                    attrs = sess.listdir_attr(cur)
                except OSError:
                    return
                for a in attrs:
                    fn = a.filename
                    full = posixpath.join(cur, fn)
                    is_dir = stat.S_ISDIR(a.st_mode)
                    is_lnk = stat.S_ISLNK(a.st_mode)
                    if is_dir and fn in DEFAULT_SKIP_DIRS:
                        continue
                    ok_type = (
                        (not ft)
                        or (ft in ("d", "dir") and is_dir)
                        or (ft in ("f", "file") and not is_dir)
                    )
                    if ok_type and fnmatch.fnmatch(fn.lower(), pat_l):
                        matches.append(full)
                        if len(matches) >= max_results:
                            return
                    if is_dir and not is_lnk:
                        walk(full, depth + 1)

            walk(root, 0)
            if not matches:
                return f"[{name}:{root}] ничего не найдено по шаблону «{pat}»."
            return "\n".join([f"[{name}:{root}] найдено: {len(matches)} (шаблон: {pat})"]
                             + ["  " + m for m in matches])

        return self._run(host, _op)

    def grep(self, pattern, path="", host=None, glob="", ignore_case=False, max_matches=50):
        pat = str(pattern or "")
        if not pat:
            raise SshError("Укажи текст или регулярное выражение для поиска.")
        max_matches = max(1, min(int(max_matches or 50), 200))

        def _op(name, _cfg, sess):
            root = self._rpath(name, sess, path)
            flags = "-rnIi" if ignore_case else "-rnI"
            excludes = " ".join(f"--exclude-dir={shlex.quote(d)}" for d in sorted(DEFAULT_SKIP_DIRS))
            inc = f" --include={shlex.quote(glob)}" if glob else ""
            cmd = (
                f"grep {flags} {excludes}{inc} -E -m {max_matches} -- "
                f"{shlex.quote(pat)} {shlex.quote(root)} 2>/dev/null"
            )
            try:
                code, out, _err, _ = sess.exec_raw(cmd, timeout=25)
                if code in (0, 1):
                    rows = [ln[:300] + ("..." if len(ln) > 300 else "")
                            for ln in out.splitlines() if ln]
                    if not rows:
                        return f"[{name}:{root}] совпадений для «{pat}» не найдено."
                    more = len(rows) > max_matches
                    rows = rows[:max_matches]
                    hdr = f"[{name}:{root}] совпадений: {len(rows)}{'+' if more else ''}"
                    return "\n".join([hdr] + rows)
            except Exception:
                pass

            # SFTP-фоллбек (для SFTP-only серверов)
            rx_flags = re.IGNORECASE if ignore_case else 0
            try:
                rx = re.compile(pat, rx_flags)
            except re.error:
                rx = re.compile(re.escape(pat), rx_flags)

            hits = []

            def scan_file(fpath):
                try:
                    data, _sz, _tr = sess.read_bytes(fpath, max_bytes=MAX_GREP_FILE_BYTES)
                except Exception:
                    return
                if is_binary(data):
                    return
                for lineno, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                    if rx.search(line):
                        snippet = line[:260] + ("..." if len(line) > 260 else "")
                        hits.append(f"{fpath}:{lineno}:{snippet}")
                        if len(hits) >= max_matches:
                            return

            def walk(cur, depth):
                if len(hits) >= max_matches or depth > 6:
                    return
                try:
                    st = sess.stat(cur)
                except OSError:
                    return
                if not stat.S_ISDIR(st.st_mode):
                    scan_file(cur)
                    return
                try:
                    attrs = sess.listdir_attr(cur)
                except OSError:
                    return
                for a in attrs:
                    fn = a.filename
                    full = posixpath.join(cur, fn)
                    is_dir = stat.S_ISDIR(a.st_mode)
                    is_lnk = stat.S_ISLNK(a.st_mode)
                    if is_dir:
                        if not is_lnk and fn not in DEFAULT_SKIP_DIRS:
                            walk(full, depth + 1)
                    else:
                        if glob and not fnmatch.fnmatch(fn, glob):
                            continue
                        if (a.st_size or 0) <= MAX_GREP_FILE_BYTES:
                            scan_file(full)
                    if len(hits) >= max_matches:
                        return

            walk(root, 0)
            if not hits:
                return f"[{name}:{root}] совпадений для «{pat}» не найдено."
            return "\n".join([f"[{name}:{root}] совпадений: {len(hits)}"] + hits)

        return self._run(host, _op)

    # ---------- изменяющие операции и exec ----------
    def write_file(self, path, content, host=None, append=False, create_dirs=True):
        if not str(path or "").strip():
            raise SshError("Укажи путь к файлу.")
        text = "" if content is None else str(content)
        data = text.encode("utf-8")

        def _op(name, _cfg, sess):
            rpath = self._rpath(name, sess, path)
            if create_dirs:
                parent = posixpath.dirname(rpath)
                if parent and parent != "/":
                    sess.mkdir_p(parent)
            sess.write_bytes(rpath, data, append=bool(append))
            action = "Дописано в" if append else "Записано в"
            return f"{action} [{name}:{rpath}] ({fmt_size(len(data))}, строк: {len(text.splitlines())})"

        return self._run(host, _op, mutating=True)

    def edit_file(self, path, old_text, new_text, host=None, replace_all=False):
        old_s = "" if old_text is None else str(old_text)
        new_s = "" if new_text is None else str(new_text)
        if not old_s:
            raise SshError("old_text не может быть пустым.")

        def _op(name, _cfg, sess):
            rpath = self._rpath(name, sess, path)
            data, _sz, trunc = sess.read_bytes(rpath, max_bytes=MAX_READ_BYTES)
            if trunc:
                raise SshError(f"Файл слишком большой для edit_file (> {fmt_size(MAX_READ_BYTES)}).")
            if is_binary(data):
                raise SshError(f"Файл «{rpath}» бинарный, редактирование текста невозможно.")
            src = data.decode("utf-8", errors="replace")
            count = src.count(old_s)
            if count == 0:
                raise SshError(f"Фрагмент old_text не найден в «{rpath}».")
            if count > 1 and not replace_all:
                raise SshError(
                    f"Фрагмент встречается {count} раз в «{rpath}». "
                    "Уточни контекст в old_text или передай replace_all=true."
                )
            updated = src.replace(old_s, new_s) if replace_all else src.replace(old_s, new_s, 1)
            sess.write_bytes(rpath, updated.encode("utf-8"), append=False)
            diff = list(difflib.unified_diff(
                src.splitlines(), updated.splitlines(),
                fromfile=f"a:{rpath}", tofile=f"b:{rpath}", lineterm="", n=2,
            ))
            diff_text = "\n".join(diff[:80])
            if len(diff) > 80:
                diff_text += f"\n... [ещё {len(diff) - 80} строк diff]"
            replaced = count if replace_all else 1
            return f"Обновлено [{name}:{rpath}] (замен: {replaced})\n{diff_text}"

        return self._run(host, _op, mutating=True)

    def mkdir(self, path, host=None):
        if not str(path or "").strip():
            raise SshError("Укажи путь каталога.")

        def _op(name, _cfg, sess):
            rpath = self._rpath(name, sess, path)
            sess.mkdir_p(rpath)
            return f"Создан каталог [{name}:{rpath}]"

        return self._run(host, _op, mutating=True)

    def move_path(self, src, dst, host=None):
        if not str(src or "").strip() or not str(dst or "").strip():
            raise SshError("Укажи исходный и целевой пути.")

        def _op(name, _cfg, sess):
            rsrc = self._rpath(name, sess, src)
            rdst = self._rpath(name, sess, dst)
            sess.rename(rsrc, rdst)
            return f"Перемещено [{name}]: {rsrc} -> {rdst}"

        return self._run(host, _op, mutating=True)

    def delete_path(self, path, host=None, recursive=False):
        if not str(path or "").strip():
            raise SshError("Укажи путь для удаления.")

        def _op(name, _cfg, sess):
            rpath = self._rpath(name, sess, path)
            norm = posixpath.normpath(rpath)
            if norm in FORBIDDEN_DELETE or norm == posixpath.normpath(sess.home):
                raise SshError(f"Удаление системного/домашнего каталога «{norm}» заблокировано.")
            try:
                lst = sess.stat(norm, follow_symlinks=False)
            except OSError as ex:
                raise SshError(f"Путь не найден: {norm} ({ex})") from ex
            if stat.S_ISDIR(lst.st_mode) and not stat.S_ISLNK(lst.st_mode):
                entries = sess.listdir_attr(norm)
                if entries and not recursive:
                    raise SshError(
                        f"Каталог «{norm}» не пуст ({len(entries)} элементов). "
                        "Для рекурсивного удаления передай recursive=true."
                    )
                removed = self._rm_tree(sess, norm)
                return f"Удалён каталог [{name}:{norm}] (элементов: {removed})"
            sess.remove_file(norm)
            return f"Удалено [{name}:{norm}]"

        return self._run(host, _op, mutating=True)

    def _rm_tree(self, sess, rpath):
        count = 0
        for a in sess.listdir_attr(rpath):
            full = posixpath.join(rpath, a.filename)
            if stat.S_ISDIR(a.st_mode) and not stat.S_ISLNK(a.st_mode):
                count += self._rm_tree(sess, full)
            else:
                sess.remove_file(full)
                count += 1
        sess.rmdir(rpath)
        return count + 1

    def download_file(self, remote_path, local_path="", host=None):
        if not str(remote_path or "").strip():
            raise SshError("Укажи путь к файлу на сервере.")

        def _op(name, _cfg, sess):
            rpath = self._rpath(name, sess, remote_path)
            st = sess.stat(rpath)
            if stat.S_ISDIR(st.st_mode):
                raise SshError(f"«{rpath}» — каталог. Скачивание поддерживает отдельные файлы.")
            base_name = posixpath.basename(rpath) or "downloaded_file"
            if not str(local_path or "").strip():
                dest = Path.home() / "DarkChat-workspace" / "ssh-downloads" / name / base_name
            else:
                dest = Path(os.path.expanduser(str(local_path).strip()))
                if dest.exists() and dest.is_dir():
                    dest = dest / base_name
            dest.parent.mkdir(parents=True, exist_ok=True)
            sess.download(rpath, dest)
            return f"Скачано [{name}:{rpath}] -> {dest} ({fmt_size(st.st_size)})"

        return self._run(host, _op)

    def upload_file(self, local_path, remote_path="", host=None):
        src = Path(os.path.expanduser(str(local_path or "").strip()))
        if not str(local_path or "").strip() or not src.exists():
            raise SshError(f"Локальный файл не найден: {src}")
        if not src.is_file():
            raise SshError(f"«{src}» не является обычным файлом.")

        def _op(name, _cfg, sess):
            rp = str(remote_path or "").strip()
            if not rp:
                rpath = self._rpath(name, sess, src.name)
            else:
                rpath = self._rpath(name, sess, rp)
                if rp.endswith("/"):
                    rpath = posixpath.join(rpath, src.name)
                else:
                    try:
                        st = sess.stat(rpath)
                        if stat.S_ISDIR(st.st_mode):
                            rpath = posixpath.join(rpath, src.name)
                    except OSError:
                        pass
            parent = posixpath.dirname(rpath)
            if parent and parent != "/":
                sess.mkdir_p(parent)
            sess.upload(src, rpath)
            return f"Загружено {src} -> [{name}:{rpath}] ({fmt_size(src.stat().st_size)})"

        return self._run(host, _op, mutating=True)

    def exec_cmd(self, command, host=None, cwd="", timeout=30):
        cmd = str(command or "").strip()
        if not cmd:
            raise SshError("Укажи команду для выполнения.")
        timeout = max(1, min(int(timeout or 30), 300))

        def _op(name, _cfg, sess):
            target_dir = self._rpath(name, sess, cwd) if cwd else (self._cwds.get(name) or sess.home)
            full_cmd = f"cd {shlex.quote(target_dir)} && {cmd}" if target_dir else cmd
            code, stdout, stderr, trunc = sess.exec_raw(full_cmd, timeout=timeout)
            parts = [f"[{name}:{target_dir}] exit={code}"]
            if stdout:
                parts.append(stdout.rstrip("\n"))
            if stderr:
                parts.append(f"[stderr]\n{stderr.rstrip(chr(10))}")
            if not stdout and not stderr:
                parts.append("(нет вывода)")
            if trunc:
                parts.append("...[вывод обрезан]")
            return "\n".join(parts)

        # Не повторяем exec_cmd при разрыве, чтобы не выполнить неидемпотентную команду дважды
        return self._run(host, _op, retry_on_drop=False, mutating=True)


class Builtin:
    """Встроенный MCP-провайдер SSH-инструментов для модели (работает без Node и mcp)."""

    def __init__(self, manager, cfg=None):
        self.mgr = manager
        self.cfg = cfg or {}
        host_prop = {
            "type": "string",
            "description": "Имя сохранённого SSH-сервера (если не указано — используется активный; см. list_hosts).",
        }
        self.tools = [
            {
                "name": "list_hosts",
                "readonly": True,
                "description": "Список настроенных SSH-серверов, активный сервер и текущие рабочие каталоги.",
                "schema": {"type": "object", "properties": {}},
            },
            {
                "name": "list_dir",
                "readonly": True,
                "description": "Показать список файлов и папок на удалённом SSH-сервере.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Путь на сервере (по умолчанию текущий каталог)."},
                        "host": host_prop,
                        "show_hidden": {"type": "boolean", "description": "Показывать скрытые файлы (начинающиеся с точки)."},
                        "limit": {"type": "integer", "description": "Максимум элементов (по умолчанию 200)."},
                    },
                },
            },
            {
                "name": "tree",
                "readonly": True,
                "description": "Показать дерево каталогов на удалённом SSH-сервере.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Корневой путь на сервере."},
                        "host": host_prop,
                        "max_depth": {"type": "integer", "description": "Глубина обхода (1-5, по умолчанию 2)."},
                        "max_entries": {"type": "integer", "description": "Максимум элементов (по умолчанию 100)."},
                        "show_hidden": {"type": "boolean"},
                    },
                },
            },
            {
                "name": "read_file",
                "readonly": True,
                "description": "Прочитать текстовый файл на удалённом SSH-сервере (с номерами строк, диапазоном или tail для логов).",
                "schema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Путь к файлу на сервере."},
                        "host": host_prop,
                        "start_line": {"type": "integer", "description": "Начальная строка (с 1)."},
                        "end_line": {"type": "integer", "description": "Конечная строка (включительно)."},
                        "tail_lines": {"type": "integer", "description": "Прочитать последние N строк (удобно для логов)."},
                        "encoding": {"type": "string", "description": "Кодировка (по умолчанию utf-8)."},
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "file_info",
                "readonly": True,
                "description": "Подробная информация о файле или папке на сервере (размер, права, дата, симлинк).",
                "schema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "host": host_prop,
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "find_files",
                "readonly": True,
                "description": "Поиск файлов/папок по маске имени (например '*.py', '*.log') на SSH-сервере.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string", "description": "Шаблон имени, например *.conf или *nginx*."},
                        "path": {"type": "string", "description": "Стартовый каталог."},
                        "host": host_prop,
                        "file_type": {"type": "string", "description": "'file' или 'dir' (необязательно)."},
                        "max_results": {"type": "integer"},
                    },
                    "required": ["pattern"],
                },
            },
            {
                "name": "grep",
                "readonly": True,
                "description": "Поиск текста или регулярного выражения внутри файлов на SSH-сервере.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string", "description": "Искомый текст или regex."},
                        "path": {"type": "string", "description": "Файл или каталог для поиска."},
                        "host": host_prop,
                        "glob": {"type": "string", "description": "Фильтр имён файлов, например '*.py'."},
                        "ignore_case": {"type": "boolean"},
                        "max_matches": {"type": "integer"},
                    },
                    "required": ["pattern"],
                },
            },
            {
                "name": "write_file",
                "readonly": False,
                "description": "Создать, перезаписать или дописать текстовый файл на SSH-сервере.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                        "host": host_prop,
                        "append": {"type": "boolean", "description": "Если true — дописать в конец файла."},
                        "create_dirs": {"type": "boolean", "description": "Создать родительские папки (по умолчанию true)."},
                    },
                    "required": ["path", "content"],
                },
            },
            {
                "name": "edit_file",
                "readonly": False,
                "description": "Точечно заменить фрагмент текста в файле на SSH-сервере и вернуть diff.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_text": {"type": "string", "description": "Точный существующий фрагмент для замены."},
                        "new_text": {"type": "string", "description": "Новый текст."},
                        "host": host_prop,
                        "replace_all": {"type": "boolean"},
                    },
                    "required": ["path", "old_text", "new_text"],
                },
            },
            {
                "name": "mkdir",
                "readonly": False,
                "description": "Создать каталог на SSH-сервере (включая родительские).",
                "schema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "host": host_prop,
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "move_path",
                "readonly": False,
                "description": "Переместить или переименовать файл/каталог на SSH-сервере.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "src": {"type": "string"},
                        "dst": {"type": "string"},
                        "host": host_prop,
                    },
                    "required": ["src", "dst"],
                },
            },
            {
                "name": "delete_path",
                "readonly": False,
                "description": "Удалить файл или каталог на SSH-сервере.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "host": host_prop,
                        "recursive": {"type": "boolean", "description": "Рекурсивно удалить непустой каталог."},
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "download_file",
                "readonly": False,
                "description": "Скачать файл с SSH-сервера на локальный компьютер.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "remote_path": {"type": "string"},
                        "local_path": {"type": "string", "description": "Куда сохранить (необязательно)."},
                        "host": host_prop,
                    },
                    "required": ["remote_path"],
                },
            },
            {
                "name": "upload_file",
                "readonly": False,
                "description": "Загрузить локальный файл на SSH-сервер.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "local_path": {"type": "string"},
                        "remote_path": {"type": "string"},
                        "host": host_prop,
                    },
                    "required": ["local_path", "remote_path"],
                },
            },
            {
                "name": "exec_cmd",
                "readonly": False,
                "description": "Выполнить shell-команду на SSH-сервере и вернуть код выхода, stdout и stderr.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "host": host_prop,
                        "cwd": {"type": "string", "description": "Рабочий каталог для команды."},
                        "timeout": {"type": "integer", "description": "Таймаут в секундах (по умолчанию 30)."},
                    },
                    "required": ["command"],
                },
            },
        ]

    def call(self, name, args):
        args = args or {}
        try:
            if name == "list_hosts":
                return self.mgr.list_hosts_text()
            if name == "list_dir":
                return self.mgr.list_dir(
                    path=args.get("path", ""),
                    host=args.get("host"),
                    show_hidden=bool(args.get("show_hidden", False)),
                    limit=args.get("limit", 200),
                )
            if name == "tree":
                return self.mgr.tree(
                    path=args.get("path", ""),
                    host=args.get("host"),
                    max_depth=args.get("max_depth", 2),
                    max_entries=args.get("max_entries", 100),
                    show_hidden=bool(args.get("show_hidden", False)),
                )
            if name == "read_file":
                return self.mgr.read_file(
                    path=args.get("path", ""),
                    host=args.get("host"),
                    start_line=args.get("start_line"),
                    end_line=args.get("end_line"),
                    tail_lines=args.get("tail_lines"),
                    encoding=args.get("encoding", "utf-8"),
                    max_chars=7400,
                )
            if name == "file_info":
                return self.mgr.file_info(path=args.get("path", ""), host=args.get("host"))
            if name == "find_files":
                return self.mgr.find_files(
                    pattern=args.get("pattern", "*"),
                    path=args.get("path", ""),
                    host=args.get("host"),
                    file_type=args.get("file_type", ""),
                    max_results=args.get("max_results", 100),
                )
            if name == "grep":
                return self.mgr.grep(
                    pattern=args.get("pattern", ""),
                    path=args.get("path", ""),
                    host=args.get("host"),
                    glob=args.get("glob", ""),
                    ignore_case=bool(args.get("ignore_case", False)),
                    max_matches=args.get("max_matches", 50),
                )
            if name == "write_file":
                return self.mgr.write_file(
                    path=args.get("path", ""),
                    content=args.get("content", ""),
                    host=args.get("host"),
                    append=bool(args.get("append", False)),
                    create_dirs=bool(args.get("create_dirs", True)),
                )
            if name == "edit_file":
                return self.mgr.edit_file(
                    path=args.get("path", ""),
                    old_text=args.get("old_text", ""),
                    new_text=args.get("new_text", ""),
                    host=args.get("host"),
                    replace_all=bool(args.get("replace_all", False)),
                )
            if name == "mkdir":
                return self.mgr.mkdir(path=args.get("path", ""), host=args.get("host"))
            if name == "move_path":
                return self.mgr.move_path(
                    src=args.get("src", ""),
                    dst=args.get("dst", ""),
                    host=args.get("host"),
                )
            if name == "delete_path":
                return self.mgr.delete_path(
                    path=args.get("path", ""),
                    host=args.get("host"),
                    recursive=bool(args.get("recursive", False)),
                )
            if name == "download_file":
                return self.mgr.download_file(
                    remote_path=args.get("remote_path", ""),
                    local_path=args.get("local_path", ""),
                    host=args.get("host"),
                )
            if name == "upload_file":
                return self.mgr.upload_file(
                    local_path=args.get("local_path", ""),
                    remote_path=args.get("remote_path", ""),
                    host=args.get("host"),
                )
            if name == "exec_cmd":
                return self.mgr.exec_cmd(
                    command=args.get("command", ""),
                    host=args.get("host"),
                    cwd=args.get("cwd", ""),
                    timeout=args.get("timeout", 30),
                )
            return f"Неизвестный SSH-инструмент: {name}"
        except Exception as ex:
            return f"Ошибка: {ex}"


def make(cfg, manager=None):
    if manager is None:
        import core
        app_cfg = core.load_cfg()
        manager = SshManager(
            app_cfg,
            save_cfg=core.save_cfg,
            known_hosts_path=core.DATA_DIR / "ssh_known_hosts",
        )
    return Builtin(manager, cfg)
