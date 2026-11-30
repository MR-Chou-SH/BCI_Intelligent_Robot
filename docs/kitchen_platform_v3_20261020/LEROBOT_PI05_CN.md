# H5原始数据、LeRobot派生数据与π0.5接口

> **2026-11-15 已实现的OpenPI π0.5管线见文末“OpenPI π0.5训练管线（A800）”。** 下文“图像：本轮仅规划”“命令与当前环境边界”是此前的规划记录；其中π0.5相机映射、16→32维padding、绝对关节动作等约定已按此实现。

## 数据分层

原始真值继续是 `trajectory.h5`、`report.json`、`annotations.json`。H5保存精确初态、float64动作、原生夹爪目标及关键状态，用来重放和复核成功。LeRobot是派生训练数据，使用float32机器人状态和动作；不替代精确重放文件，不修改或裁剪原H5。

实现入口：`integration.kitchen.data.lerobot_export`。只转换带匹配合格报告和标注哈希的样本。转换按episode读取，不把所有轨迹常驻内存，不自动安装依赖或上传数据。

本地参考源码是 `.cache/upstream/dexjoco/`：

- `dexjoco-data-converter/src/dexjoco_data_converter/to_lerobot/merge_episode_lerobot.py`：原始低维数据/图像→`LeRobotDataset.create/add_frame/save_episode`。
- `openpi/src/openpi/policies/dual_arm_policy.py`：训练与推理复用输入映射，动作chunk输出适配。
- `dexjoco/dexjoco_openpi_client/dexjoco_openpi_env.py`：环境动作转换和分块执行。
- `openpi/src/openpi/models/pi0_config.py`、`openpi/src/openpi/training/config.py`：π0.5、默认32维动作、模型输入padding和delta/absolute变换。

这里只参考流程，不直接使用DexJoCo的44维旋转向量/灵巧手动作、46维状态或转换器硬编码的30fps。FR3/UMI是左右各7个关节、各1个夹爪，数据是25Hz。

## 训练字段

| LeRobot字段 | 形状/类型 | H5来源/语义 |
| --- | --- | --- |
| `observation.state` | 16，float32 | 左7关节rad、左实测夹爪宽度m、右7关节rad、右实测夹爪宽度m |
| `action` | 16，float32 | 左7目标关节rad、左目标开度ratio、右7目标关节rad、右目标开度ratio |
| task/task_index | LeRobot writer管理 | 英文粗指令或细阶段指令 |
| episode/frame索引、timestamp | LeRobot writer管理 | 25fps，timestamp按导出episode从0起 |

夹爪目标仍是0关闭、1张开。**实测夹爪宽度与目标开度单位不同**，不能互相冒充，也不能对夹爪通道做“目标减状态”的delta变换。状态只包含机器人本体感知，不把物体位姿、清洗/加热真值或成功标记喂给策略。那些信息继续留在H5供初始化、成功检验和复现。

原H5的关节数组是左7/右7，夹爪另存；`pack16/unpack16`负责显式重排。导出时先取同一时刻的**动作前实测状态**，再关联该时刻开始应用的目标动作，不使用下一帧状态。

## 时间与语言

统一采集输出的 `postprocessing.source_group` 指向首次备份轨迹哈希。转换器优先沿用这个组ID，使备份/不同优化版本以及粗/细视图不会因最终H5哈希不同而被划到训练集与验证集两侧；没有此字段的历史样本仍以自身轨迹哈希分组。

导出网格是 `start_tick + 20*k`，对应500Hz物理时钟中的25Hz控制帧。正常采集一行对应一帧；若H5包含帧中hold/reset，保留原H5，用最近已生效动作关联规则生成规则25Hz训练样本。导出数据不声称能精确复现被规则网格省略的帧中事件。

细标注原本以原始动作行号为单位。导出器把它映射到导出网格，在 `kitchen_export.json` 保留原区间与新范围、原轨迹路径及SHA256。

- `--instruction-level coarse`：完整轨迹保持一个episode，所有帧使用粗指令，细区间保留为旁侧元数据。
- `--instruction-level fine`：每个语义阶段分别导出一个episode，复用相同原轨迹的对应状态、动作与提示词。避免训练action chunk越过语言边界，却仍被错误地标成上一阶段。
- 两种视图写入不同输出目录。训练/验证划分应按原轨迹组进行，不能把同一长轨迹的不同子段分到不同集合。更严格的场景泛化实验还应按seed/布局分组。

## 图像：本轮仅规划

当前导出器只包含真实的低维数据，不写黑图、占位视频或虚假的图像mask，输出声明 `vision_ready=false`。**缺少图像时不能直接宣称已具备π0.5视觉训练数据。**

