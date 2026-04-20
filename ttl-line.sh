#!/bin/bash
# ttl-line.sh — Claude Code status line with prompt-cache TTL countdown.
#
# Reads the JSON Claude Code pipes on stdin, hands it to the user's existing
# status line for the normal segment, then parses the session transcript
# JSONL to append a cache-TTL segment.
#
# Segment format: cache(<tier><drift>): <tokens> · <time> left
#   tier      5m / 1h / ?
#   drift     ↓ if any earlier write was 1h but the most recent is 5m
#             (the v2.1.90 "stuck on 5m" bug pattern)
#   tokens    how many tokens are currently in this cache prefix
#             (what you lose if it expires)
#   time      time remaining until expiry
#             (reads refresh the TTL, so measured from most recent cache touch)
#
# Run `/ttl` in Claude Code for a full detail view (busts, timeline, what-if).
#
# Side effects: fires a one-shot sound ping when crossing a warning threshold
# (30s left on 5m / 3m left on 1h) and again on expiry. State persisted per
# cache epoch in /tmp/ttl-line/<session_id>.state so we don't spam.

set -u

INNER_STATUSLINE="${INNER_STATUSLINE:-$HOME/.claude/statusline-command.sh}"
STATE_DIR="${TTL_LINE_STATE_DIR:-/tmp/ttl-line}"

# Notifications are OPT-IN. Set TTL_LINE_NOTIFY_CMD to an executable script
# that will be invoked as: $TTL_LINE_NOTIFY_CMD <event>
# where <event> is "warn" (≤30s on 5m / ≤3min on 1h) or "expired" (TTL hit 0).
# Examples:
#   export TTL_LINE_NOTIFY_CMD=~/my-ttl-notify.sh
# where my-ttl-notify.sh handles events as you like — e.g. play a sound via
# afplay, trigger peon-ping (~/.claude/hooks/peon-ping/peon.sh), post a
# desktop notification via osascript, etc.
NOTIFY_CMD="${TTL_LINE_NOTIFY_CMD:-}"

input=$(cat)

# ---- 1. Delegate to existing status line for the base segment --------------
existing=""
if [ -f "$INNER_STATUSLINE" ]; then
    existing=$(printf '%s' "$input" | bash "$INNER_STATUSLINE" 2>/dev/null)
fi

# ---- 2. Extract session info from stdin ------------------------------------
transcript=$(printf '%s' "$input" | jq -r '.transcript_path // empty' 2>/dev/null)
session_id=$(printf '%s' "$input" | jq -r '.session_id // empty' 2>/dev/null)

format_tokens() {
    local n=$1
    if   [ "$n" -ge 1000000 ]; then printf '%dm' $((n / 1000000))
    elif [ "$n" -ge 1000 ];    then printf '%dk' $((n / 1000))
    else                            printf '%d'  "$n"
    fi
}

