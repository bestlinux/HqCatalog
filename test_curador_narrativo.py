"""
Testes unitários para o módulo Curador Narrativo:
- Ingestão e indexação canônica com âncoras (TXT, MD, EPUB, PDF)
- Persistência SQLite (corpus_obras, corpus_caches, guias_narrativos)
- Verificação determinística anti-alucinação de citações (exata, aproximada, não localizada)
- Exportação Markdown e helpers de status do Context Cache
"""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import pymupdf
from ebooklib import epub

import cache_manager
import citation_verifier
import corpus_loader
import database
import narrative_curator


TEXTO_EXEMPLO = """Capítulo 1 — O Grande Inquisidor

Mesmo isto, porém, é ainda apenas um prefácio. Quero chegar depressa ao ponto principal.

O homem busca menos a liberdade do que alguém diante de quem possa inclinar-se e entregar sua consciência.

Capítulo 2 — A Rebelião

Se o sofrimento das crianças serviu para completar a soma dos sofrimentos necessários à compra da verdade, afirmo desde já que toda a verdade não vale tal preço.

Prefiro devolver respeitosamente o meu bilhete de entrada para a harmonia eterna.
"""


class TestCuradorNarrativo(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_cn.db")
        self.storage_dir = os.path.join(self.tmp_dir.name, "corpus")
        database.init_db(db_path=self.db_path, force=True)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_ingerir_txt_e_verificar_citacoes(self):
        meta = corpus_loader.processar_arquivo_corpus(
            nome_arquivo="irmaos_karamazov.txt",
            conteudo_bytes=TEXTO_EXEMPLO.encode("utf-8"),
            titulo="Os Irmãos Karamázov",
            autor="Fiódor Dostoiévski",
            storage_dir=self.storage_dir,
        )
        self.assertEqual(meta["formato"], "TXT")
        self.assertEqual(meta["total_secoes"], 2)
        self.assertEqual(meta["total_paragrafos"], 4)
        self.assertTrue(os.path.exists(meta["caminho_texto_ancorado"]))

        indice, ordem = corpus_loader.carregar_indice_ancoras([meta["caminho_texto_ancorado"]])
        self.assertEqual(len(ordem), 4)

        anc_p2 = ordem[1]
        anc_p3 = ordem[2]

        guia_mock = {
            "obra_ficcao": "Berserk",
            "recorte_leitura": "Era de Ouro",
            "tese_central": "Tensão entre liberdade e submissão ao destino.",
            "paralelos": [
                {
                    "titulo_paralelo": "Entrega da Consciência",
                    "conceito_filosofico": "Fuga da Liberdade",
                    "personagens_envolvidos": ["Griffith", "Bando do Falcão"],
                    "dilema_na_ficcao": "Os soldados entregam sua vontade ao sonho de Griffith.",
                    "analise_estrutural": "Paralelo direto com o Grande Inquisidor.",
                    "obra_fonte": "Os Irmãos Karamázov",
                    "localizacao": "Capítulo 1",
                    "anchor_id": anc_p2,
                    "citacao_literal": "O homem busca menos a liberdade do que alguém diante de quem possa inclinar-se",
                    "pergunta_reflexao": "Até que ponto a devoção elimina a autonomia?",
                },
                {
                    "titulo_paralelo": "Recusa da Harmonia Comprada pelo Sofrimento",
                    "conceito_filosofico": "Rebelião Moral",
                    "personagens_envolvidos": ["Guts"],
                    "dilema_na_ficcao": "Guts rejeita o sacrifício como preço legítimo de um sonho.",
                    "analise_estrutural": "Ecoa a recusa de Ivan Karamázov.",
                    "obra_fonte": "Os Irmãos Karamázov",
                    "localizacao": "Capítulo 2",
                    "anchor_id": "anchor_errado_proposital",
                    "citacao_literal": "toda a verdade não vale tal preço",
                    "pergunta_reflexao": "Algum ideal justifica o sacrifício de inocentes?",
                },
                {
                    "titulo_paralelo": "Citação Inventada (Teste Negativo)",
                    "conceito_filosofico": "Alucinação",
                    "personagens_envolvidos": ["Teste"],
                    "dilema_na_ficcao": "Teste de detecção.",
                    "analise_estrutural": "Deve ser marcada como não localizada.",
                    "obra_fonte": "Os Irmãos Karamázov",
                    "localizacao": "Inexistente",
                    "anchor_id": anc_p3,
                    "citacao_literal": "Esta frase completamente inventada jamais apareceu no romance de Dostoiévski.",
                    "pergunta_reflexao": "",
                },
            ],
            "glossario_aplicado": [{"termo": "Grande Inquisidor", "definicao_aplicada": "Poder que troca liberdade por segurança."}],
            "trilha_aprofundamento": ["Livro V, Capítulo 5"],
        }

        verificado = citation_verifier.verificar_guia_completo(guia_mock, [meta["caminho_texto_ancorado"]])
        res = verificado["resumo_verificacao"]
        self.assertEqual(res["total"], 3)
        self.assertEqual(res["verificadas"], 2)  # P2 exato + P3 encontrado pelo fallback global!
        self.assertEqual(res["nao_localizadas"], 1)
        self.assertEqual(verificado["paralelos"][0]["verificacao"]["status"], "verificada")
        self.assertEqual(verificado["paralelos"][1]["verificacao"]["anchor_resolvido"], anc_p3)
        self.assertEqual(verificado["paralelos"][2]["verificacao"]["status"], "nao_localizada")
        self.assertTrue(verificado["paralelos"][0]["verificacao"]["contexto"]["anterior"])

        md = narrative_curator.exportar_guia_markdown(verificado)
        self.assertIn("Guia de Leitura Comentado — Berserk", md)
        self.assertIn("✅ Verificada", md)

    def test_ingerir_pdf(self):
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text(
            (72, 72),
            "Capítulo 1 — Zaratustra\n\n"
            "É preciso ter ainda caos dentro de si para poder dar à luz uma estrela dançante.\n\n"
            "O homem é uma corda estendida entre o animal e o além-do-homem.",
        )
        pdf_bytes = doc.tobytes()
        doc.close()

        meta = corpus_loader.processar_arquivo_corpus(
            nome_arquivo="zaratustra.pdf",
            conteudo_bytes=pdf_bytes,
            titulo="Assim Falou Zaratustra",
            autor="Friedrich Nietzsche",
            storage_dir=self.storage_dir,
        )
        self.assertEqual(meta["formato"], "PDF")
        self.assertGreaterEqual(meta["total_paragrafos"], 1)

    def test_ingerir_epub(self):
        book = epub.EpubBook()
        book.set_identifier("test-id-123")
        book.set_title("Além do Bem e do Mal")
        book.set_language("pt")
        c1 = epub.EpubHtml(title="Prólogo", file_name="chap_01.xhtml", lang="pt")
        c1.content = (
            "<html><body><h1>Prólogo</h1>"
            "<p>Quem luta com monstros deve acautelar-se para não tornar-se também um monstro.</p>"
            "<p>Quando olhas muito tempo para um abismo, o abismo olha para você.</p>"
            "</body></html>"
        )
        book.add_item(c1)
        book.spine = ["nav", c1]
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())

        epub_path = os.path.join(self.tmp_dir.name, "teste.epub")
        epub.write_epub(epub_path, book)
        with open(epub_path, "rb") as f:
            epub_bytes = f.read()

        meta = corpus_loader.processar_arquivo_corpus(
            nome_arquivo="alem_bem_mal.epub",
            conteudo_bytes=epub_bytes,
            titulo="Além do Bem e do Mal",
            autor="Friedrich Nietzsche",
            storage_dir=self.storage_dir,
        )
        self.assertEqual(meta["formato"], "EPUB")
        self.assertEqual(meta["total_paragrafos"], 2)

    def test_persistencia_db_e_status_cache(self):
        meta = corpus_loader.processar_arquivo_corpus(
            nome_arquivo="karamazov.txt",
            conteudo_bytes=TEXTO_EXEMPLO.encode("utf-8"),
            titulo="Os Irmãos Karamázov",
            autor="Fiódor Dostoiévski",
            storage_dir=self.storage_dir,
        )
        id1 = database.salvar_corpus_obra(meta, db_path=self.db_path)
        id2 = database.salvar_corpus_obra(meta, db_path=self.db_path)  # idempotente por hash
        self.assertEqual(id1, id2)
        self.assertEqual(len(database.listar_corpus_obras(db_path=self.db_path)), 1)

        exp_futuro = (datetime.now(timezone.utc) + timedelta(minutes=45)).isoformat()
        cid = database.salvar_corpus_cache(
            {
                "nome_biblioteca": "Biblioteca Dostoiévski",
                "obras_ids_json": json.dumps([id1]),
                "corpus_hash": "abc123",
                "cache_name": "cachedContents/fake123",
                "modelo": "gemini-2.5-flash",
                "total_tokens": 50000,
                "expira_em": exp_futuro,
                "status": "ativo",
            },
            db_path=self.db_path,
        )
        row = database.obter_corpus_cache_por_id(cid, db_path=self.db_path)
        ativo, mins = cache_manager.cache_esta_ativo(row)
        self.assertTrue(ativo)
        self.assertGreaterEqual(mins, 40)

        gid = database.salvar_guia_narrativo(
            {
                "hq_id": None,
                "obra_ficcao": "O Eternauta",
                "recorte_leitura": "Parte 1",
                "biblioteca_nome": "Biblioteca Dostoiévski",
                "lente_analise": "Geral",
                "modelo_usado": "gemini-2.5-flash",
                "usou_cache": True,
                "guia_json": json.dumps({"obra_ficcao": "O Eternauta", "paralelos": []}),
            },
            db_path=self.db_path,
        )
        self.assertIsNotNone(database.obter_guia_narrativo_por_id(gid, db_path=self.db_path))
        atualizado = database.atualizar_guia_narrativo_json(
            gid,
            json.dumps({"obra_ficcao": "O Eternauta", "paralelos": [{"titulo_paralelo": "P1", "imagem_b64": "data:image/jpeg;base64,AAA"}]}),
            db_path=self.db_path,
        )
        self.assertTrue(atualizado)
        guia_lido = database.obter_guia_narrativo_por_id(gid, db_path=self.db_path)
        self.assertIn("data:image/jpeg;base64,AAA", guia_lido["guia_json"])
        self.assertTrue(database.deletar_guia_narrativo(gid, db_path=self.db_path))

    def test_otimizar_e_gerar_ilustracoes_guia(self):
        import io
        from unittest.mock import patch
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (1400, 800), color=(30, 40, 60)).save(buf, format="PNG")
        data_uri = narrative_curator._otimizar_imagem_paralelo_b64(buf.getvalue(), max_dim=960)
        self.assertTrue(data_uri.startswith("data:image/jpeg;base64,"))

        guia = {
            "obra_ficcao": "Berserk",
            "paralelos": [
                {"titulo_paralelo": "A Queda", "conceito_filosofico": "Ressentimento"},
                {"titulo_paralelo": "O Abismo", "conceito_filosofico": "Niilismo", "imagem_b64": data_uri},
            ],
        }
        chamadas = []
        with patch.object(narrative_curator, "gerar_ilustracao_paralelo", return_value=data_uri) as mock_gen:
            res = narrative_curator.gerar_ilustracoes_guia(
                guia,
                progresso_callback=lambda c, t, tit: chamadas.append((c, t, tit)),
            )
            self.assertEqual(mock_gen.call_count, 1)  # Apenas o paralelo sem imagem
        self.assertEqual(res["paralelos"][0]["imagem_b64"], data_uri)
        self.assertEqual(chamadas, [(1, 1, "A Queda")])

    def test_normalizar_modelo_cache_e_v1beta(self):
        from unittest.mock import MagicMock, patch

        self.assertEqual(cache_manager.normalizar_modelo_cache("gemini-2.5-flash"), "gemini-3.8-flash")
        self.assertEqual(cache_manager.normalizar_modelo_cache("gemini-2.5-pro"), "gemini-3.1-pro-preview")
        self.assertEqual(cache_manager.normalizar_modelo_cache("models/gemini-2.5-flash"), "gemini-3.8-flash")
        self.assertEqual(cache_manager.normalizar_modelo_cache("gemini-3.8-flash"), "gemini-3.8-flash")
        self.assertEqual(cache_manager.normalizar_modelo_cache(""), cache_manager.MODELO_CACHE_PADRAO)

        meta = corpus_loader.processar_arquivo_corpus(
            nome_arquivo="karamazov_cache.txt",
            conteudo_bytes=TEXTO_EXEMPLO.encode("utf-8"),
            titulo="Os Irmãos Karamázov",
            autor="Fiódor Dostoiévski",
            storage_dir=self.storage_dir,
        )
        obra_id = database.salvar_corpus_obra(meta, db_path=self.db_path)

        fake_client = MagicMock()
        fake_client.models.count_tokens.return_value = MagicMock(total_tokens=5000)
        fake_cached = MagicMock(
            expire_time=datetime.now(timezone.utc) + timedelta(minutes=60),
            usage_metadata=MagicMock(total_token_count=5000),
        )
        fake_cached.name = "cachedContents/test_ok"
        fake_client.caches.create.return_value = fake_cached

        with patch("gemini_service.get_gemini_client", return_value=fake_client) as mock_get_client:
            res = cache_manager.criar_ou_reativar_cache_biblioteca(
                nome_biblioteca="Biblioteca Teste",
                obra_ids=[obra_id],
                modelo="gemini-2.5-flash",
                ttl_minutos=60,
                db_path=self.db_path,
            )

        self.assertEqual(res["modelo"], "gemini-3.8-flash")
        self.assertEqual(res["cache_name"], "cachedContents/test_ok")
        self.assertEqual(res["status"], "ativo")
        # Garante que todas as chamadas de cliente do cache pedem api_version="v1beta"
        for call in mock_get_client.call_args_list:
            self.assertEqual(call.kwargs.get("api_version"), "v1beta")
        self.assertEqual(fake_client.caches.create.call_args.kwargs.get("model"), "gemini-3.8-flash")


if __name__ == "__main__":
    unittest.main()
