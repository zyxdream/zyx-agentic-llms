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


def find_source_quote(body, quote, start=0, end=None, *, allow_whitespace=True):
    """Find exact wording in one original interval, changing only whitespace.

    Unlike navigation search, this never folds case, punctuation or hyphens.
    Return original half-open offsets, not positions in the normalized text.
    """
    if not quote or not quote.strip():
        return None
    end = len(body) if end is None else end
    exact = body.find(quote, start, end)
    if exact != -1:
        return exact, exact + len(quote)
    if not allow_whitespace:
        return None
    phrase = ' '.join(quote.split())
    characters, positions = [], []
    for index, original in enumerate(body[start:end], start):
        character = ' ' if original.isspace() else original
        if character == ' ' and characters and characters[-1] == ' ':
            continue
        characters.append(character)
        positions.append(index)
    match = ''.join(characters).find(phrase)
    if match == -1:
        return None
    return positions[match], positions[match + len(phrase) - 1] + 1

