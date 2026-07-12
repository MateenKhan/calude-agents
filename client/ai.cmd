@echo off
REM Windows launcher for the client.
REM   ai               start the worker (claim + fix tasks; auto-finds when queue is dry)
REM   ai finder [N]    spin N FINDER agents ON DEMAND to fill the central queue with
REM                    freshly-discovered bugs (code-analysis; runs until Ctrl+C).
REM                    e.g.  ai finder 5   (default N = ~concurrency/3)
REM   ai selftest      verify this box is set up (git + claude + API reachable)
REM   ai improve       open your LOCAL orchestrator (Claude Code) in this repo to
REM                    improve/debug the client — e.g. "improve ai-client.mjs"
setlocal
if /I "%~1"=="improve" goto :improve
if /I "%~1"=="orchestrator" goto :improve
if /I "%~1"=="selftest" (
  set "WORKER_SELFTEST=1"
)
node "%~dp0ai-client.mjs" %*
goto :eof

:improve
pushd "%~dp0"
echo [ai] opening your local orchestrator (Claude Code) in %CD%
echo [ai] ask it e.g.:  "improve ai-client.mjs"  or  "why did the last task fail on this box?"
claude
popd
goto :eof
