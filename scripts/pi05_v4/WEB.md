# Kitchen V4 网页预览

双击 `KitchenV4.html` 即可离线播放云端已完成的苹果搬运记录。请使用支持 WebGL 和 DecompressionStream 的新版桌面浏览器。文件内置 Three.js、场景网格与轨迹，不用安装 Unity 或启动云端。可拖动画面旋转视角、右键平移、滚轮缩放、慢放或拖动时间轴。轨迹按钮显示苹果路径。“打开记录”读取同场景、同一回合的 `world.jsonl`，文件只在浏览器本地解析。

## 查看正在运行的云端实验

Linux 下将网页包解压，在该目录打开两个终端。若在源码仓库根目录操作，命令中的 Python 文件名前加 `scripts/pi05_v4/`。

1. 终端一运行 `python3 web_view.py`，浏览器打开 http://127.0.0.1:8766/ ，选择“实时接收”。保持页面开启。
2. 确认已有算家云实例的模型和仿真环境就绪，在终端二运行 `python3 cloud.py 用户名@网关域名 实例ID`。该命令执行一次实验。若已有实验正在运行，直接接收即可，避免重复启动。首次部署另需完整的云端部署包。
3. 也可在终端二运行 `python3 cloud.py --replay 路径/world.jsonl`，无需云端即可测试实时接口。页面显示的是接收到的流，来源由终端二决定。
4. 实时接收不会下发机器人命令。SSH 抖动时画面停在最后一帧，重新收到有效数据后恢复。回放会按 500 Hz 物理时钟对位置和姿态插值。请勿用显示帧率估算控制时延。退出时用 Ctrl+C 关闭本地进程。云实例需要在控制台单独关机。

转发器只在本机监听，默认从 TCP 11032 读取完整状态，向浏览器发送 SSE。若端口冲突，网页用 `--port`，上游用 `--source` 与 cloud.py 的 `--port` 对齐。运行 cloud.py 的电脑与网页应在同一台机器。

## 从源码重新构建

在仓库根目录使用现有 MuJoCo 虚拟环境运行 `.venv/bin/python -m scripts.pi05_v4.build_web 路径/world.jsonl`。首次构建会通过 npm pack 获取并校验 Three.js 0.160.0。脚本复用场景导出器，无需 Unity Editor。输出为 `tmp/KitchenV4.html` 和 `tmp/KitchenV4-Web.zip`，含指定轨迹，分享前先确认数据可共享。完整云端部署流程见同目录 README.md。
