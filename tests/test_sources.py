from app.services.sources import make_hook, parse_kp_detail, parse_kp_list_item


def test_parse_kp_list_item():
    d = parse_kp_list_item({
        "kinopoiskId": 435, "nameRu": "Зелёная миля", "nameEn": None, "nameOriginal": "The Green Mile",
        "ratingKinopoisk": 9.1, "ratingImdb": 8.6, "year": "1999", "type": "FILM",
        "genres": [{"genre": "драма"}, {"genre": "криминал"}, {"genre": "фэнтези"}],
        "posterUrl": "https://kp.example/p.jpg"})
    assert d.source_id == "435" and d.year == 1999 and d.genres == ["Драма", "Криминал", "Мистика"]
    assert d.original_title == "The Green Mile" and d.kp_rating == 9.1


def test_kp_list_item_without_poster_or_genres_is_skipped():
    assert parse_kp_list_item({"kinopoiskId": 1, "nameRu": "X", "genres": [{"genre": "документальный"}], "posterUrl": "u"}) is None
    assert parse_kp_list_item({"kinopoiskId": 1, "nameRu": "X", "genres": [{"genre": "драма"}]}) is None


def test_parse_kp_detail():
    r = parse_kp_detail({"description": "Первое предложение. Второе.", "filmLength": 189,
                         "ratingAgeLimits": "age16", "ratingKinopoiskVoteCount": 1000,
                         "webUrl": "https://www.kinopoisk.ru/film/435/"})
    assert r["age"] == "16+" and r["duration_min"] == 189 and r["short_hook"] == "Первое предложение."


def test_make_hook_truncates():
    assert len(make_hook("слово " * 100)) <= 175
