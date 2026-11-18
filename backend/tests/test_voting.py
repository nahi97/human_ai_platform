from app.voting import decide, tally


def test_tally_counts_and_abstentions():
    assert tally({"A": "B", "B": "B", "C": None}) == {"A": 0, "B": 2, "C": 0}
    assert tally({}) == {"A": 0, "B": 0, "C": 0}
    assert tally({"A": "Z"}) == {"A": 0, "B": 0, "C": 0}


def test_clear_winner():
    r = decide([{"A": 0, "B": 0, "C": 3}, {"A": 2, "B": 1, "C": 0}], seed="s")
    assert r == {"decision_maker": "A", "rule": "most_votes", "tied": []}


def test_tie_broken_by_earlier_rounds():
    r = decide([{"A": 0, "B": 2, "C": 1}, {"A": 1, "B": 1, "C": 1}], seed="s")
    assert r["decision_maker"] == "B" and r["rule"] == "earlier_rounds"
    assert r["tied"] == ["A", "B", "C"]


def test_earlier_rounds_only_count_tied_players():
    # C had most earlier votes but is not tied in the final round
    r = decide([{"A": 1, "B": 0, "C": 2}, {"A": 1, "B": 1, "C": 0}], seed="s")
    assert r["decision_maker"] == "A" and r["rule"] == "earlier_rounds" and r["tied"] == ["A", "B"]


def test_random_draw_is_reproducible_per_session():
    t = [{"A": 1, "B": 1, "C": 1}, {"A": 1, "B": 1, "C": 1}]
    first = decide(t, seed="session-123")
    assert first["rule"] == "random_draw"
    assert all(decide(t, seed="session-123") == first for _ in range(20))
    winners = {decide(t, seed=f"s{i}")["decision_maker"] for i in range(50)}
    assert winners == {"A", "B", "C"}


def test_everyone_abstains():
    r = decide([{"A": 0, "B": 0, "C": 0}, {"A": 0, "B": 0, "C": 0}], seed="x")
    assert r["rule"] == "random_draw" and r["decision_maker"] in "ABC"
