#!/usr/bin/env python3
"""Generate a short AI coaching analysis for each of the day's activities,
using the enriched activity/metrics JSON plus training_context.md for
persistent grounding (goal, phase, methodology, known risk factors).

Runs between split_garmin_json.py and render_summary_md.py in the daily
pipeline: needs the day's enriched activity JSON to already exist, and
render_summary_md.py picks up the "ai_analysis" field this writes.

Supports five providers -- flip between them with --provider:

    python generate_ai_analysis.py --date 2026-10-06 --provider gemini
    python generate_ai_analysis.py --date 2026-10-06 --provider anthropic
    python generate_ai_analysis.py --date 2026-10-06 --provider groq
    python generate_ai_analysis.py --date 2026-10-06 --provider deepseek
    python generate_ai_analysis.py --date 2026-10-06 --provider github

Requires GEMINI_API_KEY, ANTHROPIC_API_KEY, GROQ_API_KEY, DEEPSEEK_API_KEY, or GITHUB_TOKEN.
"""
import os
import argparse
import datetime
import json
import os
import re
import sys
import time
import csv
import io
import urllib.parse
import urllib.request

from render_summary_md import _find_dated_activity_file, _load_json

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # python-dotenv is not installed in CI/CD; relying on shell/GitHub Actions environment

DEFAULT_MODELS = {
    "gemini": "gemini-3.8-flash",
    "anthropic": "claude-sonnet-5",
    "groq": "openai/gpt-oss-120b",  # llama-3.3-70b-versatile was decommissioned 2026-08-16
    "deepseek": "deepseek-chat",  # Options: "deepseek-chat", "deepseek-reasoner"
    "github": "openai/gpt-4o",  # Dead: GitHub Models was fully retired 2026-07-30. Do not use.
}

PROVIDER_CONFIGS = {
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "api_key_env": "GROQ_API_KEY",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "api_key_env": "DEEPSEEK_API_KEY",
    },
    "github": {
        "base_url": "https://models.github.ai/inference",
        "api_key_env": "GITHUB_TOKEN",
    },
}

MAX_OUTPUT_TOKENS = 600
AI_ANALYSIS_VERSION = 2

SYSTEM_PREFIX = """You are Onin's endurance running coach. Write a short, specific analysis of a single workout, grounded in the actual data. Avoid generic praise, canned templates, and manufactured concerns. Write 2–4 complete sentences; never end mid-sentence.

Workout-analysis rules:
- For any structured workout, assess the prescribed work block(s) from supplied main_set data, not from whole-activity average pace or HR. Whole-activity averages include warm-up, strides, recoveries, and cooldown and are context only; they must not be compared with work-block targets.
- A continuous work block can be a valid main_set even when it is a single split (for example, one 20-minute threshold rep). Do not require two or more reps to recognize it.
- Compare the main-set pace/HR with a prescribed target only when that target is explicitly supported by the workout prescription or durable coaching context. If main-set data is missing, say execution cannot be verified; do not infer a miss from overall averages.
- interval_drift.pace_ef_drift_pct is a change in pace/efficiency across reps, not the percentage by which the rep pace missed its target. Interpret it alongside rep paces and HR/power changes; do not conflate the measures.
- Do not claim the workout's cardiovascular load came mainly from HR spikes, or attribute drift to heat/fatigue, unless the supplied evidence supports it.
- Treat readiness_that_day as the morning readiness score, not a post-run readiness snapshot.
- When readiness.snapshots is present, the top-level readiness fields remain the canonical morning snapshot. Use compact snapshots only to compare same-day Garmin readings; factor_overrides contains only values that differ from morning factors. Do not interpret a post-exercise score as pre-run readiness or infer causation from the score change alone.

Durable coaching context (goal, current phase, methodology, and known risk factors to watch for):

"""

