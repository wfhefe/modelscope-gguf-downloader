# ModelScope GGUF Downloader

[![Python](https://img.shields.io/badge/Python-3.8%2B-blue)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20Linux-lightgrey)]()
[![License](https://img.shields.io/badge/License-CC%20BY--NC%204.0-lightgrey)](LICENSE)

一个专注 **GGUF 模型**的 ModelScope（魔搭）下载器，图形界面，支持 **Windows 10/11（32/64 位）与 Linux（x86_64 / arm64）**，双击即用、无需装 Python。

> 专为本地跑大模型准备：搜到模型 → 选量化版本 → 多线程下载到本地，直接丢给 llama.cpp / LM Studio / Ollama。

## 功能

- 🔍 **搜索 GGUF 模型** — 按下载量 / 点赞 / 更新时间排序，分页浏览
- 📦 **列出仓库内所有文件** — 显示每个 `.gguf` 的大小，量化等级一目了然
- ⚡ **多线程分片下载** — 单连接跑不满千兆？默认 8 线程并发
- ⏯️ **断点续传** — 暂停、退出、重试都不会重下，分块级续传
- 🛡️ **卡死自动恢复** — 连接卡住自动判定并重试，不会永远卡住
- 🗂️ **任务管理** — 暂停 / 继续 / 删除，右键菜单，支持多选批量操作
- 🌗 **深浅色主题** — 右上角一键切换，自动记住选择
- 🔑 **可选 Token** — 支持私有 / 受限（gated）模型

## 截图

**浅色**

![浅色主题](docs/screenshot.png)

**深色**

![深色主题](docs/screenshot-dark.png)

## 下载使用

从 [Releases](../../releases) 按平台下载，**都不需要安装 Python**：

| 平台 | 文件 | 大小 |
| --- | --- | --- |
| Windows 64 位 | `ModelScopeGGUF-windows-x64.exe` | 12 MB |
| Windows 32 位 | `ModelScopeGGUF-windows-x86.exe` | 10 MB |
| Linux x86_64（含 WSL） | `ModelScopeGGUF-linux-x86_64` | 25 MB |
| Linux arm64（树莓派、ARM 服务器） | `ModelScopeGGUF-linux-arm64` | 24 MB |

**Windows**：双击运行。首次启动会解压到临时目录，需 3～10 秒，属正常现象。

**Linux**：需要给执行权限。

```bash
chmod +x ModelScopeGGUF-linux-x86_64
./ModelScopeGGUF-linux-x86_64
```

> Linux 无桌面环境时无法运行（这是图形界面程序）。WSL2 需要装 WSLg 才能显示窗口。
> 如果提示缺 tkinter 或字体，装一下：`sudo apt install python3-tk fonts-noto-cjk`

**源码运行**

```bash
git clone https://github.com/wfhefe/modelscope-gguf-downloader.git
cd modelscope-gguf-downloader
pip install requests
python ms_gguf_gui.py
```

**自己打包**

```bash
pip install pyinstaller requests
python -m PyInstaller --noconfirm --clean ModelScopeGGUF.spec
```

> 用 spec 文件而不是命令行参数，避免不同 shell 对 `--add-data` 分隔符
> （Windows `;` / Linux `:`）处理不一致。PyInstaller **不能交叉编译**，
> Windows 上只能打 Windows 包，Linux 包必须在 Linux 上打。
> 本项目的 4 个平台包由 [GitHub Actions](.github/workflows/build.yml) 自动构建。

## 为什么需要多线程

ModelScope 的 CDN 对**单个连接**有速度限制。同一个 610 MB 文件实测（千兆宽带）：

| 线程数 | 平均速度 | 峰值 |
| --- | --- | --- |
| 1 | 11.2 MB/s | 19 MB/s |
| 4 | 30.8 MB/s | 65 MB/s |
| **8（默认）** | **37.3 MB/s** | **104 MB/s** |
| 16 | 30.2 MB/s | 126 MB/s |

**建议 8～12。** 16 以上收益递减，还更占内存。

修改：设置 → 下载线程数。

## 工作原理

```
搜索    GET  https://modelscope.cn/openapi/v1/models
文件列表 GET  https://modelscope.cn/api/v1/models/{owner}/{repo}/repo/files?Revision=master
下载直链 https://modelscope.cn/models/{owner}/{repo}/resolve/master/{path}
```

下载时把文件按 4 MB 切块，N 个线程各自发 `Range` 请求写入同一个 `.part` 文件的对应偏移：

- 已完成分块记录在 `.part.meta`，中断后跳过已完成块继续
- 全部完成后校验文件大小，再改名为正式文件
- 服务器不支持 `Range` 或文件很小时，自动退回单连接

## 项目结构

```
ms_gguf_gui.py        # 图形界面（tkinter），含深浅色主题
ms_gguf_client.py     # API 与下载引擎（无界面依赖，可单独调用）
ModelScopeGGUF.spec   # PyInstaller 打包配置（跨平台构建用）
.github/workflows/    # CI：四平台自动构建并发布
run.bat               # Windows 源码启动脚本
icon.ico / icon.png   # 程序图标
```

`ms_gguf_client.py` 可以脱离界面单独使用：

```python
from ms_gguf_client import ModelScopeClient

client = ModelScopeClient()                      # 可选传入 token
models, total = client.search_models("Qwen3", page=1, page_size=20)
files = client.list_gguf_files("Qwen/Qwen3-0.6B-GGUF")

client.download_file(
    repo_id="Qwen/Qwen3-0.6B-GGUF",
    path="Qwen3-0.6B-Q8_0.gguf",
    dest_dir="./models",
    connections=8,          # 并发线程数
    on_progress=lambda done, total, speed: print(f"{done}/{total} {speed/1e6:.1f} MB/s"),
)
```

## 常见问题

**搜索失败 / 网络错误**
检查网络；公司网络或代理可能拦截。

**401 / 403**
该模型需要授权。去 https://modelscope.cn/my/myaccesstoken 拿 Token，填进设置。

**下载卡住**
程序会在 45 秒无数据时判定卡死并自动重试 3 次。仍失败就右键 → 继续，会从断点接着下。

**单文件 exe 启动不了**
个别杀毒软件会拦截 PyInstaller 的临时解压。加个白名单即可。

**Linux 下报错 / 不显示窗口**
本程序是图形界面，需要桌面环境：
- 无桌面环境（纯服务器、SSH）无法运行
- WSL2 需要 WSLg（Win11 自带；Win10 需手动配置）才能显示窗口
- 缺 tkinter：`sudo apt install python3-tk fonts-noto-cjk`
- 中文显示为方块：安装中文字体 `sudo apt install fonts-noto-cjk`

## 免责声明

本项目仅为 ModelScope 公开接口的第三方客户端，与 ModelScope / 阿里巴巴无关。
模型文件的版权与使用许可由各模型作者决定，请自行遵守对应模型的 LICENSE。

## License

版权所有 © 2026 **wfhefe** — 保留所有权利

本项目采用 **[CC BY-NC 4.0](LICENSE)**（署名 — 非商业性使用 4.0 国际）许可协议。

| | |
| --- | --- |
| ✅ 允许 | 个人学习、研究使用；复制、修改、分发；非商业项目集成 |
| ❌ 禁止 | **任何商业使用**，包括出售软件、打包进付费产品、用于经营获利 |
| 📌 要求 | 保留作者署名 `wfhefe`，注明修改内容 |

**如需商业授权，请通过 GitHub 联系作者。**

> 注意：本许可证仅覆盖本项目源代码。通过本软件下载的模型文件，
> 版权与使用条款由各模型作者决定，请单独遵守对应模型的许可证。

