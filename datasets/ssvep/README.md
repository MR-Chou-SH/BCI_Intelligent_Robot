# 三频 SSVEP 脑电数据集

这份数据集记录了受试者注视 7.2、9、12 Hz 三个闪烁目标时的八通道脑电。可用于比较短时间窗解码、跨人泛化、采集质量和上下文辅助早停。版本 `ssvep-20261211-v1` 对应 2026 年 12 月 11 日的归档。

**做三分类实验，先下载下表中的一个 ZIP 即可。** 每份都带 `index.csv`、目标标签和可直接读取的 NumPy 片段。点击文件名即可下载，无需克隆整个代码库。

| 下载 | 范围 | 可直接分类的片段 | 用途 |
|---|---|---:|---|
| [01_Personal_Historical.zip](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/01_Personal_Historical.zip) · 77.1 MB | 项目开发者个人，17 场，4 代流程 | 658 | 复核历史、跨场次分析，含 3 条预检 |
| [02_M114_Six_Participants.zip](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_M114_Six_Participants.zip) · 82.6 MB | M114 六位受试者，36 场 | 1,003 | 跨人实验，另有 77 条质控拒绝记录 |

[完整发布页与连续记录](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/tag/ssvep-20261211-v1) · [SHA-256 校验清单](SHA256SUMS) · [Python 读取示例](#python) · [逐场结果](#sessions)

连续记录按场次分开下载，全部 21 个 ZIP 合计约 689.3 MB。两套主文件共 1,661 条独立片段，连续记录包含这些片段的原始来源，合并时只计一次。公开版保留八通道原始数值、目标、相对样本位置与质控状态，省去主机路径、设备与网络标识、个人身份资料和六人精确采集时间。原始信号按 SDK 数值保存，绝对电压单位、解剖电极位置与参考方式缺少逐场独立标定。

## 先看哪组结果

个人 M37 的固定 500 ms 成绩为 **372/378（98.41%）**。同一解码器在六人数据上的受试者等权均值为 **62.09%**。002、003、005 延长到 1 s 后达到 96.67%–98.33%，004、006、007 仍在 43.89%–48.89%。因此建议同时报告逐人结果与组均值。采集协议与受试者同时变化，跨批差异无法单独归因于设备或个人生理特性。

下表统一给出**命中数 / 计分试次（准确率）**。固定窗口只使用 EEG。M114 采用采集时的 `QC_PASS` 分母，解码器拒判和缺预测都计为未命中。个人历史按可重建、可核对目标的片段计分，早期数据采用回顾性整理口径。

## 个人历史

采集日期采用北京时间。M6 的三个场次跨两天，合计 500 ms 为 75/89（84.27%），1 s 为 86/89（96.63%）。

| 日期 | 批次 | 500 ms | 1 s | 采集说明 |
| --- | --- | ---: | ---: | --- |
| 2026-08-19 | M6 | 49/59（83.05%） | 58/59（98.31%） | M6.1b 与 M6.4 各一场，第二场缺一条可用关联 |
| 2026-08-20 | M6 | 26/30（86.67%） | 28/30（93.33%） | M6 第三场，采用 M6.4 流程，按历史重建结果计分 |
| 2026-09-18 | M13_Golden | 138/146（94.52%） | 144/146（98.63%） | 静态、主动选择、上下文、闭环和伪迹任务混合 |
| 2026-09-26 | M13_Preflight | 1/3（33.33%） | 1/3（33.33%） | 仅作预检，单独列示 |
| 2026-09-27 | M19 | 19/42（45.24%） | 19/42（45.24%） | 以触发完成为零点，名义目标，供时序诊断 |
| 2026-10-06 | M37 | 372/378（98.41%） | 377/378（99.74%） | 6 场 × 63 条，各频率 126 条，个人主参照 |

M6 采用软件刺激事件与样本关联。M13 取软件刺激开始后收到的首个包，三段依次为首采、续采 1、续采 2。M19 使用头部停留触发完成事件，缺少精确的闪烁起点。M37 与 M114 以 PC 收到 Quest 刺激开始应答后选出的 ND8 包首样本为锚。前几批的任务和时间定义不同，各批宜单独分析。

## M114 六人

每人计划 180 条，分 6 场，每场 30 条，每个频率 10 条。目录按 500 ms 成绩从高到低排序，最前面的数字是名次，`subject_003` 等才是稳定的受试者编号。001 为早期未完成采集，归档范围为 002–007。

| 编号 | 通过 / 计划 | 500 ms | 1 s | 复用时需注意 |
| --- | ---: | ---: | ---: | --- |
| 003 | 104/180 | 92/104（88.46%） | 102/104（98.08%） | 前 3 场因 CH6 平坦拒绝 76 条，后 3 场的 90 条均通过。总体准确率须结合覆盖率阅读。 |
| 002 | 180/180 | 154/180（85.56%） | 177/180（98.33%） | 原 CH6 平坦。沿用原有 CH1 代入 CH6 的输入映射，500 ms 原通道结果为 77.22%。 |
| 005 | 180/180 | 152/180（84.44%） | 174/180（96.67%） | 全部通过。第 2 场 500 ms 达到 30/30，后续场次有波动。 |
| 006 | 180/180 | 77/180（42.78%） | 88/180（48.89%） | 全部通过。第 1 场出现通信超时，其后五场 500 ms 仍为 65/150。 |
| 007 | 180/180 | 69/180（38.33%） | 79/180（43.89%） | 六场无系统错误。三频目标响应整体偏弱，延长到 1 s 多命中 10 条。 |
| 004 | 179/180 | 59/179（32.96%） | 80/179（44.69%） | 179 条通过片段的 CH4 与 CH6 高度相关（r > 0.99），一条因通道近乎平坦被拒。 |

六人共完成 1,080 个计划试次，1,003 条通过原始质控（92.87%）。按人等权的 500 ms / 1 s 准确率为 **62.09% / 71.76%**，按全部试次合并则为 **603/1,003（60.12%） / 700/1,003（69.79%）**。003 的通过率较低，因此两种均值有差异。

## 上下文能加快多少

每格给出**命中数 / 计分试次（准确率） · 平均有效 EEG 时长**。FAST 为 `M108_FAST`，ROBUST 为 `DYNAMIC65_ROBUST`，均用原冻结版本。两者都由 EEG 给出类别，Context 与 EEG 判断相符时可以提前停止。衡量 Context 的贡献时，在同一行内比较同一种算法的无先验和正确先验两列。

**正确先验由已知目标构造**，反映理想条件下的离线表现。数据集缺少与这些试次同步、独立预测真实意图的场景先验。下表时间已包含错误和拒判的有效 EEG 消耗，从名义刺激开始算还要加 500 ms，实际设备与网络耗时另计。

| 数据 | 算法 | 无先验 | 正确先验 |
| --- | ---: | ---: | ---: |
| M37 | FAST | 369/378（97.62%） · 354.7 ms | 371/378（98.15%） · 247.3 ms |
| M37 | ROBUST | 378/378（100.00%） · 653.4 ms | 378/378（100.00%） · 239.7 ms |
| 003 | FAST | 94/104（90.38%） · 412.0 ms | 96/104（92.31%） · 324.5 ms |
| 003 | ROBUST | 99/104（95.19%） · 760.0 ms | 100/104（96.15%） · 390.8 ms |
| 002 | FAST | 162/180（90.00%） · 431.7 ms | 166/180（92.22%） · 313.8 ms |
| 002 | ROBUST | 179/180（99.44%） · 825.1 ms | 180/180（100.00%） · 287.9 ms |
| 005 | FAST | 161/180（89.44%） · 408.0 ms | 165/180（91.67%） · 297.4 ms |
| 005 | ROBUST | 177/180（98.33%） · 778.9 ms | 178/180（98.89%） · 303.4 ms |
| 006 | FAST | 76/180（42.22%） · 454.9 ms | 93/180（51.67%） · 371.7 ms |
| 006 | ROBUST | 94/180（52.22%） · 972.1 ms | 143/180（79.44%） · 497.2 ms |
| 007 | FAST | 67/180（37.22%） · 472.2 ms | 95/180（52.78%） · 370.5 ms |
| 007 | ROBUST | 89/180（49.44%） · 976.0 ms | 141/180（78.33%） · 534.6 ms |
| 004 | FAST | 62/179（34.64%） · 439.0 ms | 90/179（50.28%） · 354.6 ms |
| 004 | ROBUST | 99/179（55.31%） · 965.4 ms | 130/179（72.63%） · 521.7 ms |

M37 的 ROBUST 按场次留一回放，每折用其余 315 条拟合。M114 使用 M37 全部 378 条拟合的冻结模型。个人较早的 M6、M13、M19 缺少同口径的这两种 Context 回放，故只列固定窗。

<details>
<summary>当先验指错目标时的准确率</summary>

错向 +1 和 +2 分别把真实槽位加 1 或 2 后对 3 取余。与正确先验使用同一批 EEG。例如 007 的 ROBUST 在正确先验下达到 78.33%，错误先验下分别为 22.22% 和 22.78%。

| 数据 | FAST +1 | FAST +2 | ROBUST +1 | ROBUST +2 |
| --- | ---: | ---: | ---: | ---: |
| M37 | 83.86% | 85.19% | 89.15% | 90.48% |
| 003 | 67.31% | 74.04% | 73.08% | 79.81% |
| 002 | 67.78% | 71.67% | 80.00% | 79.44% |
| 005 | 70.00% | 72.22% | 77.78% | 78.33% |
| 006 | 33.89% | 32.78% | 27.22% | 26.67% |
| 007 | 25.00% | 27.22% | 22.22% | 22.78% |
| 004 | 29.05% | 27.37% | 27.37% | 29.05% |

</details>

<a id="sessions"></a>
## 逐场结果

个人场次按同一协议内的采集先后编号。M6 第二场有一条刺激关联无效，第三场保留过关联告警。M13 续采沿用各段真实独立记录。M19 共有 43 次启动，其中一次人工暂停，42 条形成完整片段。M37 曾有两次等待触发超时，表中计入最终完成的 378 条。

| 采集日 | 个人场次 | 500 ms | 1 s | FAST 正确先验 | ROBUST 正确先验 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-08-19 | M6 · S01 | 23/30（76.67%） | 30/30（100.00%） | — | — |
| 2026-08-19 | M6 · S02 | 26/29（89.66%） | 28/29（96.55%） | — | — |
| 2026-08-20 | M6 · S03 | 26/30（86.67%） | 28/30（93.33%） | — | — |
| 2026-09-18 | M13_Golden · S01 | 67/68（98.53%） | 66/68（97.06%） | — | — |
| 2026-09-18 | M13_Golden · S02 | 40/45（88.89%） | 45/45（100.00%） | — | — |
| 2026-09-18 | M13_Golden · S03 | 31/33（93.94%） | 33/33（100.00%） | — | — |
| 2026-09-26 | M13_Preflight · S01 | 1/3（33.33%） | 1/3（33.33%） | — | — |
| 2026-09-27 | M19 · S01 | 5/15（33.33%） | 5/15（33.33%） | — | — |
| 2026-09-27 | M19 · S02 | 3/9（33.33%） | 3/9（33.33%） | — | — |
| 2026-09-27 | M19 · S03 | 3/9（33.33%） | 3/9（33.33%） | — | — |
| 2026-09-27 | M19 · S04 | 8/9（88.89%） | 8/9（88.89%） | — | — |
| 2026-10-06 | M37 · S01 | 61/63（96.83%） | 63/63（100.00%） | 62/63（98.41%） | 63/63（100.00%） |
| 2026-10-06 | M37 · S02 | 62/63（98.41%） | 63/63（100.00%） | 63/63（100.00%） | 63/63（100.00%） |
| 2026-10-06 | M37 · S03 | 62/63（98.41%） | 63/63（100.00%） | 63/63（100.00%） | 63/63（100.00%） |
| 2026-10-06 | M37 · S04 | 61/63（96.83%） | 63/63（100.00%） | 60/63（95.24%） | 63/63（100.00%） |
| 2026-10-06 | M37 · S05 | 63/63（100.00%） | 62/63（98.41%） | 63/63（100.00%） | 63/63（100.00%） |
| 2026-10-06 | M37 · S06 | 63/63（100.00%） | 63/63（100.00%） | 60/63（95.24%） | 63/63（100.00%） |

M114 每格为该场的 **500 ms 命中数 / 原质控通过数**。003 的第 2 场没有通过试次，故准确率无定义。

| 编号 | 第 1 场 | 第 2 场 | 第 3 场 | 第 4 场 | 第 5 场 | 第 6 场 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 003 | 3/3（100.00%） | — | 7/11（63.64%） | 29/30（96.67%） | 26/30（86.67%） | 27/30（90.00%） |
| 002 | 29/30（96.67%） | 29/30（96.67%） | 23/30（76.67%） | 25/30（83.33%） | 24/30（80.00%） | 24/30（80.00%） |
| 005 | 26/30（86.67%） | 30/30（100.00%） | 25/30（83.33%） | 23/30（76.67%） | 23/30（76.67%） | 25/30（83.33%） |
| 006 | 12/30（40.00%） | 14/30（46.67%） | 17/30（56.67%） | 15/30（50.00%） | 9/30（30.00%） | 10/30（33.33%） |
| 007 | 10/30（33.33%） | 12/30（40.00%） | 13/30（43.33%） | 14/30（46.67%） | 10/30（33.33%） | 10/30（33.33%） |
| 004 | 12/29（41.38%） | 11/30（36.67%） | 9/30（30.00%） | 11/30（36.67%） | 7/30（23.33%） | 9/30（30.00%） |

## 目录与时间窗

将各 ZIP 解压到同一个空目录。先打开任一组的 `index.csv`。其中 `file` 和 `stream` 都是相对这个解压根目录的路径。只下载主文件时可以直接使用 `file`。

```text
01_Personal_Historical/
  index.csv
  2026-10-06_M37_FORMAL/session_001/
    epochs/trial_001.npz
    continuous_stream.npz
02_M114_Six_Participants/
  index.csv
  01_subject_003/session_001/
    epochs/trial_001.npz
    continuous_stream.npz
```

| 字段 | 含义 |
|---|---|
| `subject / batch / session / trial` | 四列合起来定位一次采集。P 表示同一位个人历史采集者。个人 trial 按保留片段先后编号，M114 按原计划编号。将受试者编号按字符串读取以保留前导零。 |
| `target_slot / frequency_hz` | 标签 0、1、2 分别对应 7.2、9、12 Hz。 |
| `qc / attempt` | 个人为 HISTORICAL。M114 的 QC_PASS 直接提供片段，QC_REJECTED 的 file 与预测留空，可按区间检查连续流。attempt 表示得到最终结局的尝试序号。 |
| `sample_start / sample_stop` | 同场连续流内的样本区间，零起点、左闭右开。`samples[:, start:stop]` 可重建该片段。 |
| `sample_rate_hz / onset_index / sample_count` | 1,000 Hz，片段内名义起点为 500。个人每条 4,500 点，六人每条 3,000 点。 |
| `channel_map` | 按 SDK 顺序的零起点输入通道索引。通常是 `[2,3,4,5,7]`，002 为 `[2,3,4,0,7]`。原始八行数据维持 SDK 顺序。 |
| `fbcca500 / fbcca1000` | 既有固定窗模型的预测类别，供核对成绩。目标、模型预测、名次和既有分组均应排除在 EEG 输入特征之外。 |
| `cohort` | 历史用途。M37 的 DEV 与 CONSUMED_SEALED_CONFIRM 均已使用。M114 的 dev 为 002/003/005，transfer 为 004/006/007，属于回顾性迁移比较。 |

<a id="python"></a>
## Python 读取示例

将脚本放在六人主 ZIP 所在目录并从该目录运行，依赖 Python 3 和 NumPy，无需解压。示例按人复核已有预测，并从第一条通过的片段取出解码所需的 5 路 × 500 点。

```python
import csv
import io
from zipfile import ZipFile
import numpy as np

archive = "02_M114_Six_Participants.zip"
with ZipFile(archive) as z:
    with z.open("02_M114_Six_Participants/index.csv") as raw:
        index = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        rows = [r for r in csv.DictReader(index) if r["file"]]
    r = rows[0]
    first_epoch = io.BytesIO(z.read(r["file"]))

for subject in sorted({r["subject"] for r in rows}):
    group = [r for r in rows if r["subject"] == subject]
    hits = sum(int(r["fbcca500"]) == int(r["target_slot"]) for r in group)
    print(subject, hits, len(group), f"{hits / len(group):.2%}")

with np.load(first_epoch, allow_pickle=False) as epoch:
    samples = epoch["samples"]
    channels = [int(i) for i in r["channel_map"].split(",")]
    start = int(epoch["onset_index"]) + 500
    window = samples[channels, start:start + 500]
    label = int(epoch["target_slot"])
assert window.shape == (5, 500)
assert label == int(r["target_slot"])
```

片段内 `samples` 的维度为通道 × 采样点。`channel_ids` 依次为 ND8_CH_0 至 ND8_CH_7。`target_frequency_hz` 记录名义目标频率。固定 500 ms 使用 `[:, 1000:1500]`，1 s 使用 `[:, 1000:2000]`。基线先裁窗再按通道去均值，采用 3 个谐波、6–90 / 14–90 / 22–90 Hz 三个通带，按 `b**(-1.25) + 0.25` 对各子带相关系数作线性加权，b 从 1 起。[对应 FBCCA 实现](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/blob/756dd570c59837262dd3cca7ace406b627b670ef/eeg/decoder/fbcca.py)

个人跨场实验可按 session 留出。跨人评估将同一受试者的所有场次放在同一折，训练与调参只用训练人。一个片段的不同时间窗、连续流中的原始区间和不同先验回放均共享一次采集，避免把它们分进训练和测试两侧。

## 连续记录下载

连续流按每场一个 `continuous_stream.npz` 保存。`samples` 为 8 × N，`packet_start` 给出每包首样本索引，`segment_id` 表示连接段，`receive_offset_ms` 为段内相对接收时间，`sdk_delta_ms` 为相邻 SDK 包的时间戳差，`continuity_flag` 标记原始连续性告警。分段首包及时间域切换处可出现 NaN。每包通常为 200 点。跨段时软件样本号可以接续，物理采样可能有间断。软件刺激起点与屏幕实际亮度尚未共钟标定。

- 早期采集  [M6 三场](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/01_streams_M6.zip) · [M13 Golden S01–02](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/01_streams_M13_A.zip) · [M13 Golden S03 与预检](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/01_streams_M13_B_and_preflight.zip) · [M19 四场](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/01_streams_M19.zip)
- M37  [S01-02](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/01_streams_M37_S01-02.zip) · [S03-04](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/01_streams_M37_S03-04.zip) · [S05-06](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/01_streams_M37_S05-06.zip)

| M114 编号 | 前 3 场 | 后 3 场 |
| --- | ---: | ---: |
| 002 | [S01-03](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_002_S01-03.zip) | [S04-06](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_002_S04-06.zip) |
| 003 | [S01-03](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_003_S01-03.zip) | [S04-06](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_003_S04-06.zip) |
| 004 | [S01-03](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_004_S01-03.zip) | [S04-06](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_004_S04-06.zip) |
| 005 | [S01-03](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_005_S01-03.zip) | [S04-06](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_005_S04-06.zip) |
| 006 | [S01-03](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_006_S01-03.zip) | [S04-06](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_006_S04-06.zip) |
| 007 | [S01-03](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_007_S01-03.zip) | [S04-06](https://github.com/MR-Chou-SH/BCI_Intelligent_Robot/releases/download/ssvep-20261211-v1/02_streams_007_S04-06.zip) |
