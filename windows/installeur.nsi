; Installateur de SDR Modulaire (NSIS). Pour l'utilisateur courant : pas de droits d'administrateur.
Unicode true
Var maj
Var attente
SetCompressor /SOLID lzma
!include MUI2.nsh
!include x64.nsh
!include FileFunc.nsh
!define CLE "Software\Microsoft\Windows\CurrentVersion\Uninstall\SDRModulaire"
Name "SDR Modulaire"
OutFile "${SORTIE}"
InstallDir "$LOCALAPPDATA\Programs\SDR Modulaire"
InstallDirRegKey HKCU "${CLE}" "InstallLocation"
RequestExecutionLevel user
!define MUI_ICON "${APP}\sdr-modulaire.ico"
!define MUI_UNICON "${APP}\sdr-modulaire.ico"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\SDR-Modulaire.exe"
!define MUI_FINISHPAGE_RUN_TEXT "Lancer SDR Modulaire"
!define MUI_FINISHPAGE_SHOWREADME "$INSTDIR\outils\zadig.exe"
!define MUI_FINISHPAGE_SHOWREADME_TEXT "Installer le pilote de la clé RTL-SDR (Zadig, une seule fois par PC)"
!define MUI_FINISHPAGE_SHOWREADME_NOTCHECKED
!define MUI_FINISHPAGE_TEXT "SDR Modulaire est installé.$\r$\n$\r$\nPremière clé RTL-SDR sur ce PC ? Branchez-la et cochez la case du pilote. Dans Zadig : Options, List All Devices ; choisissez « Bulk-In, Interface (Interface 0) » ou « RTL2838UHIDIR », puis WinUSB et Install Driver."
; « /MAJ » : lancé par SDR Modulaire. Une seule page (la progression), puis le programme redémarre.
!define MUI_PAGE_CUSTOMFUNCTION_PRE PasserSiMaj
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_CUSTOMFUNCTION_PRE PasserSiMaj
!insertmacro MUI_PAGE_LICENSE "${APP}\licences\LICENCES.txt"
!define MUI_PAGE_CUSTOMFUNCTION_PRE PasserSiMaj
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_PAGE_CUSTOMFUNCTION_PRE PasserSiMaj
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "French"
VIProductVersion "${VERSION}.0"
VIAddVersionKey /LANG=1036 "ProductName" "SDR Modulaire"
VIAddVersionKey /LANG=1036 "FileDescription" "Installateur de SDR Modulaire"
VIAddVersionKey /LANG=1036 "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=1036 "LegalCopyright" "F4HXN"

Function .onInit
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "SDR Modulaire demande Windows 10 ou 11 en 64 bits."
    Abort
  ${EndIf}
  StrCpy $maj 0
  ${GetParameters} $R0
  ClearErrors
  ${GetOptions} $R0 "/MAJ" $R1
  ${IfNot} ${Errors}
    StrCpy $maj 1
  ${EndIf}
FunctionEnd

Function PasserSiMaj
  ${If} $maj == 1
    Abort
  ${EndIf}
FunctionEnd

Function .onInstSuccess
  ${If} $maj == 1
    Exec '"$INSTDIR\SDR-Modulaire.exe"'
  ${EndIf}
FunctionEnd

; Seulement nos propres dossiers : jamais $INSTDIR en entier, l'utilisateur a pu y mettre autre chose.
!macro RETIRER
  RMDir /r "$INSTDIR\python"
  RMDir /r "$INSTDIR\app"
  RMDir /r "$INSTDIR\outils"
  RMDir /r "$INSTDIR\licences"
  Delete "$INSTDIR\SDR-Modulaire.exe"
  Delete "$INSTDIR\sdr-modulaire.ico"
!macroend

