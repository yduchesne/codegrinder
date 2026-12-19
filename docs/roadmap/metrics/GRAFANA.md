# Metrics: Prometheus and Grafana — provisional future roadmap

version: 2
roadmap-revision: metrics-grafana-draft-r1
base-branch: main
command-timeout-seconds: 3600
merge-mode: auto
required-checks:
- quality

<!--
DOCUMENT PLANNING STATE: PROVISIONAL — REVISION REQUIRED BEFORE EXECUTION.
This is a requirements capture and candidate decomposition for later metrics
work. It WILL be revised after CORE is implemented and the decisions listed
below are resolved. It is not an approved implementation contract.
Codegrinder currently has no roadmap-level status metadata. Every PR therefore
has the supported STOPPED status, an intentional scheduling hold. Do not add
an unsupported roadmap-status/status key or substitute SUSPENDED.
Before execution, revise the substantive contracts, paths, gates and PR sizing
in a reviewed roadmap change; changing the holds alone is insufficient.
-->

## METRICS-GRAFANA-01: Finalize the Prometheus integration contract

### Status
STOPPED

### Goal

**Provisional future work: this roadmap will be revised before execution.**
It captures the agreed Grafana requirements and identifies the remaining
design work. All entries are deliberately held. The candidate work packages,
allowed paths and baseline checks below are preparation for that revision,
not permission to implement an unresolved transport or deployment model.

**Confirmed requirements.** Prometheus is the metrics store and Grafana is
the visualization layer. Keep this functionality within the metrics subsystem.
Provide a reusable export utility, configuration in `grind.toml` under
`[metrics.grafana]`, an `enabled` flag defaulting to `true`, and default Grafana
dashboards as a convenience. Preserve this namespace and default when
finalizing the transport-specific settings during the required revision.

[CORE](CORE.md) owns local JSONL capture, attempt accounting, rotation and
`grind metrics [options]` visualization. It must be usable independently of
this work. The complete local start/finish records remain the detailed history;
Prometheus receives a numerical projection, not a replacement JSONL archive.
Only attempt lifecycle records feed that projection. Verbose coding messages,
tool calls and intermediate model output do not become additional metrics-log
events.

**Prerequisite and release of the holds.** Inspect the implemented CORE APIs,
schemas, actual tests and confirmed merge evidence before revising this plan.
CORE completion is an explicit cross-roadmap prerequisite, not a formal
`Dependencies` item: Codegrinder requires such items to name earlier PRs in the
same document. The operator must resolve the decisions below, replace the
candidate scopes with bounded coding-agent work, and define feature acceptance
and the real integration topology before setting any entry to `PENDING`.
The `STOPPED` annotations express scheduling intent; they do not claim a
runtime failure or a completed implementation. The standalone comment is
editorial; the individual PR holds are the parser-enforced mechanism.

**Decisions deferred to that revision.**

| Topic | Decision required before affected implementation |
| --- | --- |
| Ingestion and process lifetime | Choose a persistent scrape exporter, an explicitly supported push/receiver arrangement, or another verified Prometheus path. Address CLI exit/restart and final observations. No Pushgateway, remote-write receiver, daemon or port is selected here. |
| Configuration | Finalize destination fields, authentication, environment-variable credential references, timeout/retry bounds and the relationship of export and dashboard settings. `enabled` must default to `true`. |
| Missing destination | Decide whether an enabled but unconfigured exporter is a configuration error or continues local recording with a clear warning. Continuing locally was suggested, not yet agreed. Never silently reinterpret the default as `false` or guess a destination. |
| Remote failure | Decide the outage/authentication/rejection policy, retained backlog, retry timing and operator diagnostics. Keeping remote failures separate from workflow outcomes is the recommendation to review. |
| Projection and labels | Finalize metric names, units, types, allowed label sets and a cardinality budget. Decide any PR-level dashboard requirements explicitly; retaining a field locally does not automatically make it a Prometheus label. |
| Cost and coverage | Preserve observed/partial/unavailable usage and provider-reported versus estimated cost. Define what can be exported when pricing or usage is incomplete; unknown must not silently become zero. |
| Replay and delivery | Define durable projection identity/checkpoints, restart/reset behavior, duplicate observation prevention, the actual delivery guarantee and treatment of an ambiguous acknowledgement. A cursor alone does not prove exactly-once delivery. |
| History and retention | Decide whether first configuration starts from new events or includes old local records. Verify the chosen transport's timestamp, ordering, retention and backfill constraints before promising historical dashboards. |
| Deployment and qualification | Select self-hosted or hosted services, pinned supported versions/topology, ownership, resource bounds, authentication and mandatory real-service acceptance. |
| Dashboards | Finalize panels, datasource binding, supported versions, import/provisioning instructions, and whether automated provisioning is wanted. Dashboard definitions must be usable without embedded instance IDs or credentials. |

