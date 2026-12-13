"""Challenge Matcher algorithms (no database, no HTTP). challenges.py uses them for real fans,
demo.py for the live demo and for the bandit-vs-random simulation.

1. TF-IDF relevance. A challenge is a short document of tokens (zone, song, section kind,
   sponsor, encore). A fan is the same kind of document, built from what they filmed (the songs,
   sections and sponsors in their clips) plus their zone. Relevance = cosine similarity of the
   two TF-IDF vectors (IDF over the challenges and fans being matched).
2. Thompson sampling. Every challenge is an arm with two Beta posteriors:
   - "a fan shown it takes it":   accepted vs ignored (shown, then dismissed or left to lapse)
   - "a fan who took it films it": completed vs dropped
   Empirical Bayes: the prior is the rates seen over all challenges, worth PRIOR_STRENGTH
   observations. A gap challenge closes after one clip, so it never collects many observations
   itself; its posterior also borrows POOL_WEIGHT of the counts of its family (same song and
   section kind, e.g. every "Afterglow chorus"; or same sponsor). Each time a fan's offers are
   filled, one value is drawn from each posterior and multiplied: the sampled completion rate.
   Challenges fans ignore sink, ones they film rise, new ones get explored.
3. Score = sampled rate x (RELEVANCE_FLOOR + relevance) x (IMPORTANCE_FLOOR + importance), where
   importance is the gap's Show Pulse score. The fan sees the top ones.
4. Caps: at most MAX_OFFERS challenges shown at once, at most MAX_OPEN taken and not yet filmed,
   and no offers once the ticket has earned its 500 points (config.POINTS_CAP_PER_TICKET).
   Sponsored challenges also stop when their budget cannot pay another reward (challenges.py).
5. simulate(): simulated fans with hidden tastes, the same ranking and caps, "matcher" vs
   "random". This is the chart on the organizer dashboard, labeled simulated: it shows what the
   method does under stated assumptions, not measured results.
"""

from __future__ import annotations

import math
import random
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable

from . import config

MAX_OFFERS = 3            # challenges a fan sees at once
MAX_OPEN = 2              # challenges a fan has taken and not filmed yet
RELEVANCE_FLOOR = 0.25    # a challenge with no overlap with the fan's history can still be shown
IMPORTANCE_FLOOR = 0.5
POOL_WEIGHT = 0.5         # share of the family's counts a challenge's posterior borrows
PRIOR_STRENGTH = 4.0      # the all-challenges rates count as this many observations
ZONE_TOKENS = 3           # the fan's zone counts like this many filmed items
POLICIES = ("thompson", "relevance", "random")
POLICY_LABELS = {"thompson": "Matcher: TF-IDF + Thompson sampling", "relevance": "TF-IDF only (no learning)",
                 "random": "Random assignment"}


# ---------------------------------------------------------------------------
# Documents and TF-IDF
# ---------------------------------------------------------------------------
def _slug(text: str) -> str:
    return text.strip().lower().replace(" ", "-")


def challenge_tokens(*, zone: str | None, song: str | None, section: str | None, sponsor: str | None = None,
                     encore: bool = False) -> tuple[str, ...]:
    out = []
    if zone:
        out.append(f"zone:{_slug(zone)}")
    if song:
        out.append(f"song:{_slug(song)}")
    if section:
        out.append(f"section:{config.section_kind(section)}")
    if sponsor:
        out.append(f"sponsor:{_slug(sponsor)}")
    if encore:
        out.append("encore")
    return tuple(out)


def fan_tokens(zone: str | None, filmed: Iterable[dict]) -> tuple[str, ...]:
    """A fan's document: their zone, then per filmed clip its song, section kind, sponsors and encore.

    filmed: dicts with optional keys song, section, sponsors (names), encore.
    """
    out = [f"zone:{_slug(zone)}"] * ZONE_TOKENS if zone else []
    for f in filmed:
        if f.get("song"):
            out.append(f"song:{_slug(f['song'])}")
        if f.get("section"):
            out.append(f"section:{config.section_kind(f['section'])}")
        out.extend(f"sponsor:{_slug(s)}" for s in f.get("sponsors") or ())
        if f.get("encore"):
            out.append("encore")
    return tuple(out)


