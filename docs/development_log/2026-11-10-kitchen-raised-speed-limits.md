# 厨房提高运动限速对照实验

提高软件限速可以缩短动作和采集时间，但本轮没有达到 90 秒完整动作。仅将限速翻倍，D09 香蕉＋热狗 seed 0 从 366.76 秒降到 354.44 秒；同时加快空载和携带时序后，部分初态出现香蕉抓取或姿态失败。保留香蕉原配置、加快右臂和送餐时序的实验版本，在 seed 0/1 均通过任务验收及零误差独立重放，动作约 300 秒，完整采集约 49 秒。

所有改动都在独立实验源码副本中。主工作区的规划器、控制器和默认配置保持本轮开始时的状态，未安装依赖、修改资产、切换分支或操作硬件。

## 条件与改动范围

- 日期：2026-11-10；分支 `feature/kitchen-linux-task-collection`，HEAD `89768588655a6abda722af2db38113ef37611198`，保留此前未提交改动。
- 本机 Ryzen 5 9600X，已有 `.venv`，单进程逐组执行，BLAS/OpenMP 均为 1 线程，不渲染图像。
- 用例 `kitchen_expert_v3:D09:banana:hotdog`，`research` 初态，实验入口采用 `faster`。
- 物理保持 500 Hz，动作和状态保持 25 Hz。资产、质量和成功判据、夹爪速度、抓取/释放/设备接触阶段的规划速度、清洗/加热及稳定等待均未修改。
- 每个实验副本保存实际源码、修改补丁和配置；采集计划及 H5 继续使用其源码身份校验。失败尝试保留小型状态轨迹，未启用大量逐物理步诊断记录。

| 配置 | 关节命令限速 | 末端命令限速 | 规划时序 |
| --- | ---: | ---: | --- |
| baseline | 0.7 rad/s | 0.12 m/s | 当前稳定版本 |
| limits2 | 1.4 rad/s | 0.24 m/s | 原样 |
| cruise15 | 1.05 rad/s | 0.18 m/s | 空载/携带请求速度为原来的 1.5 倍 |
| cruise2 | 1.4 rad/s | 0.24 m/s | 空载/携带请求速度为原来的 2 倍 |
| right2 | 左 0.7、右 1.4 rad/s | 左 0.12、右 0.24 m/s | 保留香蕉 standard 时序，右臂及双臂送餐空载/携带请求速度提高到 2 倍 |

`cruise15`/`cruise2` 的时序倍率也作用于香蕉 standard 路径的空载和携带段；这是对原香蕉保护策略的实验性放宽。`right2` 恢复该策略及左臂原限速。送餐涉及两臂，实际速度仍受两臂各自限速约束。上述倍率表示规划请求速度，不表示整条任务耗时按相同比例缩短。

当前分支原先关闭的中间接触拒绝开关保持原状态；PASS 指当前任务结果判据及重放通过，不能解释为全程无碰撞或真机安全验证。

## 同初态 seed 0 对照

完整采集耗时包括解释器与进程启动、规划、物理执行、保存、独立重放及标注。

| 配置 | 完整动作时长 | 完整采集耗时 | 结果 |
| --- | ---: | ---: | --- |
| baseline | 366.76 秒 | 58.89 秒 | 通过 |
| limits2 | 354.44 秒 | 57.04 秒 | 通过 |
| cruise15 | 295.32 秒 | 48.79 秒 | 通过，但 seed 1 失败 |
| cruise2 | 未完成 | 不计完成耗时 | 清洗后香蕉重新抓取失败 |
| right2 | 301.16 秒 | 49.83 秒 | 通过，seed 1 也通过 |

只提高限速时，多数路径仍按原规划时序运行，收益有限。`right2` 相对同初态基线，动作时长减少 **17.89%**，完整采集耗时减少 **15.38%**。

`cruise2` 在已执行约 88.08 秒仿真动作时终止，错误为 `NO_30MM_LIFT: banana`：清洗后重新抓取时，物体未达到要求的 30 mm 抬升高度。其 9.58 秒现实耗时只代表失败提前结束，不能算作成功采集耗时。

## 初态复核

