@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=%~dp0.venv\Scripts\python.exe"
set "INPUT=%~dp0DEF14A_2006_2025.xlsx"
set "CANDIDATES=%~dp0candidates_by_year"
set "OUTPUT=%~dp0output_by_year"

if not exist "%PYTHON%" (
    echo Project Python environment not found: %PYTHON%
    echo Create .venv and install dependencies as described in README.md.
    pause
    exit /b 1
)

if not defined OPENAI_BASE_URL if not defined OLLAMA_BASE_URL (
    set "OLLAMA_BASE_URL=http://localhost:11434/v1"
)
if not defined OPENAI_MODEL if not defined OLLAMA_MODEL (
    set "OLLAMA_MODEL=llama3:latest"
)

:menu
cls
echo ============================================
echo          SEC DEF 14A Policy Tool
echo ============================================
echo 1. Download filings and extract candidates (no LLM)
echo 2. Analyze existing candidates (Ollama / API)
echo 3. Full run: download and analyze (Ollama / API)
echo 4. Full run from scratch: clear previous results and rerun
echo 5. Exit
echo.
choice /c 12345 /n /m "Select an option, 1-5: "
if errorlevel 5 goto :done
if errorlevel 4 goto :full_run_fresh
if errorlevel 3 goto :full_run
if errorlevel 2 goto :analyze
if errorlevel 1 goto :crawl
goto :menu

:crawl
set "RUN_FAILED=0"
if not exist "%INPUT%" (
    echo Input workbook not found: %INPUT%
    set "RUN_FAILED=1"
    goto :after_run
)
call :prompt_years
call :prompt_sec_user_agent
if errorlevel 1 goto :menu
"%PYTHON%" "%~dp0step1_crawl.py" --input "%INPUT%" --output-dir "%CANDIDATES%" %YEAR_ARGS% --user-agent "%SEC_USER_AGENT%" --resume
if errorlevel 1 set "RUN_FAILED=1"
goto :after_run

:analyze
set "RUN_FAILED=0"
if not exist "%CANDIDATES%\def14a_policy_mentions_*.xlsx" (
    echo Candidate workbooks not found: %CANDIDATES%
    echo Run option 1 first to create them.
    set "RUN_FAILED=1"
    goto :after_run
)
call :prompt_years
echo.
echo Ensure Ollama is running or configure a remote API.
"%PYTHON%" "%~dp0step2_llm.py" --input-dir "%CANDIDATES%" --output-dir "%OUTPUT%" %YEAR_ARGS% --resume
if errorlevel 1 set "RUN_FAILED=1"
goto :after_run

:full_run
set "RUN_FAILED=0"
if not exist "%INPUT%" (
    echo Input workbook not found: %INPUT%
    set "RUN_FAILED=1"
    goto :after_run
)
call :prompt_years
call :prompt_sec_user_agent
if errorlevel 1 goto :menu
echo.
echo Ensure Ollama is running or configure a remote API.
"%PYTHON%" "%~dp0scan_def14a_policies.py" --input "%INPUT%" --output-dir "%OUTPUT%" %YEAR_ARGS% --user-agent "%SEC_USER_AGENT%" --llm --resume
if errorlevel 1 set "RUN_FAILED=1"
goto :after_run

:full_run_fresh
set "RUN_FAILED=0"
if not exist "%INPUT%" (
    echo Input workbook not found: %INPUT%
    set "RUN_FAILED=1"
    goto :after_run
)
echo.
echo This will delete existing candidate and final XLSX files and progress,
echo then run the full workbook from scratch.
choice /c YN /n /m "Continue from scratch? (Y/N): "
if errorlevel 2 goto :menu
call :prompt_sec_user_agent
if errorlevel 1 goto :menu
call :clear_full_run_results
echo.
echo Ensure Ollama is running or configure a remote API.
"%PYTHON%" "%~dp0scan_def14a_policies.py" --input "%INPUT%" --output-dir "%OUTPUT%" --user-agent "%SEC_USER_AGENT%" --llm
if errorlevel 1 set "RUN_FAILED=1"
goto :after_run

:clear_full_run_results
del /q "%CANDIDATES%\def14a_policy_mentions_*.xlsx" 2>nul
del /q "%CANDIDATES%\def14a_policy_mentions_*.main-progress.csv" 2>nul
del /q "%CANDIDATES%\def14a_policy_mentions_*.detail-progress.csv" 2>nul
if exist "%CANDIDATES%\.progress" del /q "%CANDIDATES%\.progress\*progress.csv" 2>nul
if exist "%CANDIDATES%\.progress" rmdir "%CANDIDATES%\.progress" 2>nul

del /q "%OUTPUT%\def14a_policy_mentions_*.xlsx" 2>nul
del /q "%OUTPUT%\def14a_policy_mentions_*.main-progress.csv" 2>nul
del /q "%OUTPUT%\def14a_policy_mentions_*.detail-progress.csv" 2>nul
if exist "%OUTPUT%\.progress" del /q "%OUTPUT%\.progress\*progress.csv" 2>nul
if exist "%OUTPUT%\.progress" rmdir "%OUTPUT%\.progress" 2>nul

del /q "%OUTPUT%\.step1_candidates\def14a_policy_mentions_*.xlsx" 2>nul
if exist "%OUTPUT%\.step1_candidates\.progress" del /q "%OUTPUT%\.step1_candidates\.progress\*progress.csv" 2>nul
if exist "%OUTPUT%\.step1_candidates\.progress" rmdir "%OUTPUT%\.step1_candidates\.progress" 2>nul
exit /b 0

:prompt_years
set "YEAR_ARGS="
set "START_YEAR="
set "END_YEAR="
echo.
set /p "START_YEAR=Start year (press Enter for all years): "
if not defined START_YEAR exit /b 0
set /p "END_YEAR=End year (press Enter to use start year): "
if not defined END_YEAR set "END_YEAR=%START_YEAR%"
set YEAR_ARGS=--start-year "%START_YEAR%" --end-year "%END_YEAR%"
exit /b 0

:prompt_sec_user_agent
if defined SEC_USER_AGENT exit /b 0
echo.
set /p "SEC_USER_AGENT=SEC User-Agent (name and contact email): "
if not defined SEC_USER_AGENT (
    echo A contact-bearing SEC User-Agent is required to download filings.
    exit /b 1
)
exit /b 0

:after_run
echo.
if "%RUN_FAILED%"=="1" (
    echo Run failed. Check the message above.
) else (
    echo Run completed.
)
echo Output folder: %OUTPUT%
pause
goto :menu

:done
endlocal
exit /b 0
