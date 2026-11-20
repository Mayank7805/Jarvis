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