READINESS_SYSTEM_PREFIX = """You are Onin's practical, data-driven endurance running coach. No activity has been logged yet today. Use the exact session scheduled for the target date in the relevant training-plan week included in the durable context; do not substitute the generic typical weekly schedule when an exact dated session exists.

Produce concise, actionable pre-workout coaching guidance (about 4-7 short sentences or compact bullets) that answers:
1. Decision: proceed as planned, make a specific adjustment, or prioritize recovery.
2. Workout execution: state the planned warm-up, main-set reps and pace/effort, recovery intervals, and cool-down when the plan supplies them. Preserve the workout's purpose; do not invent missing prescriptions or change the plan silently.
3. Readiness rationale: use the actual available sleep, sleep trend, HRV vs baseline/balanced band, resting-HR trend, recovery time, load/ACWR, and recent training. Distinguish meaningful patterns from isolated/mild signals and do not treat the readiness score alone as decisive.
4. In-session guardrails: explain what to monitor and give a concrete fallback if warm-up effort, HR response, fatigue, or symptoms are abnormal. Account for early-morning heat/humidity where relevant, and prioritize effort over rigid pace when conditions warrant.

Be specific to today's actual session and data, not generic encouragement. Do not fabricate metrics, weather, workout details, or certainty. If the exact dated session or a needed metric is unavailable, state that briefly and give only the guidance the evidence supports. The plan remains the source of truth; recommendations are guidance, not silent plan edits. Pain, illness, or unusual symptoms override automated guidance.

Durable coaching context (goal, current phase, methodology, risk factors, and dated training plan):

"""




TRAINING_PLAN_URL = (
    "https://docs.google.com/spreadsheets/d/e/"
    "2PACX-1vTv8AJfthvUUbO3w8H5H8cBQ2Mq0t1-huuJnE-wo9vZVYYRJ-9s14pLUw9NQlGidPqOeIeDubRdCWaH/"
    "pubhtml?gid=810767784&single=true"
)


def _published_sheet_csv_url(sheet_url: str) -> str:
    """Convert a published Google Sheets HTML URL to its CSV export URL."""
    parsed = urllib.parse.urlparse(sheet_url)
    query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    query["output"] = "csv"
    query.pop("single", None)
    path = parsed.path
    if path.endswith("/pubhtml"):
        path = path[:-len("/pubhtml")] + "/pub"
    elif not path.endswith("/pub"):
        raise ValueError("Expected a published Google Sheets URL ending in /pubhtml or /pub")
    return urllib.parse.urlunparse(parsed._replace(path=path, query=urllib.parse.urlencode(query)))


def _fetch_published_training_plan(sheet_url: str = TRAINING_PLAN_URL, date_str: str | None = None) -> str:
    """Fetch the public plan as CSV and render it as a compact Markdown table."""
    request = urllib.request.Request(
        _published_sheet_csv_url(sheet_url),
        headers={"User-Agent": "garmin-logger-training-context/1.0"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        raw = response.read().decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(raw)))
    while rows and not any(cell.strip() for cell in rows[-1]):
        rows.pop()
    if not rows:
        raise ValueError("Published training plan CSV was empty")

    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    if date_str:
        target = datetime.date.fromisoformat(date_str)
        # Keep only the week row whose date/range contains the requested date.
        selected = []
        month_pattern = r"(?i)\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:,?\s*(\d{4}))?"
        for row in rows[1:]:
            searchable = " ".join(row[:4])
            dates = []
            for match in re.finditer(month_pattern, searchable):
                month = datetime.datetime.strptime(match.group(1).title(), "%b").month
                year = int(match.group(3)) if match.group(3) else target.year
                try:
                    dates.append(datetime.date(year, month, int(match.group(2))))
                except ValueError:
                    pass
            for match in re.finditer(r"\b20\d{2}-\d{2}-\d{2}\b", searchable):
                try:
                    dates.append(datetime.date.fromisoformat(match.group(0)))
                except ValueError:
                    pass
            hit = target in dates or any(a <= target <= b for a, b in zip(dates, dates[1:]))
            if hit:
                selected.append(row)
        if not selected:
            raise ValueError(f"Could not identify the plan row for {date_str}; refusing to send the whole plan")
        rows = [rows[0]] + selected

    def cell(value):
        return value.strip().replace("|", "\\|").replace("\r\n", "<br>").replace("\n", "<br>")

    lines = [
        "| " + " | ".join(cell(value) for value in rows[0]) + " |",
        "| " + " | ".join("---" for _ in rows[0]) + " |",
    ]
    for row in rows[1:]:
        if any(value.strip() for value in row):
            lines.append("| " + " | ".join(cell(value) for value in row) + " |")
    return "\n".join(lines)


