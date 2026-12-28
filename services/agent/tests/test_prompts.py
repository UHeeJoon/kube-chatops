from app.prompts import NO_SITE_NOTES, investigate_system


def test_site_notes_replace_the_environment_section():
    text = investigate_system("- 서비스: `orders` (주문 API)\n")
    assert "- 서비스: `orders` (주문 API)\n\n## 조사 방법" in text
    assert NO_SITE_NOTES not in text and "@@" not in text


def test_common_prompt_names_no_site():
    text = investigate_system()
    assert NO_SITE_NOTES in text and "@@" not in text
    for word in ("demo", "Demo", "홈랩"):
        assert word not in text, word
