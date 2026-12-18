import copy
import unittest

import grouping


class MatchScoresTests(unittest.TestCase):
    def test_guest_with_small_margin_and_confident_person(self):
        scores = {"guest": {"A": .8, "B": .76}, "person": {"A": .9, "B": .6},
                  "low": {"A": .49, "B": .1}}
        matches = grouping.match_scores(scores, .5, .08)
        self.assertEqual(matches, {"person": ("A", .9)})
        log = grouping.profile_decision_log(scores, matches, matches, .5, .08)
        self.assertEqual([entry["decision"] for entry in log],
                         ["insufficient_margin", "matched", "below_threshold"])
        self.assertIsNone(log[0]["speaker"])

    def test_profile_log_overlap_and_merge(self):
        scores = {"a": {"A": .9}, "b": {"A": .8}, "c": {"B": .8}, "empty": {}}
        initial = grouping.match_scores(scores, .5, .08)
        final = grouping.separate_overlapping_matches(initial, [(0, 2, "a"), (1, 3, "b")])
        log = grouping.profile_decision_log(scores, initial, final, .5, .08)
        self.assertEqual([entry["decision"] for entry in log],
                         ["excluded_overlap", "excluded_overlap", "matched", "no_profile"])
        self.assertEqual(grouping.profile_decision_log(scores, initial, initial, .5, .08)[0]["decision"], "merged")

    def test_simultaneous_clusters_with_same_profile_are_unknown(self):
        matches = {"a": ("Anna", .9), "b": ("Anna", .8), "c": ("Boris", .9)}
        spans = [(0, 2, "a"), (1, 3, "b"), (1, 2, "c")]
        self.assertEqual(grouping.separate_overlapping_matches(matches, spans), {"c": ("Boris", .9)})
        self.assertEqual(len(matches), 3)
        self.assertEqual(grouping.separate_overlapping_matches(matches, [(0, 1, "a"), (1, 2, "b")]), matches)
        self.assertEqual(grouping.separate_overlapping_matches(matches, [(0, 2, "a"), (1, 2, "c")]), matches)

    def test_threshold_margin_unknown_and_repeated_person(self):
        scores = {
            "first": {"A": 0.8, "B": 0.6},
            "second": {"A": 0.9, "B": 0.6},
            "low": {"A": 0.49},
            "close": {"A": 0.8, "B": 0.75},
            "empty": {},
        }
        self.assertEqual(grouping.match_scores(scores, 0.5, 0.08),
                         {"first": ("A", 0.8), "second": ("A", 0.9)})

    def test_tie_break_and_single_candidate(self):
        self.assertEqual(grouping.match_scores({"tie": {"A": 0.8, "B": 0.8},
                                                "one": {"A": 0.5}}, 0.5, 0),
                         {"tie": ("B", 0.8), "one": ("A", 0.5)})

    def test_support_must_confirm_the_average_vector(self):
        scores = {"guest": {"A": .70, "B": .10}, "person": {"A": .80, "B": .10}}
        support = {"guest": {"A": .40}, "person": {"A": .90}}
        self.assertEqual(grouping.match_scores(scores, .5, .08, support=support),
                         {"person": ("A", .8)})
        # нет поддержки у кластера — нет имени (среднего вектора недостаточно)
        self.assertEqual(grouping.match_scores(scores, .5, .08, support={"person": {"A": .9}}),
                         {"person": ("A", .8)})
        # ровно порог поддержки 0,5 проходит, чуть ниже — нет
        self.assertEqual(grouping.match_scores({"g": {"A": .7}}, .5, .08, support={"g": {"A": .5}}),
                         {"g": ("A", .7)})
        self.assertEqual(grouping.match_scores({"g": {"A": .7}}, .5, .08, support={"g": {"A": .49}}), {})

    def test_gender_and_channel_side_must_not_contradict(self):
        scores = {"a": {"A": .8, "B": .1}, "b": {"A": .8, "B": .1}}
        genders = {"A": "f"}
        cluster_genders = {"a": "m", "b": "f"}
        self.assertEqual(grouping.match_scores(scores, .5, .08, genders=genders,
                                               cluster_genders=cluster_genders),
                         {"b": ("A", .8)})
        sides = {"A": "L"}
        cluster_sides = {"a": "R", "b": "L"}
        self.assertEqual(grouping.match_scores(scores, .5, .08, sides=sides,
                                               cluster_sides=cluster_sides),
                         {"b": ("A", .8)})
        # неизвестный пол или сторона конфликтом не считаются
        self.assertEqual(grouping.match_scores(scores, .5, .08, genders=genders,
                                               cluster_genders={"a": None}),
                         {"a": ("A", .8), "b": ("A", .8)})

    def test_several_clusters_are_one_person_only_when_consistent(self):
        mapping = {"a": ("Анна", .9), "b": ("Анна", .8), "c": ("Борис", .7)}
        self.assertEqual(grouping.consistent_matches(mapping), mapping)
        self.assertEqual(grouping.consistent_matches(mapping, cluster_sides={"a": "L", "b": "R"}),
                         {"a": ("Анна", .9), "c": ("Борис", .7)})
        self.assertEqual(grouping.consistent_matches(mapping, cluster_genders={"a": "f", "b": "m"}),
                         {"a": ("Анна", .9), "c": ("Борис", .7)})
        # согласованные кластеры остаются вместе
        self.assertEqual(grouping.consistent_matches(mapping, cluster_sides={"a": "L", "b": "L"}),
                         mapping)

    def test_turn_support_is_share_of_seconds_not_turns(self):
        items = [("x", 2.0, {"A": .9, "B": .1}), ("x", 2.0, {"A": .1, "B": .9}),
                 ("x", 4.0, {"B": .8, "A": .2}), ("y", 1.0, {})]
        support = grouping.turn_support(items)
        self.assertEqual(set(support), {"x"})
        self.assertAlmostEqual(support["x"]["A"], .25)
        self.assertAlmostEqual(support["x"]["B"], .75)
        # при равных оценках имя выбирается как в match_scores
        self.assertEqual(grouping.turn_support([("z", 1.0, {"A": .5, "B": .5})]), {"z": {"B": 1.0}})

    def test_unanchored_cluster_keeps_its_label(self):
        words = [{"s": 0, "spk": "Анна", "sims": {"Анна": .9}, "margin": .8},
                 {"s": 1, "spk": "Анна", "sims": {"Анна": .3}, "margin": .2},
                 {"s": 2, "spk": "Анна", "sims": {"Анна": .6, "Борис": .58}, "margin": .02},
                 {"s": 3, "spk": "Спикер 2"}]
        label_at = {0: "c1", 1: "c1", 2: "c1", 3: "c2"}.__getitem__
        # c1: первое слово поддержано, второе ниже порога, у третьего нет отрыва
        self.assertEqual(grouping.unanchored_labels(words, label_at, {"c2"}, .5, .08), {"c1"})
        # явная поддержка сохраняет прежнюю подпись по отпечатку (Т-1-Н1, №243)
        self.assertEqual(grouping.unanchored_labels(words[:1], label_at, set(), .5, .08), set())
        # одна опора: отрыв не измерялся и не мешает
        one = [{"s": 0, "spk": "Анна", "sims": {"Анна": .9}, "margin": 1.0, "margin_unmeasured": True}]
        self.assertEqual(grouping.unanchored_labels(one, label_at, set(), .5, .08), set())

    def test_gender_evidence_can_take_back_a_name(self):
        words = [{"w": "я", "s": 0, "spk": "Анна"}, {"w": "сказал", "s": 1, "spk": "Анна"},
                 {"w": "я", "s": 2, "spk": "Анна"}, {"w": "был", "s": 3, "spk": "Анна"},
                 {"w": "я", "s": 4, "spk": "Анна"}, {"w": "устала", "s": 5, "spk": "Анна"}]
        label_at = lambda t: "c1" if t < 4 else "c2"
        self.assertEqual(grouping.gender_mismatched_labels(words, label_at, {"Анна": "f"}),
                         {"c1": {"name": "Анна", "gender": "m", "evidence": ["сказал", "был"]}})
        # одного признака мало, совпадающий пол не трогается, чужое имя без доказательств не снимается
        self.assertEqual(grouping.gender_mismatched_labels(words[4:], label_at, {"Анна": "f"}), {})
        self.assertEqual(grouping.gender_mismatched_labels(words, label_at, {"Анна": "m"}), {})

    def test_decision_log_names_the_new_refusals(self):
        scores = {"weak": {"A": .8, "B": .1}}
        log = grouping.profile_decision_log(scores, {}, {}, .5, .08, support={"weak": {"A": .2}})
        self.assertEqual(log, [{"cluster": "weak", "decision": "weak_support", "speaker": None}])
        log = grouping.profile_decision_log(scores, {}, {}, .5, .08, genders={"A": "f"},
                                            cluster_genders={"weak": "m"})
        self.assertEqual(log[0]["decision"], "gender_conflict")
        log = grouping.profile_decision_log(scores, {}, {}, .5, .08, sides={"A": "L"},
                                            cluster_sides={"weak": "R"})
        self.assertEqual(log[0]["decision"], "side_conflict")


