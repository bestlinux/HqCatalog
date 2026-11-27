"""
Módulo de Ingestão e Indexação Canônica de Obras-Fonte (EPUB, PDF, TXT, MD)
para o Curador Narrativo com Gemini Context Caching.

Converte livros inteiros em texto limpo com âncoras determinísticas por seção e parágrafo:
    [doc_slug|S01|P0001] Texto do parágrafo...
Isso permite rastreabilidade exata e verificação programática anti-alucinação.
"""

import base64
import gzip
import hashlib
import os
import re
import tempfile
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

CORPUS_STORAGE_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "corpus_cache_textos"
)

_PADRAO_CAPITULO = re.compile(
    r"^(?:"
    r"cap[íi]tulo\b.*|"
    r"chapter\b.*|"
    r"livro\s+[ivxlcdm\d]+.*|"
    r"book\s+[ivxlcdm\d]+.*|"
    r"parte\s+[ivxlcdm\d]+.*|"
    r"part\s+[ivxlcdm\d]+.*|"
    r"pr[óo]logo\b.*|"
    r"ep[íi]logo\b.*|"
    r"introdu[çc][ãa]o\b.*|"
    r"pref[áa]cio\b.*|"
    r"se[çc][ãa]o\s+\d+.*|"
    r"#{1,4}\s+.+"
    r")$",
    re.IGNORECASE,
)

_PADRAO_ANCORA = re.compile(r"^\[([a-z0-9_]+\|S\d+\|P\d+)\]\s*(.*)$")
_PADRAO_SECAO_HEADER = re.compile(r"^---\s*SEÇÃO\s+(S\d+):\s*(.*?)\s*---$")
_PADRAO_OBRA_HEADER = re.compile(
    r"^===\s*OBRA:\s*(.*?)\s*\|\s*AUTOR:\s*(.*?)\s*\|\s*DOC_ID:\s*([a-z0-9_]+)\s*===$"
)


def slugify(texto: str, max_len: int = 36) -> str:
    """Converte um título em identificador ASCII seguro para âncoras."""
    if not texto:
        return "obra"
    norm = unicodedata.normalize("NFKD", str(texto))
    ascii_str = norm.encode("ASCII", "ignore").decode("ASCII").lower()
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_str).strip("_")
    if not slug:
        slug = "obra"
    return slug[:max_len].rstrip("_") or "obra"


def calcular_hash_bytes(conteudo: bytes) -> str:
    """Calcula SHA-256 de um conteúdo binário."""
    return hashlib.sha256(conteudo).hexdigest()


