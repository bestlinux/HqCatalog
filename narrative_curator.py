"""
Motor de Geração do Guia de Leitura Comentado e Diálogo Socrático
para o Curador Narrativo (Gemini Context Caching + Structured Outputs).
"""

import json
from typing import Any, Dict, List, Optional, Tuple

from google.genai import types
from pydantic import BaseModel, Field

import cache_manager
import citation_verifier
import corpus_loader
import database
import gemini_service


# =====================================================================
# 1. SCHEMAS PYDANTIC (Structured Outputs)
# =====================================================================

class ParaleloFilosofico(BaseModel):
    titulo_paralelo: str = Field(..., description="Título evocativo e conciso do paralelo estrutural.")
    conceito_filosofico: str = Field(..., description="Conceito filosófico/literário central identificado no corpus.")
    personagens_envolvidos: List[str] = Field(default_factory=list, description="Personagens da obra de ficção ligados a este paralelo.")
    dilema_na_ficcao: str = Field(..., description="Descrição concreta do arco, cena ou conflito na HQ/mangá/ficção.")
    analise_estrutural: str = Field(..., description="Explicação aprofundada da correspondência estrutural, incluindo convergências e tensões.")
    obra_fonte: str = Field(..., description="Nome exato da obra clássica presente no corpus.")
    localizacao: str = Field(..., description="Capítulo, livro, parte ou seção onde a passagem se encontra.")
    anchor_id: str = Field(..., description="ID exato da âncora sem colchetes, ex: doc_id|S01|P0042.")
    citacao_literal: str = Field(..., description="Trecho copiado LITERALMENTE (ipsis litteris) do parágrafo da âncora informada.")
    pergunta_reflexao: str = Field(..., description="Pergunta provocativa para acompanhar a leitura da obra de ficção.")


class GlossarioItem(BaseModel):
    termo: str = Field(..., description="Conceito filosófico ou categoria crítica.")
    definicao_aplicada: str = Field(..., description="Explicação concisa aplicada diretamente à obra de ficção analisada.")


class GuiaLeituraComentado(BaseModel):
    obra_ficcao: str = Field(..., description="Nome da HQ, mangá ou romance analisado.")
    recorte_leitura: str = Field(default="", description="Arco, volume ou capítulo analisado.")
    tese_central: str = Field(..., description="Síntese estrutural do diálogo entre a obra de ficção e o corpus filosófico.")
    paralelos: List[ParaleloFilosofico] = Field(..., min_length=1, description="Lista de paralelos estruturais com citações ancoradas.")
    glossario_aplicado: List[GlossarioItem] = Field(default_factory=list, description="Glossário dos conceitos-chave aplicados à ficção.")
    trilha_aprofundamento: List[str] = Field(default_factory=list, description="Sugestões de capítulos/seções do corpus clássico para ler em paralelo.")


LENTES_ANALISE = [
    "Geral (Mapeamento Estrutural Completo)",
    "Ética, Culpa e Dilemas Morais",
    "Poder, Vontade e Política",
    "Niilismo, Sofrimento e Sentido",
    "Psicologia e Duplos do Personagem",
    "Estética, Mito e Tragédia",
]


def _construir_prompt_guia(
    obra_ficcao: str,
    recorte_leitura: str = "",
    contexto_hq: str = "",
    lente_analise: str = "Geral (Mapeamento Estrutural Completo)",
    limite_spoiler: str = "",
    qtd_paralelos: int = 5,
) -> str:
    bloco_recorte = f"Recorte / Arco / Volume em foco: {recorte_leitura}\n" if recorte_leitura.strip() else ""
    bloco_contexto = f"Sinopse / Notas do leitor sobre a obra:\n{contexto_hq.strip()}\n" if contexto_hq.strip() else ""
    bloco_spoiler = (
        f"REGRA ANTI-SPOILER OBRIGATÓRIA: O leitor está em '{limite_spoiler.strip()}'. "
        f"NÃO mencione nem insinue eventos, reviravoltas ou desfechos posteriores a esse ponto.\n"
        if limite_spoiler.strip()
        else ""
    )

    return (
        f"Gere um Guia de Leitura Comentado cruzando a obra de ficção abaixo com os textos clássicos "
        f"ancorados no seu contexto.\n\n"
        f"OBRA DE FICÇÃO: {obra_ficcao.strip()}\n"
        f"{bloco_recorte}"
        f"LENTE ANALÍTICA PRIORITÁRIA: {lente_analise}\n"
        f"{bloco_contexto}"
        f"{bloco_spoiler}\n"
        f"INSTRUÇÕES DE SAÍDA:\n"
        f"- Identifique exatamente {qtd_paralelos} paralelos estruturais profundos e distintos.\n"
        f"- Para CADA paralelo, escolha um parágrafo REAL do texto-fonte, copie o `anchor_id` exato "
        f"(formato `doc_id|SXX|PXXXX`, sem os colchetes) e transcreva em `citacao_literal` um trecho "
        f"exato (ipsis litteris, entre 1 e 3 frases) desse mesmo parágrafo.\n"
        f"- Evite repetir o mesmo parágrafo em paralelos diferentes.\n"
        f"- Inclua de 3 a 5 itens no `glossario_aplicado` e de 2 a 4 sugestões na `trilha_aprofundamento`."
    )


