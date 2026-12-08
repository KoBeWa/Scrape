#!/usr/bin/env python3
"""Sync the current Sleeper season into Supabase (Tim Tebow Tournament).

Writes, for every completed week of the season:
  weekly_matchups, weekly_lineups, season_results, seasons
and once the playoffs are done also playoff_results. Weekly NFL player stats
come from nflverse (player_weekly_stats). Finally the database rebuilds
records and achievements (public.refresh_league_derived()) and Elo ratings
are recalculated from all matchups since 2015 (elo.py). For the upcoming week
the Sleeper player projections and the projected matchups are stored in
player_projections / matchup_projections (see supabase/projections.sql).

Environment:
  SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY   (required)
  SLEEPER_LEAGUE_ID   optional, any league id of the dynasty (default: the
                      2026 league); the requested season's league is found
                      through the previous_league_id chain
  SEASON              optional, default: current NFL season (Sleeper state)
  WEEKS               optional, e.g. "1-6" (default: all completed weeks)
  ONLY                optional, "transactions" rebuilds only the transactions
                      of SEASON, "elo" only the Elo ratings, "projections" only
                      the Sleeper projections of the upcoming week (WEEKS may
                      name another week), "playoffs" only the playoff odds,
                      "projection_history" Sleeper's player projections of
                      past seasons (SEASONS, e.g. "2018-2025"; before 2018
                      NFL.com's projections from the Wayback Machine);
                      matchups, lineups and draft stay untouched
  DRY_RUN=1           print what would be written, write nothing
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import sys
import time
from collections import defaultdict

import numpy as np
import requests
from urllib.parse import parse_qs, urlparse

from draft_grades import draft_rows
from elo import compute_elo
from playoff_odds import SIMS, expected_scores, odds_rows, simulate, team_params, win_probability
from transactions import score_rows, transaction_rows

SLEEPER = "https://api.sleeper.app/v1"
SLEEPER_PROJECTIONS = "https://api.sleeper.com/projections/nfl/{season}/{week}"
NFLVERSE_STATS = "https://github.com/nflverse/nflverse-data/releases/download/stats_player/stats_player_week_{season}.csv"

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
# SUPABASE_KEY is the name the other Scrape workflows use
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY", "")
DRY_RUN = os.environ.get("DRY_RUN") == "1"

BENCH_SLOTS = 7
TEAMS = 8
PLAYOFF_TEAMS = 4

# Sleeper team / display names -> manager id used on the website
_ALIASES = {
    "dreggsverein": "Benni", "shamh": "Benni",
    "talahonunited": "Simi", "simon2307": "Simi",
    "snatchvillelubricators": "Kessi", "kesso": "Kessi",
    "ihatekowa": "Tommy", "thebiglebronski": "Tommy",
    "extremdurstigewelse": "Ritz", "lossausages": "Ritz",
    "suckmemourdocknetwork": "Marv", "lancemourdock": "Marv",
    "ogunited": "Erik", "jottage": "Erik",
    "juschka": "Juschka",
}
MANAGERS = {"Benni", "Erik", "Juschka", "Kessi", "Marv", "Ritz", "Simi", "Tommy"}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def log(*a):
    print(*a, flush=True)


# ── HTTP ─────────────────────────────────────────────────────────────────────

def sleeper(path: str):
    r = requests.get(f"{SLEEPER}/{path}", timeout=60)
    r.raise_for_status()
    return r.json()


def sb_headers(extra: dict | None = None) -> dict:
    h = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}", "Content-Type": "application/json"}
    h.update(extra or {})
    return h


def sb_upsert(table: str, rows: list[dict], on_conflict: str):
    if not rows:
        return
    if DRY_RUN:
        log(f"  [dry-run] upsert {len(rows)} rows into {table}")
        return
    for i in range(0, len(rows), 500):
        r = requests.post(
            f"{SUPABASE_URL}/rest/v1/{table}?on_conflict={on_conflict}",
            headers=sb_headers({"Prefer": "resolution=merge-duplicates,return=minimal"}),
            data=json.dumps(rows[i:i + 500]), timeout=120,
        )
        if r.status_code >= 300:
            raise SystemExit(f"Upsert into {table} failed: {r.status_code} {r.text[:500]}")


def sb_delete(table: str, filters: dict):
    if DRY_RUN:
        log(f"  [dry-run] delete from {table} where {filters}")
        return
    q = "&".join(f"{k}=eq.{v}" for k, v in filters.items())
    r = requests.delete(f"{SUPABASE_URL}/rest/v1/{table}?{q}", headers=sb_headers(), timeout=120)
    if r.status_code >= 300:
        raise SystemExit(f"Delete from {table} failed: {r.status_code} {r.text[:500]}")


def sb_insert(table: str, rows: list[dict]):
    if not rows:
        return
    if DRY_RUN:
        log(f"  [dry-run] insert {len(rows)} rows into {table}")
        return
    r = requests.post(f"{SUPABASE_URL}/rest/v1/{table}", headers=sb_headers({"Prefer": "return=minimal"}),
                      data=json.dumps(rows), timeout=120)
    if r.status_code >= 300:
        raise SystemExit(f"Insert into {table} failed: {r.status_code} {r.text[:500]}")


def sb_rpc(fn: str, args: dict | None = None):
    if DRY_RUN:
        log(f"  [dry-run] rpc {fn}")
        return None
    r = requests.post(f"{SUPABASE_URL}/rest/v1/rpc/{fn}", headers=sb_headers(),
                      data=json.dumps(args or {}), timeout=600)
    if r.status_code >= 300:
        raise SystemExit(f"RPC {fn} failed: {r.status_code} {r.text[:500]}")
    return r.json() if r.text else None


def sb_get(path: str) -> list[dict]:
    """GET all rows of a PostgREST query, paging through 1000-row responses."""
    rows, offset = [], 0
    while True:
        r = requests.get(f"{SUPABASE_URL}/rest/v1/{path}",
                         headers=sb_headers({"Range": f"{offset}-{offset + 999}"}), timeout=120)
        if r.status_code >= 300:
            raise SystemExit(f"GET {path.split('?')[0]} failed: {r.status_code} {r.text[:500]}")
        batch = r.json()
        rows += batch
        if len(batch) < 1000:
            return rows
        offset += 1000


NFLVERSE_PLAYERS = "https://github.com/nflverse/nflverse-data/releases/download/players/players.csv"
PLAYER_COLS = ["gsis_id", "espn_id", "display_name", "first_name", "last_name", "position",
               "position_group", "headshot", "latest_team", "status", "height", "weight",
               "college_name", "jersey_number", "rookie_season", "last_season", "draft_year",
               "draft_round", "draft_pick", "draft_team"]
PLAYER_INT_COLS = {"height", "weight", "jersey_number", "rookie_season", "last_season",
                   "draft_year", "draft_round", "draft_pick"}
_SUFFIX = re.compile(r"\b(jr|sr|ii|iii|iv|v)\b\.?", re.I)


def name_key(name: str) -> str:
    return _norm(_SUFFIX.sub("", name or ""))


def load_nflverse_players() -> list[dict]:
    r = requests.get(NFLVERSE_PLAYERS, timeout=300)
    r.raise_for_status()
    return [rec for rec in csv.DictReader(io.StringIO(r.content.decode("utf-8"))) if rec.get("gsis_id")]


def sync_players(nfl_players: list[dict]):
    """Refresh public.players (ids, headshots) so new rookies resolve too."""
    rows = []
    for rec in nfl_players:
        row = {}
        for c in PLAYER_COLS:
            v = rec.get(c)
            v = None if v in (None, "", "NA") else v
            if v is not None and c in PLAYER_INT_COLS:
                try:
                    v = int(float(v))
                except ValueError:
                    v = None
            row[c] = v
        rows.append(row)
    sb_upsert("players", rows, "gsis_id")
    log(f"  players: {len(rows)} rows")


class EspnIds:
    """Sleeper player -> ESPN id. Sleeper often has no espn_id for newer
    players, so fall back to nflverse (via gsis id, then via a unique name +
    position match, ignoring suffixes like Jr./III)."""

    def __init__(self, players: dict, nfl_players: list[dict]):
        self.players = players
        self.by_gsis: dict[str, str] = {}
        self.by_name: dict[tuple[str, str], str | None] = {}
        self.gsis_by_name: dict[tuple[str, str], str | None] = {}
        for r in nfl_players:
            espn = (r.get("espn_id") or "").strip()
            espn = "" if espn == "NA" else espn
            if espn:
                self.by_gsis[r["gsis_id"]] = espn
            pos = (r.get("position") or "").upper()
            names = {r.get("display_name"), f"{r.get('first_name')} {r.get('last_name')}",
                     f"{r.get('common_first_name')} {r.get('last_name')}",
                     f"{r.get('football_name')} {r.get('last_name')}"}
            for n in names:
                key = (name_key(n or ""), pos)
                if not key[0]:
                    continue
                # ambiguous names map to None so they are never guessed
                if espn:
                    self.by_name[key] = espn if self.by_name.get(key, espn) == espn else None
                gs = r["gsis_id"]
                self.gsis_by_name[key] = gs if self.gsis_by_name.get(key, gs) == gs else None

    def gsis(self, pid: str) -> str | None:
        p = self.players.get(pid) or {}
        if p.get("position") == "DEF":
            return None
        gsis = (p.get("gsis_id") or "").strip()
        if gsis:
            return gsis
        pos = (p.get("position") or "").upper()
        return self.gsis_by_name.get((name_key(player_name(self.players, pid)), pos))

    def get(self, pid: str) -> str:
        p = self.players.get(pid) or {}
        if p.get("position") == "DEF":
            return ""
        if p.get("espn_id"):
            return str(p["espn_id"])
        gsis = (p.get("gsis_id") or "").strip()
        if gsis in self.by_gsis:
            return self.by_gsis[gsis]
        pos = (p.get("position") or "").upper()
        return self.by_name.get((name_key(player_name(self.players, pid)), pos)) or ""


# ── League ───────────────────────────────────────────────────────────────────

def find_season_league(any_league_id: str, season: int) -> dict:
    """Return the league object of `season`, walking forward or backward."""
    league = sleeper(f"league/{any_league_id}")
    # Walk back through previous seasons if the given id is newer than wanted
    while int(league["season"]) > season and league.get("previous_league_id"):
        league = sleeper(f"league/{league['previous_league_id']}")
    if int(league["season"]) == season:
        return league
    # Walk forward: a newer league names the current one as previous_league_id
    users = sleeper(f"league/{league['league_id']}/users")
    current = league
    for target in range(int(league["season"]) + 1, season + 1):
        found = None
        for u in users:
            for lg in sleeper(f"user/{u['user_id']}/leagues/nfl/{target}") or []:
                if lg.get("previous_league_id") == current["league_id"]:
                    found = lg
                    break
            if found:
                break
        if not found:
            raise SystemExit(f"No {target} league found that follows league {current['league_id']}")
        current = sleeper(f"league/{found['league_id']}")
    return current


def potential_points(league_id: str, managers: dict[int, str]) -> dict[str, float]:
    """Sleeper's own max points ("ppts") per roster, if it reports them."""
    out = {}
    for r in sleeper(f"league/{league_id}/rosters"):
        st = r.get("settings") or {}
        if st.get("ppts") is not None:
            out[managers[r["roster_id"]]] = float(st["ppts"]) + float(st.get("ppts_decimal") or 0) / 100
    return out