后续Unity按H5物理状态/重放产生RGB，与上述25Hz网格tick对齐；建议相机为front、left_wrist、right_wrist。原始渲染分辨率与OpenPI的模型输入尺寸分别记录，后者由图像变换完成。LeRobot使用对应 `observation.images.*` 视频特征；图像帧数、帧号、动作和语义阶段边界必须一起校验。不能用4倍速审核MP4作为训练图像源。

OpenPI适配可将front映射到 `base_0_rgb`，左右腕分别映射到 `left_wrist_0_rgb`、`right_wrist_0_rgb`；mask反映实际可用相机。图像及相机外参实现不属于本轮已验收内容。

## π0.5训练与执行约定

本地OpenPI默认 `action_dim=32`、`action_horizon=50`。数据本身保留16维，在模型输入变换中padding到32维，输出只取前16维；不需要照搬44维checkpoint转换脚本。自定义FR3/UMI适配器，不使用ALOHA六关节的索引或夹爪角度映射。

初期可直接训练绝对关节目标。如选择delta动作，只对两侧7个关节做delta，mask为 `make_bool_mask(7,-1,7,-1)`，输出必须通过同一配置的 `AbsoluteActions`还原；夹爪通道始终保持绝对开度ratio。归一化统计仅从训练集计算，状态和动作分别归一化。

50帧chunk在25Hz下是2秒；推理可先执行8–12帧（0.32–0.48秒）后重新观测与推理，参数后续实测确定。模型给的是关节目标，不再对它重复求IK。通过 `unpack16`恢复两组关节和两组开度，交给现有动作codec、控制器、任务目标上下文及执行校验。不能直接套用DexJoCo的rotvec→quat/左右手重排。当前没有加载π0.5权重、没有运行视觉闭环，也没有替换既有控制器。

## 命令与当前环境边界

无需LeRobot依赖即可验证真实源文件、索引映射和导出计划：

```bash
.venv/bin/python -B -m integration.kitchen.data.lerobot_export plan \
  --manifest experiments/kitchen_platform_v3/collections/vla_dataset_final_20261028/manifest.json \
  --output /tmp/kitchen_lerobot_plan.json --instruction-level coarse
```

在已配置LeRobot的转换环境中，使用真实writer创建数据集：

```bash
python -B -m integration.kitchen.data.lerobot_export export \
  --manifest /绝对路径/manifest.json \
  --output /新目录/kitchen_lerobot_fine --instruction-level fine
```

也可用 `--trajectories <一个或多个trajectory.h5>` 替代manifest。输出必须是新目录；不覆盖已有数据。

当前仿真venv没有LeRobot、PyArrow、Torch。本轮已实现真实writer的调用接口、数值映射与协议测试、真实H5导出计划；没有安装新依赖，也没有伪造Parquet/LeRobot目录。实际LeRobot writer及后续OpenPI训练仍需在转换/训练环境验证并固定其依赖版本。

## OpenPI π0.5训练管线（A800，2026-11-15）

**两段式**：本仓库在仿真环境中渲染；OpenPI分支在A800上组装LeRobot并训练。

1. **渲染暂存（本机，`integration/kitchen/vla/openpi_export.py`）**：对采集批次每条合格轨迹做一次独立控制重放（加热灯、水柱需要重放出的设备状态），三路224×224相机直接编码H.264（GOP 10、CRF 20、无B帧），保存25 Hz实测状态、绝对动作与粗/细指令区间；不写PNG。单条目录原子发布，可`--resume`。需设置`KITCHEN_DATA_ROOTS`。

   ```bash
   KITCHEN_DATA_ROOTS=/home/user/data-staging/jiayu/BCI_DATA \
   ../BCI_Intelligent_Robot/.venv/bin/python -B -m integration.kitchen.vla.openpi_export \
     --batch /home/user/data-staging/jiayu/BCI_DATA/kitchen_v3_40pi_20261114 \
     --output /home/user/data-staging/jiayu/BCI_DATA/openpi_staging_kitchen_v3_40pi_20261114 --jobs 6
   ```

   实测：每进程约200帧/秒（三路），本机6进程约600帧/秒；全批约19 GB（每帧每路约0.9 KB）。A800未挂载本机NFS，且没有rsync；用tar经SSH传输，本机→A800约5.9 MB/s。