class TfIdf:
    """Smoothed IDF over a set of documents; L2-normalized TF-IDF vectors."""

    def __init__(self, docs: Iterable[Iterable[str]]):
        docs = [set(d) for d in docs]
        n = len(docs)
        df = Counter(tok for d in docs for tok in d)
        self.idf = {tok: math.log((1 + n) / (1 + c)) + 1.0 for tok, c in df.items()}
        self.unseen_idf = math.log(1 + n) + 1.0

    def vector(self, tokens: Iterable[str]) -> dict[str, float]:
        tf = Counter(tokens)
        total = sum(tf.values())
        if not total:
            return {}
        v = {t: (c / total) * self.idf.get(t, self.unseen_idf) for t, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values()))
        return {t: x / norm for t, x in v.items()} if norm else {}


def cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(t, 0.0) for t, x in a.items())


TOKEN_REASONS = {"zone": "you're in {}", "song": "you filmed {}", "section": "you film {}",
                 "sponsor": "you caught {} on camera", "encore": "you filmed the encore"}


def _display(tok: str, names: dict[str, str]) -> str:
    if tok in names:
        return names[tok]
    kind, _, value = tok.partition(":")
    value = value.replace("-", " ")
    if kind == "section":                           # chorus -> choruses, verse -> verses
        return value + ("es" if value.endswith("s") else "s")
    return value


def explain(fan: Iterable[str], challenge: Iterable[str], names: dict[str, str] | None = None) -> list[str]:
    """Plain-words reasons a challenge matches a fan: the tokens they share."""
    names = names or {}
    fan = set(fan)
    reasons = []
    for tok in challenge:
        if tok not in fan:
            continue
        template = TOKEN_REASONS.get(tok.partition(":")[0])
        if template:
            reasons.append(template.format(_display(tok, names)) if "{}" in template else template)
    return reasons


# ---------------------------------------------------------------------------
# Thompson sampling
# ---------------------------------------------------------------------------
@dataclass
class ArmStats:
    """What fans did with one challenge (or a family of them)."""

    shown: int = 0
    accepted: int = 0
    ignored: int = 0       # shown, then dismissed or left to expire without taking it
    completed: int = 0
    dropped: int = 0       # taken, then given up

    def add(self, other: "ArmStats", weight: float = 1.0) -> "ArmStats":
        return ArmStats(*(a + weight * b for a, b in zip(self.astuple(), other.astuple())))

    def astuple(self) -> tuple:
        return self.shown, self.accepted, self.ignored, self.completed, self.dropped

    def accept_rate(self) -> float:
        """Smoothed share of shown fans who took it (0.5 with no data)."""
        return (1.0 + self.accepted) / (2.0 + self.accepted + self.ignored)

    def complete_rate(self) -> float:
        return (1.0 + self.completed) / (2.0 + self.completed + self.dropped)


@dataclass(frozen=True)
class Posterior:
    """Two Beta distributions: P(take | shown) and P(film | taken)."""

    accept: tuple[float, float]
    complete: tuple[float, float]

    def expected_rate(self) -> float:
        (a, b), (c, d) = self.accept, self.complete
        return (a / (a + b)) * (c / (c + d))

    def sample(self, rng: random.Random) -> float:
        return rng.betavariate(*self.accept) * rng.betavariate(*self.complete)


def record(stats: ArmStats, outcome: str) -> None:
    """The bandit update: one observed outcome for an arm."""
    if outcome == "shown":
        stats.shown += 1
    elif outcome == "accepted":
        stats.accepted += 1
    elif outcome == "ignored":
        stats.ignored += 1
    elif outcome == "completed":
        stats.completed += 1
    elif outcome == "dropped":
        stats.dropped += 1
    else:
        raise ValueError(f"unknown outcome {outcome!r}")