def manager_by_roster(league_id: str) -> dict[int, str]:
    users = {u["user_id"]: u for u in sleeper(f"league/{league_id}/users")}
    out = {}
    for r in sleeper(f"league/{league_id}/rosters"):
        u = users.get(r.get("owner_id")) or {}
        names = [(u.get("metadata") or {}).get("team_name"), u.get("display_name"), u.get("username")]
        manager = next((_ALIASES[_norm(n)] for n in names if n and _norm(n) in _ALIASES), None)
        if not manager:
            raise SystemExit(f"Unknown Sleeper owner {names} – please add it to _ALIASES")
        out[r["roster_id"]] = manager
    if set(out.values()) != MANAGERS:
        raise SystemExit(f"Roster mapping incomplete: {sorted(out.values())}")
    return out


# ── Lineups ──────────────────────────────────────────────────────────────────

FLEX_POS = {"RB", "WR", "TE"}


def player_name(players: dict, pid: str) -> str:
    p = players.get(pid) or {}
    if p.get("position") == "DEF":
        return f"{p.get('first_name', '')} {p.get('last_name', '')}".strip() or pid
    return p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip() or pid


def lineup_rows(season, week, manager, entry, roster_positions, players, espn: EspnIds):
    """Starters by their Sleeper slot order, bench sorted by points (BN1..BN7)."""
    pts = entry.get("players_points") or {}
    starters = entry.get("starters") or []
    slots = [s for s in roster_positions if s not in ("BN", "IR", "TAXI")]
    counters = defaultdict(int)
    rows = []

    def row(slot, pid, starter):
        p = players.get(pid) or {}
        is_def = p.get("position") == "DEF"
        return {
            "season_year": season, "week": week, "manager_id": manager, "slot": slot,
            "player_name": player_name(players, pid),
            "sleeper_id": "" if is_def else pid,
            "espn_id": espn.get(pid),
            "points": round(float(pts.get(pid, 0) or 0), 2), "is_starter": starter,
        }

    for slot, pid in zip(slots, starters):
        if not pid or pid == "0":
            continue
        name = {"DEF": "DST", "REC_FLEX": "FLEX", "WRRB_FLEX": "FLEX", "SUPER_FLEX": "FLEX"}.get(slot, slot)
        if name in ("RB", "WR"):
            counters[name] += 1
            name = f"{name}{counters[name]}"
        rows.append(row(name, pid, True))

    bench = [pid for pid in (entry.get("players") or []) if pid not in set(starters)]
    bench.sort(key=lambda pid: -float(pts.get(pid, 0) or 0))
    for i, pid in enumerate(bench[:BENCH_SLOTS], start=1):
        rows.append(row(f"BN{i}", pid, False))
    return rows


