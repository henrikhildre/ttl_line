# ttl-line

A Claude Code status line that shows your prompt-cache TTL countdown, plus a `/ttl` slash command for detailed cache analysis.

**Status line** — always visible at the bottom of your terminal:
```
cache(1h): 245k · 4m32s left
```
Shows tier (5m/1h), cached tokens, and time remaining. Color-coded green/yellow/red as the TTL runs down. Chains with your existing status line if you have one.

**`/ttl` detail report** — on demand:
- Current cache state (tier, drift, tokens, expiry)
- Heatmap timeline of cache hits across the session
- Hit ratio, expiry count, cache bust detection with cause classification
- Cost counterfactuals (what you'd pay on 1h vs 5m vs no caching)

## Setup

Tell Claude Code:

> set up ttl-line from https://github.com/hilhen/ttl-line

Claude will download the scripts, configure your status line, create the `/ttl` slash command, and chain with your existing status line if you have one.

If you've already cloned the repo locally, you can also say:

> set up ttl-line from ~/repos/ttl-line

## Optional: expiry notifications

Set `TTL_LINE_NOTIFY_CMD` to a script that gets called with `warn` or `expired`:

```bash
# in your shell profile:
export TTL_LINE_NOTIFY_CMD=~/my-ttl-notify.sh
```

Your script receives one argument: `warn` (approaching expiry) or `expired` (TTL hit 0). Do whatever you want with it — play a sound, send a desktop notification, etc.

## Files

- `ttl-line.sh` — status line script (bash, reads session JSONL, outputs ANSI)
- `ttl-detail.py` — detailed report (python3, invoked via `/ttl` slash command)
