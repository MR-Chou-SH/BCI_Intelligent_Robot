# SmolVLA 苹果近景与生成噪声调查

实验日期：2026-11-25。目录沿用会话开始日期 `apple_noise_probe_20261124`。

本次目的：判断未经当前任务 SFT 的基础模型能否靠提示词和不同噪声，生成当前 FR3 厨房里合理的抓苹果轨迹；再用很短的 SFT 对照判断动作接口适配的作用。**实验输出不作为合格专家示范加入数据集。**

## 动作含义与两组对照

本地缓存的 `lerobot/smolvla_base` revision 为 `5e8d12a6e2975b0e5e5fce7c8caf47c371d257b6`。其原生 `config.json` 声明 6 维 state/action、三个 256×256 图像槽位，内部最大 state/action 维度为 32。不能由“6 维”推断其动作就是 FR3 关节角或当前场景的末端位姿，缓存权重也不附带当前机器人的归一化统计量。

本实验沿用现有训练/执行接口：

- action：`left_q1..q7, left_opening_ratio, right_q1..q7, right_opening_ratio`，绝对关节角 rad，开度 0–1。
- observation.state：同样排列，但两个夹爪状态是实测宽度 m，不能与 action 中的开度比例混用。
- 25 Hz 控制，预测 50 步即 2 秒，10 次去噪迭代。

对照组 `checkpoint_000000`：将输入/输出合同设为厨房 16 维，使用下述 10 条示范的 state/action 统计量；**模型参数更新次数为 0**。内部维度仍是 32，没有随机替换动作头。逐张量比对基础权重：500 个张量、450,046,176 个参数全部一致，无缺失或新增权重键。证据见实验目录的 `zero_update_weight_check.json`。

这组是“借助目标机器人数据统计量的零参数更新适配”，不是完全没有目标域信息的原生 zero-shot。尤其是近乎静止的右臂会受到目标域很小的标准差约束，不能据此声称基础模型自行理解了左右臂职责。

训练组 `checkpoint_000300`：从同一个基础模型开始，训练 300 步，batch 8，lr 1e-4，4 个数据加载进程；沿用现有冻结视觉编码器、训练动作专家及状态投影的设置。RTX 4060 上训练计时 272.20 秒，显存峰值 3.08 GiB，首末 loss 1.4670 / 0.04114。这个 loss 是训练集指标，不是成功率。

## 相机、数据与采样设置

独立配置 [cameras_apple_close512.json](../../integration/kitchen/vla/cameras_apple_close512.json) 开启两路 512×512：水果到托盘区域的前方近景、左腕；右腕关闭。没有更改其他采集/训练配置的默认相机。

复用已有 `apple50_fast_20261121/collection/manifest.json` 的前 10 条合格轨迹（seed 1000–1009），全部从原始完整初态重新控制重放，记录新视角，导出真正 LeRobot v3 数据。没有改动原始 H5，没有将旧 SFT 权重用于本次初始化。

固定观测测试使用另一条 seed 1049 的合格轨迹，经独立控制重放检验，保存 frame 0 / 59 / 118（0 / 2.36 / 4.72 秒）的两路 RGB、实测 state、完整 qpos 和专家随后 50 步动作。该轨迹未进入这次短程训练。

每组对每个观测测试三个提示词、三个噪声幅度、三个 seed，共 81 个动作 chunk：

| 名称 | 英文提示词 |
|---|---|
| apple | `Place the apple directly on the serving tray.`（与训练标注相同） |
| red_ball | `Pick up the dark red round object next to the pear on the left and place it on the orange serving tray.` |
| hold | `Keep the robot still. Do not pick up any object.`（固定观测控制项） |

画面还有另一个鲜红水果，所以 red_ball 添加了深红色、梨旁边和左侧的位置描述。没有把 red_ball 提示词加入训练集。

噪声指流匹配生成器的初始高斯噪声，不是传感器噪声，也不是给最终关节动作另加噪声：`noise = sigma * N(0, I)`，形状 `(1, 50, 32)`；sigma=0.5 / 1 / 1.5，seed=0 / 1 / 2。sigma=1 是通常的生成分布，其他幅度是探索条件。重复完全相同的观测、提示词、seed 和幅度，两组的最大动作差都为 0。