**Candidate first PR after revision.** Establish one concrete Prometheus
integration contract using the delivered CORE interfaces and the repository's
[roadmap rules](../../ROADMAP.md), [authoring guidance](../../../.codegrinder/prompts/pr_planning_authoring_guide.md)
and [terminology](../../TERMINOLOGY.md). This contract PR must close affected
decisions before authorizing dependent runtime work. The current document does
not delegate those architectural decisions to an implementing coding agent.

**Source references for the future design.** Prometheus documents its
[numeric data model](https://prometheus.io/docs/concepts/data_model/),
[label guidance](https://prometheus.io/docs/practices/naming/) and
[limited Pushgateway use cases](https://prometheus.io/docs/practices/pushing/).
Recheck current official documentation and the selected versions during the
revision; these links do not select a transport or replace qualification.

### Dependencies
- none

### Acceptance
- Before this item becomes executable, the reviewed roadmap revision identifies delivered CORE prerequisites and resolves every contract decision needed by subsequent implementation; remaining deferrals have explicit owners and cannot authorize dependent work.
- The revised contract states that Prometheus stores derived numerical metrics and Grafana queries them, while the complete local JSONL history remains available to the CORE CLI.
- Configuration includes an enabled flag whose omitted value is true, and explicitly defines behavior for missing destination, credentials and unavailable services.
- The contract gives a finite metrics/labels/units inventory, event-to-observation rules, replay and completeness semantics, process lifetime, resource bounds and real integration acceptance.
- Subsequent PRs are revised to one dominant concern each with verified paths, actionable checks and the same agent/orchestrator ownership rules as CORE; all affected entries remain STOPPED while substantive decisions are unresolved.

### Allowed Paths
- docs/METRICS_GRAFANA_ARCHITECTURE.md
- docs/TERMINOLOGY.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-GRAFANA-02: Project local attempt history into numerical metrics

### Status
STOPPED

### Goal

Candidate scope, to be revised after METRICS-GRAFANA-01: implement the numerical
projection over the actual CORE reader/accounting interfaces, independently of
network transport. Suggested families are started/finished attempt counts,
step duration distributions, observed token totals, token cost and accounting
coverage. Preserve the distinction between execution status and functional
outcome: a successfully executed negative review is not an execution failure.

Only the appropriate lifecycle event contributes each observation. Replaying
the same logical event must not inflate counters or duration observations.
Correction work can have a bounded initial/corrective dimension; exact cycle
ordinals, attempt counts and IDs remain in local records unless the revised
cardinality design explicitly justifies additional exposure. Cache/reasoning
subcounts and reported/estimated costs must follow the CORE accounting contract.

The future revision must select concrete metric definitions and persisted
projection/reset behavior. This held entry is not authority to choose them.
There is no transport, dashboard provisioning or workflow-state mutation here.

### Dependencies
- METRICS-GRAFANA-01

### Acceptance
- The revised metric inventory is implemented against real CORE records and tested with initial and corrective work, repeated attempts, multiple providers/models and known/partial/unavailable accounting.
- Replayed records and restart scenarios preserve each observation exactly once within the local projection according to the finalized identity/checkpoint contract.
- Positive, negative, blocked and pending functional outcomes remain distinguishable from failed or interrupted execution; start/finish pairs do not double-count token or cost totals.
- The selected labels and units meet the approved cardinality/coverage rules, and absent or estimated data is visibly distinguished from measured zero or reported charges.
- No Prometheus/Grafana connection or new workflow execution is required to exercise the projection's deterministic acceptance cases.

### Allowed Paths
- src/codegrinder/metrics/prometheus_projection.py
- src/codegrinder/metrics/prometheus_contracts.py
- tests/test_metrics_prometheus_projection.py
- docs/METRICS_GRAFANA_ARCHITECTURE.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-GRAFANA-03: Integrate the selected Prometheus delivery utility

### Status
STOPPED

### Goal

Candidate scope, to be revised and split if necessary once the transport and
lifetime are selected: connect the numerical projection to Prometheus through
a reusable utility within the metrics package. Configure it under metrics in
`grind.toml`, preserving `enabled = true` as the default. Keep local capture and
CLI visualization usable independently of remote delivery.

The future contract must determine how final CLI observations survive process
exit, how records spanning rotation/restart are consumed, when delivery progress
is committed, and what is retained after rejected or uncertain delivery. It
must not advertise exactly-once remote ingestion without a demonstrated
mechanism. Credentials, raw prompts and model/tool output do not belong in
exported metrics or diagnostic messages. This candidate does not select an HTTP
push API merely because the earlier discussion called the utility a sender.

The current Checks are baseline repository gates only. The roadmap revision
must add the selected transport's meaningful acceptance and real-service gates
before this item can become PENDING. Required external capabilities must use
explicit host-only ownership where appropriate; a fake endpoint is not evidence
of compatibility with the selected Prometheus deployment.

### Dependencies
- METRICS-GRAFANA-02

### Acceptance
- A reusable, bounded utility integrates with the selected Prometheus ingestion mechanism and the actual CORE/projection interfaces without expanding the local event log beyond attempt lifecycle records.
- Configuration defaulting, enabled false, missing settings, authentication, outage/rejection and restart behavior match the revised contract and are tested through the public integration path.
- Local persistence precedes observation/export, and the selected failure policy preserves accurate workflow outcomes and pending-data diagnostics.
- Feature qualification covers successful delivery, last observations at CLI exit, restart/rotation, ambiguous responses and the selected replay/backfill policy against the required real topology.
- The revised allowed paths and dependency changes are reviewed before implementation; this candidate scope cannot justify choosing a daemon, transport library or additional service implicitly.

### Allowed Paths
- src/codegrinder/metrics/prometheus_export.py
- src/codegrinder/metrics/prometheus_config.py
- src/codegrinder/config.py
- src/codegrinder/cli.py
- src/codegrinder/grind.toml.example
- grind.toml.example
- tests/test_metrics_prometheus_export.py
- tests/test_config.py
- tests/test_documentation_config.py
- tests/test_initialization.py
- docs/CONFIGURATION.md
- docs/METRICS_GRAFANA_ARCHITECTURE.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check

## METRICS-GRAFANA-04: Supply default Grafana dashboards and operator guidance

### Status
STOPPED

### Goal

Candidate scope, to be revised after the metric contract and delivery path are
qualified: provide version-controlled default dashboards as a convenience for
the selected Prometheus datasource. Suggested views are execution overview,
LLM usage/cost by provider/model/reasoning effort, and initial versus corrective
work. These are panel proposals, not an approved final dashboard specification.

Dashboard queries must match the delivered metric types, units, labels and
coverage semantics. Keep unknown and partial usage visible and distinguish
estimates from reported charges. Do not imply exact per-attempt billing or a
historical event archive from aggregated time series. Exact PR/attempt/cycle
drill-down remains available through the CORE CLI; any corresponding Grafana
capability needs an explicit design compatible with the selected label budget.

Provide datasource configuration and import/provisioning instructions using
the deployment selected in the revised roadmap. Automated deployment, accounts,
credentials and infrastructure installation are not implicitly authorized by
the requirement to supply convenient dashboard definitions. The revised plan
must establish how dashboard JSON, PromQL queries and rendering are verified
against the actual selected Grafana/Prometheus versions and sample observations.

### Dependencies
- METRICS-GRAFANA-03

### Acceptance
- The agreed default dashboard definitions are delivered with configurable datasource references, documented variables and no embedded credentials or installation-specific identifiers.
- Dashboard queries pass validation against the selected Prometheus topology and show the expected values for a known initial/corrective multi-agent dataset, including missing/partial usage and estimated/reported costs.
- Operator guidance covers configuration, enabling/disabling export, initial import, datasource binding, service failure diagnostics and the finalized history/retention limitations.
- A meaningful rendering/import acceptance gate is added in the pre-execution roadmap revision and executed against the selected Grafana version; schema inspection alone does not establish a working dashboard.
- Documentation accurately distinguishes delivered functionality from deferred capabilities and leaves CORE CLI usage independent of external services.

### Allowed Paths
- dashboards/metrics/*.json
- tests/test_metrics_dashboards.py
- docs/METRICS_GRAFANA.md
- docs/GETTING_STARTED.md
- docs/CONFIGURATION.md
- README.md

### Checks
- uv sync --locked --group dev
- uv run --no-sync pre-commit run --all-files
- uv run --no-sync pytest
- git diff --check
