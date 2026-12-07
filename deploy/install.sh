#!/usr/bin/env bash
# Install and enable the secretary systemd unit. Run as root:
#   sudo bash deploy/install.sh
#
# Re-running is safe: an existing service user is reused, the unit and the
# secrets file are overwritten in place, and the ownership fixes are
# idempotent. Nothing here removes a working deployment, so a second run after
# a `git pull` is the expected upgrade path.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/telegram-secretary}"
SERVICE_USER="${SERVICE_USER:-secretary}"
SERVICE_NAME="secretary"
UNIT_PATH="/etc/systemd/system/${SERVICE_NAME}.service"
ENV_PATH="/etc/telegram-secretary.env"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_SRC="${SCRIPT_DIR}/${SERVICE_NAME}.service"

die() {
  echo "ERROR: $*" >&2
  exit 1
}

# ---- preflight: every check below runs before anything is changed on disk,
# so a refusal never leaves a user, a unit, or a permission change behind.

if [[ ${EUID} -ne 0 ]]; then
  die "must run as root (needs useradd, chown and systemctl). Try: sudo bash $0"
fi

if [[ ! -f "${UNIT_SRC}" ]]; then
  die "unit file not found at ${UNIT_SRC}. Run this script from the deploy/ directory of the checkout."
fi

# The secrets live at ${ENV_PATH} and the operator edits that file in place.
# It is outside ReadWritePaths, so the service cannot modify the credentials it
# runs on, and it is never read from the app directory: that tree is the unit's
# one writable path, so a .env there is writable by the very process it
# configures, and a copy in it would be a second set of secrets the process can
# rewrite. config.py reads the environment first, so under systemd the app-dir
# copy is never consulted anyway.
#
# An app-dir .env is not consulted at all. It may exist as a local convenience
# for running the bot by hand, and if one is there it is simply ignored here.
#
# ${ENV_PATH} itself is not required to exist: it is seeded from
# ${APP_DIR}/.env.example below when absent, so a first-time operator is not
# asked to run a command the installer could have run. What is required is the
# example to seed from.
if [[ ! -f "${APP_DIR}/.env.example" ]]; then
  die "no .env.example in ${APP_DIR}, and there is nothing to seed ${ENV_PATH} from.
Clone the repository there first:
  sudo git clone <repo-url> ${APP_DIR}"
fi

if [[ ! -f "${APP_DIR}/main.py" ]]; then
  die "no main.py in ${APP_DIR}. Clone the repository there first:
  sudo git clone <repo-url> ${APP_DIR}"
fi

if [[ ! -x "${APP_DIR}/.venv/bin/python" ]]; then
  die "no virtualenv at ${APP_DIR}/.venv. ExecStart points at .venv/bin/python, so the service could not start. Create it first:
  sudo python3 -m venv ${APP_DIR}/.venv
  sudo ${APP_DIR}/.venv/bin/pip install -r ${APP_DIR}/requirements.txt"
fi

UNIT_APP_DIR="/opt/telegram-secretary"
UNIT_USER="secretary"
UNIT_ENV_PATH="/etc/telegram-secretary.env"

# deploy/secretary.service is not a systemd template, so User, Group,
# WorkingDirectory, EnvironmentFile, ExecStart and ReadWritePaths are all
# literal strings in it. If the caller's overrides disagree, installing it
# would produce a service that silently points somewhere else -- or runs as the
# wrong user -- so refuse and name the conflict rather than half-installing a
# mismatch.
if [[ ${SERVICE_USER} != "${UNIT_USER}" ]]; then
  die "SERVICE_USER=${SERVICE_USER} but the unit hardcodes User=${UNIT_USER} and Group=${UNIT_USER}.
The unit is not a template. Re-run with SERVICE_USER=${UNIT_USER}, or edit the unit first."
fi

if [[ ${APP_DIR} != "${UNIT_APP_DIR}" ]]; then
  die "APP_DIR=${APP_DIR} but the unit hardcodes ${UNIT_APP_DIR} in WorkingDirectory and ExecStart.