闭环测试使用新的 research seed 200000，同一初态比较两种任务提示词、三个幅度、三个噪声 seed，每组 18 次；每次最多仿真 15 秒。普通实时执行，25 Hz，通常每 10 步重新请求，RTC 关闭以隔离噪声影响，沿用来源示范的 4× 私有运动限制和既有接触/夹爪保护。没有用专家动作接管模型，也没有放松成功条件。所有闭环场景共用一个初态，不能当作随机初态成功率的统计估计。异步重新请求的具体 frame 可能受调度影响；严格配对噪声比较应使用固定观测结果。

## 固定观测结果

以下均为 apple 提示词、sigma=1、三个 seed 的平均。末端指标是对**模型原始关节目标做 FK**后，与专家随后 2 秒关节目标 FK 路径的逐步 RMS 三维距离，不是实际执行误差，也不是动态可行性证明。

| 观测 frame | 零参数更新：路径 RMS 距离 | 300 步：路径 RMS 距离 | 零参数更新：不同 seed 间 RMS 距离 | 300 步：不同 seed 间 RMS 距离 |
|---|---:|---:|---:|---:|
| 0 | 36.01 cm | 6.80 cm | 18.00 cm | 5.76 cm |
| 59 | 47.15 cm | 3.46 cm | 23.45 cm | 3.90 cm |
| 118 | 59.43 cm | 5.80 cm | 18.17 cm | 4.65 cm |

300 步模型的路径间 RMS 距离随 sigma 改变：0.5 时 1.47–2.33 cm；1 时 3.90–5.76 cm；1.5 时 9.77–12.71 cm。噪声增加了输出差异，但不保证这些差异对应有效抓取方式。

原始输出仍有明显逐步抖动：300 步模型、sigma=1 时左臂关节逐步差 RMS 为 0.0345 / 0.0234 / 0.0341 rad，专家对应为 0.0123 / 0.0052 / 0.0177 rad。短程模型虽然更接近专家路径，仍不能直接称作平滑、安全的替代轨迹。

夹爪微小出界与严重出界必须区分。零更新模型 sigma=1 的开度出界峰值只有约 1e-5，不能把浮点边缘出界的帧数直接解释为严重控制错误；300 步模型初始观测的最大开度超出量约 0.087，执行时由既有 0–1 裁剪处理。报告同时提供原始出界比例、超过 0.01 的比例及峰值。

hold 与抓苹果输出仍出现显著运动；提示词不同可以改变输出，但本次不能据此认定模型已经可靠理解“静止”或抓取语义。实验没有做图像消融，也不能从路径变化单独证明模型依赖图像中正确的目标位置。

## 闭环判断

36 次结果汇总为 `experiment_summary.json`；逐条结果见实验目录下四个 `*rollouts/summary.json` 及每条 `report.json`。成功要求仍为苹果在托盘稳定至少 2 秒并通过原有终态检查。

| 生成噪声幅度 | 零参数更新成功 | 300 步成功 | 300 步：夹爪保护 / 接触力保护 / 到时失败 |
|---|---:|---:|---:|
| 0.5 | 0/6 | 0/6 | 1 / 4 / 1 |
| 1 | 0/6 | 0/6 | 2 / 2 / 2 |
| 1.5 | 0/6 | 0/6 | 1 / 2 / 3 |

共 36 次，没有 POLICY_ERROR，没有动作队列耗尽；失败不是由队列缺动作或 Python 接口异常造成。每格都是同初态、2 个提示词 × 3 个噪声 seed 的小规模调查。

标准噪声 sigma=1 的结果：零更新 0/6，300 步 0/6。零更新的标准噪声视频示例主要停留在上方，没有完成接近抓取。短程训练组会接近水果、向托盘移动，但出现错误接触和放置失败：两次触发夹爪关节保护、两次触发托盘把手接触力保护，两次用尽 15 秒预算。零更新组未触发保护不代表轨迹合理，其主要问题是根本未完成接近抓取。

较小噪声不能消除这些问题；0.5 倍短程组也出现撞苹果、碰托盘和夹爪越界。不要为取得成功标签而关闭这些保护。

因此，本次支持的结论是：**基础权重直接接上当前关节合同并改变采样噪声，还不能作为脚本专家的替代；少量 SFT 对动作映射有明显作用，但这次 300 步适配没有建立可靠的闭环专家。** 后续应先让 BC 基线在未见初态完成任务，再评估不同噪声生成的完整执行轨迹，并通过仿真成功条件和接触检查筛选；当前采样不得作为成功专家数据使用。

## 文件与复现

实验目录：`experiments/kitchen_platform_v3/vla/apple_noise_probe_20261124/`。

