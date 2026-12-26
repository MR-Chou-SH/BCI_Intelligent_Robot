# Kitchen π0.5 V4 云端仿真和 Unity 预览

浏览器用户可跳过下文的 Unity 步骤。拿到单独的网页包后直接打开 `KitchenV4.html`，或按[网页预览说明](WEB.md)接收实时状态。两种查看器共享同一套仿真和 TCP 数据。

| 入口 | 用途 |
| --- | --- |
| `cloud.py` | 在同一实例运行模型和 MuJoCo，接收状态或离线回放 |
| `web_view.py`、`build_web.py` | 从完整源码生成网页，或在网页包中启动本地转发 |
| `unity_assets.py`、`pack_cloud.py` | 从源码构建 Unity 资源和团队部署包 |
| `connect.py`、`pack.sh` | 单独部署推理服务，供本地 MuJoCo 调试 |

新克隆的工作区没有实验记录。可先按下文运行一次 `cloud.py` 生成 `world.jsonl`，再构建网页。命令中的账号和实例 ID 使用个人控制台给出的值。

## 推荐流程 · 算家云同时运行 MuJoCo 和模型

云端执行物理、任务判定和 25 Hz 控制，离屏相机只给模型提供观测。SSH 只下发物体位姿、机器人状态和运行结果。本机 Python 通过 `127.0.0.1:11032` 向 Unity 发送完整的逐行 JSON。Unity 只更新画面，不运行物理、碰撞或策略。默认执行 L1 苹果任务、初态种子 100000、21999、RTC、15 步、实时模式，成功或触发保护会提前结束。仅用于仿真。

1. 每位使用者准备自己的算家云实例，按下方配置选择带 NVIDIA EGL 的 Linux 容器。本地需要 Linux、Python 3.10+ 和 OpenSSH。通过 SSH 提示输入密码。确认只有一个推理客户端在用这个实例，其他实验会覆盖 RTC 状态。请勿同时启动旧的本地厨房平台服务或调用旧的推理转发。
2. 本项目的 Unity 工程为 `m7_unity6000`，版本 6000.0.66f2。若已有生成的 `Assets/Resources/KitchenCloudV4/scene.json`，直接打开工程。新电脑可把分发包内的 `KitchenCloudV4-Unity.zip` 解压到空白 Unity 6 3D 项目根目录，让文件落在 `Assets/` 下。支持 Built-in 或 URP。已有同名脚本的工程避免重复导入。
3. 在 Unity 选择 **BCI → Kitchen → Open Cloud Viewer**，按提示保存当前场景，进入新建的临时预览场景，点 **Play**。等待数据时会显示默认布局，尚未连接时 Console 可能提示重连。这个预览入口不启动 XR。用 Game 窗口观察，也可以在 Scene 窗口自由移动视角。
4. 在解压的团队包目录运行以下命令。若使用项目源码，在仓库根目录把下文 `cloud.py` 写成 `scripts/pi05_v4/cloud.py`。用户名、网关和实例 ID 取自算家云控制台。首次连接核实主机身份。

```bash
# 新实例，一条命令部署模型、仿真并执行一次
python3 cloud.py 用户名@网关域名 实例ID --deploy

# 已经部署且模型服务运行中，之后每次实验只需这一条
python3 cloud.py 用户名@网关域名 实例ID

# 更换仿真代码或仅模型已就绪时，更新仿真再运行
python3 cloud.py 用户名@网关域名 实例ID --update-sim
```

5. 等待 `Receiving scene`。每次运行在本地 `tmp/cloud-日期-时间/` 写入 `world.jsonl` 和 `report.json`。查看 `clean_success`、`queue_underrun_frames` 和 `local_stream`。收帧间隔不等于端到端延迟。服务结束后 Unity 停在最后一帧，接收器会重连。以下命令按仿真时间循环回放已有记录，按 Ctrl+C 停止。回放不需要 GPU、SSH 或本机 MuJoCo。

```bash
python3 cloud.py --replay tmp/实际运行目录/world.jsonl
```

