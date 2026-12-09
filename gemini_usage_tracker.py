"""
Rastreador automático de consumo de tokens e saldo estimado da API Gemini.

Intercepta transparentemente as chamadas de `client.models.generate_content`
criadas por `gemini_service.get_gemini_client()` e grava o `usage_metadata`
no banco de dados (Turso Cloud / SQLite), calculando o custo estimado em USD
e o saldo restante com base no crédito configurado pelo usuário.
"""

import os
import sys
from functools import wraps
from typing import Any, Dict, Tuple

import database


# Tabela de preços estimados em USD por 1 milhão de tokens (entrada, saída, cache)
_PRECOS_POR_MILHAO: Dict[str, Tuple[float, float, float]] = {
    "flash-lite": (0.10, 0.40, 0.025),
    "flash": (0.30, 2.50, 0.075),
    "pro": (1.25, 10.00, 0.3125),
}
_PRECO_POR_IMAGEM_USD = 0.0336


def _obter_preco_imagem_usd(modelo: str) -> float:
    m = str(modelo or "").lower()
    if "nano-banana-2.1" in m or "flash-lite-image" in m:
        return 0.0336
    if "3.1-flash-image" in m:
        return 0.067
    if "3-pro-image" in m:
        return 0.134
    if "2.5-flash-image" in m:
        return 0.039
    return _PRECO_POR_IMAGEM_USD

CHAVE_CREDITO_INICIAL = "gemini_credito_inicial_usd"
CHAVE_CREDITO_INICIAL_BRL = "gemini_credito_inicial_brl"
CHAVE_COTACAO_USD_BRL = "gemini_cotacao_usd_brl"
COTACAO_PADRAO_USD_BRL = float(os.getenv("USD_BRL_RATE", "5.80"))


def _obter_tarifa_modelo(modelo: str) -> Tuple[float, float, float]:
    m = str(modelo or "").lower()
    if "lite" in m:
        return _PRECOS_POR_MILHAO["flash-lite"]
    if "pro" in m and "flash" not in m:
        return _PRECOS_POR_MILHAO["pro"]
    return _PRECOS_POR_MILHAO["flash"]


def estimar_custo_usd(
    modelo: str,
    tokens_entrada: int = 0,
    tokens_saida: int = 0,
    tokens_cache: int = 0,
    tokens_pensamento: int = 0,
    imagens_geradas: int = 0,
) -> float:
    """Calcula o custo estimado em USD para uma chamada Gemini."""
    preco_in, preco_out, preco_cache = _obter_tarifa_modelo(modelo)
    t_cache = max(0, int(tokens_cache or 0))
    t_in_nao_cache = max(0, int(tokens_entrada or 0) - t_cache)
    t_out_total = max(0, int(tokens_saida or 0)) + max(0, int(tokens_pensamento or 0))

    preco_img = _obter_preco_imagem_usd(modelo)
    custo = (
        (t_in_nao_cache / 1_000_000.0) * preco_in
        + (t_cache / 1_000_000.0) * preco_cache
        + (t_out_total / 1_000_000.0) * preco_out
        + max(0, int(imagens_geradas or 0)) * preco_img
    )
    return round(custo, 6)


def _contar_imagens_na_resposta(resposta: Any) -> int:
    qtd = 0
    try:
        cands = getattr(resposta, "candidates", None) or []
        for cand in cands:
            content = getattr(cand, "content", None)
            parts = getattr(content, "parts", None) or []
            for part in parts:
                inline = getattr(part, "inline_data", None)
                if inline and getattr(inline, "data", None):
                    mime = str(getattr(inline, "mime_type", "") or "").lower()
                    if not mime or mime.startswith("image/"):
                        qtd += 1
    except Exception:
        pass
    return qtd


def _rastreamento_ativo() -> bool:
    if os.getenv("DISABLE_GEMINI_USAGE_TRACKING", "").strip().lower() in ("1", "true", "yes"):
        return False
    # Evita poluir o banco real durante a execução de testes unitários
    if "unittest" in sys.modules and os.getenv("FORCE_GEMINI_USAGE_TRACKING", "") != "1":
        return False
    return True


def registrar_resposta_gemini(modelo: str, resposta: Any, db_path: str = database.DB_DEFAULT_PATH) -> None:
    """Extrai usage_metadata de uma resposta do SDK google-genai e persiste no banco."""
    if resposta is None:
        return
    try:
        um = getattr(resposta, "usage_metadata", None)
        t_in = int(getattr(um, "prompt_token_count", 0) or 0) if um else 0
        t_out = int(getattr(um, "candidates_token_count", 0) or 0) if um else 0
        t_cache = int(getattr(um, "cached_content_token_count", 0) or 0) if um else 0
        t_think = int(getattr(um, "thoughts_token_count", 0) or 0) if um else 0
        imgs = _contar_imagens_na_resposta(resposta)

        if t_in == 0 and t_out == 0 and t_think == 0 and imgs == 0:
            return

        custo = estimar_custo_usd(
            modelo=modelo,
            tokens_entrada=t_in,
            tokens_saida=t_out,
            tokens_cache=t_cache,
            tokens_pensamento=t_think,
            imagens_geradas=imgs,
        )
        database.registrar_uso_gemini(
            modelo=str(modelo or ""),
            tokens_entrada=t_in,
            tokens_saida=t_out,
            tokens_cache=t_cache,
            tokens_pensamento=t_think,
            imagens_geradas=imgs,
            custo_estimado_usd=custo,
            db_path=db_path,
        )
    except Exception as exc:
        print(f"[gemini_usage_tracker] Aviso ao registrar uso: {exc}")


