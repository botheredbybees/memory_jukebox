"""Tests for the matcher. All photos are invented; no database or network."""

import random

import pytest

from jukebox.llm import UnusableReply
from jukebox.match import Match, Weights, match_song
from jukebox.photos import FakePhotoSource, PhotoHit, PhotoSourceUnavailable
from jukebox.store import SongTags

VEC = [0.1, 0.2, 0.3]
NO_DRIFT = Weights(drift=0.0)


def hit(pid, sim, year=None, tags=(), desc="", taken_at="unset"):
    if taken_at == "unset":
        taken_at = None if year is None else f"{year}-06-15T10:00:00"
    return PhotoHit(
        photo_id=pid,
        rel_path=f"{pid}.jpg",
        taken_at=taken_at,
        description=desc,
        tags=list(tags),
        similarity=sim,
    )


def tags(imagery=(), themes=(), tier=1):
    return SongTags(list(imagery), list(themes), tier)


class RecordingSource:
    """A source that records every call and returns fixed hits."""

    def __init__(self, hits=()):
        self.calls = []
        self._inner = FakePhotoSource(list(hits))

    def nearest(self, vector, k):
        self.calls.append((vector, k))
        return self._inner.nearest(vector, k)


class RaisingSource:
    def nearest(self, vector, k):
        raise PhotoSourceUnavailable("photo database unavailable (Fake)")


def score_of(matches, pid):
    return next(m.score for m in matches if m.photo.photo_id == pid)


# --- the tests named in the brief ---------------------------------------

def test_matches_carry_reason_words():
    source = FakePhotoSource([hit("a", 0.9, tags=["beach", "sunset"], desc="waves")])
    result = match_song(VEC, tags(imagery=["beach", "waves"], themes=["loss"]), 1990, source)
    assert result[0].reason == ["beach", "waves"]


def test_empty_photo_source_returns_empty_list_without_error():
    assert match_song(VEC, tags(), 1990, FakePhotoSource([])) == []


def test_weak_hits_are_still_returned_with_low_confidence():
    source = FakePhotoSource([hit("a", 0.2), hit("b", 0.1)])
    result = match_song(VEC, tags(imagery=["x"]), 1990, source)
    assert [m.photo.photo_id for m in result] == ["a", "b"]
    assert all(m.confidence == "low" for m in result)


def test_era_bonus_prefers_nearer_year_when_similarity_equal():
    source = FakePhotoSource([hit("far", 0.8, year=1950), hit("near", 0.8, year=1985)])
    result = match_song(VEC, tags(), 1985, source, weights=NO_DRIFT)
    assert [m.photo.photo_id for m in result] == ["near", "far"]


def test_era_bonus_ignored_when_year_is_a_compilation_year():
    source = FakePhotoSource([hit("far", 0.8, year=1950), hit("near", 0.8, year=1992)])
    result = match_song(VEC, tags(), 1992, source, album="Greatest Hits", weights=NO_DRIFT)
    # No bonus for either, so the equal similarities keep the source order.
    assert [m.photo.photo_id for m in result] == ["far", "near"]
    assert score_of(result, "near") == pytest.approx(0.8)


def test_drift_changes_order_only_among_near_ties():
    source = FakePhotoSource([hit("a", 0.80), hit("b", 0.79), hit("c", 0.50)])
    weights = Weights(era=0.0, drift=0.05)
    result = match_song(VEC, tags(), 1990, source, weights=weights, rng=random.Random(1))
    # Random(1) draws 0.134... then 0.847...: the near tie flips, the weak hit does not.
    assert [m.photo.photo_id for m in result] == ["b", "a", "c"]


def test_tier_3_tags_force_low_confidence():
    source = FakePhotoSource([hit("a", 0.95)])
    result = match_song(VEC, tags(tier=3), 1990, source)
    assert result[0].confidence == "low"


# --- era bonus values ------------------------------------------------------

