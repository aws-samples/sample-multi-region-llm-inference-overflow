#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Every check that needs no running controller, in order. Stops at the first failure.
#
#   scripts/check.sh [config.toml]
#
#   1. unit tests (no AWS access), and the TypeScript and Java router tests if npm or mvn is installed
#   2. CDK synth tests, if aws-cdk-lib is installed
#   3. the config file loads (residency, names, thresholds)
#   4. account checks with your credentials: quotas, images, model files, role (read-only)
#   5. plan: what the controller would decide right now (read-only)
set -euo pipefail
cd "$(dirname "$0")/.."
CONFIG="${1:-config.toml}"
PY="${PYTHON:-python3}"
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"

step() { printf '\n\033[1m== %s\033[0m\n' "$1"; }

step "1/5 unit tests"
"$PY" -m unittest discover -s tests
"$PY" -m unittest discover -s demo/tests -p 'test_demo.py'
if command -v npm >/dev/null; then
  (cd clients/typescript && npm install --no-audit --no-fund --silent && npm test --silent)
else
  echo "skipped TypeScript router tests: npm not installed"
fi
if command -v mvn >/dev/null; then
  (cd clients/java && mvn -q test)
else
  echo "skipped Java router tests: mvn not installed"
fi

step "2/5 CDK synth tests"
if "$PY" -c "import aws_cdk" 2>/dev/null; then
  (cd infra && "$PY" -m unittest test_stack test_caller_network test_caller_eks test_controller_network)
  "$PY" -m unittest discover -s demo/tests -p 'test_stack.py'
else
  echo "skipped: aws-cdk-lib not installed (pip install -r infra/requirements.txt)"
fi

step "3/5 config file: $CONFIG"
[ -f "$CONFIG" ] || { echo "no $CONFIG: run  $PY -m xr_overflow.onboard  first"; exit 1; }
"$PY" -c "import sys; from xr_overflow.config import load_config; c = load_config(sys.argv[1]); \
print('OK:', ', '.join(f'{w.id} ({w.home} + {len(w.fallbacks)} fallbacks)' for w in c.workloads))" "$CONFIG"

if ! "$PY" -c "import boto3; boto3.client('sts').get_caller_identity()" 2>/dev/null; then
  step "4-5/5 skipped: no AWS credentials"
  exit 0
fi
step "4/5 account checks (read-only)"
"$PY" -m xr_overflow.validate "$CONFIG"

step "5/5 plan (read-only)"
"$PY" -m xr_overflow.plan "$CONFIG"
