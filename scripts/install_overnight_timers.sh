#!/usr/bin/env bash
# Idempotent install of night-conductor, Docker ecosystem, merge-poll, batch-review (and the pack loop it starts), weekly wiki-refresh and weekly
# history-replay, weekly Opus bughunt, daily stranded-work sweep, nightly tags (#608), hourly watchdog, provider-usage (#1019), pr-state (#2552) and daily session-usage (#1611) user timers.
#
#   bash scripts/install_overnight_timers.sh                                  # the default profile's timers
#   bash scripts/install_overnight_timers.sh --profile NAME [--at HH:MM] [--no-enable]
#   bash scripts/install_overnight_timers.sh --day-pack-loop [--no-enable]
#   bash scripts/install_overnight_timers.sh --cleanup-crew [--no-enable]
#   bash scripts/install_overnight_timers.sh --governance-crew [--no-enable]
#
# --profile installs only ai-audit-profile@NAME.timer: the nightly repo audit of the audit profile under
# ~/.config/ai-code-auditor/profiles/NAME (auditor/profile.py). It refuses a profile that doesn't validate, and a
# start time (default 06:30, the host's local time) that overlaps the rest window, another overnight timer or a GPU
# lease window (`ai-audit profile schedule --at HH:MM`). --no-enable installs the units without starting the timer.
#
# --day-pack-loop installs only ai-audit-pack-loop-day.timer: the pack loop once a day at 15:00 (local), on Claude
# alone, under its own $5 (the unit's --budget-usd). It spends money every day, so the default install leaves it out.
#
# --cleanup-crew installs only the cleanup crew's timers: every 15 minutes, a session as its author for each blocked
# agent PR (auditor/pr_scanner.py), under spend.pr_scanner_day_usd, and once a day a look at the open issues (auditor/issues_audit.py). It spends money every day, so the default install
# leaves it out too.
#
# --governance-crew installs only the governance crew's deterministic ($0) timers: daily eval-bot proposals
# (ai-audit-eval-bot.timer), daily Chancellor digest refresh (ai-audit-chancellor.timer), and hourly
# dependency-sweeper release of blocked-by-dev / waiting-for-pr PRs (ai-audit-dependency-sweeper.timer).
# Opt-in so hosts enable governance automation deliberately.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

PROFILE=""
AT="06:30"
ENABLE=1
DAY_LOOP=0
CREW=0
GOV_CREW=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile) PROFILE="${2:?--profile needs a name}"; shift 2 ;;
    --at) AT="${2:?--at needs HH:MM}"; shift 2 ;;
    --no-enable) ENABLE=0; shift ;;
    --day-pack-loop) DAY_LOOP=1; shift ;;
    --cleanup-crew) CREW=1; shift ;;
    --governance-crew) GOV_CREW=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
