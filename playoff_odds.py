"""Playoff odds for the running season (Monte Carlo).

Every remaining regular-season week is played many times. A team's score in a
week is drawn from a normal distribution around its expected score:

    expected = a * projection + (1 - a) * season average
      projection      Sleeper's player projections for that week, best possible
                      lineup from the current roster (byes and injuries project
                      to 0, so they are in here)
      season average  the team's actual points per game so far, pulled towards
                      the league average while there are few games
      a               PROJ_WEIGHT_NEXT for the next week, PROJ_WEIGHT_LATER after
                      that (rosters change, so far-off projections count less)
    spread = the team's week-to-week standard deviation, pulled towards the
             league's while there are few games

The table is sorted like the real one: wins, then points for. The top
`playoff_teams` make the playoffs. Weeks before the current one have no stored
projections, so their odds are computed from season averages only (model
"averages") to give the trend over the season.
"""

from __future__ import annotations

import math

import numpy as np

SIMS = 20000
PROJ_WEIGHT_NEXT = 0.65
PROJ_WEIGHT_LATER = 0.5
PRIOR_GAMES_MEAN = 3     # how many league-average games a team's average starts from
PRIOR_GAMES_SD = 6       # same for the spread
MIN_SD = 15.0


def team_params(played: dict[str, list[float]]) -> tuple[dict[str, float], dict[str, float], float]:
    """Shrunk mean and spread per team from the scores played so far."""
    all_scores = [s for v in played.values() for s in v]
    league_mean = float(np.mean(all_scores)) if all_scores else 110.0
    resid = [s - np.mean(v) for v in played.values() if len(v) > 1 for s in v]
    league_sd = max(MIN_SD, float(np.std(resid, ddof=1))) if len(resid) > 2 else 25.0
    mean, sd = {}, {}
    for m, v in played.items():
        n = len(v)
        mean[m] = (sum(v) + PRIOR_GAMES_MEAN * league_mean) / (n + PRIOR_GAMES_MEAN)
        var = float(np.var(v, ddof=1)) if n > 1 else league_sd ** 2
        sd[m] = max(MIN_SD, math.sqrt((n * var + PRIOR_GAMES_SD * league_sd ** 2) / (n + PRIOR_GAMES_SD)))
    return mean, sd, league_mean


def expected_scores(remaining: list[tuple[int, str, str]], mean: dict[str, float],
                    proj: dict[tuple[int, str], float] | None) -> dict[tuple[int, str], float]:
    """Expected score per (week, manager) for the remaining games."""
    first = min((w for w, _, _ in remaining), default=None)
    out = {}
    for w, a, b in remaining:
        for m in (a, b):
            p = (proj or {}).get((w, m))
            if p is None or p <= 0:
                out[(w, m)] = mean[m]
            else:
                k = PROJ_WEIGHT_NEXT if w == first else PROJ_WEIGHT_LATER
                out[(w, m)] = k * p + (1 - k) * mean[m]
    return out


def win_probability(mu_a: float, sd_a: float, mu_b: float, sd_b: float) -> float:
    z = (mu_a - mu_b) / math.sqrt(sd_a ** 2 + sd_b ** 2)
    return 0.5 * math.erfc(-z / math.sqrt(2))


