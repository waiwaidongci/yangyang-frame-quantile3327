"""Application entry points for the shot ledger and the background worker."""

from .boosting import QUANTILES, fit_quantile, predict_shot, shot_features
from .evaluation import holdout_comparison
from .fixtures import demo_rows
from .records import normalize_rows
from .reports import holdout_shots, model_profile, pinball_table, scene_manifest, shift_queue
from .settings import SPEC, parse_settings

__all__ = ["SPEC", "demo_rows", "normalize_rows", "analyze"]

# Import minimums, repeated here so a withdrawal can tell when the remaining
# training cohort is too small to keep scheduling a shift.
MIN_TRAIN_SHOTS = 30
MIN_TRAIN_SCENES = 3

SUSPENDED_SUMMARY = "撤回授权后剩余历史样本不足，本次仅重训模型并暂停排班。"
NO_TRAIN_SUMMARY = "撤回授权后已无历史镜头，P50、P90 与排班均已暂停。"
SUSPENDED_WARNING = "剩余历史样本不足以支撑排班，本班排班已暂停。"
NO_TRAIN_WARNING = "撤回授权后历史镜头为空，无法重训分位，交接工时单已暂停。"

EMPTY_METRICS = {
    "P50 留出 Pinball": None, "P90 留出 Pinball": None,
    "P50 常量 Pinball": None, "P90 常量 Pinball": None,
    "P50 留出覆盖率": None, "P90 留出覆盖率": None,
    "已分配镜头数": 0, "待顺延镜头数": 0, "本班已预留分钟": 0,
}


def _empty_tables(records: list[dict], options: dict) -> list[dict]:
    return [shift_queue([], options["shift_minutes"])[0], pinball_table([]), holdout_shots([]),
            scene_manifest(records), model_profile(options, {})]


def _paused_result(records: list[dict], options: dict, *, trained: bool) -> dict:
    return {
        "summary": SUSPENDED_SUMMARY if trained else NO_TRAIN_SUMMARY,
        "metrics": dict(EMPTY_METRICS),
        "tables": _empty_tables(records, options),
        "warnings": [SUSPENDED_WARNING if trained else NO_TRAIN_WARNING],
        "shift_suspended": True,
        "model_retrained": trained,
    }


def analyze(rows: list[dict], settings: dict, *, enforce_minimums: bool = False) -> dict:
    """Fit P50/P90 and build the handoff queue.

    ``enforce_minimums`` marks a run whose ledger may sit below the import
    minimums after a withdrawal: it still fits what remains but suspends the
    shift queue, and skips fitting entirely once no history is left.
    """
    options = parse_settings(settings)
    records = sorted(rows, key=lambda row: (row["scene_id"], row["id"]))
    train = [row for row in records if row["split"] == "train"]
    holdout_rows = [row for row in records if row["split"] == "holdout"]
    pending_rows = [row for row in records if row["split"] == "pending"]
    train_scenes = len({row["scene_id"] for row in train})
    insufficient = len(train) < MIN_TRAIN_SHOTS or train_scenes < MIN_TRAIN_SCENES
    if not train:
        if enforce_minimums:
            return _paused_result(records, options, trained=False)
        raise ValueError("历史拟合没有可用镜头，无法重训分位。")

    features = [shot_features(row) for row in train]
    actual = [row["actual_minutes"] for row in train]
    p50, p90 = (fit_quantile(features, actual, quantile, options) for quantile in QUANTILES)
    models = (p50, p90)
    baselines = {50: p50.constant, 90: p90.constant}
    holdout = [predict_shot(row, models) for row in holdout_rows]
    pending = [predict_shot(row, models) for row in pending_rows]
    comparison = holdout_comparison(holdout, baselines)
    paused = enforce_minimums and insufficient
    if paused:
        queue, scheduled, reserved = shift_queue([], options["shift_minutes"])
    else:
        queue, scheduled, reserved = shift_queue(pending, options["shift_minutes"])
    crossings = sum(row["crossing_adjusted"] for row in holdout + pending)
    warnings = []
    if crossings:
        warnings.append(f"{crossings} 个镜头出现分位交叉，已保留 P50 并将 P90 提至同值。")
    if len(holdout) < 20:
        warnings.append("留出镜头少于 20 个，覆盖率容易受个别镜头影响。")
    if len(train) < 2 * options["min_leaf"]:
        warnings.append("历史镜头不足以分裂回归树，本次模型输出历史常量分位。")
    if paused:
        warnings.append(SUSPENDED_WARNING)
    elif not pending:
        warnings.append("本次台账没有待排镜头，交接工时单为空。")
    overall = comparison[0] if comparison else None
    deferred = len(pending) - scheduled

    def metric(key):
        return overall[key] if overall else None

    if paused:
        tail = "剩余样本不足，本班排班已暂停。"
    else:
        tail = f"本班可排 {scheduled} 个镜头，共预留 {reserved} 分钟，{deferred} 个需顺延复核。"
    result = {
        "summary": (
            f"用 {train_scenes} 个历史场次的 {len(train)} 个镜头训练 P50 和 P90。"
            f"在 {max(len(comparison) - 1, 0)} 个独立留出场次的 {len(holdout)} 个镜头上对照常量分位。"
            f"{tail}"
        ),
        "metrics": {
            "P50 留出 Pinball": metric("p50_pinball"),
            "P90 留出 Pinball": metric("p90_pinball"),
            "P50 常量 Pinball": metric("p50_baseline_pinball"),
            "P90 常量 Pinball": metric("p90_baseline_pinball"),
            "P50 留出覆盖率": metric("p50_coverage"),
            "P90 留出覆盖率": metric("p90_coverage"),
            "已分配镜头数": scheduled,
            "待顺延镜头数": deferred,
            "本班已预留分钟": reserved,
        },
        "tables": [queue, pinball_table(comparison), holdout_shots(holdout), scene_manifest(records),
                   model_profile(options, baselines)],
        "warnings": warnings,
    }
    if enforce_minimums:
        result["model_retrained"] = True
        result["shift_suspended"] = paused
    return result