if (( (${#PROFILE} > 0) + DAY_LOOP + CREW + GOV_CREW > 1 )); then
  echo "--profile, --day-pack-loop, --cleanup-crew and --governance-crew are separate installs" >&2
  exit 2
fi
if [[ ( "$DAY_LOOP" == 1 || "$CREW" == 1 || "$GOV_CREW" == 1 ) && "$AT" != "06:30" ]]; then
  echo "--at goes with --profile NAME (the others' times are their timers' own)" >&2
  exit 2
fi
if [[ -z "$PROFILE" && "$DAY_LOOP" == 0 && "$CREW" == 0 && "$GOV_CREW" == 0 && ( "$AT" != "06:30" || "$ENABLE" == 0 ) ]]; then
  echo "--at and --no-enable go with --profile NAME, --day-pack-loop, --cleanup-crew or --governance-crew" >&2
  exit 2
fi
mkdir -p "$UNIT_DIR"

rewrite_home() {  # units ship with %h/ai-code-auditor; point them at this clone wherever it lives
  local dest="$ROOT" tail="$ROOT"
  [[ "$ROOT" == "$HOME"/* ]] && { dest="%h/${ROOT#"$HOME"/}"; tail="${ROOT#"$HOME"/}"; }
  # '%' introduces a systemd specifier, so it would mangle the path in the unit; the %h prefix is ours
  [[ "$tail" == *[[:space:]\|\&\\%]* ]] && { echo "can't write unit paths for a clone at: $ROOT" >&2; exit 2; }
  for f in "$@"; do sed -i "s|%h/ai-code-auditor|$dest|g" "$UNIT_DIR/$f"; done
}

if [[ -n "$PROFILE" ]]; then
  if [[ ! "$PROFILE" =~ ^[a-z0-9][a-z0-9_-]{0,39}$ ]]; then
    echo "bad profile name: $PROFILE" >&2
    exit 2
  fi
  AI_AUDIT="$ROOT/.venv/bin/ai-audit"
  (cd "$ROOT" && "$AI_AUDIT" --profile "$PROFILE" profile show) >/dev/null  # validates, or says why not
  (cd "$ROOT" && "$AI_AUDIT" profile schedule --at "$AT")
  cp -f "$ROOT/contrib/systemd/user/ai-audit-profile@.service" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-profile@.timer" "$UNIT_DIR/"
  rewrite_home "ai-audit-profile@.service"
  DROPIN="$UNIT_DIR/ai-audit-profile@$PROFILE.timer.d"
  mkdir -p "$DROPIN"
  printf '[Timer]\nOnCalendar=\nOnCalendar=*-*-* %s:00\n' "$AT" > "$DROPIN/schedule.conf"
  systemctl --user daemon-reload
  if [[ "$ENABLE" == 1 ]]; then
    systemctl --user enable --now "ai-audit-profile@$PROFILE.timer"
    loginctl enable-linger "${USER:-$(id -un)}" >/dev/null 2>&1 || true
    systemctl --user list-timers --all | grep "ai-audit-profile@$PROFILE" || true
  else
    echo "Installed ai-audit-profile@$PROFILE.timer at $AT, not enabled:"
    echo "  systemctl --user enable --now ai-audit-profile@$PROFILE.timer"
  fi
  exit 0
fi

if [[ "$DAY_LOOP" == 1 ]]; then
  cp -f "$ROOT/contrib/systemd/user/ai-audit-pack-loop-day.service" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-pack-loop-day.timer" "$UNIT_DIR/"
  rewrite_home ai-audit-pack-loop-day.service
  systemctl --user daemon-reload
  if [[ "$ENABLE" == 1 ]]; then
    systemctl --user enable --now ai-audit-pack-loop-day.timer
    loginctl enable-linger "${USER:-$(id -un)}" >/dev/null 2>&1 || true
    systemctl --user list-timers --all | grep ai-audit-pack-loop-day || true
  else
    echo "Installed ai-audit-pack-loop-day.timer, not enabled:"
    echo "  systemctl --user enable --now ai-audit-pack-loop-day.timer"
  fi
  exit 0
fi

if [[ "$CREW" == 1 ]]; then
  cp -f "$ROOT/contrib/systemd/user/ai-audit-conflict-resolution-bot.service" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-conflict-resolution-bot.timer" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-red-ci-bot.service" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-red-ci-bot.timer" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-review-bot.service" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-merge-bot.service" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-review-bot.timer" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-merge-bot.timer" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-issues-audit-bot.service" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-issues-audit-bot.timer" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-landing-queue.service" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-landing-queue.timer" "$UNIT_DIR/"
  rewrite_home ai-audit-conflict-resolution-bot.service
  rewrite_home ai-audit-red-ci-bot.service
  rewrite_home ai-audit-review-bot.service
  rewrite_home ai-audit-merge-bot.service
  rewrite_home ai-audit-issues-audit-bot.service
  rewrite_home ai-audit-landing-queue.service
  systemctl --user daemon-reload
  if [[ "$ENABLE" == 1 ]]; then
    # the one timer these three replace: its unit runs all three bots in turn. A pass it has running goes on to its end.
    if [[ -e "$UNIT_DIR/ai-audit-pr-scanner.timer" ]]; then
      systemctl --user disable --now ai-audit-pr-scanner.timer
      rm -f "$UNIT_DIR/ai-audit-pr-scanner.timer"
    fi
    systemctl --user enable --now ai-audit-conflict-resolution-bot.timer
    systemctl --user enable --now ai-audit-red-ci-bot.timer
    systemctl --user enable --now ai-audit-review-bot.timer
    systemctl --user enable --now ai-audit-merge-bot.timer
    systemctl --user enable --now ai-audit-issues-audit-bot.timer
    systemctl --user enable --now ai-audit-landing-queue.timer
    loginctl enable-linger "${USER:-$(id -un)}" >/dev/null 2>&1 || true
    systemctl --user list-timers --all | grep -E 'ai-audit-((conflict-resolution|red-ci|review|merge|issues-audit)-bot|landing-queue)' || true
  else
    echo "Installed the cleanup crew's timers, not enabled:"
    echo "  systemctl --user enable --now ai-audit-conflict-resolution-bot.timer ai-audit-red-ci-bot.timer ai-audit-review-bot.timer ai-audit-merge-bot.timer ai-audit-issues-audit-bot.timer ai-audit-landing-queue.timer"
  fi
  exit 0
fi

if [[ "$GOV_CREW" == 1 ]]; then
  cp -f "$ROOT/contrib/systemd/user/ai-audit-eval-bot.service" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-eval-bot.timer" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-chancellor.service" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-chancellor.timer" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-dependency-sweeper.service" "$UNIT_DIR/"
  cp -f "$ROOT/contrib/systemd/user/ai-audit-dependency-sweeper.timer" "$UNIT_DIR/"
  rewrite_home ai-audit-eval-bot.service
  rewrite_home ai-audit-chancellor.service
  rewrite_home ai-audit-dependency-sweeper.service
  systemctl --user daemon-reload
  if [[ "$ENABLE" == 1 ]]; then
    systemctl --user enable --now ai-audit-eval-bot.timer
    systemctl --user enable --now ai-audit-chancellor.timer
    systemctl --user enable --now ai-audit-dependency-sweeper.timer
    loginctl enable-linger "${USER:-$(id -un)}" >/dev/null 2>&1 || true
    systemctl --user list-timers --all | grep -E 'ai-audit-(eval-bot|chancellor|dependency-sweeper)' || true
  else
    echo "Installed the governance crew's timers, not enabled:"
    echo "  systemctl --user enable --now ai-audit-eval-bot.timer ai-audit-chancellor.timer ai-audit-dependency-sweeper.timer"
  fi
  exit 0
fi

cp -f "$ROOT/contrib/systemd/user/ai-audit-rest.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-rest.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-docker-ecosystem.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-docker-ecosystem.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-merge-poll.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-merge-poll.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-batch-review.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-batch-review.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-pack-loop.service" "$UNIT_DIR/"  # no timer: batch-review starts it
cp -f "$ROOT/contrib/systemd/user/ai-audit-wiki-refresh.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-wiki-refresh.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-replay.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-replay.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-hunt-weekly.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-hunt-weekly.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-stranded.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-stranded.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-tag-nightly.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-tag-nightly.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-watchdog.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-watchdog.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-provider-usage.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-provider-usage.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-pr-state.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-pr-state.timer" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-session-usage.service" "$UNIT_DIR/"
cp -f "$ROOT/contrib/systemd/user/ai-audit-session-usage.timer" "$UNIT_DIR/"

# Units ship with %h/ai-code-auditor in WorkingDirectory, EnvironmentFile and
# ExecStart. Rewrite every occurrence if this clone lives elsewhere under $HOME.
rewrite_home ai-audit-rest.service ai-audit-docker-ecosystem.service ai-audit-merge-poll.service \
  ai-audit-batch-review.service ai-audit-pack-loop.service ai-audit-wiki-refresh.service ai-audit-replay.service \
  ai-audit-hunt-weekly.service ai-audit-stranded.service ai-audit-tag-nightly.service ai-audit-watchdog.service \
  ai-audit-provider-usage.service ai-audit-pr-state.service ai-audit-session-usage.service

systemctl --user daemon-reload
systemctl --user enable --now \
  ai-audit-rest.timer \
  ai-audit-docker-ecosystem.timer \
  ai-audit-merge-poll.timer \
  ai-audit-batch-review.timer \
  ai-audit-wiki-refresh.timer \
  ai-audit-replay.timer \
  ai-audit-hunt-weekly.timer \
  ai-audit-stranded.timer \
  ai-audit-tag-nightly.timer \
  ai-audit-watchdog.timer \
  ai-audit-provider-usage.timer \
  ai-audit-pr-state.timer \
  ai-audit-session-usage.timer
loginctl enable-linger "${USER:-$(id -un)}" >/dev/null 2>&1 || true

echo "Installed overnight + hourly merge-poll timers:"
systemctl --user list-timers --all | grep ai-audit || true
systemctl --user is-enabled \
  ai-audit-rest.timer \
  ai-audit-docker-ecosystem.timer \
  ai-audit-merge-poll.timer \
  ai-audit-batch-review.timer \
  ai-audit-wiki-refresh.timer \
  ai-audit-replay.timer \
  ai-audit-hunt-weekly.timer \
  ai-audit-stranded.timer \
  ai-audit-tag-nightly.timer \
  ai-audit-watchdog.timer \
  ai-audit-provider-usage.timer \
  ai-audit-pr-state.timer \
  ai-audit-session-usage.timer
