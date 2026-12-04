#!/bin/sh
# What the OpenRC service runs (as user mcp-harmony). Loads the environment
# file, then replaces itself with the server, so supervise-daemon watches the
# server process itself. Run it by hand to see exactly what the service does:
#   su -s /bin/sh mcp-harmony -c /opt/mcp-server-harmony/run.sh
set -eu
ENV_FILE="${MCP_HARMONY_ENV:-/etc/mcp-server-harmony/env}"
if [ -r "$ENV_FILE" ]; then
	set -a  # export every variable the file sets
	# shellcheck disable=SC1090
	. "$ENV_FILE"
	set +a
fi
export HARMONY_CONFIG_DIR="${HARMONY_CONFIG_DIR:-/var/lib/mcp-server-harmony}"
# MCP_SERVE_ARGS is split into words on purpose (e.g. "--dry-run --no-redact")
# shellcheck disable=SC2086
# The venv beside this script: /opt/mcp-server-harmony/venv after install.sh, or the release's own
# under ha-deploy's release mode, where this is /opt/mcp-server-harmony/current/run.sh (a link
# to the running release, hence readlink). `python -m`, not the venv's mcp-server-harmony script:
# that script names the interpreter by the path the venv was built at, and a release is built in
# one place and run from another.
here=$(dirname "$(readlink -f "$0")")
exec "$here/venv/bin/python" -m harmony_mcp serve --http ${MCP_SERVE_ARGS:-}
