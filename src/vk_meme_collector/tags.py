"""Tag value objects and name normalization."""

from dataclasses import dataclass
import unicodedata


@dataclass(frozen=True, slots=True)
class Tag:
    tag_id: int
    name: str
    normalized_name: str
    assignment_count: int = 0


def normalize_tag_name(value: str) -> tuple[str, str]:
    display_name = " ".join(value.split())
    if not 1 <= len(display_name) <= 40:
        raise ValueError("Имя тега должно содержать от 1 до 40 символов")
    allowed = lambda char: (
        char in {" ", "-", "\u200d"}
        or unicodedata.category(char)[0] in {"L", "N", "S", "M"}
    )
    if not all(allowed(char) for char in display_name):
        raise ValueError("Используйте буквы, цифры, пробелы, дефисы и эмодзи")
    normalized_name = display_name.casefold()
    if not 1 <= len(normalized_name) <= 40:
        raise ValueError("Имя тега должно содержать от 1 до 40 символов")
    return display_name, normalized_name
