# 厨房 D09 长任务采集耗时实测

2026-11-10 已完成[提高限速的实际对照测试](2026-11-10-kitchen-raised-speed-limits.md)：只提高限速收益较小；保留香蕉原配置、加快右臂及送餐时序的实验版本在两个初态通过，完整动作约 300 秒、完整采集约 49 秒。全局提速出现失败，默认配置未变。

后续优化已将同一长任务的单条采集降至一分钟内，见[一分钟采集优化记录](2026-11-09-kitchen-under-one-minute.md)。下文保留优化前的计时、分析和视频作为对照。

优化后的视频：[原速完整版本（6 分 6.76 秒）](../../experiments/kitchen_platform_v3/collections/under60_20261109/videos/D09_optimized_full_1x.mp4)、[4 倍速预览（1 分 31.72 秒）](../../experiments/kitchen_platform_v3/collections/under60_20261109/videos/D09_optimized_4x.mp4)。关于单条 10 秒和批量吞吐的可行性，见优化记录中的最新物理步计时分析。

实际动作压到 90 秒的核算见[实际动作时长分析](2026-11-09-kitchen-under-one-minute.md#实际动作能否压到九十秒)：保留当前路径和限速，忽略等待及加减速的乐观下界仍约 167 秒，需要缩短路径或调整速度约束；4 倍速视频不代表已实现 90 秒任务执行。

2026-11-09 在当前 Linux 工作区实测 D09 香蕉与热狗任务：清洗水果、加热主食、装盘、双臂送餐。默认 `standard` 档采集合格数据一条用 **146.50 秒**，`faster` 档用 **101.99 秒**，均包含完整独立重放验收。此次同初态对照中，`faster` 减少 44.51 秒，耗时降低约 30.38%。

D09 包含当前目录中最长的语义流程。本次选择其中一个食物组合和 seed，每档各运行一次；这些数值不能作为所有组合、随机初态、失败重试或机器负载下的最大耗时。当前机器上该用例没有复现 8 分钟一条。

## 测量条件

- 分支 `feature/kitchen-linux-task-collection`，HEAD `89768588655a6abda722af2db38113ef37611198`。开始时已有 README 和 Linux 环境说明的修改，均保留；本次未修改规划器、控制器或采集实现。
- CPU 为 AMD Ryzen 5 9600X，12 个逻辑 CPU；Python 3.12.12，使用项目 `.venv` 和 `robot_arm/requirements-kitchen-research.txt` 锁定依赖。
- 用例 `kitchen_expert_v3:D09:banana:hotdog`，`research` 初态，seed 0，`jobs=1`，预算 600 秒。先跑 `standard`，结束后再跑 `faster`；未控制其他后台 CPU 负载。
- 使用 `scripts/collect_kitchen_experts.sh`，其 BLAS 和 OpenMP 线程数均为 1。无图像、无诊断录制、无 profiler；保留原有执行检查和独立重放验收，仅使用 CPU 仿真。

## 实际等待时间

| 阶段 | standard | faster |
| --- | ---: | ---: |
| 单条采集总耗时 | **146.503 秒** | **101.993 秒** |
| 任务执行 | 103.740 秒 | 71.394 秒 |
| 独立重放验收 | 41.986 秒 | 29.908 秒 |
| 初始化、准备、封存、标注等其余时间 | 0.777 秒 | 0.691 秒 |
| 其中执行阶段的 step API | 75.116 秒 | 52.121 秒 |
| 其中执行阶段的 API 外计算 | 7.355 秒 | 6.376 秒 |

总耗时取自 `report.json` 的 `wall_seconds`：包含模型初始化、场景准备、录制启动、执行、封存、重放、标注及产物整理，不含 Python 模块导入、批量计划与启动器开销。最后两行是执行阶段的子项，不应再次加到总耗时；API 外计算包含 IK、几何等本地计算，不能等同于纯规划时间。

两档均约 70% 时间用于执行，29% 用于重放。`faster` 仍需约 102 秒完成一条，因此现有速度档尚未达到几秒一条。仅消除 API 外计算，也不足以实现这个目标。

## 仿真轨迹时长

| 动作阶段 | standard | faster |
| --- | ---: | ---: |
| L2 清洗香蕉并装盘 | 113.68 秒 | 113.68 秒 |
| R1 主食放入炉内并关门 | 105.76 秒 | 59.44 秒 |
| R4 启动加热、等待并开门 | 97.68 秒 | 63.00 秒 |
| R2 取餐装盘并关门 | 158.84 秒 | 83.68 秒 |
| B1 双臂送餐 | 58.96 秒 | 59.00 秒 |
| 阶段间过渡 | 5.12 秒 | 4.52 秒 |
| 整段仿真时长 | **540.04 秒** | **383.32 秒** |

这些是轨迹中的仿真时间，不是等待采集完成的实际时间。阶段时长来自 H5 的 `segments_json`；过渡时间为整段时长减去各技能时长。该对照中缩短的轨迹主要来自右臂主食流程，香蕉和双臂送餐段基本不变。按 500 Hz，执行分别推进 270020 和 191660 个物理子步，独立重放再推进一遍。

## 验收与证据

两条均为 `QUALIFIED_EXPERT`，执行与重放任务成功，重放结果为 `CONTROL_RESIMULATION_PASS`，最大 qpos 和 qvel 误差均为 0。已逐元素核对两条轨迹的 `initial/integration_state`、`initial/qfrc_bias`，并比较初始控制器和设备状态，全部相同；采集源码身份相同，轨迹和标注的 SHA-256 与报告一致。

证据目录为 `experiments/kitchen_platform_v3/collections/long_task_timing_20261109/`，生成物由 Git 忽略并保留在本机：

- [comparison.json](../../experiments/kitchen_platform_v3/collections/long_task_timing_20261109/comparison.json)：条件、分项计时、阶段时长、初态对照、产物哈希。
- [standard 报告](../../experiments/kitchen_platform_v3/collections/long_task_timing_20261109/standard/kitchen_expert_v3_D09_banana_hotdog_seed0/report.json) 和 [faster 报告](../../experiments/kitchen_platform_v3/collections/long_task_timing_20261109/faster/kitchen_expert_v3_D09_banana_hotdog_seed0/report.json)：原始采集结果，各目录同时保留 `trajectory.h5` 和 `annotations.json`。
- `measurement_plan.json`、`standard.log`、`faster.log`：测量基线和完整运行输出。

## 规划速度与完整采集耗时

`standard` 和 `faster` 使用相同任务链与 IK 实现；`faster` 是运动时序档。普通空载和携带阶段的通用目标速度系数分别为 1.4 和 1.25，右臂另有按关节、平移、旋转速率统一计时及接近抓取合并路径；主食闭爪目标增量从每帧 0.4 mm 提高到 0.8 mm，连续轨迹批次从 8 个目标提高到 25 个。接触阶段没有统一套用倍率，开门和空夹爪有单独的时序优化。香蕉整段水果技能强制保留 standard，双臂送餐也不因该档位改用更快策略。500 Hz 物理、25 Hz 动作/状态记录与最终成功判定不变。

进一步对同一 D09 faster、seed 0 做进程内函数计时。完整采集用 102.45 秒，任务与重放通过，qpos/qvel 重放误差均为 0；初始物理状态、动作时间戳和目标、状态时间戳及 qpos/qvel/任务标记数组均与原无计时轨迹逐元素相同。计时包装器只在诊断进程中生效，没有修改生产源码。

| 计时项 | 调用次数 | 时间 |
| --- | ---: | ---: |
| 执行中的 IK 求解 | 2901 | 2.06 秒 |
| 执行中的原生 `mj_step` | 191660 | 22.32 秒 |
| 重放中的原生 `mj_step` | 191660 | 21.47 秒 |
| 执行中的接触合同激活 `activate` | 2557 | 9.53 秒 |
| 执行中的接触检查 `_contact_checks` | 5539 | 11.26 秒 |

这些是独立包装器的包含子调用时间，不是可直接相加的完整分区；初始化的 500 个物理步另计。正常吞吐仍以此前无计时的 101.99 秒为基线。证据与可复现计时脚本保存在 [timed_call_summary.json](../../experiments/kitchen_platform_v3/collections/long_task_profile_20261109/timed_call_summary.json) 和 [measure_calls.py](../../experiments/kitchen_platform_v3/collections/long_task_profile_20261109/measure_calls.py)。先前 cProfile 报告有 29 项累计时间/调用计数异常，原始证据保留并由 `profile_caveat.json` 标记，定量结论采用独立计时复核结果。

本次纯 IK 已是约 2 秒。完整长任务要达到 10 秒以内，需要处理物理推进、执行调度、接触处理和验收，而不能只换 IK 或增大轨迹发送批次；当前执行与重放的原生物理计算合计约 43.79 秒，已超过该目标。优先优化候选是缓存同模型下重复构造的静态几何配对、分离必需反馈与已禁用的中间拒绝判据，以及减少 500 Hz 循环中的 Python 对象构造；任何改动仍需复核任务成功和轨迹/重放一致性。上述优化尚未实施，不能把候选耗时直接当成可节省时间。

批量吞吐与单条完成时间应分别验收。以当前 101.99 秒/条为假设，4 个工作进程完全线性扩展的平均产出间隔也约为 25.5 秒，首次合格样本仍需完成执行和重放；这是理想估算，未测并发。GPU 视频渲染不会改变当前 CPU `mujoco.mj_step` 采集路径。若进一步评估 GPU 物理，应单独验证 MuJoCo Warp/MJX-Warp 的模型、接触反馈、控制和重放适配，不能只打开一个渲染开关。官方说明区分了 MJX-Warp 与 MJX-JAX，后者尤其面向大量场景并行，单场景可能比 CPU 慢；因此也不能把更换后端视为单条秒级承诺。参见 [MuJoCo 官方 MJX 说明](https://mujoco.readthedocs.io/en/stable/mjx.html)。

## 轨迹视频

原始数据是各采集目录中的 `trajectory.h5`。以下视频从同一 H5 的已记录状态渲染，使用现有 RTX 5060 Ti、`v3_front` 视角、960×540、25 fps、H.264 编码：

| 视频 | 播放时长 |
| --- | ---: |
| [faster 完整原速](../../experiments/kitchen_platform_v3/collections/long_task_timing_20261109/videos/D09_faster_full_1x.mp4) | 6 分 23.32 秒 |
| [faster 完整 4 倍速预览](../../experiments/kitchen_platform_v3/collections/long_task_timing_20261109/videos/D09_faster_4x.mp4) | 1 分 35.84 秒 |
| [standard 完整 4 倍速预览](../../experiments/kitchen_platform_v3/collections/long_task_timing_20261109/videos/D09_standard_4x.mp4) | 2 分 15.04 秒 |

原速按仿真时间播放，因此视频长度与实际采集等待时间不同。三份视频均通过完整解码检查，帧数和时长与各自 `.video.json` 一致，源 H5 哈希与原采集报告一致；另抽查 faster 原速视频的 60、180、383 秒画面。视频及 `videos/index.json` 均保留在本机，不提交 Git。这些视频用于观看轨迹，不是采集时的相机图像或新的动力学验收。

## 复现命令

在已部署环境的仓库根目录执行以下命令，会顺序采集两条，并保存到新的时间戳目录。复现需使用相同源码与依赖；实际耗时会随机器负载变化。

```bash
RUN_DIR="experiments/kitchen_platform_v3/collections/long_task_timing_$(date +%Y%m%dT%H%M%S)"
mkdir -p "$RUN_DIR"
for motion in standard faster; do
  bash scripts/collect_kitchen_experts.sh run \
    --output "$RUN_DIR/$motion" \
    --case-ids kitchen_expert_v3:D09:banana:hotdog \
    --seeds 0 --profile research --motion-profile "$motion" \
    --jobs 1 --case-timeout 600 > "$RUN_DIR/$motion.log" 2>&1
done
```