def optimal_points(entry, roster_positions, players) -> float:
    """Best possible starting lineup from the whole roster (greedy is optimal here)."""
    pts = {pid: float(v or 0) for pid, v in (entry.get("players_points") or {}).items()}
    by_pos = defaultdict(list)
    for pid in entry.get("players") or []:
        by_pos[(players.get(pid) or {}).get("position")].append(pts.get(pid, 0.0))
    for v in by_pos.values():
        v.sort(reverse=True)
    slots = [s for s in roster_positions if s not in ("BN", "IR", "TAXI")]
    total, used = 0.0, defaultdict(int)
    for s in slots:
        if s in ("QB", "RB", "WR", "TE", "K", "DEF"):
            lst = by_pos.get(s, [])
            if used[s] < len(lst):
                total += lst[used[s]]
                used[s] += 1
    for s in slots:
        if s in ("FLEX", "REC_FLEX", "WRRB_FLEX"):
            cands = [(by_pos[p][used[p]], p) for p in FLEX_POS if used[p] < len(by_pos.get(p, []))]
            if cands:
                v, p = max(cands)
                total += v
                used[p] += 1
    return round(total, 2)


# ── NFL stats (nflverse) ─────────────────────────────────────────────────────

STAT_COLS = [
    "completions", "attempts", "passing_yards", "passing_tds", "passing_interceptions", "sacks_suffered",
    "passing_2pt_conversions", "carries", "rushing_yards", "rushing_tds", "rushing_fumbles",
    "rushing_2pt_conversions", "receptions", "targets", "receiving_yards", "receiving_tds",
    "receiving_fumbles", "receiving_2pt_conversions", "fg_made", "fg_att", "fg_made_0_19",
    "fg_made_20_29", "fg_made_30_39", "fg_made_40_49", "fg_made_50_59", "fg_made_60_", "pat_made", "pat_att",
]


def sync_player_stats(season: int, weeks: list[int]):
    r = requests.get(NFLVERSE_STATS.format(season=season), timeout=300)
    if r.status_code == 404:
        log(f"  nflverse has no weekly stats for {season} yet – skipped")
        return
    r.raise_for_status()
    rows = []
    for rec in csv.DictReader(io.StringIO(r.content.decode("utf-8"))):
        if rec.get("season_type") != "REG" or int(rec["week"]) not in weeks:
            continue
        row = {
            "player_id": rec["player_id"], "player_display_name": rec.get("player_display_name"),
            "position": rec.get("position"), "season": season, "week": int(rec["week"]),
            "season_type": "REG", "team": rec.get("team") or rec.get("recent_team"),
            "opponent_team": rec.get("opponent_team"),
        }
        for c in STAT_COLS:
            v = rec.get(c)
            row[c] = int(float(v)) if v not in (None, "", "NA") else 0
        rows.append(row)
    log(f"  player_weekly_stats: {len(rows)} rows")
    sb_upsert("player_weekly_stats", rows, "player_id,season,week,season_type")


# ── Main ─────────────────────────────────────────────────────────────────────

def parse_weeks(spec: str) -> list[int] | None:
    if not spec:
        return None
    out = set()
    for part in spec.split(","):
        a, _, b = part.strip().partition("-")
        out.update(range(int(a), int(b or a) + 1))
    return sorted(out)


DEFAULT_LEAGUE_ID = "1321866747418001408"  # 2026 season


