#!/usr/bin/env bash
# Local actual-CLI qualification for the FIXTURE-04 native coding boundary.
#
# This gate is intentionally separate from hosted CI: it requires authenticated
# installed Codex and Pi CLIs, rootless Podman and the pinned RustFS image.
# It never skips an unavailable prerequisite and never prints credentials.
#
# Raw pytest/JUnit output, sanitized failure diagnostics and current-subcall
# observation sidecars remain in a private transient directory. Only bounded,
# sanitized per-case receipts and the version-1 result report are retained when
# CODEGRINDER_CHECK_ARTIFACT_DIR is supplied. When the variable is absent, a
# private standalone evidence directory retains the sanitized receipts while
# the transient raw directory is removed.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# Capture the supplied check artifact directory at entry, including an
# explicitly empty value. It takes precedence over standalone evidence and is
# never passed to pytest or a native child workload.
artifact_dir_set=0
artifact_dir=""
if [[ -v CODEGRINDER_CHECK_ARTIFACT_DIR ]]; then
  artifact_dir_set=1
  artifact_dir="$CODEGRINDER_CHECK_ARTIFACT_DIR"
fi

MAX_GATE_SECONDS=7200
MAX_OVERRIDE_SECONDS=7100
MAX_PHASE_SECONDS=30
MAX_RAW_BYTES=$((16 * 1024 * 1024))
PODMAN="${CODEGRINDER_PODMAN:-podman}"
IMAGE="docker.io/rustfs/rustfs@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
PINNED_DIGEST="sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"

# native-required-tests:start
required_tests=(
  "tests/test_fixture_native_cli.py::test_native_codex_positive_probe"
  "tests/test_fixture_native_cli.py::test_native_codex_missing_marker_fails_while_host_ready"
  "tests/test_fixture_native_cli.py::test_native_codex_network_denial_fails_while_host_ready"
  "tests/test_fixture_native_cli.py::test_native_pi_positive_probe"
  "tests/test_fixture_native_cli.py::test_native_pi_missing_marker_fails_while_host_ready"
  "tests/test_fixture_native_cli.py::test_native_pi_closed_port_fails_while_host_ready"
)
# native-required-tests:end

fail() {
  echo "NATIVE CLI GATE FAILED: $*" >&2
  exit 1
}

workdir=""
evidence=""
observations=""
classification_file=""
protocol_ready=0
interrupted_signal=0
pytest_started=0

check_private_size() {
  local path=$1 label=$2 size
  if [[ ! -e "$path" ]]; then
    return 0
  fi
  size="$(stat -c %s "$path")" || fail "the ${label} size could not be inspected"
  (( size <= MAX_RAW_BYTES )) || fail "the ${label} exceeds its byte bound"
}

cleanup() {
  local status=$?
  local outcome="" reason="" values="" read_failed=0 cleanup_failed=0
  local final_status resolution
  trap - EXIT INT TERM HUP
  set +e
  if (( artifact_dir_set )); then
    if [[ -n "$classification_file" && -f "$classification_file" ]]; then
      values="$(timeout --kill-after=2 "$MAX_PHASE_SECONDS" \
        python3 "$ROOT/scripts/fixture_native_report.py" classification-read \
        --file "$classification_file" 2>/dev/null)"
      if (( $? == 0 )) && [[ "$values" =~ ^[A-Z_]+[[:space:]][A-Z0-9_]+$ ]]; then
        read -r outcome reason <<< "$values"
      else
        read_failed=1
      fi
    else
      read_failed=1
    fi
  fi
  if [[ -n "$workdir" && -e "$workdir" ]]; then
    if ! timeout --kill-after=5 "$MAX_PHASE_SECONDS" rm -rf -- "$workdir"; then
      echo "NATIVE CLI GATE FAILED: transient evidence cleanup failed" >&2
      cleanup_failed=1
    elif [[ -e "$workdir" ]]; then
      echo "NATIVE CLI GATE FAILED: transient evidence remains" >&2
      cleanup_failed=1
    fi
  fi
  resolution="$(timeout --kill-after=2 "$MAX_PHASE_SECONDS" \
    python3 "$ROOT/scripts/fixture_native_report.py" resolve-final \
    --status "$status" --outcome "${outcome:-}" --reason "${reason:-}" \
    --read-failed "$read_failed" --artifact-dir-set "$artifact_dir_set" \
    --pytest-started "$pytest_started" --cleanup-failed "$cleanup_failed" \
    --interrupted-signal "$interrupted_signal" 2>/dev/null)"
  if (( $? != 0 )) || [[ ! "$resolution" =~ ^[A-Z_]+[[:space:]][A-Z_]+[[:space:]][0-9]+$ ]]; then
    if (( artifact_dir_set && protocol_ready )); then
      outcome=ENVIRONMENT_FAILURE
      reason=GATE_REPORT_FAILED
      final_status=$status
      (( final_status == 0 )) && final_status=1
    else
      final_status=$status
      if (( cleanup_failed )); then
        (( final_status == 0 )) && final_status=1
      fi
      if (( interrupted_signal && final_status == 0 )); then
        final_status=130
      fi
    fi
  else
    read -r outcome reason final_status <<< "$resolution"
  fi
  if (( artifact_dir_set && protocol_ready )); then
    timeout --kill-after=5 "$MAX_PHASE_SECONDS" \
      python3 "$ROOT/scripts/fixture_native_report.py" final-result \
      --directory "$evidence" --outcome "$outcome" \
      --reason-code "$reason" --exit-code "$final_status"
    if (( $? != 0 )); then
      echo "NATIVE CLI GATE FAILED: check result report could not be written" >&2
      (( final_status == 0 )) && final_status=1
    fi
  fi
  trap - EXIT
  exit "$final_status"
}
trap cleanup EXIT
trap 'interrupted_signal=1; exit 130' INT TERM HUP