2. **OpenPI分支**：A800上`~/openpi`的新分支`feature/kitchen-bci-pi05`（基于`origin/main` 5631db9），独立worktree在`~/openpi-kitchen-bci`，不改动原`RECAP`工作区；复用`~/openpi/.venv`，运行时设`PYTHONPATH=~/openpi-kitchen-bci/src`。说明见该分支`examples/kitchen_bci/README.md`。
   - `examples/kitchen_bci/build_lerobot.py`：暂存→LeRobot v2.1（视频硬链接、不重编码；每帧附`fine_task_index`、`frames_to_stage_end`、`task_type_index`；`meta/kitchen_bci.json`含逐条case/seed/来源哈希与采样重复数）。
   - `kitchen_bci_policy`：camera1/2/3→`base_0_rgb`/`left_wrist_0_rgb`/`right_wrist_0_rgb`；16维状态与绝对动作（夹爪始终绝对）；`InstructionGranularity`在多阶段样本上以0.5概率改用细指令，并把越过该阶段末尾的动作块保持为阶段最后一帧（等价于按阶段切分的episode）。
   - `data_loader`：可选逐episode整数重复（采样权重）；默认`sqrt`规则：各任务类型采样帧数∝其帧数平方根。
   - 配置：`pi05_kitchen_bci`（全量，`pi05_base`初始化，batch 128，60k步，余弦学习率5e-5→5e-6）与`pi05_kitchen_bci_smoke`（每实例1条、300步）。
   - `examples/kitchen_bci/fetch_gcs_parallel.py`：A800单连接访问GCS仅约0.3 MB/s，`pi05_base`（12.4 GB）用64路分段并行下载（约3 MB/s）并逐文件校验MD5后放入openpi缓存。

**已验证（每实例1条的测试集，114条/17.3万帧）**：LeRobot加载、torchcodec解码三路视频、分位数归一化统计、OpenPI训练数据管线（三路uint8图像、状态补齐到32维、动作块50×32、含离散状态的提示词约79 token）；200个样本中72个为多阶段粗指令、128个为单句（细指令或原子任务），与设计一致；`sqrt`重复使原子任务采样占比约22%（原约6%）。

**全量数据与训练准备（2026-11-15）**：
- 暂存3927/3927条、无失败，18 GB；已传到A800 `~/datasets/jiayu/bci_staging/openpi_staging_kitchen_v3_40pi_20261114`（本机NFS保留一份）。
- LeRobot数据集 `~/datasets/jiayu/kitchen_bci_v3_40pi_20261114`：3927条、6,725,816帧、98句指令；视频为硬链接，不额外占盘。`sqrt`采样重复后每轮约1075万个样本，原子任务占约17.5%。
- 归一化统计（分位数，200万帧抽样）写在数据集目录 `norm_stats.json`。
- `pi05_base`（12.4 GB，逐文件MD5/CRC32C校验）在 `~/.cache/openpi/openpi-assets/checkpoints/pi05_base/params`。
- 冒烟训练（`pi05_kitchen_bci_smoke`，114条，8×A800，batch 32，300步）：1.5步/秒，loss 0.078→0.008；检查点42 GB（参数12 GB＋优化器状态31 GB），norm stats随检查点保存；用该检查点在真实帧上推理得到50×16动作块，单卡约0.11秒/次（首次编译29秒）。冒烟检查点已删除。
- 全量配置计时：batch 128时约1.9秒/步、GPU利用率91%；60k步约32小时，约为加权数据0.7轮。检查点保留20k/40k/60k及最新一个（约170 GB）；共享盘剩余约490 GB。

全量训练命令（A800，尚未启动）：

```bash
cd ~/openpi-kitchen-bci
PYTHONPATH=$HOME/openpi-kitchen-bci/src XLA_PYTHON_CLIENT_MEM_FRACTION=0.9 \
nohup ~/openpi/.venv/bin/python scripts/train.py pi05_kitchen_bci --exp-name=<run> --fsdp-devices=8 \
  > ~/logs/<run>.log 2>&1 &
```

数据加载进程较多，启动约10分钟后才开始出步数。

**全量训练已启动（2026-11-15 21:48，服务器时间）**：分支提交 `e290730`，`pi05_kitchen_bci`，8×A800 FSDP，batch 256（每卡32），84k步＝加权数据2轮（每轮10,749,084个样本、41,989步；按不重复帧计每轮26,273步），峰值学习率1e-4（按sqrt(256/64)从5e-5放大），warmup 3k，余弦衰减到1e-5，EMA 0.999。实测约3.6秒/步、GPU利用率100%、无显存不足；预计约84小时。每5k步保存，保留20k/40k/60k/80k与最新一个（每个42 GB）。日志 `~/logs/kitchen_bci_b256_2ep_20261115.log`（loss行因输出缓冲成批出现），W&B离线记录在 `~/openpi-kitchen-bci/wandb/`，主进程号记录在 `~/logs/kitchen_bci_b256_2ep_20261115.pid`，检查点在 `~/openpi-kitchen-bci/checkpoints/pi05_kitchen_bci/b256_2ep_20261115/`。

**训练提前停止（2026-11-16 03:00，服务器时间）**：按用户要求，在第5000步检查点保存后停止，不再续训。检查点 `~/openpi-kitchen-bci/checkpoints/pi05_kitchen_bci/b256_2ep_20261115/5000`（42 GB：参数12 GB＋优化器状态31 GB）。共训练5000步×256＝128万样本（加权数据约0.12轮）；学习率仍按84k步计划处在约1e-4，未退火。loss：0.070（第0步）→0.0045（500）→0.0025（2000）→0.0018（4400）。此检查点尚未做指令遵循评估。分支配置已恢复为该次训练实际使用的84k计划。

