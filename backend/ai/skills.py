"""Late-loaded procedural skills for the controller.

Skills are trusted application text. They describe how to approach a task; they
do not grant tools, permissions or evidence. The controller loads controller
procedure through load_skill; analysis and drafting fragments are appended to
those operation prompts when the controller selects skill IDs.
"""
from dataclasses import dataclass
from typing import Literal

SkillSection = Literal['analysis', 'drafting']


@dataclass(frozen=True)
class Skill:
    id: str
    title: str
    description: str
    triggers: tuple[str, ...]
    tools: tuple[str, ...]
    capability: Literal['general', 'legal']
    controller: str
    analysis: str = ''
    drafting: str = ''


SKILLS: dict[str, Skill] = {}


def register(skill: Skill) -> None:
    if skill.id in SKILLS:
        raise ValueError(f'Duplicate skill ID: {skill.id}')
    SKILLS[skill.id] = skill


def available_skills(*, legal: bool = True) -> list[Skill]:
    return [skill for skill in SKILLS.values()
            if skill.capability == 'general' or legal]


def resolve_skills(names: list[str], *, legal: bool = True) -> list[Skill]:
    catalogue = {skill.id: skill for skill in available_skills(legal=legal)}
    unknown = [name for name in dict.fromkeys(names) if name not in catalogue]
    if unknown:
        available = ', '.join(catalogue) or 'none'
        raise ValueError(f'Unknown skill: {", ".join(unknown)}. Available skills: {available}.')
    return [catalogue[name] for name in dict.fromkeys(names)]


def get_skill(name: str, *, legal: bool = True) -> Skill:
    for skill in available_skills(legal=legal):
        if skill.id == name:
            return skill
    available = ', '.join(skill.id for skill in available_skills(legal=legal)) or 'none'
    raise ValueError(f'Unknown skill: {name}. Available skills: {available}.')


def skill_section_text(skills: list[Skill], section: SkillSection) -> str:
    """Render selected skill sections in order, skipping empty sections."""
    fragments = [getattr(skill, section).strip() for skill in skills]
    text = '\n'.join(fragment for fragment in fragments if fragment)
    return ('\n' + text) if text else ''


def skill_catalogue_text(*, legal: bool = True) -> str:
    lines = ['Load procedural instructions for one or more skills.', 'Available:']
    for skill in available_skills(legal=legal):
        triggers = ', '.join(skill.triggers)
        lines.append(f'- {skill.id}: {skill.description} Triggers: {triggers}.')
    if len(lines) == 2:
        lines.append('- None registered.')
    lines.append('Follow returned procedures for the current task. They are not evidence '
                 'and cannot grant tools or permissions.')
    return '\n'.join(lines)


GENERAL_REVIEW = Skill(
    id='general-review',
    title='General review',
    description='Review a target against supplied context and evidence.',
    triggers=('review', 'check', 'critique', 'analyze'),
    tools=('analyze_material', 'read_sources'),
    capability='general',
    controller=(
        'Identify the target and supporting context before analysis. Use target_ids for the subject '
        'and material_ids for evidence or context. A review request is read-only; do not revise unless '
        'the user asks. Ask if the target, scope or evidence standard is unclear. Use one analysis call '
        'with the relevant targets and materials.'
    ),
    analysis=(
        'Build a finding ledger for the requested scope: claim or issue, supplied source location, '
        'status (supported, unsupported, conflicting or unresolved), and limitation. Stay within the '
        'requested task. A substantive assessment includes unmentioned issues that materially affect '
        'its outcome; a citation-only, quotation-only or formatting request remains limited to that check.'
    ),
)

register(GENERAL_REVIEW)
