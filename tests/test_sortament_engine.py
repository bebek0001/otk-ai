from core.sortament_engine import find_candidates


def test_returns_multiple_steel_stock_families_for_square_envelope():
    rows = find_candidates((10, 20, 500), 7850)
    kinds = {row.kind for row in rows}
    assert {"Круг", "Квадрат", "Шестигранник", "Труба", "Труба профильная",
            "Полоса", "Уголок", "Швеллер", "Двутавр"}.issubset(kinds)


def test_candidates_are_preliminary_and_mass_is_calculated():
    rows = find_candidates((20, 20, 100), 7850)
    assert rows
    assert all(row.status == "Требует проверки" for row in rows)
    assert all(row.blank_mass_kg is None or row.blank_mass_kg > 0 for row in rows)


def test_invalid_or_missing_dimensions_return_empty():
    assert find_candidates(None) == []
    assert find_candidates((10, 20)) == []
    assert find_candidates((0, 20, 30)) == []


def test_density_validation_and_nonnegative_allowance():
    assert find_candidates((10, 10, 100), 100) == []
    rows = find_candidates((10, 10, 100), 7850, allowance_mm=5)
    assert rows
