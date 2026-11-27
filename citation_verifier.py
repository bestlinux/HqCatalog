"""
Verificador Determinístico Anti-Alucinação de Citações para o Curador Narrativo.

Confronta cada `anchor_id` e `citacao_literal` gerados pelo LLM diretamente com os
arquivos ancorados locais, classificando cada citação e anexando o contexto real
(parágrafo anterior, parágrafo citado e parágrafo seguinte).
"""

import difflib
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

import corpus_loader


def _normalizar_para_match(texto: str) -> str:
    if not texto:
        return ""
    s = unicodedata.normalize("NFKD", str(texto))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^\w\s]", " ", s)
    return " ".join(s.split())


def _calcular_overlap_frase(citacao_norm: str, paragrafo_norm: str) -> float:
    if not citacao_norm or not paragrafo_norm:
        return 0.0
    if citacao_norm in paragrafo_norm:
        return 1.0
    # Similaridade do melhor bloco contíguo
    matcher = difflib.SequenceMatcher(None, citacao_norm, paragrafo_norm)
    match = matcher.find_longest_match(0, len(citacao_norm), 0, len(paragrafo_norm))
    ratio_bloco = match.size / max(1, len(citacao_norm))
    # Cobertura de tokens
    toks_c = set(citacao_norm.split())
    toks_p = set(paragrafo_norm.split())
    ratio_toks = len(toks_c & toks_p) / max(1, len(toks_c))
    return round(max(ratio_bloco, 0.5 * ratio_bloco + 0.5 * ratio_toks), 3)


def _obter_contexto_vizinho(
    anchor_id: str,
    indice: Dict[str, Dict[str, Any]],
    ordem_ids: List[str],
) -> Dict[str, Any]:
    info = indice.get(anchor_id)
    if not info:
        return {"anterior": "", "atual": "", "proximo": "", "secao": "", "obra": "", "autor": ""}

    pos = info["ordem"]
    anterior = ""
    proximo = ""
    if pos > 0:
        prev_info = indice[ordem_ids[pos - 1]]
        if prev_info["obra"] == info["obra"]:
            anterior = prev_info["texto"]
    if pos + 1 < len(ordem_ids):
        next_info = indice[ordem_ids[pos + 1]]
        if next_info["obra"] == info["obra"]:
            proximo = next_info["texto"]

    return {
        "anterior": anterior,
        "atual": info["texto"],
        "proximo": proximo,
        "secao": info["secao"],
        "obra": info["obra"],
        "autor": info["autor"],
    }


def verificar_citacao_unica(
    anchor_id: str,
    citacao_literal: str,
    indice: Dict[str, Dict[str, Any]],
    ordem_ids: List[str],
) -> Dict[str, Any]:
    """
    Valida uma única citação contra o índice de âncoras carregado.
    Retorna status ('verificada', 'aproximada', 'nao_localizada'), score e contexto real.
    """
    anc_clean = (anchor_id or "").strip().strip("[]")
    cit_clean = (citacao_literal or "").strip().strip("\"'«»“”")
    cit_norm = _normalizar_para_match(cit_clean)

    # 1. Busca direta pelo anchor_id exato
    if anc_clean in indice:
        par_norm = _normalizar_para_match(indice[anc_clean]["texto"])
        score = _calcular_overlap_frase(cit_norm, par_norm)
        ctx = _obter_contexto_vizinho(anc_clean, indice, ordem_ids)
        if score >= 0.85:
            return {
                "status": "verificada",
                "score": score,
                "anchor_resolvido": anc_clean,
                "contexto": ctx,
            }
        if score >= 0.55:
            return {
                "status": "aproximada",
                "score": score,
                "anchor_resolvido": anc_clean,
                "contexto": ctx,
            }

    # 2. Fallback: se o anchor_id errou por 1-2 parágrafos ou veio sem ID exato, busca global no índice
    melhor_anc: Optional[str] = None
    melhor_score = 0.0
    if cit_norm and len(cit_norm) >= 12:
        for cand_id, info in indice.items():
            par_norm = _normalizar_para_match(info["texto"])
            if cit_norm in par_norm:
                melhor_anc = cand_id
                melhor_score = 1.0
                break
            sc = _calcular_overlap_frase(cit_norm, par_norm)
            if sc > melhor_score:
                melhor_score = sc
                melhor_anc = cand_id

    if melhor_anc and melhor_score >= 0.85:
        return {
            "status": "verificada",
            "score": melhor_score,
            "anchor_resolvido": melhor_anc,
            "contexto": _obter_contexto_vizinho(melhor_anc, indice, ordem_ids),
        }
    if melhor_anc and melhor_score >= 0.60:
        return {
            "status": "aproximada",
            "score": melhor_score,
            "anchor_resolvido": melhor_anc,
            "contexto": _obter_contexto_vizinho(melhor_anc, indice, ordem_ids),
        }

    # Se anchor existia mas texto divergiu bastante, ainda retorna o parágrafo da âncora para inspeção
    ctx_fallback = (
        _obter_contexto_vizinho(anc_clean, indice, ordem_ids)
        if anc_clean in indice
        else {"anterior": "", "atual": "", "proximo": "", "secao": "", "obra": "", "autor": ""}
    )
    return {
        "status": "nao_localizada",
        "score": melhor_score,
        "anchor_resolvido": anc_clean if anc_clean in indice else "",
        "contexto": ctx_fallback,
    }


def verificar_guia_completo(
    guia_dict: Dict[str, Any],
    caminhos_arquivos: List[str],
) -> Dict[str, Any]:
    """
    Percorre todos os paralelos de um GuiaLeituraComentado (dict),
    enriquece cada item com `verificacao` e retorna o guia atualizado + resumo estatístico.
    """
    indice, ordem_ids = corpus_loader.carregar_indice_ancoras(caminhos_arquivos)
    paralelos = guia_dict.get("paralelos") or []

    total = len(paralelos)
    verificadas = 0
    aproximadas = 0
    nao_localizadas = 0

    for p in paralelos:
        res = verificar_citacao_unica(
            anchor_id=p.get("anchor_id", ""),
            citacao_literal=p.get("citacao_literal", ""),
            indice=indice,
            ordem_ids=ordem_ids,
        )
        p["verificacao"] = res
        if res["status"] == "verificada":
            verificadas += 1
        elif res["status"] == "aproximada":
            aproximadas += 1
        else:
            nao_localizadas += 1

    guia_dict["resumo_verificacao"] = {
        "total": total,
        "verificadas": verificadas,
        "aproximadas": aproximadas,
        "nao_localizadas": nao_localizadas,
        "taxa_sucesso": round(((verificadas + aproximadas) / total) * 100, 1) if total > 0 else 0.0,
    }
    return guia_dict
