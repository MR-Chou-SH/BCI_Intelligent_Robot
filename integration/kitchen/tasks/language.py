"""Canonical English commands, sequence-disambiguated coarse prompts, and controlled paraphrases."""
from __future__ import annotations

from .catalog import ATOMIC, HEAT, chain

SCHEMA = 'kitchen_language_annotations_v2'
OBJECT_NAMES = {
    'apple': 'apple',
    'pear': 'pear',
    'banana': 'banana',
    'tomato': 'tomato',
    'burger': 'hamburger',
    'hotdog': 'hot dog',
}
OBJECT_SYNONYMS = {
    'apple': ('apple', 'apple', 'red apple', 'apple'),
    'pear': ('pear', 'pear', 'green pear', 'pear'),
    'banana': ('banana', 'banana', 'ripe banana', 'banana'),
    'tomato': ('tomato', 'tomato', 'red tomato', 'tomato'),
    'burger': ('hamburger', 'burger', 'hamburger', 'burger'),
    'hotdog': ('hot dog', 'hot dog', 'hotdog', 'hot dog'),
}

# Variant 0 in every tuple MUST remain the exact canonical template used for evaluation and menu IDs.
PARAPHRASE_TEMPLATES: dict[str, tuple[str, ...]] = {
    'L1': (
        'Place the {fruit} directly on the serving tray.',
        'Put the {fruit} straight onto the wooden serving tray.',
        'Move the unwashed {fruit} directly onto the tray.',
        'Pick up the {fruit} and set it directly on the serving tray.',
    ),
    'L2': (
        'Wash the {fruit} and place it on the serving tray.',
        'Rinse the {fruit} in the sink basket for two seconds, then put it on the serving tray.',
        'Clean the {fruit} under running water and transfer it to the wooden tray.',
        'Wash the {fruit} until clean and set it on the serving tray.',
    ),
    'R1': (
        'Put the {food} in the microwave and close the door.',
        'Load the {food} into the microwave oven and shut the door.',
        'Place the {food} inside the microwave cavity, then push the door closed.',
        'Move the {food} into the microwave and close its door.',
    ),
    'R2': (
        'Take the {food} out of the microwave, place it on the serving tray, and close the door.',
        'Remove the {food} from the microwave, set it on the wooden tray, and shut the door.',
        'Retrieve the heated {food} onto the serving tray and push the microwave door closed.',
        'Unload the {food} from the microwave to the serving tray, then close the door.',
    ),
    'R3': (
        'Open the microwave door.',
        'Pull the microwave door open.',
        'Grasp the handle and open the microwave oven door.',
        'Swing open the closed microwave door.',
    ),
    'R4': (
        'Heat the {food} in the microwave, wait until it is ready, and open the door.',
        'Press the microwave start button to heat the {food}, wait for the green light, and open the door.',
        'Start heating the {food}, wait until heating finishes, then pull open the microwave door.',
        'Run the microwave to heat the {food} and open the door once ready.',
    ),
    'R5': (
        'Place the {food} directly on the serving tray.',
        'Put the {food} straight onto the wooden serving tray.',
        'Move the {food} directly onto the tray without heating it.',
        'Pick up the {food} carrier and set it directly on the serving tray.',
    ),
    'B1': (
        'Deliver the serving tray to the user with both arms.',
        'Carry the serving tray to the user table using both arms.',
        'Grasp both tray handles and deliver the wooden tray to the user.',
        'Use both arms to lift and place the serving tray onto the user table.',
    ),
    HEAT: (
        'Heat the {food} and place it on the serving tray.',
        'Warm the {food} in the microwave, transfer it to the serving tray, and close the door.',
        'Heat the {food} until ready, put it on the wooden tray, and shut the microwave door.',
        'Microwave the {food} and place the heated meal onto the serving tray.',
    ),
}

TEMPLATES = {skill: variants[0] for skill, variants in PARAPHRASE_TEMPLATES.items()}

SEQUENCE_LEADS = (
    'First, ',
    'Multi-step task: first, ',
    'In sequence, first ',
    'Complete all steps: first, ',
)
BRIDGE_FORMATS = (
    'Task: {coarse} Current step: {step}',
    'Overall goal: {coarse} Active stage: {step}',
    'Full plan: {coarse} Now execute: {step}',
    'Goal: {coarse} Current action: {step}',
)


