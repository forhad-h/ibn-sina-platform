# Phase 5: anomaly detection over position tracks

Phase 5 looks through vessel and aircraft tracks for four kinds of behaviour that an analyst would want to
see. Each finding names the position reports it rests on and explains itself in plain language. Analysts mark
each one true or false, and a backtest measures the detectors against labelled tracks, including near misses
that must not be flagged.

The spec plans learned models (Anomaly Transformer, Merlion, Isolation Forest), forecasting, and a Kafka
pipeline over the sister platforms' telemetry. That telemetry isn't reachable yet, and a learned model needs
far more real tracks than a fictional sample. So this first slice uses explainable rules over the position
events that upstream platforms push to Ibn Sina (Phase 2). It plugs into the research assistant and the API,
and the learned models can come later behind the same interface.

## Detectors

| Type | Rule (defaults in `Thresholds`) | Severity |
|---|---|---|
| `dark` | consecutive reports of one asset 2 hours or more apart | high above 6 hours (the sample policy's dark-vessel threshold), else medium |
| `position_jump` | consecutive reports more than 20 nautical miles apart (the sample policy's spoofing rule) **and** an implied speed the asset type can't reach (vessel 50 knots, aircraft 700 knots). One report out and straight back counts as one suspect report, not two jumps | high |
| `coordinated_dark` | two assets' dark periods overlap by 30 minutes or more, and they went silent within 3 nautical miles of each other | high |
| `encounter` | two vessels within 0.5 nautical miles of each other at 2 knots or less for 60 minutes or more, with AIS on. Found on a time-binned spatial grid, so it doesn't compare every pair of vessels | medium |

Requiring an impossible speed keeps a long gap from counting as a jump: a ship that reappears 60 nautical
miles away after 8 hours is dark, not spoofed. The encounter rule needs both slow speed and time together, so
a fast crossing or a convoy isn't a meeting.

The explanation for each anomaly is written from its own numbers. For example: "Kestrel Dawn and Sable Horizon
both stopped reporting at the same time, 1.5 nautical miles apart, and stayed silent together for 4 hours 10
minutes. Going dark together is consistent with an unreported meeting or ship-to-ship transfer." Assets are
named from the entity graph by MMSI, ICAO24 or the IMO in the event's metadata, and otherwise by the feed's call
sign.

## Interfaces

* `GET /api/anomalies?since=&until=&types=&bbox=&min_severity=&asset=&limit=` lists anomalies, most severe
  first. Each has an id, type, severity, score, start, end, assets, location, explanation, the evidence
  (`event_id`s of the position reports) and details such as distance, implied speed and hours.
* `POST /api/anomalies/{id}/feedback` with `{"verdict": "true" | "false", "note"}`. Anomalies are recomputed
  from the position events each time. Their ids are a hash of the type and the evidence reports, so a verdict
  stays attached to the same finding. Verdicts live in `anomaly_feedback`.
* The research assistant has a `find_anomalies` tool. "Were there any suspicious ship-to-ship meetings?", "Has
  any vessel's position been spoofed?" and "Did the Kestrel Dawn do anything unusual?" are answered with each
  explanation cited to its anomaly.
* CLI: `ibn-sina anomalies [--since --until --type --min-severity --asset --json]` and `ibn-sina eval-anomalies`.

## Backtest

`ibn-sina eval-anomalies` loads labelled tracks into a fresh store and matches detections to labels. A match
has the same type and the same assets, and overlapping times. Metrics:

* precision;
* recall;
* severity accuracy;
* evidence validity (every cited report exists).

| Tracks | Labels | Result |
|---|---|---|
| `samples/tracks` (the incident's night, a spoofed report, a meeting of two fishing vessels) | 5 | 1.0 on every metric |
| `eval/holdout/tracks` (written after the detectors, with near misses) | 7 | untuned: precision 1.0, recall 0.86; 1.0 after one fix |

The held-out tracks include cases that must not be flagged:

* a gap of 1 hour 40 minutes;
* two vessels dark at the same hours but 40 nautical miles apart;
* two vessels crossing 0.3 nautical miles apart at 12 knots;
* an aircraft covering 350 nautical miles in 50 minutes.

They also include cases that must be flagged:

* a 9-hour dark period;
* a 3-hour meeting reported every 20 minutes;
* an aircraft with one report 300 km off its track;
* two vessels going dark together.

The first run missed the meeting. Its reports came every 20 minutes, but the encounter rule only joined
15-minute time bins that were next to each other. A run now continues across reports up to an hour apart.

CI gates the sample tracks at 1.0 and the held-out tracks at 0.85 precision and recall. Both sets are small and
synthetic. They show that each rule fires on its case and stays quiet on the near misses. They don't measure
false-alarm rates on real AIS, where noise, port traffic and sparse satellite coverage will need tuning and
probably port and anchorage zones.

## Deferred

* **Learned models** (Isolation Forest, Anomaly Transformer, Merlion) and a feature pipeline. They need real
  telemetry volumes. Analysts' verdicts are already stored as training labels.
* **Forecasting** ("likely to enter restricted waters in the next 6 hours"). This needs restricted-area
  geometry from al-Idrisi, and trajectories.
* **Model-written explanations.** The template explanations are exact and cheap. An LLM rewrite could add
  context from documents, and the research assistant already does this when asked.
* **Real-time alerting** (a Kafka consumer feeding the model and then alerts). Detection runs on request today.
* **A dedicated anomalies view in the UI.** Today it is the API, the CLI and research mode.
