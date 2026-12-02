"""Offline planning and an explicitly confirmed, stratified trial of real work.

All keys/cache reads and paid work use translator's existing pipeline. Ranges
are planning sensitivity ranges, not statistical confidence intervals. Small
trial batches can overestimate the fixed prompt overhead of a full run.
"""

from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import math
import random
import re
import statistics
import time
from urllib.parse import urlsplit

import translator as tr
from translation_modes import MODES
from translation_stats import usage_tokens

try:
    from chinese_calendar import is_workday as calendar_workday
except ImportError:
    calendar_workday = None

TOKEN_FIELDS = ("input_tokens", "output_tokens", "server_cached_tokens")
BEIJING = timezone(timedelta(hours=8), "北京时间")
PRICE_SOURCES = {"flash": "DeepSeek Flash", "pro": "DeepSeek Pro", "custom": "自定义价格", "tokens": "仅统计 Token"}
BILLING_PERIODS = {"auto": "自动（北京时间）", "idle": "手动空闲", "peak": "手动高峰"}
# User-supplied reference rates, CNY per million tokens, frozen 2026-11-30.
DEFAULT_PRICE_TEMPLATES = {
    "flash": {"idle": dict(cached_input=.02, input=1, output=4, currency="CNY"),
              "peak": dict(cached_input=.04, input=2, output=8, currency="CNY")},
    "pro": {"idle": dict(cached_input=.15, input=4.5, output=13.5, currency="CNY"),
            "peak": dict(cached_input=.30, input=9, output=27, currency="CNY")},
}


def default_billing(profile, legacy=None):
    """Do not silently replace an existing custom price or token-only choice."""
    if legacy is not None:
        return dict(kind="custom", period="auto", custom=deepcopy(legacy)) if legacy else dict(kind="tokens", period="auto")
    model = str(profile.get("model", "")).lower()
    official = urlsplit(profile.get("base_url", "")).hostname == "api.deepseek.com"
    aliases = {"deepseek-flash": "flash", "deepseek-v4-flash": "flash",
               "deepseek-pro": "pro", "deepseek-v4-pro": "pro"}
    return dict(kind=aliases.get(model, "tokens") if official else "tokens", period="auto")


def billing_periods(when=None, duration_seconds=0, manual="auto"):
    """Resolve Beijing tariff bands; unknown calendars/durations return both."""
    if manual in ("idle", "peak"):
        return [manual], "手动指定" + ("空闲" if manual == "idle" else "高峰")
    if duration_seconds is None or not math.isfinite(duration_seconds) or duration_seconds < 0:
        return ["idle", "peak"], "预计用时未知，可能跨时段"
    start = when or datetime.now(BEIJING)
    start = start.replace(tzinfo=BEIJING) if start.tzinfo is None else start.astimezone(BEIJING)
    if duration_seconds > 366 * 86400:
        return ["idle", "peak"], "时间跨度超出可靠预估范围"
    end = start + timedelta(seconds=duration_seconds)
    probes = [start, end]
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= end:
        for hour in (0, 9, 12, 14, 18):
            boundary = day + timedelta(hours=hour)
            for probe in (boundary - timedelta(microseconds=1), boundary):
                if start <= probe <= end:
                    probes.append(probe)
        day += timedelta(days=1)
    bands, unknown = set(), False
    for probe in probes:
        minute = probe.hour * 60 + probe.minute
        in_hours = 9 * 60 <= minute < 12 * 60 or 14 * 60 <= minute < 18 * 60
        if not in_hours:
            bands.add("idle")
            continue
        try:
            if calendar_workday is None:
                raise NotImplementedError()
            workday = calendar_workday(probe.date())
        except (NotImplementedError, ValueError, OverflowError):
            unknown = True
            bands.update(("idle", "peak"))
        else:
            bands.add("peak" if workday else "idle")
    reason = "节假日日历缺失或年份不受支持" if unknown else "预计跨空闲与高峰时段" if len(bands) > 1 else "北京时间自动判断"
    return [band for band in ("idle", "peak") if band in bands], reason


