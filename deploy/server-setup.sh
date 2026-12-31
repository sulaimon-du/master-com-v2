#!/usr/bin/env bash
# One-time setup of a fresh Ubuntu 24.04 server (docs/LAUNCH.md, section 7). Run as root:
#   scp deploy/server-setup.sh root@<server>: && ssh -t root@<server> bash server-setup.sh
# Safe to run again. It: updates the system, creates the user `ustoiman` (sudo + docker) with
# root's SSH keys, opens only SSH, 80 and 443, turns on automatic security updates, adds 2 GB of
# swap (the image build needs more than a small server may have free), installs Docker, makes a
# read-only GitHub key and, last, allows SSH by key only and never as root.
set -euo pipefail

APP_USER=ustoiman
SSHD_CONF=/etc/ssh/sshd_config.d/00-ustoiman.conf

die() {
  echo "setup: ERROR: $*" >&2
  exit 1
}

step() {
  echo "setup: == $*"
}

main() {
  [ "$(id -u)" = 0 ] || die "run it as root"
  # shellcheck source=/dev/null
  [ "$(. /etc/os-release && echo "$ID $VERSION_ID")" = "ubuntu 24.04" ] || die "this script is for Ubuntu 24.04"
  # Checked first: password sign-in is turned off below, so without a key nobody could get in.
  grep -qE '^(ssh-|ecdsa-|sk-)' /root/.ssh/authorized_keys 2>/dev/null \
    || die "root has no SSH key in /root/.ssh/authorized_keys: add your key first, or you would be locked out"

  step "system updates"
  export DEBIAN_FRONTEND=noninteractive
  # A fresh server is often still installing its own updates: let it finish, then wait for the lock.
  if command -v cloud-init >/dev/null 2>&1; then cloud-init status --wait >/dev/null 2>&1 || true; fi
  local wait_lock=(-o DPkg::Lock::Timeout=600)
  apt-get "${wait_lock[@]}" update -q || { sleep 20; apt-get "${wait_lock[@]}" update -q; } \
    || die "apt-get update failed: check the server's internet connection and run the script again"
  apt-get "${wait_lock[@]}" -yq -o Dpkg::Options::=--force-confold upgrade || die "the system updates failed; run the script again"
  apt-get "${wait_lock[@]}" install -yq ufw unattended-upgrades git curl ca-certificates openssl || die "the packages were not installed; run the script again"

  step "user $APP_USER"
  id "$APP_USER" >/dev/null 2>&1 || adduser --disabled-password --gecos "" "$APP_USER"
  usermod -aG sudo "$APP_USER"
  install -d -m 700 -o "$APP_USER" -g "$APP_USER" "/home/$APP_USER/.ssh"
  if [ ! -s "/home/$APP_USER/.ssh/authorized_keys" ]; then
    install -m 600 -o "$APP_USER" -g "$APP_USER" /root/.ssh/authorized_keys "/home/$APP_USER/.ssh/authorized_keys"
  fi
  if [ "$(passwd -S "$APP_USER" | cut -d' ' -f2)" != P ]; then
    echo "setup: choose a password for $APP_USER (asked by sudo, never for SSH); it is not shown"
    passwd "$APP_USER" || die "no password was set; run the script again"
  fi

  step "firewall"
  ufw allow OpenSSH
  ufw allow 80/tcp
  ufw allow 443/tcp
  ufw allow 443/udp
  ufw --force enable

  step "automatic security updates"
  printf '%s\n' 'APT::Periodic::Update-Package-Lists "1";' 'APT::Periodic::Unattended-Upgrade "1";' \
    >/etc/apt/apt.conf.d/20auto-upgrades

  step "swap"
  if [ -z "$(swapon --show --noheadings)" ]; then
    [ -f /swapfile ] || fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
    swapon /swapfile
    grep -q '^/swapfile ' /etc/fstab || echo "/swapfile none swap sw 0 0" >>/etc/fstab
  fi

  step "Docker"
  if ! command -v docker >/dev/null 2>&1; then
    { curl -fsSL https://get.docker.com | sh; } || die "Docker was not installed; run the script again"
  fi
  usermod -aG docker "$APP_USER"
  local version
  version="$(docker version --format '{{.Server.Version}}')" || die "Docker does not run"
  [ "${version%%.*}" -ge 27 ] || die "Docker $version is too old: 27 or newer is needed (IPv6)"
  docker compose version >/dev/null || die "docker compose is missing"

  step "GitHub key (read only)"
  local key="/home/$APP_USER/.ssh/github_deploy"
  [ -f "$key" ] || sudo -u "$APP_USER" ssh-keygen -q -t ed25519 -N "" -C "ustoiman server" -f "$key"
  if ! grep -qs github_deploy "/home/$APP_USER/.ssh/config"; then
    printf 'Host github.com\n  IdentityFile ~/.ssh/github_deploy\n' >>"/home/$APP_USER/.ssh/config"
    chown "$APP_USER:$APP_USER" "/home/$APP_USER/.ssh/config"
    chmod 600 "/home/$APP_USER/.ssh/config"
  fi

  # Last on purpose: until here root can still sign in, so after any failure the same command can
  # simply be run again. Root is switched off only when the new user is known to get in.
  step "SSH by key only"
  if [ ! -f "$SSHD_CONF" ]; then
    local answer=""
    echo "setup: open a SECOND terminal on your computer and run: ssh $APP_USER@<server>"
    echo "setup: it must sign you in without asking for a password."
    read -r -p "setup: did it work? Type yes: " answer || true
    [ "$answer" = yes ] || die "SSH was left as it is, root can still sign in. Fix the sign-in of $APP_USER and run the script again"
  fi
  # sshd takes the FIRST value it reads and the files are read by name: 00- comes before the
  # cloud image's own 50-cloud-init.conf, which may allow passwords.
  printf '%s\n' "PasswordAuthentication no" "KbdInteractiveAuthentication no" "PermitRootLogin no" >"$SSHD_CONF"
  mkdir -p /run/sshd
  refuse_ssh() {
    rm -f "$SSHD_CONF"
    die "$1; the SSH settings were left as they were"
  }
  sshd -t || refuse_ssh "the SSH settings are not valid"
  local want effective
  effective="$(sshd -T 2>/dev/null)" || refuse_ssh "could not read the SSH settings"
  for want in "passwordauthentication no" "kbdinteractiveauthentication no" "permitrootlogin no"; do
    grep -qx "$want" <<<"$effective" || refuse_ssh "SSH did not take the setting '$want'"
  done
  systemctl restart ssh

  echo
  step "done"
  [ -n "$(ip -6 addr show scope global 2>/dev/null)" ] \
    || echo "setup: WARNING: no public IPv6 address. Turn IPv6 on in Hetzner (LAUNCH.md 7.1)."
  echo "Root can no longer sign in. From now on: ssh $APP_USER@<server>"
  echo "Next: GitHub -> the repository -> Settings -> Deploy keys -> Add, without write access:"
  cat "$key.pub"
}

main "$@"
exit 0