A800用户区（`/mnt/dex/a800/home/qujiayu`）共约1.6 TB，其中本项目新增约73 GB：上述检查点42 GB、暂存（含视频）18 GB、`pi05_base` 12 GB、LeRobot数据集parquet/meta 0.9 GB（视频与暂存为硬链接，不重复占用）。共享CPFS剩余约445 GB。

**数据集上传到OSS（2026-11-16）**：完整LeRobot数据集与冒烟测试集已从A800经阿里云内网（约1.4 GB/s）上传到 `oss://cri-ddk33nxnhdntfn4q-registry/jiayu/kitchen_bci_v3_40pi_20261114/`（15,714个文件、19,078,833,076字节，与A800逐字节总量一致，含 `norm_stats.json`）与 `.../jiayu/kitchen_bci_test_percase1/`。该桶在B300上以ossfs2挂载为 `/mnt/data`，因此B300可直接访问 `/mnt/data/jiayu/kitchen_bci_v3_40pi_20261114`；训练前建议复制到B300的CPFS以加快随机读取。OpenPI训练代码见 `github.com/bitqjy/openpi` 分支 `feature/kitchen-bci-pi05`（移植到上游main，尚未在新机器上运行测试），训练配置里的数据集路径需改为新位置。

**B300准备与测速（2026-11-16）**：
- 代码：`~/openpi-kitchen-bci`（`github.com/bitqjy/openpi` 分支 `feature/kitchen-bci-pi05`，`35aba59` 起配置指向 `/mnt/data` 上的数据集与 `pi05_base`）；数据集已复制到CPFS `~/datasets/jiayu/kitchen_bci_v3_40pi_20261114`（文件数与字节数一致），训练时用 `--data.repo-id` 指向它（直接读OSS挂载约0.35秒/样本，CPFS快约9倍）。`/mnt/data/base_model/pi05_base/params` 与官方GCS版本20个文件校验一致。
- 必须按团队 `~/b300_cuda129_upgrade/README.md`：用 `~/openpi/.venv_b300_cublas`（cuBLAS 12.9）、把其 `nvidia/cuda_nvcc/bin` 放到PATH最前、`XLA_FLAGS=--xla_gpu_enable_triton_gemm=false`、数据并行 `fsdp=1`。默认环境会因JAX 0.5.3按sm_101生成Triton GEMM而在编译时退出。
- 采样检查（全量数据，CPU）：逐episode重复次数与设定一致；任务类型占比与设计最大差0.005%，原子任务6.4%→17.5%；8327个阶段的细指令索引与距阶段结束帧数自洽；粗/细混合实测0.496/0.504，细指令与阶段一致、越过阶段末尾的动作保持、粗指令样本未改动；与LeRobot加载器实际动作块一致。阶段开始1秒内“细指令+该阶段动作”的样本由每百万样本约2250个增至约19700个（约8.8倍）；能否提升指令遵循仍需训练后用换指令测试验证。
- 4卡（GPU 0–3）batch 1024实测：5.95秒/步、172样本/秒、GPU利用率100%（32个数据进程足够），前80步loss 0.071→0.019。按此：加权数据1轮10,498步约17.4小时、2轮约34.7小时；按不重复帧1轮约10.9小时、2轮约21.7小时（另加约12分钟启动与每次约1–2分钟保存检查点）。团队完整升级环境报告5.43秒/步。

**B300训练完成（2026-11-17 13:41，服务器时间）**：`pi05_kitchen_bci_b300`，实验名 `b1024_1ep_20261116`，4×L20D、batch 1024、11,000步（约加权数据1轮），总耗时18小时53分（含启动与保存），日志无Traceback。loss：0.071（第0步）→0.0003（第8,900步起保持到最后），grad_norm约0.008–0.010。B300 CPFS保留检查点5000、10000、10999（各含train_state，可续训）。

最终检查点10999的推理文件（`params/`、`assets/kitchen_bci_v3_40pi_20261114/norm_stats.json`、`_CHECKPOINT_METADATA`，共18个文件、12,440,394,505字节；**未含**仅续训需要的`train_state`）：
- OSS：`oss://cri-ddk33nxnhdntfn4q-registry/jiayu/checkpoints/pi05_kitchen_bci_b300/b1024_1ep_20261116/10999/`（B300用ossutil内网上传，10秒）
- 本机：`/home/user/data-staging/jiayu/checkpoints/pi05_kitchen_bci_b300/b1024_1ep_20261116/10999`（OSS下载约68 MB/s、3分钟），18个文件MD5与B300源文件逐一一致。

尚未做指令遵循评估。

## π0.5推理接入仿真（2026-11-17）

