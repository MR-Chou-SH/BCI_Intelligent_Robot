# EEG / SSVEP 展示入口

这是 BCI Intelligent Robot 项目中脑电模块的精简展示入口，供项目网站和组内介绍使用。这里只保留三类内容：

1. 三频 SSVEP 脑电数据集
2. 两个冻结 Context 解码器和固定 FBCCA baseline
3. 一段脑电系统演示视频

本目录不包含项目从零开发以来的历史实验目录。完整历史仍保留在仓库原有位置，数据集使用独立 Release 管理。

## 项目简介

系统使用 Quest 3 呈现 7.2、9、12 Hz 三个 SSVEP 闪烁目标，ND8 采集八通道脑电。EEG 模块先用固定 FBCCA 或动态 Context 解码器识别用户选择。Context 只用于辅助提前停止，最终类别仍由 EEG 候选决定。

当前展示版本的主要冻结算法如下：

| 名称 | 作用 | 版本入口 |
| --- | --- | --- |
| 固定 500 ms FBCCA | EEG-only baseline | [fbcca_baseline.py](algorithms/fbcca_baseline.py) |
| M108_FAST | 优先缩短有效 EEG 时间的 Context 解码器 | [context_predict_raw.py](algorithms/context_predict_raw.py) 与 [FAST.json](algorithms/FAST.json) |
| DYNAMIC65_ROBUST | 优先保持准确率的 Context 解码器 | [context_predict_raw.py](algorithms/context_predict_raw.py) 与 [ROBUST.json](algorithms/ROBUST.json) |

cca.py 是 FBCCA baseline 使用的 CCA 核心实现。context_decoder.py 是两个 Context 解码器共享的冻结决策逻辑。

## 1. 脑电数据集

- [数据集中文说明](../../datasets/ssvep/README.md)
- [GitHub Release 下载页](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/tag/ssvep-20261211-v1)
- [个人历史数据 ZIP](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/01_Personal_Historical.zip)
- [M114 六人数据 ZIP](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_M114_Six_Participants.zip)

数据集包含：

- 个人历史 17 场，658 条可复核片段
- M114 六位受试者 36 场，1,003 条原始 QC_PASS 片段
- 对应的连续脑电记录
- index.csv、目标标签、通道映射、采样位置和已封存 baseline 预测

个人 M37 正式批次的固定 500 ms FBCCA 结果为 **372/378，98.41%**。M114 六人的固定 500 ms 结果按受试者等权为 **62.09%**，按全部 QC_PASS 试次合并为 **603/1,003，60.12%**。六人的个体差异和逐场成绩见数据集 README。

## 2. 固定算法和 baseline

### 固定 FBCCA baseline

固定 baseline 使用 500 ms 有效 EEG，三频目标为 7.2、9、12 Hz，采用三谐波滤波器组和固定权重。核心代码位于 [fbcca_baseline.py](algorithms/fbcca_baseline.py)，CCA 计算位于 [cca.py](algorithms/cca.py)。

### M108_FAST

FAST 使用原冻结的 PREFIX_MEAN_Q 快路径，在 EEG 候选与 Context 槽位一致且满足门槛时提前停止。冻结配置见 [FAST.json](algorithms/FAST.json)。

### DYNAMIC65_ROBUST

ROBUST 使用原冻结的 DYNAMIC_65 风险模型和 0.65 门槛，优先保持准确率。冻结配置见 [ROBUST.json](algorithms/ROBUST.json)。

两个 Context 解码器的离线入口是 [context_predict_raw.py](algorithms/context_predict_raw.py)。原始冻结报告和完整审计材料见：

- [冻结算法清单](../../research_analysis/M114_FREEZE_AND_COLLECTION_UPGRADE/FROZEN_ALGORITHM_MANIFEST.md)
- [M114 三人开发与低响应迁移报告](../../research_analysis/m114_three_subject_transfer_20261121/run01/FINAL_REPORT.md)

这里的 algorithms 目录是供网站阅读的冻结源码快照。完整可运行入口还依赖原始 run01 目录中的 prepare.py、冻结输入清单和封存模型，因此复现命令应在原始 run01 目录执行。

原始离线入口示例：

~~~powershell
python -B predict_raw.py FAST <epoch.npz> --q-slot 0
python -B predict_raw.py ROBUST <epoch.npz> --q-slot 0
~~~

省略 q-slot 时表示 Neutral 条件。q-slot 是离线回放中的 Context 条件，不能替代真实场景中独立获取的用户意图。

### 已封存结果参照

| 数据 | 方法 | 正确 Context 准确率 | 平均有效 EEG 时间 |
| --- | --- | ---: | ---: |
| M37 个人正式批次 | 固定 500 ms FBCCA | 98.41% | 500.0 ms |
| M37 个人正式批次 | M108_FAST | 98.15% | 247.3 ms |
| M37 个人正式批次 | DYNAMIC65_ROBUST | 100.00% | 239.7 ms |
| M114 002、003、005 开发组 | 固定 500 ms FBCCA | 86.15% | 500.0 ms |
| M114 002、003、005 开发组 | M108_FAST | 92.07% | 311.9 ms |
| M114 002、003、005 开发组 | DYNAMIC65_ROBUST | 98.35% | 327.4 ms |

Context 结果是已知正确槽位的离线回放结果。当前数据没有与每个试次同步、独立预测的真实场景意图，因此这些数字用于算法比较，不能直接解释成真实场景先验下的在线收益。

## 3. 脑电演示视频

- [GitHub Release 中的 demo_v2.mp4](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/eeg-showcase-v1/demo_v2.mp4)
- 本地原始文件：C:\Users\zsh21\Desktop\脑电项目随记\演示视频\demo_v2.mp4

视频展示脑电采集、SSVEP 目标选择和解码流程。它用于展示 EEG 模块，不代表已经完成同步的 EEG、VLA 和实体机械臂全链路验证。

## 给项目网站使用的一段简介

> We develop a three-class SSVEP EEG interface for BCI Intelligent Robot. The module uses an 8-channel ND8 headset and 7.2 / 9 / 12 Hz visual targets. We provide a fixed 500 ms FBCCA baseline, two frozen context-aware decoders that reduce effective EEG decision time, a public multi-session dataset, and an offline demonstration video. The current results cover offline EEG replay and software integration. Real synchronized EEG–VLA–robot closed-loop validation remains future work.

项目主页：[MR-Chou-SH/BCI_Intelligent_Robot](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot)
