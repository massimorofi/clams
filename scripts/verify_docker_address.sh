#!/bin/sh
# verify_docker_address.sh — self-contained POSIX-sh check.
#
# Locates the CLI Runner's Docker daemon check source and asserts it derives
# the daemon address from DOCKER_HOST / configuration rather than from a
# hardcoded default. Exits 0 when the check passes, 1 with a diagnostic
# message otherwise.
set -u

prog="verify_docker_address"

fail() {
    printf '%s: FAIL: %s\n' "$prog" "$1" >&2
    exit 1
}

# Repository root: this script lives in <root>/scripts.
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd) || fail "cannot resolve repository root"

# --- 1. Locate the CLI Runner Docker daemon check source -------------------
src=""
for c in "src/clams/docker_avail.py" "clams/docker_avail.py"; do
    if [ -f "$root/$c" ]; then
        src="$root/$c"
        break
    fi
done
[ -n "$src" ] || fail "cannot locate the CLI Runner Docker daemon check source (looked for src/clams/docker_avail.py under $root)"

# --- 2. The source must read the daemon address from DOCKER_HOST -----------
grep -q 'DOCKER_HOST' "$src" || \
    fail "$src never mentions DOCKER_HOST: the daemon address is not derived from configuration"

grep -Eq 'os\.environ|getenv|env\.get' "$src" || \
    fail "$src references DOCKER_HOST but never reads the environment: the daemon address is not derived from configuration"

# --- 3. No hardcoded daemon address literals -------------------------------
if grep -Eq 'tcp://(localhost|127\.0\.0\.1|\[::1\])|localhost:2375|127\.0\.0\.1:2375' "$src"; then
    fail "$src hardcodes a daemon address (tcp://localhost or :2375 literal) instead of deriving it from DOCKER_HOST"
fi

# --- 4. The stock socket path may only appear as a named fallback constant --
inline=$(grep -n '/var/run/docker\.sock' "$src" | grep -v 'DEFAULT_DOCKER_SOCKET' || true)
[ -z "$inline" ] || \
    fail "$src uses the default socket path inline instead of a named fallback constant: $inline"

# --- 5. Inside docker_available(), DOCKER_HOST is consulted first ----------
order=$(awk '
    /^def docker_available/ { infn = 1 }
    infn && /^def / && !/^def docker_available/ { infn = 0 }
    infn && /DOCKER_HOST/ && !hostline { hostline = NR }
    infn && /DEFAULT_DOCKER_SOCKET/ && !sockline { sockline = NR }
    END {
        if (!hostline) print "nohost"
        else if (!sockline || hostline < sockline) print "ok"
        else print "bad"
    }
' "$src")
[ "$order" = "ok" ] || \
    fail "$src does not consult DOCKER_HOST before the hardcoded default socket inside docker_available() (verdict: $order)"

# --- 6. The clamsctl daemon gate routes through the configured probe -------
if [ -f "$root/clamsctl" ]; then
    grep -Eq 'docker_avail|DOCKER_HOST' "$root/clamsctl" || \
        fail "$root/clamsctl daemon gate does not route through the configured-endpoint probe"
fi

printf '%s: OK: %s derives the Docker daemon address from DOCKER_HOST/configuration, not a hardcoded default\n' "$prog" "$src"
exit 0
