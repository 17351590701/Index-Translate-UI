# Index-Translate-UI

## **字幕翻译**
为免费翻译服务 Index-Translate 调用 API，制作的一键网页调用版本，不用繁琐的命令行输入
支持功能
1. 主题切换
2. 文件上传（调用系统文件/文件夹选择框）
3. 翻译语言选择
4. 译文自动生成在原字幕文件所在目录
5. 翻译偏向（默认 ASMR / 成人向，另有标准 / 忠实直译 / 自然口语）
6. 翻译效率档位（保守 / 均衡 / 高速 / 极速），位于顶部栏，随点随调

## 使用方法

方式一：双击 `Index-Translate.exe`（独立桌面窗口，无命令行、无需浏览器、无需安装 Python）

方式二：双击 `start_gui.bat`（源码方式，会打开命令行与浏览器）

## 打包成 EXE

```bash
pip install pywebview pyinstaller
python build_exe.py
```

产物为根目录的 `Index-Translate.exe`（单文件，约 16 MB，图标取自 `app.ico`），依赖系统自带的 WebView2 运行库（Win10/11 一般已内置）。

命令行参数：`--browser` 强制用浏览器打开，`--port 9000` 指定起始端口。

EXE 模式下翻译缓存位于 `%LOCALAPPDATA%\Index-Translate\outputs\.cache\`，启动异常会记录到同目录的 `error.log`。