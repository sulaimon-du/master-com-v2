#!/usr/bin/env bash
# Is anything open that should not be? (docs/LAUNCH.md, section 7; R-033)
#   sudo ./deploy/check-ports.sh server              on the server: what listens, what Docker
#                                                    publishes, the firewall, SSH
#   ./deploy/check-ports.sh outside <host>...        on your own computer: which ports answer
# Only SSH (22) and the web (80, 443) may be reachable. Changes nothing; exit 1 = something to fix.
set -euo pipefail

problems=0

bad() {
  echo "  - $*"
  problems=$((problems + 1))
}

finish() {
  if [ "$problems" -gt 0 ]; then
    echo "ports: $problems to fix"
    exit 1
  fi
  echo "ports: OK, $1"
}

inside_only() {
  # An address that other computers cannot reach.
  case "$1" in
    127.* | \[::1\] | ::1 | localhost) return 0 ;;
    *) return 1 ;;
  esac
}

allowed() {
  # The web, SSH and the replies of the hosting network's DHCP (68, 546).
  case "$1" in
    tcp/22 | tcp/80 | tcp/443 | udp/443 | udp/68 | udp/546) return 0 ;;
    *) return 1 ;;
  esac
}

server() {
  [ "$(id -u)" = 0 ] || { echo "ports: run it with sudo" >&2; exit 2; }
  local listening published proto _state _r _s where rest address port name part text
  listening="$(ss -Htuln)" || listening=""
  [ -n "$listening" ] || bad "could not read the listening ports (ss)"
  while read -r proto _state _r _s where rest; do
    [ -n "$where" ] || continue
    address="${where%:*}"
    port="${where##*:}"
    inside_only "${address%%%*}" || allowed "$proto/$port" || bad "$proto port $port listens for everyone"
  done <<<"$listening"

  # Docker opens published ports past ufw, so they are looked at separately.
  published="$(docker ps --format '{{.Names}} {{.Ports}}')" || { published=""; bad "could not ask Docker"; }
  while read -r name rest; do
    while IFS= read -r part; do
      part="${part# }"
      case "$part" in *'->'*) ;; *) continue ;; esac
      proto="${part##*/}"
      where="${part%%->*}"
      address="${where%:*}"
      port="${where##*:}"
      inside_only "$address" || allowed "$proto/$port" || bad "Docker: $name publishes $proto port $port for everyone"
    done <<<"${rest//,/$'\n'}"
  done <<<"$published"

  text="$(ufw status verbose 2>/dev/null)" || true
  grep -q '^Status: active' <<<"$text" || bad "the firewall (ufw) is off"
  grep -q '^Default: deny (incoming)' <<<"$text" || bad "the firewall does not refuse everything else by default"
  text="$(fail2ban-client status sshd 2>/dev/null)" || true
  grep -q 'Status for the jail: sshd' <<<"$text" || bad "fail2ban does not watch SSH"
  text="$(sshd -T 2>/dev/null)" || true
  grep -qx 'passwordauthentication no' <<<"$text" || bad "SSH accepts a password"
  grep -qx 'permitrootlogin no' <<<"$text" || bad "SSH lets root in"
  finish "only SSH and the web are open"
}

outside() {
  [ "$#" -gt 0 ] || { echo "usage: check-ports.sh outside <host>..." >&2; exit 2; }
  local host port dir
  # SSH and the web; then what is often left open by mistake: mail, databases, Docker, Caddy's
  # admin, the site without its proxy, panels.
  local want_open="${WANT_OPEN:-22 80 443}"
  local want_closed="${WANT_CLOSED:-21 23 25 111 139 445 465 587 1433 2019 2375 2376 2377 3000 3306 \
3389 4243 5000 5432 5433 5672 5900 5984 6379 6380 7946 8000 8001 8080 8081 8443 8888 9000 9090 \
9100 9200 9443 10000 11211 15672 27017}"
  for host in "$@"; do
    [[ "$host" =~ ^[A-Za-z0-9][A-Za-z0-9.:-]*$ ]] || { echo "ports: only the name or address, like ustoiman.tj" >&2; exit 2; }
  done
  dir="$(mktemp -d)"
  # shellcheck disable=SC2064  # the path is known now
  trap "rm -rf '$dir'" EXIT
  for host in "$@"; do
    echo "ports: trying $host"
    rm -f "${dir:?}"/*
    for port in $want_open $want_closed; do
      # The host and port are arguments, never part of the command.
      # shellcheck disable=SC2016
      { timeout 5 bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "$host" "$port" 2>/dev/null && : >"$dir/$port"; } &
    done
    wait
    for port in $want_open; do [ -e "$dir/$port" ] || bad "$host: port $port does not answer"; done
    for port in $want_closed; do [ ! -e "$dir/$port" ] || bad "$host: port $port is open"; done
  done
  finish "nothing else of the usual ports answers (TCP only)"
}

case "${1:-}" in
  server) server ;;
  outside)
    shift
    outside "$@"
    ;;
  *)
    echo "usage: check-ports.sh server | outside <host>..." >&2
    exit 2
    ;;
esac
