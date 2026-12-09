"""
Serviço de inteligência, busca híbrida e geração de imagens para a sessão "Personagens".

Estratégia de economia de tokens:
1. Camada 1 (Wikipédia API + parser BeautifulSoup): 0 tokens de IA.
2. Camada 2 (Gemini + Google Search Grounding): acionada apenas como fallback
   quando o personagem não possui artigo/infobox compatível na Wikipédia, com teto
   rígido de max_output_tokens.
3. Extração de personagens da HQ: entrada truncada em 1.500 caracteres e saída
   limitada a 600 tokens.
4. Geração de imagem de IA: 100% manual sob demanda, com upload em WebP para
   a pasta 'personagens/' no Firebase Storage.
"""

import base64
import io
import json
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

try:
    from google.genai import types
except ImportError:
    types = None

import gemini_service
import storage_service


WIKI_HEADERS = {
    "User-Agent": "HqCatalog/1.0 (https://github.com/HqCatalog; personal comic catalog)",
    "Accept": "application/json",
}

MODELOS_TEXTO_ECONOMICOS = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-flash-latest",
]

MODELOS_IMAGEM_PERSONAGEM = [
    "gemini-nano-banana-2.1",
    "gemini-3.1-flash-lite-image",
    "gemini-3.1-flash-image",
    "gemini-2.5-flash-image",
]

ESTILOS_IMAGEM_PERSONAGEM = [
    "Arte de HQ Clássica (Nanquim e Cores Vibrantes)",
    "Pintura Editorial Contemporânea",
    "Bande Dessinée / Aquarela Europeia",
    "Noir / Chiaroscuro de Alto Contraste",
    "Mangá / Traço em Nanquim",
    "Retrato Realista Cinematográfico",
]

_DIRECAO_ESTILO_PERSONAGEM = {
    "Arte de HQ Clássica (Nanquim e Cores Vibrantes)": (
        "classic American graphic novel character portrait, crisp black ink linework, "
        "expressive cross-hatching, rich cel-shaded colors, dramatic comic book lighting"
    ),
    "Pintura Editorial Contemporânea": (
        "contemporary painted editorial character portrait, refined brushwork, "
        "atmospheric chiaroscuro, gallery-grade book cover illustration"
    ),
    "Bande Dessinée / Aquarela Europeia": (
        "European bande dessinée character portrait, delicate ligne claire ink with "
        "warm hand-painted watercolor washes, intimate humanist expression"
    ),
    "Noir / Chiaroscuro de Alto Contraste": (
        "high-contrast noir graphic novel character portrait, deep ink shadows, "
        "stark rim lighting, moody atmospheric tension"
    ),
    "Mangá / Traço em Nanquim": (
        "seinen manga character portrait, masterwork dip-pen ink hatching, "
        "screentone depth, expressive dramatic framing"
    ),
    "Retrato Realista Cinematográfico": (
        "cinematic semi-realistic character portrait, natural dramatic key light, "
        "detailed costume and facial expression, shallow depth of field"
    ),
}