def main():
    if not (SUPABASE_URL and SUPABASE_KEY) and not DRY_RUN:
        missing = [n for n, v in (("SUPABASE_URL", SUPABASE_URL),
                                  ("SUPABASE_SERVICE_ROLE_KEY / SUPABASE_KEY", SUPABASE_KEY)) if not v]
        raise SystemExit("Missing repository secret(s): " + ", ".join(missing))
    state = sleeper("state/nfl")
    season = int(os.environ.get("SEASON") or state["season"])
    if os.environ.get("ONLY", "").strip() == "playoff_history":
        # Past seasons from the stored games: SEASONS, or the one SEASON given, or 2015 to last season
        seasons = parse_weeks(os.environ.get("SEASONS", "")) or (
            [season] if os.environ.get("SEASON") else list(range(2015, int(state["season"]))))
        seasons = [y for y in seasons if y < int(state["season"])]
        log(f"Playoff odds history for {seasons} …")
        sync_playoff_history(seasons)
        log("Done.")
        return
    if os.environ.get("ONLY", "").strip() == "projection_history":
        # Past seasons, independent of the league (it was on NFL.com before 2018): SEASONS, or the
        # one SEASON given, or every season from 2015 up to the last one
        seasons = parse_weeks(os.environ.get("SEASONS", "")) or (
            [season] if os.environ.get("SEASON") else list(range(2015, int(state["season"]))))
        log(f"Projection history for {seasons} …")
        sync_projection_history(seasons, parse_weeks(os.environ.get("WEEKS", "")) or list(range(1, 18)))
        log("Done.")
        return
    league = find_season_league((os.environ.get("SLEEPER_LEAGUE_ID") or DEFAULT_LEAGUE_ID).strip(), season)
    league_id = league["league_id"]
    settings = league.get("settings") or {}
    playoff_start = int(settings.get("playoff_week_start") or 15)
    reg_weeks = playoff_start - 1
    last_week = reg_weeks + 2
    roster_positions = league.get("roster_positions") or []
    log(f"Season {season}: league {league_id} ({league.get('name')}), status {league.get('status')}")

    only = os.environ.get("ONLY", "").strip()
    if only == "elo":
        sync_elo()
        log("Done.")
        return
    if only == "projections":
        week = (parse_weeks(os.environ.get("WEEKS", "")) or [upcoming_week(state, season, last_week)])[0]
        if not week:
            log("No upcoming week to project – nothing to do")
            return
        sync_projections(season, week, league_id, roster_positions, sleeper("players/nfl"),
                         manager_by_roster(league_id), reg_weeks)
        log("Done.")
        return
    if only == "transactions":
        managers = manager_by_roster(league_id)
        players = sleeper("players/nfl")
        nfl_players = load_nflverse_players()
        log("Transactions …")
        sync_transactions(season, league_id, managers, players, EspnIds(players, nfl_players), nfl_players)
        log(f"  {sb_rpc('refresh_league_derived')}")
        sb_rpc("refresh_player_stats")
        log("Done.")
        return

    # Completed weeks: everything before the current NFL week of this season
    if int(state["season"]) > season or league.get("status") == "complete":
        done = last_week
    elif state.get("season_type") == "regular" or state.get("season_type") == "post":
        done = min(int(state["week"]) - 1, last_week)
    else:
        done = 0
    if only == "playoffs":
        log("Playoff odds …")
        sync_playoff_odds(season, league_id, reg_weeks, done, manager_by_roster(league_id),
                          sleeper("players/nfl"), roster_positions)
        log("Done.")
        return
    weeks = parse_weeks(os.environ.get("WEEKS", "")) or list(range(1, done + 1))
    weeks = [w for w in weeks if 1 <= w <= last_week]
    if not weeks:
        log("No completed weeks yet – nothing to do")
        nxt = upcoming_week(state, season, last_week)
        if nxt:
            sync_projections(season, nxt, league_id, roster_positions, sleeper("players/nfl"),
                             manager_by_roster(league_id), reg_weeks)
        return
    log(f"Weeks: {weeks}")

    managers = manager_by_roster(league_id)
    players = sleeper("players/nfl")
    nfl_players = load_nflverse_players()
    espn = EspnIds(players, nfl_players)

    sb_upsert("seasons", [{"year": season, "reg_season_weeks": reg_weeks,
                           "playoff_teams": PLAYOFF_TEAMS, "total_managers": TEAMS}], "year")

    scores: dict[int, dict[str, float]] = {}
    optimal: dict[int, dict[str, float]] = {}
    pairs: dict[int, list[tuple[str, str]]] = {}
    for week in weeks:
        entries = sleeper(f"league/{league_id}/matchups/{week}") or []
        if not entries or not any(float(e.get("points") or 0) for e in entries):
            log(f"  week {week}: no points yet – skipped")
            continue
        scores[week] = {managers[e["roster_id"]]: round(float(e.get("points") or 0), 2) for e in entries}
        optimal[week] = {managers[e["roster_id"]]: optimal_points(e, roster_positions, players) for e in entries}

        by_mid = defaultdict(list)
        for e in entries:
            if e.get("matchup_id") is not None:
                by_mid[e["matchup_id"]].append(managers[e["roster_id"]])
        week_pairs = [tuple(sorted(v)) for v in by_mid.values() if len(v) == 2]
        if week > reg_weeks and len(week_pairs) < TEAMS // 2:
            week_pairs = bracket_pairs(league_id, week - reg_weeks, managers) or week_pairs
        pairs[week] = week_pairs

        matchup_rows = [{
            "season_year": season, "week": week, "manager_a": a, "score_a": scores[week][a],
            "manager_b": b, "score_b": scores[week][b], "is_playoff": week > reg_weeks,
        } for a, b in week_pairs]
        sb_upsert("weekly_matchups", matchup_rows, "season_year,week,manager_a,manager_b")

        lineups = []
        for e in entries:
            lineups += lineup_rows(season, week, managers[e["roster_id"]], e, roster_positions, players, espn)
        sb_delete("weekly_lineups", {"season_year": season, "week": week})
        sb_insert("weekly_lineups", lineups)
        log(f"  week {week}: {len(matchup_rows)} matchups, {len(lineups)} lineup rows")

    # Standings after the completed regular season weeks
    reg_done = [w for w in sorted(scores) if w <= reg_weeks]
    if reg_done:
        st = {m: {"W": 0, "L": 0, "T": 0, "PF": 0.0, "PA": 0.0, "MAX": 0.0} for m in MANAGERS}
        for w in reg_done:
            for a, b in pairs[w]:
                sa, sbs = scores[w][a], scores[w][b]
                st[a]["PF"] += sa; st[a]["PA"] += sbs
                st[b]["PF"] += sbs; st[b]["PA"] += sa
                if sa > sbs: st[a]["W"] += 1; st[b]["L"] += 1
                elif sbs > sa: st[b]["W"] += 1; st[a]["L"] += 1
                else: st[a]["T"] += 1; st[b]["T"] += 1
            for m in MANAGERS:
                st[m]["MAX"] += optimal[w].get(m, 0.0)
        order = sorted(MANAGERS, key=lambda m: (-st[m]["W"], -round(st[m]["PF"], 2), round(st[m]["PA"], 2), m))
        moves, trades = count_transactions(league_id, reg_weeks, managers)
        draft_pos = draft_positions(league_id, managers)
        final = final_ranks(order, scores, reg_weeks) if reg_weeks + 2 in scores else {}
        sleeper_max = potential_points(league_id, managers)
        rows = []
        for rank, m in enumerate(order, start=1):
            s = st[m]
            rows.append({
                "season_year": season, "manager_id": m, "reg_rank": rank,
                "wins": s["W"], "losses": s["L"], "ties": s["T"],
                "points_for": round(s["PF"], 2), "points_against": round(s["PA"], 2),
                "moves": moves.get(m, 0), "trades": trades.get(m, 0), "draft_position": draft_pos.get(m),
                "playoff_rank": final.get(m), "championship_finish": final.get(m),
                "max_points_for": round(sleeper_max.get(m, s["MAX"]), 2),
                "lineup_efficiency": round(s["PF"] / sleeper_max.get(m, s["MAX"]), 4) if sleeper_max.get(m, s["MAX"]) else None,
            })
        sb_upsert("season_results", rows, "season_year,manager_id")
        log(f"  season_results: {len(rows)} rows")

        if final:
            po = [{
                "season_year": season, "manager_id": m, "seed": order.index(m) + 1,
                "week15_pts": scores[reg_weeks + 1].get(m), "week16_pts": scores[reg_weeks + 2].get(m),
                "final_rank": final[m],
            } for m in MANAGERS]
            sb_upsert("playoff_results", po, "season_year,manager_id")
            log("  playoff_results written")

    log("NFL players and stats …")
    sync_players(nfl_players)
    sync_player_stats(season, sorted(scores))

    log("Transactions …")
    sync_transactions(season, league_id, managers, players, espn, nfl_players)

    log("Draft …")
    sync_draft(season, league_id, managers, players, espn, nfl_players)

    log("Elo …")
    sync_elo()

    nxt = upcoming_week(state, season, last_week)
    if nxt:
        log(f"Projections week {nxt} …")
        try:  # projections are a bonus – never stop the rest of the sync because of them
            sync_projections(season, nxt, league_id, roster_positions, players, managers, reg_weeks)
        except (requests.RequestException, SystemExit) as e:
            log(f"  projections skipped: {e}")

    log("Playoff odds …")
    try:  # a bonus like the projections – never stop the rest of the sync because of it
        sync_playoff_odds(season, league_id, reg_weeks, done, managers, players, roster_positions)
    except (requests.RequestException, SystemExit) as e:
        log(f"  playoff odds skipped: {e}")

    log("Rebuilding records and achievements …")
    log(f"  {sb_rpc('refresh_league_derived')}")
    sb_rpc("refresh_player_stats")  # player pages (materialized views)
    log("Done.")