def posterior(own: ArmStats, family: ArmStats | None = None, overall: ArmStats | None = None) -> Posterior:
    """The arm's Beta posteriors (empirical Bayes, three levels).

    Prior: the rates seen over all challenges (`overall`), worth PRIOR_STRENGTH observations
    (Beta(2, 2) before any data). Then the arm's own counts, plus POOL_WEIGHT of the rest of its
    family's counts.
    """
    counts = own
    if family is not None:
        rest = ArmStats(*(max(0.0, f - o) for f, o in zip(family.astuple(), own.astuple())))
        counts = own.add(rest, POOL_WEIGHT)
    acc_rate = overall.accept_rate() if overall is not None else 0.5
    cmp_rate = overall.complete_rate() if overall is not None else 0.5
    return Posterior(
        accept=(PRIOR_STRENGTH * acc_rate + counts.accepted, PRIOR_STRENGTH * (1 - acc_rate) + counts.ignored),
        complete=(PRIOR_STRENGTH * cmp_rate + counts.completed, PRIOR_STRENGTH * (1 - cmp_rate) + counts.dropped))


@dataclass(frozen=True)
class Candidate:
    id: int | str
    tokens: tuple[str, ...]
    importance: float
    family: str = ""


@dataclass(frozen=True)
class Scored:
    candidate: Candidate
    score: float
    relevance: float
    sampled_rate: float | None
    expected_rate: float


OVERALL = "*"             # family_stats() key for the sum over every arm


def family_stats(candidates: Iterable[Candidate], stats: dict) -> dict[str, ArmStats]:
    """Summed ArmStats per family, plus OVERALL: the sum over every arm."""
    out: dict[str, ArmStats] = {OVERALL: ArmStats()}
    for c in candidates:
        own = stats.get(c.id, ArmStats())
        out[OVERALL] = out[OVERALL].add(own)
        if c.family:
            out[c.family] = out.get(c.family, ArmStats()).add(own)
    return out


def rank(fan_vec: dict[str, float], candidates: list[Candidate], stats: dict, tfidf: TfIdf,
         rng: random.Random, policy: str = "thompson", families: dict[str, ArmStats] | None = None) -> list[Scored]:
    """Candidates best first. stats: arm id -> ArmStats; families: family_stats() over all arms."""
    if policy not in POLICIES:
        raise ValueError(f"unknown policy {policy!r}")
    families = family_stats(candidates, stats) if families is None else families
    overall = families.get(OVERALL)
    out = []
    for c in candidates:
        rel = cosine(fan_vec, tfidf.vector(c.tokens))
        post = posterior(stats.get(c.id, ArmStats()), families.get(c.family), overall)
        sampled = None
        if policy == "random":
            score = rng.random()
        else:
            rate = post.sample(rng) if policy == "thompson" else 1.0
            sampled = rate if policy == "thompson" else None
            score = rate * (RELEVANCE_FLOOR + rel) * (IMPORTANCE_FLOOR + c.importance)
        out.append(Scored(c, score, rel, sampled, post.expected_rate()))
    out.sort(key=lambda s: -s.score)
    return out


def offer_slots(current_offers: int, open_taken: int, cap_left: int) -> int:
    """How many new challenges a fan may be shown now (the caps)."""
    if cap_left <= 0 or open_taken >= MAX_OPEN:
        return 0
    return max(0, MAX_OFFERS - current_offers)


