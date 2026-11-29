"""Formatting-tolerant search with offsets in unchanged original text."""

_SEARCH_TYPOGRAPHY = str.maketrans({
    '‘': "'", '’': "'", '“': '"', '”': '"',
    '‐': '-', '‑': '-', '‒': '-', '–': '-', '—': '-', '―': '-',
})


def normalized_source_search(text):
    """Normalize formatting for search only, retaining original character positions."""
    characters, positions = [], []
    for index, character in enumerate(text):
        if character == '\u00ad':  # Invisible discretionary hyphen, not an ordinary hyphen.
            continue
        value = ' ' if character.isspace() else character.translate(_SEARCH_TYPOGRAPHY).casefold()
        for normalized in value:
            if normalized == ' ' and characters and characters[-1] == ' ':
                continue
            characters.append(normalized)
            positions.append(index)
    return ''.join(characters), positions


def find_source_phrase(body, query, start):
    phrase, _ = normalized_source_search(query)
    phrase = phrase.strip()
    if not phrase:
        return None
    searchable, positions = normalized_source_search(body[start:])
    match = searchable.find(phrase)
    if match == -1:
        return None
    return start + positions[match], start + positions[match + len(phrase) - 1] + 1