def bracket_pairs(league_id: str, rnd: int, managers: dict[int, str]) -> list[tuple[str, str]]:
    pairs = []
    for kind in ("winners_bracket", "losers_bracket"):
        for m in sleeper(f"league/{league_id}/{kind}") or []:
            if m.get("r") == rnd and m.get("t1") and m.get("t2"):
                pairs.append(tuple(sorted((managers[m["t1"]], managers[m["t2"]]))))
    return pairs


def final_ranks(order: list[str], scores: dict, reg_weeks: int) -> dict[str, int]:
    """League format: 1v4, 2v3 (title), 5v8, 6v7 (placement); week 2 decides 1-8."""
    w15, w16 = scores[reg_weeks + 1], scores[reg_weeks + 2]

    def win(a, b, pts):
        if pts.get(a, 0) != pts.get(b, 0):
            return (a, b) if pts.get(a, 0) > pts.get(b, 0) else (b, a)
        return (a, b) if order.index(a) < order.index(b) else (b, a)

    s = order
    r1 = [win(s[0], s[3], w15), win(s[1], s[2], w15), win(s[4], s[7], w15), win(s[5], s[6], w15)]
    champ, runner = win(r1[0][0], r1[1][0], w16)
    third, fourth = win(r1[0][1], r1[1][1], w16)
    fifth, sixth = win(r1[2][0], r1[3][0], w16)
    seventh, eighth = win(r1[2][1], r1[3][1], w16)
    return {m: i for i, m in enumerate([champ, runner, third, fourth, fifth, sixth, seventh, eighth], start=1)}


def count_transactions(league_id: str, reg_weeks: int, managers: dict[int, str]):
    moves, trades = defaultdict(int), defaultdict(int)
    for week in range(1, reg_weeks + 1):
        for tx in sleeper(f"league/{league_id}/transactions/{week}") or []:
            if tx.get("status") != "complete":
                continue
            rids = tx.get("roster_ids") or []
            if tx.get("type") in ("waiver", "free_agent"):
                for rid in rids:
                    moves[managers[rid]] += 1
            elif tx.get("type") == "trade":
                for rid in rids:
                    trades[managers[rid]] += 1
    return moves, trades


def sync_transactions(season, league_id, managers, players, espn, nfl_players):
    """All transactions of the season, replaced on every run (values are rest-of-season)."""
    txs = []
    for leg in range(1, 19):
        txs += sleeper(f"league/{league_id}/transactions/{leg}") or []
    items, pts = transaction_rows(season, txs, managers, players, espn, nfl_players)
    scores = score_rows(season, items, pts)
    sb_delete("fa_transaction_scores", {"season_year": season})
    sb_delete("fa_transactions", {"season_year": season})
    for i in range(0, len(items), 500):
        sb_insert("fa_transactions", items[i:i + 500])
    for i in range(0, len(scores), 500):
        sb_insert("fa_transaction_scores", scores[i:i + 500])
    sb_rpc("refresh_transaction_scores")
    log(f"  fa_transactions: {len(items)} rows, fa_transaction_scores: {len(scores)} rows")


def sync_elo():
    """Recalculate elo_ratings from every matchup since 2015 (deterministic, so
    rows of past seasons come out unchanged)."""
    matchups = sb_get("weekly_matchups?select=id,season_year,week,manager_a,score_a,manager_b,score_b,is_playoff"
                      "&order=season_year,week,id")
    rows = compute_elo(matchups)
    sb_upsert("elo_ratings", rows, "season_year,week,manager_id")
    log(f"  elo_ratings: {len(rows)} rows up to {rows[-1]['season_year']} week {rows[-1]['week']}" if rows else "  no matchups")


WIN_PROB_SD = 45.0  # std. dev. of the point difference; matches Sleeper's win % (e.g. 70 pts -> 95 %, 9 pts -> 57 %)


def win_prob(diff: float) -> float:
    """Chance that the team ahead by `diff` projected points wins (normal CDF)."""
    return 0.5 * math.erfc(-diff / WIN_PROB_SD / math.sqrt(2))


def upcoming_week(state: dict, season: int, last_week: int) -> int | None:
    """The NFL week that is about to be played (None outside this season's games)."""
    if int(state["season"]) != season or state.get("season_type") not in ("regular", "post"):
        return None
    week = int(state["week"])
    return week if 1 <= week <= last_week else None