def pricing_rates(config, when=None, duration_seconds=0):
    if not isinstance(config, dict) or not config or config.get("kind") == "tokens":
        return [], "仅统计 Token"
    if "kind" not in config:
        rate = validate_pricing(config)
        return ([rate] if rate else []), "自定义固定价格"
    if config.get("kind") not in DEFAULT_PRICE_TEMPLATES:
        return [], "价格配置无效"
    rates = config.get("rates", DEFAULT_PRICE_TEMPLATES[config["kind"]])
    bands, reason = billing_periods(when, duration_seconds, config.get("period", "auto"))
    selected = [validate_pricing(rates.get(band)) for band in bands]
    if any(rate is None for rate in selected) or len({r["currency"] for r in selected}) != 1:
        return [], "价格或币种配置无效"
    return selected, reason


def pricing_cost(tokens, config, *, when=None, duration_seconds=0):
    rates, reason = pricing_rates(config, when, duration_seconds)
    costs = [token_cost(tokens, rate) for rate in rates]
    if not costs or any(cost is None for cost in costs):
        return None
    return dict(low=min(c["low"] for c in costs), high=max(c["high"] for c in costs),
                currency=costs[0]["currency"], reason=reason)


def request_cost(stats, config):
    """Only observed API requests incur charges; local cache never enters here."""
    logs = stats.get("request_log", [])
    if stats.get("requests") != len(logs):
        return None
    if not logs:
        return pricing_cost(dict(input_tokens=0, output_tokens=0, server_cached_tokens=0), config,
                            duration_seconds=None)
    costs = []
    for row in logs:
        start, end = row.get("started_at"), row.get("finished_at")
        try:
            when = datetime.fromtimestamp(start, BEIJING)
            duration = end - start if end is not None else row.get("elapsed_seconds")
        except (TypeError, ValueError, OverflowError, OSError):
            when, duration = None, None  # Older logs have no reliable billing time.
        cost = pricing_cost(usage_tokens(row.get("usage")), config, when=when, duration_seconds=duration)
        if cost is None:
            return None
        costs.append(cost)
    return add_costs(*costs)


def add_costs(*costs):
    if not costs or any(cost is None for cost in costs) or len({c["currency"] for c in costs}) != 1:
        return None
    return dict(low=sum(c["low"] for c in costs), high=sum(c["high"] for c in costs),
                currency=costs[0]["currency"], reason="；".join(dict.fromkeys(c.get("reason", "") for c in costs)))


def format_cost(cost):
    if cost is None:
        return "未知（仅统计 Token，或价格 / usage 不完整）"
    amount = f"{cost['low']:.4f}" if math.isclose(cost["low"], cost["high"], abs_tol=1e-10) else f"{cost['low']:.4f}–{cost['high']:.4f}"
    return amount + " " + cost["currency"]


def format_actual_costs(stats, config):
    if stats.get("engine") == "DeepL":
        return dict(trial=None, actual_task=None)
    trial_logs = [row for row in stats.get("request_log", []) if row.get("stage") == "trial"]
    trial = request_cost(dict(requests=len(trial_logs), request_log=trial_logs), config)
    actual = request_cost(stats, config)
    return dict(trial=trial, actual_task=actual)


def pricing_description(config):
    rates, reason = pricing_rates(config, duration_seconds=None)
    if not rates:
        return "仅统计 Token；不估算金额。"
    lines = [PRICE_SOURCES.get(config.get("kind"), "自定义价格") + "；" + reason]
    for rate in rates:
        cached = rate["cached_input"] if rate["cached_input"] is not None else "未知"
        lines.append(f"每百万 Token：未命中输入 {rate['input']}、缓存命中输入 {cached}、"
                     f"输出 {rate['output']} {rate['currency']}")
    return "\n".join(lines)


def sample_size(missing):
    return min(missing, max(8, min(60, round(math.sqrt(missing)))))


def stratum(key, context):
    length = len(key[0])
    dialogue = bool(context.get("speaker") or re.match(r"^[^:\n：]{1,30}[:：]\s", key[0]))
    return (key[1] or "other", "short" if length <= 40 else "medium" if length <= 200 else "long",
            "dialogue" if dialogue else "text")