- `train_manifest.json`、`dataset_close/`、`replay_close/`：十条训练源、新视角数据及逐条重放凭据。
- `train_b8_300/checkpoint_000000` / `checkpoint_000300`：零更新/300 步权重、预处理器、合同；合计约 2.4 GB。
- `snapshots/`：未参与训练的固定观测及独立重放报告。
- `zero_update/` / `sft300/`：各 81 个原始/归一化模型 chunk、FK 路径、逐项指标。
- `zero_rollouts/`、`sft300_rollouts/`：sigma=1 的闭环测试；`zero_scaled_rollouts/`、`sft300_scaled_rollouts/`：sigma=0.5/1.5。
- 每条闭环的 `chunks.npz` 保存模型请求结果及对应 frame/noise seed，**包含未执行的 chunk 尾部，不等于实际逐帧执行记录，不可直接当作可精确重放的专家 H5**。`report.json` 和 `rollout.mp4` 用于本次调查，现有专家采集/重放格式不变。
- `comparison.mp4`：同初态、apple 提示词、sigma=1、noise seed=1 的零更新/300 步并排视频，两边都失败。
- `camera_preview.png`、`camera_contact_sheet.png`、`tcp_paths.png`、`analysis.json`、`experiment_summary.json`：视角和指标汇总。

短程训练从基础权重启动的实际命令（输出必须选新目录）：

```bash
bash scripts/kitchen_smolvla.sh train \
  --dataset experiments/kitchen_platform_v3/vla/apple_noise_probe_20261124/dataset_close \
  --output experiments/kitchen_platform_v3/vla/apple_noise_repeat/train_b8_300 \
  --steps 300 --batch-size 8 --num-workers 4 --save-every 300 --save-initial
```

未指定 `--base` 时使用 `lerobot/smolvla_base`，不是旧苹果 SFT；严格复现可用 `--base` 指定上述 revision 的本地 snapshot 路径。`--save-initial` 是本次新增的可选项，保存使用目标数据统计量、但参数尚未更新的对照。

先在学习环境单独开服务，例如零更新组：

```bash
bash scripts/kitchen_smolvla.sh serve \
  --checkpoint experiments/kitchen_platform_v3/vla/apple_noise_probe_20261124/train_b8_300/checkpoint_000000 \
  --device cuda --port 8002
```

另一个终端使用仿真环境固定观测采样；两个进程的环境仍隔离：

```bash
OPENBLAS_NUM_THREADS=1 MUJOCO_GL=egl .venv/bin/python -m integration.kitchen.vla.noise_probe sample \
  --snapshots experiments/kitchen_platform_v3/vla/apple_noise_probe_20261124/snapshots \
  --output experiments/kitchen_platform_v3/vla/apple_noise_repeat/zero_samples \
  --port 8002 --seeds 0 1 2 --scales 0.5 1 1.5
```

闭环采样并渲染（使用固定观测凭据中的 `trajectory` 作为恢复场景来源；重新 reset 到 seed 200000）：

```bash
OPENBLAS_NUM_THREADS=1 MUJOCO_GL=egl .venv/bin/python -m integration.kitchen.vla.noise_probe rollout \
  --trajectory experiments/kitchen_platform_v3/vla/apple50_fast_20261121/collection/attempts/kitchen_expert_v3_L1_apple/sample_50/attempt_01_seed1049/trajectory.h5 \
  --camera-rig integration/kitchen/vla/cameras_apple_close512.json \
  --output experiments/kitchen_platform_v3/vla/apple_noise_repeat/zero_rollouts \
  --port 8002 --seeds 0 1 2 --scales 0.5 1 1.5 --seconds 15 --initial-seed 200000
```

300 步组换 checkpoint 和端口，其他条件保持相同。任何输出目录已经存在都会报错，不覆盖已有结果。

绘图使用系统 Python 的现有 matplotlib（系统 numpy 与用户目录 numpy 不兼容，故加 `-s`，没有安装/升级依赖）：

```bash
python3 -s scripts/analyze_smolvla_noise.py \
  --root experiments/kitchen_platform_v3/vla/apple_noise_probe_20261124
```

实现入口：[noise_probe.py](../../integration/kitchen/vla/noise_probe.py)；噪声控制校验：[sampling.py](../../integration/kitchen/vla/sampling.py)。服务请求不带 `sampling` 字段时继续使用原来默认随机采样，未改变正常推理配置。原理依据为本地上游 `modeling_smolvla.py` 的 `predict_action_chunk(..., noise=...)` / `sample_actions`，以及基础模型原始配置；不是凭 6 维形状猜测控制含义。
