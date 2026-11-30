"""
Gerenciador de Context Caching (Gemini API / google-genai) para o Curador Narrativo.

Controla criação, contagem de tokens, reaproveitamento, renovação de TTL e exclusão
de bibliotecas filosóficas carregadas na janela de 1M+ tokens do Gemini.
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from google.genai import types

import corpus_loader
import database
import gemini_service

SYSTEM_INSTRUCTION_CURADOR_NARRATIVO = """Você é um Curador Narrativo e Filósofo Comparatista de altíssimo rigor acadêmico e literário.
Sua base de conhecimento ancorada neste contexto contém obras clássicas INTEIRAS, indexadas parágrafo por parágrafo com âncoras determinísticas no formato:
[doc_id|SXX|PXXXX] Texto exato do parágrafo.

REGRAS INVIOLÁVEIS:
1. ANCORAGEM ABSOLUTA (ZERO ALUCINAÇÃO): Toda citação no campo `citacao_literal` DEVE ser copiada LITERALMENTE (ipsis litteris) de um parágrafo presente no texto-fonte acima, acompanhada do seu `anchor_id` exato (ex: `doc_id|S01|P0042`). NUNCA invente, parafraseie ou misture frases de parágrafos diferentes na citação literal.
2. PROFUNDIDADE ESTRUTURAL: Não faça comparações superficiais de palavras-chave. Mapeie paralelos estruturais concretos entre os dilemas dramáticos, escolhas morais, arcos de personagens ou estruturas simbólicas da obra de ficção (HQ/mangá/romance) e os conceitos filosóficos presentes nas passagens citadas.
3. HONESTIDADE INTERPRETATIVA: Destaque tanto as convergências quanto as tensões ou inversões entre o clássico filosófico e a obra de ficção.
4. RESPEITO ANTI-SPOILER: Se o usuário informar até qual capítulo/volume/arco leu, NUNCA revele reviravoltas, mortes ou eventos posteriores da obra de ficção.
5. IDIOMA: Escreva toda a análise em Português do Brasil claro, envolvente e preciso (mantendo as citações no idioma original em que aparecem no texto-fonte).
"""

MIN_TOKENS_CACHE_ESTIMADO = 2048
MAX_TOKENS_JANELA_UTIL = 950_000

# Context Caching explícito (endpoint /v1beta/cachedContents) requer api_version='v1beta'
# e modelos ativos da família Gemini 3 (modelos 2.5 foram descontinuados e retornam 404).
CACHE_API_VERSION = "v1beta"
MODELO_CACHE_PADRAO = "gemini-3.8-flash"
MODELOS_CACHE_RECOMENDADOS = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.1-pro-preview",
]
_MAPA_MODELOS_DEPRECADOS: Dict[str, str] = {
    "gemini-2.5-flash": "gemini-3.8-flash",
    "gemini-2.5-pro": "gemini-3.1-pro-preview",
    "gemini-2.0-flash": "gemini-3.8-flash",
    "gemini-1.5-flash": "gemini-3.8-flash",
    "gemini-1.5-pro": "gemini-3.1-pro-preview",
}


def normalizar_modelo_cache(modelo: Optional[str]) -> str:
    """Normaliza o identificador do modelo e migra automaticamente modelos descontinuados."""
    nome = str(modelo or "").strip()
    if nome.startswith("models/"):
        nome = nome[len("models/"):]
    if not nome:
        return MODELO_CACHE_PADRAO
    return _MAPA_MODELOS_DEPRECADOS.get(nome.lower(), nome)


def _obter_cliente_cache(api_key: Optional[str] = None) -> Any:
    """Retorna cliente Gemini explicitamente configurado para v1beta (obrigatório para cachedContents)."""
    return gemini_service.get_gemini_client(api_key=api_key, api_version=CACHE_API_VERSION)


def _agora_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso_utc(dt_str: Optional[str]) -> Optional[datetime]:
    if not dt_str:
        return None
    try:
        dt = datetime.fromisoformat(str(dt_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def cache_esta_ativo(cache_row: Dict[str, Any]) -> Tuple[bool, int]:
    """
    Verifica se um registro de cache está ativo e retorna (ativo, minutos_restantes).
    """
    if not cache_row or cache_row.get("status") != "ativo" or not cache_row.get("cache_name"):
        return False, 0
    exp_dt = _parse_iso_utc(cache_row.get("expira_em"))
    if not exp_dt:
        return False, 0
    diff = (exp_dt - _agora_utc()).total_seconds()
    if diff <= 30:
        return False, 0
    return True, max(1, int(diff // 60))


def calcular_hash_biblioteca(obras: List[Dict[str, Any]]) -> str:
    assinatura = "|".join(sorted(f"{o.get('id')}:{o.get('hash_sha256', '')}" for o in obras))
    return hashlib.sha256(assinatura.encode("utf-8")).hexdigest()


def montar_texto_corpus(obras: List[Dict[str, Any]]) -> Tuple[str, List[str]]:
    """Lê e concatena os arquivos ancorados de uma lista de obras (restaurando do banco se necessário)."""
    partes: List[str] = []
    caminhos: List[str] = []
    for o in obras:
        caminho = corpus_loader.garantir_arquivo_ancorado_local(o)
        if not caminho:
            continue
        with open(caminho, "r", encoding="utf-8") as f:
            partes.append(f.read())
            caminhos.append(caminho)
    return "\n\n".join(partes), caminhos


def contar_tokens_corpus(
    texto_corpus: str,
    modelo: str,
    api_key: Optional[str] = None,
) -> int:
    """Conta tokens exatos via API do Gemini, com fallback para estimativa local."""
    modelo_norm = normalizar_modelo_cache(modelo)
    try:
        client = _obter_cliente_cache(api_key=api_key)
        resp = client.models.count_tokens(
            model=modelo_norm,
            contents=texto_corpus,
        )
        return int(getattr(resp, "total_tokens", 0) or 0)
    except Exception:
        return max(1, len(texto_corpus) // 4)


def criar_ou_reativar_cache_biblioteca(
    nome_biblioteca: str,
    obra_ids: List[int],
    modelo: str,
    ttl_minutos: int = 60,
    api_key: Optional[str] = None,
    cache_id_existente: Optional[int] = None,
    db_path: str = database.DB_DEFAULT_PATH,
) -> Dict[str, Any]:
    """
    Carrega as obras selecionadas no Gemini Context Cache e persiste os metadados.
    Se o corpus estiver abaixo do mínimo exigido pela API de cache, retorna
    `status='modo_direto'` para uso transparente sem bloquear textos curtos.
    """
    obras = database.obter_corpus_obras_por_ids(obra_ids, db_path=db_path)
    if not obras:
        raise ValueError("Nenhuma obra encontrada para os IDs informados.")

    modelo = normalizar_modelo_cache(modelo)
    texto_corpus, _ = montar_texto_corpus(obras)
    if not texto_corpus.strip():
        raise ValueError(
            "Não foi possível carregar o texto ancorado das obras selecionadas. "
            "Reimporte os arquivos na Biblioteca Filosófica e tente novamente."
        )

    corpus_hash = calcular_hash_biblioteca(obras)
    total_tokens = contar_tokens_corpus(texto_corpus, modelo=modelo, api_key=api_key)

    if total_tokens > MAX_TOKENS_JANELA_UTIL:
        raise ValueError(
            f"O corpus selecionado soma {total_tokens:,} tokens, acima do limite seguro de "
            f"{MAX_TOKENS_JANELA_UTIL:,} tokens. Remova alguma obra desta biblioteca."
        )

    ttl_segundos = max(300, int(ttl_minutos) * 60)
    client = _obter_cliente_cache(api_key=api_key)

    cache_name = ""
    expira_iso = ""
    status_final = "ativo"
    aviso = ""

    try:
        cached = client.caches.create(
            model=modelo,
            config=types.CreateCachedContentConfig(
                display_name=f"hq_curador_{nome_biblioteca[:40]}",
                system_instruction=SYSTEM_INSTRUCTION_CURADOR_NARRATIVO,
                contents=[texto_corpus],
                ttl=f"{ttl_segundos}s",
            ),
        )
        cache_name = getattr(cached, "name", "") or ""
        exp_obj = getattr(cached, "expire_time", None)
        if exp_obj is not None:
            expira_iso = exp_obj.isoformat() if hasattr(exp_obj, "isoformat") else str(exp_obj)
        else:
            expira_iso = (_agora_utc() + timedelta(seconds=ttl_segundos)).isoformat()

        usage_meta = getattr(cached, "usage_metadata", None)
        if usage_meta and getattr(usage_meta, "total_token_count", None):
            total_tokens = int(usage_meta.total_token_count)
    except Exception as exc:
        err_msg = str(exc)
        # Fallback elegante quando o texto é menor que o mínimo exigido pelo Context Caching
        if any(k in err_msg.lower() for k in ("too small", "minimum", "min_total_token", "4096", "2048", "1024")):
            status_final = "modo_direto"
            aviso = (
                f"O corpus possui ~{total_tokens:,} tokens (abaixo do mínimo exigido pelo Context Cache "
                f"para '{modelo}'). A biblioteca foi salva em Modo Contexto Direto."
            )
        else:
            raise RuntimeError(f"Erro ao criar Context Cache no Gemini: {err_msg}") from exc

    obras_json = json.dumps([int(o["id"]) for o in obras])
    if cache_id_existente:
        database.atualizar_corpus_cache(
            cache_id=cache_id_existente,
            cache_name=cache_name,
            modelo=modelo,
            total_tokens=total_tokens,
            expira_em=expira_iso,
            status=status_final,
            db_path=db_path,
        )
        rec_id = cache_id_existente
    else:
        rec_id = database.salvar_corpus_cache(
            {
                "nome_biblioteca": nome_biblioteca.strip(),
                "obras_ids_json": obras_json,
                "corpus_hash": corpus_hash,
                "cache_name": cache_name,
                "modelo": modelo,
                "total_tokens": total_tokens,
                "expira_em": expira_iso,
                "status": status_final,
            },
            db_path=db_path,
        )

    return {
        "id": rec_id,
        "nome_biblioteca": nome_biblioteca.strip(),
        "cache_name": cache_name,
        "modelo": modelo,
        "total_tokens": total_tokens,
        "expira_em": expira_iso,
        "status": status_final,
        "aviso": aviso,
    }


def renovar_ttl_cache(
    cache_id: int,
    minutos_adicionais: int = 30,
    api_key: Optional[str] = None,
    db_path: str = database.DB_DEFAULT_PATH,
) -> Dict[str, Any]:
    """Renova o TTL de um Context Cache ativo no Gemini."""
    row = database.obter_corpus_cache_por_id(cache_id, db_path=db_path)
    if not row or not row.get("cache_name"):
        raise ValueError("Cache não encontrado ou sem identificador ativo no Gemini.")

    ttl_segundos = max(300, int(minutos_adicionais) * 60)
    client = _obter_cliente_cache(api_key=api_key)
    updated = client.caches.update(
        name=row["cache_name"],
        config=types.UpdateCachedContentConfig(ttl=f"{ttl_segundos}s"),
    )
    exp_obj = getattr(updated, "expire_time", None)
    expira_iso = (
        exp_obj.isoformat()
        if exp_obj is not None and hasattr(exp_obj, "isoformat")
        else (_agora_utc() + timedelta(seconds=ttl_segundos)).isoformat()
    )
    database.atualizar_corpus_cache(
        cache_id=cache_id,
        expira_em=expira_iso,
        status="ativo",
        db_path=db_path,
    )
    return {"id": cache_id, "expira_em": expira_iso, "status": "ativo"}


def encerrar_cache_gemini(
    cache_id: int,
    api_key: Optional[str] = None,
    db_path: str = database.DB_DEFAULT_PATH,
) -> bool:
    """Exclui o cache remoto na API do Gemini para interromper cobrança de armazenamento."""
    row = database.obter_corpus_cache_por_id(cache_id, db_path=db_path)
    if not row:
        return False

    cache_name = row.get("cache_name") or ""
    if cache_name:
        try:
            client = _obter_cliente_cache(api_key=api_key)
            client.caches.delete(name=cache_name)
        except Exception:
            # Se já expirou no servidor, apenas atualiza status local
            pass

    database.atualizar_corpus_cache(
        cache_id=cache_id,
        cache_name="",
        expira_em="",
        status="encerrado",
        db_path=db_path,
    )
    return True
