"""离线筛选可比较的双引擎记录；不请求模型，不验证证据来源的真实性。"""
import argparse
import json
import math
from pathlib import Path


CASES = ("short", "medium", "four_files_five_turns", "long")
MATCH = ("upstream", "actual_model", "actual_effort", "permission_fingerprint", "start_commit", "fixture_digest", "state")
EVIDENCE = ("model_evidence", "effort_evidence")
METRICS = ("first_text_ms", "acceptance_ms", "cost_usd")


def _has_text(record, key):
    value = record.get(key)
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    unknown = {"unknown", "unverified", "none", "null", "n/a", "未知", "未确认", "待核对"}
    return value.casefold() not in unknown and not (key == "actual_effort" and value.casefold() in {"auto", "default"})


def _valid_metric(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def _record_errors(record):
    if not isinstance(record, dict):
        return ["missing_record"]
    errors = [key for key in (*MATCH, *EVIDENCE) if not _has_text(record, key)]
    if record.get("outcome") not in ("correct", "incorrect", "failed"):
        errors.append("outcome")
    if record.get("state") not in ("cold", "warm") and "state" not in errors:
        errors.append("state")
    # 未产出首字或成本无法核验时保留 null；不把缺失当作零。
    errors.extend(key for key in METRICS if key not in record or (
        record[key] is not None and not _valid_metric(record[key])))
    return errors


def check_pairs(pairs):
    if not isinstance(pairs, list) or not pairs:
        raise ValueError("需要非空的配对数组。")
    results = []
    for index, pair in enumerate(pairs, 1):
        if not isinstance(pair, dict):
            results.append({"pair": index, "excluded": ["missing_pair"]})
            continue
        left, right = pair.get("sdk"), pair.get("free")
        errors = [f"{side}.{field}" for side, row in (("sdk", left), ("free", right)) for field in _record_errors(row)]
        if pair.get("case") not in CASES:
            errors.append("case")
        if not errors:
            errors.extend(f"mismatch.{key}" for key in MATCH if left[key] != right[key])
        if errors:
            results.append({"pair": index, "excluded": errors})
            continue
        results.append({"pair": index, "case": pair["case"], "state": left["state"],
                        "sdk": {k: left[k] for k in ("outcome", *METRICS)},
                        "free": {k: right[k] for k in ("outcome", *METRICS)}})
    return results


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("配对记录存在重复字段。")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="测试会话的 JSON 配对记录")
    args = parser.parse_args()
    try:
        rows = check_pairs(json.loads(args.manifest.read_text(encoding="utf-8"), object_pairs_hook=_unique_object))
    except (OSError, ValueError, RecursionError):
        parser.exit(2, "配对文件不可读或格式无效。\n")
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return int(any("excluded" in row for row in rows))


if __name__ == "__main__":
    raise SystemExit(main())
