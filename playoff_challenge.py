"""Reference data for the Playoff-Challenge on the website.

Writes the NFL playoff games with kickoff times (nflverse schedule), the playoff teams
with seeds (nflverse standings) and the players of those teams (Sleeper) to Supabase,
then carries each user's lineup into the next round once its games are known.
Points are not stored here: the website reads them live from Sleeper.

Run:  SEASON=2026 python playoff_challenge.py   (SEASON defaults to the Sleeper NFL season)
"""
from __future__ import annotations

import csv
import io
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

from sync_supabase import DRY_RUN, log, sb_rpc, sb_upsert, sleeper

GAMES_CSV = "https://github.com/nflverse/nflverse-data/releases/download/schedules/games.csv"
STANDINGS_CSV = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/standings.csv"
ROUNDS = {"WC": 1, "DIV": 2, "CON": 3, "SB": 4}
POSITIONS = {"QB", "RB", "WR", "TE", "K", "DEF"}
# nflverse abbreviations that differ from Sleeper's
TEAM_FIX = {"LA": "LAR"}
EASTERN = ZoneInfo("America/New_York")


def team(abbr: str) -> str:
    return TEAM_FIX.get(abbr, abbr)


def read_csv(url: str) -> list[dict]:
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    return list(csv.DictReader(io.StringIO(r.text)))


def game_rows(season: int) -> list[dict]:
    rows = []
    for g in read_csv(GAMES_CSV):
        if g["season"] != str(season) or g["game_type"] not in ROUNDS or not g["gameday"]:
            continue
        kickoff = datetime.strptime(f"{g['gameday']} {g['gametime'] or '00:00'}", "%Y-%m-%d %H:%M").replace(tzinfo=EASTERN)
        home_score, away_score = g["home_score"], g["away_score"]
        rows.append({
            "game_id": g["game_id"], "season": season, "round": ROUNDS[g["game_type"]],
            "kickoff": kickoff.isoformat(), "home": team(g["home_team"]), "away": team(g["away_team"]),
            "home_score": int(home_score) if home_score else None,
            "away_score": int(away_score) if away_score else None,
            "final": bool(home_score and away_score),
        })
    return rows


def team_rows(season: int) -> list[dict]:
    return [{"season": season, "team": team(s["team"]), "conf": s["conf"], "seed": int(s["seed"])}
            for s in read_csv(STANDINGS_CSV) if s["season"] == str(season) and s["seed"]]


def player_rows(season: int, teams: set[str]) -> list[dict]:
    rows = []
    for pid, p in sleeper("players/nfl").items():
        pos, t = p.get("position"), p.get("team")
        if pos not in POSITIONS or t not in teams:
            continue
        if pos != "DEF" and not p.get("active"):
            continue
        name = p.get("full_name") or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip()
        rows.append({"season": season, "player_id": pid, "name": name, "position": pos, "team": t})
    return rows


def main():
    season = int(os.environ.get("SEASON") or sleeper("state/nfl")["season"])
    games = game_rows(season)
    if not games:
        log(f"Playoff-Challenge {season}: no playoff games scheduled yet")
        return
    teams = team_rows(season)
    playing = {g["home"] for g in games} | {g["away"] for g in games}
    # Standings only count once the playoff field is set; byes are the seeds without a first-round game
    if len(teams) < 14 or not playing <= {t["team"] for t in teams}:
        log(f"Playoff-Challenge {season}: standings not final yet ({len(teams)} seeded teams)")
        teams = []
    players = player_rows(season, playing | {t["team"] for t in teams})
    log(f"Playoff-Challenge {season}: {len(games)} games, {len(teams)} teams, {len(players)} players")
    sb_upsert("pc_games", games, "game_id")
    sb_upsert("pc_teams", teams, "season,team")
    sb_upsert("pc_players", players, "season,player_id")
    if not DRY_RUN:
        log(f"  carried {sb_rpc('pc_roll_forward', {'p_season': season})} lineup slots into the next round")


if __name__ == "__main__":
    main()