def prepare_trial(texts, **options):
    """Read-only. The caller must obtain confirmation before run_trial()."""
    plan = tr.prepare_translation(texts, **options)
    groups = defaultdict(list)
    for key in plan["pending"]:
        groups[stratum(key, plan["context_by_key"][key])].append(key)
    count = max(sample_size(len(plan["pending"])), min(60, len(groups)))
    allocation = {group: 0 for group in groups}
    # Cover rare types/long prose first if there are more than 60 strata.
    order = sorted(groups, key=lambda g: (len(groups[g]), g))
    for group in order[:count]:
        allocation[group] = 1
    for _ in range(count - sum(allocation.values())):
        group = max((g for g in groups if allocation[g] < len(groups[g])),
                    key=lambda g: len(groups[g]) / (allocation[g] + 1))
        allocation[group] += 1
    rng = random.Random(0)
    samples = {group: rng.sample(groups[group], n) for group, n in allocation.items() if n}
    return dict(plan=plan, groups=dict(groups), samples=samples, sample_count=count,
                missing=len(plan["pending"]), unique=len(plan["unique"]), positions=len(texts),
                cache_positions=plan["metrics"].data["local_cache_positions"],
                cache_unique=sum(bool(plan["results"][indices[0]]) for indices in plan["unique"].values())
                if plan["source"] != plan["target"] or plan["source"] == "auto" else 0,
                identity_positions=plan["metrics"].data.get("identity_positions", 0),
                trial_draft_requests=sum(len(tr.translation_chunks(keys, plan["engine"])) for keys in samples.values()),
                draft_requests=len(tr.translation_chunks(plan["pending"], plan["engine"])))


def validate_pricing(prices):
    """Validate one flat price row, in currency per million tokens."""
    if not isinstance(prices, dict) or not prices:
        return None
    result = dict(currency=str(prices.get("currency", "")).strip())
    if not result["currency"]:
        return None
    for key in ("input", "output", "cached_input"):
        value = prices.get(key)
        if value is None or value == "":
            if key == "cached_input":
                result[key] = None
                continue
            return None
        try:
            value = float(value)
        except (ValueError, TypeError):
            return None
        if not math.isfinite(value) or value < 0:
            return None
        result[key] = value
    return result


def token_cost(tokens, prices):
    """Return a cost interval when cache usage or its discounted rate is missing."""
    prices = validate_pricing(prices)
    if prices is None or any(tokens.get(k) is None for k in ("input_tokens", "output_tokens")):
        return None
    inputs, outputs = tokens["input_tokens"], tokens["output_tokens"]
    cached, rate = tokens.get("server_cached_tokens"), prices["cached_input"]
    if cached is not None and not 0 <= cached <= inputs:
        return None
    if cached == 0:
        low_input = high_input = inputs * prices["input"]
    elif rate is not None and cached is not None:
        low_input = high_input = (inputs - cached) * prices["input"] + cached * rate
    elif rate is not None:
        low_input, high_input = sorted((inputs * rate, inputs * prices["input"]))
    else:
        # No discount price: report an upper bound, never pretend it is exact.
        low_input = (inputs - (cached if cached is not None else inputs)) * prices["input"]
        high_input = inputs * prices["input"]
    return dict(low=(low_input + outputs * prices["output"]) / 1_000_000,
                high=(high_input + outputs * prices["output"]) / 1_000_000,
                currency=prices["currency"])


def run_trial(trial, *, cancel_event=None, progress_callback=None, prices=None):
    """Call only after UI confirmation. Keep partial successes even on cancellation."""
    plan = trial["plan"]
    started = time.monotonic()
    translations = list(plan["results"])
    observed, reuse = {}, {}
    finished = 0
    for group, keys in trial["samples"].items():
        if cancel_event is not None and cancel_event.is_set():
            break
        indices = [plan["unique"][key][0] for key in keys]
        stats = {}

        def progress(current, total, preview):
            if progress_callback:
                progress_callback(finished + current, trial["sample_count"], "成本试译：" + preview)

        values = tr.batch_translate(
            [plan["texts"][i] for i in indices], source=plan["source"], target=plan["target"],
            engine=plan["engine"], text_types=[plan["text_types"][i] for i in indices],
            contexts=[plan["contexts"][i] for i in indices], project=plan["project"],
            mode=plan["mode"], review=plan["review"], review_only_issues=plan["review_only_issues"],
            low_cost=plan["low_cost"], ignore_cache=True, _profile=plan["profile"],
            stats=stats, cancel_event=cancel_event, progress_callback=progress,
            map_path=plan.get('map_path'))
        observed[group] = dict(stats=stats, sampled=len(keys), completed=sum(bool(v) for v in values))
        for key, value in zip(keys, values):
            if value:
                reuse[key] = value
                for index in plan["unique"][key]:
                    translations[index] = value
        finished += len(keys)
        # A failed route/probe should not trigger another API trial per stratum.
        if any(not value for value in values):
            break
    report = estimate(trial, observed, prices=prices)
    actual = {}
    for row in observed.values():
        actual = combine_run_stats(actual, row["stats"])
    failures = {}
    for group, row in observed.items():
        for local_index, reason in row["stats"].get("failures", {}).items():
            key = trial["samples"][group][local_index]
            for index in plan["unique"][key]:
                failures[index] = reason
    actual.update(failures=failures, failure_counts=dict(Counter(failures.values())))
    actual.update(positions=trial["positions"], unique=trial["unique"],
                  local_cache_positions=trial["cache_positions"],
                  elapsed_seconds=round(time.monotonic() - started, 3))
    actual["request_log"] = [dict(row, stage="trial") for row in actual.get("request_log", [])]
    return dict(translations=translations, reuse=reuse, report=report, observed=observed, stats=actual)


