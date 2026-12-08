from datetime import date, datetime

import httpx
import pytest

from indicadores.config import SerieSGS
from indicadores.extract import bcb
from indicadores.extract.http import get_com_retentativas


def _client(respostas):
    """Client que devolve as respostas (ou levanta as exceções) na ordem."""
    fila = list(respostas)

    def handler(request):
        item = fila.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_repete_5xx_e_erro_de_transporte_com_espera_crescente():
    esperas = []
    respostas = [
        httpx.Response(502),
        httpx.ConnectTimeout("timeout"),
        httpx.Response(200, json=[]),
    ]
    with _client(respostas) as client:
        resp = get_com_retentativas(client, "https://x/y", espera=esperas.append)
    assert resp.status_code == 200
    assert esperas == [2.0, 4.0]


@pytest.mark.parametrize("status", [400, 404])
def test_nao_repete_4xx(status):
    esperas = []
    with _client([httpx.Response(status)]) as client:
        assert get_com_retentativas(client, "https://x/y", espera=esperas.append).status_code == (
            status
        )
    assert esperas == []


def test_desiste_depois_das_tentativas():
    esperas = []
    with _client([httpx.Response(503)] * 3) as client:
        resp = get_com_retentativas(client, "https://x/y", tentativas=3, espera=esperas.append)
    assert resp.status_code == 503 and esperas == [2.0, 4.0]
    with _client([httpx.ReadTimeout("t")] * 2) as client:
        with pytest.raises(httpx.ReadTimeout):
            get_com_retentativas(client, "https://x/y", tentativas=2, espera=lambda _: None)


def test_extrator_bcb_se_recupera_de_502(monkeypatch):
    monkeypatch.setattr("indicadores.extract.http.time.sleep", lambda _: None)
    ok = httpx.Response(200, json=[{"data": "02/01/2024", "valor": "11.75"}])
    serie = SerieSGS(432, "selic_meta", "% a.a.", "diaria")
    with _client([httpx.Response(502), ok]) as client:
        registros = bcb.extrair_serie(serie, date(2024, 1, 1), date(2024, 1, 31), client=client)
    assert registros == [(date(2024, 1, 2), 11.75)]


def _sgs_com_304(presas):
    """SGS simulado com um valor por dia; `presas(ini, fim)` diz quais janelas devolvem 304."""
    pedidas = []

    def handler(request):
        ini, fim = (
            datetime.strptime(request.url.params[p], "%d/%m/%Y").date()
            for p in ("dataInicial", "dataFinal")
        )
        pedidas.append((ini, fim))
        if presas(ini, fim):
            return httpx.Response(304)
        dias = [date.fromordinal(n) for n in range(ini.toordinal(), fim.toordinal() + 1)]
        return httpx.Response(
            200, json=[{"data": d.strftime("%d/%m/%Y"), "valor": str(d.day)} for d in dias]
        )

    return httpx.Client(transport=httpx.MockTransport(handler)), pedidas


def test_extrator_bcb_divide_a_janela_presa_em_304():
    serie = SerieSGS(1, "dolar_ptax_venda", "R$/US$", "diaria")
    ini, fim = date(2024, 1, 1), date(2024, 1, 31)
    client, pedidas = _sgs_com_304(lambda i, f: (i, f) == (ini, fim))
    with client:
        registros = bcb.extrair_serie(serie, ini, fim, client=client)
    # mesmos dados da janela inteira: sem buraco, sem duplicata e em ordem
    assert registros == [(date(2024, 1, d), float(d)) for d in range(1, 32)]
    assert len(pedidas) == 3


def test_extrator_bcb_falha_se_tudo_der_304():
    serie = SerieSGS(1, "dolar_ptax_venda", "R$/US$", "diaria")
    client, pedidas = _sgs_com_304(lambda i, f: True)
    with client, pytest.raises(httpx.HTTPStatusError, match="304"):
        bcb.extrair_serie(serie, date(2024, 1, 1), date(2024, 12, 31), client=client)
    assert len(pedidas) == bcb.MAX_DIVISOES_304 + 1  # para no primeiro ramo, sem inundar a API
