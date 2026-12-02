' Launch run-browser-runtime.cmd with a hidden console window.
' Keep this file pure ASCII: WSH/cmd parse ANSI (GBK) on this machine.
Option Explicit

Dim fso, here, root, launcher, sh, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
root = fso.GetParentFolderName(here)
launcher = fso.BuildPath(fso.BuildPath(root, "scripts"), "run-browser-runtime.cmd")

Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = root
cmd = """" & sh.ExpandEnvironmentStrings("%COMSPEC%") & """ /c """ & launcher & """"
' 0 = hide the window; False = do not wait (sidecar is long-running).
sh.Run cmd, 0, False