@pytest.mark.parametrize("photo_year, bonus", [
    (1985, 0.15),
    (1970, 0.075),
    (1995, 0.10),
    (1955, 0.0),
    (1900, 0.0),
])
def test_era_bonus_exact_values(photo_year, bonus):
    source = FakePhotoSource([hit("a", 0.6, year=photo_year)])
    result = match_song(VEC, tags(), 1985, source, weights=NO_DRIFT)
    assert result[0].score == pytest.approx(0.6 + bonus)


def test_photo_without_date_gets_no_era_bonus():
    source = FakePhotoSource([hit("a", 0.6, year=None)])
    result = match_song(VEC, tags(), 1985, source, weights=NO_DRIFT)
    assert result[0].score == pytest.approx(0.6)


def test_unparseable_taken_at_gets_no_era_bonus():
    source = FakePhotoSource([hit("a", 0.6, taken_at="sometime in summer")])
    result = match_song(VEC, tags(), 1985, source, weights=NO_DRIFT)
    assert result[0].score == pytest.approx(0.6)


def test_no_song_year_means_no_era_bonus():
    source = FakePhotoSource([hit("a", 0.6, year=1985)])
    result = match_song(VEC, tags(), None, source, weights=NO_DRIFT)
    assert result[0].score == pytest.approx(0.6)


def test_compilation_album_after_1990_gets_no_era_bonus():
    source = FakePhotoSource([hit("a", 0.6, year=1992)])
    result = match_song(VEC, tags(), 1992, source, album="70's Hits", weights=NO_DRIFT)
    assert result[0].score == pytest.approx(0.6)


def test_normal_album_after_1990_keeps_era_bonus():
    source = FakePhotoSource([hit("a", 0.6, year=1992)])
    result = match_song(VEC, tags(), 1992, source, album="Midnight Roads", weights=NO_DRIFT)
    assert result[0].score == pytest.approx(0.75)


def test_missing_album_is_never_a_compilation():
    source = FakePhotoSource([hit("a", 0.6, year=1992)])
    result = match_song(VEC, tags(), 1992, source, album=None, weights=NO_DRIFT)
    assert result[0].score == pytest.approx(0.75)


def test_compilation_pattern_needs_year_after_1990():
    source = FakePhotoSource([hit("a", 0.6, year=1985)])
    result = match_song(VEC, tags(), 1985, source, album="Gold", weights=NO_DRIFT)
    assert result[0].score == pytest.approx(0.75)


# --- reason ----------------------------------------------------------------

def test_reason_matches_whole_words_only():
    source = FakePhotoSource([hit("a", 0.9, tags=["party"], desc="a crowded party")])
    result = match_song(VEC, tags(imagery=["art"]), 1990, source)
    assert result[0].reason == ["similar mood"]


def test_reason_matching_is_case_insensitive_and_lowercased():
    source = FakePhotoSource([hit("a", 0.9, tags=["Beach"], desc="Golden SAND")])
    result = match_song(VEC, tags(imagery=["BEACH", "Sand"]), 1990, source)
    assert result[0].reason == ["beach", "sand"]


def test_reason_lists_imagery_before_themes_and_deduplicates():
    source = FakePhotoSource([hit("a", 0.9, tags=["rain", "love", "road"])])
    song = tags(imagery=["road", "Rain"], themes=["love", "rain"])
    result = match_song(VEC, song, 1990, source)
    assert result[0].reason == ["road", "rain", "love"]


def test_reason_is_capped_at_five_words():
    words = ["a1", "b2", "c3", "d4", "e5", "f6", "g7"]
    source = FakePhotoSource([hit("a", 0.9, tags=words)])
    result = match_song(VEC, tags(imagery=words[:4], themes=words[4:]), 1990, source)
    assert result[0].reason == words[:5]


def test_reason_falls_back_when_song_has_no_tags():
    source = FakePhotoSource([hit("a", 0.9, tags=["beach"])])
    result = match_song(VEC, tags(), 1990, source)
    assert result[0].reason == ["similar mood"]


