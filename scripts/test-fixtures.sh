#!/usr/bin/env bash
# Mandatory real fixture-runtime gate.
#
# This script fails closed. It never skips an unavailable prerequisite, never
# substitutes a mutable image tag and never accepts a missing mandatory case.
# It runs only the real-runtime test module with a gate plugin that requires
# every listed node ID to be collected and to pass without skip/xfail. Raw
# pytest/JUnit and child output remain in a transient private workspace; only
# allowlisted case receipts and a sanitized summary are retained when the
# orchestrator supplies CODEGRINDER_CHECK_ARTIFACT_DIR.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# Capture the supplied check artifact directory at entry, including an
# explicitly empty value. It takes precedence over standalone evidence.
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

required_tests=(
  "tests/test_fixture_runtime.py::test_r1_gate_preflight_rejects_unavailable_runtime_or_image"
  "tests/test_fixture_runtime.py::test_r2_two_instances_and_port_collision"
  "tests/test_fixture_runtime.py::test_r3_health_succeeds_but_wrong_s3_credentials_fail"
  "tests/test_fixture_runtime.py::test_r4_independent_s3_credentials_and_secret_free_records"
  "tests/test_fixture_runtime.py::test_r5_normal_cleanup_and_injected_failures"
  "tests/test_fixture_runtime.py::test_r6_external_borrowing_and_occupied_namespace"
  "tests/test_fixture_runtime.py::test_r7_bounded_timeout_and_cleanup_evidence"
  "tests/test_fixture_runtime.py::test_r8_crash_windows_recover_or_retain_owned_resources"
  "tests/test_fixture_runtime.py::test_r9_handle_readiness_workload_and_partial_cleanup"
  "tests/test_fixture_runtime.py::test_r10_foreign_and_tampered_evidence_never_deletes"
  "tests/test_fixture_runtime.py::test_r11_external_interruption_never_reprobes_or_reuses_namespace"
  "tests/test_fixture_runtime.py::test_r12_gate_rejects_missing_skip_xfail_failure"
  "tests/test_fixture_runtime.py::test_r13_native_coding_child_qualification_and_cleanup"
  "tests/test_fixture_runtime.py::test_r14_unlabelled_podman_audit_and_control"
)

fail() {
  echo "FIXTURE GATE FAILED: $*" >&2
  exit 1
}

workdir=""
evidence=""
classification_file=""
protocol_ready=0
interrupted_signal=0
pytest_started=0