def _format_template(template: str, case: dict, variant: int = 0) -> str:
    values = {}
    for slot, key in (('fruit', 'fruit'), ('food', 'meal')):
        if '{' + slot + '}' in template:
            target = case.get(key)
            if target not in OBJECT_NAMES:
                raise ValueError('MISSING_LANGUAGE_TARGET: ' + slot)
            names = OBJECT_SYNONYMS[target]
            values[slot] = names[variant % len(names)] if variant else OBJECT_NAMES[target]
    return template.format(**values)


def instruction(skill: str, case: dict, *, variant: int = 0) -> str:
    variants = PARAPHRASE_TEMPLATES[skill]
    return _format_template(variants[variant % len(variants)], case, variant=variant)


def instruction_variants(skill: str, case: dict) -> list[str]:
    """Return deduplicated semantically equivalent phrasings; index 0 is canonical."""
    seen = []
    for idx in range(len(PARAPHRASE_TEMPLATES[skill])):
        text = instruction(skill, case, variant=idx)
        if text not in seen:
            seen.append(text)
    return seen


def _lower_head(text: str) -> str:
    return text[0].lower() + text[1:] if text else text


def join_sequence(commands: list[str], *, explicit_lead: bool = False, variant: int = 0) -> str:
    """Join 1+ stage commands. When explicit_lead=True and len>=2, disambiguate token 0 from atomic prompts."""
    if not commands:
        raise ValueError('EMPTY_LANGUAGE_SEQUENCE')
    if len(commands) == 1:
        return commands[0]
    lead = SEQUENCE_LEADS[variant % len(SEQUENCE_LEADS)] if explicit_lead else ''
    first = lead + _lower_head(commands[0]) if explicit_lead else commands[0]
    result = [first]
    for i, command in enumerate(commands[1:], 1):
        is_last = i == len(commands) - 1
        if len(commands) > 2 and is_last:
            prefix = 'Finally, ' if variant % 2 == 0 else 'Lastly, '
        else:
            prefix = 'Then, ' if variant % 2 == 0 else 'Next, '
        result.append(prefix + _lower_head(command))
    return ' '.join(result)


def coarse_instruction(case: dict) -> str:
    """Canonical coarse instruction (preserved bit-for-bit for evaluation & case grouping)."""
    commands = [instruction(s, case, variant=0) for s in chain(case)]
    return join_sequence(commands, explicit_lead=False, variant=0)


def sequenced_coarse_instruction(case: dict, *, variant: int = 0) -> str:
    """Prefix-disambiguated coarse prompt so multi-stage starts never collide with single-stage stop prompts."""
    skills = list(chain(case))
    if len(skills) == 1 and case['task'] in ATOMIC:
        return instruction(skills[0], case, variant=variant)
    commands = [instruction(s, case, variant=variant) for s in skills]
    return join_sequence(commands, explicit_lead=True, variant=variant)


def coarse_instruction_variants(case: dict) -> list[str]:
    """Controlled multi-template coarse instructions; index 0 is sequenced canonical."""
    seen = []
    for idx in range(4):
        text = sequenced_coarse_instruction(case, variant=idx)
        if text not in seen:
            seen.append(text)
    return seen


def remaining_instruction(skills_suffix: list[str] | tuple[str, ...], case: dict, *, variant: int = 0) -> str:
    """Markov suffix instruction for the uncompleted remainder of an episode."""
    commands = [instruction(s, case, variant=variant) for s in skills_suffix]
    return join_sequence(commands, explicit_lead=len(commands) > 1, variant=variant)


def remaining_instruction_variants(skills_suffix: list[str] | tuple[str, ...], case: dict) -> list[str]:
    """Controlled multi-template Markov suffix instructions; index 0 is canonical."""
    seen = []
    for idx in range(4):
        text = remaining_instruction(skills_suffix, case, variant=idx)
        if text not in seen:
            seen.append(text)
    return seen


def hierarchical_bridge_instruction(coarse_text: str, step_text: str, *, variant: int = 0) -> str:
    """Goal + Current Step bridge prompt connecting full-task intent to active atomic execution."""
    fmt = BRIDGE_FORMATS[variant % len(BRIDGE_FORMATS)]
    return fmt.format(coarse=coarse_text, step=step_text)
