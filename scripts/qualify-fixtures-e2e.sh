#!/usr/bin/env bash
# Host-only real-service qualification for fixture-aware independent VERIFY.
#
# This gate is deliberately separate from hosted CI. It requires a non-root
# rootless Podman runtime, the exact pinned RustFS image, uv with the locked
# candidate environment, loopback ports and a private writable evidence
# directory. It never skips an unavailable prerequisite, accepts an empty
# required-case list, or prints unredacted child output. Raw pytest output and
# JUnit, plus bounded failed-case diagnostics, remain in a transient private
# directory; only allowlisted case receipts and a safe summary are retained.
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
  "tests/test_fixture_verify_e2e.py::test_e1_owned_verify_order_and_independence"
  "tests/test_fixture_verify_e2e.py::test_e2_borrowed_fresh_namespace"
  "tests/test_fixture_verify_e2e.py::test_e3_missing_prerequisite_blocks_checks"
  "tests/test_fixture_verify_e2e.py::test_e4_occupied_namespace_blocks_checks"
  "tests/test_fixture_verify_e2e.py::test_e5_wrong_credentials_blocks_checks"
  "tests/test_fixture_verify_e2e.py::test_e6_cleanup_failure_propagates"
  "tests/test_fixture_verify_e2e.py::test_e7_gate_rejects_missing_skipped_xfailed_empty"
  "tests/test_fixture_verify_e2e.py::test_h8_workflow_code_and_fresh_ordered_verify_two_owned_fixtures"
  "tests/test_fixture_verify_e2e.py::test_h9_verify_negative_replan_fixup_and_fresh_verify"
  "tests/test_fixture_verify_e2e.py::test_h10_cancellation_before_and_after_launch"
  "tests/test_fixture_verify_e2e.py::test_h11_crash_restart_boundaries_and_foreign_control"
  "tests/test_fixture_verify_e2e.py::test_h12_verify_result_recovery_and_altered_evidence"
  "tests/test_fixture_verify_e2e.py::test_h13_changed_inputs_and_missing_original_pin"
  "tests/test_fixture_verify_e2e.py::test_h14_workflow_cancellation_before_and_after_launch"
  "tests/test_fixture_verify_e2e.py::test_s15_standalone_owned_check_and_cleanup"
  "tests/test_fixture_verify_e2e.py::test_s16_standalone_start_status_restart_stop"
  "tests/test_fixture_verify_e2e.py::test_s17_standalone_multi_failure_and_recovery"
  "tests/test_fixture_verify_e2e.py::test_s18_standalone_workflow_noninterference"
  "tests/test_fixture_verify_e2e.py::test_s19_standalone_external_probe_only"
  "tests/test_fixture_verify_e2e.py::test_s20_standalone_crash_and_foreign_refusal"
  "tests/test_fixture_verify_e2e.py::test_n21_installed_codex_complete_owned_workflow"
  "tests/test_fixture_verify_e2e.py::test_n22_installed_pi_complete_owned_workflow"
  "tests/test_fixture_verify_e2e.py::test_p23_public_run_installed_codex"
  "tests/test_fixture_verify_e2e.py::test_p24_public_run_installed_pi"
  "tests/test_fixture_verify_e2e.py::test_p25_public_resume_retained_and_crash_continuation"
  "tests/test_fixture_verify_e2e.py::test_p26_public_borrowed_rustfs_fresh_namespace_and_controls"
  "tests/test_fixture_verify_e2e.py::test_p27_public_standalone_owned_lifecycle_and_noninterference"
  "tests/test_fixture_verify_e2e.py::test_p28_public_cancellation_crash_reconciliation_refusals"
  "tests/test_fixture_verify_e2e.py::test_p29_public_fail_closed_guards_and_secret_free_diagnostics"
  "tests/test_fixture_verify_e2e.py::test_c30_fixture_free_attempt_capture"
  "tests/test_fixture_verify_e2e.py::test_c31_fixture_attempt_capture"
  "tests/test_fixture_verify_e2e.py::test_c32_capture_restart_and_second_interruption"
  "tests/test_fixture_verify_e2e.py::test_c33_capture_evidence_refusals"
)