# --- word-level reasons (JUKEBOX-003) ------------------------------------------

def reason_for(song, photo_tags=(), desc=""):
    source = FakePhotoSource([hit("a", 0.9, tags=photo_tags, desc=desc)])
    return match_song(VEC, song, 1990, source)[0].reason


def test_reason_names_shared_words_when_the_whole_tag_is_absent():
    song = tags(imagery=["baby blankets", "baby shoes", "nursery"], themes=["anxiety"])
    reason = reason_for(
        song, ["baby", "newborn", "blanket"], "A newborn baby wrapped in a soft blanket."
    )
    assert reason == ["baby", "blanket"]


def test_whole_tag_match_is_reported_whole_and_not_repeated_as_words():
    reason = reason_for(
        tags(imagery=["military uniforms"]), ["military uniforms"], "men in military uniforms"
    )
    assert reason == ["military uniforms"]


def test_multi_word_tag_is_not_one_reason_across_two_photo_keywords():
    reason = reason_for(tags(imagery=["old harbour"]), ["old", "harbour"])
    assert "old harbour" not in reason
    assert reason == ["old", "harbour"]


def test_plural_folding_matches_either_direction_but_leaves_glass_and_bus_alone():
    assert reason_for(tags(imagery=["glass house"]), ["glasses"]) == ["glass"]
    assert reason_for(tags(imagery=["glasses"]), ["glass"]) == ["glass"]
    assert reason_for(tags(imagery=["stories"]), ["story"]) == ["story"]
    assert reason_for(tags(imagery=["movie night"]), ["movies"]) == ["movie"]
    assert reason_for(tags(imagery=["old bus"]), ["bu"]) == ["similar mood"]
    assert reason_for(tags(imagery=["bus stop"]), ["bu", "stops"]) == ["stop"]
    assert reason_for(tags(imagery=["iris garden"]), ["iri"]) == ["similar mood"]
    assert reason_for(tags(imagery=["iris garden"]), ["irises"]) == ["iris"]


def test_stop_words_and_short_words_never_become_reasons():
    song = tags(imagery=["the end of a day"])
    reason = reason_for(song, ["the", "of", "a", "in", "end"], "the end of a day in it")
    assert reason == ["the end of a day"]  # whole phrase is present, so it wins
    reason = reason_for(song, ["the", "of", "a", "end"], "day")
    assert reason == ["end", "day"]
    assert reason_for(song, ["the", "of", "a", "in", "it"]) == ["similar mood"]


def test_reason_order_follows_song_tag_order_and_is_capped_at_five():
    song = tags(imagery=["red barn", "blue lake"], themes=["green hills", "grey sky", "gold sun"])
    photo = ["sun", "sky", "hills", "lake", "barn", "red", "blue", "green", "grey", "gold"]
    assert reason_for(song, photo) == ["red", "barn", "blue", "lake", "green"]


def test_no_overlap_gives_the_fallback():
    assert reason_for(tags(imagery=["red barn"]), ["lake"], "a quiet pier") == ["similar mood"]


def test_empty_photo_text_or_no_song_tags_gives_the_fallback():
    assert reason_for(tags(imagery=["red barn"])) == ["similar mood"]
    assert reason_for(tags(), ["red", "barn"], "a red barn") == ["similar mood"]
    assert reason_for(tags(imagery=["!!!", "  "]), ["red"]) == ["similar mood"]


def test_reason_is_case_and_accent_insensitive():
    assert reason_for(tags(imagery=["Caf\u00e9 table"]), ["CAFE", "Tables"]) == ["caf\u00e9", "table"]
    assert reason_for(tags(imagery=["se\u00f1or hat"]), ["se\u00f1or"], "A SE\u00d1OR") == ["se\u00f1or"]


def test_reason_has_no_duplicates():
    song = tags(imagery=["baby shoes", "baby socks"], themes=["baby"])
    assert reason_for(song, ["baby", "shoe", "sock"]) == ["baby", "shoe", "sock"]


# --- confidence ------------------------------------------------------------

