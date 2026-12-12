' OpenBot launcher for Windows logon.
' Starts Ollama if it is not answering yet, then starts the bot with no window.
' Used by the shortcut in the Startup folder; safe to run by hand as well.

Option Explicit

Dim fso, sh, baseDir, ollamaExe, launcher, i

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = baseDir

' 1. Ollama usually autostarts with Windows; give it a moment before helping.
For i = 1 To 10
    If ApiUp() Then Exit For
    WScript.Sleep 1000
Next

If Not ApiUp() Then
    ollamaExe = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Ollama\ollama.exe"
    If fso.FileExists(ollamaExe) Then
        sh.Run """" & ollamaExe & """ serve", 0, False
        For i = 1 To 30
            If ApiUp() Then Exit For
            WScript.Sleep 1000
        Next
    End If
End If

' 2. Use the bundled OpenBot.exe when present; otherwise the virtualenv and
'    then the system Python launcher.
If fso.FileExists(baseDir & "\OpenBot.exe") Then
    sh.Run """" & baseDir & "\OpenBot.exe""", 0, False
Else
    launcher = baseDir & "\.venv\Scripts\pythonw.exe"
    If Not fso.FileExists(launcher) Then
        launcher = sh.ExpandEnvironmentStrings("%WINDIR%") & "\pyw.exe"
    End If
    If Not fso.FileExists(launcher) Then
        launcher = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python314\pythonw.exe"
    End If

    If fso.FileExists(launcher) Then
        sh.Run """" & launcher & """ """ & baseDir & "\bot.py""", 0, False
    Else
        sh.Run "python """ & baseDir & "\bot.py""", 0, False
    End If
End If

Function ApiUp()
    Dim req
    ApiUp = False
    On Error Resume Next
    Set req = CreateObject("MSXML2.ServerXMLHTTP.6.0")
    req.setTimeouts 1500, 1500, 1500, 1500
    req.open "GET", "http://127.0.0.1:11434/api/version", False
    req.send
    If Err.Number = 0 Then ApiUp = (req.status = 200)
    On Error GoTo 0
End Function