- 服务器目录为 `/root/sj-tmp/kitchen-pi05-v4`。模型用 `venv`，仿真用 `sim-venv`，实验报告在 `runs/`。EGL 配置仅在仿真进程生效。首传含机械臂网格，按分片校验，可重跑相同命令复用已上传的分片。启动只执行一个回合，网关掉线后重新运行会开始新回合。停止脚本不会关闭 GPU 实例，务必在控制台确认计费。
- 本地端口占用时传 `--port 11033` 并同步修改 Unity 的 World Port。若场景哈希不匹配，确认资源与云端代码、MuJoCo 版本及布局相同，重新生成和部署。不要关闭场景校验。简化预览使用纯色材质，未重现纹理、流水或设备灯光变化。位姿按云端状态更新，不承诺显示器刷新率或刺激时序。
- 维护者在完整 Git 工作区用匹配的项目虚拟环境生成资源和团队包。仅生成 Unity 资源可执行 `.venv/bin/python -m scripts.pi05_v4.unity_assets`。运行 `.venv/bin/python -m scripts.pi05_v4.pack_cloud` 则生成 `tmp/KitchenCloudV4-kit.zip`，含部署脚本、仿真代码、机器人资产和 Unity 包，无需共享密码、数据集或权重。包内源码和机器人资产请仅分发给有权使用的成员。

## 可选流程 · 只部署模型，MuJoCo 在本机运行

下文的 `connect.py` 用于本地物理仿真调试。此模式需要传输相机观测，已测网关延迟较大。若仅需云端仿真与 Unity 预览，完成上面的流程即可。

## 在算家云青春版部署

1. 选择 RTX 3090 或 4090 单卡，Linux 基础镜像，建议 Python 3.12 和至少 35 GB 空闲数据盘。实测镜像有 Bash、Python 3.12、pip、curl、tar、flock、NVIDIA 驱动和 `/root/sj-tmp`。确认实例开机并记下 SSH 网关、端口和实例 ID。ID 是菜单里项目名前的编号字符串，和左侧的选择序号不同。
2. Linux 本机需要 Python 3.10+ 和 OpenSSH。解压分发包后在该目录运行下面一条命令。如果使用项目源码，在仓库根目录把 `connect.py` 替换成 `scripts/pi05_v4/connect.py`。用控制台给出的真实值替换占位内容。首次连接核对主机身份，密码仅在 SSH 提示时输入。

```bash
python3 connect.py 用户名@网关域名 实例ID -p 2020 --deploy
```

3. 保持终端开启。脚本只选择 ID 完全匹配的实例，校验上传的安装包，在数据盘创建独立环境、验证权重并预热。首次下载约 12.44 GB 权重，另有依赖。用第二个云端终端查看进度。首次推理及首次带前缀的 RTC 推理会分别触发编译。

```bash
cd /root/sj-tmp/kitchen-pi05-v4
tail -f deploy.log
```

4. 首次服务自检通过会输出 `READY`。本机出现 `Connected` 后可从另一个终端调用 `http://127.0.0.1:8001/infer`。重复部署遇到已在运行的相同检查点时会直接复用，必要时单独执行下方的 probe。断线重连用同一命令去掉 `--deploy`。本地端口已占用时加 `--port 18008`，仿真命令也加同一参数。

连接工具适配算家云中文菜单、容器 root Bash 提示符和 Linux 终端，通过 SSH 会话仅传递厨房推理请求，图像无损压缩。标准直连 SSH 主机可直接在云端执行下一节的部署命令，并用 `ssh -N -L 127.0.0.1:8001:127.0.0.1:8001 用户名@主机` 转发。服务没有公网鉴权，保持监听回环地址。

## 云端手动部署与管理

单文件方式适用于其他人只有容器终端权限的情况。上传 `pi05-v4.sh` 到数据盘，运行 `bash pi05-v4.sh`。如果有完整源码，也可直接运行 `bash scripts/pi05_v4/deploy.sh`。默认工作目录是 `/root/sj-tmp/kitchen-pi05-v4`，可通过 `PI05_HOME` 修改。以下命令按需单独执行。

