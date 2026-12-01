"""
Testes unitários para a sessão "Sinopse" (database.py + sinopses_service.py + sinopses_ui.py).
"""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import database
import sinopses_service
import sinopses_ui


class TestSinopses(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.test_db = os.path.join(self.tmp_dir.name, "test_sinopses.db")
        database.init_db(db_path=self.test_db, force=True)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_crud_sinopses_e_sync_hq(self):
        # Cria uma HQ de teste na tabela principal
        hq_id, _ = database._exec_cn_write(
            "INSERT INTO hqs (titulo, edicao, editora, prateleira, resumo) VALUES (?, ?, ?, ?, ?)",
            ["Conan, O Bárbaro 2ª Série", "12", "Panini", "Geral", ""],
            db_path=self.test_db,
        )
        self.assertGreater(hq_id, 0)

        dados = {
            "hq_id": hq_id,
            "titulo_hq": "Conan, O Bárbaro 2ª Série",
            "edicao_hq": "12",
            "titulo_oficial": "Conan, O Bárbaro (2024) #12 (2ª Série da Panini)",
            "editora": "Panini",
            "data_publicacao": "Junho de 2026",
            "roteiro": "Jim Zub",
            "arte": "Jonas Scharf",
            "publicacao_original": "Battle of the Black Stone #3 e #4 (Titan Comics / Heroic Signatures)",
            "introducao_editorial": "Edição publicada pela Panini em junho de 2026 com 48 páginas.",
            "sinopse": "Conan da Ciméria é assombrado por sombras ligadas à Pedra Negra.",
            "formato": "Formato americano (17 x 26 cm)",
            "lombada_capa": "Lombada canoa, capa comum",
            "paginas": "48 páginas",
            "classificacao_indicativa": "16 anos",
            "isbn": "978-6525949505",
            "preco_capa": "R$ 24,90",
            "disponibilidade": "Disponível em estoque na Loja Panini",
            "ficha_completa_json": {"tipo": "google_ia", "fontes": ["https://panini.com.br/conan-12"]},
            "fonte_dados": "Google Search + IA",
            "fonte_url": "https://panini.com.br/conan-12",
        }

        sid = database.salvar_sinopse_hq(dados, db_path=self.test_db)
        self.assertGreater(sid, 0)

        # Buscar por hq_id
        encontrada = database.buscar_sinopse_por_hq_id(hq_id, db_path=self.test_db)
        self.assertIsNotNone(encontrada)
        self.assertEqual(encontrada["titulo_oficial"], dados["titulo_oficial"])
        self.assertEqual(encontrada["isbn"], "978-6525949505")

        # Listar com filtro
        filtradas = database.listar_sinopses_hqs(filtro_texto="Pedra Negra", db_path=self.test_db)
        self.assertEqual(len(filtradas), 1)
        self.assertEqual(filtradas[0]["id"], sid)

        # Atualizar
        ok_upd = database.atualizar_sinopse_hq(
            sid,
            {"preco_capa": "R$ 26,90", "notas_pessoais": "Edição excelente"},
            db_path=self.test_db,
        )
        self.assertTrue(ok_upd)
        atualizada = database.obter_sinopse_por_id(sid, db_path=self.test_db)
        self.assertEqual(atualizada["preco_capa"], "R$ 26,90")
        self.assertEqual(atualizada["notas_pessoais"], "Edição excelente")

        # Copiar sinopse para o campo resumo da tabela hqs
        ok_sync = database.aplicar_sinopse_na_hq(hq_id, atualizada, db_path=self.test_db)
        self.assertTrue(ok_sync)
        hq_atual = database.obter_hq_por_id(hq_id, db_path=self.test_db)
        self.assertIn("Pedra Negra", hq_atual["resumo"])
        self.assertIn("junho de 2026", hq_atual["resumo"])

        # Deletar
        self.assertTrue(database.deletar_sinopse_hq(sid, db_path=self.test_db))
        self.assertIsNone(database.obter_sinopse_por_id(sid, db_path=self.test_db))

    def test_buscar_sinopse_hq_online_mock(self):
        payload_json = {
            "titulo_oficial": "Conan, O Bárbaro (2024) #12 (2ª Série da Panini)",
            "editora": "Panini",
            "data_publicacao": "Junho de 2026",
            "roteiro": "Jim Zub",
            "arte": "Jonas Scharf",
            "publicacao_original": "Battle of the Black Stone #3 e #4",
            "introducao_editorial": "Edição da Panini de 48 páginas.",
            "sinopse": "Conan enfrenta a ameaça da Pedra Negra.",
            "formato": "17 x 26 cm",
            "lombada_capa": "Lombada canoa, capa comum",
            "paginas": "48 páginas",
            "classificacao_indicativa": "16 anos",
            "isbn": "978-6525949505",
            "preco_capa": "R$ 24,90",
            "disponibilidade": "Disponível na Loja Panini",
        }

        fake_resp = SimpleNamespace(
            text=f"```json\n{json.dumps(payload_json, ensure_ascii=False)}\n```",
            candidates=[
                SimpleNamespace(
                    grounding_metadata=SimpleNamespace(
                        grounding_chunks=[
                            SimpleNamespace(web=SimpleNamespace(uri="https://panini.com.br/conan-12")),
                            SimpleNamespace(web=SimpleNamespace(uri="https://guiadosquadrinhos.com/conan-12")),
                        ]
                    )
                )
            ],
        )

        class _FakeModels:
            def generate_content(self, model, contents, config=None):
                return fake_resp

        fake_client = SimpleNamespace(models=_FakeModels())

        hq_mock = {
            "id": 42,
            "titulo": "Conan, O Bárbaro 2ª Série",
            "edicao": "12",
            "editora": "Panini",
            "escritor": "",
            "ilustrador": "",
        }

        with patch("sinopses_service.gemini_service.get_gemini_client", return_value=fake_client):
            res = sinopses_service.buscar_sinopse_hq_online(hq_mock)

        self.assertEqual(res["hq_id"], 42)
        self.assertEqual(res["titulo_oficial"], payload_json["titulo_oficial"])
        self.assertEqual(res["roteiro"], "Jim Zub")
        self.assertEqual(res["isbn"], "978-6525949505")
        self.assertEqual(res["preco_capa"], "R$ 24,90")
        self.assertEqual(res["fonte_dados"], "Google Search + IA")
        self.assertEqual(res["fonte_url"], "https://panini.com.br/conan-12")
        self.assertEqual(len(res["ficha_completa_json"]["fontes"]), 2)

    def test_helpers_ui_sinopses(self):
        self.assertEqual(
            sinopses_ui._parse_ficha_json('{"fontes": ["https://a.com"]}'),
            {"fontes": ["https://a.com"]},
        )
        self.assertEqual(sinopses_ui._parse_ficha_json("invalido"), {})
        self.assertEqual(
            sinopses_ui._resolver_capa_para_st_image("https://exemplo.com/capa.webp"),
            "https://exemplo.com/capa.webp",
        )
        self.assertIsNone(sinopses_ui._resolver_capa_para_st_image(""))


if __name__ == "__main__":
    unittest.main()
