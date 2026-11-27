' Atlas ensure - starts the board only when an Atlas window is open and the
' board is not answering. Run every minute by the "Atlas ensure" task.
Set shell = CreateObject("WScript.Shell")
shell.Run """C:\Python314\pythonw.exe"" ""C:\Users\behro\Documents\atlas\board.py"" --ensure", 0, False