def combine_run_stats(first, second):
    """Keep actual trial charges in the run report when formal work follows."""
    if not first:
        return dict(second)
    result = dict(second)
    for field in ("requests", "retries", "prompt_characters", "review_items", "usage_responses",
                  "input_tokens", "output_tokens", "server_cached_tokens", "reasoning_tokens", "elapsed_seconds",
                  "billed_characters", "billed_character_responses"):
        a, b = first.get(field), second.get(field)
        result[field] = (a or 0) + (b or 0) if a is not None or b is not None else None
    result["request_log"] = first.get("request_log", []) + second.get("request_log", [])
    result["usage_field_responses"] = {
        field: first.get("usage_field_responses", {}).get(field, 0) + second.get("usage_field_responses", {}).get(field, 0)
        for field in (*TOKEN_FIELDS, "reasoning_tokens")}
    result["usage_complete"] = result["usage_responses"] == result["requests"]
    if result.get("engine") == "DeepL":
        result["usage_complete"] = None
        result["billed_characters_complete"] = result["billed_character_responses"] == result["requests"]
    return result


def estimate(trial, observed, *, prices=None, when=None):
    plan = trial["plan"]
    sums = {field: 0.0 for field in TOKEN_FIELDS}
    actual = {field: 0 for field in TOKEN_FIELDS}
    complete = {field: True for field in TOKEN_FIELDS}
    all_covered = True
    request_count, elapsed, measured_seconds, measured_requests = 0.0, 0.0, 0.0, 0
    remaining = []
    widest = 0.0
    rates, fixed_inputs, fixed_cached = {}, {}, {}
    variable_input, observed_input, variable_cached = 0.0, 0.0, 0.0
    details = []
    for group, keys in trial["groups"].items():
        record = observed.get(group)
        if not record or record["completed"] != record["sampled"]:
            all_covered = False
            for field in complete:
                complete[field] = False
            continue
        stats, sampled = record["stats"], record["sampled"]
        weight = len(keys) / sampled
        requests = stats.get("requests")
        measured_requests += requests or 0
        fields = stats.get("usage_field_responses", {})
        success_responses = sum(isinstance(row.get("usage"), dict) for row in stats.get("request_log", []))
        for field in sums:
            value = stats.get(field)
            # Missing even one response/field cannot be treated as zero.
            valid = (value is not None and requests is not None
                     and success_responses == requests and fields.get(field, 0) == requests)
            if valid:
                sums[field] += value * weight
                actual[field] += value
            else:
                complete[field] = False
        logs = stats.get("request_log", [])
        seconds = sum(row.get("elapsed_seconds", 0) for row in logs)
        elapsed += seconds * weight
        measured_seconds += seconds
        rates[group] = stats.get("review_items", 0) / sampled
        fixed_inputs[group] = {}
        fixed_cached[group] = {}
        # Separate the fixed prompt from the JSON payload using the measured
        # usage/character ratio, then budget fixed overhead per scheduled batch.
        # This normalization is approximate (tokenization differs by language).
        for phase in ("draft", "review"):
            phase_logs = [row for row in logs if row.get("phase") == phase and isinstance(row.get("usage"), dict)]
            fixed = []
            cached_fixed, cached_variable = [], 0.0
            for row in phase_logs:
                tokens = row["usage"].get("prompt_tokens")
                chars = row.get("prompt_characters", 0)
                if tokens is not None and chars:
                    fixed_tokens = tokens * max(0, 1 - row.get("payload_characters", chars) / chars)
                    fixed.append(fixed_tokens)
                    cached = row["usage"].get("prompt_cache_hit_tokens",
                        (row["usage"].get("prompt_tokens_details") or {}).get("cached_tokens"))
                    if cached is not None:
                        # Server cache is a prompt prefix: do not multiply a
                        # fixed cached scaffold once for every translated item.
                        cached_fixed.append(min(cached, fixed_tokens))
                        cached_variable += max(0, cached - fixed_tokens)
            fixed_inputs[group][phase] = statistics.mean(fixed) if fixed else 0
            fixed_cached[group][phase] = statistics.mean(cached_fixed) if cached_fixed else 0
            variable_cached += cached_variable * (weight - 1)
            phase_tokens = sum(row["usage"].get("prompt_tokens", 0) for row in phase_logs)
            variable_input += (phase_tokens - sum(fixed)) * (weight - 1)
        observed_input += stats.get("input_tokens") or 0
        if requests is None:
            all_covered = False
        else:
            retries = sum(row.get("attempt", 1) > 1 for row in logs)
            request_count += requests + retries * (weight - 1)
        sampled_keys = set(trial["samples"][group])
        remaining.extend(key for key in keys if key not in sampled_keys)
        lengths = [len(k[0]) for k in trial["samples"][group]]
        spread = statistics.pstdev(lengths) / max(1, statistics.mean(lengths))
        if weight > 1:
            widest = max(widest, min(1.0, max(.3, (1 + spread) / math.sqrt(sampled))))
        details.append(dict(type=group[0], length=group[1], dialogue=group[2],
                            population=len(keys), sampled=sampled, usage=stats.get("input_tokens")))
    # Preserve dispatcher order: grouping all long book pages together would
    # change length-limited batches and overstate formal request overhead.
    remaining_set = set(remaining)
    remaining = [key for key in plan["pending"] if key in remaining_set]
    future_batches = tr.translation_chunks(remaining, plan["engine"])
    request_count += len(future_batches)
    future_fixed, future_cached = 0.0, 0.0
    for batch in future_batches:
        groups = [stratum(key, plan["context_by_key"][key]) for key in batch]
        probability = 0.0
        if plan["review"]:
            probability = 1 - math.prod(1 - rates.get(group, 0) for group in groups)
        request_count += probability
        for phase, fraction in (("draft", 1), ("review", probability)):
            future_fixed += fraction * statistics.mean(fixed_inputs.get(g, {}).get(phase, 0) for g in groups)
            future_cached += fraction * statistics.mean(fixed_cached.get(g, {}).get(phase, 0) for g in groups)
    if complete["input_tokens"]:
        sums["input_tokens"] = observed_input + variable_input + future_fixed
        if complete["server_cached_tokens"] and observed_input:
            sums["server_cached_tokens"] = min(sums["input_tokens"],
                actual["server_cached_tokens"] + variable_cached + future_cached)
    values = {field: round(sums[field]) if complete[field] else None for field in sums}
    actual = {field: actual[field] if complete[field] else None for field in actual}
    if not trial["missing"]:
        values = {field: 0 for field in sums}
        actual = dict(values)
    ranges = {field: (max(actual.get(field) or 0, math.floor(value * (1 - widest))),
                      math.ceil(value * (1 + widest))) if value is not None else None
              for field, value in values.items()}
    if remaining and values["server_cached_tokens"] is not None:
        ranges["server_cached_tokens"] = (actual["server_cached_tokens"], ranges["input_tokens"][1])
    if not trial["missing"]:
        ranges = {field: (0, 0) for field in sums}
    workers = tr.ENGINE_WORKERS[plan["engine"]]
    seconds = (measured_seconds + (elapsed - measured_seconds) / workers
               if all_covered and (measured_requests or not trial["missing"]) else None)
    minimum_requests = measured_requests + len(future_batches)
    when = when or datetime.now(BEIJING)
    remaining_duration = max(0, seconds * 2 - measured_seconds) if seconds is not None else None
    trial_logs = [row for record in observed.values() for row in record["stats"].get("request_log", [])]
    counts = [record["stats"].get("requests") for record in observed.values()]
    trial_cost = request_cost(dict(requests=sum(counts) if all(c is not None for c in counts) else None,
                                   request_log=trial_logs), prices)
    remaining_tokens = {field: max(0, values[field] - actual[field])
                        if values[field] is not None and actual[field] is not None else None for field in sums}
    remaining_cost = pricing_cost(remaining_tokens, prices, when=when, duration_seconds=remaining_duration)
    cost = add_costs(trial_cost, remaining_cost)
    cost_range = None
    if cost is not None:
        lower_tokens = {f: max(0, ranges[f][0] - actual[f]) if ranges[f] and actual[f] is not None else None for f in sums}
        upper_tokens = {f: max(0, ranges[f][1] - actual[f]) if ranges[f] and actual[f] is not None else None for f in sums}
        lower_tokens["server_cached_tokens"] = upper_tokens["server_cached_tokens"] = None
        lower = pricing_cost(lower_tokens, prices, when=when, duration_seconds=remaining_duration)
        upper = pricing_cost(upper_tokens, prices, when=when, duration_seconds=remaining_duration)
        bounds_low, bounds_high = add_costs(trial_cost, lower), add_costs(trial_cost, upper)
        if bounds_low is not None and bounds_high is not None:
            cost_range = (bounds_low["low"], bounds_high["high"])
    return dict(tokens=values, token_ranges=ranges, actual_tokens=actual,
                requests=math.ceil(request_count) if all_covered else None,
                request_range=(minimum_requests, math.ceil(request_count * (1 + widest))) if all_covered else None,
                seconds=seconds, seconds_range=(max(measured_seconds, seconds * .5), seconds * 2)
                if seconds is not None else None,
                cost=cost, cost_range=cost_range, actual_cost=trial_cost,
                billing=dict(trial=trial_cost, remaining=remaining_cost, total=cost, as_of=when.isoformat()),
                strata=details, complete=all_covered, sample_count=sum(r["sampled"] for r in observed.values()),
                completed=sum(r["completed"] for r in observed.values()), strata_count=len(trial["groups"]),
                missing=trial["missing"], positions=trial["positions"], unique=trial["unique"],
                cache_positions=trial["cache_positions"], cache_unique=trial["cache_unique"],
                model=plan["profile"].get("model", plan["engine"]),
                source=plan["source"], target=plan["target"],
                mode=MODES.get(plan["mode"], "旧版配置"))


