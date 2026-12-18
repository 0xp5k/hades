"""Read provider-reported endings and usage from saved logs. Never grade research from a transcript."""
import json
import math
import re
import stat
from functools import lru_cache

# Keep I/O bounded even for verbose logs. Cache only aggregate metadata, never messages.
TAIL = 128 * 1024
FOOTER = re.compile(rb"(?im)^tokens used[ \t]*\r?\n([0-9]{1,15}|[0-9]{1,3}(?:,[0-9]{3}){1,4})\Z")


def _ending(event):
    """Provider-reported end of the last turn. This never grades a claim."""
    kind = event.get("type")
    if kind == "turn.completed":
        return "completed"
    if kind == "turn.failed":
        return "failed"
    if kind != "result":
        return "unknown"
    reason, subtype, stop = (event.get(k) for k in ("terminal_reason", "subtype", "stop_reason"))
    if any(v is not None and not isinstance(v, str) for v in (reason, subtype, stop)):
        return "unknown"
    if "is_error" in event and type(event["is_error"]) is not bool:
        return "unknown"
    if (reason in ("budget_exhausted", "max_turns") or subtype in ("error_max_budget_usd", "error_max_turns")
            or stop in ("max_tokens", "model_context_window_exceeded")):
        return "limited"
    if (event.get("is_error") is True or (subtype or "").startswith("error_")
            or reason in ("model_error", "api_error", "image_error", "turn_setup_failed")):
        return "failed"
    if (reason and reason != "completed") or (stop and stop not in ("end_turn", "stop_sequence")):
        return "other_stop"
    return "completed" if reason == "completed" or subtype == "success" else "unknown"


def _sum_tokens(records, kind):
    totals = dict(input=0, cache=0, output=0)
    for record in records:
        parts = _parts(kind, record)
        if parts is None:
            return None
        for key in totals:
            totals[key] += parts[key]
    return totals


def _report_tail(tail, truncated=False):
    """Read final metadata only. Never retain messages, session IDs or error text."""
    tail = tail.rstrip()
    footer = FOOTER.search(tail)
    if footer:
        return {"unsplit": int(footer[1].replace(b",", b""))}, {}, "unknown"
    lines = tail.splitlines()
    if not lines or not lines[-1].lstrip().startswith(b"{"):
        return None, {}, "unknown"
    try:
        last = json.loads(lines[-1])
    except (ValueError, RecursionError):
        return None, {}, "unknown"
    kind = last.get("type")
    ending = _ending(last)
    if kind not in ("turn.completed", "result"):
        return None, {}, ending

    # Mixed CLI output may include prose and intermediate JSON events.
    marker = b'"turn.completed"' if kind == "turn.completed" else b'"result"'
    events = []
    for raw in lines[:-1]:
        if marker not in raw or not raw.lstrip().startswith(b"{"):
            continue
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            return None, {}, ending
        if event.get("type") == kind:
            events.append(event)
    events.append(last)

    def turn_counts():
        return None if truncated else _sum_tokens((e.get("usage") for e in events), kind)

    if kind == "turn.completed":
        return turn_counts(), {}, ending

    # A reset or a concatenated session can restart cumulative counters.
    if any(e.get("session_id") != last.get("session_id") for e in events):
        return None, {}, ending
    shares = _shares(last)
    if ending in ("limited", "failed") and not any(shares.values()):
        # A final crash can erase prior spend. Keep the most recent nonzero
        # estimate for this session, without adding cumulative values together.
        for prior in reversed(events[:-1]):
            earlier = _shares(prior)
            if any(earlier.values()):
                shares = earlier
                break
    # Per-model counters cover the whole session including subagents. Only
    # fall back to adding per-turn usage when we can see the entire stream.
    counts = _model_tokens(last)
    if counts is None or (ending in ("limited", "failed") and not any(counts.values())):
        counts = turn_counts()
    return counts, shares, ending


def summary(tail, truncated=False):
    return _report_tail(tail, truncated)[0]


