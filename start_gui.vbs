Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
guiExePath = fso.BuildPath(scriptDir, ".venv\Scripts\hidemyemail-gui.exe")

If Not fso.FileExists(guiExePath) Then
    MsgBox "Missing .venv\Scripts\hidemyemail-gui.exe. Run uv sync first.", vbCritical, "Hide My Email Generator"
    WScript.Quit 1
End If

shell.CurrentDirectory = scriptDir
command = """" & guiExePath & """"
shell.Run command, 0, False
