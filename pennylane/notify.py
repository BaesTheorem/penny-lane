"""Outbound alerts: a macOS banner through mist-notify and a Discord DM.

Discord uses the MIST bot token (`DISCORD_BOT_TOKEN` in the bot's env file)
and the DM channel id (`DISCORD_NOTIFY_CHAT_ID` in the harness .env), the
same lane every other watcher here uses. Both paths are configurable in
config.json under `notify.discord`. Best effort: a failed send is logged,
never raised, because the scan must finish.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import urllib.request
from pathlib import Path

log = logging.getLogger("pennylane.notify")
HARNESS = Path.home() / "Documents" / "Exobrain harness"
DISCORD_API = "https://discord.com/api/v10"


def _env_value(path: Path, key: str) -> str | None:
    try:
        for line in path.read_text().splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        return None
    return None


def _policy_allows(message: str) -> bool:
    """Ask the harness notify policy (the Discord switches, mutes and quiet
    hours of the MIST Console dashboard). `discord-dm --gate` exits 3 when the
    policy dropped the message or holds it for later. It fails open: with no
    harness, or a gate that does not answer, the DM goes out."""
    gate = HARNESS / "bin" / "discord-dm"
    if not gate.exists():
        return True
    try:
        r = subprocess.run([str(gate), "--gate"], input=message, text=True,
                           capture_output=True, timeout=15, check=False)
    except Exception as e:  # noqa: BLE001
        log.warning("notify policy gate did not answer: %s", e)
        return True
    if r.returncode == 3:
        log.info("discord: %s", (r.stderr or "").strip() or "the notify policy took the message")
        return False
    return True


def discord(message: str, cfg: dict) -> bool:
    d = (cfg.get("notify") or {}).get("discord") or {}
    if not d.get("enabled", True):
        return False
    if not _policy_allows(message[:1900]):
        return False
    token = os.environ.get("DISCORD_BOT_TOKEN") or _env_value(Path(os.path.expanduser(
        d.get("token_file") or "~/.claude/channels/discord/.env")), "DISCORD_BOT_TOKEN")
    channel = os.environ.get("DISCORD_NOTIFY_CHAT_ID") or _env_value(Path(os.path.expanduser(
        d.get("env_file") or str(HARNESS / ".env"))), "DISCORD_NOTIFY_CHAT_ID")
    if not token or not channel:
        log.warning("discord skip: missing token or channel id")
        return False
    req = urllib.request.Request(
        f"{DISCORD_API}/channels/{channel}/messages", method="POST",
        data=json.dumps({"content": message[:1900]}).encode(),
        headers={"Authorization": f"Bot {token}", "Content-Type": "application/json",
                 "User-Agent": "DiscordBot (https://exobrain.local, 1.0)"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("discord send failed: %s", e)
        return False


def banner(title: str, message: str, url: str = "", context: str = "") -> None:
    cmd = [str(HARNESS / "mist-voice" / "bin" / "mist-notify"), message, title, "Glass"]
    if url:
        cmd.append(url)
    if context:
        cmd += ["--context", context]
    cmd += ["--group", "penny-lane"]
    try:
        subprocess.run(cmd, timeout=15, check=False, capture_output=True)
    except Exception as e:  # noqa: BLE001
        log.warning("banner failed: %s", e)


DEFAULT_MUTE = {
    # Category prefixes, matched case-insensitively against the item's category path.
    "categories": ["Beauty", "Personal Care/Shaving", "Personal Care/Skin", "Cosmetics", "Skin Care"],
    # Whole-word name patterns, for items whose category is blank or junk ("Shop by Brand").
    "keywords": [r"razors?", r"shav\w*", r"lotion", r"moisturi\w+", r"skin ?care", r"serum", r"cleanser",
                 r"sunscreen", r"spf", r"makeup", r"mascara", r"lipstick", r"lip (?:balm|gloss)", r"eye ?liner",
                 r"beauty", r"liquid foundation", r"concealer", r"nail polish", r"hair colou?r",
                 r"cosmetics?", r"facial", r"body wash", r"deodorant",
                 # Skincare and cosmetics brands: their names often carry no product-type word.
                 r"cetaphil", r"cerave", r"aveeno", r"nivea", r"olay", r"neutrogena", r"maybelline",
                 r"covergirl", r"revlon", r"l'or[eé]al", r"garnier", r"palmer's", r"schick", r"gillette"],
}


def muted(name: str, category: str, cfg: dict) -> bool:
    """True when an alert is for a product type Alex asked not to hear about.

    The alert still lands in the app; only the banner and the DM skip it.
    `notify.mute` in config.json replaces DEFAULT_MUTE when present.
    """
    m = (cfg.get("notify") or {}).get("mute") or DEFAULT_MUTE
    cat = (category or "").lower()
    if any(cat.startswith(c.lower()) for c in m.get("categories", [])):
        return True
    words = m.get("keywords", [])
    return bool(words) and re.search(r"\b(?:" + "|".join(words) + r")\b", name or "", re.I) is not None


def _class(a: dict) -> str:
    """penny (confirmed: the store record and a community list agree), likely
    (the store record alone shows the penny state) or soon. See detect.py."""
    return {"penny_confirmed": "penny", "penny_likely": "likely"}.get(a["kind"], "soon")


def _group(alerts: list[dict]) -> list[dict]:
    """One entry per item, with every store it alerted at, in rank order."""
    order = {"penny": 0, "likely": 1, "soon": 2}
    groups: dict[tuple, dict] = {}
    for a in alerts:
        key = (_class(a), a["retailer"], a["name"])
        g = groups.setdefault(key, {**a, "cls": key[0], "stores": []})
        g["stores"].append(a["store"])
    return sorted(groups.values(), key=lambda g: (order[g["cls"]], -(g["msrp"] or 0)))


def _where(g: dict) -> str:
    return g["stores"][0] if len(g["stores"]) == 1 else f"{len(g['stores'])} stores"


def digest(alerts: list[dict], cfg: dict, top: int = 10) -> None:
    """One banner and one Discord DM for a whole run, never one per item.

    A run can raise 40+ alerts at once (a new community list lands on many
    stores), so per-item sends flooded the banner history and the DM.
    Counts are per item, not per item-store pair. No class says "on the
    shelf": neither retailer gives a shelf count for a penny. Confirmed
    pennies sort first, then probable ones, then by MSRP.

    The banner covers every class. The Discord DM covers confirmed pennies
    only, and a run with none sends no DM. Probable and soon items stay in
    the app and the banner.
    """
    groups = _group(alerts)
    n = {c: sum(g["cls"] == c for g in groups) for c in ("penny", "likely", "soon")}
    parts = []
    if n["penny"]:
        parts.append(f"{n['penny']} new confirmed penn{'y' if n['penny'] == 1 else 'ies'}")
    if n["likely"]:
        parts.append(f"{n['likely']} probably pennied (store record only)")
    if n["soon"] or not parts:
        parts.append(f"{n['soon']} likely to go soon")
    head = ", ".join(parts)
    best = groups[0]
    banner("Penny Lane", f"{head}. Top: {best['name']} at {_where(best)}"
           + (f" (MSRP ${best['msrp']:,.0f})" if best["msrp"] else ""),
           "http://localhost:5033",
           "\n".join(f"{g['cls']}: {g['name']} at {', '.join(g['stores'])}" for g in groups[:40]))
    confirmed = [g for g in groups if g["cls"] == "penny"]
    if not confirmed:
        return
    lines = [f"**Penny Lane**: {len(confirmed)} new confirmed penn{'y' if len(confirmed) == 1 else 'ies'}"
             " (store record and a community list agree; check the shelf)"]
    for g in confirmed[:top]:
        line = f"- PENNY: {g['name']} at {_where(g)} ({g['retailer']})"
        if g["msrp"]:
            line += f", MSRP ${g['msrp']:,.2f}"
        if (g["qty"] or 0) > 0:
            line += f", qty {g['qty']}"
        if g.get("sku"):
            line += f", SKU {g['sku']}"
        lines.append(line)
    if len(confirmed) > top:
        lines.append(f"+{len(confirmed) - top} more in the app")
    discord("\n".join(lines), cfg)
