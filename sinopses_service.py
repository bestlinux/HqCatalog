"""
Serviço de inteligência e busca online ("Modo IA") para a sessão "Sinopse".

Estratégia:
- Usa Gemini + Google Search Grounding para localizar a edição exata da HQ
  (priorizando a edição brasileira cadastrada no acervo) e retornar uma ficha
  editorial estruturada: introdução, sinopse, créditos, publicação original,
  especificações técnicas (formato, lombada/capa, páginas, classificação, ISBN),
  preço de capa e disponibilidade, além das fontes clicáveis consultadas.
- Mantém teto rígido de max_output_tokens e thinking_budget=0 para economia.
"""

import json
import re
from typing import Any, Dict, List, Optional

try:
    from google.genai import types
except ImportError:
    types = None

import gemini_service


MODELOS_TEXTO_ECONOMICOS = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-flash-latest",
]


def _extrair_json_seguro(texto: str) -> Any:
    """Extrai o primeiro objeto JSON válido de uma resposta textual."""
    if not texto:
        return None
    s = texto.strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", s, flags=re.IGNORECASE)
    if m:
        s = m.group(1).strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    i1 = s.find("{")
    i2 = s.rfind("}")
    if i1 != -1 and i2 > i1:
        try:
            return json.loads(s[i1 : i2 + 1])
        except Exception:
            return None
    return None


def _montar_rotulo_hq(hq: Dict[str, Any]) -> str:
    titulo = str(hq.get("titulo") or "").strip()
    edicao = str(hq.get("edicao") or "").strip()
    if titulo and edicao:
        return f"{titulo} #{edicao}"
    return titulo or "HQ sem título"


