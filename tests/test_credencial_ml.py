"""Regressao do incidente de credencial do Mercado Livre.

Em 23/11/2026 o app perdeu o acesso ao recurso "Itens" e a API passou a
responder 403 (PolicyAgent/UNAUTHORIZED) em `/products/{id}/items`. Como o
`continue` do laco pulava a espera entre requests, as 1.000 sondas do ciclo
eram gastadas em ~15 segundos e o job terminava "verde" com zero oferta --
o grupo achava que o bot funcionava.

Estes testes travam o comportamento novo:
  - 403 seguido aborta o ciclo com erro de credencial (nao lista vazia);
  - o preflight (`ping`) detecta a perda de acesso antes do ciclo;
  - o aviso no grupo sai uma vez por dia, nao a cada ciclo.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from config import MercadoLivreSettings
from database import Database
from main import avisar_acesso_negado
from services import MercadoLivreAdapter
from services.base import AccessDeniedError


class RoutingClient:
    """Fake que devolve payloads diferentes conforme a URL chamada."""

    def __init__(self, routes: dict[str, tuple[dict, int]]):
        self.routes = routes
        self.calls: list[str] = []

    async def get(self, url, params=None, headers=None):
        self.calls.append(url)
        payload, status = self.routes.get(url, ({}, 404))

        class Response:
            def __init__(self, payload, status):
                self._payload = payload
                self.status_code = status
                self.text = json.dumps(payload)

            def json(self):
                return self._payload

        return Response(payload, status)


def adapter_403() -> MercadoLivreAdapter:
    return MercadoLivreAdapter(
        MercadoLivreSettings(
            access_token="token",
            keywords=("fone",),
            request_delay_seconds=0.0,
            max_item_probes=50,
        )
    )


def test_ping_detecta_a_perda_de_acesso_ao_recurso_de_itens():
    """O preflight do CI precisa pegar o 403 -- a busca continua 200."""
    client = RoutingClient(
        {
            "https://api.mercadolibre.com/products/search": (
                {"results": [{"catalog_product_id": "MLB1", "name": "Fone"}]},
                200,
            ),
            "https://api.mercadolibre.com/products/MLB1/items": ({}, 403),
        }
    )
    with pytest.raises(AccessDeniedError) as erro:
        asyncio.run(adapter_403().ping(client))
    assert "Itens" in str(erro.value)


def test_ping_aceita_produto_sem_anuncio_404():
    """404 no item e "produto sem anuncio", nao credencial quebrada."""
    client = RoutingClient(
        {
            "https://api.mercadolibre.com/products/search": (
                {"results": [{"catalog_product_id": "MLB1", "name": "Fone"}]},
                200,
            ),
            "https://api.mercadolibre.com/products/MLB1/items": ({}, 404),
        }
    )
    detalhe = asyncio.run(adapter_403().ping(client))
    assert "token valido" in detalhe


def test_sondagem_403_interrompe_o_ciclo_com_erro_de_credencial():
    """Tres 403 seguidos param a coleta -- nao varrem 1.000 sondas."""

    class ClientNegado:
        def __init__(self):
            self.calls: list[str] = []

        async def get(self, url, params=None, headers=None):
            self.calls.append(url)

            class Response:
                status_code = 403

                def json(self):
                    return {"code": "PA_UNAUTHORIZED_RESULT_FROM_POLICIES"}

            return Response()

    client = ClientNegado()
    adapter = adapter_403()
    candidatos = [("fone", {"catalog_product_id": f"MLB{i}"}) for i in range(50)]

    with pytest.raises(AccessDeniedError):
        asyncio.run(adapter._probe_items(client, {}, candidatos))

    # So 3 sondas foram tentadas (o resto do orcamento foi preservado).
    assert len(client.calls) == 3


def test_collect_nao_esconde_erro_de_credencial():
    """A coleta nao pode virar lista vazia quando a credencial caiu."""

    class AdapterQuebrado(MercadoLivreAdapter):
        async def fetch(self, client):
            raise AccessDeniedError("recurso Itens reprovado")

    adapter = AdapterQuebrado(
        MercadoLivreSettings(access_token="token", keywords=("fone",))
    )
    with pytest.raises(AccessDeniedError):
        asyncio.run(adapter.collect(RoutingClient({})))


class PublisherFalso:
    def __init__(self):
        self.texto: list[str] = []

    async def publish_alert(self, text: str) -> bool:
        self.texto.append(text)
        return True


def test_aviso_de_credencial_sai_uma_vez_por_dia():
    """O grupo nao pode ser inundado: um aviso por dia."""
    with tempfile.TemporaryDirectory() as pasta:
        db = Database(f"sqlite:///{Path(pasta) / 'alerta.db'}").connect()
        publisher = PublisherFalso()
        erro = AccessDeniedError("recurso Itens reprovado")

        asyncio.run(avisar_acesso_negado(db, None, erro, publisher))
        asyncio.run(avisar_acesso_negado(db, None, erro, publisher))

        assert len(publisher.texto) == 1
        assert "Mercado Livre" in publisher.texto[0]
        db.close()