def simulate(managers: list[str], record: dict[str, tuple[int, int, int, float]],
             remaining: list[tuple[int, str, str]], mu: dict[tuple[int, str], float],
             sd: dict[str, float], playoff_teams: int, sims: int = SIMS, seed: int = 7,
             with_scenarios: bool = False, h2h: np.ndarray | None = None) -> dict[str, dict]:
    """Play the remaining weeks `sims` times. `record` is (wins, losses, ties, points for).

    `h2h` (wins of i against j in the games played so far, in `managers` order) switches the
    tiebreak to the one ESPN used until 2021: head-to-head record among the teams tied on wins,
    then points for. Without it ties go by points for (Sleeper)."""
    rng = np.random.default_rng(seed)
    idx = {m: i for i, m in enumerate(managers)}
    t = len(managers)
    wins = np.tile(np.array([record[m][0] for m in managers], float), (sims, 1))
    pf = np.tile(np.array([record[m][3] for m in managers], float), (sims, 1))
    added = np.zeros((sims, t))
    weeks = sorted({w for w, _, _ in remaining})
    next_result = {}  # manager -> bool array: won the next game
    game_won = []     # per remaining game: bool array, the first-named team won
    game_idx = []     # per remaining game: (index a, index b)
    for w in weeks:
        for _, a, b in [g for g in remaining if g[0] == w]:
            ia, ib = idx[a], idx[b]
            sa = rng.normal(mu[(w, a)], sd[a], sims)
            sb = rng.normal(mu[(w, b)], sd[b], sims)
            a_won = sa > sb
            wins[:, ia] += a_won
            wins[:, ib] += ~a_won
            added[:, ia] += a_won
            added[:, ib] += ~a_won
            pf[:, ia] += sa
            pf[:, ib] += sb
            game_won.append(a_won)
            game_idx.append((ia, ib))
            if w == weeks[0]:
                next_result[a], next_result[b] = a_won, ~a_won
    # Rank: wins first, points for second (points for are far below 1e6)
    key = wins * 1e6 + pf
    if h2h is not None:
        key = key + _h2h_bonus(wins, h2h, game_idx, game_won)
    order = np.argsort(-key, axis=1)
    rank = np.empty_like(order)
    rank[np.arange(sims)[:, None], order] = np.arange(t)
    made = rank < playoff_teams

    out = {}
    left = {m: sum(1 for _, a, b in remaining if m in (a, b)) for m in managers}
    for m in managers:
        i = idx[m]
        r = rank[:, i]
        res = {
            "playoff_pct": float(made[:, i].mean()),
            "seed_pct": [round(float((r == k).mean()), 4) for k in range(t)],
            "last_pct": float((r == t - 1).mean()),
            "proj_wins": float(wins[:, i].mean()),
            "proj_pf": float(pf[:, i].mean()),
            "games_left": left[m],
        }
        if m in next_result:
            won = next_result[m]
            res["odds_if_win"] = float(made[won, i].mean()) if won.any() else None
            res["odds_if_loss"] = float(made[~won, i].mean()) if (~won).any() else None
        else:
            res["odds_if_win"] = res["odds_if_loss"] = None
        by_wins = {}
        for k in range(left[m] + 1):
            sel = added[:, i] == k
            if sel.any():
                by_wins[str(k)] = [round(float(sel.mean()), 4), round(float(made[sel, i].mean()), 4)]
        res["odds_by_wins"] = by_wins
        out[m] = res
    if with_scenarios:
        base_pf = np.array([record[m][3] for m in managers], float)
        exact = exact_paths(managers, record, remaining, playoff_teams,
                            game_won, pf - base_pf, made) if remaining else {}
        for m, sc in scenarios(managers, made, added, left).items():
            if m in exact:
                sc["exact"] = exact[m]
            out[m]["scenarios"] = sc
    return out


def _h2h_bonus(wins: np.ndarray, h2h: np.ndarray, game_idx, game_won) -> np.ndarray:
    """Per simulation and team: head-to-head win share against the other teams on the same wins,
    scaled to sit between wins (1e6) and points for (< 1e5)."""
    sims, t = wins.shape
    bonus = np.zeros((sims, t))
    for s_ in range(sims):
        hw = h2h.copy()
        for (ia, ib), won in zip(game_idx, game_won):
            if won[s_]:
                hw[ia, ib] += 1
            else:
                hw[ib, ia] += 1
        w = wins[s_]
        for i in range(t):
            same = (w == w[i])
            same[i] = False
            if not same.any():
                continue
            g_w = hw[i, same].sum()
            g_n = g_w + hw[same, i].sum()
            bonus[s_, i] = (g_w / g_n if g_n else 0.5) * 5e5
    return bonus


SURE = 0.99           # "sicher drin" / "raus" at 99 % / 1 %
COND = 0.95           # a rival condition counts when it lifts the odds to at least this
MIN_SIMS = 40         # ignore slices of the simulation smaller than this


