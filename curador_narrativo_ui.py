"""
Interface Streamlit do Curador Narrativo (Clássicos Filosóficos × Ficção)
integrada ao HqCatalog.

Abas:
  1. Biblioteca Filosófica & Context Cache (EPUB / PDF / TXT / MD)
  2. Gerar Guia de Leitura Comentado (integrado às HQs 'Em Leitura' e ao catálogo)
  3. Visualizador do Guia & Inspetor Anti-Alucinação + Histórico
  4. Diálogo Socrático Ancorado no Cache
"""

import base64
import json
import re
from typing import Any, Callable, Dict, List, Optional

import streamlit as st

import cache_manager
import corpus_loader
import database
import edicao_dia_carousel
import narrative_curator


def _decodificar_imagem_b64(data_uri: str) -> Optional[bytes]:
    """Extrai bytes de uma string data URI base64 (ex: data:image/jpeg;base64,...)."""
    if not data_uri or not isinstance(data_uri, str):
        return None
    try:
        payload = data_uri.split(",", 1)[1] if "," in data_uri else data_uri
        return base64.b64decode(payload)
    except Exception:
        return None


def _resolver_imagem_paralelo(paralelo: Dict[str, Any]) -> Any:
    """Retorna URL http(s) do Firebase Storage ou bytes decodificados de Base64 legado."""
    ref = str(paralelo.get("imagem_url") or paralelo.get("imagem_b64") or "").strip()
    if not ref:
        return None
    if ref.startswith("http://") or ref.startswith("https://"):
        return ref
    return _decodificar_imagem_b64(ref)


def _destacar_citacao_no_paragrafo(paragrafo: str, citacao: str) -> str:
    """Destaca em negrito/mark a citação dentro do parágrafo original (sem HTML inseguro)."""
    if not paragrafo or not citacao:
        return paragrafo
    cit_clean = citacao.strip().strip("\"'«»“”")
    if len(cit_clean) < 8:
        return paragrafo
    pattern = re.compile(re.escape(cit_clean), re.IGNORECASE)
    if pattern.search(paragrafo):
        return pattern.sub(lambda m: f"**`{m.group(0)}`**", paragrafo, count=1)
    return paragrafo


def _badge_status_cache(cache_row: Dict[str, Any]) -> str:
    ativo, mins = cache_manager.cache_esta_ativo(cache_row)
    if ativo:
        return f"🟢 Cache Ativo (~{mins} min restantes)"
    if cache_row.get("status") == "modo_direto":
        return "🔵 Modo Contexto Direto (corpus curto)"
    if cache_row.get("status") == "encerrado":
        return "⚪ Encerrado manualmente"
    return "🟡 Expirado / Adormecido"


