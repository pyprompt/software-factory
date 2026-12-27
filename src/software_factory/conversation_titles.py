from random import choice


def fantasy_title() -> str:
    return 'The ' + choice(('Lantern', 'Moon', 'Ember', 'Silver', 'Star', 'Mist')) + choice(
        ('forge', 'spire', 'haven', 'grove', 'reach', 'keep'),
    )


def idea_title(markdown: str) -> str:
    first_line = markdown.strip().partition('\n')[0]
    return first_line.lstrip('#').strip() or 'Untitled idea'
