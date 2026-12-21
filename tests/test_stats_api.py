"""Real-stats blocks: BSD soccer form/standings, ESPN NBA standings."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from soccer_signal_pipeline import stats_api


def test_soccer_block_from_bsd(monkeypatch):
    event = {"home_team_id": 1, "away_team_id": 2, "league_id": 9}
    monkeypatch.setattr(stats_api, "bsd_find_event", lambda h, a, d: event)
    form = {"overall": {"matches": 10, "won": 6, "drawn": 2, "lost": 2,
                        "goals_for": 20, "goals_against": 10, "form": "WWDLW",
                        "points_per_match": 2.0,
                        "stats": {"expected_goals": {"average": 1.8}}},
            "home": {"matches": 5, "won": 4, "drawn": 1, "lost": 0,
                     "points_per_match": 2.6},
            "away": {"matches": 5, "won": 2, "drawn": 1, "lost": 2,
                     "points_per_match": 1.4}}
    standings = {"standings": [
        {"team_id": 1, "position": 3, "played": 20, "won": 12, "drawn": 4,
         "lost": 4, "pts": 40, "gf": 38, "ga": 20, "form": "WWDLW",
         "xgf": 36.0, "xga": 22.0},
        {"team_id": 2, "position": 15, "played": 20, "won": 5, "drawn": 5,
         "lost": 10, "pts": 20, "gf": 18, "ga": 34, "form": "LLDLL",
         "xgf": 20.0, "xga": 32.0}]}
    monkeypatch.setattr(
        stats_api, "_cached_json",
        lambda name, ttl, fetch: form if "form" in name else standings)
    block, meta = stats_api.soccer_stats_block("Alpha", "Beta", "alp-bet-2026-12-21")
    assert meta["matched"] is True and meta["source"] == "bsd"
    assert "6W-2D-2L" in block and "xG 1.80/match" in block
    assert "league position 3" in block and "season xGF 1.80/match" in block


def test_soccer_no_match_is_no_data(monkeypatch):
    monkeypatch.setattr(stats_api, "bsd_find_event", lambda h, a, d: None)
    block, meta = stats_api.soccer_stats_block("Alpha", "Beta", "alp-bet-2026-12-21")
    assert meta["matched"] is False
    assert "estimates only" in block


def test_nba_block_from_espn(monkeypatch):
    def entry(name, conf):
        stats = [{"name": k, "displayValue": v} for k, v in {
            "playoffSeed": "3", "overall": "20-10", "Home": "12-3",
            "Road": "8-7", "Last Ten Games": "7-3", "streak": "W2",
            "avgPointsFor": "115.0", "avgPointsAgainst": "110.0",
            "differential": "5.0"}.items()]
        return {"team": {"displayName": name}, "stats": stats, "_conference": conf}
    payload = {"children": [
        {"name": "Eastern Conference",
         "standings": {"entries": [entry("Boston Celtics", "Eastern")]}},
        {"name": "Western Conference",
         "standings": {"entries": [entry("Denver Nuggets", "Western")]}}]}
    # entries already carry _conference via _espn_entries; strip for realism
    for conf in payload["children"]:
        for e in conf["standings"]["entries"]:
            e.pop("_conference")
    monkeypatch.setattr(stats_api, "_cached_json", lambda name, ttl, fetch: payload)
    block, meta = stats_api.nba_stats_block("Boston Celtics", "Denver Nuggets")
    assert meta["matched"] is True and meta["source"] == "espn_standings"
    assert "record 20-10" in block and "115.0 pts/game" in block
