<p align="center">
  <img src="icon.png" width="128" alt="DarkChat">
</p>

<h1 align="center">DarkChat CLI</h1>

<p align="center">Тот же DarkChat, но в терминале.</p>

## Запуск одной командой

Нужен только Python 3.10+. Репозиторий скачивать не надо.

**Windows (PowerShell):**

```powershell
irm https://raw.githubusercontent.com/CarMezz/DarkChat-CLI/main/install.ps1 | iex
```

**Linux (Ubuntu / Debian) / macOS:**

```bash
curl -fsSL https://raw.githubusercontent.com/CarMezz/DarkChat-CLI/main/install.sh | bash
```

Команда сама создаст изолированное окружение (`.venv`, работает на Ubuntu 24.04+ без ошибки PEP 668), скачает проект, поставит зависимости и запустит чат.
На чистой Ubuntu предварительно может понадобиться: `sudo apt update && sudo apt install -y python3-venv curl`.

## Запуск из скачанной папки

- **Windows:** `.\start.bat` (или двойной клик).
- **Ubuntu / Linux / macOS:** `bash start.sh` (или `chmod +x start.sh && ./start.sh`). При обновлении `requirements.txt` зависимости доустановятся автоматически.

Либо установить вручную в venv: `python3 -m venv .venv && .venv/bin/pip install .`, затем `.venv/bin/darkchat`.

## Первые шаги в чате

`/key твой_ключ`, `/models`, `/model N`, пиши сообщение. `/help` - все команды.
`mcp` нужен только для внешних серверов (`files`, `browser` + Node.js); встроенные инструменты `apps` и `ssh` работают без Node и без `mcp`.

## Работа с файлами по SSH

Добавь сервер или импортируй из `~/.ssh/config`:

- `/ssh add prod user@1.2.3.4` (поддерживаются `-p порт`, `-i ключ`, `-d папка`, `--password`, `--ro`, а также пошаговый ввод `/ssh add prod`)
- `/ssh import` — импорт хостов из `~/.ssh/config`
- `/ssh test` — проверка подключения (проверяет отпечаток ключа хоста)
- `/ssh ls`, `/ssh tree`, `/ssh cd`, `/ssh cat файл 1-80`, `/ssh tail лог 50`, `/ssh info`, `/ssh find`, `/ssh grep`, `/ssh get`, `/ssh put`, `/ssh exec`
- `/ssh ask /etc/nginx/nginx.conf найди ошибки` — читает файл по SSH и отправляет его в чат модели (работает даже при `/tools off`)
- При `/tools on` модель сама получает встроенные SSH-инструменты (`ssh__list_dir`, `ssh__read_file`, `ssh__tree`, `ssh__find_files`, `ssh__grep`, `ssh__edit_file`, `ssh__write_file`, `ssh__exec_cmd` и др.). В режиме `/approve smart` чтение работает сразу, а изменения и выполнение команд запрашивают подтверждение.

Пароли SSH на Windows шифруются через DPAPI вместе с API-ключами (`vault.py`); на Ubuntu/Linux `config.json` и `ssh_known_hosts` сохраняются с правами `600` (только владелец). Основной транспорт — `paramiko`, при его отсутствии автоматически используется системный клиент `ssh` (для входа по ключу).

## Отличия от GUI

- Ctrl+C во время ответа останавливает его; Ctrl+D или `/exit` - выход.
- Нет тем, трея, Telegram-пульта и голосовых. Остальные команды те же.
- Конфиг, диалоги и учёт токенов хранятся в `%APPDATA%\DarkChat` (Windows) или `~/DarkChat` (Ubuntu / Linux / macOS) и общие с GUI.
- Разрешение на вызов инструмента спрашивается в терминале: `y` / `N`.
