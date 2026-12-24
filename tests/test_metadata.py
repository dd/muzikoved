from muzikoved.metadata import apply_genre_rules, genre_key


def test_genre_key_ignores_case_and_punctuation():
    assert genre_key("Punk-Rock") == genre_key("punk rock") == genre_key("PunkRock")
    assert genre_key("Пост-панк") != genre_key("панк")


def test_genre_rules_merge_drop_and_deduplicate():
    rules = {genre_key("punk rock"): "Punk", genre_key("seen live"): ""}
    assert apply_genre_rules(["Punk-Rock", "punk", "seen live", "Rock"], rules) == ["Punk", "Rock"]