def _normalizar_chave(texto: str) -> str:
    s = unicodedata.normalize("NFKD", str(texto or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def _limpar_texto_html(el: Any) -> str:
    """Extrai texto limpo de uma célula HTML preservando quebras de linha entre itens."""
    if el is None:
        return ""
    clone = BeautifulSoup(str(el), "html.parser")
    for tag in clone.select("sup.reference, style, script, .mw-editsection, .noprint"):
        tag.decompose()
    for br in clone.find_all("br"):
        br.replace_with("\n")
    for li in clone.find_all("li"):
        li.insert_before("\n")
    raw = clone.get_text(separator=" ")
    linhas = []
    for ln in raw.splitlines():
        limpa = re.sub(r"\s+", " ", ln).strip(" ,;•·-")
        limpa = re.sub(r"\[\d+\]", "", limpa).strip()
        if limpa:
            linhas.append(limpa)
    return "\n".join(linhas)


def _extrair_json_seguro(texto: str) -> Any:
    """Extrai o primeiro objeto ou array JSON válido de uma resposta textual."""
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
    for abertura, fechamento in (("{", "}"), ("[", "]")):
        i1 = s.find(abertura)
        i2 = s.rfind(fechamento)
        if i1 != -1 and i2 > i1:
            try:
                return json.loads(s[i1 : i2 + 1])
            except Exception:
                continue
    return None


# =============================================================
# 1. EXTRAÇÃO DE PERSONAGENS DA HQ (ECONÔMICA EM TOKENS)
# =============================================================

def extrair_personagens_da_hq(
    hq: Dict[str, Any],
    api_key: Optional[str] = None,
    modelo: Optional[str] = None,
) -> List[Dict[str, str]]:
    """
    Identifica os personagens relevantes de uma HQ usando resumo/resenha (truncado em 1500 chars)
    e metadados da edição. Usa modelo rápido e max_output_tokens=600 para economizar tokens.
    """
    titulo = str(hq.get("titulo") or "").strip()
    edicao = str(hq.get("edicao") or "").strip()
    editora = str(hq.get("editora") or "").strip()
    escritor = str(hq.get("escritor") or "").strip()
    resumo = str(hq.get("resumo") or "").strip()
    resenha = str(hq.get("resenha") or "").strip()

    if not titulo:
        return []

    texto_base = "\n".join(p for p in [resumo, resenha] if p).strip()[:1500]

    prompt = (
        "Extraia os personagens principais e relevantes desta HQ/graphic novel.\n"
        f"Título: {titulo}\n"
        f"Edição: {edicao or 'Não informada'}\n"
        f"Editora: {editora or 'Não informada'}\n"
        f"Roteirista: {escritor or 'Não informado'}\n"
        f"Resumo/Resenha cadastrada:\n{texto_base or '(Sem resumo cadastrado; use seu conhecimento sobre a obra.)'}\n\n"
        "Regras:\n"
        "- Retorne APENAS JSON válido no formato: "
        '{"personagens":[{"nome":"...","papel":"Protagonista|Antagonista|Coadjuvante","contexto":"frase curta de até 12 palavras"}]}\n'
        "- Máximo 10 personagens, sem duplicatas.\n"
        "- Use o nome mais conhecido em português (ex.: Homem-Aranha, Batman, Ulisses)."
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
                    temperature=0.1,
                    max_output_tokens=800,
                    response_mime_type="application/json",
                    thinking_config=types.ThinkingConfig(thinking_budget=0),
                )
                if types
                else None
            )
            resp = client.models.generate_content(model=mod, contents=prompt, config=cfg)
            txt = getattr(resp, "text", "") or ""
            parsed = _extrair_json_seguro(txt)
            lista = parsed.get("personagens") if isinstance(parsed, dict) else parsed
            if not isinstance(lista, list):
                continue

            vistos = set()
            saida: List[Dict[str, str]] = []
            for item in lista:
                if not isinstance(item, dict):
                    continue
                nome = str(item.get("nome") or "").strip()
                chave = _normalizar_chave(nome)
                if not nome or not chave or chave in vistos:
                    continue
                vistos.add(chave)
                saida.append(
                    {
                        "nome": nome,
                        "papel": str(item.get("papel") or "Personagem").strip(),
                        "contexto": str(item.get("contexto") or "").strip(),
                    }
                )
                if len(saida) >= 10:
                    break
            return saida
        except Exception as ex:
            print(f"[personagens_service] Aviso extracao mod={mod}: {ex}")
            continue

    return []


# =============================================================
# 2. CAMADA 1: WIKIPÉDIA (0 TOKENS DE IA)
# =============================================================

_MAPA_ROTULOS_INFOBOX = {
    "primeira aparicao": "primeira_aparicao",
    "first appearance": "primeira_aparicao",
    "criado por": "criadores",
    "criada por": "criadores",
    "criado a por": "criadores",
    "criadores": "criadores",
    "created by": "criadores",
    "editora": "editora",
    "editora s": "editora",
    "publisher": "editora",
    "estado atual": "estado_atual",
    "status": "estado_atual",
    "nome completo": "nome_completo",
    "alter ego": "nome_completo",
    "nome real": "nome_completo",
    "full name": "nome_completo",
    "codinomes conhecidos": "codinomes",
    "codinomes": "codinomes",
    "alcunhas": "codinomes",
    "aliases": "codinomes",
    "especie": "especie",
    "species": "especie",
    "raca": "especie",
    "familia": "familia",
    "parentes": "familia",
    "relatives": "familia",
    "family": "familia",
    "ocupacao": "ocupacao",
    "occupation": "ocupacao",
    "aliados": "aliados",
    "allies": "aliados",
    "inimigos": "inimigos",
    "enemies": "inimigos",
    "afiliacoes atuais": "afiliacoes",
    "afiliacoes": "afiliacoes",
    "team affiliations": "afiliacoes",
    "affiliations": "afiliacoes",
    "base de operacoes": "base_operacoes",
    "base of operations": "base_operacoes",
    "genero": "genero",
    "genero s": "genero",
    "sexo": "genero",
    "gender": "genero",
}

# Chaves típicas que confirmam que a infobox é de personagem fictício / quadrinhos
_SINAIS_PERSONAGEM_INFOBOX = {
    "primeira aparicao",
    "first appearance",
    "criado por",
    "criada por",
    "criado a por",
    "created by",
    "codinomes conhecidos",
    "codinomes",
    "aliases",
    "alter ego",
    "afiliacoes",
    "afiliacoes atuais",
    "team affiliations",
    "inimigos",
    "enemies",
    "poderes",
    "habilidades",
    "abilities",
    "editora",
    "publisher",
}


def parsear_html_wikipedia_personagem(
    html_conteudo: str,
    titulo_pagina: str,
    url_pagina: str,
    idioma: str = "pt",
) -> Optional[Dict[str, Any]]:
    """
    Faz parsing de uma página HTML da Wikipédia (Infobox + resumo inicial).
    Retorna None se a página não parecer ser de um personagem fictício/HQ.
    """
    soup = BeautifulSoup(html_conteudo or "", "html.parser")
    infobox = soup.select_one("table.infobox, table.infobox_v2")
    if infobox is None:
        return None

    campos: Dict[str, str] = {}
    secoes_extras: Dict[str, List[Dict[str, str]]] = {}
    secao_atual = "Informações gerais"
    sinais_encontrados = 0

    for tr in infobox.find_all("tr"):
        ths = tr.find_all("th", recursive=False)
        tds = tr.find_all("td", recursive=False)

        # Cabeçalho de subseção dentro da infobox
        if len(ths) == 1 and not tds:
            txt_sec = _limpar_texto_html(ths[0])
            if txt_sec and txt_sec.lower() != titulo_pagina.lower() and len(txt_sec) < 60:
                secao_atual = txt_sec
            continue

        if not ths or not tds:
            # Algumas infoboxes em PT usam 2 <td> (rótulo + valor)
            if len(tds) == 2 and not ths:
                rotulo_raw = _limpar_texto_html(tds[0])
                valor_raw = _limpar_texto_html(tds[1])
            else:
                continue
        else:
            rotulo_raw = _limpar_texto_html(ths[0])
            valor_raw = _limpar_texto_html(tds[0])

        if not rotulo_raw or not valor_raw:
            continue

        chave_norm = _normalizar_chave(rotulo_raw)
        if chave_norm in _SINAIS_PERSONAGEM_INFOBOX:
            sinais_encontrados += 1

        secoes_extras.setdefault(secao_atual, []).append(
            {"rotulo": rotulo_raw, "valor": valor_raw}
        )

        campo_destino = _MAPA_ROTULOS_INFOBOX.get(chave_norm)
        if campo_destino:
            if campo_destino in campos and campos[campo_destino]:
                if valor_raw not in campos[campo_destino]:
                    campos[campo_destino] = f"{campos[campo_destino]}\n{valor_raw}"
            else:
                campos[campo_destino] = valor_raw

    # Exige ao menos 2 sinais típicos de ficha de personagem fictício/HQ
    if sinais_encontrados < 2:
        return None

    # Extrai parágrafos introdutórios (antes do primeiro <h2>)
    paragrafos_intro: List[str] = []
    root_div = soup.select_one("div.mw-parser-output") or soup
    for child in root_div.children:
        if getattr(child, "name", None) in ("h2", "div") and getattr(child, "name", None) == "h2":
            break
        if getattr(child, "name", None) == "p":
            txt_p = _limpar_texto_html(child)
            if len(txt_p) >= 40:
                paragrafos_intro.append(txt_p)
                if len(paragrafos_intro) >= 2:
                    break

    resumo_bio = "\n\n".join(paragrafos_intro)[:1400]

    return {
        "nome": titulo_pagina.split(" (")[0].strip(),
        "nome_completo": campos.get("nome_completo", ""),
        "codinomes": campos.get("codinomes", ""),
        "primeira_aparicao": campos.get("primeira_aparicao", ""),
        "criadores": campos.get("criadores", ""),
        "editora": campos.get("editora", ""),
        "estado_atual": campos.get("estado_atual", ""),
        "especie": campos.get("especie", ""),
        "genero": campos.get("genero", ""),
        "familia": campos.get("familia", ""),
        "ocupacao": campos.get("ocupacao", ""),
        "aliados": campos.get("aliados", ""),
        "inimigos": campos.get("inimigos", ""),
        "afiliacoes": campos.get("afiliacoes", ""),
        "base_operacoes": campos.get("base_operacoes", ""),
        "resumo_biografico": resumo_bio,
        "ficha_completa_json": {"tipo": "wikipedia", "secoes": secoes_extras},
        "fonte_dados": f"Wikipédia ({idioma.upper()})",
        "fonte_url": url_pagina,
    }


def _consultar_wikipedia_idioma(
    nome: str,
    obra_origem: str,
    editora: str,
    idioma: str = "pt",
) -> Optional[Dict[str, Any]]:
    api_url = f"https://{idioma}.wikipedia.org/w/api.php"
    consultas = [nome]
    if editora and editora.lower() not in ("desconhecida", "não informada", "outra"):
        consultas.append(f"{nome} {editora}")
    consultas.append(f"{nome} {'quadrinhos' if idioma == 'pt' else 'comics'}")

    candidatos_testados = set()
    nome_norm = _normalizar_chave(nome)
    obra_norm = _normalizar_chave(obra_origem)
    editora_norm = _normalizar_chave(editora)

    for q in consultas:
        try:
            r = requests.get(
                api_url,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": q,
                    "srlimit": 4,
                    "format": "json",
                },
                headers=WIKI_HEADERS,
                timeout=10,
            )
            if r.status_code != 200:
                continue
            hits = r.json().get("query", {}).get("search") or []
        except Exception:
            continue

        for hit in hits:
            titulo = str(hit.get("title") or "").strip()
            if not titulo or titulo in candidatos_testados:
                continue
            candidatos_testados.add(titulo)

            # Verifica afinidade mínima do título com o nome buscado
            tit_norm = _normalizar_chave(titulo.split(" (")[0])
            if nome_norm not in tit_norm and tit_norm not in nome_norm:
                continue

            try:
                r_parse = requests.get(
                    api_url,
                    params={
                        "action": "parse",
                        "page": titulo,
                        "prop": "text",
                        "redirects": 1,
                        "format": "json",
                    },
                    headers=WIKI_HEADERS,
                    timeout=12,
                )
                if r_parse.status_code != 200:
                    continue
                parse_data = r_parse.json().get("parse") or {}
                html_txt = (parse_data.get("text") or {}).get("*") or ""
                titulo_real = str(parse_data.get("title") or titulo)
                url_pagina = f"https://{idioma}.wikipedia.org/wiki/{requests.utils.quote(titulo_real.replace(' ', '_'))}"
                ficha = parsear_html_wikipedia_personagem(html_txt, titulo_real, url_pagina, idioma=idioma)
                if not ficha:
                    continue

                # Proteção contra homônimos: se o nome for genérico (1 palavra) e
                # a obra/editora não for mainstream Marvel/DC/etc., valida se a página
                # menciona a obra ou editora (ou se é claramente o personagem de HQ).
                palavras_nome = nome_norm.split()
                if len(palavras_nome) == 1 and obra_norm and len(obra_norm) > 4:
                    texto_ficha_norm = _normalizar_chave(
                        f"{ficha.get('editora', '')} {ficha.get('primeira_aparicao', '')} {ficha.get('resumo_biografico', '')}"
                    )
                    tem_obra = any(
                        tok in texto_ficha_norm
                        for tok in obra_norm.split()
                        if len(tok) >= 5
                    )
                    tem_editora = bool(editora_norm and len(editora_norm) >= 4 and editora_norm.split()[0] in texto_ficha_norm)
                    if not tem_obra and not tem_editora:
                        continue

                return ficha
            except Exception:
                continue

    return None


