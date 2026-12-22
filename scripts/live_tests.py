"""Run with poetry run python -m scripts.live_tests or select sections with -k stats."""

import sys
import time
from unittest.mock import patch

import pytest

from nhlpy.http_client import HttpClient, RateLimitExceededException
from nhlpy.api.query.builder import QueryBuilder, QueryContext
from nhlpy.nhl_client import NHLClient
from nhlpy.api.query.filters.draft import DraftQuery
from nhlpy.api.query.filters.franchise import FranchiseQuery
from nhlpy.api.query.filters.season import SeasonQuery
from nhlpy.api.query.filters.game_type import GameTypeQuery
from nhlpy.api.query.filters.position import PositionQuery, PositionTypes

REQUEST_INTERVAL = 0.5
SECTION_PAUSE = 2.0


@pytest.fixture(scope="module", autouse=True)
def pace_requests():
    # Helpers may make several requests, even when called only once.
    original_get = HttpClient.get
    next_start = 0.0

    def paced_get(self, *args, **kwargs):
        nonlocal next_start
        delay = next_start - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        next_start = time.monotonic() + REQUEST_INTERVAL
        try:
            return original_get(self, *args, **kwargs)
        except RateLimitExceededException as exc:
            pytest.exit(f"NHL rate limit reached: {exc}", returncode=1)

    with patch.object(HttpClient, "get", paced_get):
        yield


@pytest.fixture
def client(request):
    if request.session.testscollected and request.node is not request.session.items[0]:
        time.sleep(SECTION_PAUSE)
    return NHLClient()


def test_stats_filters(client):
    filters = [
        GameTypeQuery(game_type="2"),
        DraftQuery(year="2020", draft_round="2"),
        SeasonQuery(season_start="20202021", season_end="20232024"),
        PositionQuery(position=PositionTypes.ALL_FORWARDS),
    ]

    query_builder = QueryBuilder()
    query_context: QueryContext = query_builder.build(filters=filters)

    data = client.stats.skater_stats_with_query_context(
        report_type="summary", query_context=query_context, aggregate=True
    )
    assert data["data"]
    assert all(row["positionCode"] in {"L", "R", "C"} for row in data["data"])

    # The regular-season default must match the simple summary for the same franchise.
    season_filters = [SeasonQuery("20232024", "20232024"), FranchiseQuery("10")]
    regular = client.stats.skater_stats_with_query_context(query_builder.build(season_filters), "summary")
    assert regular["data"]
    assert regular["data"] == client.stats.skater_stats_summary(
        franchise_id=10, start_season="20232024", end_season="20232024"
    )
    playoffs = client.stats.skater_stats_with_query_context(
        query_builder.build([*season_filters, GameTypeQuery("3")]), "summary"
    )
    assert playoffs["data"]
    assert max(row["gamesPlayed"] for row in playoffs["data"]) <= 28
    assert max(row["gamesPlayed"] for row in regular["data"]) > 28


def test_stats(client):
    assert client.stats.gametypes_per_season_directory_by_team(team_abbr="TOR")
    assert client.stats.player_career_stats(player_id="8478402")["careerTotals"]
    assert client.stats.player_game_log(player_id="8478402", season_id="20242025", game_type="2")
    assert client.stats.team_summary(start_season="20202021", end_season="20212022", game_type_id=2)
    assert client.stats.team_summary(start_season="20202021", end_season="20212022")
    assert client.stats.skater_stats_summary(start_season="20232024", end_season="20232024")
    assert client.stats.goalie_stats_summary(start_season="20242025", stats_type="summary")


def test_schedule(client):
    assert client.schedule.daily_schedule(date="2025-10-13")["numberOfGames"] >= 0
    assert client.schedule.weekly_schedule(date="2025-10-13")["gameWeek"]
    assert isinstance(client.schedule.team_monthly_schedule(team_abbr="BUF"), list)
    assert client.schedule.team_monthly_schedule(team_abbr="BUF", month="2021-01")
    assert isinstance(client.schedule.team_weekly_schedule(team_abbr="BUF"), list)
    assert client.schedule.team_weekly_schedule(team_abbr="BUF", date="2024-01-01")
    assert client.schedule.team_season_schedule(team_abbr="BUF", season="20212022")["games"]
    assert client.schedule.calendar_schedule(date="2023-11-23")
    assert client.schedule.daily_schedule("2025-03-19")["numberOfGames"] >= 0


def test_standings(client):
    assert client.standings.league_standings()["standings"]
    assert client.standings.league_standings(date="2021-01-13")["standings"]
    assert client.standings.league_standings(season="20222023")["standings"]
    assert client.standings.season_standing_manifest()


def test_teams(client):
    assert client.teams.teams()
    assert client.teams.team_roster(team_abbr="BUF", season="20232024")["forwards"]
    assert client.teams.franchises()
    assert client.teams.club_stats(team_abbr="EDM", season="20242025", game_type=2)["skaters"]


def test_game_center(client):
    assert client.game_center.boxscore(game_id="2025020089")
    assert client.game_center.play_by_play(game_id="2023020280")["plays"]
    assert client.game_center.match_up(game_id="2025020089")
    assert isinstance(client.game_center.daily_scores()["games"], list)
    assert client.game_center.shift_chart_data(game_id="2024030416")["data"]
    assert client.game_center.season_series_matchup(game_id="2024030416")
    assert client.game_center.game_story(game_id="2024030416")
    assert client.game_center.season_series_matchup(game_id="2023020280")
    assert client.game_center.play_by_play(game_id="2024020895")["plays"]


