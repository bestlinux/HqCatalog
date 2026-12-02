"""
Interface Streamlit da sessão "Personagens" (tema Escuro Editorial).

Fluxo principal:
- Aba 1 ("Descobrir por HQ"): combobox "HQ do Acervo" (priorizando Em Leitura),
  extração sob demanda dos personagens, botão "Carregar Dados do Personagem"
  (Wikipédia 0-token -> fallback Google Search + IA), exibição estruturada,
  seletor de estilo + botão manual "Gerar Imagem de IA do Personagem" (upload
  para 'personagens/' no Firebase Storage) e persistência no Turso/SQLite.
- Aba 2 ("Personagens Cadastrados"): listagem filtrável e CRUD completo
  (visualizar, criar manual, editar, gerar/trocar imagem e excluir com remoção
  automática da imagem no Firebase Storage).
"""

import html as _html
import json
from typing import Any, Callable, Dict, List, Optional

import streamlit as st

import database
import edicao_dia_carousel
import personagens_service
import storage_service


def _carregar_hqs_para_combo() -> Dict[str, Dict[str, Any]]:
    """Monta o dicionário de opções do combobox 'HQ do Acervo', priorizando 'Em Leitura'."""
    df_hqs = database.listar_todas_hqs()
    if df_hqs is None or getattr(df_hqs, "empty", True):
        return {}

    registros = df_hqs.to_dict(orient="records")
    registros.sort(
        key=lambda r: (
            0 if str(r.get("lido") or "").strip().lower() == "lendo" else 1,
            str(r.get("titulo") or "").lower(),
        )
    )

    opcoes: Dict[str, Dict[str, Any]] = {}
    for r in registros:
        status_tag = "📖 [Em Leitura] " if str(r.get("lido") or "").strip().lower() == "lendo" else ""
        ed_str = f" — {r['edicao']}" if str(r.get("edicao") or "").strip() else ""
        lbl = f"{status_tag}#{r['id']} {r.get('titulo', 'Sem título')}{ed_str}"
        opcoes[lbl] = r
    return opcoes


