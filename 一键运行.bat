@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ================================================
echo   云图人群包自动化 - 一键运行
echo ================================================
echo.
echo [步骤 1] 检查 Python 依赖环境...
python -c "import playwright, openpyxl" >nul 2>&1
if %errorlevel% neq 0 (
    echo [提示] 检测到缺少必要依赖库，正在通过清华大学镜像自动安装...
    python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple --trusted-host pypi.tuna.tsinghua.edu.cn
    if %errorlevel% neq 0 (
        echo.
        echo [错误] 依赖库安装失败，请检查 Python / pip 环境或网络连接。
        pause
        exit /b 1
    )
)

echo.
echo [步骤 2] 自动启动/接管 Chrome（端口与参数读取 config.yaml）并跳转云图...
echo         若未登录，请在 Chrome 窗口中手动完成登录，脚本将自动检测并继续，无需按键。
echo.
python src\main.py --launch-chrome
if %errorlevel% neq 0 (
    echo.
    echo [错误] 执行过程中出现异常，请查看最新日志 latest_run.log。
    pause
    exit /b 1
)

echo.
echo [完成] 全部人群包处理结束，最新运行日志已保存至 latest_run.log。
pause
