"""
Interface Streamlit da sessão "Sinopse" (tema Escuro Editorial).

Fluxo principal:
- Aba 1 ("Identificar Sinopse"): combobox "HQ do Acervo:" (priorizando Em Leitura)
  com o botão "Identificar Sinopse" ao lado. Consulta o banco primeiro (0 tokens)
  e, se não houver registro salvo, realiza busca online via Gemini + Google Search
  Grounding ("Modo IA"). Exibe ficha editorial estruturada (introdução, sinopse,
  créditos/publicação original, especificações, preço/disponibilidade e fontes)
  com opção de salvar no banco e checkbox opcional para copiar a sinopse para o
  campo Resumo da HQ no catálogo principal.
- Aba 2 ("Sinopses cadastradas (CRUD)"): listagem filtrável e CRUD completo
  (visualizar, criar manual, editar, sincronizar com a HQ e excluir).
"""

import base64
import html as _html
import json
from typing import Any, Callable, Dict, List, Optional

import streamlit as st

import database
import edicao_dia_carousel
import sinopses_service


def _carregar_hqs_para_combo(excluir_ja_cadastradas: bool = True) -> Dict[str, Dict[str, Any]]:
    """
    Monta o dicionário de opções do combobox 'HQ do Acervo:', priorizando 'Em Leitura'.
    Quando excluir_ja_cadastradas=True, oculta HQs que já possuem sinopse salva.
    """
    df_hqs = database.listar_todas_hqs()
    if df_hqs is None or getattr(df_hqs, "empty", True):
        return {}

    ids_com_sinopse = set()
    if excluir_ja_cadastradas:
        try:
            for s in database.listar_sinopses_hqs() or []:
                if s.get("hq_id") is not None:
                    ids_com_sinopse.add(int(s["hq_id"]))
        except Exception:
            ids_com_sinopse = set()

    registros = df_hqs.to_dict(orient="records")
    if ids_com_sinopse:
        registros = [r for r in registros if int(r["id"]) not in ids_com_sinopse]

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


def _resolver_capa_para_st_image(capa_raw: Any) -> Any:
    """Converte campo 'capa' (URL, data URI ou base64) em formato aceito por st.image."""
    s = str(capa_raw or "").strip()
    if not s:
        return None
    if s.startswith("http://") or s.startswith("https://") or s.startswith("data:image/"):
        return s
    try:
        return base64.b64decode(s)
    except Exception:
        return None


def _obter_capa_hq(hq_id: Any) -> Any:
    if not hq_id:
        return None
    try:
        hq = database.obter_hq_por_id(int(hq_id))
        if hq:
            return _resolver_capa_para_st_image(hq.get("capa"))
    except Exception:
        return None
    return None