# ---------------------------------------------------------------------------
# Simulated fan behavior (the live demo and the simulation; hidden from the matcher)
# ---------------------------------------------------------------------------
SECTION_APPEAL = {"chorus": 1.0, "bridge": 0.7, "verse": 0.5, "intro": 0.45, "outro": 0.4}
SONG_APPEAL = {"Neon Ferry": 0.85, "Glass Tide": 1.0, "Paper Comets": 0.7, "Low Orbit Love": 1.1, "Afterglow": 1.3}
FAVORITE_SONG = 1.7       # a fan takes challenges in their favorite songs this much more often
OTHER_SONG = 0.55
LOOK_CHANCE = 0.6         # in a round, a fan looks at the app this often (they are watching a show)
NOT_FOR_ME = 0.3          # share of passed-on offers a fan explicitly dismisses (never shown again);
                          # the rest were just not taken and can come back in a later round


@dataclass(frozen=True)
class SimFan:
    id: str
    zone: str
    favorites: tuple[str, ...]
    eagerness: float
    skill: float
    tokens: tuple[str, ...] = field(default=())


@dataclass(frozen=True)
class SimChallenge:
    id: str
    zone: str | None
    song: str
    section: str
    sponsor: str | None
    importance: float
    appeal: float           # hidden: how attractive fans find it
    feasibility: float      # hidden: how often a fan who takes it gets the shot
    capacity: int = 1       # clips it takes (gap: 1; sponsored: budget / reward)
    is_gap: bool = True

    @property
    def tokens(self) -> tuple[str, ...]:
        return challenge_tokens(zone=self.zone, song=self.song, section=self.section, sponsor=self.sponsor,
                                encore=self.song == config.SETLIST[-1]["title"])

    @property
    def family(self) -> str:
        return family_key(self.song, self.section, self.sponsor)


def family_key(song: str | None, section: str | None, sponsor: str | None = None) -> str:
    if sponsor:
        return f"sponsor:{sponsor}"
    return f"{song}|{config.section_kind(section)}" if song and section else ""


def hidden_traits(key: str, song: str, section: str, *, sponsor: str | None = None) -> tuple[float, float]:
    """(appeal, feasibility) of a challenge for the simulated fans: deterministic per challenge key.

    Most of both is shared by the challenge's family (same song and section kind, or sponsor): some
    moments are easy to film from anywhere (a bright chorus with confetti), some hard (a dark ballad,
    a strobe-lit bridge). Feasibility is skewed: most families are doable, a few are close to
    impossible. A smaller part is the challenge's own (its zone's view). Nothing in a challenge's
    tokens tells the matcher any of this; only what fans do with it does.
    """
    fam = random.Random(f"afterglow-hidden-family:{family_key(song, section, sponsor)}")
    own = random.Random(f"afterglow-hidden:{key}")
    appeal = (SECTION_APPEAL.get(config.section_kind(section), 0.5) * SONG_APPEAL.get(song, 1.0)
              * (1.15 if sponsor else 1.0) * fam.lognormvariate(0.0, 0.35) * own.lognormvariate(0.0, 0.15))
    feasibility = (0.03 + 0.92 * fam.betavariate(1.1, 0.9)) * own.uniform(0.8, 1.2)
    return appeal, min(0.95, max(0.03, feasibility))


def accept_probability(fan: SimFan, ch: SimChallenge) -> float:
    taste = FAVORITE_SONG if ch.song in fan.favorites else OTHER_SONG
    return min(0.95, max(0.01, fan.eagerness * ch.appeal * taste))


def complete_probability(fan: SimFan, ch: SimChallenge) -> float:
    return min(0.98, max(0.01, fan.skill * ch.feasibility))