@pytest.mark.parametrize("tier, best, expected", [
    (1, 0.9, "high"),
    (2, 0.9, "high"),
    (3, 0.9, "low"),
    (None, 0.9, "low"),
    (1, 0.3, "low"),
    (2, 0.3, "low"),
    (3, 0.3, "low"),
    (None, 0.3, "low"),
])
def test_confidence_by_tier_and_best_similarity(tier, best, expected):
    source = FakePhotoSource([hit("a", best), hit("b", 0.1)])
    result = match_song(VEC, tags(tier=tier), 1990, source)
    assert {m.confidence for m in result} == {expected}


def test_confidence_uses_best_similarity_not_each_photos():
    source = FakePhotoSource([hit("a", 0.9), hit("b", 0.1)])
    result = match_song(VEC, tags(tier=1), 1990, source)
    assert [m.confidence for m in result] == ["high", "high"]


def test_confidence_threshold_is_configurable_and_strict():
    source = FakePhotoSource([hit("a", 0.6)])
    assert match_song(VEC, tags(), 1990, source, low_similarity=0.6)[0].confidence == "high"
    assert match_song(VEC, tags(), 1990, source, low_similarity=0.7)[0].confidence == "low"


# --- candidates, k, rng ----------------------------------------------------

def test_source_is_asked_for_four_times_k():
    source = RecordingSource([hit("a", 0.9)])
    match_song(VEC, tags(), 1990, source, k=5)
    assert source.calls == [(VEC, 20)]


def test_default_k_is_24_and_requests_96():
    source = RecordingSource([hit("a", 0.9)])
    match_song(VEC, tags(), 1990, source)
    assert source.calls[0][1] == 96


def test_result_is_at_most_k_and_best_scores_first():
    source = FakePhotoSource([hit(str(i), 0.5 + i / 100) for i in range(30)])
    result = match_song(VEC, tags(), None, source, k=3, weights=NO_DRIFT)
    assert [m.photo.photo_id for m in result] == ["29", "28", "27"]
    assert all(isinstance(m, Match) for m in result)


def test_era_bonus_can_promote_a_candidate_beyond_the_top_k_by_similarity():
    hits = [hit(f"h{i}", 0.9 - i * 0.001, year=1900) for i in range(3)]
    hits.append(hit("old-friend", 0.85, year=1985))
    result = match_song(VEC, tags(), 1985, FakePhotoSource(hits), k=2, weights=NO_DRIFT)
    assert result[0].photo.photo_id == "old-friend"


def test_seeded_rng_gives_reproducible_scores():
    hits = [hit("a", 0.8), hit("b", 0.79), hit("c", 0.78)]
    first = match_song(VEC, tags(), 1990, FakePhotoSource(hits), rng=random.Random(7))
    second = match_song(VEC, tags(), 1990, FakePhotoSource(hits), rng=random.Random(7))
    assert [(m.photo.photo_id, m.score) for m in first] == [
        (m.photo.photo_id, m.score) for m in second
    ]


def test_drift_is_drawn_once_per_candidate_in_candidate_order():
    hits = [hit("a", 0.8), hit("b", 0.7)]
    draws = random.Random(3)
    expected_a, expected_b = draws.random(), draws.random()
    result = match_song(VEC, tags(), None, FakePhotoSource(hits), rng=random.Random(3))
    assert score_of(result, "a") == pytest.approx(0.8 + 0.05 * expected_a)
    assert score_of(result, "b") == pytest.approx(0.7 + 0.05 * expected_b)


@pytest.mark.parametrize("k", [0, -1, True, 1.5, "3", None])
def test_bad_k_is_rejected_before_the_source_is_called(k):
    source = RecordingSource([hit("a", 0.9)])
    with pytest.raises(ValueError):
        match_song(VEC, tags(), 1990, source, k=k)
    assert source.calls == []


