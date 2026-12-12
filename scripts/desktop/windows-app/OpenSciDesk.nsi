Unicode true
RequestExecutionLevel user
SetCompressor lzma
ManifestDPIAware true
ManifestSupportedOS all

!include MUI2.nsh
!include LogicLib.nsh
!include FileFunc.nsh
!include x64.nsh

!ifndef APP_DIR
  !error "APP_DIR is required"
!endif
!ifndef VERSION
  !error "VERSION is required"
!endif
!ifndef VERSION_NUMERIC
  !error "VERSION_NUMERIC is required"
!endif
!ifndef OUTPUT_FILE
  !error "OUTPUT_FILE is required"
!endif

!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\OpenSciDesk"

Name "OpenSciDesk ${VERSION}"
OutFile "${OUTPUT_FILE}"
InstallDir "$LOCALAPPDATA\Programs\OpenSciDesk"
InstallDirRegKey HKCU "${UNINSTALL_KEY}" "InstallLocation"
VIProductVersion "${VERSION_NUMERIC}"
VIAddVersionKey /LANG=2052 "ProductName" "OpenSciDesk"
VIAddVersionKey /LANG=2052 "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "FileDescription" "OpenSciDesk 安装程序"
VIAddVersionKey /LANG=2052 "LegalCopyright" "OpenSciDesk Contributors"
VIAddVersionKey /LANG=1033 "ProductName" "OpenSciDesk"
VIAddVersionKey /LANG=1033 "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=1033 "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=1033 "FileDescription" "OpenSciDesk Windows Installer"
VIAddVersionKey /LANG=1033 "LegalCopyright" "OpenSciDesk Contributors"

!cd "${APP_DIR}"

!define MUI_ICON "OpenSciDesk.ico"
!define MUI_UNICON "OpenSciDesk.ico"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\OpenSciDesk.exe"
!define MUI_FINISHPAGE_RUN_TEXT "$(OsdRunApp)"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "LICENSE.txt"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "SimpChinese"
!insertmacro MUI_LANGUAGE "English"

LangString OsdRequireX64 ${LANG_SIMPCHINESE} "OpenSciDesk 仅支持 64 位 (x86_64) Windows 10 / 11。"
LangString OsdRequireX64 ${LANG_ENGLISH} "OpenSciDesk requires 64-bit (x86_64) Windows 10 or Windows 11."
LangString OsdRunningPrompt ${LANG_SIMPCHINESE} "检测到 OpenSciDesk 正在运行，请先关闭窗口或托盘程序后再点击“重试”继续安装。"
LangString OsdRunningPrompt ${LANG_ENGLISH} "OpenSciDesk is currently running. Please close it from the window or system tray, then click Retry."
LangString OsdRunApp ${LANG_SIMPCHINESE} "立即打开 OpenSciDesk"
LangString OsdRunApp ${LANG_ENGLISH} "Launch OpenSciDesk"
LangString OsdUninstallShortcut ${LANG_SIMPCHINESE} "卸载 OpenSciDesk"
LangString OsdUninstallShortcut ${LANG_ENGLISH} "Uninstall OpenSciDesk"

Function .onInit
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "$(OsdRequireX64)" /SD IDOK
    Abort
  ${EndIf}
FunctionEnd

Function CheckAppNotLocked
  ${If} ${FileExists} "$INSTDIR\OpenSciDesk.exe"
    ${Do}
      ClearErrors
      FileOpen $0 "$INSTDIR\OpenSciDesk.exe" a
      ${IfNot} ${Errors}
        FileClose $0
        ${ExitDo}
      ${EndIf}
      IfSilent 0 +2
        Abort
      MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "$(OsdRunningPrompt)" IDRETRY +2
        Abort
    ${Loop}
  ${EndIf}
FunctionEnd

Section "OpenSciDesk" SecMain
  SectionIn RO
  Call CheckAppNotLocked

  SetOutPath "$INSTDIR"
  SetCompress auto
  File "OpenSciDesk.exe"
  File "OpenSciDesk.ico"
  File "VERSION"
  File "LICENSE.txt"

  !cd "wsl"
  SetOutPath "$INSTDIR\wsl"
  SetCompress auto
  File "bootstrap.sh"
  File "openscidesk-wsl-rootfs-x86_64.tar.gz.sha256"
  SetCompress off
  File "openscidesk-wsl-rootfs-x86_64.tar.gz"
  !cd ".."

  !cd "payload"
  SetOutPath "$INSTDIR\payload"
  Delete "$INSTDIR\payload\OpenSciDesk-*-linux-*.tar.gz"
  Delete "$INSTDIR\payload\OpenSciDesk-*-linux-*.tar.gz.sha256"
  SetCompress auto
  File "OpenSciDesk-${VERSION}-linux-x86_64.tar.gz.sha256"
  SetCompress off
  File "OpenSciDesk-${VERSION}-linux-x86_64.tar.gz"
  !cd ".."

  SetCompress auto
  SetOutPath "$INSTDIR"
  WriteUninstaller "$INSTDIR\Uninstall.exe"

  CreateDirectory "$SMPROGRAMS\OpenSciDesk"
  CreateShortCut "$SMPROGRAMS\OpenSciDesk\OpenSciDesk.lnk" "$INSTDIR\OpenSciDesk.exe" "" "$INSTDIR\OpenSciDesk.ico" 0
  CreateShortCut "$SMPROGRAMS\OpenSciDesk\$(OsdUninstallShortcut).lnk" "$INSTDIR\Uninstall.exe" "" "$INSTDIR\OpenSciDesk.ico" 0
  CreateShortCut "$DESKTOP\OpenSciDesk.lnk" "$INSTDIR\OpenSciDesk.exe" "" "$INSTDIR\OpenSciDesk.ico" 0

  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  IntFmt $0 "0x%08X" $0
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "OpenSciDesk"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "Publisher" "OpenSciDesk"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\OpenSciDesk.ico"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "EstimatedSize" "$0"
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1
SectionEnd

Section "Uninstall"
  Call un.CheckAppNotLocked

  Delete "$DESKTOP\OpenSciDesk.lnk"
  Delete "$SMPROGRAMS\OpenSciDesk\OpenSciDesk.lnk"
  Delete "$SMPROGRAMS\OpenSciDesk\$(OsdUninstallShortcut).lnk"
  RMDir "$SMPROGRAMS\OpenSciDesk"

  Delete "$INSTDIR\OpenSciDesk.exe"
  Delete "$INSTDIR\OpenSciDesk.ico"
  Delete "$INSTDIR\VERSION"
  Delete "$INSTDIR\LICENSE.txt"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir /r "$INSTDIR\wsl"
  RMDir /r "$INSTDIR\payload"
  RMDir "$INSTDIR"

  DeleteRegKey HKCU "${UNINSTALL_KEY}"
SectionEnd

Function un.CheckAppNotLocked
  ${If} ${FileExists} "$INSTDIR\OpenSciDesk.exe"
    ${Do}
      ClearErrors
      FileOpen $0 "$INSTDIR\OpenSciDesk.exe" a
      ${IfNot} ${Errors}
        FileClose $0
        ${ExitDo}
      ${EndIf}
      IfSilent 0 +2
        Abort
      MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "$(OsdRunningPrompt)" IDRETRY +2
        Abort
    ${Loop}
  ${EndIf}
FunctionEnd