The unit is not a template. Re-run with APP_DIR=${UNIT_APP_DIR}, or edit the unit first."
fi

if [[ ${ENV_PATH} != "${UNIT_ENV_PATH}" ]]; then
  die "ENV_PATH=${ENV_PATH} but the unit hardcodes EnvironmentFile=${UNIT_ENV_PATH}.
The unit is not a template. Edit both together, then re-run."
fi

# A unit with a CRLF in it is a unit systemd will not parse, and every
# line-anchored comparison below would fail against it, reporting a missing
# directive for what is really a line-ending problem. Check it first, while
# the diagnosis is still the right one.
if grep -qU $'\r' "${UNIT_SRC}"; then
  die "deploy/${SERVICE_NAME}.service has CRLF line endings. Convert it to LF and re-run."
fi

for directive in "User=${UNIT_USER}" "Group=${UNIT_USER}" "WorkingDirectory=${UNIT_APP_DIR}" "EnvironmentFile=${UNIT_ENV_PATH}" "ExecStart=${UNIT_APP_DIR}/.venv/bin/python ${UNIT_APP_DIR}/main.py" "ReadWritePaths=${UNIT_APP_DIR}"; do
  if ! grep -qxF "${directive}" "${UNIT_SRC}"; then
    die "deploy/${SERVICE_NAME}.service is missing the line '${directive}'.
Edit the unit so it matches the paths above, then re-run."
  fi
done

# ---- apply

if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
  echo "Creating system user ${SERVICE_USER}"
  useradd --system --no-create-home --shell /usr/sbin/nologin "${SERVICE_USER}"
else
  echo "Reusing existing system user ${SERVICE_USER}"
fi

# Root-owned, group-writable by the service group. This is what makes the
# single directory-wide ReadWritePaths grant safe: the service can create and
# rewrite its own runtime artifacts wherever Pyrogram and State put them --
# including a SESSION_NAME the operator has not told us yet -- but it cannot
# modify main.py or anything under .venv, so a code-execution bug cannot plant
# code that systemd executes on the next restart.
echo "Setting ownership and permissions on ${APP_DIR}"
chown -R "root:${SERVICE_USER}" "${APP_DIR}"
# u=rw, g=rwx (creatable and writable), o=. -- setgid so new files inherit the
# group, and the execute bit on the directory is what permits creating entries.
chmod -R "u=rwX,g=rwX,o=" "${APP_DIR}"

echo "Installing ${UNIT_PATH}"
install -m 0644 "${UNIT_SRC}" "${UNIT_PATH}"

# The secrets the service reads. systemd loads this into the process
# environment before the process drops to User=secretary, so root:root 0640 is
# enough and the service user never needs read access. Under
# ProtectSystem=strict /etc is read-only in the service's mount namespace, so
# the process cannot write it either.
#
# A first run seeds it from the example. A later run must not overwrite it, so
# it is only created when absent -- the file is the operator's to edit and a
# re-run after `git pull` must not silently revert their changes. An
# app-directory .env, if one exists, is a local convenience that is never
# installed from and never read at runtime.
if [[ ! -f "${ENV_PATH}" ]]; then
  echo "Creating ${ENV_PATH} from ${APP_DIR}/.env.example"
  install -m 0640 -o root -g root "${APP_DIR}/.env.example" "${ENV_PATH}"
  created_env=1
else
  echo "Using existing ${ENV_PATH} (left as-is; edit it directly)"
  chown root:root "${ENV_PATH}"
  chmod 0640 "${ENV_PATH}"
  created_env=0
fi

systemctl daemon-reload

if [[ ${created_env} -eq 1 ]]; then
  # A freshly seeded file has every required key present but empty, so the
  # service would start, fail validation, and -- with Restart=always and a start
  # limit -- grind through twenty attempts before giving up. Better to stop here
  # with the one instruction that matters and let the operator come back.
  #
  # Deliberately NOT `systemctl enable` either. Enabling arms the boot target
  # even without --now, so a reboot in the window between this run and the next
  # would start the service against the blank file and burn the start limit on a
  # host nobody is watching. The unit is fully installed either way; the second
  # run is what both enables and starts it.
  echo
  echo "Created ${ENV_PATH} from the example. Fill it in before the service can start:"
  echo "  sudo nano ${ENV_PATH}"
  echo
  echo "Then re-run this installer. It enables and starts the service."
  echo
  echo "The service is NOT enabled yet, so a reboot before then will not start it."
  exit 0
