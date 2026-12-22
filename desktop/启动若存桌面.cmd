@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "ELECTRON_RUN_AS_NODE="
set "NODE_OPTIONS="
if not exist "node_modules\electron\dist\electron.exe" goto setup
if not exist "index.html" goto setup
start "" ".\node_modules\electron\dist\electron.exe" desktop.cjs
popd
exit /b 0
:setup
echo Run npm ci and npm run build in this directory first.
pause
popd
exit /b 1
