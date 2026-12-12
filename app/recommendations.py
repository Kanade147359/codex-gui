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


def recommend(models, stats, scale=""):
    comparable = [s for s in stats if s["samples"] >= MIN_SAMPLES and s["measured"] == s["samples"]]
    best_rate = max((s["gate_pass_rate"] for s in comparable), default=0)
    eligible = [s for s in comparable if s["gate_pass_rate"] >= max(MIN_PASS_RATE, best_rate - 0.05)]
    if len(comparable) >= 2 and eligible:
        best = min(eligible, key=lambda s: (s["tokens_per_pass"], -s["gate_pass_rate"], -s["samples"],
                                            s["model"], s["effort"]))
        return dict(source="history", model=best["model"], effort=best["effort"], samples=best["samples"],
                    confidence="high" if min(s["samples"] for s in comparable) >= 20 else "medium",
                    reason=f'Lowest tokens per gate pass among qualifying choices ({best["tokens_per_pass"]:,.0f}). '
                           f'Completion Gate {best["passed"]}/{best["samples"]} · {len(comparable)} compared.')

    # The CLI orders the visible catalog by priority and reports each model's default effort.
    # https://developers.openai.com/codex/models/ — use lighter effort for scoped work, higher for complex work.
    for m in models:
        wanted = {"small": "low", "large": "high"}.get(scale, "medium" if scale else "")
        effort = wanted if wanted and wanted in m["efforts"] else m["default_effort"]
        if not effort or effort not in m["efforts"]:
            continue
        count = next((s["samples"] for s in stats if (s["model"], s["effort"]) == (m["slug"], effort)), 0)
        reason = (f"Need {MIN_SAMPLES} fully measured tasks each for two choices." if len(comparable) < 2
                  else "No choice meets the 90% Completion Gate minimum.")
        return dict(source="catalog", model=m["slug"], effort=effort, samples=count, confidence="low",
                    reason=reason + " Using Codex priority and " + ("task size." if effort == wanted else "default effort."))
    return dict(source="unavailable", model="", effort="", samples=0, confidence="unavailable",
                reason="Codex did not list a supported model and effort.")


def report(db, catalog, retry_triggers, now=None):
    end = now or datetime.now(timezone.utc)
    since, until = [(end - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ") for d in (DAYS, 0)]
    models = catalog["models"]
    supported = {(m["slug"], e) for m in models for e in m["efforts"]}
    groups = defaultdict(lambda: defaultdict(list))
    for row in db.recommendation_samples(since, until, retry_triggers):
        pair = row["model"], row["effort"]
        if pair in supported:
            groups[profile(row["beginning"], row["size"])][pair].append(row)

    profiles = {}
    for key, pairs in groups.items():
        stats = [aggregate(rows) for rows in pairs.values()]
        profiles[key] = dict(recommend(models, stats, key.split()[-1]), stats=stats,
                             tasks=sum(s["samples"] for s in stats))
    most_common = max(profiles, key=lambda k: (profiles[k]["tasks"], k), default="")
    return dict(since=since, until=until, days=DAYS, profiles=profiles, dashboard=most_common,
                fallback={s: recommend(models, [], s) for s in ("", *SIZES, "large")},
                kinds=KINDS, sizes=SIZES, new_models=catalog.get("new_models", []))
