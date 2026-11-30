"""
Testes unitários para a sessão 'Personagens':
- CRUD no banco de dados (SQLite isolado)
- Parser de Infobox da Wikipédia (0 tokens de IA)
- Busca híbrida (Wikipédia -> fallback Google Search + IA)
- Geração manual de imagem com upload na pasta 'personagens/' do Firebase Storage
"""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import database
import personagens_service


SAMPLE_WIKI_HOMEM_ARANHA_HTML = """
<div class="mw-parser-output">
<table class="infobox">
  <tr><th colspan="2">Homem-Aranha</th></tr>
  <tr><th colspan="2">Informações gerais</th></tr>
  <tr><th>Primeira aparição</th><td>Amazing Fantasy #15<br/>(1 de Agosto de 1962)</td></tr>
  <tr><th>Criado(a) por</th><td>Stan Lee<br/>Steve Ditko</td></tr>
  <tr><th>Editora</th><td>Marvel Comics</td></tr>
  <tr><th colspan="2">Informações pessoais</th></tr>
  <tr><th>Estado atual</th><td>Ativo</td></tr>
  <tr><th>Nome completo</th><td>Peter Benjamin Parker</td></tr>
  <tr><th>Codinomes conhecidos</th><td>Amigo da vizinhança, Cabeça de teia</td></tr>
  <tr><th>Espécie</th><td>humano geneticamente modificado</td></tr>
  <tr><th>Família</th><td>Richard Parker (pai)<br/>Mary Jane Watson (esposa)</td></tr>
  <tr><th>Ocupação</th><td>herói, fotógrafo, cientista</td></tr>
  <tr><th>Base de operações</th><td>Nova Iorque</td></tr>
  <tr><th>Gênero(s)</th><td>Masculino</td></tr>
</table>
<p>O Homem-Aranha é um super-herói fictício criado por Stan Lee e Steve Ditko para a Marvel Comics.</p>
<h2>História</h2>
<p>Texto posterior que não deve entrar no resumo introdutório.</p>
</div>
"""


