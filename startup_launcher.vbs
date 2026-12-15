' phone-chief-service 静默启动器（启动文件夹用）
' 循环拉起：服务进程老化后 spawn 子进程成片死亡（实测数分钟内由正常退化为全灭），
' adbops 连续失败达阈值会 os._exit(42)，由本启动器 5 秒后拉起全新进程自愈。
' 交互式登录上下文启动，规避任务计划程序环境对 adb 数据流的挂死问题。
Set WshShell = CreateObject("WScript.Shell")
Do
    WshShell.Run """C:\Users\lzzyh\AppData\Local\Programs\Python\Python312\pythonw.exe"" ""D:\03_Test03_db\android_scrcpy\103\chief\service\server.py""", 0, True
    WScript.Sleep 5000
Loop
