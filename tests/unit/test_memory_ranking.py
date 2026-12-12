"""Memory's ranking in this process: similarity, confidence, and the best of several queries."""

import uuid

import pytest

from gateway.services.memory import RankCandidate
from gateway.services.memory._ranking import RankedCandidate, rank_vectors

A, B, C, D = (uuid.UUID(int=n) for n in range(1, 5))


def _ids(ranked: list[RankedCandidate]) -> list[uuid.UUID]:
    return [entry.id for entry in ranked]


def test_similarity_keeps_the_top_and_whatever_else_clears_the_floor() -> None:
    candidates = [RankCandidate(A, 0.5), RankCandidate(B, 0.5), RankCandidate(C, 0.5), RankCandidate(D, 0.5)]
    vectors = {A: [1.0, 0.0], B: [0.9, 0.1], C: [0.0, 1.0], D: [0.7, 0.7]}

    top_one = rank_vectors(candidates, vectors, [[1.0, 0.0]], order="similarity", keep_top=1, keep_above=None)
    with_floor = rank_vectors(candidates, vectors, [[1.0, 0.0]], order="similarity", keep_top=1, keep_above=0.7)

    assert _ids(top_one) == [A]
    assert _ids(with_floor) == [A, B, D], "C is below the floor; D clears it at 0.707"
    assert with_floor[0].similarity == pytest.approx(1.0)


def test_relevance_weighs_similarity_by_confidence() -> None:
    candidates = [RankCandidate(A, 0.1), RankCandidate(B, 0.9)]
    vectors = {A: [1.0, 0.0], B: [0.8, 0.6]}

    by_similarity = rank_vectors(candidates, vectors, [[1.0, 0.0]], order="similarity", keep_top=2, keep_above=None)
    by_relevance = rank_vectors(candidates, vectors, [[1.0, 0.0]], order="relevance", keep_top=2, keep_above=None)

    assert _ids(by_similarity) == [A, B]
    assert _ids(by_relevance) == [B, A]


def test_the_best_of_several_queries_counts_and_what_did_not_open_is_left_out() -> None:
    candidates = [RankCandidate(A, 0.5), RankCandidate(B, 0.5), RankCandidate(C, 0.5)]
    vectors = {A: [1.0, 0.0], B: [0.0, 1.0], C: [1.0, 0.0, 0.0]}

    ranked = rank_vectors(
        candidates, vectors | {}, [[1.0, 0.0], [0.0, 1.0]], order="similarity", keep_top=5, keep_above=None
    )
    missing = rank_vectors(
        [RankCandidate(D, 0.5)], vectors, [[1.0, 0.0]], order="similarity", keep_top=5, keep_above=None
    )

    assert {entry.id: entry.similarity for entry in ranked} == {A: 1.0, B: 1.0, C: 0.0}, "C's size differs"
    assert missing == []


def test_the_matrix_ranking_orders_as_the_cosine_of_each_entry_does() -> None:
    import random

    from gateway.services.memory._scoring import cosine, relevance

    rng = random.Random(7)
    candidates = [RankCandidate(uuid.UUID(int=n + 10), rng.uniform(0.1, 1.0)) for n in range(300)]
    vectors = {candidate.id: [rng.gauss(0, 1) for _ in range(64)] for candidate in candidates}
    queries = [[rng.gauss(0, 1) for _ in range(64)] for _ in range(2)]

    for order in ("similarity", "relevance"):
        ranked = rank_vectors(candidates, vectors, queries, order=order, keep_top=25, keep_above=None)
        expected = sorted(
            candidates,
            key=lambda candidate: (
                max(cosine(query, vectors[candidate.id]) for query in queries)
                if order == "similarity"
                else relevance(max(cosine(query, vectors[candidate.id]) for query in queries), candidate.confidence)
            ),
            reverse=True,
        )[:25]
        assert _ids(ranked) == [candidate.id for candidate in expected]
        for entry in ranked:
            assert entry.similarity == pytest.approx(
                max(cosine(query, vectors[entry.id]) for query in queries), abs=1e-5
            )