训练出来的π0.5检查点通过现有的仿真策略边界层直接驱动MuJoCo，仿真进程里不装JAX。

### 结构

仿真的策略边界层本来就是「仿真进程 ⇄ 独立推理进程」的HTTP协议（`integration/kitchen/vla/protocol.py`，`kitchen_vla_v1`，JSON+base64，不用pickle）。本次新增一个后端，其余（chunk缓冲、`replan_remaining`、超时、下溢计数、动作限幅统计、成功判定、批量评测）全部复用：

| 文件 | 作用 |
| --- | --- |
| `vla/openpi_backend.py`（新） | π0.5后端：请求校验、openpi键名、检查点身份、`Policy.infer`、服务端RTC |
| `vla/server.py` | `--backend {smolvla,openpi}`、`--config-name`、`--num-steps`、`--rtc`、`--execution-horizon` |
| `vla/environment.py`、`vla/rollout.py` | `--limits {training,default}`：推理控制器与训练数据一致；`--guard-mode {stop,record}`：安全审计停止或只记录（见下）；`--clock {realtime,lockstep,sync}` 与 `--execution-chunk`；夹爪刚度、垫面摩擦；新初态种子的准备阶段；视频字幕与高清复核视频 |
| `vla/criteria.py`（新） | 策略评测判据（见下文「评测判据」） |
| `vla/observation.py` | `GapCorrection`：夹爪开口状态补偿（见「夹爪刚度与状态尺度」） |
| `vla/pad_friction.py`（新） | 单向（棘轮式）垫面摩擦，实验用，默认关闭 |
| `vla/evaluate.py` | `training_identity` 支持openpi检查点（`--dataset` 提供种子来源） |
| `vla/evaluate_cases.py`、`vla/long_eval.py`（新） | 多任务/长任务批量评测：每个episode独立进程，逐种子封存结果，`summary.json` 可续跑；评测种子与训练清单重叠时拒绝运行 |
| `scripts/kitchen_smolvla.sh` | `serve-openpi`、`long-eval` 子命令 |

### 设计要点

1. **推理时不应用训练配置的repack。** openpi的 `create_trained_policy()` 本身就不使用 `data_config.repack_transforms`（训练专用的 `InstructionGranularity` 粗细指令混合也在其中），推理请求直接使用repack之后的键名：`observation/state`、`observation/images/camera1..3`、`prompt`。后端 `observation_frame()` 负责把协议里的 `observation.images.cameraN` 转成这些键；prompt原样使用请求中的指令。（2026-11-17首版曾把训练repack传回推理链，导致 `KeyError: 'action'`，已改正。）
2. **检查点身份不哈希12 GB参数。** `checkpoint_digest()` 用参数树文件清单（相对路径+大小）+ `_CHECKPOINT_METADATA` + `norm_stats.json` 内容生成SHA256，并检查 `assets/` 下有norm stats、`params/` 非空，能区分不同step、发现截断拷贝。以 `model_sha256` 暴露，`evaluate.py` 逐episode的模型一致性检查不用改。
3. **推理控制器必须与采集一致（`--limits training`，默认）。** 训练数据（direct-fast/adaptive）是在准备阶段之后、把私有控制器放宽4倍录制的（`collect_experts.one_case`：关节2.8 rad/s、TCP指令0.48 m/s、夹爪0.008/帧），安全判据是放宽4倍的25 Hz审计（有意接触160 N、普通接触60 N、实测TCP 0.6 m/s、手指软限位容差2 mm），并允许水龙头把手、微波炉门把手和启动键接触。推理环境在初始稳定之后直接复用同一个 `relax()` 与 `Audit`。`--limits default` 保留保守控制器（0.7 rad/s、0.12 m/s、15/40 N护栏）。两者都是仿真设置，不是真实FR3认证。

4. **可复现。** 后端的flow-matching噪声来自 `numpy.random.default_rng(--seed)`，每个episode重置时重新开始，所以lockstep下同一（场景种子、检查点、seed）得到同一条轨迹，不再取决于服务端之前回答过多少次请求（首批实测前没有这一步，那批结果不可复现）。
5. **任务成功与安全审计分开报告（`--guard-mode`）。** `stop`（默认，与采集标准一致）在第一次违规时停住控制器，这一episode就算失败；`record` 只记录违规（帧号、类型，最多50条详情+总帧数），episode继续，`report.json` 同时给出 `task_success` 与 `clean_success`（任务成功且无违规）。

### 本机推理环境（2026-11-17实测）

