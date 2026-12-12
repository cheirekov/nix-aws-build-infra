#!/usr/bin/env bash
set -euo pipefail

[[ "$("$1/bin/nix-aws-fixture")" == cache-ok ]]