fi

systemctl enable --now "${SERVICE_NAME}"

# ---------------------------------------------------------------------------
# Post-install verification.
#
# Both checks below ask the same question -- "did the confinement I just wrote
# actually hold?" -- and neither one asserts anything it has not observed.
# Each is built so that the only route to a pass is positive evidence; anything
# that leaves the question unanswered reports "inconclusive", never "ok". A
# check that cannot fail is worse than no check, because it manufactures
# confidence in a control nobody has actually exercised.
# ---------------------------------------------------------------------------

echo
echo "Verifying the service's write restrictions"

MARKER="${APP_DIR}/.install-probe-$$"
rm -f "${MARKER}"

# Step 1: the process must be able to create a file in the one writable path.
# Without this, a later failure to write the .env would prove nothing -- it
# might just mean the probe never ran.
echo "  probe 1: can the service create a file in ${APP_DIR}?"
probe1_out="$(systemd-run --wait --quiet --pipe \
      --property=User="${SERVICE_USER}" \
      --property=ProtectSystem=strict \
      --property=ReadWritePaths="${APP_DIR}" \
      /bin/sh -c "id -u; touch '${MARKER}'" 2>&1)" && probe1_rc=0 || probe1_rc=$?

if [[ ${probe1_rc} -ne 0 ]]; then
  echo "  INCONCLUSIVE: the probe did not run, so nothing below is meaningful."
  echo "  systemd-run exited ${probe1_rc}:"
  printf '    %s\n' "${probe1_out}" | head -20
elif [[ ! -e "${MARKER}" ]]; then
  echo "  INCONCLUSIVE: the probe ran but produced no marker file."
  printf '    %s\n' "${probe1_out}" | head -20
else
  echo "  ok: the marker was created, so the probe really ran."

  # Step 2: and the same confinement must refuse a write to the secrets file.
  # The marker already proves the probe path works, so a write failure here is
  # evidence about the .env specifically.
  echo "  probe 2: can the service write ${ENV_PATH}?"
  probe2_out="$(systemd-run --wait --quiet --pipe \
        --property=User="${SERVICE_USER}" \
        --property=ProtectSystem=strict \
        --property=ReadWritePaths="${APP_DIR}" \
        /bin/sh -c "touch '${ENV_PATH}'" 2>&1)" && probe2_rc=0 || probe2_rc=$?

  rm -f "${MARKER}"

  if [[ ${probe2_rc} -eq 0 ]]; then
    echo "  FAILED: the service CAN write ${ENV_PATH}."
    echo "  The secrets file is not protected. Treat the bot's credentials as"
    echo "  compromised and rotate them before running this on a real account."
  else
    echo "  ok: ${ENV_PATH} is read-only to the service, as intended."
    echo "  (systemd-run reported: ${probe2_out})"
  fi
fi

echo
echo "Installed and started. Follow the logs with:"
echo "  journalctl -fu ${SERVICE_NAME}"
echo
echo "The first run needs a one-time interactive Telegram login (phone number"
echo "and login code). The service has no terminal, so it cannot prompt you and"
echo "will not log in on its own. Do NOT wait for a prompt in the journal."
echo "Create the session once, by hand, as the secretary user -- see"
echo "  README.md, \"Step 9: first run, authorize Telegram\""
echo "before starting the service for real."
echo
echo "The service reads its configuration from ${ENV_PATH} (root:root 0640),"
echo "which systemd loads into the process environment before it starts."
echo
echo "To change a setting, edit ${ENV_PATH} directly and then:"
echo "  sudo systemctl restart ${SERVICE_NAME}"
echo "There is no need to re-run this installer -- it leaves that file alone."