def buscar_personagem_wikipedia(
    nome: str,
    obra_origem: str = "",
    editora: str = "",
) -> Optional[Dict[str, Any]]:
    """Tenta recuperar a ficha completa do personagem via Wikipédia (PT e fallback EN) com 0 tokens de IA."""
    ficha_pt = _consultar_wikipedia_idioma(nome, obra_origem, editora, idioma="pt")
    if ficha_pt:
        return ficha_pt
    return _consultar_wikipedia_idioma(nome, obra_origem, editora, idioma="en")


# =============================================================
# 3. CAMADA 2: FALLBACK GOOGLE SEARCH + IA (COM TETO DE TOKENS)
# =============================================================

def buscar_personagem_google_ia(
    nome: str,
    obra_origem: str = "",
    editora: str = "",
    escritor: str = "",
    api_key: Optional[str] = None,
    modelo: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Fallback acionado apenas quando a Wikipédia não possui ficha compatível.
    Usa Gemini + Google Search Grounding com max_output_tokens=1200.
    """
    consulta_ctx = " ".join(p for p in [nome, obra_origem, escritor] if p).strip()
    prompt = (
        f"Pesquise informações reais e confiáveis sobre o personagem '{nome}' "
        f"da HQ/graphic novel '{obra_origem or 'não informada'}' "
        f"(Editora: {editora or 'não informada'}, Autor: {escritor or 'não informado'}).\n"
        f"Termo de referência: {consulta_ctx}\n\n"
        "Retorne APENAS um JSON válido em português com as chaves abaixo (deixe string vazia '' se não se aplicar):\n"
        "{\n"
        '  "nome": "Nome principal do personagem",\n'
        '  "nome_completo": "",\n'
        '  "codinomes": "",\n'
        '  "primeira_aparicao": "",\n'
        '  "criadores": "",\n'
        '  "editora": "",\n'
        '  "estado_atual": "",\n'
        '  "especie": "",\n'
        '  "genero": "",\n'
        '  "familia": "",\n'
        '  "ocupacao": "",\n'
        '  "aliados": "",\n'
        '  "inimigos": "",\n'
        '  "afiliacoes": "",\n'
        '  "base_operacoes": "",\n'
        '  "resumo_biografico": "Visão geral clara (1 parágrafo) apresentando quem é o personagem na obra.",\n'
        '  "perfil_narrativo": [\n'
        '    {"titulo": "Idade e situação", "texto": "..."},\n'
        '    {"titulo": "Conflito interno", "texto": "..."},\n'
        '    {"titulo": "Relações e virada", "texto": "..."}\n'
        "  ]\n"
        "}\n"
        "Seja preciso, fiel à obra e objetivo."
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
                    max_output_tokens=1500,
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
                perfil_narr = parsed.get("perfil_narrativo") or []
                return {
                    "nome": str(parsed.get("nome") or nome).strip(),
                    "nome_completo": str(parsed.get("nome_completo") or "").strip(),
                    "codinomes": str(parsed.get("codinomes") or "").strip(),
                    "primeira_aparicao": str(parsed.get("primeira_aparicao") or "").strip(),
                    "criadores": str(parsed.get("criadores") or escritor or "").strip(),
                    "editora": str(parsed.get("editora") or editora or "").strip(),
                    "estado_atual": str(parsed.get("estado_atual") or "").strip(),
                    "especie": str(parsed.get("especie") or "").strip(),
                    "genero": str(parsed.get("genero") or "").strip(),
                    "familia": str(parsed.get("familia") or "").strip(),
                    "ocupacao": str(parsed.get("ocupacao") or "").strip(),
                    "aliados": str(parsed.get("aliados") or "").strip(),
                    "inimigos": str(parsed.get("inimigos") or "").strip(),
                    "afiliacoes": str(parsed.get("afiliacoes") or "").strip(),
                    "base_operacoes": str(parsed.get("base_operacoes") or "").strip(),
                    "resumo_biografico": str(parsed.get("resumo_biografico") or "").strip(),
                    "ficha_completa_json": {
                        "tipo": "google_ia",
                        "perfil_narrativo": perfil_narr if isinstance(perfil_narr, list) else [],
                        "fontes": fontes_urls[:5],
                    },
                    "fonte_dados": "Google Search + IA",
                    "fonte_url": fontes_urls[0] if fontes_urls else "",
                }
        except Exception as ex:
            print(f"[personagens_service] Aviso Google/IA mod={mod}: {ex}")
            continue

    return {
        "nome": nome,
        "editora": editora,
        "criadores": escritor,
        "resumo_biografico": "",
        "ficha_completa_json": {"tipo": "manual", "perfil_narrativo": []},
        "fonte_dados": "Manual",
        "fonte_url": "",
    }


def buscar_dados_personagem_online(
    nome: str,
    obra_origem: str = "",
    editora: str = "",
    escritor: str = "",
    api_key: Optional[str] = None,
    modelo: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Busca híbrida:
    1. Tenta Wikipédia (0 tokens de IA).
    2. Se não encontrar ficha válida, usa Gemini + Google Search Grounding.
    """
    ficha_wiki = buscar_personagem_wikipedia(nome=nome, obra_origem=obra_origem, editora=editora)
    if ficha_wiki:
        ficha_wiki.setdefault("obra_origem", obra_origem)
        if not ficha_wiki.get("editora") and editora:
            ficha_wiki["editora"] = editora
        return ficha_wiki

    ficha_ia = buscar_personagem_google_ia(
        nome=nome,
        obra_origem=obra_origem,
        editora=editora,
        escritor=escritor,
        api_key=api_key,
        modelo=modelo,
    )
    ficha_ia["obra_origem"] = obra_origem
    return ficha_ia


# =============================================================
# 4. GERAÇÃO MANUAL DE IMAGEM DE IA (UPLOAD -> 'personagens/')
# =============================================================

def gerar_imagem_personagem(
    dados_personagem: Dict[str, Any],
    estilo_visual: str = ESTILOS_IMAGEM_PERSONAGEM[0],
    api_key: Optional[str] = None,
) -> Optional[str]:
    """
    Gera um retrato editorial do personagem via Gemini (100% sob demanda)
    e faz upload em WebP para a pasta 'personagens/' do Firebase Storage.
    Retorna a URL permanente do Firebase Storage (ou data URI se storage desabilitado).
    """
    nome = str(dados_personagem.get("nome") or "").strip()
    if not nome:
        return None

    obra = str(dados_personagem.get("obra_origem") or "").strip()
    especie = str(dados_personagem.get("especie") or "").strip()
    ocupacao = str(dados_personagem.get("ocupacao") or "").strip()
    resumo = str(dados_personagem.get("resumo_biografico") or "").strip()[:350]
    direcao = _DIRECAO_ESTILO_PERSONAGEM.get(
        estilo_visual,
        _DIRECAO_ESTILO_PERSONAGEM[ESTILOS_IMAGEM_PERSONAGEM[0]],
    )

    prompt_img = (
        f"Create a single striking editorial character portrait (3:4 vertical framing) of '{nome}'"
        + (f" from the comic/graphic novel '{obra}'" if obra else "")
        + ".\n"
        + (f"Species/traits: {especie}.\n" if especie else "")
        + (f"Role/occupation: {ocupacao[:140]}.\n" if ocupacao else "")
        + (f"Character context: {resumo}\n" if resumo else "")
        + f"Visual style: {direcao}.\n"
        + "STRICT RULES: Pure visual character portraiture with expressive atmosphere. "
        + "NO text, NO letters, NO words, NO logos, NO speech bubbles, NO watermarks."
    )

    client = gemini_service.get_gemini_client(api_key=api_key)
    for mod in MODELOS_IMAGEM_PERSONAGEM:
        try:
            resp = client.models.generate_content(
                model=mod,
                contents=prompt_img,
                config=types.GenerateContentConfig(response_modalities=["IMAGE"]) if types else None,
            )
            candidates = getattr(resp, "candidates", None) or []
            if not candidates:
                continue
            content = getattr(candidates[0], "content", None)
            parts = getattr(content, "parts", None) or []
            for part in parts:
                inline = getattr(part, "inline_data", None)
                if inline and getattr(inline, "data", None):
                    raw_data = inline.data
                    img_bytes = (
                        base64.b64decode(raw_data)
                        if isinstance(raw_data, str)
                        else bytes(raw_data)
                    )
                    if storage_service.storage_habilitado():
                        url_fb = storage_service.upload_imagem(
                            img_bytes,
                            pasta="personagens",
                            nome_arquivo=nome[:40],
                            max_dim=1024,
                            quality=85,
                        )
                        if url_fb:
                            return url_fb
                    # Fallback local se Firebase Storage estiver desabilitado
                    b64_str = base64.b64encode(img_bytes).decode("ascii")
                    mime = getattr(inline, "mime_type", "image/png") or "image/png"
                    return f"data:{mime};base64,{b64_str}"
        except Exception as ex:
            print(f"[personagens_service] Aviso imagem mod={mod} nome='{nome}': {ex}")
            continue

    return None
