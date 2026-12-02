"""
Interface Streamlit da sessão "Animar Capa" (tema Escuro Editorial).

Fluxo principal:
- Aba 1 ("HQs para Animar"): combobox "HQ do Acervo:" (priorizando Em Leitura e
  ocultando HQs já animadas por padrão) + fluxo híbrido completo (Gemini cria o
  prompt cinematográfico pela capa + sinopse + resenha; ComfyUI gera o vídeo MP4
  localmente sem gastar tokens de vídeo; salvamento no Firebase Storage + banco).
- Aba 2 ("Animações Cadastradas"): galeria filtrável de todas as HQs com vídeo
  salvo (funciona inclusive no Streamlit Cloud via URLs do Firebase Storage),
  com player integrado e remoção do vídeo.
"""

from __future__ import annotations

import importlib
import os
import re
from typing import Any, Callable, Dict, List, Optional

import streamlit as st

import comfyui_service
import database
if not hasattr(database, "listar_hqs_com_video"):
    importlib.reload(database)
import edicao_dia_carousel
import gemini_service
import storage_service


def _carregar_hqs_para_animar(excluir_ja_animadas: bool = True) -> Dict[str, Dict[str, Any]]:
    """Monta o combobox de HQs do acervo, priorizando 'Em Leitura'."""
    df_hqs = database.listar_todas_hqs()
    if df_hqs is None or getattr(df_hqs, "empty", True):
        return {}

    ids_com_video = set()
    if excluir_ja_animadas:
        try:
            for item in database.listar_hqs_com_video() or []:
                if item.get("id") is not None:
                    ids_com_video.add(int(item["id"]))
        except Exception:
            ids_com_video = set()

    registros = df_hqs.to_dict(orient="records")
    if ids_com_video:
        registros = [r for r in registros if int(r["id"]) not in ids_com_video]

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


def _obter_sinopse_completa(hq: Dict[str, Any]) -> str:
    """Usa o resumo da HQ ou, se vazio, consulta a sinopse cadastrada na tabela sinopses_hqs."""
    resumo = str(hq.get("resumo") or "").strip()
    if resumo:
        return resumo
    try:
        sin = database.buscar_sinopse_por_hq_id(int(hq["id"]))
        if sin:
            return str(sin.get("sinopse") or sin.get("introducao_editorial") or "").strip()
    except Exception:
        pass
    return ""


