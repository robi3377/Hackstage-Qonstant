import random

import pytest

from app import config, demo, matcher
from app.matcher import ArmStats, Candidate


def ch_tokens(zone, song, section, sponsor=None):
    return matcher.challenge_tokens(zone=zone, song=song, section=section, sponsor=sponsor,
                                    encore=song == "Afterglow")


def test_tfidf_matches_challenges_to_what_a_fan_filmed():
    fan = matcher.fan_tokens("Back-Left", [{"song": "Glass Tide", "section": "chorus 1"},
                                           {"song": "Glass Tide", "section": "final chorus"},
                                           {"song": "Neon Ferry", "section": "verse 1", "sponsors": ["Zentrix Energy"]}])
    glass = ch_tokens("Back-Left", "Glass Tide", "chorus 2")
    afterglow = ch_tokens("Back-Left", "Afterglow", "bridge")
    zentrix = ch_tokens(None, "Afterglow", "final chorus", sponsor="Zentrix Energy")
    tfidf = matcher.TfIdf([glass, afterglow, zentrix, fan])
    v = tfidf.vector(fan)
    assert sum(x * x for x in v.values()) == pytest.approx(1.0)                      # L2-normalized
    rel = {name: matcher.cosine(v, tfidf.vector(t)) for name, t in
           (("glass", glass), ("afterglow", afterglow), ("zentrix", zentrix))}
    assert rel["glass"] > rel["afterglow"] > 0                                       # same zone; filmed that song
    assert rel["zentrix"] > 0                                                        # caught that sponsor on camera
    assert matcher.cosine(v, {}) == 0
    reasons = matcher.explain(fan, glass, {"zone:back-left": "Back-Left", "song:glass-tide": "Glass Tide"})
    assert reasons == ["you're in Back-Left", "you filmed Glass Tide", "you film choruses"]
    assert matcher.explain(fan, zentrix) == ["you film choruses", "you caught zentrix energy on camera"]


def test_bandit_update_moves_the_posterior():
    s = ArmStats()
    prior = matcher.posterior(s).expected_rate()
    assert prior == pytest.approx(0.25)                                              # Beta(2,2) x Beta(2,2)
    for outcome in ("shown", "accepted", "completed") * 4:
        matcher.record(s, outcome)
    assert (s.shown, s.accepted, s.completed) == (4, 4, 4)
    good = matcher.posterior(s).expected_rate()
    bad = ArmStats()
    for outcome in ("shown", "ignored") * 4 + ("shown", "accepted", "dropped"):
        matcher.record(bad, outcome)
    assert good > prior > matcher.posterior(bad).expected_rate()
    with pytest.raises(ValueError):
        matcher.record(s, "liked")


def test_thompson_sampling_learns_to_prefer_the_challenge_fans_film():
    rng = random.Random(1)
    a = Candidate("a", ch_tokens("Stands", "Glass Tide", "chorus 1"), 0.6, "Glass Tide|chorus")
    b = Candidate("b", ch_tokens("Stands", "Low Orbit Love", "chorus 1"), 0.6, "Low Orbit Love|chorus")
    fan = matcher.fan_tokens("Stands", [])
    tfidf = matcher.TfIdf([a.tokens, b.tokens, fan])
    v = tfidf.vector(fan)

    def share_first(stats):
        return sum(matcher.rank(v, [a, b], stats, tfidf, rng)[0].candidate.id == "a" for _ in range(400)) / 400

    assert 0.35 < share_first({}) < 0.65                                             # nothing learned: explores both
    good, poor = ArmStats(), ArmStats()
    for _ in range(12):
        for o in ("shown", "accepted", "completed"):
            matcher.record(good, o)
        for o in ("shown", "ignored"):
            matcher.record(poor, o)
    assert share_first({"a": good, "b": poor}) > 0.9
    assert share_first({"a": poor, "b": good}) < 0.1
    ranked = matcher.rank(v, [a, b], {"a": good, "b": poor}, tfidf, rng, policy="random")
    assert {s.candidate.id for s in ranked} == {"a", "b"} and all(s.sampled_rate is None for s in ranked)


def test_a_new_challenge_borrows_what_its_family_taught():
    ignored = ArmStats(shown=10, ignored=10)
    fresh = matcher.posterior(ArmStats(), family=ignored).expected_rate()
    assert fresh < matcher.posterior(ArmStats()).expected_rate()                    # its family is ignored
    own = ArmStats(shown=2, accepted=2, completed=2)
    family = own.add(ignored)                                                        # the family includes the arm
    assert matcher.posterior(own, family).expected_rate() < matcher.posterior(own).expected_rate()
    overall = ArmStats(shown=50, accepted=40, completed=36, ignored=10, dropped=4)  # empirical-Bayes prior
    assert matcher.posterior(ArmStats(), overall=overall).expected_rate() > 0.5
    fams = matcher.family_stats([Candidate(1, (), 0.5, "x"), Candidate(2, (), 0.5, "x")],
                                {1: ArmStats(shown=3), 2: ArmStats(shown=4)})
    assert fams["x"].shown == 7 and fams[matcher.OVERALL].shown == 7


@pytest.mark.parametrize("offers, open_taken, cap_left, slots", [
    (0, 0, 500, 3), (2, 0, 100, 1), (3, 0, 100, 0), (0, 1, 100, 3),
    (0, matcher.MAX_OPEN, 100, 0),            # enough challenges taken
    (0, 0, 0, 0),                             # the ticket has its 500 points
])
def test_caps(offers, open_taken, cap_left, slots):
    assert matcher.offer_slots(offers, open_taken, cap_left) == slots


def test_simulated_fans_follow_their_tastes():
    fan = matcher.SimFan("f", "Stands", ("Afterglow",), eagerness=0.5, skill=0.8)
    loved = matcher.SimChallenge("x", "Stands", "Afterglow", "chorus 1", None, 0.8, appeal=1.0, feasibility=0.9)
    other = matcher.SimChallenge("y", "Stands", "Neon Ferry", "chorus 1", None, 0.8, appeal=1.0, feasibility=0.9)
    assert matcher.accept_probability(fan, loved) > 2 * matcher.accept_probability(fan, other)
    assert matcher.complete_probability(fan, loved) == pytest.approx(0.72)
    assert matcher.hidden_traits("k", "Afterglow", "chorus 1") == matcher.hidden_traits("k", "Afterglow", "chorus 1")


def test_bandit_closes_more_gaps_than_random_in_the_simulation():
    fans, chs = demo.sim_fans(), demo.sim_challenges()
    assert len(fans) == config.SIMULATED_FAN_COUNT - 1                              # the held fan never counts
    assert len(chs) == 20 * len(config.ZONES)
    res = matcher.compare(fans, chs, rounds=10, runs=16, policies=("thompson", "random"))
    ts, rnd = res["policies"]["thompson"]["mean"], res["policies"]["random"]["mean"]
    assert len(ts) == len(rnd) == 10 and ts == sorted(ts)                           # cumulative
    assert sum(ts) > sum(rnd) * 1.05                                                # more gaps closed, sooner
    assert all(t >= r for t, r in zip(ts[1:8], rnd[1:8]))
    again = matcher.compare(fans, chs, rounds=10, runs=16, policies=("thompson",))
    assert again["policies"]["thompson"]["mean"] == ts                              # deterministic