def gerar_guia_leitura_comentado(
    cache_id: int,
    obra_ficcao: str,
    recorte_leitura: str = "",
    contexto_hq: str = "",
    lente_analise: str = LENTES_ANALISE[0],
    limite_spoiler: str = "",
    qtd_paralelos: int = 5,
    hq_id: Optional[int] = None,
    modelo_override: Optional[str] = None,
    api_key: Optional[str] = None,
    db_path: str = database.DB_DEFAULT_PATH,
) -> Dict[str, Any]:
    """
    Executa a geração do Guia de Leitura Comentado ancorado no Context Cache (ou modo direto
    para textos abaixo do mínimo de cache), executa a verificação determinística das citações
    e salva o resultado no banco de dados.
    """
    cache_row = database.obter_corpus_cache_por_id(cache_id, db_path=db_path)
    if not cache_row:
        raise ValueError("Biblioteca/Cache selecionado não encontrado.")

    obra_ids = json.loads(cache_row.get("obras_ids_json") or "[]")
    obras = database.obter_corpus_obras_por_ids(obra_ids, db_path=db_path)
    if not obras:
        raise ValueError("As obras associadas a esta biblioteca não foram encontradas.")

    ativo, _ = cache_manager.cache_esta_ativo(cache_row)
    modelo_usar = (cache_row.get("modelo") or modelo_override or "gemini-2.5-flash").strip()
    usou_cache = False

    prompt_usuario = _construir_prompt_guia(
        obra_ficcao=obra_ficcao,
        recorte_leitura=recorte_leitura,
        contexto_hq=contexto_hq,
        lente_analise=lente_analise,
        limite_spoiler=limite_spoiler,
        qtd_paralelos=qtd_paralelos,
    )

    client = gemini_service.get_gemini_client(api_key=api_key)

    if ativo and cache_row.get("cache_name"):
        # Modo Context Caching (1M+ tokens ancorados no servidor)
        response = client.models.generate_content(
            model=modelo_usar,
            contents=prompt_usuario,
            config=types.GenerateContentConfig(
                cached_content=cache_row["cache_name"],
                response_mime_type="application/json",
                response_schema=GuiaLeituraComentado,
                temperature=0.3,
            ),
        )
        usou_cache = True
    else:
        # Modo Contexto Direto (para corpus curto ou cache expirado)
        texto_corpus, _ = cache_manager.montar_texto_corpus(obras)
        response = client.models.generate_content(
            model=modelo_override or modelo_usar,
            contents=[texto_corpus, prompt_usuario],
            config=types.GenerateContentConfig(
                system_instruction=cache_manager.SYSTEM_INSTRUCTION_CURADOR_NARRATIVO,
                response_mime_type="application/json",
                response_schema=GuiaLeituraComentado,
                temperature=0.3,
            ),
        )
        modelo_usar = modelo_override or modelo_usar

    raw_text = (getattr(response, "text", None) or "").strip()
    if not raw_text:
        raise RuntimeError("O Gemini retornou uma resposta vazia ao gerar o guia.")

    guia_obj = GuiaLeituraComentado.model_validate_json(raw_text)
    guia_dict = guia_obj.model_dump()

    # Metadados de uso (tokens e cache hit)
    usage = getattr(response, "usage_metadata", None)
    guia_dict["metricas_uso"] = {
        "prompt_tokens": int(getattr(usage, "prompt_token_count", 0) or 0) if usage else 0,
        "cached_tokens": int(getattr(usage, "cached_content_token_count", 0) or 0) if usage else 0,
        "output_tokens": int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0,
        "usou_cache": usou_cache,
        "modelo": modelo_usar,
    }

    # Verificação determinística anti-alucinação contra os arquivos ancorados locais
    caminhos = [corpus_loader.garantir_arquivo_ancorado_local(o) for o in obras]
    caminhos = [c for c in caminhos if c]
    guia_verificado = citation_verifier.verificar_guia_completo(guia_dict, caminhos)

    guia_id = database.salvar_guia_narrativo(
        {
            "hq_id": hq_id,
            "obra_ficcao": obra_ficcao.strip(),
            "recorte_leitura": recorte_leitura.strip(),
            "biblioteca_nome": cache_row.get("nome_biblioteca", ""),
            "lente_analise": lente_analise,
            "modelo_usado": modelo_usar,
            "usou_cache": usou_cache,
            "guia_json": json.dumps(guia_verificado, ensure_ascii=False),
        },
        db_path=db_path,
    )

    guia_verificado["id_salvo"] = guia_id
    return guia_verificado