def _renderizar_visualizador_guia(
    guia: Dict[str, Any],
    hq_id_vinculada: Optional[int] = None,
    key_prefix: str = "vis",
    guia_id: Optional[int] = None,
) -> None:
    """Renderiza um Guia de Leitura Comentado completo com Inspetor de Citações e ilustrações."""
    guia_id_efetivo = guia_id if guia_id is not None else guia.get("id_salvo")
    st.markdown(f"### 📖 Guia Comentado: **{guia.get('obra_ficcao', '')}**")
    if guia.get("recorte_leitura"):
        st.caption(f"Recorte analisado: **{guia['recorte_leitura']}**")

    res_ver = guia.get("resumo_verificacao") or {}
    met = guia.get("metricas_uso") or {}

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.metric("Paralelos Mapeados", len(guia.get("paralelos", [])))
    with c2:
        st.metric(
            "Citações Verificadas",
            f"{res_ver.get('verificadas', 0)}/{res_ver.get('total', 0)}",
            delta=f"{res_ver.get('taxa_sucesso', 0.0)}% ancoradas",
        )
    with c3:
        st.metric(
            "Tokens em Cache",
            f"{met.get('cached_tokens', 0):,}",
            delta="Cache Hit" if met.get("usou_cache") else "Direto",
        )
    with c4:
        st.metric("Modelo", met.get("modelo") or "Gemini")

    st.info(f"**🎯 Tese Central:**\n\n{guia.get('tese_central', '')}")

    # Ações rápidas do guia (Exportar Markdown e Salvar na Resenha da HQ)
    col_a1, col_a2 = st.columns([1, 1])
    md_texto = narrative_curator.exportar_guia_markdown(guia)
    slug_dl = corpus_loader.slugify(guia.get("obra_ficcao") or "guia")
    with col_a1:
        st.download_button(
            "⬇️ Baixar Guia em Markdown (.md)",
            data=md_texto.encode("utf-8"),
            file_name=f"guia_narrativo_{slug_dl}.md",
            mime="text/markdown",
            use_container_width=True,
            key=f"{key_prefix}_dl_md",
        )
    with col_a2:
        if hq_id_vinculada:
            if st.button(
                "✍️ Anexar síntese à Resenha da HQ",
                use_container_width=True,
                key=f"{key_prefix}_anexar_resenha",
            ):
                hq_atual = database.obter_hq_por_id(int(hq_id_vinculada))
                if hq_atual:
                    resenha_ant = (hq_atual.get("resenha") or "").strip()
                    bloco_novo = (
                        f"[Curador Narrativo — {guia.get('obra_ficcao', '')}]\n"
                        f"{guia.get('tese_central', '')}\n"
                        + "\n".join(
                            f"• {p.get('conceito_filosofico', '')}: {p.get('titulo_paralelo', '')} ({p.get('obra_fonte', '')})"
                            for p in guia.get("paralelos", [])
                        )
                    )
                    resenha_final = f"{resenha_ant}\n\n---\n{bloco_novo}" if resenha_ant else bloco_novo
                    if database.definir_resenha(int(hq_id_vinculada), resenha_final):
                        st.success(f"Síntese anexada à resenha da HQ #{hq_id_vinculada}!")
                    else:
                        st.error("Não foi possível atualizar a resenha.")

    st.markdown("---")
    st.markdown("#### 🔗 Paralelos Estruturais Ancorados")

    for idx, p in enumerate(guia.get("paralelos", []), start=1):
        ver = p.get("verificacao") or {}
        status_v = ver.get("status", "nao_localizada")
        if status_v == "verificada":
            badge = "✅ Verificada no texto-fonte"
        elif status_v == "aproximada":
            badge = f"⚠️ Correspondência aproximada ({int(ver.get('score', 0) * 100)}%)"
        else:
            badge = "❓ Não localizada no índice local"

        with st.container(border=True):
            st.markdown(f"##### {idx}. {p.get('titulo_paralelo', '')}")
            meta_linha = [f"**Conceito:** `{p.get('conceito_filosofico', '')}`"]
            if p.get("personagens_envolvidos"):
                meta_linha.append(f"**Personagens:** {', '.join(p['personagens_envolvidos'])}")
            meta_linha.append(badge)
            st.caption(" • ".join(meta_linha))

            st.markdown(f"**Dilema na ficção:** {p.get('dilema_na_ficcao', '')}")
            st.markdown(p.get("analise_estrutural", ""))

            st.markdown(
                f"> *\"{p.get('citacao_literal', '')}\"*\n>\n"
                f"> — **{p.get('obra_fonte', '')}**, {p.get('localizacao', '')} "
                f"(`{ver.get('anchor_resolvido') or p.get('anchor_id', '')}`)"
            )

            ctx = ver.get("contexto") or {}
            if ctx.get("atual"):
                with st.expander("🔎 Inspecionar passagem original no texto-fonte", expanded=False):
                    st.caption(f"Obra: **{ctx.get('obra', '')}** ({ctx.get('autor', '')}) • Seção: **{ctx.get('secao', '')}**")
                    if ctx.get("anterior"):
                        st.markdown(f"*(Anterior)* {ctx['anterior']}")
                    st.markdown(
                        f"**(Parágrafo citado)** "
                        + _destacar_citacao_no_paragrafo(ctx["atual"], p.get("citacao_literal", ""))
                    )
                    if ctx.get("proximo"):
                        st.markdown(f"*(Seguinte)* {ctx['proximo']}")

            if p.get("pergunta_reflexao"):
                st.caption(f"💭 **Para refletir na leitura:** *{p['pergunta_reflexao']}*")

            img_exibir = _resolver_imagem_paralelo(p)
            if img_exibir:
                legenda = p.get("imagem_legenda") or f"{p.get('titulo_paralelo', '')} — {p.get('conceito_filosofico', '')}".strip(" —")
                st.image(img_exibir, caption=legenda, use_container_width=True)
            else:
                estilo_padrao = st.session_state.get("cn_estilo_img")
                idx_estilo_padrao = (
                    narrative_curator.ESTILOS_ILUSTRACAO.index(estilo_padrao)
                    if estilo_padrao in narrative_curator.ESTILOS_ILUSTRACAO
                    else 0
                )
                c_est, c_btn_img = st.columns([2.2, 1.4], vertical_alignment="bottom")
                with c_est:
                    estilo_usar = st.selectbox(
                        "Estilo visual das ilustrações:",
                        options=narrative_curator.ESTILOS_ILUSTRACAO,
                        index=idx_estilo_padrao,
                        key=f"{key_prefix}_estilo_img_{idx}",
                    )
                with c_btn_img:
                    clicou_gerar_img = st.button(
                        "🎨 Gerar ilustração deste paralelo",
                        key=f"{key_prefix}_gen_img_{idx}",
                        use_container_width=True,
                        help="Gera uma ilustração editorial simbólica via Gemini para este paralelo.",
                    )
                if clicou_gerar_img:
                    with st.spinner(f"Ilustrando paralelo {idx}: {p.get('titulo_paralelo', '')}..."):
                        img_uri = narrative_curator.gerar_ilustracao_paralelo(
                            obra_ficcao=guia.get("obra_ficcao", ""),
                            paralelo=p,
                            estilo_visual=estilo_usar,
                        )
                    if img_uri:
                        p["imagem_b64"] = img_uri
                        p["imagem_estilo"] = estilo_usar
                        p["imagem_legenda"] = f"{p.get('titulo_paralelo', '')} — {p.get('conceito_filosofico', '')}".strip(" —")
                        st.session_state["cn_guia_atual"] = guia
                        preview_atual = st.session_state.get("cn_guia_gerado_preview")
                        if isinstance(preview_atual, dict) and (
                            preview_atual is guia
                            or (guia_id_efetivo and preview_atual.get("id_salvo") == guia_id_efetivo)
                        ):
                            st.session_state["cn_guia_gerado_preview"] = guia
                        if guia_id_efetivo:
                            database.atualizar_guia_narrativo_json(
                                int(guia_id_efetivo),
                                json.dumps(guia, ensure_ascii=False),
                            )
                        st.rerun()
                    else:
                        st.warning("Não foi possível gerar a ilustração no momento. Tente novamente.")

    # Glossário e Trilha
    col_g, col_t = st.columns(2)
    with col_g:
        if guia.get("glossario_aplicado"):
            st.markdown("#### 📚 Glossário Aplicado")
            for g in guia["glossario_aplicado"]:
                st.markdown(f"- **{g.get('termo', '')}:** {g.get('definicao_aplicada', '')}")
    with col_t:
        if guia.get("trilha_aprofundamento"):
            st.markdown("#### 🧭 Trilha de Aprofundamento")
            for t in guia["trilha_aprofundamento"]:
                st.markdown(f"- {t}")


