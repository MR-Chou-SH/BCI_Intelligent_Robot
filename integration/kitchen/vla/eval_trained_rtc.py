"""Deterministic Trained-RTC closed-loop evaluator for kitchen VLA policies.

Runs each episode in an isolated child worker process to keep host RAM low (<1 GiB)
and prevent any single preparation/controller error from affecting subsequent seeds.
Works standalone from a pure Git checkout via direct ``case_id`` initialization
(or optionally against an ``--attempts-root`` directory of template ``.h5`` files).

Trained-RTC timing (action_horizon=50, fixed inference latency d frames, execution chunk H):
- Chunk 0 starts at t=0 (reset=True, unconstrained), executes frames [0 .. H-1].
- At t = H - d, capture observation and query server with:
    delay = d, chunk_id = prev_chunk_id, prefix_start = t - chunk_start.
  The server left-aligns prev_chunk by prefix_start so aligned[0:d] equals the exact d
  actions the robot continues executing during [t .. t+d-1], and pins them at timestep 0.
- At t = H, seamlessly switch to the new chunk starting at index d (executing [d .. d+H-1]).
- Constraint: H + d <= 50 (e.g. d=6 supports H in [10, 44]).
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

CASE_SOURCES: dict[str, str] = {
    "kitchen_expert_v3:L2:apple": "kitchen_expert_v3_L2_apple/sample_01/attempt_01_seed160/trajectory.h5",
    "kitchen_expert_v3:L2:banana": "kitchen_expert_v3_L2_banana/sample_01/attempt_01_seed240/trajectory.h5",
    "kitchen_expert_v3:C04:burger": "kitchen_expert_v3_C04_burger/sample_01/attempt_01_seed970/trajectory.h5",
    "kitchen_expert_v3:L1:apple": "kitchen_expert_v3_L1_apple/sample_01/attempt_01_seed0/trajectory.h5",
    "kitchen_expert_v3:L1:banana": "kitchen_expert_v3_L1_banana/sample_01/attempt_01_seed80/trajectory.h5",
    "kitchen_expert_v3:R1:burger": "kitchen_expert_v3_R1_burger/sample_01/attempt_01_seed320/trajectory.h5",
    "kitchen_expert_v3:R2:burger": "kitchen_expert_v3_R2_burger/sample_01/attempt_01_seed440/trajectory.h5",
    "kitchen_expert_v3:R3:burger": "kitchen_expert_v3_R3_burger/sample_01/attempt_01_seed590/trajectory.h5",
    "kitchen_expert_v3:R4:burger": "kitchen_expert_v3_R4_burger/sample_01/attempt_01_seed650/trajectory.h5",
    "kitchen_expert_v3:R5:burger": "kitchen_expert_v3_R5_burger/sample_01/attempt_01_seed770/trajectory.h5",
    "kitchen_expert_v3:B1:apple:burger": "kitchen_expert_v3_B1_apple_burger/sample_01/attempt_01_seed906/trajectory.h5",
    "kitchen_expert_v3:D01:apple": "kitchen_expert_v3_D01_apple/sample_01/attempt_01_seed2330/trajectory.h5",
    "kitchen_expert_v3:D06:apple:burger": "kitchen_expert_v3_D06_apple_burger/sample_01/attempt_01_seed2890/trajectory.h5",
    "kitchen_expert_v3:C07:apple:burger": "kitchen_expert_v3_C07_apple_burger/sample_01/attempt_02_seed5860/trajectory.h5",
    "kitchen_expert_v3:D08:apple:burger": "kitchen_expert_v3_D08_apple_burger/sample_01/attempt_01_seed3530/trajectory.h5",
    "kitchen_expert_v3:D09:apple:burger": "kitchen_expert_v3_D09_apple_burger/sample_01/attempt_01_seed3850/trajectory.h5",
}

SUITES: dict[str, tuple[int, list[str]]] = {
    "wash_heat_120s": (120, [
        "kitchen_expert_v3:L2:apple",
        "kitchen_expert_v3:L2:banana",
        "kitchen_expert_v3:C04:burger",
    ]),
    "short_60s": (60, [
        "kitchen_expert_v3:L1:apple",
        "kitchen_expert_v3:L1:banana",
        "kitchen_expert_v3:R1:burger",
        "kitchen_expert_v3:R2:burger",
        "kitchen_expert_v3:R3:burger",
        "kitchen_expert_v3:R4:burger",
        "kitchen_expert_v3:R5:burger",
        "kitchen_expert_v3:B1:apple:burger",
    ]),
    "long_tasks_180s": (180, [
        "kitchen_expert_v3:D01:apple",
        "kitchen_expert_v3:D06:apple:burger",
        "kitchen_expert_v3:C07:apple:burger",
        "kitchen_expert_v3:D08:apple:burger",
        "kitchen_expert_v3:D09:apple:burger",
    ]),
    "exec_sweep_9": (120, [
        "kitchen_expert_v3:L1:apple",
        "kitchen_expert_v3:L1:banana",
        "kitchen_expert_v3:L2:apple",
        "kitchen_expert_v3:L2:banana",
        "kitchen_expert_v3:R2:burger",
        "kitchen_expert_v3:C04:burger",
        "kitchen_expert_v3:B1:apple:burger",
        "kitchen_expert_v3:D01:apple",
        "kitchen_expert_v3:D06:apple:burger",
    ]),
    "all_16": (180, [
        "kitchen_expert_v3:L2:apple",
        "kitchen_expert_v3:L2:banana",
        "kitchen_expert_v3:C04:burger",
        "kitchen_expert_v3:L1:apple",
        "kitchen_expert_v3:L1:banana",
        "kitchen_expert_v3:R1:burger",
        "kitchen_expert_v3:R2:burger",
        "kitchen_expert_v3:R3:burger",
        "kitchen_expert_v3:R4:burger",
        "kitchen_expert_v3:R5:burger",
        "kitchen_expert_v3:B1:apple:burger",
        "kitchen_expert_v3:D01:apple",
        "kitchen_expert_v3:D06:apple:burger",
        "kitchen_expert_v3:C07:apple:burger",
        "kitchen_expert_v3:D08:apple:burger",
        "kitchen_expert_v3:D09:apple:burger",
    ]),
    # Counterfactual instruction-following benchmark: all 12 cases share the exact
    # settle-only initial scene for any fixed seed, isolating object selection across
    # all 6 foods (apple/pear/banana/tomato/burger/hotdog) and intent discrimination
    # (L1 vs L2, R5 vs C04, single-stage L1 vs multi-stage D01/D06).
    "counterfactual_12": (180, [
        "kitchen_expert_v3:L1:apple",
        "kitchen_expert_v3:L2:apple",
        "kitchen_expert_v3:L1:pear",
        "kitchen_expert_v3:L1:banana",
        "kitchen_expert_v3:L2:banana",
        "kitchen_expert_v3:L1:tomato",
        "kitchen_expert_v3:R5:burger",
        "kitchen_expert_v3:C04:burger",
        "kitchen_expert_v3:R5:hotdog",
        "kitchen_expert_v3:C04:hotdog",
        "kitchen_expert_v3:D01:apple",
        "kitchen_expert_v3:D06:apple:burger",
    ]),
}

PER_CASE_SECONDS: dict[str, int] = {
    "kitchen_expert_v3:L1:apple": 60,
    "kitchen_expert_v3:L1:pear": 60,
    "kitchen_expert_v3:L1:banana": 60,
    "kitchen_expert_v3:L1:tomato": 60,
    "kitchen_expert_v3:R1:burger": 60,
    "kitchen_expert_v3:R1:hotdog": 60,
    "kitchen_expert_v3:R2:burger": 60,
    "kitchen_expert_v3:R2:hotdog": 60,
    "kitchen_expert_v3:R3:burger": 60,
    "kitchen_expert_v3:R4:burger": 60,
    "kitchen_expert_v3:R5:burger": 60,
    "kitchen_expert_v3:R5:hotdog": 60,
    "kitchen_expert_v3:B1:apple:burger": 60,
    "kitchen_expert_v3:L2:apple": 120,
    "kitchen_expert_v3:L2:pear": 120,
    "kitchen_expert_v3:L2:banana": 120,
    "kitchen_expert_v3:L2:tomato": 120,
    "kitchen_expert_v3:C04:burger": 120,
    "kitchen_expert_v3:C04:hotdog": 120,
    "kitchen_expert_v3:D01:apple": 180,
    "kitchen_expert_v3:D06:apple:burger": 180,
    "kitchen_expert_v3:C07:apple:burger": 180,
    "kitchen_expert_v3:D08:apple:burger": 180,
    "kitchen_expert_v3:D09:apple:burger": 180,
}

PROMPT_MODES = ("canonical", "sequenced", "staged")


def resolve_source(case_id: str, attempts_root: str | None) -> str | Path:
    if attempts_root and case_id in CASE_SOURCES:
        h5_path = Path(attempts_root) / CASE_SOURCES[case_id]
        if h5_path.is_file():
            return h5_path
    return case_id


def resolve_prompt_kwargs(case_id: str, prompt_mode: str = "canonical") -> dict:
    """Resolve PolicyEnvironment prompt/stage_prompts kwargs for A/B prompt-mode eval."""
    if prompt_mode not in PROMPT_MODES:
        raise ValueError(f"Unknown prompt_mode {prompt_mode!r}; expected one of {PROMPT_MODES}")
    if prompt_mode == "canonical":
        return {}
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from integration.kitchen.tasks.catalog import chain, known_cases
    from integration.kitchen.tasks.language import instruction, sequenced_coarse_instruction

    ns = case_id.split(":", 1)[0]
    matched = [c for c in known_cases(ns) if c.get("case_id") == case_id]
    if len(matched) != 1:
        raise ValueError(f"Unknown case_id: {case_id!r}")
    case = matched[0]
    if prompt_mode == "sequenced":
        return {"prompt": sequenced_coarse_instruction(case)}
    skills = list(chain(case))
    if len(skills) <= 1:
        return {"prompt": instruction(skills[0], case)}
    return {"stage_prompts": [instruction(s, case) for s in skills]}


def run_worker(args: argparse.Namespace) -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from integration.kitchen.vla import protocol, rollout
    from integration.kitchen.vla.environment import PolicyEnvironment, ExpertPreparationFailed

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "report.json"

    source = resolve_source(args.case, args.attempts_root)
    exec_chunk = int(args.exec_chunk)
    delay = int(args.delay)
    if exec_chunk + delay > 50:
        raise ValueError(f"exec_chunk ({exec_chunk}) + delay ({delay}) must be <= 50")

    started = time.perf_counter()
    env = None
    review_proc = None
    report: dict = {
        "schema": "kitchen_trained_rtc_eval_v1",
        "case": args.case,
        "seed": int(args.seed),
        "exec_chunk": exec_chunk,
        "delay": delay,
        "max_seconds": float(args.seconds),
        "trajectory_initial_state_source": str(source),
    }

    try:
        review_size = (1280, 720)
        prompt_kwargs = resolve_prompt_kwargs(args.case, getattr(args, "prompt_mode", "canonical"))
        env = PolicyEnvironment(
            source,
            render=True,
            guard=True,
            guard_mode="record",
            criteria="policy",
            initial_seed=int(args.seed),
            gripper_stiffness=2.0,
            state_gap_correction=True,
            review_video=bool(args.review_video),
            review_size=review_size,
            **prompt_kwargs,
        )
        client = protocol.PolicyClient(args.host, int(args.port), timeout=180)

        if args.review_video:
            header = (
                f"{env.case['task']} | {env.case_id} | seed {env.scene_seed} | "
                f"Trained RTC (delay={delay}, exec={exec_chunk}) | stiffness x2 state_gap_corr"
            )
            vf = rollout.caption_filter(out_dir, "review", review_size[0], header, env.prompt)
            review_mp4 = out_dir / "review.mp4"
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "rgb24",
                "-s", f"{review_size[0]}x{review_size[1]}", "-r", "25", "-i", "-",
                "-vf", vf,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                str(review_mp4),
            ]
            review_proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)

        obs = env.observation()
        actions, _ = client.infer(obs, reset=True)
        meta = client.metadata or {}
        if delay > 0 and meta.get("rtc_mode") != "trained":
            raise RuntimeError(f"Expected server rtc_mode='trained', got {meta.get('rtc_mode')!r}")
        chunk_start = 0
        chunk_actions = actions
        chunk_id = int(client.chunk_id)
        pending_chunk = None
        inferences = 1
        rtc_calls = 0

        max_frames = int(math.ceil(float(args.seconds) * 25))
        next_switch = exec_chunk
        next_obs_frame = max(0, next_switch - delay)
        success = False
        infer_latencies_ms: list[float] = []

        while env.frame < max_frames:
            if pending_chunk is not None and env.frame >= next_switch:
                chunk_start, chunk_actions, chunk_id = pending_chunk
                pending_chunk = None
                next_switch = env.frame + exec_chunk
                next_obs_frame = next_switch - delay

            if pending_chunk is None and env.frame == next_obs_frame and delay > 0:
                obs = env.observation()
                prefix_start = env.frame - chunk_start
                t_inf = time.perf_counter()
                new_actions, _ = client.infer(
                    obs,
                    delay=delay,
                    chunk_id=chunk_id,
                    prefix_start=prefix_start,
                )
                infer_latencies_ms.append((time.perf_counter() - t_inf) * 1000.0)
                inferences += 1
                rtc_calls += 1
                pending_chunk = (env.frame, new_actions, int(client.chunk_id))
            elif pending_chunk is None and env.frame >= next_switch and delay == 0:
                obs = env.observation()
                t_inf = time.perf_counter()
                new_actions, _ = client.infer(obs, delay=0)
                infer_latencies_ms.append((time.perf_counter() - t_inf) * 1000.0)
                inferences += 1
                chunk_start = env.frame
                chunk_actions = new_actions
                chunk_id = int(client.chunk_id)
                next_switch = env.frame + exec_chunk
                next_obs_frame = next_switch

            if review_proc is not None and review_proc.stdin is not None:
                review_proc.stdin.write(env.review_frame().tobytes())

            idx = env.frame - chunk_start
            action = chunk_actions[idx]
            success = env.step(action)
            if success or env.platform.controller.stopped:
                break

        al = env.action_limits.report()
        q = env.quality.report()
        mean_inf_ms = round(sum(infer_latencies_ms) / len(infer_latencies_ms), 2) if infer_latencies_ms else None
        report.update({
            "status": "SUCCESS" if success else "FAILED",
            "task_success": bool(success),
            "clean_success": bool(success and not env.guard_violations),
            "simulated_seconds": round(env.frame / 25.0, 2),
            "wall_seconds": round(time.perf_counter() - started, 2),
            "mean_inference_ms": mean_inf_ms,
            "inferences": inferences,
            "rtc_calls": rtc_calls,
            "initialization_hash": getattr(env, "initialization_hash", getattr(env, "initial_state_hash", None)),
            "prompt": env.prompt,
            "final_success_error": env.last_success_error,
            "guard_violation_frames": getattr(env, "guard_violation_frames", len(env.guard_violations)),
            "rate_limited_frames": env.rate_limited_frames,
            "quality": q,
            "action_limits": al,
            "policy": client.metadata,
        })
    except ExpertPreparationFailed as exc:
        report.update({
            "status": "ERROR",
            "task_success": False,
            "clean_success": False,
            "simulated_seconds": None,
            "wall_seconds": round(time.perf_counter() - started, 2),
            "error": f"ExpertPreparationFailed: {exc}",
        })
    except Exception as exc:
        report.update({
            "status": "ERROR",
            "task_success": False,
            "clean_success": False,
            "simulated_seconds": round(env.frame / 25.0, 2) if env is not None else None,
            "wall_seconds": round(time.perf_counter() - started, 2),
            "error": repr(exc),
        })
    finally:
        if review_proc is not None:
            try:
                if review_proc.stdin is not None:
                    review_proc.stdin.close()
                review_proc.wait(timeout=60)
            except Exception:
                review_proc.kill()
        if env is not None:
            try:
                env.close()
            except Exception:
                pass
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")


def run_suite(args: argparse.Namespace) -> None:
    default_sec, cases = SUITES[args.suite]
    if args.cases:
        cases = args.cases
    seeds = [args.seed_start + i for i in range(args.episodes)]
    out_root = Path(args.output)
    out_root.mkdir(parents=True, exist_ok=True)
    summary_path = out_root / "summary.json"

    results = []
    t_suite = time.monotonic()
    total = len(cases) * len(seeds)
    done = 0

    for cid in cases:
        case_slug = cid.replace(":", "_")
        sec = args.seconds if args.seconds is not None else PER_CASE_SECONDS.get(cid, default_sec)
        for seed in seeds:
            done += 1
            ep_dir = out_root / f"case_{case_slug}" / f"seed_{seed}"
            rep_path = ep_dir / "report.json"
            if args.resume and rep_path.is_file():
                rep = json.loads(rep_path.read_text(encoding="utf-8"))
            else:
                cmd = [
                    sys.executable, __file__,
                    "--worker",
                    "--case", cid,
                    "--seed", str(seed),
                    "--seconds", str(sec),
                    "--exec-chunk", str(args.exec_chunk),
                    "--delay", str(args.delay),
                    "--host", args.host,
                    "--port", str(args.port),
                    "--prompt-mode", args.prompt_mode,
                    "--out-dir", str(ep_dir),
                ]
                if args.attempts_root:
                    cmd.extend(["--attempts-root", args.attempts_root])
                if args.review_video:
                    cmd.append("--review-video")
                proc = subprocess.run(
                    cmd,
                    cwd=str(ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=600,
                )
                if proc.returncode != 0 or not rep_path.is_file():
                    rep = {
                        "case": cid, "seed": seed, "status": "ERROR",
                        "task_success": False, "clean_success": False,
                        "simulated_seconds": None, "wall_seconds": None,
                        "error": f"worker_rc={proc.returncode} stderr={proc.stderr[-300:]}",
                    }
                    ep_dir.mkdir(parents=True, exist_ok=True)
                    rep_path.write_text(json.dumps(rep, indent=2), encoding="utf-8")
                else:
                    rep = json.loads(rep_path.read_text(encoding="utf-8"))

            al = (rep.get("action_limits") or {}).get("arms") or {}
            rc = (al.get("right") or {}).get("joint_position_clipped_frames", 0)
            tilt = ((rep.get("quality") or {}).get("tray_tilt_peak_rad")) or 0.0
            row = {
                "case": cid,
                "seed": seed,
                "status": rep.get("status"),
                "task_success": bool(rep.get("task_success")),
                "clean_success": bool(rep.get("clean_success")),
                "simulated_seconds": rep.get("simulated_seconds"),
                "wall_seconds": rep.get("wall_seconds"),
                "mean_inference_ms": rep.get("mean_inference_ms"),
                "inferences": rep.get("inferences"),
                "rtc_calls": rep.get("rtc_calls"),
                "right_clip": rc,
                "tray_tilt_peak_rad": round(float(tilt), 4),
                "final_success_error": rep.get("final_success_error"),
                "error": rep.get("error"),
                "report": str(rep_path),
            }
            results.append(row)

            sim_s = f"{row['simulated_seconds']:5.1f}s" if isinstance(row["simulated_seconds"], (int, float)) else "  None"
            wall_s = f"{row['wall_seconds']:4.1f}s" if isinstance(row["wall_seconds"], (int, float)) else " None"
            inf_s = f"{row['mean_inference_ms']:5.1f}ms" if isinstance(row["mean_inference_ms"], (int, float)) else "   N/A"
            err_s = str(row["final_success_error"] or row["error"] or "")[:45]
            print(
                f"[{done:2d}/{total:2d}] {cid:34s} s={seed} | {row['status']:7s} | sim={sim_s} wall={wall_s} inf={inf_s} | "
                f"Rclip={rc:4d} tilt={tilt:.3f} | {err_s}",
                flush=True,
            )

            succ = sum(1 for r in results if r["status"] == "SUCCESS")
            fail = sum(1 for r in results if r["status"] == "FAILED")
            err = sum(1 for r in results if r["status"] not in ("SUCCESS", "FAILED"))
            summary = {
                "schema": "kitchen_trained_rtc_suite_v1",
                "suite": args.suite,
                "exec_chunk": int(args.exec_chunk),
                "delay": int(args.delay),
                "requested": total,
                "completed": len(results),
                "success": succ,
                "failed": fail,
                "errors": err,
                "success_rate_excl_errors": round(succ / max(1, succ + fail), 4),
                "elapsed_wall_seconds": round(time.monotonic() - t_suite, 1),
                "results": results,
            }
            summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"\n=== SUITE DONE: {args.suite} (exec_chunk={args.exec_chunk}, delay={args.delay}) in {time.monotonic()-t_suite:.1f}s ===", flush=True)
    by_case: dict[str, list[dict]] = {}
    for r in results:
        by_case.setdefault(r["case"], []).append(r)
    for cid, rows in by_case.items():
        s_rows = [r for r in rows if r["status"] == "SUCCESS"]
        e_rows = [r for r in rows if r["status"] not in ("SUCCESS", "FAILED")]
        denom = len(rows) - len(e_rows)
        mean_t = sum(r["simulated_seconds"] for r in s_rows) / len(s_rows) if s_rows else 0.0
        print(f"  {cid:34s}: {len(s_rows)}/{denom} (err={len(e_rows)}) | mean_succ_s={mean_t:.1f}", flush=True)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--worker", action="store_true")
    p.add_argument("--case", type=str)
    p.add_argument("--seed", type=int)
    p.add_argument("--out-dir", type=str)
    p.add_argument("--attempts-root", type=str, default=None,
                   help="Optional path to expert attempts/ directory; defaults to standalone case_id initialization")
    p.add_argument("--suite", type=str, choices=sorted(SUITES.keys()))
    p.add_argument("--cases", nargs="*")
    p.add_argument("--output", type=str)
    p.add_argument("--episodes", type=int, default=5)
    p.add_argument("--seed-start", type=int, default=200000)
    p.add_argument("--seconds", type=int, default=None)
    p.add_argument("--exec-chunk", type=int, default=15)
    p.add_argument("--delay", type=int, default=6)
    p.add_argument("--host", type=str, default="127.0.0.1")
    p.add_argument("--port", type=int, default=8001)
    p.add_argument("--prompt-mode", type=str, choices=PROMPT_MODES, default="canonical")
    p.add_argument("--review-video", action="store_true")
    p.add_argument("--resume", action="store_true")
    args = p.parse_args()
    if args.worker:
        run_worker(args)
    else:
        run_suite(args)


if __name__ == "__main__":
    main()