def simulate(fans: list[SimFan], challenges: list[SimChallenge], *, policy: str, rounds: int, seed: int) -> dict:
    """One simulated show: every round each fan who looks at the app is offered challenges (ranked by
    `policy`, within the caps), takes some, then films or drops each taken one. A fan never gets a
    challenge again after taking it or dismissing it; one they only passed on can come back.
    Returns cumulative counts per round."""
    env = random.Random(seed)                         # the fans' choices
    pol = random.Random(f"{seed}:{policy}")           # the policy's own randomness
    by_id = {c.id: c for c in challenges}
    tfidf = TfIdf([c.tokens for c in challenges] + [f.tokens for f in fans])
    fan_vecs = {f.id: tfidf.vector(f.tokens) for f in fans}
    cands = {c.id: Candidate(c.id, c.tokens, c.importance, c.family) for c in challenges}
    stats = {c.id: ArmStats() for c in challenges}
    capacity = {c.id: c.capacity for c in challenges}
    open_ids = set(by_id)
    done: dict[str, set] = {f.id: set() for f in fans}        # taken or dismissed: never offered again
    taken: dict[str, set] = {f.id: set() for f in fans}
    curve = {"gaps_closed": [], "shown": [], "accepted": [], "completed": []}
    totals = Counter()
    for _ in range(rounds):
        order = list(fans)
        env.shuffle(order)
        families = family_stats(cands.values(), stats)
        for f in order:
            if env.random() > LOOK_CHANCE:
                continue
            slots = offer_slots(0, len(taken[f.id]), cap_left=1)
            eligible = [cands[cid] for cid in sorted(open_ids, key=str)
                        if cid not in done[f.id] and by_id[cid].zone in (None, f.zone)]
            if not slots or not eligible:
                continue
            for s in rank(fan_vecs[f.id], eligible, stats, tfidf, pol, policy, families)[:slots]:
                c = by_id[s.candidate.id]
                record(stats[c.id], "shown")
                totals["shown"] += 1
                if len(taken[f.id]) < MAX_OPEN and env.random() < accept_probability(f, c):
                    taken[f.id].add(c.id)
                    done[f.id].add(c.id)
                    record(stats[c.id], "accepted")
                    totals["accepted"] += 1
                else:
                    record(stats[c.id], "ignored")
                    if env.random() < NOT_FOR_ME:
                        done[f.id].add(c.id)
        for f in order:                               # filming
            for cid in sorted(taken[f.id], key=str):
                c = by_id[cid]
                if cid in open_ids:                   # still needed (else someone else filled it)
                    if env.random() < complete_probability(f, c):
                        record(stats[cid], "completed")
                        totals["completed"] += 1
                        capacity[cid] -= 1
                        if capacity[cid] <= 0:
                            open_ids.discard(cid)
                            totals["gaps_closed"] += int(c.is_gap)
                    else:
                        record(stats[cid], "dropped")
            taken[f.id].clear()
        for key in curve:
            curve[key].append(totals[key])
    return curve


def compare(fans: list[SimFan], challenges: list[SimChallenge], *, rounds: int, runs: int,
            policies: Iterable[str] = ("thompson", "random"), seed: int = 0) -> dict:
    """Run every policy on the same `runs` simulated shows; mean and 10th-90th percentile per round."""
    gaps = sum(1 for c in challenges if c.is_gap)
    out = {}
    for policy in policies:
        runs_curves = [simulate(fans, challenges, policy=policy, rounds=rounds, seed=seed + i) for i in range(runs)]
        per_round = list(zip(*(r["gaps_closed"] for r in runs_curves)))
        out[policy] = {
            "label": POLICY_LABELS[policy],
            "mean": [round(sum(v) / len(v), 2) for v in per_round],
            "p10": [_quantile(v, 0.1) for v in per_round],
            "p90": [_quantile(v, 0.9) for v in per_round],
            "final_share": round(sum(r["gaps_closed"][-1] for r in runs_curves) / (runs * gaps), 3) if gaps else 0.0,
            "shown": round(sum(r["shown"][-1] for r in runs_curves) / runs, 1),
            "accepted": round(sum(r["accepted"][-1] for r in runs_curves) / runs, 1),
            "completed": round(sum(r["completed"][-1] for r in runs_curves) / runs, 1),
        }
    return {"gaps": gaps, "rounds": rounds, "runs": runs, "policies": out}


def _quantile(values: Iterable[float], q: float) -> float:
    v = sorted(values)
    if not v:
        return 0.0
    pos = (len(v) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return round(v[lo] + (v[hi] - v[lo]) * (pos - lo), 2)