```bash
cd /root/sj-tmp/kitchen-pi05-v4
bash pi05-v4.sh status
bash pi05-v4.sh probe 21999
bash pi05-v4.sh stop
bash pi05-v4.sh start 21999
```

- `probe` 会重置模型会话。只在无实验运行时调用。它校验 GPU、配置、检查点、训练式 RTC 和三次 50×16 有限动作输出。服务启动异常查看 `service.log`。停止后等待旧进程退出再启动。若需要对比 15000，确认另有约 13 GB 空间，停服后执行 `bash pi05-v4.sh deploy 15000`，该权重本次没有实测。
- Ctrl+C 只关闭本地连接。**停止推理进程不等于停止计费。** 实验结束后在算家云控制台关机并确认计费状态，长期停机前将重要材料另行备份。
- 仅安装到数据盘独立环境。默认使用阿里云 PyPI 和 hf-mirror.com 下载公开内容，用上游锁文件和 Hugging Face 官方清单验证。切换官方源可在容器执行 `PI05_INDEX=https://pypi.org/simple PI05_ENDPOINT=https://huggingface.co bash pi05-v4.sh deploy`。不要向镜像站传递账号令牌。
- 大文件以 32 MiB 分段下载，网络中断后重新运行。若提示校验失败，先移走错误信息指定的临时分片再重试。GitHub 或 Google Storage 不通时，在能访问的电脑上从源码仓库执行 `python3 scripts/pi05_v4/fetch.py sources`，将生成的 `incoming/` 三个文件上传到工作目录的同名子目录，再部署。
- 从仓库生成可分发脚本用 `bash scripts/pi05_v4/pack.sh > pi05-v4.sh`。仅内嵌所需的服务端模块、相机配置和下载清单。无需上传 EEG、原始轨迹、模型优化器或 Git 目录。

## 本地运行 MuJoCo 苹果抓取

本地需要配有项目仿真环境的仓库。确保本机连接终端保持运行。下面从任务名直接生成初态，使用新的输出目录，无需下载训练集。

```bash
bash scripts/kitchen_smolvla.sh rollout \
  --case-id kitchen_expert_v3:L1:apple --initial-seed 100000 \
  --clock sync --execution-chunk 15 --rtc --seconds 20 --audit --video \
  --output "tmp/pi05-apple-$(date +%Y%m%d-%H%M%S)"
```

原有 H5 评估可用 `--trajectory 路径/trajectory.h5 --motion-scale auto` 读取同目录的 `report.json`。也可指定 1 到 4 的数值。此选项与 `--limits` 互斥。默认仍采用训练时的 4 倍限制，指定 1 时保留保守控制器。只适用于私有仿真环境。

桌面环境装有 ffplay 时可追加 `--live`。同步模式会暂停仿真等待推理，录像按仿真时间播放。查看 `report.json` 中的 `clean_success`、`wall_seconds` 和 `performance.metrics.steady_client_ms`。如需测试实时模式，可另开新实验将 `sync` 改为 `realtime`。先核实实际端到端延迟和 `queue_underrun_frames`。25 Hz 下 15 步为 600 ms，模型训练覆盖的前缀延迟上限为 12 步即 480 ms。本次网关连接超出该范围。

## 版本与验证边界

- [模型卡](https://huggingface.co/qjybit/pi05-kitchen-bci-v4)固定在 `62897ebb5ec35720c02c3299748e924ea30afcb1`。每个检查点 19 个文件，按文件大小及 LFS SHA256 或 Git blob ID 验证。
- [OpenPI](https://github.com/bitqjy/openpi/tree/6f5e1f7922563a83f32947e57875bdaf0330a47e) 配置 `pi05_kitchen_bci_v4_b300`，JAX 0.5.3，trained RTC，execution horizon 15。训练时的 MuJoCo 依赖不进入推理环境。
- 2026-12-26 在 RTX 3090 上分步安装并使用单文件入口启动，完成 21999 自检。本地 L1 苹果 seed 100000 同步闭环一次成功，180 帧，零违规，7.20 仿真秒用时 38.64 秒。除首请求外的 11 次服务端平均 175 ms、本机平均 2973 ms。上述数据来自本机物理仿真试验，云端仿真单独验证。