def responder_dialogo_socratico(
    cache_id: int,
    guia_atual: Dict[str, Any],
    historico_mensagens: List[Dict[str, str]],
    pergunta_usuario: str,
    api_key: Optional[str] = None,
    db_path: str = database.DB_DEFAULT_PATH,
) -> Tuple[str, Dict[str, Any]]:
    """
    Executa uma pergunta de aprofundamento no Chat Socrático reutilizando o mesmo
    Context Cache ativo, com referência ao guia recém-gerado.
    """
    cache_row = database.obter_corpus_cache_por_id(cache_id, db_path=db_path)
    if not cache_row:
        raise ValueError("Biblioteca/Cache não encontrado.")

    ativo, _ = cache_manager.cache_esta_ativo(cache_row)
    modelo_usar = (cache_row.get("modelo") or "gemini-2.5-flash").strip()

    resumo_guia = (
        f"CONTEXTO DO GUIA ATUAL:\n"
        f"Obra de ficção: {guia_atual.get('obra_ficcao', '')} ({guia_atual.get('recorte_leitura', '')})\n"
        f"Tese central: {guia_atual.get('tese_central', '')}\n"
        f"Paralelos já mapeados: "
        + "; ".join(p.get("titulo_paralelo", "") for p in guia_atual.get("paralelos", []))
    )

    historico_fmt = ""
    for msg in historico_mensagens[-8:]:
        papel = "Leitor" if msg.get("role") == "user" else "Curador"
        historico_fmt += f"\n{papel}: {msg.get('content', '')}"

    prompt = (
        f"{resumo_guia}\n\n"
        f"HISTÓRICO RECENTE:{historico_fmt}\n\n"
        f"NOVA PERGUNTA DO LEITOR: {pergunta_usuario.strip()}\n\n"
        f"Responda em Português do Brasil com profundidade filosófica. Sempre que citar o texto-fonte, "
        f"inclua o `anchor_id` entre colchetes `[doc_id|SXX|PXXXX]` e a citação literal exata."
    )

    client = gemini_service.get_gemini_client(api_key=api_key)
    usou_cache = False

    if ativo and cache_row.get("cache_name"):
        resp = client.models.generate_content(
            model=modelo_usar,
            contents=prompt,
            config=types.GenerateContentConfig(
                cached_content=cache_row["cache_name"],
                temperature=0.4,
            ),
        )
        usou_cache = True
    else:
        obra_ids = json.loads(cache_row.get("obras_ids_json") or "[]")
        obras = database.obter_corpus_obras_por_ids(obra_ids, db_path=db_path)
        texto_corpus, _ = cache_manager.montar_texto_corpus(obras)
        resp = client.models.generate_content(
            model=modelo_usar,
            contents=[texto_corpus, prompt],
            config=types.GenerateContentConfig(
                system_instruction=cache_manager.SYSTEM_INSTRUCTION_CURADOR_NARRATIVO,
                temperature=0.4,
            ),
        )

    usage = getattr(resp, "usage_metadata", None)
    meta = {
        "usou_cache": usou_cache,
        "cached_tokens": int(getattr(usage, "cached_content_token_count", 0) or 0) if usage else 0,
        "output_tokens": int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0,
    }
    return (getattr(resp, "text", None) or "").strip(), meta


def exportar_guia_markdown(guia: Dict[str, Any]) -> str:
    """Converte um guia verificado em Markdown limpo para download ou resenha."""
    linhas = [
        f"# Guia de Leitura Comentado — {guia.get('obra_ficcao', '')}",
    ]
    if guia.get("recorte_leitura"):
        linhas.append(f"**Recorte:** {guia['recorte_leitura']}")
    linhas.append("")
    linhas.append("## Tese Central")
    linhas.append(guia.get("tese_central", ""))
    linhas.append("")
    linhas.append("## Paralelos Estruturais")

    for idx, p in enumerate(guia.get("paralelos", []), start=1):
        ver = p.get("verificacao") or {}
        selo = "✅ Verificada" if ver.get("status") == "verificada" else ("⚠️ Aproximada" if ver.get("status") == "aproximada" else "❓ Não localizada")
        linhas.append(f"### {idx}. {p.get('titulo_paralelo', '')}")
        linhas.append(f"- **Conceito filosófico:** {p.get('conceito_filosofico', '')}")
        if p.get("personagens_envolvidos"):
            linhas.append(f"- **Personagens:** {', '.join(p['personagens_envolvidos'])}")
        linhas.append(f"- **Dilema na ficção:** {p.get('dilema_na_ficcao', '')}")
        linhas.append("")
        linhas.append(p.get("analise_estrutural", ""))
        linhas.append("")
        linhas.append(f"> \"{p.get('citacao_literal', '')}\"")
        linhas.append(f"> — *{p.get('obra_fonte', '')}*, {p.get('localizacao', '')} (`{p.get('anchor_id', '')}` · {selo})")
        linhas.append("")
        if p.get("pergunta_reflexao"):
            linhas.append(f"**Reflexão:** *{p['pergunta_reflexao']}*")
            linhas.append("")

    if guia.get("glossario_aplicado"):
        linhas.append("## Glossário Aplicado")
        for g in guia["glossario_aplicado"]:
            linhas.append(f"- **{g.get('termo', '')}:** {g.get('definicao_aplicada', '')}")
        linhas.append("")

    if guia.get("trilha_aprofundamento"):
        linhas.append("## Trilha de Aprofundamento")
        for t in guia["trilha_aprofundamento"]:
            linhas.append(f"- {t}")

    return "\n".join(linhas)