render_and_notify() {
    if [ -z "$transcript" ] || [ ! -f "$transcript" ]; then
        printf '\033[0;90mcache: no transcript\033[0m'
        return
    fi

    # Pull everything we need in one jq pass over the last 500 lines.
    # Returns pipe-delimited: ts|tier|cached|hit_pct|drift|last_create
    #   ts          timestamp of most recent cache touch (read or create)
    #   tier        5m / 1h / ? (from most recent cache creation's dominant bucket)
    #   cached      cache_read + cache_creation at last touch (prefix size)
    #   hit_pct     read / (read+create) * 100 at last touch
    #   drift       "drift" if any earlier 1h write exists but last write is 5m
    #   last_create cache_creation_input_tokens at last touch (for bust detection)
    local data
    data=$(tail -n 500 "$transcript" 2>/dev/null | jq -rs '
        [ .[]
          | select(.type=="assistant")
          | select(.message.usage != null)
        ] as $msgs
        | ( $msgs
            | map(select(
                ((.message.usage.cache_creation_input_tokens // 0) > 0)
                or ((.message.usage.cache_read_input_tokens // 0) > 0)
              ))
            | last ) as $touch
        | ( $msgs
            | map(select((.message.usage.cache_creation_input_tokens // 0) > 0))
            | last ) as $create
        | ( $msgs
            | map(select((.message.usage.cache_creation.ephemeral_1h_input_tokens // 0) > 0))
            | length ) as $h1_count
        | if $touch == null then "none"
          else
            ( ($create.message.usage.cache_creation.ephemeral_1h_input_tokens // 0) ) as $e1h
            | ( ($create.message.usage.cache_creation.ephemeral_5m_input_tokens // 0) ) as $e5m
            | ( if $create == null then "?"
                elif $e1h >= $e5m and $e1h > 0 then "1h"
                elif $e5m > 0 then "5m"
                else "?"
                end ) as $tier
            | ( ($touch.message.usage.cache_read_input_tokens // 0) ) as $tread
            | ( ($touch.message.usage.cache_creation_input_tokens // 0) ) as $tcreate
            | ( $tread + $tcreate ) as $cached
            | ( if ($tread + $tcreate) > 0
                then ($tread * 100 / ($tread + $tcreate))
                else 0 end ) as $hit_pct
            | ( if $tier == "5m" and $h1_count > 0 then "drift" else "ok" end ) as $drift
            | "\($touch.timestamp)|\($tier)|\($cached)|\($hit_pct|floor)|\($drift)|\($tcreate)"
          end
    ' 2>/dev/null)

    if [ -z "$data" ] || [ "$data" = "none" ] || [ "$data" = "null" ]; then
        printf '\033[0;90mcache: idle\033[0m'
        return
    fi

    # Parse pipe-delimited fields
    IFS='|' read -r ts tier cached hit_pct drift last_create <<<"$data"

    # Convert timestamp → epoch (UTC)
    local ts_clean ts_epoch now ttl_seconds elapsed remaining pct
    ts_clean=$(printf '%s' "$ts" | sed -E 's/\.[0-9]+Z$//; s/Z$//')
    # BSD date (macOS) then GNU date (Linux/WSL)
    ts_epoch=$(date -j -u -f "%Y-%m-%dT%H:%M:%S" "$ts_clean" +%s 2>/dev/null) \
        || ts_epoch=$(date -u -d "$ts_clean" +%s 2>/dev/null)
    if [ -z "$ts_epoch" ]; then
        printf '\033[0;90mcache: ?\033[0m'
        return
    fi

    case "$tier" in
        1h) ttl_seconds=3600; warn_threshold=180 ;;
        5m) ttl_seconds=300;  warn_threshold=30  ;;
        *)  ttl_seconds=300;  warn_threshold=30  ;;
    esac

    now=$(date +%s)
    elapsed=$((now - ts_epoch))
    remaining=$((ttl_seconds - elapsed))

    # ---- Notifications (opt-in, one-shot per cache epoch) -----------------
    # Only runs when TTL_LINE_NOTIFY_CMD is set. The user's script is invoked
    # as `<cmd> warn` or `<cmd> expired` and can do whatever it likes —
    # afplay, peon-ping, osascript, etc.
    if [ -n "$NOTIFY_CMD" ] && [ -x "$NOTIFY_CMD" ] && [ -n "$session_id" ]; then
        mkdir -p "$STATE_DIR" 2>/dev/null
        local state_file="$STATE_DIR/${session_id}.state"
        local prev_epoch="" fired_warn="" fired_expired=""
        if [ -f "$state_file" ]; then
            prev_epoch=$(grep '^touch_epoch=' "$state_file" 2>/dev/null | cut -d= -f2)
            fired_warn=$(grep '^fired_warn=' "$state_file" 2>/dev/null | cut -d= -f2)
            fired_expired=$(grep '^fired_expired=' "$state_file" 2>/dev/null | cut -d= -f2)
        fi
        if [ "$ts_epoch" != "$prev_epoch" ]; then
            fired_warn=""
            fired_expired=""
        fi
        if [ -z "$fired_warn" ] && [ "$remaining" -gt 0 ] && [ "$remaining" -le "$warn_threshold" ]; then
            "$NOTIFY_CMD" warn >/dev/null 2>&1 &
            fired_warn=1
        fi
        if [ -z "$fired_expired" ] && [ "$remaining" -le 0 ]; then
            "$NOTIFY_CMD" expired >/dev/null 2>&1 &
            fired_expired=1
        fi
        {
            printf 'touch_epoch=%s\n' "$ts_epoch"
            [ -n "$fired_warn" ]    && printf 'fired_warn=%s\n'    "$fired_warn"
            [ -n "$fired_expired" ] && printf 'fired_expired=%s\n' "$fired_expired"
        } > "$state_file" 2>/dev/null
    fi

    # ---- Compose segment --------------------------------------------------
    local tier_label=""
    case "$tier" in
        1h) tier_label="1h" ;;
        5m) tier_label="5m" ;;
        *)  tier_label="?"  ;;
    esac
    [ "$drift" = "drift" ] && tier_label="${tier_label}↓"

    local tokens_str
    tokens_str=$(format_tokens "$cached")

    if [ "$remaining" -le 0 ]; then
        printf '\033[1;31mcache(%s): %s · EXPIRED\033[0m' "$tier_label" "$tokens_str"
        return
    fi

    # Format remaining time
    local timestr
    if [ "$remaining" -ge 60 ]; then
        timestr=$(printf '%dm%02ds' $((remaining / 60)) $((remaining % 60)))
    else
        timestr=$(printf '%ds' "$remaining")
    fi

    pct=$((remaining * 100 / ttl_seconds))
    local color
    if   [ "$pct" -gt 50 ]; then color='\033[0;32m'
    elif [ "$pct" -gt 20 ]; then color='\033[0;33m'
    else                          color='\033[1;31m'
    fi

    local warn=""
    [ "$tier" = "5m" ] && [ "$remaining" -le 30 ] && warn="⚠ "

    printf '%bcache(%s): %s · %s%s left\033[0m' \
        "$color" "$tier_label" "$tokens_str" "$warn" "$timestr"
}

segment=$(render_and_notify)

if [ -n "$existing" ]; then
    printf '%s  %b' "$existing" "$segment"
else
    printf '%b' "$segment"
fi
