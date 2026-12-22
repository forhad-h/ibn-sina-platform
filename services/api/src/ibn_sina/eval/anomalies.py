"""Backtest the anomaly detectors on labelled tracks.

The dataset lists the anomalies a reviewer expects (type, the assets involved by external id, start and end,
optionally severity). A detection matches a label with the same type and the same set of assets whose time
span overlaps the label's. Tracks the labels leave out are near misses that must not be flagged (a gap just
under the threshold, a fast crossing, two vessels dark at once but far apart, a fast but possible flight).
Metrics:

* ``precision``         - detections that match a label
* ``recall``            - labels matched by a detection
* ``severity_accuracy`` - matched labels that give a severity and got it
* ``evidence_validity`` - detections whose every evidence fix exists in the store
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ibn_sina.anomalies import AnomalyService

ANOMALY_METRICS = ("precision", "recall", "severity_accuracy", "evidence_validity")


@dataclass
class AnomalyReport:
    suite: str
    detections: int
    labels: int
    metrics: dict[str, float]
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def failures(self, thresholds: dict[str, float]) -> list[str]:
        return [f"{k} {self.metrics[k]:.3f} < {v}" for k, v in thresholds.items() if self.metrics[k] < v]


def load_anomaly_dataset(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def run_anomaly_eval(service: AnomalyService, labels: list[dict[str, Any]], suite: str = "anomalies") -> AnomalyReport:
    found = service.detect(limit=10_000)
    known = {f.event_id for f in service.positions.window()}
    matched_labels: set[int] = set()
    good = sev_total = sev_ok = valid = 0
    problems: list[str] = []
    for a in found:
        assets = {x["external_id"] for x in a.assets}
        hit = next((i for i, lab in enumerate(labels) if lab["type"] == a.type and set(lab["assets"]) == assets
                    and a.start <= _t(lab["end"]) and a.end >= _t(lab["start"])), None)
        if hit is None:
            problems.append(f"unexpected {a.type} {sorted(assets)} {a.start:%Y-%m-%d %H:%M}")
        else:
            good += 1
            if hit not in matched_labels and labels[hit].get("severity"):
                sev_total += 1
                if labels[hit]["severity"] == a.severity:
                    sev_ok += 1
                else:
                    problems.append(f"severity {a.severity} for {a.type} {sorted(assets)}")
            matched_labels.add(hit)
        if a.evidence and all(e in known for e in a.evidence):
            valid += 1
        else:
            problems.append(f"evidence missing for {a.id}")
    for i, lab in enumerate(labels):
        if i not in matched_labels:
            problems.append(f"missed {lab['type']} {lab['assets']} {lab['start']}")

    def ratio(a: int, b: int) -> float:
        return round(a / b, 4) if b else 1.0

    metrics = {"precision": ratio(good, len(found)), "recall": ratio(len(matched_labels), len(labels)),
               "severity_accuracy": ratio(sev_ok, sev_total), "evidence_validity": ratio(valid, len(found))}
    return AnomalyReport(suite, len(found), len(labels), metrics, problems)