@pytest.mark.parametrize("vector", [[], None, [float("nan")], [True], ["x"]])
def test_bad_vector_never_calls_the_source(vector):
    source = RecordingSource([hit("a", 0.9)])
    with pytest.raises(UnusableReply):
        match_song(vector, tags(), 1990, source)
    assert source.calls == []


def test_photo_source_unavailable_propagates():
    with pytest.raises(PhotoSourceUnavailable):
        match_song(VEC, tags(), 1990, RaisingSource())


def test_matcher_never_returns_empty_when_source_has_a_photo():
    source = FakePhotoSource([hit("a", 0.01)])
    result = match_song(VEC, tags(tier=3), None, source)
    assert len(result) == 1
    assert result[0].reason


# --- skip and prefer ---------------------------------------------------------

def test_skip_drops_candidates_and_pool_grows_by_len_skip():
    source = RecordingSource([hit("a", 0.9), hit("b", 0.8), hit("c", 0.7), hit("d", 0.6)])
    result = match_song(VEC, tags(), None, source, k=2, weights=NO_DRIFT,
                        skip=frozenset({"a", "b"}))
    assert source.calls == [(VEC, 2 * 4 + 2)]  # k * POOL_FACTOR + len(skip)
    assert [m.photo.photo_id for m in result] == ["c", "d"]


def test_skip_of_an_id_the_source_never_returns_still_widens_the_pool():
    source = RecordingSource([hit("a", 0.9)])
    result = match_song(VEC, tags(), None, source, k=3, skip=frozenset({"gone"}))
    assert source.calls == [(VEC, 3 * 4 + 1)]
    assert [m.photo.photo_id for m in result] == ["a"]


def test_confidence_is_judged_on_the_candidates_that_remain():
    # The skipped best hit (0.9) would make the song "high"; what is left (0.2) is "low".
    source = FakePhotoSource([hit("gone", 0.9), hit("weak", 0.2)])
    result = match_song(VEC, tags(tier=1), None, source, skip=frozenset({"gone"}))
    assert [m.photo.photo_id for m in result] == ["weak"]
    assert result[0].confidence == "low"


def test_all_candidates_skipped_returns_empty():
    source = RecordingSource([hit("a", 0.9), hit("b", 0.8)])
    assert match_song(VEC, tags(), None, source, skip=frozenset({"a", "b"})) == []


def test_prefer_ranks_liked_first_even_with_lower_similarity():
    hits = [hit("best", 0.95, year=1985), hit("good", 0.9, year=1985), hit("liked", 0.3, year=1950)]
    result = match_song(VEC, tags(), 1985, FakePhotoSource(hits), rng=random.Random(5),
                        prefer=frozenset({"liked"}))
    assert [m.photo.photo_id for m in result] == ["liked", "best", "good"]
    assert score_of(result, "liked") >= 1.0 + 0.3  # the liked weight is added to the score


def test_prefer_adds_exactly_the_liked_weight_to_the_score():
    source = FakePhotoSource([hit("a", 0.5)])
    plain = match_song(VEC, tags(), None, source, weights=NO_DRIFT)
    liked = match_song(VEC, tags(), None, source, weights=NO_DRIFT, prefer=frozenset({"a"}))
    assert liked[0].score == pytest.approx(plain[0].score + 1.0)
    heavy = Weights(drift=0.0, liked=2.5)
    assert match_song(VEC, tags(), None, source, weights=heavy,
                      prefer=frozenset({"a"}))[0].score == pytest.approx(0.5 + 2.5)


def test_prefer_does_not_change_the_drift_draws():
    hits = [hit("a", 0.8), hit("b", 0.7)]
    plain = match_song(VEC, tags(), None, FakePhotoSource(hits), rng=random.Random(3))
    liked = match_song(VEC, tags(), None, FakePhotoSource(hits), rng=random.Random(3),
                       prefer=frozenset({"b"}))
    assert score_of(liked, "a") == score_of(plain, "a")
    assert score_of(liked, "b") == pytest.approx(score_of(plain, "b") + 1.0)


