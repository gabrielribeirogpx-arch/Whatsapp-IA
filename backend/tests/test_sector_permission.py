from app.services.sector_policy import evidence, window


def message(body, stamp="100"):
    return {"timestamp": stamp, "type": "text", "text": {"body": body}}


def test_only_explicit_scoped_grants():
    assert evidence(message("sim"), 101)["granted"] is None
    assert evidence(message("autorizo atendimento"), 101)["purpose"] == "service"
    assert evidence(message("AUTORIZO PESQUISA"), 101)["purpose"] == "survey"
    assert evidence(message(" AUTORIZO RETOMADA "), 101)["granted"]
    assert evidence(message("CANCELAR RETOMADA"), 101)["granted"] is False
    assert evidence(message("sair"), 101)["purpose"] == "all"
    assert evidence({"type": "status", "timestamp": "100"}, 101) is None


def test_bad_dates_never_authorize():
    for stamp in (None, "", "0", "wrong", "103"):
        assert evidence(message("AUTORIZO ATENDIMENTO", stamp), 102) is None
        assert evidence(message("SAIR", stamp), 102) == {
            "purpose": "all", "granted": False, "event_time": None,
        }


def test_service_window_excludes_deadline():
    assert window(100, 100 + 86400 - 1)
    assert not window(100, 100 + 86400)
    assert not window(100, 99)
    assert not window(None, 100)
