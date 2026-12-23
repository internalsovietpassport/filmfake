@echo off
setlocal EnableExtensions EnableDelayedExpansion
title Filmfake
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
  echo Python was not found on PATH.
  pause
  exit /b 1
)
where ffmpeg >nul 2>&1
if errorlevel 1 (
  echo ffmpeg / ffprobe were not found on PATH.
  pause
  exit /b 1
)
python -c "import numpy, cv2" >nul 2>&1
if errorlevel 1 (
  echo Installing numpy and opencv-python...
  python -m pip install numpy opencv-python
  if errorlevel 1 (
    echo pip install failed.
    pause
    exit /b 1
  )
)

where nvidia-smi >nul 2>&1
if not errorlevel 1 (
  python -c "import cupy" >nul 2>&1
  if errorlevel 1 (
    echo.
    echo An NVIDIA GPU was found, but CuPy ^(GPU acceleration^) is not installed.
    choice /c YN /n /m "Install it now? Downloads about 1.5 GB. [Y/N] "
    if not errorlevel 2 (
      python -m pip install "cupy-cuda12x[ctk]"
    )
  )
)

if not exist "%~dp0looks" mkdir "%~dp0looks"
set "LAST=%~dp0looks\last.cfg"

rem ---------------------------------------------------------------- clips
set "N=0"
if "%~1"=="" goto :promptclips
set LIST=%*
goto :collectclips
:promptclips
set "IN="
set /p "IN=Drag one or more videos onto this window, or type a path: "
if not defined IN exit /b 1
set LIST=!IN!
:collectclips
for %%F in (!LIST!) do (
  if exist "%%~fF" (
    set /a N+=1
    set "F!N!=%%~fF"
  ) else (
    echo File not found: %%F
  )
)
if !N! LSS 1 (
  echo No videos to process.
  pause
  exit /b 1
)

rem ---------------------------------------------------------------- saved settings
set "FRESH=1"
set "ARGS="
set "SUM="
set "PCOUNT=0"
for %%Q in ("%~dp0looks\*.cfg") do (
  if /i not "%%~nxQ"=="last.cfg" (
    set /a PCOUNT+=1
    set "PF!PCOUNT!=%%~fQ"
    set "PN!PCOUNT!=%%~nQ"
  )
)
set "HASLAST=0"
if exist "%LAST%" set "HASLAST=1"
if "!HASLAST!"=="0" if "!PCOUNT!"=="0" goto :fresh

echo.
echo  SETTINGS FOR THIS BATCH ^(!N! clip^(s^)^)
if "!HASLAST!"=="1" (
  (set /p SUMLAST=) < "%LAST%"
  echo   [L] Same as last time: !SUMLAST!
)
if !PCOUNT! GTR 0 (
  for /l %%i in (1,1,!PCOUNT!) do (
    set "PFILE=!PF%%i!"
    (set /p PSUM=) < "!PFILE!"
    echo   [%%i] !PN%%i!: !PSUM!
  )
)
echo   [Enter] Choose settings now
set "SEL="
set /p "SEL=Your choice: "
set "LOADFILE="
if defined SEL if /i "!SEL!"=="L" if "!HASLAST!"=="1" set "LOADFILE=%LAST%"
if defined SEL if !PCOUNT! GTR 0 (
  for /l %%i in (1,1,!PCOUNT!) do (
    if "!SEL!"=="%%i" set "LOADFILE=!PF%%i!"
  )
)
if defined LOADFILE goto :loadsettings
goto :fresh

:loadsettings
(
  set /p SUM=
  set /p ARGS=
) < "!LOADFILE!"
set "FRESH=0"
echo.
echo Using: !SUM!
goto :asktest

