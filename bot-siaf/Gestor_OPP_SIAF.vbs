' ======================================================================
'  GESTOR OPP - LANZADOR SILENCIOSO PARA WINDOWS (SIN CONSOLA CMD)
'  Verifica/instala el entorno la primera vez y abre gestor_opp_gui.py
'  con pythonw.exe sin mostrar ventana negra de consola.
' ======================================================================
Option Explicit

Dim fso, shell, baseDir, pywPath, chromiumFlag, setupBat, guiScript, cmd

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
pywPath = baseDir & "\.venv\Scripts\pythonw.exe"
chromiumFlag = baseDir & "\.venv\.chromium_ok"
setupBat = baseDir & "\iniciar_gestor_opp.bat"
guiScript = baseDir & "\gestor_opp_gui.py"

' Si es la primera vez en esta PC, ejecutar la instalacion unica visible
If (Not fso.FileExists(pywPath)) Or (Not fso.FileExists(chromiumFlag)) Then
    If fso.FileExists(setupBat) Then
        shell.Run "cmd /c """ & setupBat & """ --setup-only", 1, True
    End If
End If

If Not fso.FileExists(pywPath) Then
    MsgBox "No se encontro el entorno virtual .venv." & vbCrLf & _
           "Ejecute iniciar_gestor_opp.bat una vez para completar la instalacion inicial.", _
           vbExclamation, "Gestor OPP - Aplicativo Local SIAF"
    WScript.Quit 1
End If

shell.CurrentDirectory = baseDir
cmd = """" & pywPath & """ """ & guiScript & """"
' Estilo 0 = sin ventana de consola CMD
shell.Run cmd, 0, False