- 解释器：`/home/user/Projects/maniskill_myws/third_party/openpi/.venv`（JAX 0.5.3，能在RTX 5060 Ti上运行；该仓库自身openpi是maniskill分支，不改它）。
- 源码：`/home/user/Projects/openpi-kitchen-bci`（`github.com/bitqjy/openpi`，本地分支 `feature/kitchen-bci-rtc`，基于 `feature/kitchen-bci-pi05`），用 `OPENPI_SRC`/`PYTHONPATH` 优先导入。`--rtc` 需要该分支的RTC文件（`models/rtc.py` 及 `policy.py`、`pi0.py`、`transforms.py` 中的RTC部分，取自A800工作区）；截至2026-11-30这些改动在该分支上**尚未提交**。
- 检查点：`/home/user/data-staging/jiayu/checkpoints/pi05_kitchen_bci_b300/b1024_1ep_20261116/10999`，配置名 `pi05_kitchen_bci_b300`。
- `XLA_PYTHON_CLIENT_PREALLOCATE=false`，避免JAX预占75%显存；推理占约8 GB。

```bash
# 推理服务（BCI仓库根目录）
OPENPI_PYTHON=/home/user/Projects/maniskill_myws/third_party/openpi/.venv/bin/python \
OPENPI_SRC=/home/user/Projects/openpi-kitchen-bci/src XLA_PYTHON_CLIENT_PREALLOCATE=false \
scripts/kitchen_smolvla.sh serve-openpi --checkpoint <10999目录> --config-name pi05_kitchen_bci_b300 --port 8001

# 单次闭环rollout（仿真环境，不需要JAX）
PYTHONPATH=$PWD KITCHEN_DATA_ROOTS=/home/user/data-staging/jiayu/BCI_DATA MUJOCO_GL=egl \
.venv/bin/python -B -m integration.kitchen.vla.rollout --trajectory <L1 trajectory.h5> --output <新目录> \
  --initial-seed 100000 --clock realtime --replan-remaining 15 --seconds 30 --video --audit
```

### 实测结果（检查点10999，本机RTX 5060 Ti）

**离线（训练集真实帧，只证明输入映射、归一化和权重正确，不代表泛化）**：L1/R5/C05/D09各4个时刻共16次，50步动作块与专家动作的关节平均误差0.0044 rad（「保持不动」基线0.059 rad）。加载109秒（从NAS读12 GB），首次推理31秒（JIT编译），稳定0.20秒/次（含HTTP与图像编码）。

**闭环（L1「把苹果放到托盘上」，训练从未见过的初态种子100000–100019，各20个）**

评测判据为 `--criteria policy`（见下文「评测判据」），固定噪声：

| 设置 | 成功 | 平均成功耗时 | 失败 |
| --- | --- | --- | --- |
| lockstep（等推理完再推进物理），`--replan-remaining 40` | **18/20** | 8.4秒 | 100001（放好后继续搬托盘）；100006（真实大力碰撞） |
| realtime（25 Hz实时，无RTC），每约35帧换块（`--replan-remaining 15`） | **15/20** | 8.5秒 | 100004/100009/100010：在苹果旁抖动到30秒（关节方向反转约3000次）；100006同上；100001撞托盘把手163 N |

- **`--criteria policy` 的两项放宽按实测设定**：
  - 手指软限位容差2 mm→5 mm（手指行程50 mm的10%）。实测种子100001：张开的右手指压到苹果侧面，被推过张开限位2.6 mm、限位反力≤24 N（夹爪执行器额定40 N），0.24秒后自行恢复；2 mm容差在开局1.7秒就判失败，而当时还没开始抓。
  - 「已放好」由2.0秒完全静止改为0.5秒「被托盘支撑+已松手+相对托盘速度≤0.1 m/s」，不再要求角速度为零、也不要求绝不碰触。实测种子100004：苹果在托盘左半边静止0.68秒后策略又合爪碰了一下，2.0秒窗口永远是0；放宽后能识别为放好（该种子随后仍因继续搬托盘而超时）。
  - 改动只在 `vla/criteria.py`，仅用于策略推理；采集与重放校验仍用原来的严格判据（`validation/quality.py`、`speed_stress.Audit`），不受影响。物体完全在托盘内沿之内、食物在自带容器内等检查保持不变。
- **仍保留的严格项**：放宽后的接触力审计（有意接触160 N、普通接触60 N、实测TCP 0.6 m/s、渗透12 mm）。种子100006在开局1.52秒把苹果压到164–200 N并穿透22 mm，用记录模式跑到底也失败，是真实的过大外力，不应放宽。
- **真实存在的指令遵循失败**：lockstep下种子100001把苹果放好后又合爪碰它，随后**双臂抓起托盘往用户方向搬**（D01「再送到用户」的下一阶段），30秒超时仍不满足「放在托盘上」。L1的指令恰是D01粗指令的前半句、也与D01第一阶段细指令相同；专家L1松手后夹爪一直张开、不再合上。realtime下100004/100009/100010的30秒超时是同类表现（在苹果旁反复尝试）。
- **无RTC的代价**：realtime每约35帧换块时，约3000次关节方向反转集中在苹果附近，3/20因此超时；lockstep为18/20。这是目前最值得改进的地方（RTC或时间集成），比继续调判据更有效。
- realtime模式推理跟得上：下溢0帧、调度延迟p95约4 ms、观测到执行约241 ms（约6帧）。
- 诊断轨迹（逐帧物体位姿、托盘支撑、夹爪接触、手指关节、左腕视频）与视频在 `/home/user/data-staging/jiayu/BCI_DATA/pi05_b1024_1ep_10999_eval/`。

