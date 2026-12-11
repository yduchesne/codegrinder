#!/usr/bin/env bash
# Mandatory real fixture-runtime gate.
#
# This script fails closed. It never skips an unavailable prerequisite, never
# substitutes a mutable image tag and never accepts a missing mandatory case.
# It runs only the real-runtime test module with a gate plugin that requires
# every listed node ID to be collected and to pass without skip/xfail.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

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
)

if (( ${#required_tests[@]} == 0 )); then
  echo "FIXTURE GATE FAILED: no mandatory runtime cases are registered" >&2
  exit 1
fi

fail() {
  echo "FIXTURE GATE FAILED: $*" >&2
  exit 1
}

command -v "$PODMAN" >/dev/null 2>&1 || fail "podman is not installed"
command -v uv >/dev/null 2>&1 || fail "uv is not installed"

[[ "$(id -u)" -ne 0 ]] || fail "the real fixture gate requires a non-root runner"

version="$("$PODMAN" --version)" || fail "podman version could not be read"
[[ "$version" == "podman version 4.9.3" ]] \
  || fail "podman 4.9.3 is required, observed: $version"

rootless="$("$PODMAN" info --format '{{.Host.Security.Rootless}}')" \
  || fail "rootless Podman runtime is unavailable"
[[ "$rootless" == "true" ]] || fail "Podman reports a non-rootless runtime"

backend="$("$PODMAN" info --format '{{.Host.NetworkBackend}}')" \
  || fail "rootless network backend is unavailable"
[[ -n "$backend" ]] || fail "rootless network backend is empty"
runtime="$("$PODMAN" info --format '{{.Host.OCIRuntime.Name}}')" \
  || fail "rootless OCI runtime is unavailable"
[[ -n "$runtime" ]] || fail "rootless OCI runtime is empty"

"$PODMAN" image exists "$IMAGE" >/dev/null 2>&1 \
  || fail "pinned RustFS image is unavailable: $IMAGE"
observed_digest="$("$PODMAN" image inspect --format '{{.Digest}}' "$IMAGE")" \
  || fail "pinned RustFS image could not be inspected"
[[ "$observed_digest" == "$PINNED_DIGEST" ]] \
  || fail "pinned RustFS image digest does not match: $observed_digest"

export CODEGRINDER_FIXTURE_RUNTIME=1
export PYTHONPATH="$ROOT/scripts${PYTHONPATH:+:$PYTHONPATH}"

gate_args=()
for nodeid in "${required_tests[@]}"; do
  gate_args+=("--fixture-required-test" "$nodeid")
done

uv run --no-sync pytest \
  -q \
  -o addopts= \
  --strict-markers \
  -m fixture_runtime \
  -p fixture_gate \
  "${gate_args[@]}" \
  tests/test_fixture_runtime.py
