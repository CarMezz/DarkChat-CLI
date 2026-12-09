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

**Linux / macOS:**

```bash
curl -fsSL https://raw.githubusercontent.com/CarMezz/DarkChat-CLI/main/install.sh | bash
```

Команда сама скачает проект, поставит зависимости и запустит чат.

## Запуск из скачанной папки

Windows: `.\start.bat` (или двойной клик). Linux / macOS: `./start.sh`.

Либо установить как команду: `pip install .`, затем `darkchat` из любой папки.

## Первые шаги в чате

`/key твой_ключ`, `/models`, `/model N`, пиши сообщение. `/help` - все команды.
`mcp` нужен только для `/tools on`; Node.js нужен для файлового и браузерного серверов.

## Отличия от GUI

- Ctrl+C во время ответа останавливает его; Ctrl+D или `/exit` - выход.
- Нет тем, трея, Telegram-пульта и голосовых. Остальные команды те же.
- Конфиг, диалоги и учёт токенов общие с GUI (`%APPDATA%\DarkChat`).
- Разрешение на вызов инструмента спрашивается в терминале: `y` / `N`.