def test_a_skipped_photo_is_dropped_even_when_it_is_also_preferred():
    source = FakePhotoSource([hit("a", 0.9), hit("b", 0.5)])
    result = match_song(VEC, tags(), None, source, skip=frozenset({"a"}),
                        prefer=frozenset({"a"}))
    assert [m.photo.photo_id for m in result] == ["b"]


def test_skip_and_prefer_default_to_nothing():
    hits = [hit("a", 0.9), hit("b", 0.8)]
    plain = match_song(VEC, tags(), None, FakePhotoSource(hits), weights=NO_DRIFT)
    explicit = match_song(VEC, tags(), None, FakePhotoSource(hits), weights=NO_DRIFT,
                          skip=frozenset(), prefer=frozenset())
    assert [(m.photo.photo_id, m.score) for m in plain] == [
        (m.photo.photo_id, m.score) for m in explicit]


def test_pool_is_capped_at_2000():
    source = RecordingSource([hit("a", 0.9)])
    match_song(VEC, tags(), None, source, k=48, skip=frozenset(str(i) for i in range(1000)))
    assert source.calls == [(VEC, 1192)]  # 48 * 4 + 1000: under the cap
    source.calls.clear()
    match_song(VEC, tags(), None, source, k=48, skip=frozenset(str(i) for i in range(2000)))
    assert source.calls == [(VEC, 2000)]  # 48 * 4 + 2000 is capped
    source.calls.clear()
    match_song(VEC, tags(), None, source, k=1000)
    assert source.calls == [(VEC, 2000)]  # 1000 * 4 is capped too


# --- one hit per photo -------------------------------------------------------
# The photo database holds one row per text chunk, so a photo with a long text
# can come back twice from the nearest-chunk query.

class ListSource:
    """A source that returns its hits in exactly the order given (not sorted)."""

    def __init__(self, hits):
        self._hits = list(hits)

    def nearest(self, vector, k):
        return self._hits[:k]


def test_duplicate_photo_ids_keep_the_best_similarity_hit():
    source = FakePhotoSource([hit("a", 0.6), hit("a", 0.8)])
    result = match_song(VEC, tags(), None, source, weights=NO_DRIFT)
    assert [m.photo.photo_id for m in result] == ["a"]
    assert result[0].photo.similarity == 0.8
    assert result[0].score == pytest.approx(0.8)


def test_duplicate_keeps_the_best_hit_even_when_it_comes_later_in_the_candidate_list():
    source = ListSource([hit("a", 0.6), hit("b", 0.7), hit("a", 0.8)])
    result = match_song(VEC, tags(), None, source, weights=NO_DRIFT)
    assert sorted(m.photo.photo_id for m in result) == ["a", "b"]
    assert score_of(result, "a") == pytest.approx(0.8)


def test_duplicate_tie_keeps_the_earlier_candidate():
    first = hit("a", 0.7, desc="first chunk")
    second = hit("a", 0.7, desc="second chunk")
    result = match_song(VEC, tags(), None, ListSource([first, second]), weights=NO_DRIFT)
    assert len(result) == 1
    assert result[0].photo is first
    same_object_twice = match_song(VEC, tags(), None, ListSource([first, first]),
                                   weights=NO_DRIFT)
    assert len(same_object_twice) == 1


def test_survivors_keep_their_original_order_for_the_drift_draws():
    # Candidate order is a(0.6), b(0.7), a(0.8). The a(0.6) hit is dropped, so the
    # survivors are b then a(0.8), and they take the first and second draws.
    source = ListSource([hit("a", 0.6), hit("b", 0.7), hit("a", 0.8)])
    draws = random.Random(3)
    first_draw, second_draw = draws.random(), draws.random()
    result = match_song(VEC, tags(), None, source, rng=random.Random(3))
    assert score_of(result, "b") == pytest.approx(0.7 + 0.05 * first_draw)
    assert score_of(result, "a") == pytest.approx(0.8 + 0.05 * second_draw)


