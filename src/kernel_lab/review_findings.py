"""Bounded observations for the lead. Never used to approve, reject or schedule work."""

from collections import Counter

_OUTCOME = {"type": "string", "enum": ["pass", "fail", "unknown"]}
_FIELDS = {
    "case": {"type": "string", "description": "反例短名和关键输入"},
    "previous": {"type": "integer", "description": "复测的退回编号，从 1 开始。新发现或不确定填 0"},
    "baseline": _OUTCOME,
    "candidate": _OUTCOME,
    "scope": {"type": "string", "enum": ["goal", "direct_impact", "outside", "unknown"]},
    "source": {"type": "string", "description": "整合时有证据定位的具体来源版本编号，其他情况留空"},
}
SCHEMA = {
    "type": "array",
    "description": (
        "最终结论列出本次实际核验的关键反例，最多 8 项。包括旧反例复测与新发现。"
        "两版使用相同输入，未实测填 unknown。无反例或尚未给出结论填空数组。"
    ),
    "items": {
        "type": "object",
        "properties": _FIELDS,
        "required": list(_FIELDS),
        "additionalProperties": False,
    },
}


def collect(report, row, history):
    """Resolve references against the inputs this reviewer actually received."""
    items = report.get("counterexamples")
    if not isinstance(items, list):
        return []
    sources = {item["id"] for item in row.get("delivery_scope", [])}
    result = []
    for item in items[:8]:
        if not isinstance(item, dict) or not isinstance(item.get("case"), str):
            continue
        name = " ".join(item["case"].split())[:160]
        if not name:
            continue
        sample = {"case": name}
        for field in ("scope", "baseline", "candidate"):
            value = item.get(field)
            sample[field] = value if value in _FIELDS[field]["enum"] else "unknown"
        index = item.get("previous")
        if type(index) is int and 1 <= index <= len(history):
            sample["previous_sha"] = history[index - 1][0]["sha"]
        source = item.get("source")
        if row.get("integrated") and isinstance(source, str) and source in sources:
            sample["source"] = source
        result.append(sample)
    return result


def reported(review):
    return [
        item
        for author in review.get("peers") or [review]
        if author.get("state") == "completed"
        for item in author.get("counterexamples", [])
    ]


def summary(review):
    """Count independent observations, not unique bugs or controlled test results."""
    counts = Counter()
    for item in reported(review):
        if item["candidate"] == "fail":
            counts["failing"] += 1
            if item["baseline"] == "pass":
                counts["regressions"] += 1
            if "previous_sha" in item:
                counts["still_failing"] += 1
            counts[item["scope"]] += 1
        elif item["candidate"] == "pass" and "previous_sha" in item:
            counts["now_passing"] += 1
        elif item["candidate"] == "unknown":
            counts["unverified"] += 1
    return dict(counts)