def envolver_cliente_gemini(client: Any) -> Any:
    """Envolve `client.models.generate_content` para registrar uso automaticamente."""
    if client is None or not hasattr(client, "models"):
        return client
    models_obj = client.models
    if getattr(models_obj, "_hq_usage_wrapped", False):
        return client

    original_gc = getattr(models_obj, "generate_content", None)
    if not callable(original_gc):
        return client

    @wraps(original_gc)
    def _generate_content_tracked(*args, **kwargs):
        resp = original_gc(*args, **kwargs)
        if _rastreamento_ativo():
            modelo_usado = kwargs.get("model") or (args[0] if args else "")
            registrar_resposta_gemini(str(modelo_usado), resp)
        return resp

    try:
        models_obj.generate_content = _generate_content_tracked
        models_obj._hq_usage_wrapped = True
    except Exception:
        pass
    return client


def obter_credito_inicial_usd(db_path: str = database.DB_DEFAULT_PATH) -> float:
    raw = database.obter_configuracao(CHAVE_CREDITO_INICIAL, "0.0", db_path=db_path)
    try:
        return max(0.0, float(str(raw).replace(",", ".").strip() or 0.0))
    except Exception:
        return 0.0


def definir_credito_inicial_usd(valor_usd: float, db_path: str = database.DB_DEFAULT_PATH) -> bool:
    val = max(0.0, float(valor_usd or 0.0))
    return database.definir_configuracao(CHAVE_CREDITO_INICIAL, f"{val:.4f}", db_path=db_path)


def obter_cotacao_usd_brl(db_path: str = database.DB_DEFAULT_PATH) -> float:
    raw = database.obter_configuracao(CHAVE_COTACAO_USD_BRL, str(COTACAO_PADRAO_USD_BRL), db_path=db_path)
    try:
        val = float(str(raw).replace(",", ".").strip() or COTACAO_PADRAO_USD_BRL)
        return val if val > 0 else COTACAO_PADRAO_USD_BRL
    except Exception:
        return COTACAO_PADRAO_USD_BRL


def definir_cotacao_usd_brl(cotacao: float, db_path: str = database.DB_DEFAULT_PATH) -> bool:
    val = float(cotacao or COTACAO_PADRAO_USD_BRL)
    if val <= 0:
        val = COTACAO_PADRAO_USD_BRL
    return database.definir_configuracao(CHAVE_COTACAO_USD_BRL, f"{val:.4f}", db_path=db_path)


def obter_credito_inicial_brl(db_path: str = database.DB_DEFAULT_PATH) -> float:
    raw = database.obter_configuracao(CHAVE_CREDITO_INICIAL_BRL, "", db_path=db_path)
    if str(raw or "").strip():
        try:
            return max(0.0, float(str(raw).replace(",", ".").strip()))
        except Exception:
            return 0.0
    # Compatibilidade: se havia valor antigo em USD, converte para BRL
    usd_antigo = obter_credito_inicial_usd(db_path=db_path)
    if usd_antigo > 0:
        return round(usd_antigo * obter_cotacao_usd_brl(db_path=db_path), 2)
    return 0.0


def definir_credito_inicial_brl(valor_brl: float, db_path: str = database.DB_DEFAULT_PATH) -> bool:
    val = max(0.0, float(valor_brl or 0.0))
    return database.definir_configuracao(CHAVE_CREDITO_INICIAL_BRL, f"{val:.2f}", db_path=db_path)


def formatar_brl(valor: float, casas: int = 2) -> str:
    txt = f"{float(valor or 0.0):,.{casas}f}"
    txt = txt.replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {txt}"


def obter_painel_creditos(db_path: str = database.DB_DEFAULT_PATH) -> Dict[str, Any]:
    """Retorna métricas consolidadas (em R$ e US$) para exibição na sidebar."""
    resumo = database.obter_resumo_uso_gemini(db_path=db_path)
    cotacao = obter_cotacao_usd_brl(db_path=db_path)
    credito_inicial_brl = obter_credito_inicial_brl(db_path=db_path)
    gasto_total_usd = resumo["custo_total_usd"]
    gasto_total_brl = gasto_total_usd * cotacao
    gasto_mes_brl = resumo["custo_mes_usd"] * cotacao
    saldo_restante_brl = max(0.0, credito_inicial_brl - gasto_total_brl) if credito_inicial_brl > 0 else 0.0
    pct_usado = min(100.0, (gasto_total_brl / credito_inicial_brl) * 100.0) if credito_inicial_brl > 0 else 0.0

    credito_inicial_usd = credito_inicial_brl / cotacao if cotacao > 0 else 0.0
    saldo_restante_usd = max(0.0, credito_inicial_usd - gasto_total_usd) if credito_inicial_usd > 0 else 0.0

    return {
        **resumo,
        "cotacao_usd_brl": cotacao,
        "credito_inicial_usd": credito_inicial_usd,
        "saldo_restante_usd": saldo_restante_usd,
        "credito_inicial_brl": credito_inicial_brl,
        "gasto_total_brl": gasto_total_brl,
        "gasto_mes_brl": gasto_mes_brl,
        "saldo_restante_brl": saldo_restante_brl,
        "pct_usado": pct_usado,
    }
