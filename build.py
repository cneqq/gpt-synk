from PyInstaller.__main__ import run

if __name__=="__main__":
    run(["--onefile","--windowed","--name=CodexTransfer","--noconfirm","main.py"])
