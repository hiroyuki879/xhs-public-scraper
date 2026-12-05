# 打包成单文件 exe：dist\xhs-public.exe
# 不内置浏览器，运行时调用电脑上的 Edge / Chrome
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
py -m pip install -r requirements.txt pyinstaller
py -m PyInstaller --onefile --console --clean --noconfirm --name xhs-public xhs_public.py
Write-Host "完成：$PSScriptRoot\dist\xhs-public.exe"
