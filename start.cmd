@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0"
if errorlevel 1 goto cannot_open
if not exist "server.py" goto missing_files
if not exist "engine.py" goto missing_files
if not exist "static\index.html" goto missing_files
if not exist "requirements.txt" goto missing_files

echo [1/3] Проверяем Python...
set "VENV=.venv"
call :probe_venv "%VENV%\Scripts\python.exe"
if not errorlevel 1 goto dependencies
if not exist "%VENV%" goto pick_python
set "VENV=.venv-local"
call :probe_venv "%VENV%\Scripts\python.exe"
if not errorlevel 1 goto dependencies
echo Исходное окружение не используется. Создаём отдельное, не удаляя старое.

:pick_python
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
set "PYLAUNCHER_ALLOW_INSTALL="
set "PYTHON_CMD="
py -3.12 -E -c "import struct; raise SystemExit(struct.calcsize('P') != 8)" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3.12"
if defined PYTHON_CMD goto create_env
py -3 -E -c "import sys,struct; raise SystemExit(not ((3,11) <= sys.version_info[:2] <= (3,14) and struct.calcsize('P') == 8))" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3"
if defined PYTHON_CMD goto create_env
python.exe -E -c "import sys,struct; raise SystemExit(not ((3,11) <= sys.version_info[:2] <= (3,14) and struct.calcsize('P') == 8))" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=python.exe"
if not defined PYTHON_CMD goto missing_python

:create_env
echo Создаём окружение приложения...
%PYTHON_CMD% -E -m venv "%VENV%"
if errorlevel 1 goto bad_environment
call :probe_venv "%VENV%\Scripts\python.exe"
if errorlevel 1 goto bad_environment

:dependencies
set "APP_PYTHON=%VENV%\Scripts\python.exe"
echo [2/3] Проверяем зависимости...
"%APP_PYTHON%" -E -s -B -X utf8 server.py --check-deps >nul 2>nul
if not errorlevel 1 goto launch
echo Подготавливаем библиотеки в этой папке. Для первого запуска может понадобиться Интернет.
call :install ""
if errorlevel 1 goto bad_packages
"%APP_PYTHON%" -E -s -B -X utf8 server.py --check-deps >nul 2>nul
if not errorlevel 1 goto launch
call :install "--force-reinstall"
if errorlevel 1 goto bad_packages
"%APP_PYTHON%" -E -s -B -X utf8 server.py --check-deps
if errorlevel 1 goto bad_packages

:launch
echo [3/3] Открываем лабораторию...
"%APP_PYTHON%" -E -s -B -X utf8 server.py %*
set "STATUS=%ERRORLEVEL%"
if "%STATUS%"=="0" goto done
echo Не удалось открыть лабораторию. Подсказка выше.
goto hold

:missing_files
echo Распакуйте весь архив, затем снова откройте start.cmd.
goto fail

:missing_python
echo Нужен 64-битный Python 3.11–3.14. Рекомендуется Python 3.12 с python.org.
goto fail

:bad_environment
echo Не удалось подготовить окружение. Проверьте права на запись в папку приложения.
goto fail

:bad_packages
echo Не удалось установить библиотеки. Проверьте Интернет и версию Python.
goto fail

:fail
set "STATUS=1"

:hold
pause

:done
popd
exit /b %STATUS%

:cannot_open
echo Не удалось открыть папку. Сначала распакуйте архив.
pause
exit /b 1

:probe_venv
if not exist "%~1" exit /b 1
"%~1" -E -s -B -c "import sys,struct; raise SystemExit(not ((3,11) <= sys.version_info[:2] <= (3,14) and struct.calcsize('P') == 8 and sys.prefix != sys.base_prefix))" >nul 2>nul
exit /b %ERRORLEVEL%

:install
setlocal
set "TOAST_LAB_DSN="
set "TOAST_DSN="
set "PGPASSWORD="
set "PGPASSFILE="
set "PGSSLPASSWORD="
"%APP_PYTHON%" -E -s -B -X utf8 -m pip --version >nul 2>nul
if not errorlevel 1 goto pip_install
"%APP_PYTHON%" -E -s -B -X utf8 -m ensurepip --upgrade
if errorlevel 1 goto pip_failure
:pip_install
"%APP_PYTHON%" -E -s -B -X utf8 -m pip --disable-pip-version-check --no-input install --only-binary=:all: --retries 1 --timeout 15 %~1 -r requirements.txt
endlocal & exit /b %ERRORLEVEL%
:pip_failure
endlocal & exit /b 1
