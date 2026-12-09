# Замени CarMezz/DarkChat-CLI на свои (один раз, в этой строке):
$Repo = "CarMezz/DarkChat-CLI"
$Zip  = "https://github.com/$Repo/archive/refs/heads/main.zip"

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { $py = Get-Command py -ErrorAction SilentlyContinue }
if (-not $py) { Write-Host "Нужен Python 3.10+: https://www.python.org/downloads/" -ForegroundColor Red; return }

& $py.Source -m pip install -q --upgrade $Zip
if ($LASTEXITCODE -ne 0) { Write-Host "Ошибка установки" -ForegroundColor Red; return }
& $py.Source -c "import cli; cli.main()"
