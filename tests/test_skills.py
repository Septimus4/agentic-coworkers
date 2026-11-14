"""Skills are data on an agent version; malformed ones are dropped, never guessed."""

from coworkers.skills import as_lines, parse_lines, skills_of


def test_the_consoles_one_line_form_round_trips() -> None:
    text = (
        "Open a ticket | :ticket: | Open a ticket for this.\n"
        "Who owns this? | Find the owner.\n"
        "no separator, ignored\n"
        " | book | no label, ignored\n"
    )
    parsed = parse_lines(text)
    assert parsed == [
        {
            "id": "open-a-ticket",
            "label": "Open a ticket",
            "prompt": "Open a ticket for this.",
            "emoji": "ticket",
        },
        {"id": "who-owns-this", "label": "Who owns this?", "prompt": "Find the owner."},
    ]
    skills = skills_of({"skills": parsed})
    assert [(s.id, s.emoji) for s in skills] == [
        ("open-a-ticket", "ticket"),
        ("who-owns-this", None),
    ]
    assert parse_lines(as_lines({"skills": parsed})) == parsed


def test_an_agent_offers_a_bounded_number_of_well_formed_skills() -> None:
    many = [{"label": f"Skill {n}", "prompt": "Do it."} for n in range(20)]
    assert len(skills_of({"skills": many})) == 6
    assert skills_of({"skills": [{"label": "No prompt"}, {"prompt": "No label"}]}) == []
    assert skills_of({}) == []
