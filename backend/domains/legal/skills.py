"""Legal controller skill registration.

The detailed legal playbook is late-loaded through ``legal-core``. The static
legal banner only helps the controller recognise legal work and choose the
evidence path; it does not replace the loaded procedure.
"""
from backend.ai.skills import Skill, register
from backend.domains.legal.instructions import LEGAL_CORE_CONTROLLER


LEGAL_CORE = Skill(
    id='legal-core',
    title='Legal core',
    description='Legal issue framing, evidence strategy, authority roles and uncertainty.',
    triggers=(
        'legal', 'citation', 'case law', 'statute', 'authority',
        'quotation', 'court', 'legal review',
    ),
    tools=('lookup_authorities', 'search_legal_sources', 'read_authority'),
    capability='legal',
    controller=LEGAL_CORE_CONTROLLER,
)

register(LEGAL_CORE)