def renderizar_pagina_curador_narrativo(
    voltar_callback: Callable[[], None],
    resolver_modelo_callback: Callable[[str], str],
) -> None:
    """Renderiza a página completa do Curador Narrativo dentro do HqCatalog."""
    # Garante que as tabelas do Curador Narrativo existam mesmo em sessões já abertas
    database.init_db(force=True)

    col_t, col_b = st.columns([4, 1])
    with col_t:
        st.title("🏛️ Curador Narrativo")
        st.caption(
            "Cruze clássicos filosóficos e literários inteiros (ancorados via **Gemini Context Caching 1M**) "
            "com as HQs e mangás que você está lendo — com verificação determinística anti-alucinação."
        )
    with col_b:
        st.markdown("<br>", unsafe_allow_html=True)
        if st.button("⬅️ Catálogo", key="btn_voltar_cn_top", use_container_width=True):
            voltar_callback()

    tab_bib, tab_gerar, tab_guia, tab_chat = st.tabs([
        "📚 1. Biblioteca & Cache",
        "✨ 2. Gerar Guia Comentado",
        "📖 3. Guia & Histórico",
        "🗣️ 4. Diálogo Socrático",
    ])

    # =================================================================
    # ABA 1: BIBLIOTECA FILOSÓFICA & CONTEXT CACHE
    # =================================================================
    with tab_bib:
        st.subheader("📥 Carregar Obras-Fonte (EPUB, PDF, TXT, MD)")
        st.caption(
            "Cada arquivo é limpo, segmentado por capítulos e indexado com âncoras únicas "
            "`[doc|SXX|PXXXX]` para garantir citações 100% rastreáveis."
        )

        with st.form("form_upload_corpus", clear_on_submit=True):
            arquivos_up = st.file_uploader(
                "Selecione um ou mais livros/tratados:",
                type=["epub", "pdf", "txt", "md"],
                accept_multiple_files=True,
                key="cn_uploader_obras",
            )
            c_up1, c_up2 = st.columns(2)
            with c_up1:
                titulo_custom = st.text_input(
                    "Título da obra (opcional — se enviar 1 arquivo):",
                    placeholder="Ex: Os Irmãos Karamázov",
                )
            with c_up2:
                autor_custom = st.text_input(
                    "Autor (opcional):",
                    placeholder="Ex: Fiódor Dostoiévski",
                )
            btn_ingerir = st.form_submit_button("📥 Processar e Indexar Obras", type="primary", use_container_width=True)

        if btn_ingerir:
            if not arquivos_up:
                st.warning("Selecione pelo menos um arquivo EPUB, PDF, TXT ou MD.")
            else:
                sucesso_cnt = 0
                for idx_arq, arq in enumerate(arquivos_up):
                    try:
                        with st.spinner(f"Indexando `{arq.name}`..."):
                            tit_usar = titulo_custom.strip() if (len(arquivos_up) == 1 and titulo_custom.strip()) else None
                            meta = corpus_loader.processar_arquivo_corpus(
                                nome_arquivo=arq.name,
                                conteudo_bytes=arq.getvalue(),
                                titulo=tit_usar,
                                autor=autor_custom.strip() or "Não informado",
                            )
                            database.salvar_corpus_obra(meta)
                            sucesso_cnt += 1
                    except Exception as ex:
                        st.error(f"Erro ao processar `{arq.name}`: {ex}")
                if sucesso_cnt > 0:
                    st.success(f"✅ {sucesso_cnt} obra(s) indexada(s) com sucesso!")
                    st.rerun()

        st.markdown("---")
        obras_cadastradas = database.listar_corpus_obras()
        st.subheader(f"📖 Obras Indexadas ({len(obras_cadastradas)})")

        if not obras_cadastradas:
            st.info("Nenhuma obra filosófica ou literária indexada ainda. Faça upload acima para começar.")
        else:
            for o in obras_cadastradas:
                c_o1, c_o2, c_o3 = st.columns([5, 2, 1])
                with c_o1:
                    st.markdown(f"**{o['titulo']}** — *{o.get('autor', 'Não informado')}*")
                    st.caption(
                        f"Formato: `{o.get('formato', 'TXT')}` • "
                        f"{o.get('total_secoes', 0)} seções • "
                        f"{o.get('total_paragrafos', 0):,} parágrafos • "
                        f"~{o.get('tokens_estimados', 0):,} tokens"
                    )
                with c_o2:
                    st.code(o.get("slug", ""), language=None)
                with c_o3:
                    if st.button("🗑️", key=f"del_obra_{o['id']}", help="Remover obra indexada"):
                        database.deletar_corpus_obra(int(o["id"]))
                        st.rerun()

            st.markdown("---")
            st.subheader("⚡ Criar / Carregar Biblioteca no Gemini Context Cache (1M Tokens)")
            opcoes_obras = {
                f"#{o['id']} — {o['titulo']} ({o.get('autor', '')}) [~{o.get('tokens_estimados', 0):,} tok]": int(o["id"])
                for o in obras_cadastradas
            }
            selecionadas_labels = st.multiselect(
                "Escolha as obras que vão compor esta biblioteca de cache:",
                options=list(opcoes_obras.keys()),
                key="cn_select_obras_cache",
            )
            selecionadas_ids = [opcoes_obras[lbl] for lbl in selecionadas_labels]
            tokens_soma = sum(
                int(o.get("tokens_estimados", 0)) for o in obras_cadastradas if int(o["id"]) in selecionadas_ids
            )
            pct_janela = min(1.0, tokens_soma / float(cache_manager.MAX_TOKENS_JANELA_UTIL))
            st.progress(
                pct_janela,
                text=f"Ocupação estimada da janela de 1M: {tokens_soma:,} / {cache_manager.MAX_TOKENS_JANELA_UTIL:,} tokens ({pct_janela * 100:.1f}%)",
            )

            c_c1, c_c2, c_c3 = st.columns([3, 2, 1])
            with c_c1:
                nome_bib = st.text_input(
                    "Nome da Biblioteca:",
                    placeholder="Ex: Biblioteca Dostoiévski ou Trilogia Nietzsche",
                    key="cn_nome_bib",
                )
            with c_c2:
                modelo_padrao = cache_manager.normalizar_modelo_cache(resolver_modelo_callback("curador"))
                opcoes_modelos_cache = [
                    *cache_manager.MODELOS_CACHE_RECOMENDADOS,
                    modelo_padrao,
                ]
                # Remove duplicados mantendo ordem
                opcoes_modelos_cache = list(dict.fromkeys(opcoes_modelos_cache))
                modelo_cache = st.selectbox(
                    "Modelo para o Cache:",
                    options=opcoes_modelos_cache,
                    index=0,
                    help="Context Caching exige o mesmo modelo na criação e nas consultas. gemini-3.8-flash oferece ótimo custo-benefício; gemini-3.1-pro-preview dá síntese ainda mais profunda.",
                    key="cn_modelo_cache",
                )
            with c_c3:
                ttl_min = st.number_input("TTL (min):", min_value=10, max_value=240, value=60, step=15, key="cn_ttl_min")

            if st.button("🚀 Carregar Biblioteca no Context Cache", type="primary", use_container_width=True, key="cn_btn_criar_cache"):
                if not nome_bib.strip() or not selecionadas_ids:
                    st.warning("Informe um nome para a biblioteca e selecione ao menos uma obra.")
                else:
                    try:
                        with st.spinner("Enviando corpus ancorado para o Gemini Context Cache..."):
                            res_c = cache_manager.criar_ou_reativar_cache_biblioteca(
                                nome_biblioteca=nome_bib.strip(),
                                obra_ids=selecionadas_ids,
                                modelo=modelo_cache,
                                ttl_minutos=int(ttl_min),
                            )
                        if res_c.get("aviso"):
                            st.info(res_c["aviso"])
                        else:
                            st.success(
                                f"✅ Biblioteca **{res_c['nome_biblioteca']}** carregada no cache "
                                f"({res_c['total_tokens']:,} tokens)!"
                            )
                        st.rerun()
                    except Exception as ex:
                        st.error(f"Falha ao criar cache: {ex}")

        # Lista de bibliotecas / caches salvos
        caches_lista = database.listar_corpus_caches()
        if caches_lista:
            st.markdown("---")
            st.subheader("🗄️ Bibliotecas & Status do Cache")
            for c_row in caches_lista:
                ativo, _ = cache_manager.cache_esta_ativo(c_row)
                with st.container(border=True):
                    col_i1, col_i2 = st.columns([3, 2])
                    with col_i1:
                        st.markdown(f"**{c_row['nome_biblioteca']}** — {_badge_status_cache(c_row)}")
                        st.caption(
                            f"Modelo: `{c_row.get('modelo', '')}` • "
                            f"Tokens: `{c_row.get('total_tokens', 0):,}` • "
                            f"Obras IDs: `{c_row.get('obras_ids_json', '[]')}`"
                        )
                    with col_i2:
                        b1, b2, b3 = st.columns(3)
                        with b1:
                            if ativo:
                                if st.button("+30 min", key=f"cn_ren_{c_row['id']}", use_container_width=True):
                                    try:
                                        cache_manager.renovar_ttl_cache(int(c_row["id"]), 30)
                                        st.success("TTL renovado!")
                                        st.rerun()
                                    except Exception as ex:
                                        st.error(str(ex))
                            else:
                                if st.button("⚡ Reativar", key=f"cn_reat_{c_row['id']}", use_container_width=True):
                                    try:
                                        with st.spinner("Reativando cache..."):
                                            cache_manager.criar_ou_reativar_cache_biblioteca(
                                                nome_biblioteca=c_row["nome_biblioteca"],
                                                obra_ids=json.loads(c_row.get("obras_ids_json") or "[]"),
                                                modelo=cache_manager.normalizar_modelo_cache(c_row.get("modelo")),
                                                ttl_minutos=60,
                                                cache_id_existente=int(c_row["id"]),
                                            )
                                        st.rerun()
                                    except Exception as ex:
                                        st.error(str(ex))
                        with b2:
                            if ativo:
                                if st.button("⏹️ Encerrar", key=f"cn_stop_{c_row['id']}", use_container_width=True, help="Encerra o cache no Gemini para não gastar armazenamento"):
                                    cache_manager.encerrar_cache_gemini(int(c_row["id"]))
                                    st.rerun()
                        with b3:
                            if st.button("🗑️", key=f"cn_del_cache_{c_row['id']}", use_container_width=True, help="Remover biblioteca"):
                                if ativo:
                                    cache_manager.encerrar_cache_gemini(int(c_row["id"]))
                                database.deletar_corpus_cache(int(c_row["id"]))
                                st.rerun()

    # =================================================================
    # ABA 2: GERAR GUIA DE LEITURA COMENTADO
    # =================================================================
    with tab_gerar:
        caches_lista = database.listar_corpus_caches()
        if not caches_lista:
            st.warning("Crie primeiro uma biblioteca filosófica na aba **1. Biblioteca & Cache**.")
        else:
            disparar_via_carrossel = False
            hq_carrossel_cn = edicao_dia_carousel.renderizar_carrossel_edicao_dia(
                key_prefix="curador_narrativo",
                label_acao="✨ Gerar Guia",
                subtitulo="Clique em uma das 5 edições para selecioná-la e gerar o Guia de Leitura Comentado com a biblioteca filosófica ativa.",
            )
            if hq_carrossel_cn is not None:
                cid_cn = int(hq_carrossel_cn["id"])
                modo_cat_lbl = "📖 Selecionar do meu HqCatalog (prioriza 'Em Leitura')"
                st.session_state["cn_modo_origem_hq"] = modo_cat_lbl
                ids_lendo_tmp = {int(h["id"]) for h in database.obter_hqs_em_leitura()}
                ed_cn = hq_carrossel_cn.get("edicao") or "Vol. Único"
                tit_cn = hq_carrossel_cn.get("titulo", "")
                if cid_cn in ids_lendo_tmp:
                    st.session_state["cn_hq_picker"] = f"📖 [LENDO] #{cid_cn} — {tit_cn} ({ed_cn})"
                else:
                    st.session_state["cn_hq_picker"] = f"📚 #{cid_cn} — {tit_cn} ({ed_cn})"
                st.session_state["cn_ultima_selecao_hq"] = (modo_cat_lbl, cid_cn)
                st.session_state["cn_recorte_input"] = str(hq_carrossel_cn.get("edicao") or "")
                st.session_state["cn_contexto_extra"] = str(hq_carrossel_cn.get("resumo") or "")
                disparar_via_carrossel = True

            mapa_bibs = {
                f"#{c['id']} — {c['nome_biblioteca']} ({_badge_status_cache(c)})": int(c["id"])
                for c in caches_lista
            }
            bib_sel_label = st.selectbox(
                "📚 Selecione a Biblioteca Filosófica (Corpus Ancorado):",
                options=list(mapa_bibs.keys()),
                key="cn_gen_bib_sel",
            )
            bib_sel_id = mapa_bibs[bib_sel_label]

            st.markdown("---")
            modo_origem = st.radio(
                "Escolha a obra de ficção (HQ / Mangá / Livro):",
                options=["📖 Selecionar do meu HqCatalog (prioriza 'Em Leitura')", "✍️ Digitar obra livremente"],
                horizontal=True,
                key="cn_modo_origem_hq",
            )

            hq_id_sel: Optional[int] = None
            obra_ficcao_val = ""
            recorte_val = ""
            contexto_hq_val = ""

            if modo_origem.startswith("📖"):
                hqs_lendo = database.obter_hqs_em_leitura()
                todas_hqs = database.obter_todos_quadrinhos()
                ids_lendo = {int(h["id"]) for h in hqs_lendo}
                opcoes_hq: Dict[str, Dict[str, Any]] = {}
                for h in hqs_lendo:
                    lbl = f"📖 [LENDO] #{h['id']} — {h.get('titulo', '')} ({h.get('edicao') or 'Vol. Único'})"
                    opcoes_hq[lbl] = h
                for h in todas_hqs:
                    if int(h["id"]) not in ids_lendo:
                        lbl = f"📚 #{h['id']} — {h.get('titulo', '')} ({h.get('edicao') or 'Vol. Único'})"
                        opcoes_hq[lbl] = h

                if not opcoes_hq:
                    st.info("Seu catálogo de HQs está vazio. Use a opção 'Digitar obra livremente'.")
                else:
                    hq_lbl = st.selectbox("HQ do Acervo:", options=list(opcoes_hq.keys()), key="cn_hq_picker")
                    hq_obj = opcoes_hq[hq_lbl]
                    hq_id_sel = int(hq_obj["id"])
                    obra_ficcao_val = str(hq_obj.get("titulo") or "")
                    recorte_val = str(hq_obj.get("edicao") or "")
                    contexto_hq_val = str(hq_obj.get("resumo") or "")
                    st.caption(
                        f"Roteiro: `{hq_obj.get('escritor', 'Não informado')}` • "
                        f"Gênero: `{hq_obj.get('genero', 'Outro')}`"
                    )
            else:
                obra_ficcao_val = st.text_input(
                    "Título da HQ, Mangá ou Romance:",
                    placeholder="Ex: Berserk, O Eternauta, Akira, Watchmen, Monster...",
                    key="cn_obra_livre",
                )

            selecao_atual = (modo_origem, hq_id_sel)
            if st.session_state.get("cn_ultima_selecao_hq") != selecao_atual:
                st.session_state["cn_ultima_selecao_hq"] = selecao_atual
                st.session_state["cn_recorte_input"] = recorte_val
                st.session_state["cn_contexto_extra"] = contexto_hq_val

            c_g1, c_g2 = st.columns(2)
            with c_g1:
                recorte_input = st.text_input(
                    "Arco / Volume / Capítulo em foco (opcional):",
                    placeholder="Ex: Arco da Era de Ouro, Vol. 1 a 3, A Nevasca...",
                    key="cn_recorte_input",
                )
            with c_g2:
                limite_spoiler = st.text_input(
                    "🛡️ Proteção anti-spoiler — Até onde você leu? (opcional):",
                    placeholder="Ex: Até o Volume 3 / Capítulo 15 (não revelar nada depois)",
                    key="cn_limite_spoiler",
                )

            c_g3, c_g4 = st.columns([3, 1])
            with c_g3:
                lente_sel = st.selectbox(
                    "🔍 Lente Analítica:",
                    options=narrative_curator.LENTES_ANALISE,
                    key="cn_lente_sel",
                )
            with c_g4:
                qtd_par = st.slider("Nº de Paralelos:", min_value=3, max_value=8, value=3, key="cn_qtd_par")

            c_img1, c_img2 = st.columns([2, 2])
            with c_img1:
                gerar_imagens_chk = st.checkbox(
                    "🎨 Gerar ilustração conceitual para cada paralelo",
                    value=False,
                    key="cn_gerar_imagens",
                    help="Cria uma ilustração editorial exclusiva abaixo de 'Para refletir na leitura' em cada paralelo do guia.",
                )
            with c_img2:
                estilo_img_sel = st.selectbox(
                    "Estilo visual das ilustrações:",
                    options=narrative_curator.ESTILOS_ILUSTRACAO,
                    disabled=not gerar_imagens_chk,
                    key="cn_estilo_img",
                )

            contexto_extra = st.text_area(
                "📝 Notas ou dilemas específicos que chamaram sua atenção (opcional):",
                height=90,
                placeholder="Ex: Fiquei intrigado com a relação entre Griffith e Guts diante do destino e da ambição...",
                key="cn_contexto_extra",
            )

            if st.button("✨ Gerar Guia de Leitura Comentado", type="primary", use_container_width=True, key="cn_btn_gerar") or disparar_via_carrossel:
                if not obra_ficcao_val.strip():
                    st.warning("Informe ou selecione uma obra de ficção.")
                else:
                    try:
                        prog_slot = st.empty()

                        def _atualizar_prog_img(concluidos: int, total: int, titulo_p: str) -> None:
                            pct = min(1.0, concluidos / max(1, total))
                            prog_slot.progress(
                                pct,
                                text=f"🎨 Ilustrando paralelos ({concluidos}/{total}): {titulo_p}",
                            )

                        msg_spinner = (
                            "Mapeando paralelos estruturais, verificando citações e ilustrando cada seção..."
                            if gerar_imagens_chk
                            else "Mapeando paralelos estruturais e verificando citações no texto-fonte..."
                        )
                        with st.spinner(msg_spinner):
                            guia_gerado = narrative_curator.gerar_guia_leitura_comentado(
                                cache_id=bib_sel_id,
                                obra_ficcao=obra_ficcao_val.strip(),
                                recorte_leitura=recorte_input.strip(),
                                contexto_hq=contexto_extra.strip(),
                                lente_analise=lente_sel,
                                limite_spoiler=limite_spoiler.strip(),
                                qtd_paralelos=int(qtd_par),
                                hq_id=hq_id_sel,
                                gerar_imagens=bool(gerar_imagens_chk),
                                estilo_imagem=estilo_img_sel,
                                progresso_imagens_callback=_atualizar_prog_img if gerar_imagens_chk else None,
                            )
                        prog_slot.empty()
                        st.session_state["cn_guia_gerado_preview"] = guia_gerado
                        st.session_state["cn_guia_gerado_hq_id"] = hq_id_sel
                        st.session_state["cn_guia_atual"] = guia_gerado
                        st.session_state["cn_guia_hq_id"] = hq_id_sel
                        st.session_state["cn_chat_cache_id"] = bib_sel_id
                        st.session_state["cn_chat_historico"] = []
                        st.success("✅ Guia gerado e citações verificadas! Confira abaixo ou na aba **3. Guia & Histórico**.")
                    except Exception as ex:
                        st.error(f"Erro ao gerar guia: {ex}")

            guia_preview = st.session_state.get("cn_guia_gerado_preview")
            if guia_preview:
                st.markdown("---")
                _renderizar_visualizador_guia(
                    guia_preview,
                    hq_id_vinculada=st.session_state.get("cn_guia_gerado_hq_id"),
                    key_prefix="gen_preview",
                    guia_id=guia_preview.get("id_salvo"),
                )

    # =================================================================
    # ABA 3: VISUALIZADOR DO GUIA & HISTÓRICO SALVO
    # =================================================================
    with tab_guia:
        guias_salvos = database.listar_guias_narrativos()
        if not guias_salvos and not st.session_state.get("cn_guia_atual"):
            st.info("Nenhum guia gerado ainda. Gere seu primeiro guia na aba **2. Gerar Guia Comentado**.")
        else:
            if guias_salvos:
                opcoes_hist = {
                    f"#{g['id']} — {g['obra_ficcao']} ({g.get('recorte_leitura') or 'Geral'}) | {g.get('biblioteca_nome', '')} [{str(g.get('criado_em', ''))[:10]}]": int(g["id"])
                    for g in guias_salvos
                }
                c_h1, c_h2 = st.columns([5, 1])
                with c_h1:
                    sel_hist_lbl = st.selectbox(
                        "🗂️ Selecionar Guia Salvo:",
                        options=list(opcoes_hist.keys()),
                        key="cn_hist_picker",
                    )
                sel_hist_id = opcoes_hist[sel_hist_lbl]
                with c_h2:
                    st.markdown("<br>", unsafe_allow_html=True)
                    if st.button("🗑️ Excluir", key="cn_btn_del_guia", use_container_width=True):
                        database.deletar_guia_narrativo(sel_hist_id)
                        st.rerun()

                guia_row = database.obter_guia_narrativo_por_id(sel_hist_id)
                if guia_row:
                    guia_data = json.loads(guia_row["guia_json"])
                    st.session_state["cn_guia_atual"] = guia_data
                    st.session_state["cn_guia_hq_id"] = guia_row.get("hq_id")
                    _renderizar_visualizador_guia(
                        guia_data,
                        hq_id_vinculada=guia_row.get("hq_id"),
                        key_prefix=f"hist_{sel_hist_id}",
                        guia_id=sel_hist_id,
                    )
            elif st.session_state.get("cn_guia_atual"):
                _renderizar_visualizador_guia(
                    st.session_state["cn_guia_atual"],
                    hq_id_vinculada=st.session_state.get("cn_guia_hq_id"),
                    key_prefix="sess_atual",
                )

    # =================================================================
    # ABA 4: DIÁLOGO SOCRÁTICO ANCORADO NO CACHE
    # =================================================================
    with tab_chat:
        guia_chat = st.session_state.get("cn_guia_atual")
        caches_lista = database.listar_corpus_caches()

        if not guia_chat or not caches_lista:
            st.info(
                "Gere ou abra um guia na aba **2** ou **3** (com uma biblioteca cadastrada) para iniciar "
                "o Diálogo Socrático ancorado no texto-fonte."
            )
        else:
            st.caption(
                f"Conversando sobre **{guia_chat.get('obra_ficcao', '')}** com base no corpus ancorado."
            )
            mapa_chat_bib = {
                f"#{c['id']} — {c['nome_biblioteca']} ({_badge_status_cache(c)})": int(c["id"])
                for c in caches_lista
            }
            chat_bib_lbl = st.selectbox(
                "Biblioteca / Cache para o Diálogo:",
                options=list(mapa_chat_bib.keys()),
                key="cn_chat_bib_picker",
            )
            chat_cache_id = mapa_chat_bib[chat_bib_lbl]

            if "cn_chat_historico" not in st.session_state:
                st.session_state["cn_chat_historico"] = []

            for msg in st.session_state["cn_chat_historico"]:
                with st.chat_message(msg["role"]):
                    st.markdown(msg["content"])

            pergunta = st.chat_input(
                "Ex: Onde na obra o autor contradiz a postura desse personagem? Cite a passagem exata."
            )
            if pergunta:
                st.session_state["cn_chat_historico"].append({"role": "user", "content": pergunta})
                with st.chat_message("user"):
                    st.markdown(pergunta)
                with st.chat_message("assistant"):
                    with st.spinner("Consultando o corpus ancorado..."):
                        try:
                            resp_txt, meta_chat = narrative_curator.responder_dialogo_socratico(
                                cache_id=chat_cache_id,
                                guia_atual=guia_chat,
                                historico_mensagens=st.session_state["cn_chat_historico"][:-1],
                                pergunta_usuario=pergunta,
                            )
                            st.markdown(resp_txt)
                            if meta_chat.get("usou_cache"):
                                st.caption(f"⚡ Respondido via Context Cache ({meta_chat.get('cached_tokens', 0):,} tokens em cache)")
                            st.session_state["cn_chat_historico"].append({"role": "assistant", "content": resp_txt})
                        except Exception as ex:
                            st.error(f"Erro no diálogo socrático: {ex}")
