"""Tests fuer die Entscheidungslog-Verdichtung (Backlog-Punkt 1)."""
import json
import os
import sys

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import entscheidungs_log as el  # noqa: E402


def test_aggregiere_tageskpi(tmp_path):
    p = tmp_path / "log.jsonl"
    p.write_text(
        '{"ts":"2026-11-28 10:00:00","soll_einschalten":true}\n'
        '{"ts":"2026-11-28 11:00:00","soll_einschalten":false}\n'
        '{"ts":"2026-11-27 10:00:00","soll_einschalten":true}\n',
        encoding="utf-8",
    )
    agg = el._aggregiere_tageskpi(str(p))
    assert agg["2026-11-28"] == {"count": 2, "ein": 1, "aus": 1}
    assert agg["2026-11-27"] == {"count": 1, "ein": 1, "aus": 0}


def test_schreibe_tageskpi_mergt(tmp_path, monkeypatch):
    monkeypatch.setattr(el, "TAGESKPI_DATEI", str(tmp_path / "kpi.jsonl"))
    el._schreibe_tageskpi({"2026-11-28": {"count": 2, "ein": 1, "aus": 1}})
    el._schreibe_tageskpi({"2026-11-27": {"count": 1, "ein": 1, "aus": 0}})
    tage = [json.loads(l)["tag"] for l in (tmp_path / "kpi.jsonl").read_text().splitlines()]
    assert "2026-11-28" in tage and "2026-11-27" in tage


def test_rotation_verdichtet_aelteste_generation(tmp_path, monkeypatch):
    """Die aelteste (gedroppte) Generation wird vor dem Loeschen verdichtet."""
    monkeypatch.setattr(el, "LOG_DATEI", str(tmp_path / "log.jsonl"))
    monkeypatch.setattr(el, "TAGESKPI_DATEI", str(tmp_path / "kpi.jsonl"))
    monkeypatch.setattr(el, "MAX_GENERATIONEN", 2)
    (tmp_path / "log.jsonl.old.2").write_text(
        '{"ts":"2026-11-01 10:00:00","soll_einschalten":true}\n', encoding="utf-8")
    (tmp_path / "log.jsonl.old.1").write_text(
        '{"ts":"2026-11-02 10:00:00","soll_einschalten":false}\n', encoding="utf-8")
    (tmp_path / "log.jsonl").write_text(
        '{"ts":"2026-11-03 10:00:00","soll_einschalten":true}\n', encoding="utf-8")

    el._rotiere()

    kpi = (tmp_path / "kpi.jsonl").read_text()
    assert "2026-11-01" in kpi, "die aelteste Generation wurde nicht verdichtet"
    # Die Rohdaten der aeltesten Generation sind weg (nur noch als KPI erhalten).
    assert "2026-11-01" not in (tmp_path / "log.jsonl.old.2").read_text()


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])