def format_report(report):
    def display(value, interval=None, suffix=""):
        if value is None:
            return "未知（usage 缺失或样本未完成）"
        text = f"{value:,.0f}{suffix}"
        return text + (f"（范围 {interval[0]:,.0f}–{interval[1]:,.0f}{suffix}）" if interval else "")
    lines = [f"{report['mode']} · {report['model']} · {report['source']} → {report['target']}",
             f"位置 {report['positions']:,} · 独立键 {report['unique']:,}",
             f"本地缓存 {report['cache_unique']:,} 键 / {report['cache_positions']:,} 位置；有效试译 {report['completed']} 键",
             f"完成分层 {len(report['strata'])}/{report['strata_count']}",
             "整批预计（含本次试译，试译成果会复用）："]
    for field, label in (("input_tokens", "输入 Token"), ("output_tokens", "输出 Token"),
                         ("server_cached_tokens", "服务端缓存命中 Token")):
        lines.append(label + "：" + display(report["tokens"][field], report["token_ranges"][field]))
    lines.append("请求次数：" + display(report["requests"], report["request_range"]))
    lines.append("耗时：" + display(report["seconds"], report["seconds_range"], " 秒"))
    if report["cost"]:
        cost = report["cost"]
        if "billing" in report:
            for key, label in (("trial", "试译费用（实际 usage）"), ("remaining", "预计剩余费用"), ("total", "预计总费用")):
                lines.append(label + "：" + format_cost(report["billing"][key]))
        else:
            lines.append("预计总费用：" + format_cost(cost))
        if report["cost_range"]:
            low, high = report["cost_range"]
            lines.append(f"含用量浮动范围：{low:.4f}–{high:.4f} {cost['currency']}")
        lines.append("计费时段：" + cost.get("reason", "自定义固定价格"))
    else:
        if "billing" in report:
            lines.append("试译费用（实际 usage）：" + format_cost(report["billing"]["trial"]))
            lines.append("预计剩余费用：" + format_cost(report["billing"]["remaining"]))
        lines.append("预计总费用：未知；没有可靠价格配置或完整 usage，仅展示可用 Token 预估。")
    lines.append("范围是规划参考，不是报价或统计置信区间；提示开销按正式批次近似折算。"
                 "未出现的精翻、重试及网络波动仍可能增加消耗。")
    return "\n".join(lines)
