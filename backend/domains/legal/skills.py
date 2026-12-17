"""Legal controller skill registration.

Controller procedure is split by task. ``legal-core`` provides framing and
routing; focused skills carry research, audit, quotation, drafting and
source-reference procedure. Tool descriptions and results own field mechanics.
"""
from backend.ai.skills import Skill, register
from backend.domains.legal.instructions import (
    LEGAL_AUTHORITY_RESEARCH_CONTROLLER,
    LEGAL_CITATION_REVIEW_CONTROLLER,
    LEGAL_CORE_CONTROLLER,
    LEGAL_DRAFTING_CONTROLLER,
    LEGAL_DRAFTING_GUIDANCE,
    LEGAL_QUOTATION_REVIEW_CONTROLLER,
    LEGAL_SOURCE_REFERENCING_CONTROLLER,
)


LEGAL_CORE = Skill(
    id='legal-core',
    title='Legal core',
    description='Legal issue framing and routing.',
    triggers=('legal', 'strategy', 'review'),
    tools=('lookup_courtlistener_citations', 'search_legal_sources', 'read_authority'),
    capability='legal',
    controller=LEGAL_CORE_CONTROLLER,
)

LEGAL_AUTHORITY_RESEARCH = Skill(
    id='legal-authority-research',
    title='Legal authority research',
    description='Authority discovery, source reading and coverage.',
    triggers=('authority', 'case law', 'citation lookup', 'research'),
    tools=('lookup_courtlistener_citations', 'search_legal_sources', 'read_authority'),
    capability='legal',
    controller=LEGAL_AUTHORITY_RESEARCH_CONTROLLER,
    analysis=(
        'For each authority, distinguish identity, the passage actually read, and the proposition it '
        'supports. Disclose unread opinions, incomplete discovery and conflicts instead of treating a '
        'candidate or summary as established support.'
    ),
)

LEGAL_CITATION_REVIEW = Skill(
    id='legal-citation-review',
    title='Legal citation review',
    description='Citation audit accounting and completion.',
    triggers=('citation audit', 'citation review', 'verify citations'),
    tools=('lookup_courtlistener_citations', 'search_legal_sources', 'read_authority',
           'list_documents', 'complete_task'),
    capability='legal',
    controller=LEGAL_CITATION_REVIEW_CONTROLLER,
    analysis=(
        'For an audit item, assess identity, quotation wording, attribution, legal support and pinpoint '
        'separately. Do not infer application from lookup or reading, and keep an unconfirmed location '
        'unresolved.'
    ),
)

LEGAL_QUOTATION_REVIEW = Skill(
    id='legal-quotation-review',
    title='Legal quotation review',
    description='Quotation fidelity, attribution and opinion roles.',
    triggers=('quotation', 'quote check', 'attribution'),
    tools=('read_authority',),
    capability='legal',
    controller=LEGAL_QUOTATION_REVIEW_CONTROLLER,
)

LEGAL_DRAFTING = Skill(
    id='legal-drafting',
    title='Legal drafting',
    description='Legal document drafting and revision.',
    triggers=('draft', 'memo', 'brief', 'letter'),
    tools=('create_draft', 'revise_draft'),
    capability='legal',
    controller=LEGAL_DRAFTING_CONTROLLER,
    drafting=LEGAL_DRAFTING_GUIDANCE,
)

LEGAL_SOURCE_REFERENCING = Skill(
    id='legal-source-referencing',
    title='Legal source referencing',
    description='Source locations, pinpoints and page evidence.',
    triggers=('pinpoint', 'reporter page', 'location'),
    tools=('read_authority', 'read_sources'),
    capability='legal',
    controller=LEGAL_SOURCE_REFERENCING_CONTROLLER,
)

for skill in (
    LEGAL_CORE,
    LEGAL_AUTHORITY_RESEARCH,
    LEGAL_CITATION_REVIEW,
    LEGAL_QUOTATION_REVIEW,
    LEGAL_DRAFTING,
    LEGAL_SOURCE_REFERENCING,
):
    register(skill)
