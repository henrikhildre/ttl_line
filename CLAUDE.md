# ttl-line setup instructions

These instructions are for Claude Code to follow when a user asks to "set up ttl-line" or similar.

## What this is

ttl-line adds a prompt-cache TTL countdown to the Claude Code status line, and a `/ttl` slash command for detailed cache analysis. Two files:

- `ttl-line.sh` — status line script
- `ttl-detail.py` — detailed `/ttl` report

## Setup steps

### 1. Get the scripts

Determine `TTL_LINE_DIR` — the directory where the scripts live.

**If the user points to a local path** (e.g. "set up ttl-line from ~/repos/ttl-line"):
- Resolve to an absolute path. Verify both `ttl-line.sh` and `ttl-detail.py` exist there.

**If the user points to a GitHub URL** (e.g. "set up ttl-line from https://github.com/hilhen/ttl-line"):
- Create `~/.claude/ttl-line/` as the install directory.
- Download the two scripts from GitHub raw URLs:
  ```bash
  mkdir -p ~/.claude/ttl-line
  curl -fsSL https://raw.githubusercontent.com/hilhen/ttl-line/main/ttl-line.sh -o ~/.claude/ttl-line/ttl-line.sh
  curl -fsSL https://raw.githubusercontent.com/hilhen/ttl-line/main/ttl-detail.py -o ~/.claude/ttl-line/ttl-detail.py
  chmod +x ~/.claude/ttl-line/ttl-line.sh ~/.claude/ttl-line/ttl-detail.py
  ```
- Use `~/.claude/ttl-line` as `TTL_LINE_DIR` (resolve to absolute path using `$HOME`).

**If the user just says "set up ttl-line"** without specifying a source:
- Check if a `CLAUDE.md` exists in the current directory that matches this file — if so, use the current directory.
- Otherwise, download from GitHub as above.

### 2. Configure the status line

Read the user's `~/.claude/settings.json`. Look at the current `statusLine` setting.

**If they already have a statusLine command:**
1. Save their existing command to `~/.claude/statusline-inner.sh`. If the existing statusLine command runs a script file, copy that file's path. If it's inline, write the command to the file. Make it executable.
2. Set `INNER_STATUSLINE` so ttl-line chains to it. The `ttl-line.sh` script checks `INNER_STATUSLINE` env var and delegates to it for the base segment.

**If they don't have a statusLine configured:**
Just set it directly.

Update `~/.claude/settings.json` to include:

```json
{
  "statusLine": {
    "type": "command",
    "command": "bash $TTL_LINE_DIR/ttl-line.sh",
    "refreshInterval": 5
  }
}
```

Replace `$TTL_LINE_DIR` with the actual absolute path.

If chaining an existing statusline, use:
```json
{
  "statusLine": {
    "type": "command",
    "command": "INNER_STATUSLINE=$HOME/.claude/statusline-inner.sh bash $TTL_LINE_DIR/ttl-line.sh",
    "refreshInterval": 5
  }
}
```

### 3. Create the /ttl slash command

Create the skill file at `~/.claude/skills/ttl/SKILL.md` with this content:

```markdown
---
name: ttl
description: Show detailed prompt-cache TTL report for the current Claude Code session — tier, time remaining, expiries observed, cache busts with likely cause, per-turn timeline, and cost counterfactuals (what it would have cost on 1h vs 5m or without caching). Use when the user types /ttl, asks about the prompt cache status, wants to know why their session is slow/expensive, or wants detail beyond the status line.
user_invocable: true
---

# ttl

Show the prompt-cache TTL detail report for this session.

## Run

Use the Bash tool to run:

\`\`\`bash
python3 $TTL_LINE_DIR/ttl-detail.py --chat
\`\`\`

The `--chat` flag renders the timeline with emoji heatmap blocks so it displays correctly in the chat UI without needing ANSI rendering.

**Then in your reply to the user, paste the bash tool's full stdout verbatim into your response — NOT inside a code block, NOT summarized.** The user wants to see the report inline in chat without having to expand the tool result with ctrl+O. Just emit the characters as the body of your message.

If the user asks follow-up questions (e.g. "why are there so many busts?", "how do I fix the drift?"), then you can interpret the report and answer using the data shown.
```

Replace `$TTL_LINE_DIR` with the actual absolute path in the python3 command.

### 4. Verify

After setup, confirm to the user:
- Status line configured (mention if chaining was set up)
- `/ttl` slash command created
- They'll see the cache segment appear in their status line on the next refresh (within 5 seconds)
- They need to restart their Claude Code session for the `/ttl` skill to be available

### 5. Dependencies

The scripts need:
- `bash`, `jq` (for ttl-line.sh)
- `python3` (for ttl-detail.py, no pip packages needed)

If `jq` isn't installed, let the user know: `brew install jq` on macOS, `apt install jq` on Linux/WSL, `scoop install jq` or `choco install jq` on Windows.

On Windows, the scripts require a bash environment (Git Bash or WSL). Claude Code on Windows typically runs through one of these already.