def estimar_tokens_local(texto: str) -> int:
    """Estimativa rápida de tokens (~4 caracteres por token em PT/EN)."""
    if not texto:
        return 0
    return max(1, len(texto) // 4)


def _limpar_paragrafo(p: str) -> str:
    """Normaliza espaços internos mantendo pontuação intacta."""
    if not p:
        return ""
    p = p.replace("\r\n", "\n").replace("\r", "\n")
    # Junta hifenizações de quebra de linha comuns em PDFs
    p = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", p)
    p = re.sub(r"\s+", " ", p).strip()
    return p


def _decodificar_texto(conteudo_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return conteudo_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return conteudo_bytes.decode("utf-8", errors="replace")


def extrair_secoes_txt(
    conteudo_bytes: bytes, titulo_padrao: str = "Texto Completo"
) -> List[Tuple[str, List[str]]]:
    """Extrai seções e parágrafos de arquivos .txt ou .md."""
    texto = _decodificar_texto(conteudo_bytes).replace("\r\n", "\n").replace("\r", "\n")
    blocos = re.split(r"\n\s*\n+", texto)

    secoes: List[Tuple[str, List[str]]] = []
    secao_atual = titulo_padrao
    paragrafos_atuais: List[str] = []

    for bloco in blocos:
        linhas = [ln.strip() for ln in bloco.split("\n") if ln.strip()]
        if not linhas:
            continue

        primeira = linhas[0]
        if len(linhas) == 1 and len(primeira) <= 120 and _PADRAO_CAPITULO.match(primeira):
            if paragrafos_atuais:
                secoes.append((secao_atual, paragrafos_atuais))
                paragrafos_atuais = []
            secao_atual = primeira.lstrip("#").strip()
            continue

        # Se a primeira linha for título de capítulo seguido de texto no mesmo bloco
        if len(linhas) > 1 and len(primeira) <= 100 and _PADRAO_CAPITULO.match(primeira):
            if paragrafos_atuais:
                secoes.append((secao_atual, paragrafos_atuais))
                paragrafos_atuais = []
            secao_atual = primeira.lstrip("#").strip()
            resto = _limpar_paragrafo(" ".join(linhas[1:]))
            if len(resto) >= 15:
                paragrafos_atuais.append(resto)
            continue

        par = _limpar_paragrafo(" ".join(linhas))
        if len(par) >= 15:
            paragrafos_atuais.append(par)

    if paragrafos_atuais:
        secoes.append((secao_atual, paragrafos_atuais))

    if not secoes:
        # Fallback: se texto inteiro não tiver linhas em branco, quebra por linha
        linhas_fallback = [_limpar_paragrafo(ln) for ln in texto.split("\n") if len(_limpar_paragrafo(ln)) >= 15]
        if linhas_fallback:
            secoes.append((titulo_padrao, linhas_fallback))

    return secoes


def extrair_secoes_epub(
    conteudo_bytes: bytes, titulo_padrao: str = "Capítulo"
) -> List[Tuple[str, List[str]]]:
    """Extrai capítulos e parágrafos de um arquivo .epub."""
    try:
        import ebooklib
        from ebooklib import epub
        from bs4 import BeautifulSoup
    except ImportError as exc:
        raise RuntimeError(
            "Dependências 'ebooklib' e 'beautifulsoup4' são necessárias para ler arquivos EPUB."
        ) from exc

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".epub", delete=False) as tmp:
            tmp.write(conteudo_bytes)
            tmp_path = tmp.name

        book = epub.read_epub(tmp_path, options={"ignore_ncx": True})
        secoes: List[Tuple[str, List[str]]] = []

        # Segue a ordem do spine quando disponível
        spine_ids = [item_id for item_id, _ in (book.spine or [])]
        itens_ordenados = []
        vistos = set()
        for item_id in spine_ids:
            item = book.get_item_with_id(item_id)
            if item is not None and item.get_type() == ebooklib.ITEM_DOCUMENT:
                itens_ordenados.append(item)
                vistos.add(item.get_id())

        for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
            if item.get_id() not in vistos:
                itens_ordenados.append(item)

        idx_cap = 1
        for item in itens_ordenados:
            raw_html = item.get_content()
            soup = BeautifulSoup(raw_html, "html.parser")
            for tag_rm in soup(["script", "style", "nav"]):
                tag_rm.decompose()

            heading_tag = soup.find(["h1", "h2", "h3"])
            nome_sec = (
                _limpar_paragrafo(heading_tag.get_text(" ", strip=True))
                if heading_tag
                else f"{titulo_padrao} {idx_cap}"
            )
            if not nome_sec:
                nome_sec = f"{titulo_padrao} {idx_cap}"

            paragrafos: List[str] = []
            tags_texto = soup.find_all(["p", "blockquote", "li"])
            if tags_texto:
                for tag in tags_texto:
                    txt = _limpar_paragrafo(tag.get_text(" ", strip=True))
                    if len(txt) >= 20:
                        paragrafos.append(txt)
            else:
                txt_full = soup.get_text("\n", strip=True)
                for bloco in re.split(r"\n+", txt_full):
                    txt = _limpar_paragrafo(bloco)
                    if len(txt) >= 20:
                        paragrafos.append(txt)

            if paragrafos:
                secoes.append((nome_sec[:120], paragrafos))
                idx_cap += 1

        return secoes
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def extrair_secoes_pdf(
    conteudo_bytes: bytes, titulo_padrao: str = "Páginas"
) -> List[Tuple[str, List[str]]]:
    """Extrai texto estruturado de um PDF usando PyMuPDF (fitz)."""
    try:
        import pymupdf
    except ImportError as exc:
        raise RuntimeError(
            "Dependência 'pymupdf' é necessária para ler arquivos PDF."
        ) from exc

    doc = pymupdf.open(stream=conteudo_bytes, filetype="pdf")
    try:
        toc = doc.get_toc() or []
        # Mapeia número de página (1-based) para título do capítulo no sumário
        mapa_toc: Dict[int, str] = {}
        for entry in toc:
            if len(entry) >= 3:
                level, title_toc, page_num = entry[0], str(entry[1]).strip(), int(entry[2])
                if level <= 2 and title_toc and page_num not in mapa_toc:
                    mapa_toc[page_num] = title_toc[:120]

        secoes: List[Tuple[str, List[str]]] = []
        secao_atual = mapa_toc.get(1, f"{titulo_padrao} 1")
        paragrafos_atuais: List[str] = []
        bloco_paginas_tamanho = 15

        for idx_pag in range(len(doc)):
            num_pag = idx_pag + 1
            if num_pag in mapa_toc:
                if paragrafos_atuais:
                    secoes.append((secao_atual, paragrafos_atuais))
                    paragrafos_atuais = []
                secao_atual = f"{mapa_toc[num_pag]} (p. {num_pag})"
            elif not mapa_toc and idx_pag > 0 and idx_pag % bloco_paginas_tamanho == 0:
                if paragrafos_atuais:
                    secoes.append((secao_atual, paragrafos_atuais))
                    paragrafos_atuais = []
                fim_bloco = min(len(doc), num_pag + bloco_paginas_tamanho - 1)
                secao_atual = f"{titulo_padrao} {num_pag}–{fim_bloco}"

            page = doc[idx_pag]
            blocks = page.get_text("blocks") or []
            # Ordena por posição vertical e horizontal
            blocks.sort(key=lambda b: (round(b[1], 1), round(b[0], 1)))

            for blk in blocks:
                if len(blk) < 5:
                    continue
                raw_txt = str(blk[4] or "").strip()
                if not raw_txt:
                    continue
                # Ignora números de página isolados
                if re.fullmatch(r"[\d\s\-–—/]+", raw_txt):
                    continue

                limpo = _limpar_paragrafo(raw_txt)
                if len(limpo) < 20:
                    continue

                # Detecta cabeçalho de capítulo se não houver TOC
                if not mapa_toc and len(limpo) <= 90 and _PADRAO_CAPITULO.match(limpo):
                    if paragrafos_atuais:
                        secoes.append((secao_atual, paragrafos_atuais))
                        paragrafos_atuais = []
                    secao_atual = f"{limpo} (p. {num_pag})"
                    continue

                paragrafos_atuais.append(limpo)

        if paragrafos_atuais:
            secoes.append((secao_atual, paragrafos_atuais))

        return secoes
    finally:
        doc.close()


def gerar_texto_ancorado(
    slug: str,
    titulo: str,
    autor: str,
    secoes: List[Tuple[str, List[str]]],
) -> Tuple[str, int]:
    """
    Gera o texto completo com cabeçalho da obra, seções e âncoras determinísticas:
        [slug|S01|P0001] Texto do parágrafo...
    Retorna (texto_ancorado, total_paragrafos).
    """
    linhas: List[str] = [
        f"=== OBRA: {titulo.strip()} | AUTOR: {autor.strip() or 'Não informado'} | DOC_ID: {slug} ==="
    ]
    p_counter = 0

    for idx_sec, (nome_secao, paragrafos) in enumerate(secoes, start=1):
        sec_id = f"S{idx_sec:02d}"
        linhas.append(f"--- SEÇÃO {sec_id}: {nome_secao} ---")
        for par in paragrafos:
            p_counter += 1
            anchor_id = f"{slug}|{sec_id}|P{p_counter:04d}"
            linhas.append(f"[{anchor_id}] {par}")

    return "\n".join(linhas) + "\n", p_counter


def carregar_indice_ancoras(
    caminhos_arquivos: List[str],
) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """
    Carrega um ou mais arquivos ancorados para memória e constrói um índice O(1)
    de âncoras + lista ordenada para recuperar contexto (parágrafo anterior/próximo).
    """
    indice: Dict[str, Dict[str, Any]] = {}
    ordem_ids: List[str] = []

    for caminho in caminhos_arquivos:
        if not caminho or not os.path.exists(caminho):
            continue
        with open(caminho, "r", encoding="utf-8") as f:
            obra_atual = ""
            autor_atual = ""
            secao_atual = ""
            for linha in f:
                linha_s = linha.strip()
                if not linha_s:
                    continue
                m_obra = _PADRAO_OBRA_HEADER.match(linha_s)
                if m_obra:
                    obra_atual = m_obra.group(1).strip()
                    autor_atual = m_obra.group(2).strip()
                    continue
                m_sec = _PADRAO_SECAO_HEADER.match(linha_s)
                if m_sec:
                    secao_atual = m_sec.group(2).strip()
                    continue
                m_anc = _PADRAO_ANCORA.match(linha_s)
                if m_anc:
                    anc_id = m_anc.group(1)
                    texto_p = m_anc.group(2).strip()
                    pos = len(ordem_ids)
                    ordem_ids.append(anc_id)
                    indice[anc_id] = {
                        "anchor_id": anc_id,
                        "texto": texto_p,
                        "secao": secao_atual,
                        "obra": obra_atual,
                        "autor": autor_atual,
                        "ordem": pos,
                    }

    return indice, ordem_ids


def processar_arquivo_corpus(
    nome_arquivo: str,
    conteudo_bytes: bytes,
    titulo: Optional[str] = None,
    autor: str = "Não informado",
    storage_dir: str = CORPUS_STORAGE_DIR,
) -> Dict[str, Any]:
    """
    Processa um arquivo (.epub, .pdf, .txt, .md), gera a versão ancorada no disco
    e retorna os metadados prontos para persistência no banco.
    """
    if not conteudo_bytes:
        raise ValueError("Arquivo vazio.")

    ext = os.path.splitext(nome_arquivo or "")[1].lower().lstrip(".")
    base_name = os.path.splitext(os.path.basename(nome_arquivo or "obra"))[0]
    titulo_final = (titulo or "").strip() or base_name.replace("_", " ").replace("-", " ").strip()
    autor_final = (autor or "").strip() or "Não informado"

    if ext == "epub":
        secoes = extrair_secoes_epub(conteudo_bytes, titulo_padrao=titulo_final)
    elif ext == "pdf":
        secoes = extrair_secoes_pdf(conteudo_bytes, titulo_padrao="Páginas")
    elif ext in ("txt", "md", "markdown"):
        secoes = extrair_secoes_txt(conteudo_bytes, titulo_padrao=titulo_final)
    else:
        raise ValueError(f"Formato '.{ext}' não suportado. Use EPUB, PDF, TXT ou MD.")

    if not secoes:
        raise ValueError(
            "Não foi possível extrair texto legível deste arquivo. "
            "Se for um PDF escaneado (imagem), converta-o com OCR antes de enviar."
        )

    hash_sha = calcular_hash_bytes(conteudo_bytes)
    slug_base = slugify(titulo_final, max_len=28)
    slug = f"{slug_base}_{hash_sha[:6]}"

    texto_ancorado, total_paragrafos = gerar_texto_ancorado(
        slug=slug,
        titulo=titulo_final,
        autor=autor_final,
        secoes=secoes,
    )

    os.makedirs(storage_dir, exist_ok=True)
    caminho_saida = os.path.join(storage_dir, f"{slug}.txt")
    with open(caminho_saida, "w", encoding="utf-8") as f_out:
        f_out.write(texto_ancorado)

    texto_gz_b64 = base64.b64encode(gzip.compress(texto_ancorado.encode("utf-8"), compresslevel=6)).decode("ascii")

    tokens_est = estimar_tokens_local(texto_ancorado)
    return {
        "slug": slug,
        "titulo": titulo_final,
        "autor": autor_final,
        "formato": ext.upper(),
        "arquivo_origem": os.path.basename(nome_arquivo or ""),
        "caminho_texto_ancorado": caminho_saida,
        "texto_ancorado_b64": texto_gz_b64,
        "hash_sha256": hash_sha,
        "total_paragrafos": total_paragrafos,
        "total_secoes": len(secoes),
        "total_caracteres": len(texto_ancorado),
        "tokens_estimados": tokens_est,
        "preview": texto_ancorado[:600],
    }


def garantir_arquivo_ancorado_local(
    obra: Dict[str, Any],
    storage_dir: str = CORPUS_STORAGE_DIR,
) -> str:
    """
    Garante que o arquivo de texto ancorado da obra exista no disco local.
    Se não existir (ex.: ambiente em nuvem/container efêmero), restaura automaticamente
    a partir de `texto_ancorado_b64` salvo no banco (Turso/SQLite).
    """
    caminho = (obra.get("caminho_texto_ancorado") or "").strip()
    if caminho and os.path.exists(caminho):
        return caminho

    slug = obra.get("slug") or f"obra_{obra.get('id', 'x')}"
    os.makedirs(storage_dir, exist_ok=True)
    caminho_local = os.path.join(storage_dir, f"{slug}.txt")
    if os.path.exists(caminho_local):
        return caminho_local

    b64_gz = (obra.get("texto_ancorado_b64") or "").strip()
    if b64_gz:
        texto_bytes = gzip.decompress(base64.b64decode(b64_gz))
        with open(caminho_local, "wb") as f_out:
            f_out.write(texto_bytes)
        return caminho_local

    return caminho