| 配置 | seed | 动作时长 | 完整采集耗时 | 结果 |
| --- | ---: | ---: | ---: | --- |
| cruise15 | 1 | 未完成 | 不计完成耗时 | 香蕉装盘方向未达标 |
| cruise15 | 2 | 292.96 秒 | 46.83 秒 | 通过 |
| right2 | 1 | 299.64 秒 | 49.28 秒 | 通过 |

`cruise15` 在本轮三个初态中通过两个；seed 1 在约 66.92 秒仿真时终止，错误 `BANANA_TRAY_ALIGNMENT_NOT_REACHED`。测得香蕉长轴在托盘 Y 方向的绝对投影约 0.922，低于原判据 0.95。没有放宽验收阈值来将该尝试转成成功。

`right2` 的两个初态均为 `QUALIFIED_EXPERT`、`CONTROL_RESIMULATION_PASS`，qpos/qvel 重放最大误差均为 0。这里只验证两个 D09 初态，不能据此宣称全任务目录稳定。

## 耗时仍在哪里

| 阶段 | baseline seed 0 | right2 seed 0 |
| --- | ---: | ---: |
| L2 清洗香蕉并装盘 | 113.68 秒 | 113.68 秒 |
| R1 主食入炉并关门 | 59.44 秒 | 44.28 秒 |
| R4 加热后开门 | 63.00 秒 | 50.20 秒 |
| R2 出炉装盘并关门 | 83.68 秒 | 57.84 秒 |
| B1 双臂送餐 | 42.44 秒 | 30.64 秒 |

表中不含阶段间让位动作，总时长以上方完整轨迹为准。香蕉阶段单独就超过 90 秒；当前保留它能避开已观察到的加速失稳，却无法实现 90 秒整条任务。继续逼近该目标需要改进香蕉抓持和转向、缩短路径及逐点停顿，再评估各接触阶段的时序，而不是继续统一提高速度倍率。

## 验证与产物

本轮共 8 次原生仿真尝试，6 次通过、2 次按原检查失败，全部记录保留。

- 重跑基线的全部 H5 数值数据集与 2026-11-09 最终 seed 0 逐元素一致。
- 所有有对应基线的 seed 0/1 实验初始积分状态均相同。seed 2 未做同初态基线性能对照。
- `right2` seed 0/1 的完整 L2 阶段动作与状态均与各自旧基线逐元素一致。
- 所有通过尝试的独立重放误差均为 0；采样频率、模型源码身份和本轮主工作区源码未变均已核对。

实验根目录为 [raised_limits_20261110](../../experiments/kitchen_platform_v3/collections/raised_limits_20261110)，由 Git 忽略，仅保存在本机。

- [最终核对结果](../../experiments/kitchen_platform_v3/collections/raised_limits_20261110/final_audit.json)
- [构建实验副本脚本](../../experiments/kitchen_platform_v3/collections/raised_limits_20261110/build_variants.py)、[顺序计时脚本](../../experiments/kitchen_platform_v3/collections/raised_limits_20261110/run_variants.py)、[数据核对脚本](../../experiments/kitchen_platform_v3/collections/raised_limits_20261110/audit_results.py)
- [right2 配置](../../experiments/kitchen_platform_v3/collections/raised_limits_20261110/right2/configuration.json)、[源码补丁](../../experiments/kitchen_platform_v3/collections/raised_limits_20261110/right2/experiment.patch)
- [right2 seed 0 轨迹](../../experiments/kitchen_platform_v3/collections/raised_limits_20261110/right2/source/experiments/kitchen_platform_v3/seed0/kitchen_expert_v3_D09_banana_hotdog_seed0/trajectory.h5)、[计时与验收报告](../../experiments/kitchen_platform_v3/collections/raised_limits_20261110/right2/seed0_measurement.json)
- [right2 seed 1 计时与验收报告](../../experiments/kitchen_platform_v3/collections/raised_limits_20261110/right2/seed1_measurement.json)

在仓库根目录可用下列命令对已有实验副本新增 seed 3 测试；已有输出会被拒绝覆盖：

```bash
.venv/bin/python experiments/kitchen_platform_v3/collections/raised_limits_20261110/run_variants.py right2 --seed 3
```

该脚本自动使用 `right2/source` 中的实验源码。主工作区常规采集命令仍使用原来的限速与 `faster` 定义。实验轨迹的动力学重放也需要对应源码副本；不要关闭身份校验来用默认控制器重放。