def _compact_context(context_text: str, date_str: str) -> str:
    """Keep durable coaching guidance plus the plan week relevant to this date."""
    plan_marker = "# BHM 2027 Training Plan"
    if plan_marker not in context_text:
        return context_text.strip()

    durable, plan = context_text.split(plan_marker, 1)
    durable, plan = durable.strip(), plan.strip()
    week_matches = list(re.finditer(r"(?m)^## W\d+ · ([A-Za-z]{3}) (\d{1,2}) ·[^\n]*", plan))
    if not week_matches:
        # training_context.md now links to the live plan rather than embedding
        # dated workout rows. Fetch the published sheet so AI coaching still
        # receives the actual workout prescriptions.
        sheet_match = re.search(r"https://docs\.google\.com/spreadsheets/d/e/[^\s)]+", plan)
        sheet_url = sheet_match.group(0).rstrip("]>,.") if sheet_match else TRAINING_PLAN_URL
        try:
            live_plan = _fetch_published_training_plan(sheet_url, date_str)
        except Exception as exc:
            print(
                f"[generate_ai_analysis] Could not fetch live training plan ({exc}); "
                "continuing with the plan overview only.",
                file=sys.stderr,
            )
            live_plan = ""
        pieces = [durable]
        if live_plan:
            pieces.append("# Live BHM 2027 training plan — relevant row\n" + (plan.splitlines()[0] if plan.splitlines() else "Source of truth: the updated BHM 2027 Plan spreadsheet.") + "\n\n" + live_plan)
        return "\n\n".join(pieces)

    target_date = datetime.date.fromisoformat(date_str)
    matching_week = None
    for index, match in enumerate(week_matches):
        month_name, day = match.group(1), int(match.group(2))
        year = 2027 if month_name in ("Jan", "Feb") else 2026
        try:
            week_start = datetime.date(year, datetime.datetime.strptime(month_name, "%b").month, day)
        except ValueError:
            continue
        if week_start <= target_date <= week_start + datetime.timedelta(days=6):
            week_end = week_matches[index + 1].start() if index + 1 < len(week_matches) else len(plan)
            matching_week = plan[match.start():week_end].strip()
            break

    overview = plan[:week_matches[0].start()].strip()
    pieces = [durable]
    if overview:
        pieces.append("# BHM 2027 plan overview\n" + overview)
    if matching_week:
        pieces.append("# Relevant training week\n" + matching_week)
    return "\n\n".join(pieces)


def _parse_clock_seconds(value):
    """Parse Garmin split durations/pace strings such as '3:00' or '5:08'."""
    if not isinstance(value, str):
        return None
    parts = value.split(":")
    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        return None
    if len(numbers) == 2:
        return numbers[0] * 60 + numbers[1]
    if len(numbers) == 3:
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    return None


