# SPDX-License-Identifier: Apache-2.0
"""The §16 ↔ ask_user bridge: question cards, structured answers, and the units decision
round-trip with reuse (freecad.Oscar.recon.askwire). Pure python — the ``ask`` seam is a lambda."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))   # oscar
sys.path.insert(0, os.path.dirname(__file__))                        # tests/support
from support import isolation  # noqa: E402

isolation.isolate_process()

from freecad.Oscar import askuser  # noqa: E402
from freecad.Oscar.recon import askwire  # noqa: E402
from freecad.Oscar.recon.approve import AnswerStore  # noqa: E402

MISMATCH = {"status": "POSSIBLE_MM_INCH_MISMATCH", "dims_source": [185.0, 12.0, 200.0],
            "source_unit_note": "STL stores no unit metadata", "evidence": "inch grid exact"}
AMBIGUOUS = {"status": "SCALE_AMBIGUOUS", "dims_source": [10.0, 10.0, 10.0]}


def store():
    return AnswerStore(os.path.join(isolation.fresh_dir(), "a"), "proj-1")


class CardTest(unittest.TestCase):
    def test_a_units_question_becomes_a_valid_card_with_the_recommended_likeliest(self):
        from freecad.Oscar.recon.approve import approval_triggers, build_question

        trigger = approval_triggers({"units": MISMATCH})[0]
        card = askwire.card_from_question(build_question(trigger))
        normalized, err = askuser.validate_question(card)
        self.assertEqual(err, card and "")
        labels = [o["label"] for o in normalized["options"]]
        # [MM, cm, m, inch, ft]: the numbers are exact inch multiples written in mm (an inch design
        # exported in mm), so mm is the evidence-backed reading. Inch used to be marked, and its
        # label showed the numbers divided by 25.4 — choosing it built the part x25.4 (measured
        # in the live GUI). Every label now states the size that choice builds.
        self.assertEqual([o["likeliest"] for o in normalized["options"]],
                         [True, False, False, False, False], labels)
        self.assertTrue(normalized["allow_free_text"])
        self.assertIn("inch", normalized["subtitle"] + normalized["title"])
        self.assertEqual(labels[0], "mm — the mesh numbers are mm: the part is 185 × 12 × 200 mm")
        self.assertIn("the part is 4699 × 304.8 × 5080 mm", labels[3])   # [mm, cm, m, inch, ft]

    def test_a_worn_feature_question_marks_the_proposal_likeliest(self):
        question = {"title": "Confirm hole_d1", "reason": "worn/out-of-round feature",
                    "measured": 7.92, "proposal": 8.0, "tolerance": 0.1, "confidence": 0.55,
                    "options": [{"key": "accept", "label": "Accept the proposal (8)"},
                                {"key": "retain_measured", "label": "Retain the measured value (7.92)"},
                                {"key": "other_value", "label": "Provide another value"}]}
        card = askwire.card_from_question(question)
        normalized, err = askuser.validate_question(card)
        self.assertEqual(err, "")
        self.assertTrue(normalized["options"][0]["likeliest"])
        self.assertIn("8", normalized["options"][0]["label"])
        self.assertEqual(len(normalized["options"]), 2)                  # other → free text

    def test_structured_answers_map_back_to_choices(self):
        question = {"options": [{"key": "mm", "label": "mm"}, {"key": "inch", "label": "inch"},
                                {"key": "other_value", "label": "other"}]}
        self.assertEqual(askwire.answer_from_structured({"answer": "mm", "index": 0}, question),
                         {"choice": "mm", "value": None})
        self.assertEqual(askwire.answer_from_structured({"answer": "Metres", "index": -1, "value": "m"},
                                                        question),
                         {"choice": "other_value", "value": "m"})

    def test_custom_unit_answers_normalize_only_supported_units(self):
        from freecad.Oscar.recon.approve import CHOICE_OTHER

        self.assertEqual(askwire._unit_of(CHOICE_OTHER, "centimeters"), "cm")
        self.assertEqual(askwire._unit_of(CHOICE_OTHER, '"'), "inch")
        self.assertEqual(askwire._unit_of(CHOICE_OTHER, "feet"), "ft")
        self.assertEqual(askwire._unit_of(CHOICE_OTHER, "meters"), "m")
        self.assertIsNone(askwire._unit_of(CHOICE_OTHER, "cubits"))


class ResolveUnitsTest(unittest.TestCase):
    def test_a_gate_free_report_never_asks(self):
        unit, outcome = askwire.resolve_units({"status": "UNIT_KNOWN"}, ask=lambda c: (_ for _ in ()).throw(
            AssertionError("must not ask")), store=store())
        self.assertEqual((unit, outcome["decision"]), (None, "not_required"))

    def test_the_card_is_asked_the_answer_applied_and_then_reused_without_asking(self):
        s = store()
        asked = []

        def ask(card):
            asked.append(card)
            index = next(i for i, o in enumerate(card["options"]) if o["label"].startswith("inch"))
            return {"answer": "inch", "index": index}

        unit, outcome = askwire.resolve_units(MISMATCH, ask=ask, store=s)
        self.assertEqual(unit, "inch")
        self.assertEqual(outcome["decision"], "answered")
        self.assertEqual(len(asked), 1)
        recorded = s.lookup("units")
        self.assertEqual(recorded["choice"], "inch")

        unit2, outcome2 = askwire.resolve_units(MISMATCH, ask=lambda c: (_ for _ in ()).throw(
            AssertionError("must reuse, not re-ask")), store=s)
        self.assertEqual((unit2, outcome2["decision"], outcome2["reused"]), ("inch", "answered", True))

    def test_a_different_mesh_digest_does_not_reuse_the_prior_units_answer(self):
        s = store()
        calls = []

        def choose(label):
            def ask(card):
                calls.append(label)
                index = next(i for i, option in enumerate(card["options"])
                             if option["label"].startswith(label))
                return {"answer": label, "index": index}
            return ask

        first, _ = askwire.resolve_units(MISMATCH, ask=choose("inch"), store=s, scope="mesh-a")
        same, reused = askwire.resolve_units(MISMATCH, ask=lambda _card: self.fail("must reuse"),
                                             store=s, scope="mesh-a")
        other, fresh = askwire.resolve_units(MISMATCH, ask=choose("mm"), store=s, scope="mesh-b")
        self.assertEqual((first, same, other), ("inch", "inch", "mm"))
        self.assertTrue(reused["reused"])
        self.assertFalse(fresh["reused"])
        self.assertEqual(calls, ["inch", "mm"])

    def test_unsupported_custom_unit_is_rejected_and_not_persisted(self):
        s = store()
        unit, outcome = askwire.resolve_units(
            MISMATCH, ask=lambda _card: {"answer": "cubits", "index": -1, "value": "cubits"},
            store=s, scope="mesh-a")
        self.assertIsNone(unit)
        self.assertEqual(outcome["decision"], "invalid_answer")
        self.assertEqual(s._load()["answers"], {})

    def test_a_typed_answer_becomes_the_unit_value(self):
        unit, outcome = askwire.resolve_units(AMBIGUOUS, store=store(),
                                              ask=lambda card: {"answer": "centimetres", "index": -1,
                                                                "value": "cm"})
        self.assertEqual(unit, "cm")
        self.assertEqual(outcome["decision"], "answered")

    def test_headless_is_the_honest_denial(self):
        unit, outcome = askwire.resolve_units(MISMATCH, ask=None, store=store())
        self.assertIsNone(unit)
        self.assertEqual(outcome["decision"], "needs_input")

    def test_a_failing_card_denies_rather_than_falls_back(self):
        def boom(card):
            raise RuntimeError("no surface")

        unit, outcome = askwire.resolve_units(MISMATCH, ask=boom, store=store())
        self.assertIsNone(unit)
        self.assertEqual(outcome["decision"], "ask_failed")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


AMBIGUOUS_CLASSIFICATION = {"class": "organic_or_hybrid", "confidence": 0.0,
                            "alternatives": ["prismatic_extrusion"],
                            "evidence": {"plane_share": 0.51, "rotational_share": 0.03}}
CLEAR_CLASSIFICATION = {"class": "prismatic", "confidence": 0.85}


class ResolveInterpretationTest(unittest.TestCase):
    def test_a_clear_winner_never_asks(self):
        unit, outcome = askwire.resolve_interpretation(
            CLEAR_CLASSIFICATION, ask=lambda c: (_ for _ in ()).throw(AssertionError("must not ask")),
            store=store())
        self.assertEqual((unit, outcome["decision"]), (None, "not_required"))

    def test_the_measured_winner_is_the_likeliest_card_option(self):
        cards = []

        def ask(card):
            cards.append(card)
            keep = next(i for i, o in enumerate(card["options"])
                        if "Retain" in o["label"] or "organic" in o["label"])
            return {"answer": card["options"][keep]["label"], "index": keep}

        preferred, outcome = askwire.resolve_interpretation(AMBIGUOUS_CLASSIFICATION, ask=ask, store=store())
        self.assertEqual(outcome["decision"], "answered")
        self.assertIsNone(preferred)                       # retain: measured winner stands
        normalized, err = askuser.validate_question(cards[0])
        self.assertEqual(err, "")
        marked = [o["label"] for o in normalized["options"] if o["likeliest"]]
        self.assertEqual(len(marked), 1)
        self.assertIn("organic_or_hybrid", marked[0])      # the evidence winner is the default

    def test_accepting_the_alternative_switches_the_route_for_this_run(self):
        def ask(card):
            i = next(i for i, o in enumerate(card["options"])
                     if o["label"].startswith("Accept"))
            return {"answer": "accept", "index": i}

        preferred, _outcome = askwire.resolve_interpretation(AMBIGUOUS_CLASSIFICATION, ask=ask, store=store())
        self.assertEqual(preferred, "prismatic")           # prismatic_extrusion -> prismatic

    def test_the_answer_is_recorded_and_then_reused_without_asking(self):
        s = store()

        def accept(card):
            i = next(i for i, o in enumerate(card["options"]) if o["label"].startswith("Accept"))
            return {"answer": "Accept", "index": i}

        askwire.resolve_interpretation(AMBIGUOUS_CLASSIFICATION, ask=accept, store=s)
        preferred, outcome = askwire.resolve_interpretation(
            AMBIGUOUS_CLASSIFICATION, ask=lambda c: (_ for _ in ()).throw(AssertionError("reuse, do not ask")),
            store=s)
        self.assertEqual((preferred, outcome["decision"], outcome["reused"]),
                         ("prismatic", "answered", True))

    def test_a_different_mesh_digest_does_not_reuse_the_prior_route_decision(self):
        s = store()
        ask_count = []

        def accept(card):
            ask_count.append(1)
            i = next(i for i, option in enumerate(card["options"])
                     if option["label"].startswith("Accept"))
            return {"answer": "accept", "index": i}

        first, _ = askwire.resolve_interpretation(
            AMBIGUOUS_CLASSIFICATION, ask=accept, store=s, scope="mesh-a")
        second, outcome = askwire.resolve_interpretation(
            AMBIGUOUS_CLASSIFICATION, ask=accept, store=s, scope="mesh-b")
        self.assertEqual((first, second), ("prismatic", "prismatic"))
        self.assertFalse(outcome["reused"])
        self.assertEqual(len(ask_count), 2)

    def test_headless_and_failed_cards_never_switch_the_route(self):
        preferred, outcome = askwire.resolve_interpretation(AMBIGUOUS_CLASSIFICATION, ask=None, store=store())
        self.assertIsNone(preferred)
        self.assertEqual(outcome["decision"], "needs_input")

        def boom(card):
            raise RuntimeError("no surface")

        preferred, outcome = askwire.resolve_interpretation(AMBIGUOUS_CLASSIFICATION, ask=boom, store=store())
        self.assertIsNone(preferred)
        self.assertEqual(outcome["decision"], "ask_failed")


# --------------------------------------------------------------------------- 11.3 / 11.5 the routing of an answer


class AnswerRoutingTest(unittest.TestCase):
    """``answer_mismatch`` / ``bare_answer``: an answer record is judged by the chat and the turn the
    registry stamped it for, and only the decision itself is kept."""

    STAMPED = {"answer": "mm", "index": 0, "request_id": "r-1", "conversation_id": "chat-b",
               "run_id": "turn-1", "answered_ts": 1.0}

    def test_an_answer_stamped_for_another_chat_or_another_turn_is_stale(self):
        self.assertEqual(askwire.answer_mismatch(self.STAMPED, conversation_id="chat-a", turn_id="turn-1"),
                         "that answer was given in another chat (chat-b)")
        mine = {**self.STAMPED, "conversation_id": "chat-a"}
        self.assertEqual(askwire.answer_mismatch(mine, conversation_id="chat-a", turn_id="turn-2"),
                         "that answer was given for another turn of this chat (turn-1)")
        self.assertEqual(askwire.answer_mismatch(mine, conversation_id="chat-a", turn_id="turn-1"), "")

    def test_an_answer_without_stamps_is_not_judged_and_the_tools_text_form_is_read(self):
        for plain in ({"answer": "mm", "index": 0}, {}, None, "no structured answer here"):
            self.assertEqual(askwire.answer_mismatch(plain, conversation_id="chat-a", turn_id="turn-1"), "", plain)
        text = 'USER ANSWERED:\nWhich unit?\nA: mm (option 0)\nstructured answer: {"answer": "mm", "index": 0, "conversation_id": "chat-b"}'
        self.assertEqual(askwire.answer_mismatch(text, conversation_id="chat-a", turn_id="turn-1"),
                         "that answer was given in another chat (chat-b)")

    def test_the_bare_answer_drops_the_routing(self):
        self.assertEqual(askwire.bare_answer(self.STAMPED), {"answer": "mm", "index": 0})
        typed = {"answer": "inches", "index": -1, "value": "inches", "conversation_id": "chat-a",
                 "run_id": "turn-1", "answered_ts": 2.0}
        self.assertEqual(askwire.bare_answer(typed), {"answer": "inches", "index": -1, "value": "inches"})
        self.assertEqual(askwire.bare_answer('structured answer: {"answer": "x", "index": 1}'),
                         {"answer": "x", "index": 1})
        self.assertEqual(askwire.bare_answer(None), {})


class FiveUnitAnswerTest(unittest.TestCase):
    """The conversational brief's phase 3: metres and feet are first-class unit answers — chosen
    from the card's options or typed as a custom value; an unknown unit is still refused, never
    guessed."""

    def test_all_five_units_are_valid_choices(self):
        for unit in ("mm", "cm", "m", "inch", "ft"):
            self.assertEqual(askwire._unit_of(unit, None), unit)

    def test_custom_metre_and_foot_aliases_normalize(self):
        from freecad.Oscar.recon.approve import CHOICE_OTHER

        self.assertEqual(askwire._unit_of(CHOICE_OTHER, "m"), "m")
        self.assertEqual(askwire._unit_of(CHOICE_OTHER, "metres"), "m")
        self.assertEqual(askwire._unit_of(CHOICE_OTHER, "ft."), "ft")
        self.assertEqual(askwire._unit_of(CHOICE_OTHER, "foot"), "ft")

    def test_the_units_question_offers_all_five_units_and_other(self):
        from freecad.Oscar.recon import approve

        trigger = approve._trigger(approve.RULE_UNITS, "units",
                                   reason="units undeterminable", evidence=[], threshold="known",
                                   actual=approve.SCALE_AMBIGUOUS, measured={})
        payload = approve.build_question(dict(trigger, dims=[190.5, 12.7, 50.8],
                                              unit_status=approve.SCALE_AMBIGUOUS))
        self.assertEqual([o["key"] for o in payload["options"]],
                         ["mm", "cm", "m", "inch", "ft", "other_value"])