def scenarios(managers: list[str], made: np.ndarray, added: np.ndarray, left: dict[str, int]) -> dict[str, dict]:
    """Paths to the playoffs per manager, read off the simulation.

    For every number of remaining games a manager wins (0..games left): the chance, and when it is
    neither sure nor gone, the least demanding rival results that settle it ("Ritz wins at most 1 of
    his 3 games", alone or two rivals together), plus the rival result that would knock them out.
    `rivals` holds the two rivals whose results matter most as a grid: own wins x rival wins ->
    [chance, share of simulations] (chance null where too few simulations land).
    """
    idx = {m: i for i, m in enumerate(managers)}
    race = {m: float(made[:, idx[m]].mean()) for m in managers}
    out = {}
    for m in managers:
        i, n = idx[m], left[m]
        # Only rivals still in the race are named; a team that is in or out either way is no condition
        others = [r for r in managers if r != m and left[r] > 0 and 0.005 < race[r] < 0.995]
        rows = []
        for a in range(n + 1):
            sel = added[:, i] == a
            cnt = int(sel.sum())
            if cnt < MIN_SIMS:
                rows.append({"wins": a, "share": round(cnt / len(sel), 4), "pct": None, "status": "rare"})
                continue
            p = float(made[sel, i].mean())
            row = {"wins": a, "share": round(cnt / len(sel), 4), "pct": round(p, 4)}
            if p >= SURE:
                row["status"] = "in"
            elif p <= 1 - SURE:
                row["status"] = "out"
            else:
                row["status"] = "open"
                singles = []  # (rival, max wins, chance, share of this row, mask)
                for r in others:
                    for b in range(left[r]):
                        s2 = sel & (added[:, idx[r]] <= b)
                        c2 = int(s2.sum())
                        if c2 >= MIN_SIMS:
                            singles.append((r, b, float(made[s2, i].mean()), c2 / cnt, s2))
                pairs = []
                for x in range(len(singles)):
                    for y in range(x + 1, len(singles)):
                        r1, b1, _, _, m1 = singles[x]
                        r2, b2, _, _, m2 = singles[y]
                        if r1 == r2:
                            continue
                        both = m1 & m2
                        c3 = int(both.sum())
                        if c3 >= MIN_SIMS:
                            pairs.append(([(r1, b1), (r2, b2)], float(made[both, i].mean()), c3 / cnt))
                # Prefer what makes it sure, then what makes it very likely; one rival before two
                pick = None
                for level in (SURE, COND):
                    one = [([(r, b)], q, sh) for r, b, q, sh, _ in singles if q >= level and q - p >= 0.03]
                    two = [c for c in pairs if c[1] >= level and c[1] - p >= 0.03]
                    for cands in (one, two):
                        if cands:
                            pick = max(cands, key=lambda c: (c[2], c[1]))
                            break
                    if pick:
                        break
                if pick:
                    row["needs"] = [{"rival": r, "max_wins": b, "games": left[r]} for r, b in pick[0]]
                    row["needs_pct"], row["needs_share"] = round(pick[1], 4), round(pick[2], 4)
                # What knocks them out: a rival winning at least this many
                danger = []
                for r in others:
                    for b in range(1, left[r] + 1):
                        s2 = sel & (added[:, idx[r]] >= b)
                        c2 = int(s2.sum())
                        if c2 >= MIN_SIMS:
                            q = float(made[s2, i].mean())
                            if q <= 1 - COND:
                                danger.append((c2, r, b, q))
                if danger:
                    c2, r, b, q = max(danger, key=lambda x: (-x[2], x[0]))
                    row["out_if"] = {"rival": r, "min_wins": b, "games": left[r], "pct": round(q, 4)}
            rows.append(row)

        # The rivals whose results move this manager's chance the most
        grids = []
        for r in others:
            j, k = idx[r], left[r]
            grid, impact = [], 0.0
            for a in range(n + 1):
                sel_a = added[:, i] == a
                line, ps = [], []
                for b in range(k + 1):
                    s2 = sel_a & (added[:, j] == b)
                    c2 = int(s2.sum())
                    pct = round(float(made[s2, i].mean()), 4) if c2 >= MIN_SIMS else None
                    line.append([pct, round(c2 / len(sel_a), 4)])
                    if pct is not None:
                        ps.append(pct)
                grid.append(line)
                if len(ps) > 1:
                    impact += float(sel_a.mean()) * (max(ps) - min(ps))
            grids.append((impact, {"rival": r, "games": k, "grid": grid}))
        grids.sort(key=lambda g: -g[0])
        out[m] = {"games": n, "rows": rows, "rivals": [g for imp, g in grids[:2] if imp > 0.01]}
    return out