def _format_clock_pace(seconds):
    minutes = int(seconds // 60)
    remainder = int(round(seconds - minutes * 60))
    if remainder >= 60:
        minutes += 1
        remainder = 0
    return f"{minutes}:{remainder:02d}"


def _main_set_summary(activity):
    """Extract the principal work block, excluding warm-up, strides, recoveries,
    and cooldown. A single continuous work split is valid (e.g. 20-minute
    threshold); multiple reps are not required."""
    splits = activity.get("splits")
    if not isinstance(splits, dict):
        return None
    columns, rows = splits.get("columns"), splits.get("data")
    if not isinstance(columns, list) or not isinstance(rows, list):
        return None
    col = {name: i for i, name in enumerate(columns)}
    if not all(name in col for name in ("step_type", "time", "avg_pace")):
        return None

    def cell(row, name):
        idx = col.get(name)
        return row[idx] if idx is not None and idx < len(row) else None

    active = [
        row for row in rows
        if isinstance(row, list)
        and col["step_type"] < len(row)
        and str(row[col["step_type"]]).upper() in ("ACTIVE", "INTERVAL")
    ]
    if not active:
        return None

    def duration(row):
        return _parse_clock_seconds(cell(row, "time")) or 0

    # Prefer Garmin's workout step index: it separates short strides from the
    # actual continuous/interval work even though both are marked ACTIVE.
    step_col = col.get("workout_step_index")
    groups = {}
    if step_col is not None:
        for row in active:
            key = cell(row, "workout_step_index")
            if key is not None:
                groups.setdefault(key, []).append(row)

    # If indexes are absent, group longer work reps separately from strides.
    if not groups:
        for row in active:
            key = "long" if duration(row) >= 60 else "short"
            groups.setdefault(key, []).append(row)
    if not groups:
        return None

    primary = max(groups.values(), key=lambda group: sum(duration(row) for row in group))
    primary_duration = sum(duration(row) for row in primary)
    work_rows = list(primary)
    for group in groups.values():
        if group is primary:
            continue
        group_durations = [duration(row) for row in group]
        group_total = sum(group_durations)
        if group_durations and min(group_durations) >= 60 and group_total >= primary_duration * 0.25:
            work_rows.extend(group)
    reps = []
    for row in work_rows:
        pace = cell(row, "avg_pace")
        pace_seconds = _parse_clock_seconds(pace)
        rep_duration = duration(row)
        if pace_seconds is None or rep_duration <= 0:
            continue
        rep = {"duration": cell(row, "time"), "pace": pace}
        hr = cell(row, "avg_hr")
        if hr is not None:
            rep["avg_hr"] = hr
        reps.append((pace_seconds, rep, rep_duration))
    if not reps:
        return None

    pace_seconds = [item[0] for item in reps]
    durations = [item[1]["duration"] for item in reps]
    total_seconds = sum(item[2] for item in reps)
    result = {
        "work_reps": len(reps),
        "total_work_duration": _format_clock_pace(total_seconds),
        "rep_paces": [item[1]["pace"] for item in reps],
        "average_rep_pace": _format_clock_pace(
            sum(item[0] * item[2] for item in reps) / total_seconds
        ),
        "pace_range": [
            _format_clock_pace(min(pace_seconds)),
            _format_clock_pace(max(pace_seconds)),
        ],
    }
    if len(set(durations)) == 1:
        result["rep_duration"] = durations[0]
    if all("avg_hr" in item[1] for item in reps):
        result["rep_avg_hr"] = [item[1]["avg_hr"] for item in reps]
        result["time_weighted_avg_hr"] = round(
            sum(float(item[1]["avg_hr"]) * item[2] for item in reps) / total_seconds
        )
    return result

def _build_prompt(activity, metrics):
    fields = (
        "name", "type", "distance", "time", "avg_pace", "avg_hr", "max_hr",
        "training_effect", "interval_drift", "performance_condition",
        "stamina", "body_battery_impact", "load",
    )
    trimmed_activity = {k: activity[k] for k in fields if k in activity}
    main_set = _main_set_summary(activity)
    if main_set:
        trimmed_activity["main_set"] = main_set

    readiness = (metrics or {}).get("readiness") or {}
    trimmed_readiness = {
        k: readiness[k]
        for k in ("score", "level", "feedback", "resting_hr", "sleep_score", "recovery_hours", "snapshots")
        if k in readiness
    }

    return json.dumps({"activity": trimmed_activity, "readiness_that_day": trimmed_readiness}, indent=2)


def _build_readiness_prompt(metrics, date_str):
    weekday = datetime.date.fromisoformat(date_str).strftime("%A")
    readiness = (metrics or {}).get("readiness") or {}
    load = (metrics or {}).get("load") or {}
    trimmed_readiness = {
        k: readiness[k]
        for k in (
            "score", "level", "feedback", "resting_hr", "hrv_last_night_avg_ms",
            "hrv_7_day_avg_ms", "hrv_status", "sleep_hours", "sleep_score",
            "recovery_hours", "factor_details", "snapshots",
        )
        if k in readiness
    }
    trimmed_load = {
        k: load[k]
        for k in ("acute_load", "chronic_load", "acwr", "acwr_status", "load_focus", "vo2_max")
        if k in load
    }
    return json.dumps(
        {"day_of_week": weekday, "readiness": trimmed_readiness, "load": trimmed_load},
        indent=2,
    )


def _call_openai_compatible(
    model: str,
    system: str,
    user_content: str,
    base_url: str,
    api_key_env: str,
) -> str:
    """Generic caller for OpenAI-compatible providers (Groq, DeepSeek, GitHub Models, OpenRouter)."""
    from openai import OpenAI

    api_key = os.environ.get(api_key_env)
    if not api_key:
        raise RuntimeError(f"{api_key_env} is not set.")

    # Own retries so Groq's retry-after guidance is honored instead of the
    # SDK retrying 429s with its generic backoff.
    client = OpenAI(base_url=base_url, api_key=api_key, timeout=60.0, max_retries=0)

    # Normalize model string for GitHub Models if namespace omitted
    if "github" in base_url and "/" not in model:
        model = f"openai/{model}"

    # Expand token limit for reasoning models to accommodate internal thinking steps
    max_tokens = 4000 if "reasoner" in model or "r1" in model.lower() else MAX_OUTPUT_TOKENS

    # Groq reports the delay for token-per-minute 429s in either the
    # Retry-After header or its error text (e.g. "try again in 727.5ms").
    # Retry only transient rate limits; don't waste attempts on auth/bad requests.
    max_attempts = 4 if "groq.com" in base_url else 1
    for attempt in range(1, max_attempts + 1):
        try:
            response = client.chat.completions.create(
                model=model,
                max_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_content},
                ],
            )
            if hasattr(response, "choices") and response.choices:
                content = response.choices[0].message.content
                if content and content.strip():
                    return content.strip()
            raise RuntimeError(f"Empty response from {base_url} (model={model}): {response}")
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code is None:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
            message = str(exc)
            is_rate_limit = status_code == 429 or "rate_limit_exceeded" in message or "Rate limit reached" in message
            if not ("groq.com" in base_url and is_rate_limit and attempt < max_attempts):
                raise

            delay = None
            response_obj = getattr(exc, "response", None)
            headers = getattr(response_obj, "headers", None)
            if headers:
                retry_after = headers.get("retry-after") or headers.get("Retry-After")
                if retry_after:
                    try:
                        delay = float(retry_after)
                    except (TypeError, ValueError):
                        delay = None
            if delay is None:
                retry_match = re.search(r"try again in\s+([0-9]+(?:\.[0-9]+)?)\s*(ms|milliseconds?|s|seconds?)", message, re.IGNORECASE)
                if retry_match:
                    delay = float(retry_match.group(1))
                    if retry_match.group(2).lower().startswith("ms"):
                        delay /= 1000.0
            if delay is None:
                delay = min(2 ** (attempt - 1), 8.0)

            # Avoid a zero-delay tight loop, while respecting provider guidance.
            delay = max(0.25, min(delay, 60.0))
            print(
                f"[generate_ai_analysis] Groq rate limit for model '{model}' "
                f"(attempt {attempt}/{max_attempts}); retrying in {delay:.2f}s.",
                file=sys.stderr,
            )
            time.sleep(delay)

    # An empty response must raise, not return "" -- a silent empty return
    # looks like success (exit code 0) to the shell, so the `provider_a ||
    # provider_b` fallback in the workflow YAML never triggers and nothing
    # gets generated with no visible error at all.
    raise RuntimeError(f"Empty response from {base_url} (model={model}): {response}")


