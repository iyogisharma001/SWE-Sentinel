import re
from typing import Any

from sentinel.models import AnalysisResult


def findings_to_sarif(result: AnalysisResult) -> dict[str, Any]:
    rules: dict[str, dict[str, str]] = {}
    results: list[dict[str, Any]] = []
    levels = {"critical": "error", "high": "error", "medium": "warning", "low": "note", "info": "note"}
    for finding in result.findings:
        rule_id = re.sub(r"[^a-zA-Z0-9_.-]+", "_", finding.title.lower()).strip("_")[:80] or "sentinel.finding"
        rules[rule_id] = {"id": rule_id, "name": finding.title, "shortDescription": {"text": finding.title}}
        result_item: dict[str, Any] = {
            "ruleId": rule_id,
            "level": levels[finding.severity],
            "message": {"text": finding.detail},
        }
        if finding.file:
            region = {"startLine": max(1, finding.line or 1)}
            result_item["locations"] = [
                {"physicalLocation": {"artifactLocation": {"uri": finding.file.replace("\\", "/")}, "region": region}}
            ]
        results.append(result_item)
    return {
        "version": "2.1.0",
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "SWE-Sentinel",
                        "informationUri": "https://github.com/",
                        "rules": list(rules.values()),
                    }
                },
                "results": results,
            }
        ],
    }


def findings_to_check_annotations(result: AnalysisResult) -> list[dict[str, Any]]:
    level = {"critical": "failure", "high": "failure", "medium": "warning", "low": "notice", "info": "notice"}
    annotations = []
    for finding in result.findings:
        if not finding.file:
            continue
        normalized = finding.file.replace("\\", "/")
        if normalized.startswith("/") or ".." in normalized.split("/"):
            continue
        line = max(1, finding.line or 1)
        annotations.append(
            {
                "path": normalized,
                "start_line": line,
                "end_line": line,
                "annotation_level": level[finding.severity],
                "title": finding.title,
                "message": finding.detail,
            }
        )
    return annotations[:50]