fail() {
  echo "FIXTURE VERIFY E2E GATE FAILED: $*" >&2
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
      echo "FIXTURE VERIFY E2E GATE FAILED: transient evidence cleanup failed" >&2
      cleanup_failed=1
    elif [[ -e "$workdir" ]]; then
      echo "FIXTURE VERIFY E2E GATE FAILED: transient evidence remains" >&2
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
      echo "FIXTURE VERIFY E2E GATE FAILED: check result report could not be written" >&2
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

# The supplied artifact directory is retained in shell state for reporting,
# finalization and cleanup, but must never leak into preflight commands, the
# pytest run or any nested coding/check child.
unset CODEGRINDER_CHECK_ARTIFACT_DIR

if (( ${#required_tests[@]} == 0 )); then
  fail "no mandatory cases are registered"
fi

gate_limit="${CODEGRINDER_FIXTURE_VERIFY_E2E_TIMEOUT:-7000}"
[[ "$gate_limit" =~ ^[1-9][0-9]*$ ]] \
  || fail "gate timeout must be a positive integer"
(( ${#gate_limit} <= 4 )) \
  || fail "gate timeout must be at most ${MAX_OVERRIDE_SECONDS} seconds"
(( gate_limit <= MAX_OVERRIDE_SECONDS )) \
  || fail "gate timeout must be at most ${MAX_OVERRIDE_SECONDS} seconds"
(( gate_limit < MAX_GATE_SECONDS )) \
  || fail "gate timeout must be strictly below ${MAX_GATE_SECONDS} seconds"

gate_deadline=$(( SECONDS + gate_limit ))
# The command's overall limit is 7200 seconds. Leave bounded room for the
# pytest process kill grace, reporting and transient-directory cleanup.
reserved_seconds=$(( MAX_PHASE_SECONDS * 3 ))

remaining_seconds() {
  local left=$(( gate_deadline - SECONDS ))
  if (( left <= 0 )); then
    echo "FIXTURE VERIFY E2E GATE FAILED: overall gate deadline exceeded" >&2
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
[[ "$(id -u)" -ne 0 ]] || fail "the fixture VERIFY end-to-end gate requires a non-root runner"

if ! version="$(run_bounded "$PODMAN" --version)"; then
  fail "podman version could not be read within the gate deadline"
fi
[[ "$version" == "podman version 4.9.3" ]] \
  || fail "podman 4.9.3 is required, observed: $version"

if ! rootless="$(run_bounded "$PODMAN" info --format '{{.Host.Security.Rootless}}')"; then
  fail "rootless Podman runtime is unavailable"
fi
[[ "$rootless" == "true" ]] || fail "rootless Podman runtime is unavailable"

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

run_bounded uv sync --locked --group dev >/dev/null 2>&1 \
  || fail "the locked candidate environment could not be synchronized"
run_bounded uv run --no-sync python -c 'import codegrinder, pytest' >/dev/null 2>&1 \
  || fail "the locked candidate environment cannot import codegrinder and pytest"

# Installed coding adapters and authenticated selected models are mandatory for
# N21/N22. Never print authentication output or credentials into the gate.
command -v codex >/dev/null 2>&1 || fail "codex is not installed"
command -v pi >/dev/null 2>&1 || fail "pi is not installed"
run_bounded codex login status >/dev/null 2>&1 \
  || fail "codex authentication is unavailable"
run_bounded pi auth check --provider deepseek --model deepseek-flash --json >/dev/null 2>&1 \
  || fail "pi authentication/model is unavailable"

if (( ! artifact_dir_set )); then
  if [[ -n "${CODEGRINDER_FIXTURE_VERIFY_E2E_EVIDENCE:-}" ]]; then
    evidence="$CODEGRINDER_FIXTURE_VERIFY_E2E_EVIDENCE"
    private_evidence "$evidence"
  else
    evidence="$(mktemp -d "${TMPDIR:-/tmp}/codegrinder-fixture-verify-e2e.XXXXXX")" \
      || fail "the evidence directory cannot be allocated"
    chmod 700 "$evidence" || fail "the evidence directory is not private"
    [[ -w "$evidence" ]] || fail "the evidence directory is not writable"
  fi
fi

workdir="$(mktemp -d "${TMPDIR:-/tmp}/codegrinder-fixture-verify-e2e-work.XXXXXX")" \
  || fail "the transient evidence directory cannot be allocated"
chmod 700 "$workdir" || fail "the transient evidence directory is not private"
diagnostics="$workdir/diagnostics"
mkdir -m 700 "$diagnostics" || fail "the diagnostic directory cannot be created"
log="$workdir/pytest.log"
junit="$workdir/junit.xml"
: >"$log"
chmod 600 "$log"

export CODEGRINDER_FIXTURE_VERIFY_E2E=1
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
  -m fixture_verify_e2e \
  -p fixture_gate \
  -p fixture_e2e_diagnostics \
  --fixture-diagnostic-dir "$diagnostics" \
  --junitxml="$junit" \
  "${gate_args[@]}" \
  tests/test_fixture_verify_e2e.py >"$log" 2>&1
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
