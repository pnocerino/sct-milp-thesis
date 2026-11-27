@echo off
rem Compositional supervisors from the Waters CLI: NAME.wmod -> OUT_DIR\NAME_comp.wmod (base module + supervisors)
rem usage: export_supervisors.cmd NAME.wmod OUT_DIR [extra merge_cli_supervisors.py options, e.g. --gui-comp FILE]
rem Heuristics MustL / MinSync, as in the GUI logs (NAME_comp_synthesis_log.txt).
rem SUPREMICA_HOME and JAVA are read from CAMPAIGN\config\campaign.cfg.
setlocal
set "HERE=%~dp0"
set "CFG=%HERE%..\..\config\campaign.cfg"
if not exist "%CFG%" (
  echo configuration file not found: %CFG%
  exit /b 1
)
for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%CFG%") do set "%%A=%%B"
if "%~2"=="" (
  echo usage: export_supervisors.cmd NAME.wmod OUT_DIR [--gui-comp FILE] [--no-check]
  exit /b 1
)
set "WMOD=%~f1"
set "OUT=%~f2"
set "NAME=%~n1"
if not exist "%OUT%" mkdir "%OUT%"
"%JAVA%" -Xmx2g -cp "%SUPREMICA_HOME%\Supremica.jar" net.sourceforge.waters.model.analysis.cli.CommandLineTool -comp -synth "%WMOD%" -presel MustL -sel MinSync -q -stats -o "%OUT%\%NAME%_cli_supervisors.wmod" > "%OUT%\%NAME%_comp_cli_synthesis_log.txt"
if errorlevel 1 exit /b %ERRORLEVEL%
python "%HERE%merge_cli_supervisors.py" --base "%WMOD%" --sup "%OUT%\%NAME%_cli_supervisors.wmod" --out "%OUT%\%NAME%_comp.wmod" %3 %4 %5
exit /b %ERRORLEVEL%
