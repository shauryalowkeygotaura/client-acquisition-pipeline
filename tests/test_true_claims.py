"""No clinic runs the agent yet (persona.CLIENT_COUNT is 0), so no fallback text may say or imply one does."""
import re

from modules import bait, reply_handler, video_pitch, whatsapp


def test_whatsapp_fallback_does_not_claim_other_places_run_it(monkeypatch):
    out = []
    monkeypatch.setattr(whatsapp, "send_freeform", lambda to, text: out.append(text) or True)
    monkeypatch.setattr(whatsapp.time, "sleep", lambda s: None)
    assert whatsapp.send_pitch("919999999999", "dental")
    assert "set up the phone line for" not in " ".join(out).lower()


def test_no_reply_offers_a_recording_from_a_similar_clinic():
    assert not any("similar clinic" in t for t in reply_handler._OBJECTION_REBUTTALS.values())


def test_video_script_states_nothing_unchecked_about_the_clinic():
    script = video_pitch._fallback_script({"company_name": "Asha Dental", "niche": "dental"})
    text = " ".join([script["narration"], *(b["v"] for b in script["beats"])])
    assert not re.search(r"go unanswered|usually book somewhere else|every (?:call|one of)|no lost patient", text, re.I)
    assert "21-year-old" not in video_pitch._SCRIPT_RULES_STATIC


def test_no_subject_apology_says_the_clinic_has_a_phone_problem():
    assert not any("there is an answering machine problem" in a for _, a in bait.all_pairs())
