"""Deterministic 1,200-slot task scheduling and uniqueness verification."""
from __future__ import annotations

import random
from typing import Iterable, Sequence

from .contracts import ARM_ORDER, ArmName, BatchName, TaskSpec


def build_schedule(
    run_id: str,
    task_ids: Sequence[str],
    *,
    batches: Sequence[BatchName] = ("ablation", "sampling"),
    ablation_arms: Sequence[ArmName] = ARM_ORDER,
    sampling_arm: ArmName = "C",
    samples_per_task: int = 8,
    order_seed: int = 20261226,
) -> list[TaskSpec]:
    """Generate unique task slots for ablation (arms x tasks x 1) and sampling (C x tasks x 1..8).

    Ablation arm order rotates per question to distribute time-of-day and cache effects.
    Ablation C sample_index=1 and Sampling C sample_index=1 are distinct tasks because `batch`
    is part of the 5-field primary key.
    """
    if not task_ids:
        raise ValueError("任务题号列表为空。")
    if len(set(task_ids)) != len(task_ids):
        raise ValueError("任务题号列表存在重复 task_id。")

    rng = random.Random(order_seed)
    tasks: list[TaskSpec] = []
    order = 0

    if "ablation" in batches:
        arms_list = list(ablation_arms)
        if not arms_list or len(set(arms_list)) != len(arms_list):
            raise ValueError("ablation_arms 必须非空且不重复。")
        base_offset = rng.randrange(len(arms_list))
        for q_idx, tid in enumerate(task_ids):
            shift = (base_offset + q_idx) % len(arms_list)
            rotated = arms_list[shift:] + arms_list[:shift]
            for arm in rotated:
                order += 1
                tasks.append(
                    TaskSpec(
                        run_id=run_id,
                        batch="ablation",
                        task_id=tid,
                        arm=arm,
                        sample_index=1,
                        execution_order=order,
                    )
                )

    if "sampling" in batches:
        if samples_per_task < 1:
            raise ValueError("samples_per_task 必须 >= 1。")
        # Interleave sample rounds (sample 1 across all tasks, then sample 2, ...) with deterministic
        # per-round question shuffle so partial runs stay balanced and independent across attempts.
        for sample_idx in range(1, samples_per_task + 1):
            round_ids = list(task_ids)
            rng.shuffle(round_ids)
            for tid in round_ids:
                order += 1
                tasks.append(
                    TaskSpec(
                        run_id=run_id,
                        batch="sampling",
                        task_id=tid,
                        arm=sampling_arm,
                        sample_index=sample_idx,
                        execution_order=order,
                    )
                )

    validate_schedule(tasks)
    return tasks


def validate_schedule(
    tasks: Iterable[TaskSpec],
    *,
    expected_ablation: int | None = None,
    expected_sampling: int | None = None,
) -> dict[str, int]:
    """Verify strict 5-field primary key uniqueness and expected batch counts."""
    seen: set[tuple[str, str, str, str, int]] = set()
    ablation_count = 0
    sampling_count = 0
    for task in tasks:
        key = task.key_tuple()
        if key in seen:
            raise ValueError(f"任务清单存在重复主键：{key}")
        seen.add(key)
        if task.batch == "ablation":
            ablation_count += 1
        elif task.batch == "sampling":
            sampling_count += 1
        else:
            raise ValueError(f"未知批次：{task.batch}")

    if expected_ablation is not None and ablation_count != expected_ablation:
        raise ValueError(f"消融任务数不符：期望 {expected_ablation}，实际 {ablation_count}")
    if expected_sampling is not None and sampling_count != expected_sampling:
        raise ValueError(f"采样任务数不符：期望 {expected_sampling}，实际 {sampling_count}")

    return {
        "total": ablation_count + sampling_count,
        "ablation": ablation_count,
        "sampling": sampling_count,
    }