def costs(tail):
    return _report_tail(tail)[1]


def _model_tokens(event):
    models = event.get("modelUsage") or event.get("model_usage")
    if not isinstance(models, dict) or not models:
        return None

    def records():
        for model in models.values():
            if not isinstance(model, dict):
                yield None
                return
            yield dict(input_tokens=model.get("inputTokens"), output_tokens=model.get("outputTokens"),
                       cache_read_input_tokens=model.get("cacheReadInputTokens", 0),
                       cache_creation_input_tokens=model.get("cacheCreationInputTokens", 0))

    return _sum_tokens(records(), "result")


def _parts(kind, counts):
    if not isinstance(counts, dict):
        return None
    keys = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    incoming, outgoing, cached, read, written = values = [counts.get(k, 0) for k in keys]
    if not all(k in counts for k in keys[:2]) or not all(type(v) is int and 0 <= v < 10**15 for v in values):
        return None
    if kind == "turn.completed":
        # The cached portion is included in input for turn summaries.
        if cached > incoming or read or written:
            return None
        return {"input": incoming - cached, "cache": cached, "output": outgoing}
    # In a result with separate cache fields, cache creation is additional input.
    if cached:
        return None
    return {"input": incoming + written, "cache": read, "output": outgoing}


def _model(name):
    # Only expose model identifiers. Never forward messages or arbitrary metadata.
    return name if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/@+-]{0,127}", name) else ""


def _usd(value):
    return value if type(value) in (float, int) and 0 <= value < 10**12 else None


def _shares(event):
    """A result may report a total and per-model shares of the same estimate."""
    total = _usd(event.get("total_cost_usd"))
    models = event.get("modelUsage") or event.get("model_usage")
    if isinstance(models, dict) and models:
        shares = {key: _usd(item.get("costUSD")) for key, item in models.items()
                  if _model(key) and isinstance(item, dict)}
        if len(shares) == len(models) and None not in shares.values():
            if total is None or math.isclose(sum(shares.values()), total, abs_tol=1e-7):
                return shares
        # A partial or inconsistent breakdown cannot establish who spent what.
        name = _model(next(iter(models))) if len(models) == 1 else ""
    else:
        name = _model(event.get("model"))
    return {name: total} if total is not None else {}


@lru_cache(maxsize=8192)
def _read(path, size, modified):
    with path.open("rb") as f:
        if size > TAIL:
            f.seek(size - TAIL - 1)
            if f.read(1) != b"\n":
                f.readline(TAIL)  # skip a potentially incomplete line
        tail = f.read(TAIL)
    return _report_tail(tail, truncated=size > TAIL)


def _report(directory, name):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        return None, {}, "unknown"
    try:
        path = directory / (name + ".log")
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            return _read(path, info.st_size, info.st_mtime_ns)
    except OSError:
        pass
    return None, {}, "unknown"


def _empty():
    return dict(input=0, cache=0, output=0, unsplit=0, reported=0, finished=0)


def _add(row, counts):
    row["finished"] += 1
    if counts is not None:
        row["reported"] += 1
        for key, n in counts.items():
            row[key] += n


def by_task(directory, finished, history=False):
    """Optional history uses UTC completion days. Missing reports are distinct from zero."""
    totals, days = _empty(), {}
    endings = dict(completed=0, limited=0, failed=0, other_stop=0, unknown=0)
    for name, ended in finished:
        counts, shares, ending = _report(directory, name)
        _add(totals, counts)
        if not history:
            continue
        endings[ending] += 1
        day = int(ended // 86400)
        if day not in days:
            days[day] = dict(_empty(), day=day, priced=0, models={})
        row = days[day]
        _add(row, counts)
        if shares:
            row["priced"] += 1
            for model, amount in shares.items():
                row["models"][model] = row["models"].get(model, 0) + amount
    if history:
        totals["model_endings"] = endings
        totals["days"] = [days[d] for d in sorted(days)]
    return totals