def test_misc(client):
    assert client.misc.glossary()
    assert client.misc.config()
    assert client.misc.countries()
    assert client.misc.season_specific_rules_and_info()
    assert client.misc.draft_year_and_rounds()


def test_records(client):
    assert client.records.franchises()
    assert client.records.franchise_detail(team_id=7)
    assert client.records.franchise_totals(game_type_id=2, sort="wins")
    assert client.records.franchise_team_totals(franchise_id=27, game_type_id=2)
    assert client.records.franchise_season_results(franchise_id=19, game_type_id=2, sort="seasonId", limit=5)
    assert client.records.franchise_playoff_appearances(franchise_id=1)
    assert client.records.attendance(season_id=20232024)
    assert client.records.venues(country_code="CAN")
    assert client.records.draft(draft_year=2024, round_number=1, sort=[("overallPickNumber", "ASC")])
    assert client.records.draft(draft_year=2024, team_abbr="BUF")
    assert client.records.draft_by_team(team_id=7)
    assert client.records.draft_lottery_odds(draft_year=2024)
    assert client.records.query("goalie-shutout-streak", limit=10)["data"]
    assert client.records.query(
        "skater-career-scoring-regular-season", cayenne_exp="franchiseId=7", sort="points", limit=10
    )["data"]
    assert client.records.query("draft", cayenne_exp="draftYear=2024", limit=50, start=50)["data"]
    assert client.records.query("yearly-playoff-series-details", cayenne_exp="season=20232024")["data"]


def test_players(client):
    assert client.players.player_bio(player_id="8478402")
    assert client.players.player_header(player_id="8478402")
    assert client.players.player_home(player_id="8478402")
    assert client.players.player_stats(player_id="8478402")
    assert client.players.player_game_log(player_id="8478402", season="20242025", game_type=2)


def test_edge_skater(client):
    assert client.edge.skater_skating_speed_top_10(position_group="defense", sort="max")
    assert client.edge.skater_shot_speed_top_10(position_group="all", sort="over-100")
    assert client.edge.skater_skating_distance_top_10(position_group="all", strength="pk", sort="per-60")
    assert client.edge.skater_zone_time_top_10(position_group="forwards", strength="es", sort="offensive")
    assert client.edge.skater_shot_location_top_10(position_group="all", category="goals", area="high")


def test_edge_goalie(client):
    assert client.edge.goalie_5v5_top_10(sort="save-pctg")
    assert client.edge.goalie_save_percentage_top_10(sort="pctg")
    assert client.edge.goalie_shot_location_top_10(category="save-pctg", area="high")


def test_edge_team(client):
    assert client.edge.team_skating_speed_top_10(position_group="all", sort="max")
    assert client.edge.team_shot_speed_top_10(position_group="all", sort="max")
    assert client.edge.team_skating_distance_top_10(position_group="all", strength="all", sort="total")
    assert client.edge.team_zone_time_top_10(strength="pp", sort="offensive", season="20242025")
    assert client.edge.team_shot_location_top_10(position_group="all", category="sog", area="all")
    assert client.edge.team_comparison(team_id="22", season="20242025", game_type=2)


def test_draft(client):
    assert client.draft.rankings(year="2025", category=1)
    assert client.draft.picks(year="2024", draft_round=1)
    assert client.draft.tracker(year="2025")


def test_media(client):
    assert client.misc.how_to_watch(game_id="2026020220")
    assert client.misc.tv_schedule(date="2025-01-07")
    assert client.misc.player_spotlight()
    assert client.misc.goal_replay(game_id="2024020641", event_id="121")


def test_game_goals(client):
    game = client.helpers.game_goals(game_id="2024020500")
    assert len(game["goals"]) == 4
    first = game["goals"][0]
    assert first["event_id"] == 152
    assert first["scorer"]["last_name"] == "Svechnikov"
    assert len(first["on_ice"]) == 11

    without_shifts = client.helpers.game_goals(game_id="2024020500", include_on_ice=False)
    assert len(without_shifts["goals"]) == len(game["goals"])
    assert all(goal["on_ice"] is None for goal in without_shifts["goals"])

    # Minnesota pulled its goalie. The shootout attempt is excluded.
    goals = client.helpers.game_goals(game_id="2024020454")["goals"]
    assert len(goals) == 8
    last = goals[-1]
    assert last["team_abbr"] == "MIN"
    assert last["situation_code"] == "0651"
    assert [player["team_abbr"] for player in last["on_ice"] if player["position"] == "G"] == ["UTA"]

    older_goals = client.helpers.game_goals(game_id="2022020500")["goals"]
    assert older_goals
    assert all(goal["ppt_replay_url"] is None for goal in older_goals)
    with pytest.raises(ValueError, match="Invalid game_id"):
        client.helpers.game_goals(game_id="abc")


def test_goal_replay(client):
    replay = NHLClient(follow_redirects=False).misc.goal_replay(game_id="2024020500", event_id="152")
    assert replay["goal"]["lastName"]["default"] == "Svechnikov"
    assert replay["goal"]["strength"] == "pp"
    assert "goal" not in client.misc.goal_replay(game_id="2024020500", event_id="1")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", *sys.argv[1:]]))