def _parse_ficha_json(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    return {}


def _renderizar_ficha_personagem(dados: Dict[str, Any]) -> None:
    """Renderiza a ficha completa do personagem em layout Escuro Editorial."""
    nome = str(dados.get("nome") or "Sem nome").strip()
    obra = str(dados.get("obra_origem") or "").strip()
    fonte = str(dados.get("fonte_dados") or "").strip()
    fonte_url = str(dados.get("fonte_url") or "").strip()
    img_url = str(dados.get("imagem_url") or "").strip()

    if img_url:
        col_img, col_head = st.columns([1.0, 2.8], gap="large")
        with col_img:
            st.image(img_url, use_container_width=True)
            if dados.get("imagem_estilo"):
                st.caption(f"Estilo: {dados['imagem_estilo']}")
    else:
        col_head = st.container()

    with col_head:
        st.subheader(nome)
        sub_partes = []
        if obra:
            sub_partes.append(f"Obra: **{obra}**")
        if fonte:
            if fonte_url and fonte_url.startswith("http"):
                sub_partes.append(f"Fonte: [{fonte}]({fonte_url})")
            else:
                sub_partes.append(f"Fonte: **{fonte}**")
        if sub_partes:
            st.caption(" · ".join(sub_partes))

        resumo = str(dados.get("resumo_biografico") or "").strip()
        if resumo:
            st.markdown(
                f'<div class="hq-resumo-quote">{_html.escape(resumo)}</div>',
                unsafe_allow_html=True,
            )

    ficha_extra = _parse_ficha_json(dados.get("ficha_completa_json"))

    # Perfil narrativo (para graphic novels / fallback Google Search + IA)
    perfil_narr = ficha_extra.get("perfil_narrativo") or []
    if isinstance(perfil_narr, list) and perfil_narr:
        st.markdown("#### Quem é na história")
        for item in perfil_narr:
            if isinstance(item, dict) and (item.get("titulo") or item.get("texto")):
                st.markdown(f"**{item.get('titulo', '')}:** {item.get('texto', '')}")

    # Seções enciclopédicas estruturadas
    grupos = [
        (
            "Informações gerais",
            [
                ("Primeira aparição", dados.get("primeira_aparicao")),
                ("Criado(a) por", dados.get("criadores")),
                ("Editora", dados.get("editora")),
            ],
        ),
        (
            "Informações pessoais",
            [
                ("Estado atual", dados.get("estado_atual")),
                ("Nome completo", dados.get("nome_completo")),
                ("Codinomes conhecidos", dados.get("codinomes")),
            ],
        ),
        (
            "Características físicas e aparições",
            [
                ("Espécie", dados.get("especie")),
                ("Gênero", dados.get("genero")),
            ],
        ),
        (
            "Família e relacionamentos",
            [
                ("Família", dados.get("familia")),
            ],
        ),
        (
            "Informações profissionais e afiliações",
            [
                ("Ocupação", dados.get("ocupacao")),
                ("Aliados", dados.get("aliados")),
                ("Inimigos", dados.get("inimigos")),
                ("Afiliações", dados.get("afiliacoes")),
                ("Base de operações", dados.get("base_operacoes")),
            ],
        ),
    ]

    for titulo_grupo, pares in grupos:
        pares_validos = [(k, str(v or "").strip()) for k, v in pares if str(v or "").strip()]
        if not pares_validos:
            continue
        st.markdown(f"#### {titulo_grupo}")
        itens_html = "".join(
            f'<div><div class="hq-meta-label">{_html.escape(k)}</div>'
            f'<div class="hq-meta-value">{_html.escape(v).replace(chr(10), "<br>")}</div></div>'
            for k, v in pares_validos
        )
        st.markdown(f'<div class="hq-meta-grid">{itens_html}</div>', unsafe_allow_html=True)

    # Fontes adicionais do grounding, se houver
    fontes_lista = ficha_extra.get("fontes") or []
    if isinstance(fontes_lista, list) and len(fontes_lista) > 1:
        with st.expander("Fontes consultadas", expanded=False):
            for u in fontes_lista:
                if isinstance(u, str) and u.startswith("http"):
                    st.markdown(f"- [{u}]({u})")

    if str(dados.get("notas_pessoais") or "").strip():
        st.markdown("#### Notas pessoais")
        st.write(dados["notas_pessoais"])


def _renderizar_formulario_personagem(
    dados_iniciais: Dict[str, Any],
    key_prefix: str,
    texto_submit: str = "Salvar alterações",
) -> Optional[Dict[str, Any]]:
    """Renderiza formulário de criação/edição manual de personagem. Retorna dict ao submeter."""
    with st.form(f"{key_prefix}_form", clear_on_submit=False):
        c1, c2 = st.columns(2)
        with c1:
            nome = st.text_input("Nome *", value=str(dados_iniciais.get("nome") or ""))
            nome_completo = st.text_input("Nome completo", value=str(dados_iniciais.get("nome_completo") or ""))
            editora = st.text_input("Editora", value=str(dados_iniciais.get("editora") or ""))
            primeira_aparicao = st.text_input("Primeira aparição", value=str(dados_iniciais.get("primeira_aparicao") or ""))
            criadores = st.text_input("Criado(a) por", value=str(dados_iniciais.get("criadores") or ""))
            estado_atual = st.text_input("Estado atual", value=str(dados_iniciais.get("estado_atual") or ""))
        with c2:
            obra_origem = st.text_input("Obra / HQ de origem", value=str(dados_iniciais.get("obra_origem") or ""))
            codinomes = st.text_input("Codinomes conhecidos", value=str(dados_iniciais.get("codinomes") or ""))
            especie = st.text_input("Espécie", value=str(dados_iniciais.get("especie") or ""))
            genero = st.text_input("Gênero", value=str(dados_iniciais.get("genero") or ""))
            base_operacoes = st.text_input("Base de operações", value=str(dados_iniciais.get("base_operacoes") or ""))
            fonte_url = st.text_input("URL de referência", value=str(dados_iniciais.get("fonte_url") or ""))

        resumo_biografico = st.text_area(
            "Resumo biográfico / Visão geral",
            value=str(dados_iniciais.get("resumo_biografico") or ""),
            height=110,
        )
        c3, c4 = st.columns(2)
        with c3:
            familia = st.text_area("Família e relacionamentos", value=str(dados_iniciais.get("familia") or ""), height=90)
            ocupacao = st.text_area("Ocupação", value=str(dados_iniciais.get("ocupacao") or ""), height=80)
            aliados = st.text_area("Aliados", value=str(dados_iniciais.get("aliados") or ""), height=80)
        with c4:
            inimigos = st.text_area("Inimigos", value=str(dados_iniciais.get("inimigos") or ""), height=90)
            afiliacoes = st.text_area("Afiliações", value=str(dados_iniciais.get("afiliacoes") or ""), height=80)
            notas_pessoais = st.text_area("Notas pessoais", value=str(dados_iniciais.get("notas_pessoais") or ""), height=80)

        enviado = st.form_submit_button(texto_submit, type="primary", use_container_width=True)
        if enviado:
            if not nome.strip():
                st.warning("Informe o nome do personagem.")
                return None
            return {
                "hq_id": dados_iniciais.get("hq_id"),
                "obra_origem": obra_origem.strip(),
                "nome": nome.strip(),
                "nome_completo": nome_completo.strip(),
                "codinomes": codinomes.strip(),
                "primeira_aparicao": primeira_aparicao.strip(),
                "criadores": criadores.strip(),
                "editora": editora.strip(),
                "estado_atual": estado_atual.strip(),
                "especie": especie.strip(),
                "genero": genero.strip(),
                "familia": familia.strip(),
                "ocupacao": ocupacao.strip(),
                "aliados": aliados.strip(),
                "inimigos": inimigos.strip(),
                "afiliacoes": afiliacoes.strip(),
                "base_operacoes": base_operacoes.strip(),
                "resumo_biografico": resumo_biografico.strip(),
                "ficha_completa_json": dados_iniciais.get("ficha_completa_json", "{}"),
                "fonte_dados": dados_iniciais.get("fonte_dados") or "Manual",
                "fonte_url": fonte_url.strip(),
                "imagem_url": dados_iniciais.get("imagem_url", ""),
                "imagem_estilo": dados_iniciais.get("imagem_estilo", ""),
                "notas_pessoais": notas_pessoais.strip(),
            }
    return None


def renderizar_pagina_personagens(
    voltar_callback: Callable[[], None],
    resolver_modelo_callback: Optional[Callable[[str], str]] = None,
) -> None:
    """Renderiza a página completa da sessão 'Personagens'."""
    col_tit, col_voltar = st.columns([4.5, 1], vertical_alignment="center")
    with col_tit:
        st.title("Personagens")
        st.caption(
            "Extraia personagens das suas HQs, carregue fichas detalhadas da Wikipédia ou Google/IA "
            "e gere retratos sob demanda salvos no Firebase Storage."
        )
    with col_voltar:
        if st.button("Voltar ao catálogo", key="pers_btn_voltar", use_container_width=True):
            voltar_callback()

    modelo_ativo = resolver_modelo_callback("texto") if resolver_modelo_callback else None

    if "pers_extraidos_por_hq" not in st.session_state:
        st.session_state["pers_extraidos_por_hq"] = {}
    if "pers_ficha_ativa" not in st.session_state:
        st.session_state["pers_ficha_ativa"] = None

    tab_descobrir, tab_crud = st.tabs(
        ["Descobrir por HQ", "Personagens cadastrados (CRUD)"]
    )

    # =================================================================
    # ABA 1: DESCOBRIR & CARREGAR DADOS POR HQ
    # =================================================================
    with tab_descobrir:
        opcoes_hq = _carregar_hqs_para_combo()

        hq_carrossel = edicao_dia_carousel.renderizar_carrossel_edicao_dia(
            key_prefix="personagens",
            label_acao="👥 Personagens",
            subtitulo="Clique em uma das 5 edições para identificar automaticamente seus personagens.",
        )
        if hq_carrossel is not None:
            cid = int(hq_carrossel["id"])
            ctit = str(hq_carrossel.get("titulo") or "")
            for lbl_k, obj_v in opcoes_hq.items():
                if int(obj_v["id"]) == cid:
                    st.session_state["pers_hq_picker"] = lbl_k
                    break
            st.session_state["pers_ultimo_hq_id"] = cid
            st.session_state["pers_ficha_ativa"] = None
            with st.spinner(f"Identificando personagens de '{ctit}'..."):
                encontrados_c = personagens_service.extrair_personagens_da_hq(
                    hq_carrossel,
                    modelo=modelo_ativo,
                )
            st.session_state["pers_extraidos_por_hq"][cid] = encontrados_c
            if not encontrados_c:
                st.toast(f"Nenhum personagem identificado automaticamente em '{ctit}'.", icon="⚠️")
            st.rerun()

        if not opcoes_hq:
            st.info("Seu catálogo de HQs está vazio. Cadastre uma HQ primeiro ou use a aba de CRUD para cadastro manual.")
        else:
            col_sel, col_btn_ext = st.columns([3.2, 1.4], vertical_alignment="bottom")
            with col_sel:
                hq_lbl = st.selectbox(
                    "HQ do Acervo:",
                    options=list(opcoes_hq.keys()),
                    key="pers_hq_picker",
                )
            hq_obj = opcoes_hq[hq_lbl]
            hq_id = int(hq_obj["id"])
            hq_titulo = str(hq_obj.get("titulo") or "")
            hq_editora = str(hq_obj.get("editora") or "")
            hq_escritor = str(hq_obj.get("escritor") or "")

            # Limpa ficha aberta ao trocar de HQ no combobox
            if st.session_state.get("pers_ultimo_hq_id") != hq_id:
                st.session_state["pers_ultimo_hq_id"] = hq_id
                st.session_state["pers_ficha_ativa"] = None

            with col_btn_ext:
                if st.button(
                    "Identificar personagens da HQ",
                    key="pers_btn_identificar",
                    type="primary",
                    use_container_width=True,
                    help="Analisa o resumo/resenha cadastrado para listar os personagens desta HQ.",
                ):
                    with st.spinner(f"Identificando personagens de '{hq_titulo}'..."):
                        encontrados = personagens_service.extrair_personagens_da_hq(
                            hq_obj,
                            modelo=modelo_ativo,
                        )
                    st.session_state["pers_extraidos_por_hq"][hq_id] = encontrados
                    if not encontrados:
                        st.warning("Nenhum personagem foi identificado automaticamente. Você pode adicionar um nome manualmente abaixo.")

            st.caption(
                f"Editora: `{hq_editora or 'Não informada'}` · "
                f"Roteiro: `{hq_escritor or 'Não informado'}` · "
                f"Gênero: `{hq_obj.get('genero') or 'Outro'}`"
            )

            lista_pers: List[Dict[str, str]] = st.session_state["pers_extraidos_por_hq"].get(hq_id, [])

            # Permite adicionar manualmente um personagem à lista da HQ selecionada
            with st.expander("Adicionar personagem manualmente nesta HQ", expanded=(not bool(lista_pers))):
                c_add1, c_add2 = st.columns([3.2, 1.2], vertical_alignment="bottom")
                with c_add1:
                    nome_manual_hq = st.text_input(
                        "Nome do personagem",
                        placeholder="Ex: Homem-Aranha, Ulisses, Mediterrânea...",
                        key=f"pers_input_manual_{hq_id}",
                    )
                with c_add2:
                    if st.button("Adicionar à lista", key=f"pers_btn_add_lista_{hq_id}", use_container_width=True):
                        nm = (nome_manual_hq or "").strip()
                        if nm:
                            atual = list(st.session_state["pers_extraidos_por_hq"].get(hq_id, []))
                            if not any(p["nome"].lower() == nm.lower() for p in atual):
                                atual.append({"nome": nm, "papel": "Adicionado manualmente", "contexto": ""})
                                st.session_state["pers_extraidos_por_hq"][hq_id] = atual
                                st.rerun()

            if lista_pers:
                st.markdown("#### Personagens encontrados")
                for idx, p_item in enumerate(lista_pers):
                    p_nome = p_item["nome"]
                    p_papel = p_item.get("papel", "")
                    p_ctx = p_item.get("contexto", "")
                    ja_salvo = database.buscar_personagem_por_nome(p_nome, hq_id=hq_id)

                    with st.container(border=True):
                        c_info, c_acao = st.columns([3.0, 1.5], vertical_alignment="center")
                        with c_info:
                            status_txt = f" · Já cadastrado (#{ja_salvo['id']})" if ja_salvo else ""
                            st.markdown(f"**{p_nome}** — *{p_papel}*{status_txt}")
                            if p_ctx:
                                st.caption(p_ctx)
                        with c_acao:
                            btn_lbl = "Carregar Dados do Personagem"
                            if st.button(
                                btn_lbl,
                                key=f"pers_btn_carregar_{hq_id}_{idx}",
                                use_container_width=True,
                            ):
                                if ja_salvo:
                                    # 0 tokens: carrega direto do banco
                                    st.session_state["pers_ficha_ativa"] = dict(ja_salvo)
                                    st.toast(f"'{p_nome}' carregado do banco (0 tokens gastos).")
                                    st.rerun()
                                else:
                                    with st.spinner(f"Buscando dados de '{p_nome}' (Wikipédia / Google)..."):
                                        ficha = personagens_service.buscar_dados_personagem_online(
                                            nome=p_nome,
                                            obra_origem=hq_titulo,
                                            editora=hq_editora,
                                            escritor=hq_escritor,
                                            modelo=modelo_ativo,
                                        )
                                        ficha["hq_id"] = hq_id
                                        ficha["obra_origem"] = hq_titulo
                                    st.session_state["pers_ficha_ativa"] = ficha
                                    st.rerun()

            # Painel da ficha carregada
            ficha_ativa = st.session_state.get("pers_ficha_ativa")
            if isinstance(ficha_ativa, dict) and ficha_ativa.get("nome"):
                st.markdown("---")
                with st.container(border=True):
                    _renderizar_ficha_personagem(ficha_ativa)

                    st.markdown("---")

                    # Geração manual de imagem de IA (NUNCA automática) com seletor de estilo
                    estilo_atual = ficha_ativa.get("imagem_estilo")
                    idx_est = (
                        personagens_service.ESTILOS_IMAGEM_PERSONAGEM.index(estilo_atual)
                        if estilo_atual in personagens_service.ESTILOS_IMAGEM_PERSONAGEM
                        else 0
                    )
                    c_est, c_img_btn = st.columns([2.2, 1.5], vertical_alignment="bottom")
                    with c_est:
                        estilo_sel = st.selectbox(
                            "Estilo visual da imagem:",
                            options=personagens_service.ESTILOS_IMAGEM_PERSONAGEM,
                            index=idx_est,
                            key="pers_estilo_img_ativa",
                        )
                    with c_img_btn:
                        if st.button(
                            "Gerar Imagem de IA do Personagem",
                            key="pers_btn_gerar_img_ativa",
                            use_container_width=True,
                            help="Gera um retrato editorial do personagem sob demanda e salva na pasta 'personagens/' do Firebase Storage.",
                        ):
                            with st.spinner(f"Gerando imagem de '{ficha_ativa['nome']}' ({estilo_sel})..."):
                                url_img = personagens_service.gerar_imagem_personagem(
                                    ficha_ativa,
                                    estilo_visual=estilo_sel,
                                )
                            if url_img:
                                ficha_ativa["imagem_url"] = url_img
                                ficha_ativa["imagem_estilo"] = estilo_sel
                                # Se já estiver persistido no banco, atualiza imediatamente
                                if ficha_ativa.get("id"):
                                    database.atualizar_personagem(
                                        int(ficha_ativa["id"]),
                                        {"imagem_url": url_img, "imagem_estilo": estilo_sel, "nome": ficha_ativa["nome"]},
                                    )
                                st.session_state["pers_ficha_ativa"] = ficha_ativa
                                st.toast("Imagem gerada e registrada no Firebase Storage!")
                                st.rerun()
                            else:
                                st.warning("Não foi possível gerar a imagem no momento. Tente novamente.")

                    st.markdown("")
                    c_sav, c_reb, c_limp = st.columns([1.6, 1.4, 1.0])
                    with c_sav:
                        eh_existente = bool(ficha_ativa.get("id"))
                        lbl_salvar = "Atualizar Personagem no Banco" if eh_existente else "Salvar Personagem no Banco"
                        if st.button(lbl_salvar, key="pers_btn_salvar_ativa", type="primary", use_container_width=True):
                            nome_salvo = ficha_ativa["nome"]
                            if eh_existente:
                                database.atualizar_personagem(int(ficha_ativa["id"]), ficha_ativa)
                                st.toast(f"Personagem '{nome_salvo}' atualizado! Pronto para o próximo.")
                            else:
                                novo_id = database.salvar_personagem(ficha_ativa)
                                st.toast(f"Personagem '{nome_salvo}' salvo (#{novo_id})! Pronto para o próximo.")
                            # Limpa completamente a tela (ficha ativa + lista de personagens encontrados)
                            st.session_state["pers_ficha_ativa"] = None
                            st.session_state["pers_extraidos_por_hq"] = {}
                            st.rerun()
                    with c_reb:
                        if st.button(
                            "Rebuscar na internet",
                            key="pers_btn_rebuscar",
                            use_container_width=True,
                            help="Faz nova busca na Wikipédia / Google+IA para atualizar os dados.",
                        ):
                            with st.spinner(f"Rebuscando '{ficha_ativa['nome']}'..."):
                                nova_ficha = personagens_service.buscar_dados_personagem_online(
                                    nome=ficha_ativa["nome"],
                                    obra_origem=ficha_ativa.get("obra_origem") or hq_titulo,
                                    editora=ficha_ativa.get("editora") or hq_editora,
                                    escritor=hq_escritor,
                                    modelo=modelo_ativo,
                                )
                                if ficha_ativa.get("id"):
                                    nova_ficha["id"] = ficha_ativa["id"]
                                if ficha_ativa.get("imagem_url"):
                                    nova_ficha["imagem_url"] = ficha_ativa["imagem_url"]
                                    nova_ficha["imagem_estilo"] = ficha_ativa.get("imagem_estilo", "")
                                nova_ficha["hq_id"] = ficha_ativa.get("hq_id", hq_id)
                                nova_ficha["obra_origem"] = ficha_ativa.get("obra_origem") or hq_titulo
                            st.session_state["pers_ficha_ativa"] = nova_ficha
                            st.rerun()
                    with c_limp:
                        if st.button("Fechar ficha", key="pers_btn_fechar_ficha", use_container_width=True):
                            st.session_state["pers_ficha_ativa"] = None
                            st.rerun()

    # =================================================================
    # ABA 2: PERSONAGENS CADASTRADOS (CRUD COMPLETO)
    # =================================================================
    with tab_crud:
        c_f1, c_f2 = st.columns([3.0, 1.4], vertical_alignment="bottom")
        with c_f1:
            filtro_txt = st.text_input(
                "Buscar personagem cadastrado",
                placeholder="Nome, nome real, codinome, obra ou editora...",
                key="pers_crud_filtro",
            )
        with c_f2:
            mostrar_novo = st.toggle("Novo personagem manual", key="pers_toggle_novo_manual")

        if mostrar_novo:
            with st.container(border=True):
                st.markdown("#### Cadastrar personagem manualmente")
                dados_novo = _renderizar_formulario_personagem(
                    {"fonte_dados": "Manual"},
                    key_prefix="pers_novo_manual",
                    texto_submit="Cadastrar personagem",
                )
                if dados_novo:
                    nid = database.salvar_personagem(dados_novo)
                    st.success(f"Personagem '{dados_novo['nome']}' cadastrado (#{nid}).")
                    st.rerun()

        personagens_lista = database.listar_personagens(filtro_texto=filtro_txt)
        st.caption(f"{len(personagens_lista)} personagem(ns) encontrado(s).")

        if not personagens_lista:
            st.info("Nenhum personagem cadastrado ainda. Use a aba **Descobrir por HQ** ou ative **Novo personagem manual**.")
        else:
            for p_row in personagens_lista:
                pid = int(p_row["id"])
                with st.container(border=True):
                    c_thumb, c_res, c_btns = st.columns([0.75, 3.0, 1.35], vertical_alignment="center")
                    with c_thumb:
                        if str(p_row.get("imagem_url") or "").strip():
                            st.image(p_row["imagem_url"], use_container_width=True)
                        else:
                            st.caption("Sem imagem")
                    with c_res:
                        nome_comp = f" ({p_row['nome_completo']})" if str(p_row.get("nome_completo") or "").strip() else ""
                        st.markdown(f"**#{pid} · {p_row['nome']}**{nome_comp}")
                        meta_curta = [
                            m for m in [
                                p_row.get("obra_origem"),
                                p_row.get("editora"),
                                p_row.get("fonte_dados"),
                            ]
                            if str(m or "").strip()
                        ]
                        if meta_curta:
                            st.caption(" · ".join(meta_curta))
                        bio_curta = str(p_row.get("resumo_biografico") or "").strip()
                        if bio_curta:
                            st.caption(bio_curta[:160] + ("..." if len(bio_curta) > 160 else ""))
                    with c_btns:
                        if st.button("Ver / Editar", key=f"pers_crud_open_{pid}", use_container_width=True):
                            if st.session_state.get("pers_crud_ativo_id") == pid:
                                st.session_state["pers_crud_ativo_id"] = None
                            else:
                                st.session_state["pers_crud_ativo_id"] = pid
                            st.rerun()
                        with st.popover("Excluir", use_container_width=True):
                            st.caption(
                                f"Confirmar exclusão de **{p_row['nome']}**? "
                                "A imagem vinculada na pasta `personagens/` do Firebase Storage também será removida."
                            )
                            if st.button("Confirmar exclusão", key=f"pers_crud_del_ok_{pid}", type="primary", use_container_width=True):
                                database.deletar_personagem(pid)
                                if st.session_state.get("pers_crud_ativo_id") == pid:
                                    st.session_state["pers_crud_ativo_id"] = None
                                st.toast(f"Personagem '{p_row['nome']}' excluído.")
                                st.rerun()

                    if st.session_state.get("pers_crud_ativo_id") == pid:
                        st.markdown("---")
                        sub_ver, sub_edit, sub_img = st.tabs(["Ficha completa", "Editar dados", "Imagem (IA / Upload)"])
                        with sub_ver:
                            _renderizar_ficha_personagem(p_row)
                        with sub_edit:
                            dados_edit = _renderizar_formulario_personagem(
                                p_row,
                                key_prefix=f"pers_edit_{pid}",
                                texto_submit="Salvar alterações",
                            )
                            if dados_edit:
                                database.atualizar_personagem(pid, dados_edit)
                                st.toast(f"Personagem '{dados_edit['nome']}' atualizado!")
                                st.rerun()
                        with sub_img:
                            estilo_cur = p_row.get("imagem_estilo")
                            idx_cur = (
                                personagens_service.ESTILOS_IMAGEM_PERSONAGEM.index(estilo_cur)
                                if estilo_cur in personagens_service.ESTILOS_IMAGEM_PERSONAGEM
                                else 0
                            )
                            ci1, ci2 = st.columns([2.2, 1.5], vertical_alignment="bottom")
                            with ci1:
                                estilo_crud = st.selectbox(
                                    "Estilo visual da imagem:",
                                    options=personagens_service.ESTILOS_IMAGEM_PERSONAGEM,
                                    index=idx_cur,
                                    key=f"pers_crud_estilo_{pid}",
                                )
                            with ci2:
                                if st.button(
                                    "Gerar Imagem de IA do Personagem",
                                    key=f"pers_crud_gen_img_{pid}",
                                    type="primary",
                                    use_container_width=True,
                                ):
                                    with st.spinner(f"Gerando imagem de '{p_row['nome']}'..."):
                                        url_nova = personagens_service.gerar_imagem_personagem(
                                            p_row,
                                            estilo_visual=estilo_crud,
                                        )
                                    if url_nova:
                                        url_antiga = str(p_row.get("imagem_url") or "").strip()
                                        database.atualizar_personagem(
                                            pid,
                                            {"imagem_url": url_nova, "imagem_estilo": estilo_crud, "nome": p_row["nome"]},
                                        )
                                        if (
                                            url_antiga
                                            and url_antiga != url_nova
                                            and url_antiga.startswith("https://firebasestorage.googleapis.com/")
                                        ):
                                            storage_service.deletar_imagem_por_url(url_antiga)
                                        st.toast("Nova imagem salva no Firebase Storage!")
                                        st.rerun()
                                    else:
                                        st.warning("Não foi possível gerar a imagem agora.")

                            up_img = st.file_uploader(
                                "Ou envie uma imagem manualmente (JPG, PNG, WebP)",
                                type=["jpg", "jpeg", "png", "webp"],
                                key=f"pers_crud_up_{pid}",
                            )
                            if up_img is not None:
                                if st.button("Salvar imagem enviada", key=f"pers_crud_up_save_{pid}"):
                                    with st.spinner("Enviando para o Firebase Storage..."):
                                        url_up = storage_service.upload_imagem(
                                            up_img.getvalue(),
                                            pasta="personagens",
                                            nome_arquivo=str(p_row["nome"])[:40],
                                            max_dim=1024,
                                            quality=85,
                                        )
                                    if url_up:
                                        database.atualizar_personagem(
                                            pid,
                                            {"imagem_url": url_up, "imagem_estilo": "Upload manual", "nome": p_row["nome"]},
                                        )
                                        st.toast("Imagem enviada para a pasta 'personagens/'!")
                                        st.rerun()