**评测判据（`vla/criteria.py`）**

| 项目 | expert（采集/重放，不变） | policy（推理评测，默认） |
| --- | --- | --- |
| 托盘判定窗口 | 2.0 秒 | 0.5 秒 |
| 托盘判定条件 | 支撑+静止+不碰夹爪（≤0.05 m/s、≤0.02 rad/s） | 支撑+已松手+相对托盘≤0.10 m/s |
| 手指软限位容差 | 2 mm | 5 mm |
| 接触力、TCP速度、渗透 | 放宽审计原值 | 同左（不放宽） |

### 执行方式与RTC（2026-11-17）

π0.5每次推理给出50帧（2秒）动作块，部署时每块执行多少帧、物理是否等推理，由 `--clock` 决定：

- `realtime`：物理按真实25 Hz推进，推理在后台进行；当前块剩余 `--replan-remaining` 帧时请求下一块，推理期间物理不停，下溢时保持当前位置。
- `lockstep`：推理期间物理暂停，其余同realtime（因此「延迟」是推理期间本应消耗掉的帧数，不是真实时间）。
- `sync`（receding horizon，配合 `--execution-chunk N`）：当前块执行完N帧后才观测、推理（物理暂停），新块从第0帧开始执行N帧。这就是「推理50块、只执行N块、执行完再推理」。
- `--rtc`：openpi的GUIDED实时分块，服务端保存上一块（模型空间），客户端回传 `chunk_id`、已执行帧数和推理延迟，新块的前缀被引导与正在执行的旧块衔接。

**L1 20种子（100000–100019，`--criteria policy`，训练刚度、训练垫面摩擦0.9）**

| 设置 | 成功 |
| --- | --- |
| lockstep，`--replan-remaining 40` | 18/20 |
| realtime，`--replan-remaining 15` / 加RTC | 15/20 / 16/20 |
| sync，执行10帧 / 加RTC | 2/20 / 2/20 |
| sync，执行25帧 / 加RTC | 17/20 / 17/20 |
| sync，执行50帧 | 17/20 |
| lockstep，垫面摩擦2.0 | 16/20 |
| lockstep+RTC，单向摩擦（上提3.0/下压0.3/其余0.9）/ 同设置摩擦0.9对照 | 17/20 / 17/20 |

- **执行10帧几乎全败的原因是数据而不是RTC**：专家L1在合爪前有约28帧静止（中位28，p10 26，p90 29），模型每次规划的合爪时刻都在20–27帧之后；每块只执行10帧时，合爪永远落在没执行的部分，「夹爪闭合被无限推迟」。执行25帧以上才能稳定抓取。
- RTC在sync执行25帧下没有可测收益（17→17），realtime下+1；垫面摩擦加大、单向摩擦都没有提高成功率（苹果滑落的真正原因是夹持力小，见下节）。当前推荐 `--clock sync --execution-chunk 25`。

### 新初态种子与准备阶段（2026-11-19）

用训练时录制的初态评测等于考原题，所以评测一律用训练清单里没有的新种子（批量驱动会核对训练清单，重叠就拒绝运行）。按任务的准备阶段分两种：

- **准备只是1秒初始静置**（L1、L2、R5及除D03外的复合任务）：`reset(seed)` + 500子步，与采集逐比特一致。
- **准备阶段由机器人执行**（R1–R4开门/放餐/关门，B1装托盘）：调用采集时同一个 `KitchenExpert.prepare(case)`，运动配置与训练批次相同（`faster`），在普通控制器下执行，不缩短、不瞬移；准备完成后再放宽4倍并启用审计，与direct-fast采集顺序相同。用训练时录过的种子核对：R1汉堡(320)、R2热狗(440)、R3空炉(480)、R3热狗(508)、R4汉堡(522)、B1苹果+汉堡(703)、B1香蕉(691)，完整积分状态与控制周期计数都与录制初态**逐比特相同**。
- 准备失败的种子记为 `PREPARATION_FAILED`（rollout退出码3），没有执行任何策略动作，不算策略失败；目前 `evaluate_cases.py`/`long_eval.py` 会把它记成ERROR，需要单独看。
- D03的准备（从炉内取餐）仍只支持录制初态。
- 复合任务只判最终状态（策略没有阶段跟踪器）加托盘倾斜；`--prompt` 可替换整条指令，`--stage-prompt` 可按阶段逐条下达细指令（阶段完成判据第一次满足时切换），尚未做成规模评测。