class ExistingDecisionsTests(unittest.TestCase):
    def test_segment_labels_reserve_all_existing_labels_without_mutation(self):
        names = {"Спикер 1": "a"}
        labels = {"a": "Спикер 1"}
        refs = {"a": None, "b": None, "c": None, "Спикер 5": None}
        new_names, new_labels = grouping.segment_labels(
            [{"spk": "Спикер 3"}], refs, names, labels, {"Спикер 2"})
        self.assertEqual(new_labels, {"a": "Спикер 1", "b": "Спикер 4", "c": "Спикер 6"})
        self.assertEqual(new_names, {"Спикер 1": "a", "Спикер 4": "b", "Спикер 6": "c"})
        self.assertEqual(names, {"Спикер 1": "a"})
        self.assertEqual(labels, {"a": "Спикер 1"})

    def test_order_and_prior(self):
        self.assertEqual(grouping.cluster_order([(2, 3, "b"), (0, 1, "a"), (0.5, 1, "a")]),
                         {"a": "Спикер 1", "b": "Спикер 2"})
        prior = grouping.LabelAt([(2, 3, "b"), (0, 1, "a")])
        self.assertEqual([prior(t) for t in (0.5, 1.1, 2.5, 5)], ["a", "a", "b", None])

    def test_diarization_no_prior_and_selected_labels(self):
        words = [{"s": 0, "sims": {"a": 0.8}}, {"s": 1}, {"s": 2, "spk": "old"}]
        original = copy.deepcopy(words)
        out, count = grouping.diarization_words(words, [None, "a", None])
        self.assertEqual([w["spk"] for w in out], ["a", "a", "a"])
        self.assertEqual(count, 3)
        self.assertTrue(all(w["margin_unmeasured"] for w in out))
        self.assertNotIn("sims", out[0])
        self.assertEqual(words, original)
        out, count = grouping.diarization_words(words, ["b", "a", None], {"a"})
        self.assertEqual(count, 1)
        self.assertNotIn("spk", out[0])
        self.assertEqual(out[1]["spk"], "a")
        self.assertEqual(out[2]["spk"], "old")
        self.assertEqual(grouping.diarization_words([{"s": 0}], [None])[0][0]["spk"], "Спикер 1")

    def test_weak_voice_reassignment(self):
        words = [{"s": 0, "e": 1, "spk": "a", "sims": {"a": .9, "b": .8}},
                 {"s": 1, "e": 5, "spk": "b"}]
        out, weak = grouping.weak_voice_words(words, set(), 3)
        self.assertEqual(weak, {"a"})
        self.assertEqual((out[0]["spk"], out[0]["margin"]), ("b", 0))
        self.assertEqual(words[0]["spk"], "a")
        self.assertFalse(grouping.weak_voice_words(words, {"a"}, 3)[1])

    def test_short_reply_backchannel_overlap_and_question(self):
        def word(text, spk, start, end, margin=1):
            return {"w": text, "spk": spk, "s": start, "e": end, "margin": margin}

        short = [word("hello", "a", 0, 1), word("word", "b", .9, 1.1, .01),
                 word("again", "a", 1.1, 2)]
        before = copy.deepcopy(short)
        changed, replies = grouping.reply_groups(short, 1.5, {"да"})
        self.assertEqual(short, before)
        self.assertEqual(replies[0]["words"], [0, 1, 2])
        self.assertEqual(changed[1]["spk"], "a")
        self.assertTrue(changed[1]["voice_doubt"])
        back = [word("hello", "a", 0, 1), word("да", "b", .9, 1.1), word("again", "a", 1.1, 2)]
        _, replies = grouping.reply_groups(back, 1.5, {"да"})
        self.assertEqual(replies[0]["words"], [0, 2])
        self.assertEqual(replies[0]["inserts"][0]["speaker"], "b")
        back[0]["w"] = "hello?"
        _, replies = grouping.reply_groups(back, 1.5, {"да"})
        self.assertEqual(len(replies), 3)

    def test_reply_log_reports_real_rules_without_text(self):
        words = [{"w": "secret", "spk": "a", "s": 0, "e": 1},
                 {"w": "word", "spk": "b", "s": 1, "e": 1.1, "margin": .01},
                 {"w": "more", "spk": "a", "s": 1.1, "e": 2}]
        _, replies, log = grouping.reply_groups(words, 1.5, {"да"}, with_log=True)
        self.assertEqual(replies[0]["words"], [0, 1, 2])
        self.assertIn({"decision": "merged", "reason": "short_low_margin",
                       "first_word_id": 1, "last_word_id": 1}, log)
        self.assertNotIn("secret", str(log))


if __name__ == "__main__":
    unittest.main()
