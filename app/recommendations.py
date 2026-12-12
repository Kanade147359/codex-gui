"""Read-only comparisons of whole tasks, using only Codex's catalog and recorded measurements."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone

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


def aggregate(rows):
    passed = sum(r["passed"] for r in rows)
    measured = [r for r in rows if r["measured"]]
    # Cached input and reasoning output are subsets. Never add them to input + output.
    totals = {k: sum(r[k] for r in measured) if measured and all(r[k] is not None for r in measured) else None
              for k in (*REQUIRED_KEYS, "reasoning_output_tokens")}
    cost = totals["input_tokens"] + totals["output_tokens"] if measured else None
    complete = len(measured) == len(rows)
    return dict(model=rows[0]["model"], effort=rows[0]["effort"], samples=len(rows),
                passed=passed, gate_pass_rate=passed / len(rows), measured=len(measured), **totals,
                total_tokens=cost,
                completion_tokens=sum(r["input_tokens"] + r["output_tokens"] for r in measured if r["passed"])
                if any(r["passed"] for r in measured) else None,
                tokens_per_pass=cost / passed if passed and complete else None,
                retries=sum(r["retries"] for r in rows) if all(r["retries"] is not None for r in rows) else None,
                seconds=sum(r["seconds"] for r in rows) if all(r["seconds"] is not None for r in rows) else None)


def deferred(reason):
    return dict(source="deferred", model="", effort="", samples=0, confidence="unavailable", reason=reason)


MATCH_FIELDS = (
    "prompt", "repository", "base_sha", "service_tier", "completion_contract", "cwd_subdir",
    "tool_profile", "tool_profile_config", "sandbox", "web_search_mode", "network_access",
    "model_verbosity", "context_guard", "writable_dirs", "feature_flags", "allow_subagents",
    "tool_output_preset", "tool_output_limit", "skills_preset", "skills_budget", "auto_approval",
    "adaptive_reasoning", "actual_tools", "actual_verbosity",
)


def recommend(pairs, stats, excluded):
    if excluded:
        return deferred(f"{excluded} tasks have an unknown configuration or incomplete or mixed execution.")
    if len(pairs) < 2 or any(s["measured"] != s["samples"] for s in stats):
        return deferred("Need complete measurements for two or more choices.")
    reference = None
    for rows in pairs.values():
        prompts = {row["normalized"] for row in rows}
        if len(prompts) < MIN_SAMPLES or len(prompts) != len(rows):
            return deferred(f"Need at least {MIN_SAMPLES} distinct prompts per choice without repeats.")
        if not all(row["comparable"] for row in rows):
            return deferred("Only standalone requests with one recorded input and consistent settings can be compared.")
        conditions = {tuple(row[field] for field in MATCH_FIELDS) for row in rows}
        if reference is not None and reference != conditions:
            return deferred("The tasks, execution settings or completion criteria differ.")
        reference = conditions
    best_rate = max((s["gate_pass_rate"] for s in stats), default=0)
    eligible = [s for s in stats if s["gate_pass_rate"] >= max(MIN_PASS_RATE, best_rate - 0.05)]
    if eligible:
        best = min(eligible, key=lambda s: (s["tokens_per_pass"], -s["gate_pass_rate"], -s["samples"],
                                            s["model"], s["effort"]))
        return dict(source="history", model=best["model"], effort=best["effort"], samples=best["samples"],
                    confidence="high" if min(s["samples"] for s in stats) >= 20 else "medium",
                    reason=f'Lowest tokens per gate pass among qualifying choices ({best["tokens_per_pass"]:,.0f}). '
                           f'Completion Gate {best["passed"]}/{best["samples"]} · {len(stats)} compared.')

    return deferred("No choice meets the Completion Gate threshold.")


def report(db, catalog, retry_triggers, now=None):
    end = now or datetime.now(timezone.utc)
    since, until = [(end - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ") for d in (DAYS, 0)]
    models = catalog["models"]
    supported = {(m["slug"], e) for m in models for e in m["efforts"]}
    available = {m["slug"] for m in models}
    groups = defaultdict(lambda: defaultdict(list))
    excluded = defaultdict(int)
    for row in db.recommendation_samples(since, until, retry_triggers):
        pair = row["model"], row["effort"]
        # Match full prompts locally. Never return prompts or repository paths to the browser.
        text = " ".join(row["prompt"].split())
        key = profile(text[:512], len(text))
        row["normalized"] = text.casefold()
        if row["status"] != "completed" or not row["consistent"]:
            excluded[key] += 1
        elif pair in supported:
            groups[key][pair].append(row)
        elif not row["model"] or row["model"] == "default" or row["model"] in available:
            # A missing model or unresolved effort can hide an unmeasured failure.
            excluded[key] += 1

    profiles = {}
    for key, pairs in groups.items():
        stats = [aggregate(rows) for rows in pairs.values()]
        profiles[key] = dict(recommend(pairs, stats, excluded[key]), stats=stats,
                             tasks=sum(s["samples"] for s in stats))
    most_common = max(profiles, key=lambda k: (profiles[k]["tasks"], k), default="")
    return dict(since=since, until=until, days=DAYS, profiles=profiles, dashboard=most_common,
                fallback={s: deferred("No matched history. See the Codex catalog for available choices.")
                          for s in ("", *SIZES, "large")},
                kinds=KINDS, sizes=SIZES, new_models=catalog.get("new_models", []))
