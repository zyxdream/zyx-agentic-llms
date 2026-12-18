"""Evidence matching changes whitespace only and returns original coordinates."""
import pytest

from backend.util.source_matching import find_source_quote


@pytest.mark.parametrize('spacing', ['\n', '\r\n', '\t  ', '\u00a0'])
def test_quote_whitespace_maps_to_the_unchanged_original(spacing):
    original = spacing.join(['Notice', 'within', '30', 'days.'])
    body = 'Before. ' + original + ' After.'
    start, end = find_source_quote(body, 'Notice within 30 days.')
    assert (start, end) == (8, 8 + len(original))
    assert body[start:end] == original


@pytest.mark.parametrize('quote', [
    'notice is required within 30 days.',
    'Notice is required within 31 days.',
    'Notice is not required within 30 days.',
    'Notice is required within 30 days!',
    'Notice is required ... 30 days.',
    'Notice is required within [30] days.',
    'Notice is required within 30days.',
])
def test_quote_matching_does_not_change_wording_or_punctuation(quote):
    assert find_source_quote('Notice\nis required within\t30 days.', quote) is None


def test_literal_match_keeps_priority_over_an_earlier_whitespace_match():
    body = 'Notice\nrequired. Then Notice required.'
    span = find_source_quote(body, 'Notice required.')
    assert span == (body.rindex('Notice'), len(body))


@pytest.mark.parametrize('body,quote', [
    ('Notice is “required”.', 'Notice is "required".'),
    ('Fees—not costs.', 'Fees-not costs.'),
    ('The parties must co\u00adoperate.', 'The parties must cooperate.'),
])
def test_quote_matching_does_not_use_navigation_typography_normalization(body, quote):
    assert find_source_quote(body, quote) is None


def test_quote_matching_is_bounded_to_one_original_interval():
    body = 'Before. Notice\nrequired. After.'
    assert find_source_quote(body, 'Notice required.', 8, 14) is None
    assert find_source_quote(body, 'Notice required.', 8, 24, allow_whitespace=False) is None
    assert find_source_quote(body, ' \t\n ') is None