; Le programme en marche garde ses fichiers : demander de le fermer.
!macro FERMER
  StrCpy $attente 0
  essai:
    ClearErrors
    Rename "$INSTDIR\python\pythonw.exe" "$INSTDIR\python\pythonw.exe.anc"
    Rename "$INSTDIR\outils\rtlsdr.dll" "$INSTDIR\outils\rtlsdr.dll.anc"
    Delete "$INSTDIR\outils\rtlsdr.dll.anc"
    ${If} ${Errors}
      Rename "$INSTDIR\outils\rtlsdr.dll.anc" "$INSTDIR\outils\rtlsdr.dll"
      Rename "$INSTDIR\python\pythonw.exe.anc" "$INSTDIR\python\pythonw.exe"
      ; mise à jour : le programme est en train de se fermer, on lui laisse 20 s
      ${If} $maj == 1
      ${AndIf} $attente < 40
        IntOp $attente $attente + 1
        Sleep 500
        Goto essai
      ${EndIf}
      MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "Fermez SDR Modulaire avant de continuer." /SD IDCANCEL IDRETRY essai
      Abort
    ${EndIf}
!macroend

Section
  ${If} $maj == 1
    SetAutoClose true
  ${EndIf}
  ; mise à jour : le programme en marche garde ses fichiers
  ${If} ${FileExists} "$INSTDIR\SDR-Modulaire.exe"
    !insertmacro FERMER
    !insertmacro RETIRER
  ${EndIf}
  SetOutPath "$INSTDIR"
  File /r "${APP}\*.*"
  WriteUninstaller "$INSTDIR\Desinstaller.exe"
  SetDetailsPrint both
  DetailPrint "Préparation du premier démarrage…"
  ; pythonw.exe, comme SDR-Modulaire.exe : l'antivirus refait son analyse pour chaque programme qui lit les fichiers
  nsExec::Exec /TIMEOUT=150000 '"$INSTDIR\python\pythonw.exe" -I -X utf8 "$INSTDIR\app\lanceur.py" --preparer'
  Pop $R2       ; sans effet sur l'installation : au pire, le premier démarrage est lent
  CreateDirectory "$SMPROGRAMS\SDR Modulaire"
  CreateShortCut "$SMPROGRAMS\SDR Modulaire\SDR Modulaire.lnk" "$INSTDIR\SDR-Modulaire.exe"
  CreateShortCut "$SMPROGRAMS\SDR Modulaire\Pilote de la clé RTL-SDR (Zadig).lnk" "$INSTDIR\outils\zadig.exe"
  CreateShortCut "$SMPROGRAMS\SDR Modulaire\Désinstaller.lnk" "$INSTDIR\Desinstaller.exe"
  CreateShortCut "$DESKTOP\SDR Modulaire.lnk" "$INSTDIR\SDR-Modulaire.exe"
  WriteRegStr HKCU "${CLE}" "DisplayName" "SDR Modulaire"
  WriteRegStr HKCU "${CLE}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${CLE}" "Publisher" "F4HXN"
  WriteRegStr HKCU "${CLE}" "DisplayIcon" "$INSTDIR\SDR-Modulaire.exe"
  WriteRegStr HKCU "${CLE}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${CLE}" "UninstallString" '"$INSTDIR\Desinstaller.exe"'
  WriteRegDWORD HKCU "${CLE}" "EstimatedSize" ${TAILLE}
  WriteRegDWORD HKCU "${CLE}" "NoModify" 1
  WriteRegDWORD HKCU "${CLE}" "NoRepair" 1
SectionEnd

Section "Uninstall"
  !insertmacro FERMER
  !insertmacro RETIRER
  Delete "$INSTDIR\Desinstaller.exe"
  RMDir "$INSTDIR"
  Delete "$SMPROGRAMS\SDR Modulaire\*.lnk"
  RMDir "$SMPROGRAMS\SDR Modulaire"
  Delete "$DESKTOP\SDR Modulaire.lnk"
  DeleteRegKey HKCU "${CLE}"
SectionEnd