def _require_nonempty(text: str, source: str) -> str:
    """A silently-empty result looks like success (exit code 0) to the
    shell, so the `provider_a || provider_b` fallback in the workflow YAML
    never triggers and nothing gets generated with no visible error. Every
    provider caller must raise on empty output, not return "" quietly."""
    text = (text or "").strip()
    if not text:
        raise RuntimeError(f"Empty response from {source}")
    return text


def _call_anthropic(model: str, system: str, user_content: str) -> str:
    import anthropic
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY not set")
    client = anthropic.Anthropic(api_key=api_key, max_retries=5)
    response = client.messages.create(
        model=model,
        max_tokens=MAX_OUTPUT_TOKENS,
        system=system,
        messages=[{"role": "user", "content": user_content}],
    )
    parts = [block.text for block in response.content if getattr(block, "type", None) == "text"]
    return _require_nonempty("".join(parts), f"anthropic:{model}")


def _call_gemini(model: str, system: str, user_content: str) -> str:
    from google import genai
    from google.genai import types
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not set")
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(
                attempts=5,
                initial_delay=1.0,
                max_delay=20.0,
                exp_base=2.0,
                # A 429 quota-exhaustion response will not recover during this run; let the workflow fall back.
                http_status_codes=[408, 500, 502, 503, 504],
            ),
        ),
    )

    thinking_cfg = (
        types.ThinkingConfig(thinking_level="low")
        if "gemini-3" in model
        else types.ThinkingConfig(thinking_budget=0)
    )

    response = client.models.generate_content(
        model=model,
        contents=user_content,
        config=types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=MAX_OUTPUT_TOKENS,
            thinking_config=thinking_cfg,
        ),
    )
    return _require_nonempty(response.text, f"gemini:{model}")