class TestPersonagens(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.test_db = os.path.join(self.tmp_dir.name, "test_personagens.db")
        database.init_db(db_path=self.test_db, force=True)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_crud_personagens_completo(self):
        pid = database.salvar_personagem(
            {
                "hq_id": 42,
                "obra_origem": "A Obsolescência Programada dos Nossos Sentimentos",
                "nome": "Ulisses",
                "editora": "Pipoca & Nanquim",
                "criadores": "Zidrou, Aimée de Jongh",
                "resumo_biografico": "Viúvo de 59 anos que tem a aposentadoria antecipada.",
                "ficha_completa_json": {"tipo": "google_ia", "perfil_narrativo": [{"titulo": "Situação", "texto": "Viúvo"}]},
                "fonte_dados": "Google Search + IA",
                "imagem_url": "https://firebasestorage.googleapis.com/v0/b/hqsinteligentes.firebasestorage.app/o/personagens%2Fulisses.webp?alt=media&token=abc",
                "imagem_estilo": "Bande Dessinée / Aquarela Europeia",
            },
            db_path=self.test_db,
        )
        self.assertGreater(pid, 0)

        encontrado = database.obter_personagem_por_id(pid, db_path=self.test_db)
        self.assertIsNotNone(encontrado)
        self.assertEqual(encontrado["nome"], "Ulisses")
        self.assertEqual(encontrado["hq_id"], 42)

        por_nome = database.buscar_personagem_por_nome("ulisses", hq_id=42, db_path=self.test_db)
        self.assertIsNotNone(por_nome)
        self.assertEqual(por_nome["id"], pid)

        lista_filtrada = database.listar_personagens(filtro_texto="Pipoca", db_path=self.test_db)
        self.assertEqual(len(lista_filtrada), 1)

        ok_upd = database.atualizar_personagem(
            pid,
            {"estado_atual": "Ativo", "notas_pessoais": "Grande protagonista."},
            db_path=self.test_db,
        )
        self.assertTrue(ok_upd)
        atualizado = database.obter_personagem_por_id(pid, db_path=self.test_db)
        self.assertEqual(atualizado["estado_atual"], "Ativo")
        self.assertEqual(atualizado["notas_pessoais"], "Grande protagonista.")

        ok_del = database.deletar_personagem(pid, db_path=self.test_db)
        self.assertTrue(ok_del)
        self.assertIsNone(database.obter_personagem_por_id(pid, db_path=self.test_db))

    def test_parser_wikipedia_personagem_0_tokens(self):
        ficha = personagens_service.parsear_html_wikipedia_personagem(
            SAMPLE_WIKI_HOMEM_ARANHA_HTML,
            titulo_pagina="Homem-Aranha",
            url_pagina="https://pt.wikipedia.org/wiki/Homem-Aranha",
            idioma="pt",
        )
        self.assertIsNotNone(ficha)
        self.assertEqual(ficha["nome"], "Homem-Aranha")
        self.assertEqual(ficha["nome_completo"], "Peter Benjamin Parker")
        self.assertIn("Amazing Fantasy #15", ficha["primeira_aparicao"])
        self.assertIn("Stan Lee", ficha["criadores"])
        self.assertEqual(ficha["editora"], "Marvel Comics")
        self.assertEqual(ficha["estado_atual"], "Ativo")
        self.assertEqual(ficha["genero"], "Masculino")
        self.assertEqual(ficha["fonte_dados"], "Wikipédia (PT)")

    def test_parser_wikipedia_rejeita_artigo_nao_personagem(self):
        html_cidade = """
        <table class="infobox">
          <tr><th>População</th><td>12 milhões</td></tr>
          <tr><th>Área</th><td>1521 km²</td></tr>
        </table>
        """
        self.assertIsNone(
            personagens_service.parsear_html_wikipedia_personagem(
                html_cidade, "São Paulo", "https://pt.wikipedia.org/wiki/S%C3%A3o_Paulo"
            )
        )

    def test_busca_hibrida_economiza_tokens_quando_wikipedia_encontra(self):
        ficha_fake = {"nome": "Homem-Aranha", "editora": "Marvel Comics", "fonte_dados": "Wikipédia (PT)"}
        with patch.object(personagens_service, "buscar_personagem_wikipedia", return_value=ficha_fake) as mock_wiki, \
             patch.object(personagens_service, "buscar_personagem_google_ia") as mock_ia:
            res = personagens_service.buscar_dados_personagem_online("Homem-Aranha", "Homem-Aranha #1", "Marvel")
            self.assertEqual(res["fonte_dados"], "Wikipédia (PT)")
            mock_wiki.assert_called_once()
            mock_ia.assert_not_called()

    def test_busca_hibrida_fallback_google_ia_quando_wikipedia_nao_encontra(self):
        ficha_ia_fake = {
            "nome": "Ulisses",
            "resumo_biografico": "Viúvo de 59 anos...",
            "fonte_dados": "Google Search + IA",
        }
        with patch.object(personagens_service, "buscar_personagem_wikipedia", return_value=None), \
             patch.object(personagens_service, "buscar_personagem_google_ia", return_value=ficha_ia_fake) as mock_ia:
            res = personagens_service.buscar_dados_personagem_online(
                "Ulisses", "A Obsolescência Programada dos Nossos Sentimentos", "Pipoca & Nanquim"
            )
            self.assertEqual(res["fonte_dados"], "Google Search + IA")
            mock_ia.assert_called_once()

    def test_gerar_imagem_personagem_sobe_para_pasta_personagens(self):
        fake_inline = SimpleNamespace(data=b"\x89PNG\r\n\x1a\nfakepng", mime_type="image/png")
        fake_resp = SimpleNamespace(
            candidates=[SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(inline_data=fake_inline)]))]
        )
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = fake_resp

        url_esperada = "https://firebasestorage.googleapis.com/v0/b/hqsinteligentes.firebasestorage.app/o/personagens%2Fulisses.webp?alt=media&token=123"
        with patch.object(personagens_service.gemini_service, "get_gemini_client", return_value=fake_client), \
             patch.object(personagens_service.storage_service, "storage_habilitado", return_value=True), \
             patch.object(personagens_service.storage_service, "upload_imagem", return_value=url_esperada) as mock_up:
            url = personagens_service.gerar_imagem_personagem(
                {"nome": "Ulisses", "obra_origem": "A Obsolescência Programada dos Nossos Sentimentos"},
                estilo_visual=personagens_service.ESTILOS_IMAGEM_PERSONAGEM[2],
            )
            self.assertEqual(url, url_esperada)
            self.assertEqual(mock_up.call_args.kwargs.get("pasta"), "personagens")


if __name__ == "__main__":
    unittest.main()
