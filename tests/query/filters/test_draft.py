from nhlpy.api.query.filters.draft import DraftQuery


def test_draft_year_with_round():
    draft = DraftQuery(year="2020", draft_round="2")
    assert draft.to_query() == "draftRound=2 and draftYear=2020"


def test_draft_year_without_round():
    draft = DraftQuery(year="2020")
    assert draft.to_query() == "draftYear=2020"
