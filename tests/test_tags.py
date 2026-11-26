import importlib
import importlib.util

import pytest


def _tags_module():
    spec = importlib.util.find_spec("vk_meme_collector.tags")
    assert spec is not None, "vk_meme_collector.tags module is not implemented yet"
    return importlib.import_module("vk_meme_collector.tags")


def test_tag_name_normalization_collapses_spaces_and_casefolds() -> None:
    normalize_tag_name = _tags_module().normalize_tag_name

    assert normalize_tag_name("  Чёрный   юмор  ") == ("Чёрный юмор", "чёрный юмор")


@pytest.mark.parametrize("value", ["", "   ", "x" * 41])
def test_tag_name_validation_rejects_empty_and_long_values(value: str) -> None:
    normalize_tag_name = _tags_module().normalize_tag_name

    with pytest.raises(ValueError):
        normalize_tag_name(value)


def test_tag_name_validation_accepts_emoji_but_rejects_punctuation() -> None:
    normalize_tag_name = _tags_module().normalize_tag_name

    assert normalize_tag_name("котики 😺") == ("котики 😺", "котики 😺")
    with pytest.raises(ValueError):
        normalize_tag_name("котики, собаки")


def test_tag_name_validation_rejects_casefold_expansion_over_40_characters() -> None:
    normalize_tag_name = _tags_module().normalize_tag_name

    with pytest.raises(ValueError):
        normalize_tag_name("ß" * 40)