def renderizar_pagina_animar_capa(
    voltar_callback: Callable[[], None],
    resolver_modelo_callback: Optional[Callable[[str], str]] = None,
) -> None:
    """Renderiza a página dedicada 'Animar Capa'."""
    col_tit, col_voltar = st.columns([4.5, 1], vertical_alignment="center")
    with col_tit:
        st.title("Animar Capa")
        st.caption(
            "Crie animações a partir das capas das suas HQs em modo híbrido: "
            "Gemini redige o prompt visual pela capa + sinopse + resenha e o ComfyUI local renderiza o vídeo com 0 tokens."
        )
    with col_voltar:
        if st.button("Voltar ao catálogo", key="anim_btn_voltar", use_container_width=True):
            voltar_callback()

    tab_animar, tab_cadastradas = st.tabs(["HQs para Animar", "Animações Cadastradas"])

    # =========================================================================
    # ABA 1: HQS PARA ANIMAR
    # =========================================================================
    with tab_animar:
        online, info_comfy = comfyui_service.comfyui_online(timeout=1.5)
        if online:
            gpu_curta = str(info_comfy.get("gpu", "GPU"))
            if "NVIDIA" in gpu_curta:
                gpu_curta = gpu_curta.split("cuda:0 ")[-1].split(" :")[0]
            st.success(
                f"🟢 **ComfyUI Local Online** (`{info_comfy.get('url')}`) · "
                f"{gpu_curta} · VRAM livre: `{info_comfy.get('vram_free_gb')} GB`"
            )
        else:
            st.warning(
                f"🔴 **ComfyUI Local Offline** (`{info_comfy.get('url')}`). "
                "A geração de novos vídeos requer o ComfyUI Desktop rodando localmente no seu PC "
                "(não funciona diretamente no Streamlit Cloud). Os vídeos já salvos continuam disponíveis na aba **Animações Cadastradas**."
            )

        col_filtro_chk, _ = st.columns([2, 3])
        with col_filtro_chk:
            mostrar_ja_animadas = st.checkbox(
                "Incluir HQs que já possuem animação cadastrada",
                value=False,
                key="anim_chk_incluir_animadas",
            )

        opcoes_hq = _carregar_hqs_para_animar(excluir_ja_animadas=not mostrar_ja_animadas)

        ids_com_video = set()
        if not mostrar_ja_animadas:
            try:
                for it_v in database.listar_hqs_com_video() or []:
                    if it_v.get("id") is not None:
                        ids_com_video.add(int(it_v["id"]))
            except Exception:
                ids_com_video = set()

        hq_carrossel_anim = edicao_dia_carousel.renderizar_carrossel_edicao_dia(
            key_prefix="animar_capa",
            label_acao="🎬 Animar",
            subtitulo="Clique em uma das 5 edições para abrir o painel de animação com a capa, sinopse e resenha.",
            excluir_ids=ids_com_video if ids_com_video else None,
        )
        if hq_carrossel_anim is not None:
            cid_a = int(hq_carrossel_anim["id"])
            for lbl_k, obj_v in opcoes_hq.items():
                if int(obj_v["id"]) == cid_a:
                    st.session_state["anim_hq_picker"] = lbl_k
                    break
            st.rerun()

        hq_sel = None
        if not opcoes_hq:
            df_total = database.listar_todas_hqs()
            if df_total is not None and not getattr(df_total, "empty", True):
                st.success(
                    "✅ Todas as HQs do seu acervo já possuem animação cadastrada! "
                    "Confira na aba **Animações Cadastradas** ou marque a opção acima para gerar uma nova versão."
                )
            else:
                st.info("Seu catálogo de HQs está vazio. Cadastre uma HQ primeiro.")
        else:
            hq_lbl = st.selectbox(
                "HQ do Acervo:",
                options=list(opcoes_hq.keys()),
                index=None,
                placeholder="Selecione uma HQ do acervo para animar...",
                key="anim_hq_picker",
            )
            if not hq_lbl:
                hq_sel = None
            else:
                hq_sel = opcoes_hq[hq_lbl]

        if opcoes_hq and hq_sel is not None:
            id_alvo = int(hq_sel["id"])
            hq = database.obter_hq_por_id(id_alvo) or hq_sel

            tit_hq = hq.get("titulo") or "Sem título"
            ed_hq = hq.get("edicao") or ""
            ed_str = f" ({ed_hq})" if ed_hq else ""
            edit_hq = hq.get("editora") or ""
            edit_str = f" | {edit_hq}" if edit_hq else ""
            st.caption(
                f"📖 **{tit_hq}**{ed_str}{edit_str} · "
                f"Roteiro: `{hq.get('escritor') or 'Não informado'}` · "
                f"Arte: `{hq.get('ilustrador') or 'Não informado'}`"
            )

            capa_val = str(hq.get("capa") or "").strip()
            sinopse_txt = _obter_sinopse_completa(hq)
            resenha_txt = str(hq.get("resenha") or "").strip()
            video_salvo_url = str(hq.get("video_url") or "").strip()

            if video_salvo_url:
                with st.expander("🎞️ Animação atual salva nesta HQ", expanded=False):
                    if video_salvo_url.startswith("http") or os.path.isfile(video_salvo_url):
                        st.video(video_salvo_url)
                    else:
                        st.caption(f"Referência salva: `{video_salvo_url}`")

            col_capa, col_ctx = st.columns([1, 2], gap="large")
            capa_bytes = comfyui_service.carregar_imagem_capa_bytes(capa_val) if capa_val else None

            with col_capa:
                if capa_bytes:
                    st.image(capa_bytes, caption="Capa (First Frame)", use_container_width=True)
                else:
                    st.warning("Esta HQ ainda não possui capa cadastrada. Cadastre uma capa no catálogo primeiro.")

            with col_ctx:
                st.markdown("##### 📝 Contexto para a animação")
                usar_sinopse = st.checkbox(
                    f"Usar Sinopse / Resumo ({len(sinopse_txt)} caracteres)" if sinopse_txt else "Sinopse / Resumo (vazio)",
                    value=bool(sinopse_txt),
                    disabled=not bool(sinopse_txt),
                    key=f"pag_anim_chk_sin_{id_alvo}",
                )
                usar_resenha = st.checkbox(
                    f"Usar sua Resenha ({len(resenha_txt)} caracteres)" if resenha_txt else "Sua Resenha (vazia)",
                    value=bool(resenha_txt),
                    disabled=not bool(resenha_txt),
                    key=f"pag_anim_chk_res_{id_alvo}",
                )

                col_dur, col_mod, col_seed = st.columns(3)
                with col_dur:
                    duracao_s = st.selectbox(
                        "Duração:",
                        options=[4, 6, 10],
                        index=0,
                        format_func=lambda s: f"{s}s (~{'15–34s' if s == 4 else '25–35s' if s == 6 else '43s'})",
                        key=f"pag_anim_dur_{id_alvo}",
                    )
                with col_mod:
                    wfs = comfyui_service.workflows_disponiveis()
                    opcoes_modo = ["rapido"] + (["alta_qualidade"] if wfs.get("alta_qualidade") else [])
                    modo_motor = st.selectbox(
                        "Motor Local:",
                        options=opcoes_modo,
                        format_func=lambda m: "⚡ Rápido (LTX 2B)" if m == "rapido" else "🎞️ Alta Qualidade (LTX 2.5)",
                        key=f"pag_anim_modo_{id_alvo}",
                    )
                with col_seed:
                    seed_val = st.number_input(
                        "Seed (0 = aleatória):",
                        min_value=0,
                        step=1,
                        value=0,
                        key=f"pag_anim_seed_{id_alvo}",
                        help="Deixe 0 para sortear um movimento novo a cada geração, ou informe um número fixo para reproduzir uma animação.",
                    )

                prompt_key = f"pag_anim_prompt_txt_{id_alvo}"
                if prompt_key not in st.session_state:
                    st.session_state[prompt_key] = ""

                if st.button(
                    "✨ Gerar Prompt pela Capa + Resumo/Resenha (Gemini)",
                    use_container_width=True,
                    disabled=not bool(capa_bytes),
                    key=f"pag_anim_btn_prompt_{id_alvo}",
                    help="Usa o Gemini apenas para redigir o prompt visual em inglês; o vídeo roda 100% local no ComfyUI.",
                ):
                    with st.spinner("Analisando capa, sinopse e resenha com o Gemini..."):
                        try:
                            modelo_texto = resolver_modelo_callback("texto") if resolver_modelo_callback else None
                            prompt_gerado = gemini_service.gerar_prompt_animacao_capa(
                                imagem_bytes=capa_bytes,
                                titulo=tit_hq,
                                sinopse=sinopse_txt if usar_sinopse else "",
                                resenha=resenha_txt if usar_resenha else "",
                                escritor=hq.get("escritor") or "",
                                ilustrador=hq.get("ilustrador") or "",
                                genero=hq.get("genero") or "",
                                duracao_s=int(duracao_s),
                                api_key=st.session_state.get("gemini_api_key") or os.getenv("GEMINI_API_KEY"),
                                modelo=modelo_texto,
                            )
                            if prompt_gerado:
                                st.session_state[prompt_key] = prompt_gerado
                                st.toast("Prompt cinematográfico gerado! Você pode editá-lo antes de animar.", icon="✨")
                            else:
                                st.warning("O Gemini retornou um prompt vazio. Tente novamente.")
                        except Exception as exc:
                            st.error(f"Erro ao gerar prompt com Gemini: {exc}")

            prompt_final = st.text_area(
                "Prompt visual para animação (em inglês — editável):",
                height=130,
                key=prompt_key,
                placeholder="Clique em '✨ Gerar Prompt pela Capa + Resumo/Resenha' acima ou escreva/cole seu prompt visual em inglês...",
            )

            vid_bytes_key = f"pag_anim_mp4_bytes_{id_alvo}"
            vid_meta_key = f"pag_anim_mp4_meta_{id_alvo}"

            if st.button(
                "🎬 Gerar Animação Local (0 tokens de vídeo)",
                type="primary",
                use_container_width=True,
                disabled=not (online and bool(capa_bytes) and bool((prompt_final or "").strip())),
                key=f"pag_anim_btn_run_{id_alvo}",
            ):
                prog = st.progress(0.0, text="Iniciando ComfyUI local...")
                status_box = st.empty()

                def _on_progress(pct: float, msg: str):
                    prog.progress(min(max(float(pct), 0.0), 1.0), text=msg)
                    status_box.caption(msg)

                try:
                    mp4_bytes, meta = comfyui_service.gerar_video_capa(
                        imagem_bytes=capa_bytes,
                        prompt=prompt_final,
                        duracao_s=int(duracao_s),
                        seed=int(seed_val) if int(seed_val) > 0 else None,
                        modo=modo_motor,
                        progress_callback=_on_progress,
                    )
                    st.session_state[vid_bytes_key] = mp4_bytes
                    st.session_state[vid_meta_key] = meta
                    status_box.success(
                        f"✅ Animação concluída em **{meta['tempo_geracao_s']:.1f}s** "
                        f"({meta['tamanho_mb']} MB · Seed `{meta['seed']}`)"
                    )
                except Exception as exc:
                    prog.empty()
                    st.error(f"Falha ao gerar vídeo no ComfyUI: {exc}")

            if st.session_state.get(vid_bytes_key):
                mp4_atual = st.session_state[vid_bytes_key]
                meta_atual = st.session_state.get(vid_meta_key) or {}
                st.markdown("---")
                st.markdown("#### ▶️ Prévia da Animação Gerada")

                col_prev_vid, col_prev_act = st.columns([1.2, 1], gap="large")
                with col_prev_vid:
                    st.video(mp4_atual)
                with col_prev_act:
                    if meta_atual:
                        st.markdown(
                            f"- ⏱️ **Tempo:** `{meta_atual.get('tempo_geracao_s', '?')}s`\n"
                            f"- 📦 **Tamanho:** `{meta_atual.get('tamanho_mb', '?')} MB`\n"
                            f"- 🎲 **Seed:** `{meta_atual.get('seed', '?')}`"
                        )
                    st.markdown("")
                    if st.button(
                        "💾 Salvar Vídeo na HQ",
                        type="primary",
                        use_container_width=True,
                        key=f"pag_anim_btn_save_{id_alvo}",
                    ):
                        with st.spinner("Salvando animação na HQ..."):
                            url_salva = None
                            if storage_service.storage_habilitado():
                                url_salva = storage_service.upload_video(
                                    mp4_atual,
                                    pasta="videos",
                                    nome_arquivo=f"hq_{id_alvo}",
                                )
                            if not url_salva:
                                pasta_local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "videos_locais")
                                os.makedirs(pasta_local, exist_ok=True)
                                caminho_local = os.path.join(pasta_local, f"hq_{id_alvo}.mp4")
                                with open(caminho_local, "wb") as fv:
                                    fv.write(mp4_atual)
                                url_salva = caminho_local

                            if database.atualizar_video_hq(id_alvo, url_salva):
                                st.success("🎉 Vídeo salvo e vinculado à HQ! Disponível na aba **Animações Cadastradas**.")
                                st.session_state.pop(vid_bytes_key, None)
                                st.session_state.pop(vid_meta_key, None)
                                st.rerun()
                            else:
                                st.error("Não foi possível atualizar a URL do vídeo no banco de dados.")

                    nome_dl = re.sub(r"[^a-zA-Z0-9_-]+", "_", tit_hq).strip("_") or f"hq_{id_alvo}"
                    st.download_button(
                        "⬇️ Baixar MP4",
                        data=mp4_atual,
                        file_name=f"{nome_dl}_{duracao_s}s.mp4",
                        mime="video/mp4",
                        use_container_width=True,
                        key=f"pag_anim_btn_dl_{id_alvo}",
                    )

    # =========================================================================
    # ABA 2: ANIMAÇÕES CADASTRADAS
    # =========================================================================
    with tab_cadastradas:
        filtro_txt = st.text_input(
            "Filtrar animações por título, edição ou editora:",
            placeholder="Ex.: Pele de Homem, Batman, Pipoca & Nanquim...",
            key="anim_cad_filtro",
        )
        animadas: List[Dict[str, Any]] = database.listar_hqs_com_video(filtro_texto=filtro_txt)

        st.caption(f"🎞️ **{len(animadas)}** animação(ões) cadastrada(s)")

        if not animadas:
            st.info(
                "Nenhuma animação cadastrada encontrada. "
                "Use a aba **HQs para Animar** para gerar e salvar sua primeira animação!"
            )
        else:
            for item in animadas:
                hq_id = int(item["id"])
                titulo = str(item.get("titulo") or "Sem título")
                edicao = str(item.get("edicao") or "").strip()
                editora = str(item.get("editora") or "").strip()
                video_url = str(item.get("video_url") or "").strip()
                ed_fmt = f" — {edicao}" if edicao else ""

                with st.container(border=True):
                    col_v, col_info = st.columns([1.1, 1.9], gap="large")
                    with col_v:
                        if video_url.startswith("http") or os.path.isfile(video_url):
                            st.video(video_url)
                        else:
                            st.warning(f"Arquivo de vídeo não encontrado localmente: `{video_url}`")

                    with col_info:
                        st.subheader(f"#{hq_id} {titulo}{ed_fmt}")
                        meta_parts = []
                        if editora:
                            meta_parts.append(f"Editora: **{editora}**")
                        if item.get("ilustrador") and item.get("ilustrador") != "Não informado":
                            meta_parts.append(f"Arte: **{item['ilustrador']}**")
                        if item.get("lido"):
                            meta_parts.append(f"Status: **{item['lido']}**")
                        origem = "☁️ Firebase Storage (nuvem)" if video_url.startswith("http") else "💻 Arquivo local"
                        meta_parts.append(origem)
                        st.caption(" · ".join(meta_parts))

                        resumo_curto = str(item.get("resumo") or "").strip()
                        if resumo_curto:
                            st.write(resumo_curto[:360] + ("..." if len(resumo_curto) > 360 else ""))

                        resenha_curta = str(item.get("resenha") or "").strip()
                        if resenha_curta:
                            st.markdown(f"> *\"{resenha_curta[:260]}{'...' if len(resenha_curta) > 260 else ''}\"*")

                        st.markdown("")
                        col_rm, _ = st.columns([1, 2])
                        with col_rm:
                            if st.button(
                                "🗑️ Remover Animação",
                                key=f"anim_cad_del_{hq_id}",
                                use_container_width=True,
                            ):
                                if video_url.startswith("http"):
                                    storage_service.deletar_imagem_por_url(video_url)
                                elif os.path.isfile(video_url):
                                    try:
                                        os.remove(video_url)
                                    except Exception:
                                        pass
                                database.atualizar_video_hq(hq_id, "")
                                st.success(f"Animação de '{titulo}' removida.")
                                st.rerun()
