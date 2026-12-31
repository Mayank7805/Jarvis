from core.text import (SentenceSplitter, clean_for_speech, detect_language, has_word, language_instruction,
                       limit_sentences, parse_ordinal, split_sentences)


def test_detect_language():
    assert detect_language("What is the weather today?") == "en"
    assert detect_language("भारत की राजधानी क्या है?") == "hi"
    assert detect_language("mujhe ek joke sunao yaar") == "hinglish"
    assert detect_language("kya haal hai") == "hinglish"
    assert detect_language("open the main menu") == "en"  # 'main' alone isn't enough
    assert "Devanagari" in language_instruction("hi")


def test_clean_for_speech_strips_markdown():
    md = "**Sure!** Here's a list:\n- item one\n- item `two`\n[link](https://x.com) and https://example.com 🚀"
    out = clean_for_speech(md)
    assert "*" not in out and "-" not in out and "http" not in out and "`" not in out and "🚀" not in out
    assert "item one" in out and "link" in out


def test_sentence_splitter_streaming():
    sp = SentenceSplitter()
    got = sp.feed("Hello there. How ") + sp.feed("are you? I am") + sp.feed(" fine.")
    got += sp.flush()
    assert got == ["Hello there.", "How are you?", "I am fine."]


def test_hindi_danda_splits():
    assert split_sentences("नमस्ते। आप कैसे हैं?") == ["नमस्ते।", "आप कैसे हैं?"]


def test_limit_sentences():
    assert limit_sentences("One. Two. Three.", 2) == "One. Two."


def test_parse_ordinal():
    assert parse_ordinal("tell me more about the second news") == 1
    assert parse_ordinal("expand story 3") == 2
    assert parse_ordinal("doosri khabar batao") == 1
    assert parse_ordinal("the last one") == -1
    assert parse_ordinal("tell me more") is None


def test_has_word_is_whole_word():
    assert has_word("take a note", "note")
    assert not has_word("open notepad", "note")
    assert not has_word("open the program", "ram")


def test_romanize_hindi_for_the_single_voice():
    from core.text import romanize_hindi
    assert romanize_hindi("नमस्ते सर, आज मौसम अच्छा है।") == "namaste sir, aaj mausam achchha hai."
    assert romanize_hindi("क्या हाल है? धन्यवाद") == "kya haal hai? dhanyavaad"
    assert romanize_hindi("माफ़ कीजिए") == "maaf keejiye"
    assert romanize_hindi("Chrome खोल दिया") == "Chrome khol diya"
    assert romanize_hindi("Already Hinglish, sir") == "Already Hinglish, sir"


def test_hindi_goes_to_the_hindi_voice_and_english_to_ava():
    from core.tts import TTS
    tts = TTS(voice="en-US-AvaMultilingualNeural", hindi_voice="hi-IN-SwaraNeural")
    used = []
    tts._synthesize_parts = lambda loop, text, early_split, emit, voice=None: used.append((voice, text)) or 0
    tts._sapi_speak = lambda text, u: None
    tts.speak_stream(["Done, I've opened Chrome.", "जी सर, TV on कर दिया।"])
    assert used == [("en-US-AvaMultilingualNeural", "Done, I've opened Chrome."),
                    ("hi-IN-SwaraNeural", "जी सर, TV on कर दिया।")]     # Swara reads the Devanagari as written


def test_without_a_hindi_voice_hindi_is_read_in_roman():
    from core.tts import TTS
    tts = TTS(voice="en-IN-PrabhatNeural", hindi_voice="")
    used, sapi = [], []
    tts._synthesize_parts = lambda loop, text, early_split, emit, voice=None: used.append((voice, text)) or 0
    tts._sapi_speak = lambda text, u: sapi.append(text)
    tts.speak_stream(["ठीक है"])
    assert used == [("en-IN-PrabhatNeural", "theek hai")] and sapi == ["theek hai"]


def test_offline_voice_gets_hindi_in_roman():
    from core.tts import TTS
    tts = TTS()
    sapi = []
    tts._synthesize_parts = lambda loop, text, early_split, emit, voice=None: 0    # edge-tts unreachable
    tts._sapi_speak = lambda text, u: sapi.append(text)
    tts.speak_stream(["ठीक है, हो गया।"])
    assert sapi == ["theek hai, ho gaya."]


def test_replies_are_shown_in_roman_hinglish():
    from core.text import hinglish_for_display
    assert hinglish_for_display("जी सर, TV on कर दिया। और कुछ चाहिए?") == "Ji sir, TV on kar diya. Aur kuchh chaahiye?"
    assert hinglish_for_display("Done, sir.") == "Done, sir."
    assert hinglish_for_display("") == ""


def test_tts_skips_unspeakable_text_and_keeps_online_voice():
    from core.tts import TTS
    tts = TTS()
    seen, sapi = [], []

    def synth(loop, text, early_split, emit, voice=None):
        seen.append(text)
        return 1 if text != "Weird" else 0
    tts._synthesize_parts = synth
    tts._sapi_speak = lambda text, u: sapi.append(text)
    tts._play_chain = lambda path, q, u: None
    tts.speak_stream(["...", "—", "Ji sir.", "Weird"])
    assert seen == ["Ji sir.", "Weird"] and sapi == ["Weird"]


def test_roman_spelling_drops_the_unspoken_a():
    from core.text import romanize_hindi
    words = {"सकती": "sakti", "आपने": "aapne", "करती": "karti", "मुझसे": "mujhse", "कमरा": "kamra",
             "बचपन": "bachpan", "समझ": "samajh", "समय": "samay", "घर": "ghar", "नमस्ते": "namaste",
             "मौसम": "mausam", "चाहिए": "chaahiye", "न": "na"}
    assert {w: romanize_hindi(w) for w in words} == words


def test_display_fixes_unspaced_sentences():
    from core.text import hinglish_for_display
    assert hinglish_for_display("नहीं देख सकती, सर।आपने बताया नहीं।") == "Nahi dekh sakti, sir. Aapne bataaya nahi."
    assert hinglish_for_display('उसने कहा, "जी नहीं।"') == 'Usne kaha, "ji nahi."'
    assert hinglish_for_display("Done, sir.Chrome is open.") == "Done, sir. Chrome is open."


def test_unspaced_danda_still_ends_a_sentence():
    assert split_sentences("जी सर।आपका काम हो गया।") == ["जी सर।", "आपका काम हो गया।"]
    sp = SentenceSplitter()
    assert sp.feed("जी सर।आप") == ["जी सर।"]


def test_everyday_commands_count_as_hinglish():
    assert detect_language("chrome khol do aur youtube chalao") == "hinglish"
    assert detect_language("Can you do it now") == "en"


def test_hindi_replies_are_asked_for_in_devanagari_with_feminine_forms():
    from core.text import language_reminder
    assert "Devanagari" in language_instruction("hinglish") and "सकती" in language_instruction("hinglish")
    assert "Devanagari" in language_reminder("hi") and language_reminder("en") == ""