def buscar_sinopse_hq_online(
    hq: Dict[str, Any],
    api_key: Optional[str] = None,
    modelo: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Pesquisa dados editoriais, sinopse, especificações técnicas, preço e
    disponibilidade da HQ usando Gemini + Google Search Grounding ("Modo IA").
    """
    titulo = str(hq.get("titulo") or "").strip()
    edicao = str(hq.get("edicao") or "").strip()
    editora = str(hq.get("editora") or "").strip()
    escritor = str(hq.get("escritor") or "").strip()
    ilustrador = str(hq.get("ilustrador") or "").strip()
    hq_id = hq.get("id")

    rotulo = _montar_rotulo_hq(hq)
    consulta_ctx = " ".join(p for p in [titulo, edicao, editora] if p).strip()

    prompt = (
        f"Pesquise informações reais, atualizadas e confiáveis sobre a HQ/revista em quadrinhos "
        f"'{rotulo}' (Editora: {editora or 'não informada'}, "
        f"Roteiro: {escritor or 'não informado'}, Arte: {ilustrador or 'não informada'}).\n"
        f"Termo de busca de referência: {consulta_ctx}\n"
        "Priorize os dados da edição brasileira correspondente (ex.: Loja Panini, Guia dos Quadrinhos, "
        "Mythos, Pipoca & Nanquim, JBC, Comix, Amazon Brasil, sites oficiais de editoras).\n\n"
        "Retorne APENAS um JSON válido em português com as chaves abaixo "
        "(use string vazia '' se um dado específico não for encontrado com segurança — NÃO invente ISBN ou preço):\n"
        "{\n"
        '  "titulo_oficial": "Nome completo da edição (ex.: Conan, O Bárbaro (2024) #12 (2ª Série da Panini))",\n'
        '  "editora": "Editora brasileira ou original",\n'
        '  "data_publicacao": "Mês e ano de publicação (ex.: Junho de 2026)",\n'
        '  "roteiro": "Roteirista(s)",\n'
        '  "arte": "Desenhista(s)/Artista(s)",\n'
        '  "publicacao_original": "Edições originais compiladas e editora/selo original",\n'
        '  "introducao_editorial": "Parágrafo de abertura claro e direto apresentando a edição, editora, data, créditos principais, número de páginas e edições originais compiladas.",\n'
        '  "sinopse": "Sinopse completa e fiel da história/arco presente nesta edição, sem spoilers do desfecho final.",\n'
        '  "formato": "Ex.: Formato americano (17 x 26 cm)",\n'
        '  "lombada_capa": "Ex.: Lombada canoa, capa comum (ou lombada quadrada, capa dura)",\n'
        '  "paginas": "Ex.: 48 páginas",\n'
        '  "classificacao_indicativa": "Ex.: 16 anos",\n'
        '  "isbn": "ISBN-13 se encontrado (ex.: 978-6525949505)",\n'
        '  "preco_capa": "Ex.: R$ 24,90",\n'
        '  "disponibilidade": "Resumo curto sobre disponibilidade em estoque / lojas (ex.: Disponível em estoque na Loja Panini)"\n'
        "}\n"
        "Seja preciso, fiel à edição exata e objetivo."
    )

    client = gemini_service.get_gemini_client(api_key=api_key)
    modelos_tentar: List[str] = []
    if modelo and modelo != "Automático (Otimizado)":
        modelos_tentar.append(modelo)
    for m in MODELOS_TEXTO_ECONOMICOS:
        if m not in modelos_tentar:
            modelos_tentar.append(m)

    for mod in modelos_tentar:
        try:
            cfg = (
                types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                    temperature=0.2,
                    max_output_tokens=1600,
                    thinking_config=types.ThinkingConfig(thinking_budget=0),
                )
                if types
                else None
            )
            resp = client.models.generate_content(model=mod, contents=prompt, config=cfg)
            txt = getattr(resp, "text", "") or ""
            parsed = _extrair_json_seguro(txt)

            fontes_urls: List[str] = []
            try:
                cands = getattr(resp, "candidates", None) or []
                if cands:
                    gm = getattr(cands[0], "grounding_metadata", None)
                    chunks = getattr(gm, "grounding_chunks", None) or []
                    for ch in chunks:
                        web = getattr(ch, "web", None)
                        u = getattr(web, "uri", None) if web else None
                        if u and u not in fontes_urls:
                            fontes_urls.append(u)
            except Exception:
                pass

            if isinstance(parsed, dict):
                return {
                    "hq_id": int(hq_id) if hq_id not in (None, "", 0) else None,
                    "titulo_hq": titulo,
                    "edicao_hq": edicao,
                    "titulo_oficial": str(parsed.get("titulo_oficial") or rotulo).strip(),
                    "editora": str(parsed.get("editora") or editora).strip(),
                    "data_publicacao": str(parsed.get("data_publicacao") or "").strip(),
                    "roteiro": str(parsed.get("roteiro") or escritor).strip(),
                    "arte": str(parsed.get("arte") or ilustrador).strip(),
                    "publicacao_original": str(parsed.get("publicacao_original") or "").strip(),
                    "introducao_editorial": str(parsed.get("introducao_editorial") or "").strip(),
                    "sinopse": str(parsed.get("sinopse") or "").strip(),
                    "formato": str(parsed.get("formato") or "").strip(),
                    "lombada_capa": str(parsed.get("lombada_capa") or "").strip(),
                    "paginas": str(parsed.get("paginas") or "").strip(),
                    "classificacao_indicativa": str(parsed.get("classificacao_indicativa") or "").strip(),
                    "isbn": str(parsed.get("isbn") or "").strip(),
                    "preco_capa": str(parsed.get("preco_capa") or "").strip(),
                    "disponibilidade": str(parsed.get("disponibilidade") or "").strip(),
                    "ficha_completa_json": {
                        "tipo": "google_ia",
                        "modelo": mod,
                        "fontes": fontes_urls[:8],
                    },
                    "fonte_dados": "Google Search + IA",
                    "fonte_url": fontes_urls[0] if fontes_urls else "",
                    "notas_pessoais": "",
                }
        except Exception as ex:
            print(f"[sinopses_service] Aviso Google/IA mod={mod}: {ex}")
            continue

    return {
        "hq_id": int(hq_id) if hq_id not in (None, "", 0) else None,
        "titulo_hq": titulo,
        "edicao_hq": edicao,
        "titulo_oficial": rotulo,
        "editora": editora,
        "data_publicacao": "",
        "roteiro": escritor,
        "arte": ilustrador,
        "publicacao_original": "",
        "introducao_editorial": "",
        "sinopse": "",
        "formato": "",
        "lombada_capa": "",
        "paginas": "",
        "classificacao_indicativa": "",
        "isbn": "",
        "preco_capa": "",
        "disponibilidade": "",
        "ficha_completa_json": {"tipo": "manual", "fontes": []},
        "fonte_dados": "Manual",
        "fonte_url": "",
        "notas_pessoais": "",
    }