def odds_rows(season: int, week: int, model: str, managers: list[str],
              record: dict[str, tuple[int, int, int, float]], result: dict[str, dict], sims: int) -> list[dict]:
    rows = []
    for m in managers:
        r = result[m]
        w, l, t, pf = record[m]
        rows.append({
            "season_year": season, "week": week, "manager_id": m, "model": model,
            "wins": w, "losses": l, "ties": t, "points_for": round(pf, 2),
            "playoff_pct": round(r["playoff_pct"], 4),
            "last_pct": round(r["last_pct"], 4),
            "seed_pct": r["seed_pct"],
            "proj_wins": round(r["proj_wins"], 2),
            "proj_pf": round(r["proj_pf"], 1),
            "games_left": r["games_left"],
            "odds_if_win": None if r["odds_if_win"] is None else round(r["odds_if_win"], 4),
            "odds_if_loss": None if r["odds_if_loss"] is None else round(r["odds_if_loss"], 4),
            "odds_by_wins": r["odds_by_wins"],
            "scenarios": r.get("scenarios"),
            "sims": sims,
        })
    return rows


EXACT_MAX_GAMES = 8   # 2^8 combinations of results; beyond that the paths are read off the simulation only
OUT_OF_REACH = 100.0  # a points gap this large per remaining week is not made up (well under 1 % of weeks)


def _outcome(m: str, wins: dict[str, float], pf: dict[str, float], playoff_teams: int,
             h2h_won: dict[str, bool] | None, reach: float):
    """Where `m` stands once every remaining game has a winner: in, out, or a points condition.

    The table is wins first, points for second. When `m` shares the cut-off line with other teams
    on the same wins, `m` is in when it out-scores at least `need` of them over the remaining weeks;
    against rival x that means m's remaining points minus x's > pf[x] - pf[m] (the gap).
    `h2h_won[x]` is set when the remaining games are one week and m plays x in it: a win then
    means m outscored x that week, a loss the opposite, which settles some conditions outright.
    A gap of `reach` points or more counts as settled either way."""
    order = sorted(wins, key=lambda t: -wins[t])
    v = wins[order[playoff_teams - 1]]
    above = [t for t in wins if wins[t] > v]
    group = [t for t in wins if wins[t] == v]
    if wins[m] > v:
        return ("in",)
    if wins[m] < v:
        return ("out",)
    slots = playoff_teams - len(above)
    if slots >= len(group):
        return ("in",)
    rivals = sorted(t for t in group if t != m)
    need = len(group) - slots          # m must out-score at least this many of the rivals
    open_rivals = []
    for x in rivals:
        gap = round(pf[x] - pf[m], 2)
        if gap <= -reach:
            need -= 1
            continue
        if gap >= reach:
            continue
        if h2h_won is not None and x in h2h_won:
            if h2h_won[x] and gap < 0:
                need -= 1
                continue
            if not h2h_won[x] and gap >= 0:
                continue
        open_rivals.append((x, gap))
    if need <= 0:
        return ("in",)
    if len(open_rivals) < need:
        return ("out",)
    return ("pts", need, tuple(open_rivals))