# Select and validate the evidence directory before any prerequisite probe.
# A supplied path must already be a canonical, pre-created, empty, private,
# runner-owned directory; invalid values fail closed without fallback/writes.
if (( artifact_dir_set )); then
  if ! evidence="$(python3 "$ROOT/scripts/fixture_native_report.py" \
    select-evidence --supplied-set 1 --supplied "$artifact_dir")"; then
    exit 1
  fi
  protocol_ready=1
fi

if (( ${#required_tests[@]} == 0 )); then
  fail "no mandatory native cases are registered"
fi

gate_limit="${CODEGRINDER_FIXTURE_NATIVE_TIMEOUT:-7000}"
[[ "$gate_limit" =~ ^[1-9][0-9]*$ ]] \
  || fail "gate timeout must be a positive integer"
(( ${#gate_limit} <= 4 )) \
  || fail "gate timeout must be at most ${MAX_OVERRIDE_SECONDS} seconds"
(( gate_limit <= MAX_OVERRIDE_SECONDS )) \
  || fail "gate timeout must be at most ${MAX_OVERRIDE_SECONDS} seconds"
(( gate_limit < MAX_GATE_SECONDS )) \
  || fail "gate timeout must be strictly below ${MAX_GATE_SECONDS} seconds"

gate_deadline=$(( SECONDS + gate_limit ))
reserved_seconds=$(( MAX_PHASE_SECONDS * 3 ))

remaining_seconds() {
  local left=$(( gate_deadline - SECONDS ))
  if (( left <= 0 )); then
    echo "NATIVE CLI GATE FAILED: overall gate deadline exceeded" >&2
    return 1
  fi
  printf '%s\n' "$left"
}

run_bounded() {
  local limit
  if ! limit="$(remaining_seconds)"; then
    return 1
  fi
  timeout --kill-after=30 "$limit" "$@"
}

run_bounded_reserved() {
  local reserve=$1
  shift
  local left limit
  if ! left="$(remaining_seconds)"; then
    fail "overall gate deadline exceeded"
  fi
  if (( left <= reserve )); then
    fail "no time remains for reporting"
  fi
  limit=$(( left - reserve ))
  pytest_started=1
  timeout --kill-after=30 "$limit" "$@"
}

command -v "$PODMAN" >/dev/null 2>&1 || fail "podman is not installed"
command -v uv >/dev/null 2>&1 || fail "uv is not installed"
command -v timeout >/dev/null 2>&1 || fail "timeout is not installed"
command -v python3 >/dev/null 2>&1 || fail "python3 is not installed"
command -v codex >/dev/null 2>&1 || fail "codex is not installed"
command -v pi >/dev/null 2>&1 || fail "pi is not installed"
[[ "$(id -u)" -ne 0 ]] || fail "the native CLI gate requires a non-root runner"

if ! version="$(run_bounded "$PODMAN" --version)"; then
  fail "podman version could not be read within the gate deadline"
fi
[[ "$version" == "podman version 4.9.3" ]] \
  || fail "podman 4.9.3 is required, observed: $version"
if ! rootless="$(run_bounded "$PODMAN" info --format '{{.Host.Security.Rootless}}')"; then
  fail "rootless Podman runtime is unavailable"
fi
[[ "$rootless" == "true" ]] || fail "rootless Podman runtime is unavailable"
run_bounded "$PODMAN" image exists "$IMAGE" >/dev/null 2>&1 \
  || fail "pinned RustFS image is unavailable: $IMAGE"
if ! observed_digest="$(run_bounded "$PODMAN" image inspect --format '{{.Digest}}' "$IMAGE")"; then
  fail "pinned RustFS image could not be inspected"
fi
[[ "$observed_digest" == "$PINNED_DIGEST" ]] \
  || fail "pinned RustFS image digest does not match: $observed_digest"

# Authentication must be present, but its output is deliberately discarded so
# no credential or token can enter the receipt.
run_bounded codex login status >/dev/null 2>&1 \
  || fail "codex authentication is unavailable"
run_bounded pi auth check --provider deepseek --model deepseek-flash --json \
  >/dev/null 2>&1 || fail "pi authentication/model is unavailable"

if (( ! artifact_dir_set )); then
  if ! evidence="$(python3 "$ROOT/scripts/fixture_native_report.py" \
    select-evidence --supplied-set 0)"; then
    fail "standalone evidence directory could not be allocated"
  fi
fi

workdir="$(mktemp -d "${TMPDIR:-/tmp}/codegrinder-fixture-native-work.XXXXXX")" \
  || fail "the transient evidence directory cannot be allocated"
chmod 700 "$workdir" || fail "the transient evidence directory is not private"
observations="$workdir/observations"
mkdir -m 700 "$observations" || fail "the observation directory cannot be created"
diagnostics="$workdir/diagnostics"
mkdir -m 700 "$diagnostics" || fail "the diagnostic directory cannot be created"
pytest_tmp="$workdir/tmp"
mkdir -m 700 "$pytest_tmp" || fail "the pytest temporary directory cannot be created"
log="$workdir/pytest.log"
junit="$workdir/junit.xml"
: >"$log"
chmod 600 "$log"

# The orchestrator artifact directory is never inherited by the pytest run or
# any native probe/coding child. The reporter receives it only on its own
# command line after raw transient evidence has been consumed.
unset CODEGRINDER_CHECK_ARTIFACT_DIR
export CODEGRINDER_NATIVE_CLI=1
export CODEGRINDER_FIXTURE_RUNTIME=1
export CODEGRINDER_NATIVE_OBSERVATION_DIR="$observations"
export PYTHONPATH="$ROOT/scripts${PYTHONPATH:+:$PYTHONPATH}"
export TMPDIR="$pytest_tmp"

gate_args=()
for nodeid in "${required_tests[@]}"; do
  gate_args+=("--fixture-required-test" "$nodeid")
done

set +e
run_bounded_reserved "$reserved_seconds" uv run --no-sync pytest \
  -q \
  -o addopts= \
  -o junit_logging=no \
  --show-capture=no \
  --strict-markers \
  -m native_fixture_cli \
  -p fixture_gate \
  -p fixture_e2e_diagnostics \
  --fixture-diagnostic-dir "$diagnostics" \
  --junitxml="$junit" \
  "${gate_args[@]}" \
  tests/test_fixture_native_cli.py >"$log" 2>&1
status=$?
set -e

check_private_size "$log" "pytest log"
check_private_size "$junit" "junit result"

if (( artifact_dir_set )); then
  classification_file="$workdir/classification.json"
fi
# native-report-call:start
report_args=(
  --diagnostics "$diagnostics"
  --observations "$observations"
)
if (( artifact_dir_set )); then
  report_args+=(--classification "$classification_file")
fi
report_args+=("$evidence" "$junit" "$status" "${required_tests[@]}")
set +e
timeout --kill-after=5 "$MAX_PHASE_SECONDS" \
  python3 "$ROOT/scripts/fixture_native_report.py" "${report_args[@]}"
result=$?
set -e
if (( result != 0 )); then
  exit "$result"
fi
# native-report-call:end
