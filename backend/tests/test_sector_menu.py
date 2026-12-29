from types import SimpleNamespace

import pytest

from app.services import sector_menu


RULE = SimpleNamespace(enabled=True, revision=3, options=list(range(10, 16)), fallback=11)
NAMES = {key: f"Equipe {key}" for key in RULE.options}


def test_visible_codes_match_routes():
    prompt = sector_menu.render(RULE, NAMES)
    for i, target in enumerate(RULE.options, 1):
        code = f"SETOR 3.{i}"
        assert code + " · " + NAMES[target] in prompt
        assert sector_menu.choose(RULE, NAMES, code)[0] == target


@pytest.mark.parametrize("choice", ["SETOR 2.3", "SETOR 3.7", "setor humano", "SETOR ?", "SETOR 3.1 extra"])
def test_unmatched_option_never_resolves_as_a_position(choice):
    assert sector_menu.choose(RULE, NAMES, choice)[0] == RULE.fallback


def test_unavailable_team_and_missing_fallback():
    assert sector_menu.choose(RULE, {}, "SETOR 3.1")[0] is None
    assert sector_menu.render(RULE, {}) is None
    assert sector_menu.choose(RULE, NAMES, "1") is None
    assert sector_menu.choose(RULE, NAMES, "SAIR") is None


def test_menu_disabled_by_default(monkeypatch):
    monkeypatch.delenv("WAZZA_SECTOR_MENU", raising=False)
    assert not sector_menu.enabled()
