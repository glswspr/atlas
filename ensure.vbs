' Atlas ensure — starts the board only when an Atlas window is open and the
' board is not answering. Run every minute by the "Atlas ensure" task.
' Costs one short process; exits at once when nothing is needed.

Set shell = CreateObject("WScript.Shell")

python = "C:\Python314\pythonw.exe"
server = "C:\Users\behro\Documents\atlas\board.py"

shell.Run """" & python & """ """ & server & """ --ensure", 0, False