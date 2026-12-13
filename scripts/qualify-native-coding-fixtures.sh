#!/usr/bin/env bash
# Local actual-CLI qualification for the FIXTURE-04 native coding boundary.
#
# This gate is intentionally separate from hosted CI: it requires authenticated
# installed Codex and Pi CLIs, rootless Podman and the pinned RustFS image.
# It never skips an unavailable prerequisite and never prints credentials.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PODMAN="${CODEGRINDER_PODMAN:-podman}"
IMAGE="docker.io/rustfs/rustfs@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
PINNED_DIGEST="sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"

required_tests=(
  "tests/test_fixture_native_cli.py::test_native_codex_positive_probe"
  "tests/test_fixture_native_cli.py::test_native_codex_missing_marker_fails_while_host_ready"
  "tests/test_fixture_native_cli.py::test_native_codex_network_denial_fails_while_host_ready"
  "tests/test_fixture_native_cli.py::test_native_pi_positive_probe"
  "tests/test_fixture_native_cli.py::test_native_pi_missing_marker_fails_while_host_ready"
  "tests/test_fixture_native_cli.py::test_native_pi_closed_port_fails_while_host_ready"
)

fail() {
  echo "NATIVE CLI GATE FAILED: $*" >&2
  exit 1
}

command -v "$PODMAN" >/dev/null 2>&1 || fail "podman is not installed"
command -v uv >/dev/null 2>&1 || fail "uv is not installed"
command -v codex >/dev/null 2>&1 || fail "codex is not installed"
command -v pi >/dev/null 2>&1 || fail "pi is not installed"
[[ "$(id -u)" -ne 0 ]] || fail "the native CLI gate requires a non-root runner"

version="$("$PODMAN" --version)" || fail "podman version could not be read"
[[ "$version" == "podman version 4.9.3" ]] \
  || fail "podman 4.9.3 is required, observed: $version"
[[ "$("$PODMAN" info --format '{{.Host.Security.Rootless}}')" == "true" ]] \
  || fail "rootless Podman runtime is unavailable"
"$PODMAN" image exists "$IMAGE" >/dev/null 2>&1 \
  || fail "pinned RustFS image is unavailable: $IMAGE"
observed_digest="$("$PODMAN" image inspect --format '{{.Digest}}' "$IMAGE")" \
  || fail "pinned RustFS image could not be inspected"
[[ "$observed_digest" == "$PINNED_DIGEST" ]] \
  || fail "pinned RustFS image digest does not match: $observed_digest"

# Authentication must be present, but its output is deliberately discarded so
# no credential or token can enter the receipt.
codex login status >/dev/null 2>&1 || fail "codex authentication is unavailable"
pi auth check --provider deepseek --model deepseek-flash --json >/dev/null 2>&1 \
  || fail "pi authentication/model is unavailable"

export CODEGRINDER_NATIVE_CLI=1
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
  -m native_fixture_cli \
  -p fixture_gate \
  "${gate_args[@]}" \
  tests/test_fixture_native_cli.py
