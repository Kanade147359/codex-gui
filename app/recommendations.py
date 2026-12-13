"""Read-only comparisons of whole tasks, using only Codex's catalog and recorded measurements."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from math import ceil, sqrt
from statistics import median

from .usage import REQUIRED_KEYS

DAYS = 90
MIN_SAMPLES = 5
MIN_PASS_RATE = 0.90
# The same rules are sent to New Task so the draft stays in the browser.
KINDS = {
    "fix": ["fix", "bug", "debug", "修正", "不具合", "バグ"],
    "review": ["review", "audit", "investigate", "レビュー", "調査", "分析"],
    "docs": ["documentation", "docs", "readme", "ドキュメント", "文書"],
    "refactor": ["refactor", "リファクタ"],
    "feature": ["implement", "feature", "add ", "実装", "追加", "新機能"],
    "test": ["test", "テスト"],
}
SIZES = {"small": 200, "medium": 1000}


def profile(beginning, size):
    text = beginning.lower()
    kind = next((k for k, words in KINDS.items() if any(w in text for w in words)), "other")
    scale = next((k for k, limit in SIZES.items() if size <= limit), "large")
    return f"{kind} / {scale}"


def wilson_interval(passed, count):
    if not count:
        return None
    rate = passed / count
    z = 1.959963984540054
    factor = 1 + z * z / count
    center = (rate + z * z / (2 * count)) / factor
    margin = z * sqrt(rate * (1 - rate) / count + z * z / (4 * count * count)) / factor
    return [max(0.0, center - margin), min(1.0, center + margin)]


def aggregate(rows):
    gated = [r for r in rows if r["gated"]]
    passed = sum(r["passed"] for r in gated)
    measured = [r for r in rows if r["measured"]]
    # Cached input and reasoning output are subsets. Never add them to input + output.
    totals = {k: sum(r[k] for r in measured) if measured else None for k in REQUIRED_KEYS}
    cost = totals["input_tokens"] + totals["output_tokens"] if measured else None
    measured_turns = sum(r["recorded_turns"] for r in measured)
    reasoning_turns = sum(r["reasoning_turns"] for r in measured)
    reported_reasoning = sum(r["reported_reasoning_tokens"] or 0 for r in measured) if reasoning_turns else None
    durations = sorted(r["seconds"] for r in rows if r["seconds"] is not None)
    gated_cost = sum(r["input_tokens"] + r["output_tokens"] for r in gated) if all(r["measured"] for r in gated) else None
    return dict(model=rows[0]["model"], effort=rows[0]["effort"], samples=len(rows),
                service_tier=rows[0]["actual_tier"], recorded=sum(bool(r["recorded_turns"]) for r in rows),
                passed=passed, gate_samples=len(gated), gate_pass_rate=passed / len(gated) if gated else None,
                gate_pass_ci95=wilson_interval(passed, len(gated)), measured=len(measured), **totals,
                uncached_input_tokens=totals["input_tokens"] - totals["cached_input_tokens"] if measured else None,
                measured_turns=measured_turns, reasoning_turns=reasoning_turns, reported_reasoning_tokens=reported_reasoning,
                reasoning_output_tokens=reported_reasoning if reasoning_turns == measured_turns else None,
                total_tokens=cost,
                completion_tokens=sum(r["input_tokens"] + r["output_tokens"] for r in measured if r["gated"] and r["passed"])
                if any(r["gated"] and r["passed"] for r in measured) else None,
                tokens_per_pass=gated_cost / passed if passed and gated_cost is not None else None,
                retries=sum(r["retries"] for r in rows) if all(r["retries"] is not None for r in rows) else None,
                seconds=sum(durations) if len(durations) == len(rows) else None,
                timing_samples=len(durations), median_seconds=median(durations) if durations else None,
                p95_seconds=durations[ceil(0.95 * len(durations)) - 1] if durations else None)


def deferred(reason):
    return dict(source="deferred", model="", effort="", samples=0, confidence="unavailable", reason=reason)


MATCH_FIELDS = (
    "prompt", "repository", "base_sha", "actual_tier", "completion_contract", "cwd_subdir",
    "tool_profile", "tool_profile_config", "sandbox", "web_search_mode", "network_access",
    "model_verbosity", "context_guard", "writable_dirs", "feature_flags", "allow_subagents",
    "tool_output_preset", "tool_output_limit", "skills_preset", "skills_budget", "auto_approval",
    "adaptive_reasoning", "actual_tools", "actual_verbosity",
)


def recommend(pairs, excluded):
    if excluded:
        return deferred("Some tasks have incomplete, mixed, unknown or incomparable execution.")
    if len(pairs) < 2:
        return deferred("Need complete measurements for two or more choices.")
    reference = None
    for rows in pairs.values():
        prompts = {row["normalized"] for row in rows}
        if len(prompts) < MIN_SAMPLES or len(prompts) != len(rows):
            return deferred(f"Need at least {MIN_SAMPLES} distinct prompts per choice without repeats.")
        conditions = {tuple(row[field] for field in MATCH_FIELDS) for row in rows}
        if reference is not None and reference != conditions:
            return deferred("The tasks, execution settings or completion criteria differ.")
        reference = conditions
    stats = [aggregate(rows) for rows in pairs.values()]
    best_rate = max(s["gate_pass_rate"] for s in stats)
    eligible = [s for s in stats if s["gate_pass_rate"] >= max(MIN_PASS_RATE, best_rate - 0.05)]
    if eligible:
        best = min(eligible, key=lambda s: (s["tokens_per_pass"], -s["gate_pass_rate"], -s["samples"],
                                            s["model"], s["effort"]))
        return dict(source="history", model=best["model"], effort=best["effort"], samples=best["samples"],
                    confidence="high" if min(s["samples"] for s in stats) >= 20 else "medium",
                    reason=f'Lowest tokens per gate pass among qualifying choices ({best["tokens_per_pass"]:,.0f}). '
                           f'Completion Gate {best["passed"]}/{best["samples"]} · {len(stats)} compared.')

    return deferred("No choice meets the Completion Gate threshold.")


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        if row["attributable"]:
            groups[row["model"], row["effort"], row["actual_tier"]].append(row)
    return dict(tasks=len(rows), recorded_tasks=sum(bool(r["recorded_turns"]) for r in rows),
                complete_tasks=sum(bool(r["measured"] and r["seconds"] is not None) for r in rows),
                candidate_tasks=sum(not r["exclusion"] for r in rows),
                exclusions=dict(Counter(r["exclusion"] for r in rows if r["exclusion"])),
                stats=[aggregate(group) for _, group in sorted(groups.items())])


def report(db, catalog, retry_triggers, now=None):
    end = now or datetime.now(timezone.utc)
    since, until = [(end - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ") for d in (DAYS, 0)]
    models = catalog["models"]
    supported = {(m["slug"], e, tier) for m in models for e in m["efforts"]
                 for tier in ("default", *(t["id"] for t in m.get("service_tiers", [])))}
    available = {m["slug"] for m in models}
    groups = defaultdict(list)
    history = []
    for row in db.recommendation_samples(since, until, retry_triggers):
        # Match full prompts locally. Never return prompts or repository paths to the browser.
        text = " ".join(row["prompt"].split())
        key = profile(text[:512], len(text))
        row["normalized"] = text.casefold()
        row["gated"] = (row["status"] == "completed" and not row["completion_pending"]
                        and not row["manual_override"] and row["outcome_source"] != "legacy")
        model, effort, tier = config = row["model"], row["effort"], row["actual_tier"]
        known = (bool(model and effort and model != "default" and effort != "default")
                 and (config in supported or tier in ("default", "priority")))
        row["attributable"] = known and not row["mixed"]
        if row["completion_pending"] or row["manual_override"] or row["outcome_source"] == "legacy":
            reason = "gate_unavailable"
        elif row["mixed"]:
            reason = "mixed_execution"
        elif not known:
            reason = "unknown_settings"
        elif models and model not in available:
            reason = "model_not_in_catalog"
        elif config not in supported:
            reason = "unknown_settings"
        elif not row["gated"]:
            reason = "unfinished_execution"
        elif not row["measured"] or row["seconds"] is None:
            reason = "incomplete_measurement"
        elif not row["comparable"]:
            reason = "incomparable_input"
        else:
            reason = ""
        row["exclusion"] = reason
        groups[key].append(row)
        history.append(row)

    profiles = {}
    for key, rows in groups.items():
        pairs = defaultdict(list)
        for row in rows:
            if not row["exclusion"]:
                pairs[row["model"], row["effort"]].append(row)
        blocking = any(r["exclusion"] not in ("", "gate_unavailable", "model_not_in_catalog") for r in rows)
        profiles[key] = dict(recommend(pairs, blocking), **summarize(rows))
    most_common = max(profiles, key=lambda k: (profiles[k]["tasks"], k), default="")
    return dict(since=since, until=until, days=DAYS, profiles=profiles, dashboard=most_common,
                overview=summarize(history),
                fallback={s: deferred("No matched history. See the Codex catalog for available choices.")
                          for s in ("", *SIZES, "large")},
                kinds=KINDS, sizes=SIZES, new_models=catalog.get("new_models", []))
