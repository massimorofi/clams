#!/usr/bin/env bash
# Runner for the Claudio Telegram channel test.
#
# Invokes the repo's native runner (pytest — the same runner `npm test`
# wraps) against the focused integration test that imports the channel
# module and asserts registration + configuration parsing, and exits
# non-zero on any failure.
set -u
cd "$(dirname "${BASH_SOURCE[0]}")/.."
python3 -m pytest tests/unit/test_claudio_telegram_channel.py -q
exit $?
