Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "C:\Users\rafih\OneDrive\Dokumen\!Rafi\VScode\vclass_bot"

Do
    exitCode = WshShell.Run("""C:\Users\rafih\OneDrive\Dokumen\!Rafi\VScode\vclass_bot\venv\Scripts\pythonw.exe"" bot_telegram.py", 0, True)
    If exitCode = 2 Then
        Exit Do
    End If
    WScript.Sleep 3000
Loop