private_evidence() {
  local target=$1 parent parent_mode
  if [[ -L "$target" ]]; then
    fail "the evidence directory must not be a symlink"
  fi
  parent="$(dirname "$target")"
  [[ -d "$parent" && ! -L "$parent" ]] \
    || fail "the evidence parent directory is unsafe"
  parent_mode="$(stat -c %a "$parent")" \
    || fail "the evidence parent directory could not be inspected"
  [[ "$(stat -c %u "$parent")" == "$(id -u)" \
     || $(( 8#$parent_mode & 01000 )) -ne 0 ]] \
    || fail "the evidence parent directory is not runner-owned or sticky"
  [[ -w "$parent" ]] || fail "the evidence parent directory is not writable"
  if [[ -e "$target" ]]; then
    [[ -d "$target" ]] || fail "the evidence target is not a directory"
    [[ "$(stat -c %u "$target")" == "$(id -u)" ]] \
      || fail "the evidence directory is not owned by the runner"
    [[ "$(stat -c %a "$target")" == "700" ]] \
      || fail "the evidence directory must have mode 0700"
    [[ -z "$(find "$target" -mindepth 1 -maxdepth 1 -print -quit)" ]] \
      || fail "the evidence directory must be empty"
  else
    mkdir -m 700 -- "$target" || fail "the evidence directory cannot be created"
  fi
  chmod 700 "$target" || fail "the evidence directory is not private"
  [[ -w "$target" ]] || fail "the evidence directory is not writable"
}

private_supplied_evidence() {
  local target=$1 resolved
  [[ -n "$target" && "$target" == /* ]] \
    || fail "the supplied check artifact directory must be a nonempty absolute path"
  if [[ -L "$target" ]]; then
    fail "the supplied check artifact directory must not be a symlink"
  fi
  [[ -d "$target" ]] \
    || fail "the supplied check artifact directory must be pre-created"
  resolved="$(realpath -e -- "$target" 2>/dev/null)" \
    || fail "the supplied check artifact directory is unsafe"
  [[ "$resolved" == "$target" ]] \
    || fail "the supplied check artifact directory must be canonical"
  [[ "$(stat -c %u "$target")" == "$(id -u)" ]] \
    || fail "the supplied check artifact directory is not owned by the runner"
  [[ "$(stat -c %a "$target")" == "700" ]] \
    || fail "the supplied check artifact directory must have mode 0700"
  [[ -z "$(find "$target" -mindepth 1 -maxdepth 1 -print -quit)" ]] \
    || fail "the supplied check artifact directory must be empty"
  [[ -w "$target" ]] || fail "the supplied check artifact directory is not writable"
}

cleanup() {
  local status=$?
  local outcome="" reason="" values="" read_failed=0 cleanup_failed=0 final_status write_result
  trap - EXIT INT TERM HUP
  set +e
  if (( artifact_dir_set )); then
    if [[ -n "$classification_file" && -f "$classification_file" ]]; then
      values="$(timeout --kill-after=2 "$MAX_PHASE_SECONDS" \
        python3 "$ROOT/scripts/fixture_e2e_report.py" classification-read \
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
      echo "FIXTURE GATE FAILED: transient evidence cleanup failed" >&2
      cleanup_failed=1
    elif [[ -e "$workdir" ]]; then
      echo "FIXTURE GATE FAILED: transient evidence remains" >&2
      cleanup_failed=1
    fi
  fi
  final_status=$status
  if (( cleanup_failed )); then
    outcome=ENVIRONMENT_FAILURE
    reason=GATE_CLEANUP_FAILED
    (( final_status == 0 )) && final_status=1
  elif (( interrupted_signal )); then
    outcome=ENVIRONMENT_FAILURE
    reason=GATE_SIGNALED
    (( final_status == 0 )) && final_status=130
  elif (( final_status == 124 )); then
    outcome=ENVIRONMENT_FAILURE
    reason=GATE_TIMEOUT
  elif (( final_status >= 125 && final_status <= 127 )); then
    outcome=ENVIRONMENT_FAILURE
    reason=GATE_PROCESS_FAILURE
  elif (( final_status >= 128 )); then
    outcome=ENVIRONMENT_FAILURE
    reason=GATE_SIGNALED
  elif (( artifact_dir_set )); then
    if (( read_failed )); then
      outcome=ENVIRONMENT_FAILURE
      if (( pytest_started )); then
        reason=GATE_REPORT_FAILED
      else
        reason=GATE_PREREQUISITE_FAILED
      fi
      (( final_status == 0 )) && final_status=1
    else
      case "$outcome" in
        PASS)
          if (( final_status != 0 )); then
            outcome=ENVIRONMENT_FAILURE
            reason=GATE_REPORT_FAILED
          fi
          ;;
        TEST_FAILURE|UNKNOWN)
          if ! (( final_status >= 1 && final_status <= 123 )); then
            outcome=ENVIRONMENT_FAILURE
            if (( final_status == 124 )); then
              reason=GATE_TIMEOUT
            elif (( final_status >= 128 )); then
              reason=GATE_SIGNALED
            else
              reason=GATE_REPORT_FAILED
              (( final_status == 0 )) && final_status=1
            fi
          fi
          ;;
        ENVIRONMENT_FAILURE)
          if (( final_status == 0 )); then
            final_status=1
          fi
          ;;
      esac
    fi
  fi
  if (( artifact_dir_set && protocol_ready )); then
    timeout --kill-after=5 "$MAX_PHASE_SECONDS" \
      python3 "$ROOT/scripts/fixture_e2e_report.py" final-result \
      --directory "$evidence" --outcome "$outcome" \
      --reason-code "$reason" --exit-code "$final_status"
    write_result=$?
    if (( write_result != 0 )); then
      echo "FIXTURE GATE FAILED: check result report could not be written" >&2
      (( final_status == 0 )) && final_status=1
    fi
  fi
  trap - EXIT
  exit "$final_status"
}
trap cleanup EXIT
trap 'interrupted_signal=1; exit 130' INT TERM HUP

if (( artifact_dir_set )); then
  private_supplied_evidence "$artifact_dir"
  evidence="$artifact_dir"
  protocol_ready=1
fi

if (( ${#required_tests[@]} == 0 )); then
  fail "no mandatory runtime cases are registered"
fi

gate_limit="${CODEGRINDER_FIXTURE_RUNTIME_TIMEOUT:-7000}"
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
    echo "FIXTURE GATE FAILED: overall gate deadline exceeded" >&2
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

check_private_size() {
  local path=$1 label=$2 size
  if [[ ! -e "$path" ]]; then
    return 0
  fi
  size="$(stat -c %s "$path")" || fail "the ${label} size could not be inspected"
  (( size <= MAX_RAW_BYTES )) || fail "the ${label} exceeds its byte bound"
}

command -v "$PODMAN" >/dev/null 2>&1 || fail "podman is not installed"
command -v uv >/dev/null 2>&1 || fail "uv is not installed"
command -v timeout >/dev/null 2>&1 || fail "timeout is not installed"
command -v python3 >/dev/null 2>&1 || fail "python3 is not installed"
[[ "$(id -u)" -ne 0 ]] || fail "the real fixture gate requires a non-root runner"

if ! version="$(run_bounded "$PODMAN" --version)"; then
  fail "podman version could not be read within the gate deadline"
fi
[[ "$version" == "podman version 4.9.3" ]] \
  || fail "podman 4.9.3 is required, observed: $version"

if ! rootless="$(run_bounded "$PODMAN" info --format '{{.Host.Security.Rootless}}')"; then
  fail "rootless Podman runtime is unavailable"
fi
[[ "$rootless" == "true" ]] || fail "Podman reports a non-rootless runtime"

if ! backend="$(run_bounded "$PODMAN" info --format '{{.Host.NetworkBackend}}')"; then
  fail "rootless network backend is unavailable"
fi
[[ -n "$backend" ]] || fail "rootless network backend is empty"

if ! runtime="$(run_bounded "$PODMAN" info --format '{{.Host.OCIRuntime.Name}}')"; then
  fail "rootless OCI runtime is unavailable"
fi
[[ -n "$runtime" ]] || fail "rootless OCI runtime is empty"

run_bounded "$PODMAN" image exists "$IMAGE" >/dev/null 2>&1 \
  || fail "pinned RustFS image is unavailable: $IMAGE"
if ! observed_digest="$(run_bounded "$PODMAN" image inspect --format '{{.Digest}}' "$IMAGE")"; then
  fail "pinned RustFS image could not be inspected"
fi
[[ "$observed_digest" == "$PINNED_DIGEST" ]] \
  || fail "pinned RustFS image digest does not match: $observed_digest"

workdir="$(mktemp -d "${TMPDIR:-/tmp}/codegrinder-fixture-runtime-work.XXXXXX")" \
  || fail "the transient evidence directory cannot be allocated"
chmod 700 "$workdir" || fail "the transient evidence directory is not private"

if (( artifact_dir_set )); then
  evidence="$artifact_dir"
elif [[ -n "${CODEGRINDER_FIXTURE_RUNTIME_EVIDENCE:-}" ]]; then
  evidence="$CODEGRINDER_FIXTURE_RUNTIME_EVIDENCE"
  private_evidence "$evidence"
else
  evidence="$workdir/evidence"
  mkdir -m 700 "$evidence" || fail "the standalone evidence directory cannot be created"
  chmod 700 "$evidence" || fail "the standalone evidence directory is not private"
fi
diagnostics="$workdir/diagnostics"
mkdir -m 700 "$diagnostics" || fail "the diagnostic directory cannot be created"
log="$workdir/pytest.log"
junit="$workdir/junit.xml"
: >"$log"
chmod 600 "$log"

export CODEGRINDER_FIXTURE_RUNTIME=1
export PYTHONPATH="$ROOT/scripts${PYTHONPATH:+:$PYTHONPATH}"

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
  -m fixture_runtime \
  -p fixture_gate \
  -p fixture_e2e_diagnostics \
  --fixture-diagnostic-dir "$diagnostics" \
  --junitxml="$junit" \
  "${gate_args[@]}" \
  tests/test_fixture_runtime.py >"$log" 2>&1
status=$?
set -e

check_private_size "$log" "pytest log"
check_private_size "$junit" "junit result"

if (( artifact_dir_set )); then
  classification_file="$workdir/classification.json"
fi
report_args=(
  --diagnostics "$diagnostics"
)
if (( artifact_dir_set )); then
  report_args+=(--classification "$classification_file")
fi
report_args+=("$evidence" "$junit" "$status" "${required_tests[@]}")
set +e
timeout --kill-after=5 "$MAX_PHASE_SECONDS" \
  python3 "$ROOT/scripts/fixture_e2e_report.py" "${report_args[@]}"
result=$?
set -e
if (( result != 0 )); then
  exit "$result"
fi