def _cover(points: dict[tuple, tuple]) -> dict[tuple, tuple]:
    """Fewest cubes (None = either result) that cover every combination with its outcome:
    prime implicants per outcome (Quine-McCluskey), then the largest first until all are covered."""
    out = {}
    for key in set(points.values()):
        mine = {p for p, k in points.items() if k == key}
        level, primes = set(mine), set()
        while level:
            nxt, used = set(), set()
            for c in level:
                for k in range(len(c)):
                    if c[k] is None:
                        continue
                    o = c[:k] + (1 - c[k],) + c[k + 1:]
                    if o in level:
                        nxt.add(c[:k] + (None,) + c[k + 1:])
                        used |= {c, o}
            primes |= level - used
            level = nxt
        left = set(mine)

        def covers(cube):
            return {p for p in left if all(x is None or x == y for x, y in zip(cube, p))}
        while left:
            best = max(primes, key=lambda c: (len(covers(c)), sum(x is None for x in c)))
            out[best] = key
            left -= covers(best)
    return out


def exact_paths(managers, record, remaining, playoff_teams, game_won, added_pts, made) -> dict[str, dict]:
    """Every combination of results of the remaining games, worked out exactly.

    For each manager: the games that matter to them, and a short table of results (a winner per
    game, or either) with what follows: in, out, or in when they out-score named rivals by a
    given margin over the remaining weeks. The share of simulations and the chance per line come
    from the simulation (`game_won`, `added_pts`, `made`). Only for few remaining games."""
    games = list(remaining)
    n = len(games)
    if n == 0 or n > EXACT_MAX_GAMES:
        return {}
    weeks = len({w for w, _, _ in games})
    one_week = weeks == 1
    base_w = {m: record[m][0] + 0.5 * record[m][2] for m in managers}
    pf = {m: record[m][3] for m in managers}
    combos = range(1 << n)

    def wins_of(c):
        w = dict(base_w)
        for j, (_, a, b) in enumerate(games):
            w[a if c >> j & 1 else b] += 1
        return w

    all_wins = [wins_of(c) for c in combos]
    sims = len(game_won[0])
    sim_combo = np.zeros(sims, dtype=np.int64)
    for j in range(n):
        sim_combo |= game_won[j].astype(np.int64) << j
    idx = {m: i for i, m in enumerate(managers)}

    out = {}
    for m in managers:
        i = idx[m]
        keys = []
        for c in combos:
            h2h = None
            if one_week:
                h2h = {}
                for j, (_, a, b) in enumerate(games):
                    if m == a: h2h[b] = bool(c >> j & 1)
                    elif m == b: h2h[a] = not (c >> j & 1)
            keys.append(_outcome(m, all_wins[c], pf, playoff_teams, h2h, OUT_OF_REACH * weeks))
        relevant = [j for j in range(n) if any(keys[c] != keys[c ^ (1 << j)] for c in combos)]
        # m's own games first, then by week
        relevant.sort(key=lambda j: (m not in games[j][1:], games[j][0], j))
        # Cubes over the relevant games: value per game 1 (first team wins), 0, or None (either)
        cubes = {}
        for c in combos:
            if any(c >> j & 1 for j in range(n) if j not in relevant):
                continue
            cubes[tuple(c >> j & 1 for j in relevant)] = keys[c]
        cubes = _cover(cubes)
        rows = []
        for cube, key in cubes.items():
            sel = np.ones(sims, dtype=bool)
            for k, j in enumerate(relevant):
                if cube[k] is not None:
                    sel &= ((sim_combo >> j) & 1) == cube[k]
            cnt = int(sel.sum())
            row = {
                "when": list(cube),
                "status": key[0],
                "share": round(cnt / sims, 4),
                "pct": round(float(made[sel, i].mean()), 4) if cnt else None,
            }
            if key[0] == "pts":
                row["need"] = key[1]
                row["beat"] = [{"rival": x, "gap": g} for x, g in key[2]]
            rows.append(row)
        rank = {"in": 0, "pts": 1, "out": 2}
        rows.sort(key=lambda r: (rank[r["status"]], -r["share"]))
        out[m] = {
            "weeks": weeks,
            "reach": OUT_OF_REACH * weeks,
            "games": [{"week": games[j][0], "a": games[j][1], "b": games[j][2]} for j in relevant],
            "rows": rows,
        }
    return out