def execute_provider_call(provider: str, model: str, system: str, user_content: str) -> str:
    """Routes provider call to native SDK or generic OpenAI-compatible function."""
    if provider == "gemini":
        return _call_gemini(model, system, user_content)
    elif provider == "anthropic":
        return _call_anthropic(model, system, user_content)
    elif provider in PROVIDER_CONFIGS:
        cfg = PROVIDER_CONFIGS[provider]
        return _call_openai_compatible(
            model=model,
            system=system,
            user_content=user_content,
            base_url=cfg["base_url"],
            api_key_env=cfg["api_key_env"],
        )
    else:
        raise ValueError(f"Unsupported provider: {provider}")


def generate_for_activity(provider, model, context_text, activity, metrics):
    prompt = _build_prompt(activity, metrics)
    system = SYSTEM_PREFIX + context_text
    user_content = f"Today's workout data:\n\n{prompt}"
    return execute_provider_call(provider, model, system, user_content)


def generate_readiness_analysis(provider, model, context_text, metrics, date_str):
    prompt = _build_readiness_prompt(metrics, date_str)
    system = READINESS_SYSTEM_PREFIX + context_text
    user_content = f"Today's readiness data (no activity logged yet):\n\n{prompt}"
    return execute_provider_call(provider, model, system, user_content)


def _run_readiness_mode(args, model, context_text, metrics, metrics_path):
    if not isinstance(metrics, dict) or not metrics.get("readiness"):
        print("[generate_ai_analysis] No activity and no readiness data for this date -- nothing to do.", file=sys.stderr)
        return

    readiness = metrics["readiness"]
    if readiness.get("ai_analysis") and readiness.get("ai_analysis_version") == AI_ANALYSIS_VERSION and not args.force:
        print("[generate_ai_analysis] Readiness analysis already set for this date -- skipping (use --force to regenerate).", file=sys.stderr)
        return

    try:
        analysis = generate_readiness_analysis(args.provider, model, context_text, metrics, args.date)
    except Exception as e:
        # A genuine failure, not "nothing to do" -- must exit non-zero so
        # the `provider_a || provider_b` fallback in the workflow YAML
        # actually triggers, the same reason every provider caller now
        # raises instead of returning "" on empty output.
        print(f"[generate_ai_analysis] {args.provider} call failed for readiness analysis: {e}", file=sys.stderr)
        sys.exit(1)
    if not analysis:
        print(f"[generate_ai_analysis] {args.provider} returned an empty readiness analysis.", file=sys.stderr)
        sys.exit(1)

    readiness["ai_analysis"] = analysis
    readiness["ai_analysis_provider"] = f"{args.provider}:{model}"
    readiness["ai_analysis_version"] = AI_ANALYSIS_VERSION
    print(f"[generate_ai_analysis] Generated readiness-based analysis via {args.provider} (no activity logged yet).", file=sys.stderr)

    with open(metrics_path, "w", encoding="utf-8") as f:
        json.dump(metrics, f, indent=2, ensure_ascii=False)
        f.write("\n")

    latest_metrics_path = os.path.join(args.data_dir, "latest_metrics.json")
    if os.path.exists(latest_metrics_path):
        latest_metrics = _load_json(latest_metrics_path)
        if isinstance(latest_metrics, dict) and latest_metrics.get("date") == args.date:
            latest_metrics.setdefault("readiness", {})["ai_analysis"] = analysis
            latest_metrics["readiness"]["ai_analysis_provider"] = f"{args.provider}:{model}"
            latest_metrics["readiness"]["ai_analysis_version"] = AI_ANALYSIS_VERSION
            with open(latest_metrics_path, "w", encoding="utf-8") as f:
                json.dump(latest_metrics, f, indent=2, ensure_ascii=False)
                f.write("\n")


