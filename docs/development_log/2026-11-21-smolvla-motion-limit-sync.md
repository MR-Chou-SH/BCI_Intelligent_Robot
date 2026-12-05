# SmolVLA 执行限速同步（4× 采集数据）

2026-11-21。`--postprocess adaptive`（含 `--direct-fast`）的示范在**私有控制器 4× 放宽限速**下录制：关节 2.8 rad/s、TCP 0.48 m/s、夹爪 0.008 m/frame、普通/意图接触 60/160 N、穿透 12 mm（[speed_stress.py](../../integration/kitchen/data/speed_stress.py) 的 `relax`）。而 `vla/environment.py` 仍按默认 0.7 rad/s 执行，模型预测的快动作会被逐帧裁剪，训练/推理不一致。

本轮只改**执行侧**，不改数据与训练目标。

## 判定规则

限速从 sealed 报告的采集方式推导（`motion_limits.source_scale`）：

| 报告 | scale |
| --- | ---: |
| `postprocessing.status = DIRECT_FAST` | `direct_fast.time_compression`（4） |
| adaptive 且 `status = OPTIMIZED` | 4 |
| adaptive 且 `status = ORIGINAL_FALLBACK`（原速备份） | 1 |
| `continuous` / 旧数据 | 1 |

## 改动

- 新增 `integration/kitchen/vla/motion_limits.py`：`source_scale` 判定；`apply` 直接复用 `speed_stress.relax`（同一实现，含设备接触白名单）；`filter_violations` 按采集阈值重判 `ContactGuard` 结果。
- `vla/environment.py`：初态准备与 reset 仍用普通限速（与采集一致），之后才对私有控制器应用 scale；guard 结果先过滤；`ActionLimits` 使用放宽后的夹爪步长。
- `vla/action_limits.py`：`jaw_step` 可配置，报告记录该值。
- `vla/rollout.py`：新增 `--motion-scale auto|1..4`（默认 auto=跟随模板轨迹）；首轮推理后校验 checkpoint 契约的 scale；报告写入 `motion_scale` / `motion_limits`。
- `vla/dataset.py`：`export` 读取每条来源报告，用批次内最大 scale 写入 `kitchen_export.json` 的 `motion_limits_scale`（限速是上限，1× 样本在 4× 上限下逐位可复现）；混合批次额外记录 `motion_limits_scales`。
- `thirdparty/smolvla/train.py`：把 `motion_limits_scale` 写入 checkpoint 的 `kitchen_policy.json`。
- `vla/smolvla.py`：服务 metadata 暴露该值，供客户端校验。
- `vla/evaluate.py`：校验 checkpoint 与模板轨迹的 scale 一致，写入 plan/identity，并向子进程传 `--motion-scale`。

## 没有改什么

H5、`replay`（`verify` 直接把记录的动作写入 `controller.accepted`，不受限速影响）、导出的 16 维动作、训练目标/归一化/优化器都不变。`scale=1` 时 `relax` 的参数与控制器默认值相同，旧数据的执行数值逐位不变。

## 验证

- 厨房回归 **219 项通过**，新增 8 项限速单测（来源判定、guard 重判、真实控制器 4×/1×、CLI 解析）和 1 项 evaluate 一致性测试。
- 用真实 H5 构造 `DIRECT_FAST` 报告做接线冒烟：scale 4 → 2.8 rad/s / 0.48 m/s / 0.008 m / 3 个设备接触；显式 1× → 0.7 / 0.002 / 0。
- 未运行真实 GPU 推理与服务（本会话沙箱无 CUDA），`rollout/evaluate` 的端到端延迟/成功率需在主机复测。

## 边界

- 这是仿真执行一致性，不是硬件安全认证；4× 下碰撞保护更宽松，报告会记录放宽后的 `limit_n` 与 `original_limit_n`。
- 只影响策略 rollout/evaluate；采集、replay、export、training 不受影响。
- 旧 checkpoint/数据集没有该字段 → 默认 1×；checkpoint 限速低于模板轨迹时会被拒绝（4× 模型可用 1× 模板，反向不行）。
- 混合 1×/4× 样本导出时取最大 scale，并在 `motion_limits_scales` 记录实际集合。

## 相关命令

```bash
# 采集（4× 直采）
bash scripts/collect_kitchen_dataset.sh --output "$APPLE_RUN/collection" \
  --suite atomic --case-ids kitchen_expert_v3:L1:apple --samples-per-case 50 \
  --max-attempts 5 --base-seed 1000 --jobs 2 --profile research --motion-profile faster \
  --postprocess adaptive --defer-backup-replay --direct-fast

# 数据准备与训练（学习环境）
bash scripts/kitchen_smolvla.sh replay --manifest "$APPLE_RUN/collection/manifest.json" \
  --expected-episodes 50 --output "$APPLE_RUN/replay"
bash scripts/kitchen_smolvla.sh export --manifest "$APPLE_RUN/collection/manifest.json" \
  --expected-episodes 50 --images "$APPLE_RUN/replay/images.json" \
  --output "$APPLE_RUN/dataset" --repo-id local/kitchen_l1_apple50_fast
bash scripts/kitchen_smolvla.sh train --dataset "$APPLE_RUN/dataset" \
  --repo-id local/kitchen_l1_apple50_fast --output "$APPLE_RUN/train" --device cuda \
  --steps 10000 --batch-size 8 --learning-rate 0.0001 --save-every 2500
```

`evaluate` 仍由用户单独启动 `serve`；批量评测会自动使用 checkpoint 契约中的 scale。