**长任务（种子200000–200004，`sync`执行25帧，夹爪x2+开口补偿，`--guard-mode record`，每个180秒）**：D01苹果 5/5，D06苹果+汉堡 1/5，C07苹果+汉堡 0/5，D08苹果+汉堡 0/5，D09苹果+汉堡 0/4（该批在24/25处中断）。含加热阶段的任务全部失败；此前realtime复合任务探针中见过跳过加热阶段的现象，本批视频尚未逐条分析。

**原子任务正式评测（8个原子任务×20次）尚未完成**：2026-11-19准备开跑时，本机内存出现页缓存损坏，权重经系统缓存读出的内容每次不同（文件本身经直读与OSS上传时的CRC64比对全部正确），推理服务加载失败，评测暂停。2026-11-30复查，之前出错的4个分片经缓存连续两次读取均与OSS一致。

### 夹爪刚度与状态尺度（2026-11-17）

**问题**：模型的16维状态里没有力通道，第8/16维是实测的指间开口 `*_gripper_width_m`（`lerobot_export.py:18`，采集时由 `gripper.fingertip_gap()` 量实际指尖网格间隙）。苹果在MuJoCo里是软接触、会被压出压痕，所以伺服刚度会间接改变这个开口：训练集全部3,927条episode里，L1苹果的开口集中在**68.1–68.4 mm**（508万采样点几乎同一列），而刚度提高后模型读到更小的值，就进入了训练分布之外。

**依据**（同种子100005，`--clock sync --execution-chunk 25`）：

| 刚度 | 夹持时开口 | 垫面法向力 | 结果 |
| --- | --- | --- | --- |
| x1（训练，1 N/mm） | 68.5 mm | 4.1 N | 229帧完成搬运 |
| x3 | 66.9 mm | 10.8 N（瞬时0.8–22 N） | 抬起56 mm后又放回桌面，20秒原地重夹 |

x3那次失败**不是打滑**：苹果相对夹爪全程漂移0.4 mm，是模型读到陌生开口后自己放弃。

**补偿**（`vla/observation.py: GapCorrection`，默认开启）：`reported_gap = gap + max(0, F_pad − 4 N) / 5.7`（mm），垫面力做5帧指数平滑。5.7 N/mm是闭环标定值——静态探针量到的几何压痕是3.03 N/mm，闭环里额外叠加了策略自己调夹持目标造成的开口变化。松手时（无力）与x1下（力≈4 N）补偿量都为零，可随时用 `--no-state-gap-correction` 对比原始值。

**20种子对比**（L1，种子100000–100019，`sync --execution-chunk 25`，`--criteria policy`）：

| 配置 | 成功 | 平均成功耗时 | 中位峰值接触力 |
| --- | --- | --- | --- |
| x1（训练刚度，不补偿） | 17/20 | 8.7 s | 14 N |
| **x2 + 补偿（当前默认）** | **19/20** | 8.3 s | 11 N |
| x2（不补偿） | 19/20 | 8.3 s | 11 N |
| x3（不补偿） | 13/20 | 9.1 s | 18 N |
| x3 + 补偿 | 14/20 | 9.7 s | 23 N |
| x5 | 3/20 | 7.7 s | 24 N |

结论：

- 补偿在x3下救回100005（13→14/20），证明开口尺度确实是失败原因之一，但**只能解释一部分**；x3的其余失败仍是「夹住、抬起、不往托盘放」。
- 补偿在x2下不改变结果（19/20，同一个失败种子100011），因此默认二者同时开启：x2已经是最优点，补偿让它对刚度变化更稳，同时当作诊断开关保留。
- 继续加大刚度会让模型面对越来越不熟悉的物理，状态补偿只能抵消其中一部分。**x2是上限，不要再往上加。**
- x2唯一的失败种子100011是开局1.68秒把苹果压到164 N的真实过大外力，属于另一类问题，不应靠调软硬解决。
- 这些都是仿真侧评测设置；训练数据在1 N/mm下录制，真实FR3不存在「调伺服刚度」这个操作。

### 尚未实现 / 已知边界

- **RTC依赖openpi本地分支上未提交的文件**（见「本机推理环境」）；在别的机器上需要先把那些RTC改动提交并同步。
- 20个种子的成功率仍不是论文级指标；原子任务8×20正式评测尚未完成，复合任务每个只有5个种子。
- 没有指令遵循指标（「多做了下一阶段」，如L1放好后继续搬托盘），复合任务也没有阶段级成功率。
- 批量驱动把 `PREPARATION_FAILED` 记为ERROR，未与真正的接口错误分开统计。
- **验证层级**：代码级（`integration/kitchen/tests` 251项通过，含后端全链路桩测试、噪声可复现、速度限制同步、审计模式、开口补偿与receding horizon测试）；仿真级（以上各表，初态复现为逐比特核对）；真机：未涉及。