rem ---------------------------------------------------------------- choose settings
:fresh
echo.
echo  INPUT FOOTAGE
echo   [1] Rec709 video
echo   [2] ARRI LogC (LogC3, EI 800)
choice /c 12 /n /m "Choose input: "
set "FOOTARG=--footage rec709"
set "OUTARG="
set "LOOKARG="
set "L_IN=Rec709"
if errorlevel 2 (
  set "FOOTARG=--footage logc"
  echo.
  echo  OUTPUT ENCODING
  echo   [1] Rec709 display   ^(ARRI's official LogC to Rec709 LUT; finished look, right for MP4^)
  echo   [2] Keep LogC        ^(ARRI LogC3, film look applied, still log - for grading in Resolve^)
  choice /c 12 /n /m "Choose output: "
  if errorlevel 2 (
    set "OUTARG=--out-curve logc"
    set "L_IN=LogC kept as LogC"
  ) else (
    set "OUTARG=--out-curve rec709"
    set "L_IN=LogC to Rec709"
    echo.
    echo  COLOUR TRANSFORM
    echo   [1] ARRI Rec709          ^(ARRI's official LUT: clean and neutral^)
    echo   [2] Load a LUT file ^(.cube, LogC3 in and display out; it replaces the ARRI LUT^)
    choice /c 12 /n /m "Choose colour transform: "
    if errorlevel 2 (
      set "LUTFILE="
      set /p "LUTFILE=Drag your .cube file here and press Enter: "
      if defined LUTFILE set "LUTFILE=!LUTFILE:"=!"
      if defined LUTFILE if exist "!LUTFILE!" (
        set LOOKARG=--lut "!LUTFILE!"
        set "L_IN=LogC to custom LUT"
      ) else (
        echo   LUT file not found, using the ARRI LUT instead.
      )
    )
  )
)

echo.
echo  FILM FORMAT
echo   [1] Super 35 (4-perf)  - finest grain, gentle halation
echo   [2] Super 35 (3-perf)  - a little coarser, more bite
echo   [3] Super 16           - coarse, soft, strong halation
choice /c 123 /n /m "Choose format: "
set "PRESET=s35"
set "L_PRESET=Super 35 4-perf"
if errorlevel 2 (
  set "PRESET=3perf"
  set "L_PRESET=Super 35 3-perf"
)
if errorlevel 3 (
  set "PRESET=s16"
  set "L_PRESET=Super 16"
)

echo.
echo  OUTPUT SIZE (Lanczos upscale/downscale happens BEFORE the grain)
echo   [1] Original   [2] 1080p   [3] 1440p   [4] 2160p (4K)   [5] Custom height
choice /c 12345 /n /m "Choose size: "
set "SIZEARG="
set "L_SIZE=original size"
if errorlevel 2 (
  set "SIZEARG=--height 1080"
  set "L_SIZE=1080p"
)
if errorlevel 3 (
  set "SIZEARG=--height 1440"
  set "L_SIZE=1440p"
)
if errorlevel 4 (
  set "SIZEARG=--height 2160"
  set "L_SIZE=2160p"
)
if errorlevel 5 (
  set /p "CH=Height in pixels (width follows the aspect ratio): "
  set "SIZEARG=--height !CH!"
  set "L_SIZE=!CH!p"
)

echo.
echo  RENDER
echo   [1] MP4 high quality  (YouTube; about 16 Mbps at 1080p, scales with size)
echo   [2] ProRes 422 HQ     (.mov, high quality, about 2/3 the size of 4444)
echo   [3] ProRes 422        (.mov, about 45%% the size of 4444)
echo   [4] ProRes 4444       (.mov, largest ProRes)
echo   [5] Lossless AVI      (FFV1, 16-bit RGB, huge files)
choice /c 12345 /n /m "Choose render: "
set "FMT=mp4"
set "L_FMT=MP4 high quality"
if errorlevel 2 (
  set "FMT=prores422hq"
  set "L_FMT=ProRes 422 HQ"
)
if errorlevel 3 (
  set "FMT=prores422"
  set "L_FMT=ProRes 422"
)
if errorlevel 4 (
  set "FMT=prores"
  set "L_FMT=ProRes 4444"
)
if errorlevel 5 (
  set "FMT=lossless"
  set "L_FMT=Lossless AVI"
)

echo.
echo  QUALITY
echo   [1] Final  (best grain)
echo   [2] Draft  (about 2.5x faster, slightly weaker grain - good for tuning)
choice /c 12 /n /m "Choose quality: "
set "DRAFT="
set "L_Q=Final quality"
if errorlevel 2 (
  set "DRAFT=--draft"
  set "L_Q=Draft quality"
)

echo.
echo  GATE WEAVE (organic drift of the whole frame)
echo   [1] Off   [2] Subtle   [3] Medium   [4] Strong
choice /c 1234 /n /m "Choose weave: "
set "WEAVEARG=--weave 0"
set "L_WEAVE=off"
if errorlevel 2 (
  set "WEAVEARG=--weave 1"
  set "L_WEAVE=subtle"
)
if errorlevel 3 (
  set "WEAVEARG=--weave 2"
  set "L_WEAVE=medium"
)
if errorlevel 4 (
  set "WEAVEARG=--weave 3.5"
  set "L_WEAVE=strong"
)

echo.
echo  DUST AND HAIR (generates specks and hairs at random)
echo   [1] Off   [2] Light   [3] Medium   [4] Heavy
choice /c 1234 /n /m "Choose dust: "
set "DUSTARG="
set "L_DUST=off"
if errorlevel 2 (
  set "DUSTARG=--dust light"
  set "L_DUST=light"
)
if errorlevel 3 (
  set "DUSTARG=--dust medium"
  set "L_DUST=medium"
)
if errorlevel 4 (
  set "DUSTARG=--dust heavy"
  set "L_DUST=heavy"
)

echo.
echo  GPU ACCELERATION (NVIDIA / CUDA)
echo   [1] On  - uses the graphics card if CuPy is installed, otherwise falls back to CPU
echo   [2] Off - CPU only
choice /c 12 /n /m "Choose compute: "
set "GPUARG="
set "GENARG="
set "L_GPU=GPU"
if errorlevel 2 (
  set "GPUARG=--no-gpu"
  set "L_GPU=CPU only"
)
if not defined GPUARG (
  echo.
  echo  GRAIN GENERATION (where the random grain pattern is made^)
  echo   [1] GPU - faster and uses the card more; the grain pattern is slightly different
  echo   [2] CPU - same grain as a CPU-only render
  choice /c 12 /n /m "Choose grain generation: "
  if errorlevel 2 (
    set "GENARG=--grain-gen cpu"
    set "L_GPU=GPU, grain from CPU"
  ) else (
    set "GENARG=--grain-gen gpu"
    set "L_GPU=GPU, grain from GPU"
  )
)

echo.
echo  Optional tweaks (multipliers, 1.0 = preset), e.g.
echo    --grain 1.3 --grain-size 1.2 --halation 1.5 --blur 1.5 --contrast 0.8 --grain-fps 24 --seed 7
echo    --post-blur 1.5 --sharpen 0.5 --mono-mix 1 (neutral grain) --grain-model classic
echo    --bitrate 20000 (MP4 target in kbps)   --crf 18 (MP4 constant quality instead)
echo    --dust-amount 2 (more dust)   --dust-seed 5 (different pattern)
echo    --exposure -0.5 (LogC input: exposure offset in stops)
echo    --halation-thr 0.7 (lower = more highlights glow)   --hal-ref 0.4 (set the clip white by hand)
echo    --hal-auto (Rec709: judge halation against the clip's own brightest level, for flat footage)
echo    --no-gpu (force CPU)   --grain-gen gpu (grain noise made on the card)
echo    --workers 4 (parallel frames; default is automatic from your CPU cores and free RAM)
echo    add --still to save a single 16-bit PNG frame for quick tuning
set "EXTRA="
set /p "EXTRA=Extra options (Enter to skip): "

set "ARGS=!FOOTARG! !OUTARG! !LOOKARG! --preset !PRESET! --format !FMT! !SIZEARG! !WEAVEARG! !DUSTARG! !DRAFT! !GPUARG! !GENARG! !EXTRA!"
set "SUM=!L_IN! - !L_PRESET! - !L_FMT! - !L_SIZE! - !L_Q! - weave !L_WEAVE! - dust !L_DUST! - !L_GPU!"
if defined EXTRA set "SUM=!SUM! - extras: !EXTRA!"

rem ---------------------------------------------------------------- render
:asktest
set "FAILED=0"
for /l %%i in (1,1,!N!) do (
  set "CUR=!F%%i!"
  echo.
  echo ===== Clip %%i of !N!: !CUR! =====
  python "%~dp0filmfake.py" "!CUR!" !ARGS!
  if errorlevel 1 set /a FAILED+=1
)

if "!FAILED!"=="0" (
  > "%LAST%" echo !SUM!
  >> "%LAST%" echo !ARGS!
)

if "!FRESH!"=="1" if "!FAILED!"=="0" (
  echo.
  set "PNAME="
  set /p "PNAME=Save this look as a preset? Type a name, or press Enter to skip: "
  if defined PNAME (
    set "PNAME=!PNAME:"=!"
    > "%~dp0looks\!PNAME!.cfg" echo !SUM!
    >> "%~dp0looks\!PNAME!.cfg" echo !ARGS!
    echo Saved. Next time, pick it from the settings list.
  )
)

echo.
if not "!FAILED!"=="0" echo !FAILED! clip(s) reported an error - see the messages above.
pause
