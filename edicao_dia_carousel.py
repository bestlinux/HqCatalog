"""
Componente reutilizável de painel "Edição do Dia" em formato de carrossel de 5 HQs.
Usado nas sessões Sinopse, Personagens e Curador Narrativo (Aba 'Gerar Guia Comentado').
"""

from __future__ import annotations

import base64
import os
import random
from datetime import date
from typing import Any, Dict, List, Optional, Set

import streamlit as st

import database

DEFAULT_NO_COVER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "No_Image_Available.jpg")


def _resolver_capa_para_st_image(capa_raw: Any) -> Any:
    s = str(capa_raw or "").strip()
    if not s:
        return DEFAULT_NO_COVER_PATH if os.path.isfile(DEFAULT_NO_COVER_PATH) else None
    if s.startswith("http://") or s.startswith("https://") or s.startswith("data:image/"):
        return s
    if os.path.isfile(s):
        return s
    try:
        return base64.b64decode(s)
    except Exception:
        return DEFAULT_NO_COVER_PATH if os.path.isfile(DEFAULT_NO_COVER_PATH) else None


def _carregar_pool_ordenado(
    key_prefix: str,
    excluir_ids: Optional[Set[int]] = None,
    priorizar_sem_capa: bool = False,
) -> List[Dict[str, Any]]:
    """
    Carrega e embaralha deterministicamente pelo dia (+ offset de sorteio) as HQs do acervo.
    Por padrão prioriza HQs com capa; quando priorizar_sem_capa=True, exibe primeiro as sem capa.
    """
    df_hqs = database.listar_todas_hqs()
    if df_hqs is None or getattr(df_hqs, "empty", True):
        return []

    registros = df_hqs.to_dict(orient="records")
    if excluir_ids:
        registros = [r for r in registros if int(r["id"]) not in excluir_ids]
    if not registros:
        return []

    seed_offset = int(st.session_state.get(f"{key_prefix}_carousel_seed_offset", 0))
    rng = random.Random(f"{date.today().isoformat()}::{key_prefix}::{seed_offset}")

    com_capa = [r for r in registros if str(r.get("capa") or "").strip()]
    sem_capa = [r for r in registros if not str(r.get("capa") or "").strip()]
    rng.shuffle(com_capa)
    rng.shuffle(sem_capa)
    return (sem_capa + com_capa) if priorizar_sem_capa else (com_capa + sem_capa)


def renderizar_carrossel_edicao_dia(
    key_prefix: str,
    label_acao: str,
    subtitulo: str = "Clique em uma das 5 edições sugeridas para executar a ação imediatamente.",
    excluir_ids: Optional[Set[int]] = None,
    qtd: int = 5,
    priorizar_sem_capa: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Renderiza o painel 'Edição do Dia' em formato de carrossel de 5 HQs com navegação
    ◀ / ▶ e botão de novo sorteio. Retorna o dict da HQ clicada, ou None.
    """
    pool = _carregar_pool_ordenado(
        key_prefix=key_prefix,
        excluir_ids=excluir_ids,
        priorizar_sem_capa=priorizar_sem_capa,
    )
    if not pool:
        return None

    page_key = f"{key_prefix}_carousel_page"
    seed_key = f"{key_prefix}_carousel_seed_offset"
    total_paginas = max(1, (len(pool) + qtd - 1) // qtd)
    pag_atual = int(st.session_state.get(page_key, 0)) % total_paginas

    with st.container(border=True):
        col_head, col_nav = st.columns([3.2, 1.8], vertical_alignment="center")
        with col_head:
            st.markdown("#### ✨ Edição do Dia")
            if subtitulo:
                st.caption(subtitulo)
        with col_nav:
            c_prev, c_info, c_next, c_shuf = st.columns([0.8, 1.3, 0.8, 1.1], vertical_alignment="center")
            with c_prev:
                if st.button("◀", key=f"{key_prefix}_car_prev", use_container_width=True, disabled=(total_paginas <= 1), help="5 anteriores"):
                    st.session_state[page_key] = (pag_atual - 1) % total_paginas
                    st.rerun()
            with c_info:
                st.markdown(
                    f"<div style='text-align:center;font-size:0.82rem;opacity:0.8;'>{pag_atual + 1} / {total_paginas}</div>",
                    unsafe_allow_html=True,
                )
            with c_next:
                if st.button("▶", key=f"{key_prefix}_car_next", use_container_width=True, disabled=(total_paginas <= 1), help="Próximas 5"):
                    st.session_state[page_key] = (pag_atual + 1) % total_paginas
                    st.rerun()
            with c_shuf:
                if st.button("🔄", key=f"{key_prefix}_car_shuf", use_container_width=True, help="Sortear outras 5 edições"):
                    st.session_state[seed_key] = int(st.session_state.get(seed_key, 0)) + 1
                    st.session_state[page_key] = 0
                    st.rerun()

        inicio = pag_atual * qtd
        visiveis = pool[inicio : inicio + qtd]

        hq_selecionada: Optional[Dict[str, Any]] = None
        cols = st.columns(qtd, gap="small")
        for idx, col in enumerate(cols):
            if idx >= len(visiveis):
                continue
            hq = visiveis[idx]
            hq_id = int(hq["id"])
            titulo = str(hq.get("titulo") or "Sem título").strip()
            edicao = str(hq.get("edicao") or "").strip()
            editora = str(hq.get("editora") or "").strip()
            titulo_curto = titulo if len(titulo) <= 28 else titulo[:25].rstrip() + "..."
            sub_meta = " · ".join(p for p in [edicao, editora] if p)
            if len(sub_meta) > 30:
                sub_meta = sub_meta[:27].rstrip() + "..."

            with col:
                with st.container(border=True):
                    tem_capa_card = bool(str(hq.get("capa") or "").strip())
                    capa_img = _resolver_capa_para_st_image(hq.get("capa"))
                    if capa_img is not None:
                        st.image(capa_img, use_container_width=True)
                    st.markdown(f"**#{hq_id} {titulo_curto}**")
                    if not tem_capa_card:
                        st.caption(f"📷 Sem capa · {sub_meta}" if sub_meta else "📷 Sem capa")
                    else:
                        st.caption(sub_meta or "Edição do acervo")
                    if st.button(
                        label_acao,
                        key=f"{key_prefix}_car_pick_{hq_id}_{pag_atual}",
                        type="primary",
                        use_container_width=True,
                        help=f"Selecionar '{titulo}'",
                    ):
                        hq_selecionada = hq

    return hq_selecionada