def test_dedupe_runs_after_skip_and_before_confidence():
    # Both chunks of a skipped photo stay gone, and what is left (one b hit) is judged
    # on its own: the skipped 0.9 hit does not make the song "high".
    source = FakePhotoSource([hit("a", 0.9), hit("a", 0.3), hit("b", 0.45), hit("b", 0.2)])
    result = match_song(VEC, tags(tier=1), None, source, skip=frozenset({"a"}),
                        weights=NO_DRIFT)
    assert [m.photo.photo_id for m in result] == ["b"]
    assert result[0].photo.similarity == 0.45
    assert result[0].confidence == "low"


def test_a_photo_that_is_only_duplicates_of_skipped_ids_returns_empty():
    source = FakePhotoSource([hit("a", 0.9), hit("a", 0.3)])
    assert match_song(VEC, tags(), None, source, skip=frozenset({"a"})) == []


def test_dedupe_applies_before_k_so_duplicates_do_not_use_up_places():
    source = FakePhotoSource([hit("a", 0.9), hit("a", 0.85), hit("b", 0.8), hit("c", 0.7)])
    result = match_song(VEC, tags(), None, source, k=2, weights=NO_DRIFT)
    assert [m.photo.photo_id for m in result] == ["a", "b"]


def test_no_duplicates_gives_identical_output_and_draws():
    hits = [hit("a", 0.8), hit("b", 0.79), hit("c", 0.78)]
    draws = random.Random(11)
    expected = {pid: sim + 0.05 * draws.random()
                for pid, sim in (("a", 0.8), ("b", 0.79), ("c", 0.78))}
    result = match_song(VEC, tags(), None, FakePhotoSource(hits), rng=random.Random(11))
    assert {m.photo.photo_id: m.score for m in result} == pytest.approx(expected)
    assert [m.photo.photo_id for m in result] == sorted(expected, key=expected.get, reverse=True)


# --- Weights ---------------------------------------------------------------

def test_liked_weight_is_validated_and_defaults_to_one():
    assert Weights().liked == 1.0
    assert Weights.from_dict({}).liked == 1.0
    assert Weights.from_dict({"liked": 2}).liked == 2.0
    assert Weights.from_dict({"liked": 0}).liked == 0.0
    for bad in (-0.1, "1", None, True, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            Weights.from_dict({"liked": bad})


def test_weights_defaults():
    w = Weights()
    assert (w.similarity, w.era, w.drift) == (1.0, 0.15, 0.05)


def test_weights_are_frozen():
    with pytest.raises(Exception):
        Weights().era = 1.0


def test_weights_from_partial_dict_keeps_other_defaults():
    w = Weights.from_dict({"era": 0.3})
    assert (w.similarity, w.era, w.drift) == (1.0, 0.3, 0.05)


def test_weights_from_empty_dict_is_the_defaults():
    assert Weights.from_dict({}) == Weights()


def test_weights_from_dict_rejects_unknown_key_naming_it():
    with pytest.raises(ValueError, match="erra"):
        Weights.from_dict({"erra": 0.3})


@pytest.mark.parametrize("value", [-0.1, "0.2", None, True, float("nan"), float("inf")])
def test_weights_from_dict_rejects_bad_values(value):
    with pytest.raises(ValueError):
        Weights.from_dict({"drift": value})


def test_weights_from_dict_rejects_non_dict():
    with pytest.raises(ValueError):
        Weights.from_dict([("era", 0.1)])


# --- purity ------------------------------------------------------------------

def test_importing_match_does_not_load_the_store_or_database_modules():
    import pathlib
    import subprocess
    import sys

    root = str(pathlib.Path(__file__).resolve().parent.parent)
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import jukebox.match; "
        "bad = [m for m in ('jukebox.store', 'music_ingest', 'sqlite3') if m in sys.modules]; "
        "print(','.join(bad)); sys.exit(1 if bad else 0)"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, root], capture_output=True, text=True
    )
    assert result.returncode == 0, f"match imported: {result.stdout.strip()} {result.stderr}"
