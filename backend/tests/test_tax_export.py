"""Export for the tax return: annex 2 numbers (code D, rows 207-209) and every sale."""

import csv
import io

import pytest
from conftest import make_account
from t212_csv import csv_bytes, row
from test_scenario import load_scenario
from test_upload import upload


@pytest.fixture
def scenario(client, db):
    return load_scenario(client, db)


def export(client, year, fmt="csv", **params):
    query = "&".join(f"{k}={v}" for k, v in {"year": year, "format": fmt, **params}.items())
    r = client.get(f"/portfolio/tax/export?{query}")
    assert r.status_code == 200, r.text
    return r


def parse(r) -> list[list[str]]:
    assert r.content.startswith(b"\xef\xbb\xbf")  # BOM, so a Czech Excel reads the diacritics
    return list(csv.reader(io.StringIO(r.content.decode("utf-8-sig")), delimiter=";"))


def section(rows, title):
    """The rows of a section: from the line after its title to the next empty line."""
    start = rows.index([title]) + 1
    end = next(i for i in range(start, len(rows)) if not rows[i])
    return rows[start:end]


def test_annex_2_numbers_and_sales(scenario):
    r = export(scenario, 2026)
    assert r.headers["content-disposition"] == 'attachment; filename="danovy-podklad-2026-cnb.csv"'
    rows = parse(r)
    annex = section(rows, "Příloha č. 2, oddíl 2 – ostatní příjmy podle § 10")
    # income = DDD 3 225 + EEE 1 176 000; expenses = 2 320 + 1 100 000 + 205 (see test_scenario)
    assert annex[1] == ["Prodej cenných papírů", "D", "1179225,00", "1102525,00", "76700,00"]
    assert annex[3][0::2] == ["207", "1179225,00"] and annex[3][3] == "1179225"
    assert annex[4][0::2] == ["208", "1102525,00"]
    assert annex[5][0::2] == ["209", "76700,00"] and annex[5][3] == "76700"
    assert annex[6][1:3] == ["Osvobozené tržby (pro informaci)", "3360,00"]  # CCC, time test

    taxable = section(rows, "Zdanitelné prodeje")
    assert [t[1] for t in taxable[1:]] == ["DDD", "EEE"]
    eee = dict(zip(taxable[0], taxable[2], strict=True))
    assert eee["Kurz prodeje (Kč)"] == "21,0000" and eee["Kurz nákupu (Kč)"] == "22,0000"
    assert eee["Příjem (Kč)"] == "1176000,00" and eee["Nabývací cena (Kč)"] == "1100000,00"
    assert eee["Výdaje celkem (Kč)"] == "1100205,00" and eee["Zisk (Kč)"] == "75795,00"
    assert eee["ISIN"] == "US_EEE" and eee["Stav"] == "zdanitelné"
    exempt = section(rows, "Osvobozené prodeje")
    ccc = dict(zip(exempt[0], exempt[1], strict=True))
    assert ccc["Ticker"] == "CCC" and ccc["Měna"] == "GBX" and ccc["Stav"] == "osvobozeno – časový test"
    assert ccc["Kurz prodeje (Kč)"] == "0,2800"  # pence


def test_settings_are_stated_in_the_export(scenario):
    settings = {r[0]: r[1] for r in parse(export(scenario, 2024, value_limit=30000))[1:8] if len(r) == 2}
    assert settings["Přepočet měn"].startswith("denní kurz ČNB")
    assert settings["Časový test"] == "3 roky"
    assert settings["Roční limit"] == "30 000 Kč – sčítají se všechny prodeje"
    assert settings["Limit v roce překročen"] == "ano"


def test_half_crown_rounds_up(scenario):
    # 2024 with a 30 000 limit: 37 785 - 36 574.50 = 1 210.50 -> 1 211
    annex = section(parse(export(scenario, 2024, value_limit=30000)), "Příloha č. 2, oddíl 2 – ostatní příjmy podle § 10")
    assert annex[5][2:] == ["1210,50", "1211"]


def test_a_loss_counts_expenses_only_up_to_income(client, db):
    upload(client, make_account(db), csv_bytes([
        row("Market buy", "2026-01-05 10:00:00", "L", "10", "100", "CZK", id="1"),
        row("Market sell", "2026-02-05 10:00:00", "L", "10", "80", "CZK", id="2"),
    ]))
    annex = section(parse(export(client, 2026, value_limit=0)), "Příloha č. 2, oddíl 2 – ostatní příjmy podle § 10")
    assert annex[1][2:] == ["800,00", "1000,00", "-200,00"]
    assert [a[2] for a in annex[3:6]] == ["800,00", "800,00", "0,00"]  # rows 207, 208, 209


def test_html_page_to_print(scenario):
    r = export(scenario, 2026, fmt="html", fx_method="cnb")
    assert r.headers["content-type"].startswith("text/html")
    page = r.text
    assert "Podklad pro daňové přiznání 2026" in page
    assert "76 700,00 Kč" in page and "window.print()" in page
    assert page.count("<tr>") >= 9


def test_html_escapes_what_comes_from_the_csv(client, db):
    upload(client, make_account(db), csv_bytes([
        row("Market buy", "2026-01-05 10:00:00", "<b>X</b>", "1", "100", "CZK", id="1"),
        row("Market sell", "2026-02-05 10:00:00", "<b>X</b>", "1", "150", "CZK", id="2"),
    ]))
    page = export(client, 2026, fmt="html").text
    assert "&lt;b&gt;X&lt;/b&gt;" in page and "<b>X</b>" not in page


def test_export_of_an_empty_year_and_bad_input(client):
    rows = parse(export(client, 2020))
    assert section(rows, "Zdanitelné prodeje")[1] == ["(žádné)"]
    assert client.get("/portfolio/tax/export?year=1800").status_code == 422
    assert client.get("/portfolio/tax/export?year=2026&format=pdf").status_code == 422


def test_warnings_go_into_the_export(client, db):
    upload(client, make_account(db), csv_bytes([
        row("Market sell", "2026-02-05 10:00:00", "NOBUY", "1", "150", "CZK", id="2"),  # buy missing
    ]))
    rows = parse(export(client, 2026))
    assert any("nemá v nahrané historii odpovídající nákupy" in r[0] for r in section(rows, "Upozornění"))