def fetch_projections(season: int, week: int) -> list[dict]:
    """Sleeper's player projections of one week (all fantasy positions)."""
    pos = "&".join(f"position[]={p}" for p in ("QB", "RB", "WR", "TE", "K", "DEF"))
    r = requests.get(SLEEPER_PROJECTIONS.format(season=season, week=week)
                     + f"?season_type=regular&{pos}&order_by=pts_half_ppr", timeout=120)
    r.raise_for_status()
    return r.json() or []


def projected_best(entry, half: dict[str, float], roster_positions, players) -> float:
    """Best possible lineup of a roster with projected instead of actual points."""
    return optimal_points({"players": entry.get("players") or [],
                           "players_points": {pid: half.get(pid, 0.0) for pid in entry.get("players") or []}},
                          roster_positions, players)


def projection_rows(season: int, week: int, players: dict) -> dict[str, dict]:
    """player_projections rows of one week, all three scorings (seasons.scoring says which counts)."""
    rows = {}
    for e in fetch_projections(season, week):
        pid = str(e.get("player_id") or "")
        st = e.get("stats") or {}
        if not pid or st.get("pts_half_ppr") is None:
            continue
        pl = e.get("player") or {}
        rows[pid] = {
            "season_year": season, "week": week, "sleeper_id": pid,
            "player_name": player_name(players, pid),
            "position": pl.get("position") or e.get("position") or (players.get(pid) or {}).get("position"),
            "team": e.get("team") or pl.get("team") or (players.get(pid) or {}).get("team"),
            "pts_half_ppr": round(float(st["pts_half_ppr"]), 2),
            "pts_ppr": round(float(st.get("pts_ppr") or 0), 2),
            "pts_std": round(float(st.get("pts_std") or 0), 2),
        }
    return rows


WAYBACK_CDX = "https://web.archive.org/cdx/search/cdx"
NFL_TEAM_FIX = {"STL": "LAR", "LA": "LAR", "SD": "LAC", "OAK": "LV", "JAC": "JAX"}
# Defences by nickname; the old names point to the franchise's Sleeper id
NFL_DEF_FIX = {"redskins": "WAS", "footballteam": "WAS"}
NFL_ROW = re.compile(
    r'<tr class="player-(\d+)[^"]*">.*?playerName[^>]*>([^<]+)</a>\s*<em>([^<]*)</em>'
    r'.*?class="playerWeekProjectedPts[^"]*">([^<]*)</span>', re.S)


def _norm_name(name: str) -> str:
    n = re.sub(r"[^a-z ]", "", (name or "").lower().replace(".", ""))
    return re.sub(r"\s+(jr|sr|ii|iii|iv|v)$", "", n.strip()).replace(" ", "")


def _wayback_get(url: str, params: dict | None = None, tries: int = 6) -> requests.Response | None:
    """GET through the Wayback Machine, politely: a pause before every call, a long one after a 429."""
    for i in range(tries):
        time.sleep(6)
        try:
            r = requests.get(url, params=params, timeout=180)
        except requests.RequestException as e:
            log(f"    Wayback error ({e.__class__.__name__}), retry")
            time.sleep(30 * (i + 1))
            continue
        if r.status_code == 429:
            log("    Wayback says too many requests, waiting")
            time.sleep(120)
            continue
        return r if r.ok else None
    return None