def main():
    default_date = datetime.datetime.now().strftime("%Y-%m-%d")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--date", default=default_date, help="YYYY-MM-DD (defaults to today)")
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--context", default="training_context.md")
    parser.add_argument(
        "--provider",
        choices=("gemini", "anthropic", "groq", "deepseek", "github"),
        default="groq",
    )
    parser.add_argument("--model", default=None, help="Defaults per-provider if not given")
    parser.add_argument("--force", action="store_true", help="Regenerate even if ai_analysis already set")
    args = parser.parse_args()

    model = args.model or DEFAULT_MODELS[args.provider]

    key_map = {
        "gemini": "GEMINI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "groq": "GROQ_API_KEY",
        "deepseek": "DEEPSEEK_API_KEY",
        "github": "GITHUB_TOKEN",
    }
    key_var = key_map[args.provider]

    # Support token aliases for GitHub
    if args.provider == "github" and not os.environ.get("GITHUB_TOKEN"):
        token_alias = os.environ.get("GH_MODELS_TOKEN") or os.environ.get("GH_TOKEN")
        if token_alias:
            os.environ["GITHUB_TOKEN"] = token_alias

    if not os.environ.get(key_var):
        print(f"[generate_ai_analysis] {key_var} not set -- skipping.", file=sys.stderr)
        sys.exit(1)

    if not os.path.exists(args.context):
        print(f"[generate_ai_analysis] {args.context} not found -- skipping.", file=sys.stderr)
        return

    with open(args.context, "r", encoding="utf-8") as f:
        raw_context = f.read()
    context_text = _compact_context(raw_context, args.date)

    # Build date-specific metrics path safely
    date_parts = args.date.split("-")
    if len(date_parts) >= 2:
        metrics_path = os.path.join(args.data_dir, date_parts[0], date_parts[1], f"{args.date}_metrics.json")
    else:
        metrics_path = os.path.join(args.data_dir, f"{args.date}_metrics.json")

    metrics = _load_json(metrics_path) if os.path.exists(metrics_path) else None

    activity_path = _find_dated_activity_file(args.data_dir, args.date)
    activities_payload = _load_json(activity_path) if activity_path else None

    if isinstance(activities_payload, list):
        activities = activities_payload
    elif isinstance(activities_payload, dict):
        activities = activities_payload.get("activities")
    else:
        activities = None

    if not isinstance(activities, list) or not activities:
        _run_readiness_mode(args, model, context_text, metrics, metrics_path)
        return

    changed = False
    failed = False
    for activity in activities:
        if not isinstance(activity, dict):
            continue
        if activity.get("ai_analysis") and activity.get("ai_analysis_version") == AI_ANALYSIS_VERSION and not args.force:
            continue
        try:
            analysis = generate_for_activity(args.provider, model, context_text, activity, metrics)
        except Exception as e:
            # Keep going so other activities can still succeed, and remember
            # to exit non-zero at the end so the workflow's fallback
            # provider runs (it skips activities that already have analysis).
            print(f"[generate_ai_analysis] {args.provider} call failed for '{activity.get('name')}': {e}", file=sys.stderr)
            failed = True
            continue

        if analysis:
            activity["ai_analysis"] = analysis
            activity["ai_analysis_provider"] = f"{args.provider}:{model}"
            changed = True
            print(f"[generate_ai_analysis] Generated analysis for '{activity.get('name')}' via {args.provider}.", file=sys.stderr)

    if not changed:
        if failed:
            sys.exit(1)
        return

    with open(activity_path, "w", encoding="utf-8") as f:
        json.dump(activities_payload, f, indent=2, ensure_ascii=False)
        f.write("\n")

    latest_path = os.path.join(args.data_dir, "latest_activities.json")
    if os.path.exists(latest_path):
        latest_payload = _load_json(latest_path)
        if isinstance(latest_payload, dict) and latest_payload.get("date") == args.date:
            with open(latest_path, "w", encoding="utf-8") as f:
                json.dump(activities_payload, f, indent=2, ensure_ascii=False)
                f.write("\n")

    # Partial progress is saved above; now signal that something still
    # failed so the fallback provider picks up the remainder.
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()