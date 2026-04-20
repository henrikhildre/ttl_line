#!/usr/bin/env python3
"""ttl-detail.py — Rich prompt-cache analysis for the current Claude Code session.

Inspired by /context. Parses the session JSONL and reports:
  - current cache state (tier, drift, cached tokens, time left)
  - session overview (turns, hit ratio, expiries observed)
  - what-if counterfactuals (1h tier vs 5m tier throughout)
  - cache busts with likely cause classification
  - per-turn table for recent history

Intended to be invoked from the `/ttl` slash command or run directly.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


# ---- ANSI ------------------------------------------------------------------

class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[0;31m"
    GREEN = "\033[0;32m"
    YELLOW = "\033[0;33m"
    CYAN = "\033[0;36m"
    MAGENTA = "\033[0;35m"
    GREY = "\033[0;90m"
    BOLD_RED = "\033[1;31m"
    BOLD_YELLOW = "\033[1;33m"


# ---- Pricing (USD per million tokens, approximate) -------------------------

PRICING = {
    "claude-opus-4-6":   dict(base=15.0, output=75.0, read=1.50, write_5m=18.75, write_1h=30.0),
    "claude-sonnet-4-6": dict(base=3.0,  output=15.0, read=0.30, write_5m=3.75,  write_1h=6.0),
    "claude-haiku-4-5":  dict(base=0.80, output=4.0,  read=0.08, write_5m=1.0,   write_1h=1.60),
}
DEFAULT_PRICING = PRICING["claude-opus-4-6"]


# ---- Formatters ------------------------------------------------------------

def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}m"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def fmt_duration(seconds: float) -> str:
    s = int(seconds)
    if s < 0:
        return f"-{fmt_duration(-s)}"
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}m{sec:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def fmt_usd(x: float) -> str:
    return f"${x:.3f}"


# ---- Transcript loading ----------------------------------------------------

def find_transcript() -> Path | None:
    # Prefer explicit env if a caller sets it.
    tp = os.environ.get("CLAUDE_TRANSCRIPT_PATH")
    if tp and Path(tp).exists():
        return Path(tp)

    # Map cwd to Claude Code's project dir encoding (/ → -).
    cwd = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    encoded = cwd.replace("/", "-")
    d = Path.home() / ".claude" / "projects" / encoded
    if d.exists():
        jsonls = sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if jsonls:
            return jsonls[0]

    # Last resort: most recently touched JSONL across all projects.
    root = Path.home() / ".claude" / "projects"
    if root.exists():
        all_jsonl = sorted(root.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if all_jsonl:
            return all_jsonl[0]
    return None


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load_cache_turns(path: Path) -> list[dict]:
    """Return main-chain assistant turns that had cache activity."""
    turns: list[dict] = []
    with open(path, "r") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("isSidechain"):
                continue
            if e.get("type") != "assistant":
                continue
            msg = e.get("message") or {}
            usage = msg.get("usage") or {}
            read = usage.get("cache_read_input_tokens") or 0
            create = usage.get("cache_creation_input_tokens") or 0
            if read == 0 and create == 0:
                continue
            cc = usage.get("cache_creation") or {}
            e5m = cc.get("ephemeral_5m_input_tokens") or 0
            e1h = cc.get("ephemeral_1h_input_tokens") or 0
            if create > 0:
                tier = "1h" if (e1h >= e5m and e1h > 0) else ("5m" if e5m > 0 else "?")
            else:
                tier = "."  # inherit from previous
            turns.append({
                "ts": parse_ts(e["timestamp"]),
                "tier": tier,
                "read": read,
                "create": create,
                "e5m": e5m,
                "e1h": e1h,
                "input": usage.get("input_tokens") or 0,
                "output": usage.get("output_tokens") or 0,
                "model": msg.get("model") or "",
            })
    # Carry-forward tier for read-only turns.
    last_tier = "?"
    for t in turns:
        if t["tier"] == ".":
            t["tier"] = last_tier
        else:
            last_tier = t["tier"]
    return turns


# ---- Analysis --------------------------------------------------------------

def classify_bust(turn: dict, prev: dict) -> tuple[bool, str]:
    """Return (is_bust, cause_str)."""
    prev_cached = prev["read"] + prev["create"]
    # A bust is a big rewrite when a big cache was available.
    is_bust = (
        turn["create"] >= 10_000
        and turn["read"] < max(500, turn["create"] * 0.3)
        and prev_cached > 10_000
    )
    if not is_bust:
        return False, ""
    gap = (turn["ts"] - prev["ts"]).total_seconds()
    ttl_prev = 3600 if prev["tier"] == "1h" else 300
    if gap > ttl_prev:
        return True, f"cache expired ({fmt_duration(gap)} idle, TTL was {fmt_duration(ttl_prev)})"
    return True, "prefix invalidated (system prompt / tool order / attachment drift)"


def counterfactual(turns: list[dict], pricing: dict) -> dict:
    """Estimate cost under actual tier mix, always-5m, always-1h, and no-cache
    scenarios.

    Coarse model:
      - actual: price observed tokens at their observed tiers.
      - always-1h: repriced writes at 1h; bust-from-expiry turns where a 1h
        cache would have survived (gap ≤ 1h) have their write credit
        removed and replaced with a read cost on the prior prefix.
      - always-5m: repriced writes at 5m.
      - no-cache: full prefix would be resent every turn as plain input.
        Total billable input = sum over turns of (read + create + input)
        priced at base rate. No read discount, no write premium.
    """
    actual = 0.0
    always_1h = 0.0
    always_5m = 0.0
    no_cache = 0.0
    expiries_observed = 0
    expiries_if_1h = 0
    expiries_if_5m = 0
    rewrites_avoided_by_1h = 0

    base = pricing["base"]
    read_rate = pricing["read"]
    w5 = pricing["write_5m"]
    w1 = pricing["write_1h"]
    out_rate = pricing["output"]

    def usd(tokens, rate):
        return tokens * rate / 1_000_000

    for i, t in enumerate(turns):
        # Output tokens and non-cached input apply identically in all scenarios.
        non_cache_cost = usd(t["input"], base) + usd(t["output"], out_rate)
        actual += non_cache_cost
        always_1h += non_cache_cost
        always_5m += non_cache_cost
        no_cache += non_cache_cost

        # Actual: reads at read rate, writes at observed tier.
        actual += usd(t["read"], read_rate)
        actual += usd(t["e5m"], w5) + usd(t["e1h"], w1)

        # Always-{1h,5m}: reads stay the same; writes repriced.
        always_1h += usd(t["read"], read_rate) + usd(t["create"], w1)
        always_5m += usd(t["read"], read_rate) + usd(t["create"], w5)

        # No-cache: the tokens we *would* have been sending every turn as
        # plain input, priced at base input rate.
        no_cache += usd(t["read"] + t["create"], base)

        # Expiry accounting (needs prev turn)
        if i == 0:
            continue
        prev = turns[i - 1]
        gap = (t["ts"] - prev["ts"]).total_seconds()
        ttl_prev = 3600 if prev["tier"] == "1h" else 300
        if gap > ttl_prev:
            expiries_observed += 1
        if gap > 300:
            expiries_if_5m += 1
        if gap > 3600:
            expiries_if_1h += 1

        # If actual was a bust-from-expiry and a 1h cache would have
        # survived, credit the always-1h path by removing the write cost
        # and adding a read on the prior prefix.
        is_bust, _ = classify_bust(t, prev)
        if is_bust and gap > ttl_prev and gap <= 3600 and prev["tier"] != "1h":
            rewrites_avoided_by_1h += 1
            prev_cached = prev["read"] + prev["create"]
            always_1h -= usd(t["create"], w1)
            always_1h += usd(prev_cached, read_rate)

    return {
        "actual": actual,
        "always_1h": always_1h,
        "always_5m": always_5m,
        "no_cache": no_cache,
        "expiries_observed": expiries_observed,
        "expiries_if_1h": expiries_if_1h,
        "expiries_if_5m": expiries_if_5m,
        "rewrites_avoided_by_1h": rewrites_avoided_by_1h,
    }


# ---- Render ----------------------------------------------------------------

def hr(char: str = "─", width: int = 64) -> str:
    return f"{C.DIM}{char * width}{C.RESET}"


def section(title: str) -> None:
    print(f"\n{C.BOLD}{C.CYAN}▶ {title}{C.RESET}")


# Heatmap background colors for the timeline, ranked worst→best.
# Each cell is a space with a background color so it renders as a solid block.
BG_BRIGHT_GREEN = "\033[102m"  # hit ≥ 90%
BG_GREEN = "\033[42m"          # hit 70–90%
BG_YELLOW = "\033[43m"         # hit 40–70%
BG_MAGENTA = "\033[45m"        # hit 20–40%
BG_RED = "\033[41m"            # hit < 20% (mostly new writes)


def hit_bg(hit_pct: float) -> str:
    if hit_pct >= 90:
        return BG_BRIGHT_GREEN
    if hit_pct >= 70:
        return BG_GREEN
    if hit_pct >= 40:
        return BG_YELLOW
    if hit_pct >= 20:
        return BG_MAGENTA
    return BG_RED


def render_timeline(turns: list[dict], line_width: int = 60, chat: bool = False) -> None:
    """Heatmap-style per-turn timeline.

    Each turn = one cell, colored by cache hit %. Busts are NOT marked
    specially — they naturally show as red (low-hit) cells, and the
    dedicated busts section below lists them with causes. Expiries show
    as a thin vertical separator between the two adjacent turns.

    chat=True uses emoji blocks (🟩🟨🟧🟥) which render in any chat UI,
    bypassing the need for ANSI rendering support.
    """
    cells: list[str] = []
    seen_bands: set[str] = set()
    saw_expiry = False

    def emoji_for(hit_pct: float) -> str:
        if hit_pct >= 70:
            return "🟩"
        if hit_pct >= 40:
            return "🟨"
        if hit_pct >= 20:
            return "🟧"
        return "🟥"

    for i, t in enumerate(turns):
        if i > 0:
            gap = (t["ts"] - turns[i - 1]["ts"]).total_seconds()
            ttl_prev = 3600 if turns[i - 1]["tier"] == "1h" else 300
            if gap > ttl_prev:
                if chat:
                    cells.append("⬛")
                else:
                    cells.append(f"{C.BOLD_RED}|{C.RESET}")
                saw_expiry = True

        cached = t["read"] + t["create"]
        hit_pct = (t["read"] / max(1, cached)) * 100

        if chat:
            cells.append(emoji_for(hit_pct))
        else:
            bg = hit_bg(hit_pct)
            seen_bands.add(bg)
            cells.append(f"{bg} {C.RESET}")

    # Print rows. Emojis are double-width so fewer fit per row.
    row_width = 30 if chat else line_width
    total = len(cells)
    for row_start in range(0, total, row_width):
        row = "".join(cells[row_start:row_start + row_width])
        if chat:
            print(f"  {row}")
        else:
            print(f"  {C.DIM}│{C.RESET}{row}{C.DIM}│{C.RESET}")

    # Legend
    if chat:
        legend_parts = ["🟩 ≥70%", "🟨 40–70%", "🟧 20–40%", "🟥 <20%"]
        if saw_expiry:
            legend_parts.append("⬛ expiry")
        print(f"  hit %:  {'   '.join(legend_parts)}")
    else:
        legend: list[str] = []
        bands_in_order = [
            (BG_BRIGHT_GREEN, "≥90%"),
            (BG_GREEN, "70–90%"),
            (BG_YELLOW, "40–70%"),
            (BG_MAGENTA, "20–40%"),
            (BG_RED, "<20%"),
        ]
        for bg, label in bands_in_order:
            if bg in seen_bands:
                legend.append(f"{bg} {C.RESET}{C.DIM} {label}{C.RESET}")
        if saw_expiry:
            legend.append(f"{C.BOLD_RED}|{C.RESET}{C.DIM} expiry{C.RESET}")
        print(f"  {C.DIM}hit %:{C.RESET} " + "  ".join(legend))


def main() -> int:
    parser = argparse.ArgumentParser(description="Prompt-cache TTL report for the current Claude Code session.")
    parser.add_argument(
        "--chat",
        action="store_true",
        help="Use emoji blocks (🟩🟨🟧🟥) for the timeline — renders in chat UIs without ANSI support.",
    )
    args = parser.parse_args()

    path = find_transcript()
    if not path:
        print(f"{C.RED}No Claude Code transcript found for {os.getcwd()}{C.RESET}")
        return 1

    turns = load_cache_turns(path)
    if not turns:
        print(f"{C.YELLOW}No cache activity yet in this session.{C.RESET}")
        print(f"Transcript: {C.DIM}{path}{C.RESET}")
        return 0

    now = datetime.now(timezone.utc)
    first = turns[0]
    last = turns[-1]
    model_id = last["model"] or "claude-opus-4-6"
    pricing = PRICING.get(model_id, DEFAULT_PRICING)

    # Drift and current-state math
    elapsed_since_touch = (now - last["ts"]).total_seconds()
    ttl_seconds = 3600 if last["tier"] == "1h" else 300
    remaining = ttl_seconds - elapsed_since_touch
    has_1h = any(t["e1h"] > 0 for t in turns)
    drifted = last["tier"] == "5m" and has_1h

    # Aggregates
    total_read = sum(t["read"] for t in turns)
    total_create = sum(t["create"] for t in turns)
    total_5m = sum(t["e5m"] for t in turns)
    total_1h = sum(t["e1h"] for t in turns)
    total_out = sum(t["output"] for t in turns)
    n_5m_turns = sum(1 for t in turns if t["e5m"] > 0)
    n_1h_turns = sum(1 for t in turns if t["e1h"] > 0)
    hit_ratio = total_read / max(1, total_read + total_create) * 100
    session_elapsed = (now - first["ts"]).total_seconds()

    cf = counterfactual(turns, pricing)

    # Bust list
    busts = []
    for i in range(1, len(turns)):
        is_bust, cause = classify_bust(turns[i], turns[i - 1])
        if is_bust:
            busts.append((i, turns[i], turns[i - 1], cause))

    # --- Header ---
    print(hr("━"))
    print(f"{C.BOLD}TTL-LINE · Prompt Cache Status{C.RESET}")
    print(hr("━"))
    # Shorten transcript path for display: replace home prefix and the long
    # project-dir encoding so it fits on one line.
    short_path = str(path).replace(str(Path.home()), "~")
    print(f"Session:     {C.DIM}{path.stem}{C.RESET}")
    print(f"Model:       {model_id}")
    print(f"Started:     {first['ts'].strftime('%H:%M:%S')} UTC  ({fmt_duration(session_elapsed)} ago)")
    print(f"Transcript:  {C.DIM}{short_path}{C.RESET}")

    # --- Current cache ---
    section("Current cache")
    tier_display = last["tier"]
    if drifted:
        tier_display = f"{last['tier']}  {C.YELLOW}↓ drifted from 1h{C.RESET}"
    print(f"  Tier:      {tier_display}")
    print(f"  Cached:    {fmt_tokens(last['read'] + last['create'])} tokens")
    print(f"  Touched:   {fmt_duration(elapsed_since_touch)} ago  ({last['ts'].strftime('%H:%M:%S')} UTC)")
    if remaining > 0:
        if remaining > ttl_seconds * 0.5:
            color = C.GREEN
        elif remaining > ttl_seconds * 0.2:
            color = C.YELLOW
        else:
            color = C.BOLD_RED
        print(f"  Expires:   {color}in {fmt_duration(remaining)}{C.RESET}")
    else:
        print(f"  Expires:   {C.BOLD_RED}EXPIRED {fmt_duration(-remaining)} ago{C.RESET}")

    # Last-turn health glyph — useful here where we have per-turn context.
    last_cached = last["read"] + last["create"]
    last_hit = last["read"] / max(1, last_cached) * 100
    if last_hit >= 80 and last_cached >= 5000:
        health = f"{C.GREEN}✓ good hit ({last_hit:.0f}%){C.RESET}"
    elif last["create"] >= 10_000 and last_hit <= 20:
        health = f"{C.BOLD_RED}✗ rewrote {fmt_tokens(last['create'])} ({last_hit:.0f}% hit){C.RESET}"
    else:
        health = f"{last_hit:.0f}% hit · {fmt_tokens(last['create'])} new"
    print(f"  Last turn: {health}")

    # --- Timeline (near top — the big-picture view) ---
    section(f"Turn timeline  ·  {len(turns)} turns, oldest → newest")
    render_timeline(turns, chat=args.chat)

    # --- Session overview ---
    section(f"Session overview  ·  {len(turns)} turns over {fmt_duration(session_elapsed)}")
    print(f"  Cache reads:       {fmt_tokens(total_read):>10}  ({hit_ratio:.0f}% hit ratio)")
    print(f"  Cache writes:      {fmt_tokens(total_create):>10}")
    print(f"    on 5m tier:      {fmt_tokens(total_5m):>10}   ({n_5m_turns} turns)")
    print(f"    on 1h tier:      {fmt_tokens(total_1h):>10}   ({n_1h_turns} turns)")
    print(f"  Output tokens:     {fmt_tokens(total_out):>10}")
    exp_color = C.RED if cf["expiries_observed"] else C.GREEN
    print(f"  Expiries observed: {exp_color}{cf['expiries_observed']}{C.RESET}  "
          f"{C.DIM}(gaps where the active cache would have timed out){C.RESET}")

    # --- What-if ---
    section("What-if")
    session_is_100_5m = (n_1h_turns == 0 and n_5m_turns > 0)
    session_is_100_1h = (n_5m_turns == 0 and n_1h_turns > 0)

    print(f"  {'Actual tier mix':<24}  {fmt_usd(cf['actual']):>8}   expiries: {cf['expiries_observed']}")
    print(f"  {'If no caching at all':<24}  {fmt_usd(cf['no_cache']):>8}   "
          f"{C.DIM}(full prefix resent each turn){C.RESET}")
    if not session_is_100_1h:
        print(f"  {'If on 1h tier always':<24}  {fmt_usd(cf['always_1h']):>8}   "
              f"expiries: {cf['expiries_if_1h']}   "
              f"{C.DIM}(rewrites avoided: {cf['rewrites_avoided_by_1h']}){C.RESET}")
    if not session_is_100_5m:
        print(f"  {'If on 5m tier always':<24}  {fmt_usd(cf['always_5m']):>8}   "
              f"expiries: {cf['expiries_if_5m']}")

    saved_by_cache = cf["no_cache"] - cf["actual"]
    print()
    print(f"  {C.GREEN}Cache saved you ~{fmt_usd(saved_by_cache)} this session vs no caching.{C.RESET}")

    # Decision framing for 1h tier:
    delta_1h = cf["always_1h"] - cf["actual"]
    if not session_is_100_1h:
        if delta_1h > 0.01:
            print(f"  {C.DIM}1h tier would cost +{fmt_usd(delta_1h)} on this session's pattern "
                  f"({cf['rewrites_avoided_by_1h']} rewrites avoided weren't enough to offset pricier writes).{C.RESET}")
        elif delta_1h < -0.01:
            print(f"  {C.BOLD_YELLOW}1h tier would save {fmt_usd(-delta_1h)} on this session's pattern.{C.RESET}")

    if drifted and cf["rewrites_avoided_by_1h"] > 0 and delta_1h < -0.01:
        print(f"  {C.BOLD_YELLOW}⚠ Drifted from 1h to 5m mid-session. See anthropics/claude-code#46829.{C.RESET}")
    elif cf["expiries_observed"] == 0:
        print(f"  {C.GREEN}✓ No expiries — cache is being well-reused.{C.RESET}")

    # --- Busts (deduped into events) ---
    if busts:
        # Group consecutive busts within 10s into single events.
        events: list[dict] = []
        for (i, t, prev, cause) in busts:
            if events and (t["ts"] - events[-1]["last_ts"]).total_seconds() <= 10:
                e = events[-1]
                e["count"] += 1
                e["last_ts"] = t["ts"]
                e["last_i"] = i
                e["total_create"] += t["create"]
            else:
                events.append({
                    "first_i": i, "last_i": i,
                    "first_ts": t["ts"], "last_ts": t["ts"],
                    "count": 1, "total_create": t["create"],
                    "cause": cause,
                })

        section(f"Cache busts  ·  {len(events)} event(s) affecting {len(busts)} API call(s)")
        last_bust_ago = (now - busts[-1][1]["ts"]).total_seconds()
        last_bust_color = C.GREEN if last_bust_ago > 600 else C.YELLOW if last_bust_ago > 60 else C.RED
        print(f"  {C.DIM}Last bust:{C.RESET} {last_bust_color}{fmt_duration(last_bust_ago)} ago{C.RESET}")
        print()
        for e in events[-6:]:
            bust_color = C.RED if "expired" in e["cause"] else C.MAGENTA
            if e["count"] > 1:
                label = f"#{e['first_i'] + 1}–{e['last_i'] + 1}"
                calls = f" ({e['count']} API calls, {fmt_tokens(e['total_create'])} rewritten)"
            else:
                label = f"#{e['first_i'] + 1}"
                calls = f" ({fmt_tokens(e['total_create'])} rewritten)"
            print(f"  {bust_color}{label}{C.RESET}  {e['first_ts'].strftime('%H:%M:%S')}  "
                  f"{C.DIM}{e['cause']}{C.RESET}{C.DIM}{calls}{C.RESET}")

    print()
    print(hr("━"))
    print(f"{C.DIM}Status line updates every 5s; /ttl for this detailed view.{C.RESET}")
    print(f"{C.DIM}Costs are list-price equivalents at {model_id} rates — subscriptions don't bill per-token.{C.RESET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