def import_nfl_projections(season: int, players: dict, weeks: list[int]) -> None:
    """NFL.com's weekly projections of `season` (where the league played until 2017) from Wayback
    Machine snapshots of fantasy.nfl.com/research/projections. Standard scoring only (pts_std).
    Players are matched to Sleeper ids by name and position; unmatched ones keep `nfl:<id>`."""
    r = _wayback_get(WAYBACK_CDX, {
        "url": "fantasy.nfl.com/research/projections*", "from": f"{season}08", "to": f"{season + 1}01",
        "output": "json", "fl": "timestamp,original", "filter": "statuscode:200", "collapse": "urlkey",
        "limit": 20000})
    if r is None:
        log(f"  {season}: Wayback index not reachable – skipped")
        return
    pages: dict[int, list[tuple[str, str]]] = defaultdict(list)
    for ts, url in (r.json() or [])[1:]:
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        if q.get("statSeason") == str(season) and q.get("statType") == "weekProjectedStats" and q.get("statWeek", "").isdigit():
            pages[int(q["statWeek"])].append((ts, url))

    # Sleeper ids by name (and position). years_exp stops counting when a player retires, so it
    # cannot tell who was in the league back then; it only breaks ties between namesakes.
    by_name: dict[str, list[str]] = defaultdict(list)
    defense: dict[str, str] = {}
    for pid, p in players.items():
        pos = p.get("position")
        if pos == "DEF":
            defense[_norm_name(p.get("last_name") or "")] = pid
            continue
        if pos not in ("QB", "RB", "WR", "TE", "K", "FB"):
            continue
        by_name[_norm_name(p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}")].append(pid)
    for old, new in NFL_DEF_FIX.items():
        if new in defense.values():
            defense[old] = new

    def match(name: str, pos: str | None, team: str | None) -> str | None:
        if pos == "DEF":
            return defense.get(_norm_name(name.split()[-1] if name.split() else ""))
        cand = by_name.get(_norm_name(name), [])
        for narrow in (
            lambda c: players[c].get("position") == pos or (pos == "RB" and players[c].get("position") == "FB"),
            lambda c: players[c].get("team") == team,
        ):
            if len(cand) > 1:
                cand = [c for c in cand if narrow(c)] or cand
        return cand[0] if len(cand) == 1 else None

    # Weeks already loaded are not fetched again; their unmatched rows are matched anew
    stored: dict[int, list[dict]] = defaultdict(list)
    for row in sb_get(f"player_projections?select=*&season_year=eq.{season}&source=eq.nfl.com"):
        stored[row["week"]].append(row)

    total = matched = 0
    for week in sorted(set(pages) | set(stored)):
        if week > 17 or week not in weeks:
            continue
        rows: dict[str, dict] = {}
        if len(stored.get(week, [])) >= 250:
            for row in stored[week]:
                key = row["sleeper_id"]
                if key.startswith("nfl:"):
                    key = match(row["player_name"], row["position"], row["team"]) or key
                rows[key] = {**row, "sleeper_id": key}
            how = "stored rows"
        else:
            for ts, url in pages.get(week, []):
                resp = _wayback_get(f"https://web.archive.org/web/{ts}id_/{url}")
                if resp is None:
                    continue
                for nfl_id, name, info, pts in NFL_ROW.findall(resp.text):
                    try:
                        value = float(pts)
                    except ValueError:
                        continue
                    parts = [x.strip() for x in info.split("-")]
                    pos = parts[0].upper() if parts and parts[0] else None
                    team = parts[1].upper() if len(parts) > 1 and parts[1] else None
                    team = NFL_TEAM_FIX.get(team, team)
                    key = match(name, pos, team) or f"nfl:{nfl_id}"
                    rows[key] = {
                        "season_year": season, "week": week, "sleeper_id": key,
                        "player_name": name.strip(), "position": pos, "team": team,
                        "pts_std": round(value, 2), "pts_half_ppr": None, "pts_ppr": None, "source": "nfl.com",
                    }
            how = f"{len(pages.get(week, []))} pages"
        if not rows:
            continue
        sb_delete("player_projections", {"season_year": season, "week": week, "source": "nfl.com"})
        sb_insert("player_projections", list(rows.values()))
        hit = sum(1 for k in rows if not k.startswith("nfl:"))
        total += len(rows)
        matched += hit
        log(f"  {season} week {week}: {len(rows)} players from {how}, {hit} matched to Sleeper")
    log(f"  {season}: {total} NFL.com projections, {matched} matched to Sleeper ids")


def sync_projection_history(seasons: list[int], weeks: list[int]) -> None:
    """Sleeper's weekly player projections of past seasons into player_projections.
    Sleeper has them from 2018; older seasons come from NFL.com snapshots in the Wayback Machine."""
    players = sleeper("players/nfl")
    for season in seasons:
        if season < 2018:
            import_nfl_projections(season, players, weeks)
            continue
        total = 0
        for week in weeks:
            rows = projection_rows(season, week, players)
            if not rows:
                continue
            sb_delete("player_projections", {"season_year": season, "week": week})
            sb_insert("player_projections", list(rows.values()))
            total += len(rows)
        log(f"  {season}: {total} player_projections rows")


def sync_projections(season, week, league_id, roster_positions, players, managers, reg_weeks):
    """Sleeper's player projections of `week` plus the projected result of every
    matchup (best possible lineup of the whole roster, as in the Preview post).
    Replaces the rows of that week on every run, so projections stay current."""
    rows = projection_rows(season, week, players)
    half = {pid: r["pts_half_ppr"] for pid, r in rows.items()}
    if not rows:
        log(f"  week {week}: Sleeper has no projections yet – skipped")
        return
    sb_delete("player_projections", {"season_year": season, "week": week})
    sb_insert("player_projections", list(rows.values()))
    log(f"  player_projections: {len(rows)} rows")

    entries = sleeper(f"league/{league_id}/matchups/{week}") or []
    by_mid = defaultdict(list)
    for e in entries:
        if e.get("matchup_id") is not None:
            by_mid[e["matchup_id"]].append(e)
    pairs = [v for v in by_mid.values() if len(v) == 2]
    if len(pairs) < TEAMS // 2:
        log(f"  week {week}: matchups not set yet – matchup_projections skipped")
        return

    def best(e):
        return projected_best(e, half, roster_positions, players)

    out = []
    for a, b in pairs:
        ma, mb = managers[a["roster_id"]], managers[b["roster_id"]]
        pa, pb = best(a), best(b)
        out.append({
            "season_year": season, "week": week, "manager_a": ma, "manager_b": mb,
            "proj_a": pa, "proj_b": pb,
            "win_prob_a": round(win_prob(pa - pb), 4),
            "is_playoff": week > reg_weeks,
        })
    sb_delete("matchup_projections", {"season_year": season, "week": week})
    sb_insert("matchup_projections", out)
    log(f"  matchup_projections: {len(out)} rows")


def sync_playoff_odds(season, league_id, reg_weeks, done, managers, players, roster_positions):
    """Playoff odds after the last completed week (see playoff_odds.py), the projected
    remaining schedule, and odds for earlier weeks of the season that are still missing."""
    if done < 1 or done > reg_weeks:
        log("  no regular-season week completed or regular season over – skipped")
        return
    names = sorted(set(managers.values()))
    pairs: dict[int, list[tuple[str, str]]] = {}
    scores: dict[int, dict[str, float]] = {}
    entries_by_week: dict[int, list[dict]] = {}
    for w in range(1, reg_weeks + 1):
        entries = sleeper(f"league/{league_id}/matchups/{w}") or []
        entries_by_week[w] = entries
        by_mid = defaultdict(list)
        for e in entries:
            if e.get("matchup_id") is not None:
                by_mid[e["matchup_id"]].append(managers[e["roster_id"]])
        pairs[w] = [tuple(v) for v in by_mid.values() if len(v) == 2]
        if w <= done:
            scores[w] = {managers[e["roster_id"]]: float(e.get("points") or 0) for e in entries}

    def record_after(k):
        rec = {m: [0, 0, 0, 0.0] for m in names}
        for w in range(1, k + 1):
            for a, b in pairs[w]:
                sa, sb = scores[w][a], scores[w][b]
                rec[a][3] += sa
                rec[b][3] += sb
                if sa > sb: rec[a][0] += 1; rec[b][1] += 1
                elif sb > sa: rec[b][0] += 1; rec[a][1] += 1
                else: rec[a][2] += 1; rec[b][2] += 1
        return {m: tuple(v) for m, v in rec.items()}

    def played_after(k):
        return {m: [scores[w][m] for w in range(1, k + 1) if m in scores[w]] for m in names}

    def remaining_after(k):
        return [(w, a, b) for w in range(k + 1, reg_weeks + 1) for a, b in pairs[w]]

    # Current odds with Sleeper's projections for every remaining week
    proj: dict[tuple[int, str], float] = {}
    for w in range(done + 1, reg_weeks + 1):
        half = {str(e.get("player_id")): float((e.get("stats") or {}).get("pts_half_ppr") or 0)
                for e in fetch_projections(season, w) if e.get("player_id")}
        for e in entries_by_week[w]:
            proj[(w, managers[e["roster_id"]])] = projected_best(e, half, roster_positions, players)
    mean, sd, _ = team_params(played_after(done))
    remaining = remaining_after(done)
    mu = expected_scores(remaining, mean, proj)
    record = record_after(done)
    result = simulate(names, record, remaining, mu, sd, PLAYOFF_TEAMS, with_scenarios=True)
    rows = odds_rows(season, done, "projections", names, record, result, SIMS)

    # Earlier weeks of this season that have no odds yet: season averages only
    have = {int(r["week"]) for r in sb_get(f"playoff_odds?select=week&season_year=eq.{season}")} if not DRY_RUN else set()
    for k in range(1, done):
        if k in have:
            continue
        m_k, sd_k, _ = team_params(played_after(k))
        rem_k = remaining_after(k)
        rec_k = record_after(k)
        res_k = simulate(names, rec_k, rem_k, expected_scores(rem_k, m_k, None), sd_k, PLAYOFF_TEAMS)
        rows += odds_rows(season, k, "averages", names, rec_k, res_k, SIMS)
    sb_upsert("playoff_odds", rows, "season_year,week,manager_id")

    sched = []
    for w, a, b in remaining:
        p = win_probability(mu[(w, a)], sd[a], mu[(w, b)], sd[b])
        for me, opp, pw in ((a, b, p), (b, a, 1 - p)):
            sched.append({"season_year": season, "week": w, "manager_id": me, "opponent_id": opp,
                          "proj_points": round(mu[(w, me)], 1), "opp_proj_points": round(mu[(w, opp)], 1),
                          "win_prob": round(pw, 4)})
    sb_delete("playoff_schedule", {"season_year": season})
    sb_insert("playoff_schedule", sched)
    best = max(names, key=lambda m: result[m]["playoff_pct"])
    log(f"  playoff_odds: {len(rows)} rows (after week {done}), playoff_schedule: {len(sched)} rows;"
        f" top {best} {result[best]['playoff_pct']:.0%}")


ESPN_LAST_SEASON = 2021  # until then ties on wins went by head-to-head among the tied teams, then points
HISTORY_SIMS = 5000      # the head-to-head tiebreak is worked out per simulation, so fewer runs


def sync_playoff_history(seasons: list[int]) -> None:
    """Playoff odds of past seasons after every regular-season week (and before week 1), as the
    weekly sync would have shown them: season averages so far, and for the next week the
    projection of the starters each manager actually set (v_matchup_projections, where complete).
    The tiebreak is the one of the season's platform: ESPN (head-to-head) until 2021, then Sleeper.
    Stored in playoff_odds with model "history"."""
    info = {int(r["year"]): r for r in sb_get("seasons?select=year,reg_season_weeks,playoff_teams")}
    for season in seasons:
        reg = int(info[season]["reg_season_weeks"])
        teams = int(info[season]["playoff_teams"])
        games = sb_get(f"weekly_matchups?select=week,manager_a,score_a,manager_b,score_b"
                       f"&season_year=eq.{season}&is_playoff=eq.false&week=lte.{reg}")
        if not games:
            log(f"  {season}: no games – skipped")
            continue
        proj = {(int(r["week"]), r["manager_id"]): float(r["proj"])
                for r in sb_get(f"v_matchup_projections?select=week,manager_id,proj"
                                f"&season_year=eq.{season}&complete=eq.true&is_playoff=eq.false")
                if r["proj"] is not None}
        names = sorted({g["manager_a"] for g in games} | {g["manager_b"] for g in games})
        by_week = defaultdict(list)
        for g in games:
            by_week[int(g["week"])].append(g)
        rows = []
        for k in range(0, reg):
            rec = {m: [0, 0, 0, 0.0] for m in names}
            played = {m: [] for m in names}
            for w in range(1, k + 1):
                for g in by_week[w]:
                    a, b, sa, sb_ = g["manager_a"], g["manager_b"], float(g["score_a"]), float(g["score_b"])
                    rec[a][3] += sa; rec[b][3] += sb_
                    played[a].append(sa); played[b].append(sb_)
                    if sa > sb_: rec[a][0] += 1; rec[b][1] += 1
                    elif sb_ > sa: rec[b][0] += 1; rec[a][1] += 1
                    else: rec[a][2] += 1; rec[b][2] += 1
            record = {m: tuple(v) for m, v in rec.items()}
            remaining = [(w, g["manager_a"], g["manager_b"]) for w in range(k + 1, reg + 1) for g in by_week[w]]
            mean, sd, _ = team_params(played)
            next_proj = {key: v for key, v in proj.items() if key[0] == k + 1}
            mu = expected_scores(remaining, mean, next_proj)
            h2h = None
            if season <= ESPN_LAST_SEASON:
                ix = {m: i for i, m in enumerate(names)}
                h2h = np.zeros((len(names), len(names)))
                for w in range(1, k + 1):
                    for g in by_week[w]:
                        a, b, sa, sb_ = g["manager_a"], g["manager_b"], float(g["score_a"]), float(g["score_b"])
                        if sa > sb_: h2h[ix[a], ix[b]] += 1
                        elif sb_ > sa: h2h[ix[b], ix[a]] += 1
            res = simulate(names, record, remaining, mu, sd, teams, sims=HISTORY_SIMS, h2h=h2h)
            rows += odds_rows(season, k, "history", names, record, res, HISTORY_SIMS)
        sb_delete("playoff_odds", {"season_year": season})
        sb_insert("playoff_odds", rows)
        log(f"  {season}: playoff odds after weeks 0-{reg - 1} ({len(rows)} rows)")


def sync_draft(season, league_id, managers, players, espn, nfl_players):
    """draft_picks with season-to-date values (see draft_grades.py)."""
    drafts = [d for d in sleeper(f"league/{league_id}/drafts") or [] if d.get("status") == "complete"]
    if not drafts:
        log("  no completed draft yet")
        return
    picks = sleeper(f"draft/{drafts[0]['draft_id']}/picks") or []
    rows = draft_rows(season, picks, managers, players, espn, nfl_players, log=log)
    sb_upsert("draft_picks", rows, "season_year,overall_pick")
    log(f"  draft_picks: {len(rows)} rows")


def draft_positions(league_id: str, managers: dict[int, str]) -> dict[str, int]:
    drafts = sleeper(f"league/{league_id}/drafts") or []
    if not drafts:
        return {}
    slot_to_roster = drafts[0].get("slot_to_roster_id") or {}
    return {managers[int(rid)]: int(slot) for slot, rid in slot_to_roster.items() if rid}


if __name__ == "__main__":
    try:
        main()
    except requests.HTTPError as e:
        sys.exit(f"HTTP error: {e}")
