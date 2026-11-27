' Atlas launch — starts the board if it is not answering, then opens it as its
' own Chrome window. Installed to the Startup folder by install.ps1.
' The board exits on its own 90 seconds after the page stops asking, so nothing
' stays resident once the window is closed.

Set shell = CreateObject("WScript.Shell")
Set http = CreateObject("MSXML2.XMLHTTP")

board = "http://127.0.0.1:8897/"
python = "C:\Python314\pythonw.exe"
server = "__DIR__\board.py"
chrome = "C:\Program Files\Google\Chrome\Application\chrome.exe"

Function Answering(url)
  Answering = False
  On Error Resume Next
  http.Open "GET", url, False
  http.Send
  Answering = (Err.Number = 0 And http.Status = 200)
  Err.Clear
  On Error GoTo 0
End Function

If Not Answering(board & "health") Then
  shell.Run """" & python & """ """ & server & """", 0, False
  For i = 1 To 20
    WScript.Sleep 250
    If Answering(board & "health") Then Exit For
  Next
End If

If WScript.Arguments.Named.Exists("server-only") Then WScript.Quit 0

shell.Run """" & chrome & """ --app=" & board & " --window-size=1400,900", 1, False