def _renderizar_ficha_sinopse(dados: Dict[str, Any], capa_img: Any = None) -> None:
    """Renderiza a ficha editorial completa da HQ em layout Escuro Editorial."""
    titulo = str(dados.get("titulo_oficial") or dados.get("titulo_hq") or "Sem título").strip()
    editora = str(dados.get("editora") or "").strip()
    data_pub = str(dados.get("data_publicacao") or "").strip()
    fonte = str(dados.get("fonte_dados") or "").strip()
    fonte_url = str(dados.get("fonte_url") or "").strip()

    if capa_img is not None:
        col_img, col_head = st.columns([0.95, 2.85], gap="large")
        with col_img:
            st.image(capa_img, use_container_width=True)
    else:
        col_head = st.container()

    with col_head:
        st.subheader(titulo)
        sub_partes = []
        if editora:
            sub_partes.append(f"Editora: **{editora}**")
        if data_pub:
            sub_partes.append(f"Publicação: **{data_pub}**")
        if fonte:
            if fonte_url and fonte_url.startswith("http"):
                sub_partes.append(f"Fonte: [{fonte}]({fonte_url})")
            else:
                sub_partes.append(f"Fonte: **{fonte}**")
        if sub_partes:
            st.caption(" · ".join(sub_partes))

        intro = str(dados.get("introducao_editorial") or "").strip()
        if intro:
            st.markdown(
                f'<div class="hq-resumo-quote">{_html.escape(intro)}</div>',
                unsafe_allow_html=True,
            )

    sinopse = str(dados.get("sinopse") or "").strip()
    if sinopse:
        st.markdown("#### Sinopse")
        st.write(sinopse)

    grupos = [
        (
            "Créditos e Publicação Original",
            [
                ("Roteiro", dados.get("roteiro")),
                ("Arte", dados.get("arte")),
                ("Publicação original", dados.get("publicacao_original")),
                ("Editora", dados.get("editora")),
                ("Data de publicação", dados.get("data_publicacao")),
            ],
        ),
        (
            "Especificações",
            [
                ("Formato", dados.get("formato")),
                ("Lombada e capa", dados.get("lombada_capa")),
                ("Páginas", dados.get("paginas")),
                ("Classificação indicativa", dados.get("classificacao_indicativa")),
                ("ISBN", dados.get("isbn")),
            ],
        ),
        (
            "Preço e Disponibilidade",
            [
                ("Preço de capa", dados.get("preco_capa")),
                ("Disponibilidade", dados.get("disponibilidade")),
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

    ficha_extra = _parse_ficha_json(dados.get("ficha_completa_json"))
    fontes_lista = ficha_extra.get("fontes") or []
    if isinstance(fontes_lista, list) and fontes_lista:
        with st.expander("Fontes consultadas", expanded=False):
            for u in fontes_lista:
                if isinstance(u, str) and u.startswith("http"):
                    st.markdown(f"- [{u}]({u})")

    if str(dados.get("notas_pessoais") or "").strip():
        st.markdown("#### Notas pessoais")
        st.write(dados["notas_pessoais"])


def _renderizar_formulario_sinopse(
    dados_iniciais: Dict[str, Any],
    key_prefix: str,
    texto_submit: str = "Salvar alterações",
) -> Optional[Dict[str, Any]]:
    """Renderiza formulário de criação/edição manual de sinopse. Retorna dict ao submeter."""
    with st.form(f"{key_prefix}_form", clear_on_submit=False):
        c1, c2 = st.columns(2)
        with c1:
            titulo_oficial = st.text_input("Título oficial da edição *", value=str(dados_iniciais.get("titulo_oficial") or ""))
            editora = st.text_input("Editora", value=str(dados_iniciais.get("editora") or ""))
            data_publicacao = st.text_input("Data de publicação", value=str(dados_iniciais.get("data_publicacao") or ""))
            roteiro = st.text_input("Roteiro", value=str(dados_iniciais.get("roteiro") or ""))
            arte = st.text_input("Arte", value=str(dados_iniciais.get("arte") or ""))
            publicacao_original = st.text_input("Publicação original", value=str(dados_iniciais.get("publicacao_original") or ""))
        with c2:
            formato = st.text_input("Formato", value=str(dados_iniciais.get("formato") or ""))
            lombada_capa = st.text_input("Lombada e capa", value=str(dados_iniciais.get("lombada_capa") or ""))
            paginas = st.text_input("Páginas", value=str(dados_iniciais.get("paginas") or ""))
            classificacao_indicativa = st.text_input(
                "Classificação indicativa",
                value=str(dados_iniciais.get("classificacao_indicativa") or ""),
            )
            isbn = st.text_input("ISBN", value=str(dados_iniciais.get("isbn") or ""))
            preco_capa = st.text_input("Preço de capa", value=str(dados_iniciais.get("preco_capa") or ""))

        disponibilidade = st.text_input("Disponibilidade", value=str(dados_iniciais.get("disponibilidade") or ""))
        fonte_url = st.text_input("URL de referência", value=str(dados_iniciais.get("fonte_url") or ""))

        introducao_editorial = st.text_area(
            "Introdução editorial",
            value=str(dados_iniciais.get("introducao_editorial") or ""),
            height=95,
        )
        sinopse = st.text_area(
            "Sinopse",
            value=str(dados_iniciais.get("sinopse") or ""),
            height=130,
        )
        notas_pessoais = st.text_area(
            "Notas pessoais",
            value=str(dados_iniciais.get("notas_pessoais") or ""),
            height=75,
        )

        enviado = st.form_submit_button(texto_submit, type="primary", use_container_width=True)
        if enviado:
            if not titulo_oficial.strip():
                st.warning("Informe o título oficial da edição.")
                return None
            return {
                "hq_id": dados_iniciais.get("hq_id"),
                "titulo_hq": dados_iniciais.get("titulo_hq") or titulo_oficial.strip(),
                "edicao_hq": dados_iniciais.get("edicao_hq") or "",
                "titulo_oficial": titulo_oficial.strip(),
                "editora": editora.strip(),
                "data_publicacao": data_publicacao.strip(),
                "roteiro": roteiro.strip(),
                "arte": arte.strip(),
                "publicacao_original": publicacao_original.strip(),
                "introducao_editorial": introducao_editorial.strip(),
                "sinopse": sinopse.strip(),
                "formato": formato.strip(),
                "lombada_capa": lombada_capa.strip(),
                "paginas": paginas.strip(),
                "classificacao_indicativa": classificacao_indicativa.strip(),
                "isbn": isbn.strip(),
                "preco_capa": preco_capa.strip(),
                "disponibilidade": disponibilidade.strip(),
                "ficha_completa_json": dados_iniciais.get("ficha_completa_json", "{}"),
                "fonte_dados": dados_iniciais.get("fonte_dados") or "Manual",
                "fonte_url": fonte_url.strip(),
                "notas_pessoais": notas_pessoais.strip(),
            }
    return None


def renderizar_pagina_sinopses(
    voltar_callback: Callable[[], None],
    resolver_modelo_callback: Optional[Callable[[str], str]] = None,
) -> None:
    """Renderiza a página completa da sessão 'Sinopse'."""
    col_tit, col_voltar = st.columns([4.5, 1], vertical_alignment="center")
    with col_tit:
        st.title("Sinopse")
        st.caption(
            "Identifique sinopses, fichas técnicas, especificações, preço de capa e disponibilidade "
            "das HQs do seu acervo via Google/IA."
        )
    with col_voltar:
        if st.button("Voltar ao catálogo", key="sin_btn_voltar", use_container_width=True):
            voltar_callback()

    modelo_ativo = resolver_modelo_callback("texto") if resolver_modelo_callback else None

    if "sin_ficha_ativa" not in st.session_state:
        st.session_state["sin_ficha_ativa"] = None

    tab_identificar, tab_crud = st.tabs(
        ["Identificar Sinopse", "Sinopses cadastradas (CRUD)"]
    )

    # =================================================================
    # ABA 1: IDENTIFICAR SINOPSE POR HQ
    # =================================================================
    with tab_identificar:
        opcoes_hq = _carregar_hqs_para_combo(excluir_ja_cadastradas=True)

        ids_com_sinopse = set()
        try:
            for s in database.listar_sinopses_hqs() or []:
                if s.get("hq_id") is not None:
                    ids_com_sinopse.add(int(s["hq_id"]))
        except Exception:
            ids_com_sinopse = set()

        hq_carrossel = edicao_dia_carousel.renderizar_carrossel_edicao_dia(
            key_prefix="sinopse",
            label_acao="📝 Sinopse",
            subtitulo="Clique em uma das 5 edições para identificar automaticamente sua sinopse e ficha técnica.",
            excluir_ids=ids_com_sinopse,
        )
        if hq_carrossel is not None:
            cid = int(hq_carrossel["id"])
            ctit = str(hq_carrossel.get("titulo") or "")
            ced = str(hq_carrossel.get("edicao") or "")
            for lbl_k, obj_v in opcoes_hq.items():
                if int(obj_v["id"]) == cid:
                    st.session_state["sin_hq_picker"] = lbl_k
                    break
            st.session_state["sin_ultimo_hq_id"] = cid
            ja_c = database.buscar_sinopse_por_hq_id(cid)
            if ja_c:
                st.session_state["sin_ficha_ativa"] = dict(ja_c)
                st.toast(f"Sinopse de '{ctit}' carregada do banco (0 tokens gastos).")
            else:
                rotulo_c = f"{ctit} — {ced}" if ced else ctit
                with st.spinner(f"Buscando sinopse e ficha técnica de '{rotulo_c}' (Google/IA)..."):
                    ficha_c = sinopses_service.buscar_sinopse_hq_online(
                        hq_carrossel,
                        modelo=modelo_ativo,
                    )
                st.session_state["sin_ficha_ativa"] = ficha_c
            st.rerun()

        if not opcoes_hq:
            df_total = database.listar_todas_hqs()
            if df_total is not None and not getattr(df_total, "empty", True):
                st.success(
                    "✅ Todas as HQs do seu acervo já possuem sinopse cadastrada! "
                    "Consulte ou edite na aba **Sinopses cadastradas (CRUD)**."
                )
            else:
                st.info("Seu catálogo de HQs está vazio. Cadastre uma HQ primeiro ou use a aba de CRUD para cadastro manual.")
        else:
            col_sel, col_btn_id = st.columns([3.2, 1.4], vertical_alignment="bottom")
            with col_sel:
                hq_lbl = st.selectbox(
                    "HQ do Acervo:",
                    options=list(opcoes_hq.keys()),
                    key="sin_hq_picker",
                )
            hq_obj = opcoes_hq[hq_lbl]
            hq_id = int(hq_obj["id"])
            hq_titulo = str(hq_obj.get("titulo") or "")
            hq_edicao = str(hq_obj.get("edicao") or "")
            hq_editora = str(hq_obj.get("editora") or "")
            hq_escritor = str(hq_obj.get("escritor") or "")

            # Limpa ficha aberta ao trocar de HQ no combobox
            if st.session_state.get("sin_ultimo_hq_id") != hq_id:
                st.session_state["sin_ultimo_hq_id"] = hq_id
                st.session_state["sin_ficha_ativa"] = None

            ja_salva = database.buscar_sinopse_por_hq_id(hq_id)

            with col_btn_id:
                if st.button(
                    "Identificar Sinopse",
                    key="sin_btn_identificar",
                    type="primary",
                    use_container_width=True,
                    help="Carrega a sinopse salva no banco (0 tokens) ou pesquisa online via Google/IA.",
                ):
                    if ja_salva:
                        st.session_state["sin_ficha_ativa"] = dict(ja_salva)
                        st.toast(f"Sinopse de '{hq_titulo}' carregada do banco (0 tokens gastos).")
                        st.rerun()
                    else:
                        rotulo_sp = f"{hq_titulo} — {hq_edicao}" if hq_edicao else hq_titulo
                        with st.spinner(f"Buscando sinopse e ficha técnica de '{rotulo_sp}' (Google/IA)..."):
                            ficha = sinopses_service.buscar_sinopse_hq_online(
                                hq_obj,
                                modelo=modelo_ativo,
                            )
                        st.session_state["sin_ficha_ativa"] = ficha
                        st.rerun()

            status_salva = f" · Sinopse salva (#{ja_salva['id']})" if ja_salva else ""
            st.caption(
                f"Editora: `{hq_editora or 'Não informada'}` · "
                f"Roteiro: `{hq_escritor or 'Não informado'}` · "
                f"Gênero: `{hq_obj.get('genero') or 'Outro'}`{status_salva}"
            )

            ficha_ativa = st.session_state.get("sin_ficha_ativa")
            if isinstance(ficha_ativa, dict) and (
                ficha_ativa.get("titulo_oficial") or ficha_ativa.get("sinopse")
            ):
                st.markdown("---")
                with st.container(border=True):
                    capa_img = _obter_capa_hq(ficha_ativa.get("hq_id") or hq_id)
                    _renderizar_ficha_sinopse(ficha_ativa, capa_img=capa_img)

                    st.markdown("---")
                    copiar_para_hq = st.checkbox(
                        "Também copiar a sinopse para o campo Resumo da HQ no catálogo principal",
                        value=False,
                        key=f"sin_chk_sync_hq_{hq_id}",
                    )

                    c_sav, c_reb, c_limp = st.columns([1.6, 1.4, 1.0])
                    with c_sav:
                        eh_existente = bool(ficha_ativa.get("id"))
                        lbl_salvar = "Atualizar Sinopse no Banco" if eh_existente else "Salvar Sinopse no Banco"
                        if st.button(lbl_salvar, key="sin_btn_salvar_ativa", type="primary", use_container_width=True):
                            tit_salvo = ficha_ativa.get("titulo_oficial") or hq_titulo
                            if eh_existente:
                                database.atualizar_sinopse_hq(int(ficha_ativa["id"]), ficha_ativa)
                                msg_ok = f"Sinopse de '{tit_salvo}' atualizada!"
                            else:
                                novo_id = database.salvar_sinopse_hq(ficha_ativa)
                                msg_ok = f"Sinopse de '{tit_salvo}' salva (#{novo_id})!"

                            if copiar_para_hq and (ficha_ativa.get("hq_id") or hq_id):
                                if database.aplicar_sinopse_na_hq(int(ficha_ativa.get("hq_id") or hq_id), ficha_ativa):
                                    msg_ok += " Campo Resumo da HQ atualizado."

                            st.toast(msg_ok)
                            st.session_state["sin_ficha_ativa"] = None
                            st.rerun()
                    with c_reb:
                        if st.button(
                            "Rebuscar na internet",
                            key="sin_btn_rebuscar",
                            use_container_width=True,
                            help="Faz nova busca no Google/IA para atualizar sinopse, especificações e preço.",
                        ):
                            rotulo_sp = f"{hq_titulo} — {hq_edicao}" if hq_edicao else hq_titulo
                            with st.spinner(f"Rebuscando '{rotulo_sp}'..."):
                                nova_ficha = sinopses_service.buscar_sinopse_hq_online(
                                    hq_obj,
                                    modelo=modelo_ativo,
                                )
                                if ficha_ativa.get("id"):
                                    nova_ficha["id"] = ficha_ativa["id"]
                            st.session_state["sin_ficha_ativa"] = nova_ficha
                            st.rerun()
                    with c_limp:
                        if st.button("Fechar ficha", key="sin_btn_fechar_ficha", use_container_width=True):
                            st.session_state["sin_ficha_ativa"] = None
                            st.rerun()

    # =================================================================
    # ABA 2: SINOPSES CADASTRADAS (CRUD COMPLETO)
    # =================================================================
    with tab_crud:
        c_f1, c_f2 = st.columns([3.0, 1.4], vertical_alignment="bottom")
        with c_f1:
            filtro_txt = st.text_input(
                "Buscar sinopse cadastrada",
                placeholder="Título, editora, roteiro, ISBN, publicação original ou trecho da sinopse...",
                key="sin_crud_filtro",
            )
        with c_f2:
            mostrar_novo = st.toggle("Nova sinopse manual", key="sin_toggle_novo_manual")

        if mostrar_novo:
            with st.container(border=True):
                st.markdown("#### Cadastrar sinopse manualmente")
                dados_novo = _renderizar_formulario_sinopse(
                    {"fonte_dados": "Manual"},
                    key_prefix="sin_novo_manual",
                    texto_submit="Cadastrar sinopse",
                )
                if dados_novo:
                    nid = database.salvar_sinopse_hq(dados_novo)
                    st.success(f"Sinopse '{dados_novo['titulo_oficial']}' cadastrada (#{nid}).")
                    st.rerun()

        sinopses_lista = database.listar_sinopses_hqs(filtro_texto=filtro_txt)
        st.caption(f"{len(sinopses_lista)} sinopse(s) encontrada(s).")

        if not sinopses_lista:
            st.info("Nenhuma sinopse cadastrada ainda. Use a aba **Identificar Sinopse** ou ative **Nova sinopse manual**.")
        else:
            for s_row in sinopses_lista:
                sid = int(s_row["id"])
                with st.container(border=True):
                    c_res, c_btns = st.columns([3.5, 1.35], vertical_alignment="center")
                    with c_res:
                        st.markdown(f"**#{sid} · {s_row['titulo_oficial']}**")
                        meta_curta = [
                            m for m in [
                                s_row.get("editora"),
                                s_row.get("data_publicacao"),
                                s_row.get("preco_capa"),
                                s_row.get("fonte_dados"),
                            ]
                            if str(m or "").strip()
                        ]
                        if meta_curta:
                            st.caption(" · ".join(meta_curta))
                        sin_curta = str(s_row.get("sinopse") or s_row.get("introducao_editorial") or "").strip()
                        if sin_curta:
                            st.caption(sin_curta[:180] + ("..." if len(sin_curta) > 180 else ""))
                    with c_btns:
                        if st.button("Ver / Editar", key=f"sin_crud_open_{sid}", use_container_width=True):
                            if st.session_state.get("sin_crud_ativo_id") == sid:
                                st.session_state["sin_crud_ativo_id"] = None
                            else:
                                st.session_state["sin_crud_ativo_id"] = sid
                            st.rerun()
                        with st.popover("Excluir", use_container_width=True):
                            st.caption(f"Confirmar exclusão da sinopse de **{s_row['titulo_oficial']}**?")
                            if st.button("Confirmar exclusão", key=f"sin_crud_del_ok_{sid}", type="primary", use_container_width=True):
                                database.deletar_sinopse_hq(sid)
                                if st.session_state.get("sin_crud_ativo_id") == sid:
                                    st.session_state["sin_crud_ativo_id"] = None
                                st.toast(f"Sinopse '{s_row['titulo_oficial']}' excluída.")
                                st.rerun()

                    if st.session_state.get("sin_crud_ativo_id") == sid:
                        st.markdown("---")
                        sub_ver, sub_edit = st.tabs(["Ficha completa", "Editar dados"])
                        with sub_ver:
                            capa_crud = _obter_capa_hq(s_row.get("hq_id"))
                            _renderizar_ficha_sinopse(s_row, capa_img=capa_crud)
                            if s_row.get("hq_id"):
                                if st.button(
                                    "Copiar sinopse para o Resumo da HQ no catálogo",
                                    key=f"sin_crud_sync_{sid}",
                                ):
                                    if database.aplicar_sinopse_na_hq(int(s_row["hq_id"]), s_row):
                                        st.toast("Campo Resumo da HQ atualizado com sucesso!")
                                    else:
                                        st.warning("Não foi possível atualizar o Resumo da HQ.")
                        with sub_edit:
                            dados_edit = _renderizar_formulario_sinopse(
                                s_row,
                                key_prefix=f"sin_edit_{sid}",
                                texto_submit="Salvar alterações",
                            )
                            if dados_edit:
                                database.atualizar_sinopse_hq(sid, dados_edit)
                                st.toast(f"Sinopse '{dados_edit['titulo_oficial']}' atualizada!")
                                st.rerun()
