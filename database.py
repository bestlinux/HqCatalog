"""
Módulo de Gerenciamento do Banco de Dados para o Inventário de HQs.
Suporta de forma híbrida e transparente:
  1. Turso Cloud (SQLite distribuído na nuvem com libsql-client) quando TURSO_DATABASE_URL e TURSO_AUTH_TOKEN estiverem configurados.
  2. SQLite Local (hqs_inventario.db) como fallback automático para desenvolvimento local.
"""

import os
import shutil
import sqlite3
from datetime import datetime
from typing import List, Dict, Any, Optional, Tuple

try:
    import pandas as pd
except ImportError:
    pd = None

try:
    import libsql_client
except ImportError:
    libsql_client = None

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import jev_engine

DB_DEFAULT_PATH = os.getenv("DB_PATH", "hqs_inventario.db")
DB_FILE = DB_DEFAULT_PATH

try:
    import storage_service
except ImportError:
    storage_service = None


def _normalizar_capa_para_persistencia(
    capa: str,
    db_path: str = DB_DEFAULT_PATH,
    prefixo: str = "",
) -> str:
    """
    Se a capa for Base64 (data:image/...) e estivermos gravando no banco principal
    com Firebase Storage habilitado, envia a imagem para o bucket e retorna a URL.
    Em bancos temporários de teste (db_path != DB_DEFAULT_PATH), mantém o valor original.
    """
    capa_limpa = (capa or "").strip()
    if not capa_limpa or not capa_limpa.startswith("data:image"):
        return capa_limpa
    if db_path != DB_DEFAULT_PATH:
        return capa_limpa
    if storage_service is None or not storage_service.storage_habilitado():
        return capa_limpa
    return storage_service.garantir_url_imagem(
        capa_limpa,
        pasta="capas",
        prefixo_nome=prefixo,
    )


def get_turso_credentials(ignorar_flag_local: bool = False) -> tuple[Optional[str], Optional[str]]:
    """Recupera as credenciais do Turso do ambiente ou dos secrets do Streamlit."""
    if not ignorar_flag_local and os.getenv("USE_LOCAL_DB", "").lower() in ("true", "1", "yes"):
        return None, None

    url = os.getenv("TURSO_DATABASE_URL") or os.getenv("TURSO_DB_URL")
    token = os.getenv("TURSO_AUTH_TOKEN") or os.getenv("TURSO_TOKEN")

    if not url or not token:
        try:
            import streamlit as st
            if hasattr(st, "secrets"):
                if "TURSO_DATABASE_URL" in st.secrets:
                    url = st.secrets["TURSO_DATABASE_URL"]
                elif "TURSO_DB_URL" in st.secrets:
                    url = st.secrets["TURSO_DB_URL"]
                
                if "TURSO_AUTH_TOKEN" in st.secrets:
                    token = st.secrets["TURSO_AUTH_TOKEN"]
                elif "TURSO_TOKEN" in st.secrets:
                    token = st.secrets["TURSO_TOKEN"]
        except Exception:
            pass

    return url, token


import time
import base64
import requests

class TursoRow(tuple):
    """Representação leve e compatível de uma linha retornada pelo Turso Cloud."""
    def __new__(cls, values, cols_map):
        inst = super().__new__(cls, values)
        inst._cols_map = cols_map
        return inst

    def __getitem__(self, item):
        if isinstance(item, str):
            idx = self._cols_map.get(item)
            if idx is None:
                raise KeyError(f"Coluna '{item}' não encontrada na linha.")
            return super().__getitem__(idx)
        return super().__getitem__(item)

    def __contains__(self, key):
        return key in self._cols_map

    def keys(self):
        return list(self._cols_map.keys())

    def get(self, key, default=None):
        if key in self._cols_map:
            return self[key]
        return default

    def as_dict(self) -> Dict[str, Any]:
        return {k: self[idx] for k, idx in self._cols_map.items()}

    def __iter__(self):
        return super().__iter__()

class TursoResultSet:
    """Conjunto de resultados de consulta compatível com ResultSet do libsql/sqlite."""
    def __init__(self, columns: List[str], rows: List[TursoRow], last_insert_rowid: Optional[int] = None, rows_affected: int = 0):
        self.columns = tuple(columns)
        self.rows = rows
        self.last_insert_rowid = last_insert_rowid
        self.rows_affected = rows_affected

def _serializar_param_turso(val: Any) -> Dict[str, Any]:
    if val is None:
        return {"type": "null"}
    elif isinstance(val, bool):
        return {"type": "integer", "value": "1" if val else "0"}
    elif isinstance(val, int):
        return {"type": "integer", "value": str(val)}
    elif isinstance(val, float):
        return {"type": "float", "value": val}
    elif isinstance(val, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(val).decode("ascii")}
    else:
        return {"type": "text", "value": str(val)}

def _deserializar_valor_turso(v: Any) -> Any:
    if not isinstance(v, dict):
        return v
    vtype = v.get("type")
    if vtype == "null":
        return None
    elif vtype == "integer":
        return int(v.get("value", 0))
    elif vtype == "float":
        return float(v.get("value", 0.0))
    elif vtype == "text":
        return str(v.get("value", ""))
    elif vtype == "blob":
        return base64.b64decode(v.get("base64", ""))
    return v.get("value")

_TURSO_HTTP_SESSION = None

def get_turso_session() -> requests.Session:
    global _TURSO_HTTP_SESSION
    if _TURSO_HTTP_SESSION is None:
        _TURSO_HTTP_SESSION = requests.Session()
    return _TURSO_HTTP_SESSION

def is_using_turso() -> bool:
    """Verifica se o banco está configurado para usar o Turso Cloud."""
    url, token = get_turso_credentials()
    return bool(url and token)

def get_turso_client():
    """Retorna compatibilidade retroativa para código que chama get_turso_client()."""
    url, token = get_turso_credentials()
    if not url or not token:
        raise ValueError("Credenciais do Turso não configuradas.")
    if libsql_client is not None:
        clean_url = url.replace("libsql://", "https://")
        return libsql_client.create_client_sync(url=clean_url, auth_token=token)
    return None

def executar_turso_query(sql: str, params: Optional[List[Any]] = None, max_retries: int = 3, ignorar_flag_local: bool = False) -> TursoResultSet:
    """
    Executa uma consulta no Turso Cloud via HTTP Pipeline de alta performance,
    com retentativa automática e zero risco de travamento de threads no Windows/Python 3.14.
    """
    url, token = get_turso_credentials(ignorar_flag_local=ignorar_flag_local)
    if not url or not token:
        raise ValueError("Credenciais do Turso não configuradas.")

    endpoint = url.replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    session = get_turso_session()

    clean_params = params if params is not None else []
    args = [_serializar_param_turso(p) for p in clean_params]
    payload = {
        "requests": [
            {"type": "execute", "stmt": {"sql": sql, "args": args}},
            {"type": "close"}
        ]
    }

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }

    ultimo_erro = None
    for tentativa in range(1, max_retries + 1):
        try:
            r = session.post(endpoint, json=payload, headers=headers, timeout=45)
            r.raise_for_status()
            data = r.json()
            res_block = data.get("results", [{}])[0]
            if res_block.get("type") == "error":
                err_msg = res_block.get("error", {}).get("message", "Erro no Turso")
                raise RuntimeError(err_msg)

            result_data = res_block.get("response", {}).get("result", {})
            cols = [c.get("name", "") for c in result_data.get("cols", [])]
            cols_map = {name: i for i, name in enumerate(cols)}

            rows = []
            for r_raw in result_data.get("rows", []):
                vals = [_deserializar_valor_turso(cell) for cell in r_raw]
                rows.append(TursoRow(vals, cols_map))

            global _TURSO_MUTATION_ID
            if result_data.get("affected_row_count", 0) > 0 or not sql.lstrip().upper().startswith("SELECT"):
                _TURSO_MUTATION_ID = globals().get("_TURSO_MUTATION_ID", 0) + 1
            return TursoResultSet(
                columns=cols,
                rows=rows,
                last_insert_rowid=result_data.get("last_insert_rowid"),
                rows_affected=result_data.get("affected_row_count", 0)
            )
        except Exception as ex:
            ultimo_erro = ex
            if tentativa < max_retries:
                time.sleep(0.2 * tentativa)

    raise ultimo_erro

def executar_turso_batch(statements: List[Tuple[str, Optional[List[Any]]]], max_retries: int = 3, ignorar_flag_local: bool = False) -> List[TursoResultSet]:
    """
    Executa múltiplos comandos SQL no Turso Cloud em um único roundtrip HTTP atômico.
    """
    url, token = get_turso_credentials(ignorar_flag_local=ignorar_flag_local)
    if not url or not token:
        raise ValueError("Credenciais do Turso não configuradas.")

    endpoint = url.replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    session = get_turso_session()

    requests_list = []
    for stmt_sql, stmt_params in statements:
        args = [_serializar_param_turso(p) for p in (stmt_params or [])]
        requests_list.append({"type": "execute", "stmt": {"sql": stmt_sql, "args": args}})
    requests_list.append({"type": "close"})

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }

    ultimo_erro = None
    for tentativa in range(1, max_retries + 1):
        try:
            r = session.post(endpoint, json={"requests": requests_list}, headers=headers, timeout=60)
            r.raise_for_status()
            data = r.json()

            results = []
            for res_block in data.get("results", []):
                if res_block.get("type") == "execute":
                    result_data = res_block.get("response", {}).get("result", {})
                    cols = [c.get("name", "") for c in result_data.get("cols", [])]
                    cols_map = {name: i for i, name in enumerate(cols)}
                    rows = []
                    for r_raw in result_data.get("rows", []):
                        vals = [_deserializar_valor_turso(cell) for cell in r_raw]
                        rows.append(TursoRow(vals, cols_map))
                    results.append(TursoResultSet(cols, rows, result_data.get("last_insert_rowid"), result_data.get("affected_row_count", 0)))
                elif res_block.get("type") == "error":
                    # Registra mas não trava batch se for erro aceitável (ex: ADD COLUMN duplicado)
                    results.append(None)

            return results
        except Exception as ex:
            ultimo_erro = ex
            if tentativa < max_retries:
                time.sleep(0.2 * tentativa)

    raise ultimo_erro


def get_sqlite_connection(db_path: str = DB_DEFAULT_PATH) -> sqlite3.Connection:
    """Retorna uma conexão SQLite local padrão."""
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


_INITIALIZED_DBS = set()


def init_db(db_path: str = DB_DEFAULT_PATH, force: bool = False) -> None:
    """Inicializa a tabela hqs caso ainda não exista e aplica migrações de schema (com cache para Turso Cloud)."""
    global _INITIALIZED_DBS
    
    create_table_corpus_obras_sql = """
    CREATE TABLE IF NOT EXISTS corpus_obras (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        slug TEXT UNIQUE NOT NULL,
        titulo TEXT NOT NULL,
        autor TEXT DEFAULT 'Não informado',
        formato TEXT DEFAULT 'TXT',
        arquivo_origem TEXT DEFAULT '',
        caminho_texto_ancorado TEXT NOT NULL,
        texto_ancorado_b64 TEXT DEFAULT '',
        hash_sha256 TEXT UNIQUE NOT NULL,
        total_paragrafos INTEGER DEFAULT 0,
        total_secoes INTEGER DEFAULT 0,
        tokens_estimados INTEGER DEFAULT 0,
        criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    create_table_corpus_caches_sql = """
    CREATE TABLE IF NOT EXISTS corpus_caches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nome_biblioteca TEXT NOT NULL,
        obras_ids_json TEXT NOT NULL,
        corpus_hash TEXT NOT NULL,
        cache_name TEXT DEFAULT '',
        modelo TEXT DEFAULT '',
        total_tokens INTEGER DEFAULT 0,
        expira_em TEXT DEFAULT '',
        status TEXT DEFAULT 'inativo',
        criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    create_table_guias_narrativos_sql = """
    CREATE TABLE IF NOT EXISTS guias_narrativos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        hq_id INTEGER,
        obra_ficcao TEXT NOT NULL,
        recorte_leitura TEXT DEFAULT '',
        biblioteca_nome TEXT DEFAULT '',
        lente_analise TEXT DEFAULT 'Geral',
        modelo_usado TEXT DEFAULT '',
        usou_cache INTEGER DEFAULT 0,
        guia_json TEXT NOT NULL,
        criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        if "__turso__" in _INITIALIZED_DBS and not force:
            return

    create_table_personagens_sql = """
    CREATE TABLE IF NOT EXISTS personagens (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        hq_id INTEGER,
        obra_origem TEXT DEFAULT '',
        nome TEXT NOT NULL,
        nome_completo TEXT DEFAULT '',
        codinomes TEXT DEFAULT '',
        primeira_aparicao TEXT DEFAULT '',
        criadores TEXT DEFAULT '',
        editora TEXT DEFAULT '',
        estado_atual TEXT DEFAULT '',
        especie TEXT DEFAULT '',
        genero TEXT DEFAULT '',
        familia TEXT DEFAULT '',
        ocupacao TEXT DEFAULT '',
        aliados TEXT DEFAULT '',
        inimigos TEXT DEFAULT '',
        afiliacoes TEXT DEFAULT '',
        base_operacoes TEXT DEFAULT '',
        resumo_biografico TEXT DEFAULT '',
        ficha_completa_json TEXT DEFAULT '{}',
        fonte_dados TEXT DEFAULT '',
        fonte_url TEXT DEFAULT '',
        imagem_url TEXT DEFAULT '',
        imagem_estilo TEXT DEFAULT '',
        notas_pessoais TEXT DEFAULT '',
        criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    create_table_sinopses_hqs_sql = """
    CREATE TABLE IF NOT EXISTS sinopses_hqs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        hq_id INTEGER,
        titulo_hq TEXT DEFAULT '',
        edicao_hq TEXT DEFAULT '',
        titulo_oficial TEXT NOT NULL,
        editora TEXT DEFAULT '',
        data_publicacao TEXT DEFAULT '',
        roteiro TEXT DEFAULT '',
        arte TEXT DEFAULT '',
        publicacao_original TEXT DEFAULT '',
        introducao_editorial TEXT DEFAULT '',
        sinopse TEXT DEFAULT '',
        formato TEXT DEFAULT '',
        lombada_capa TEXT DEFAULT '',
        paginas TEXT DEFAULT '',
        classificacao_indicativa TEXT DEFAULT '',
        isbn TEXT DEFAULT '',
        preco_capa TEXT DEFAULT '',
        disponibilidade TEXT DEFAULT '',
        ficha_completa_json TEXT DEFAULT '{}',
        fonte_dados TEXT DEFAULT '',
        fonte_url TEXT DEFAULT '',
        notas_pessoais TEXT DEFAULT '',
        criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    create_table_gemini_uso_sql = """
    CREATE TABLE IF NOT EXISTS gemini_uso_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        modelo TEXT NOT NULL,
        tokens_entrada INTEGER DEFAULT 0,
        tokens_saida INTEGER DEFAULT 0,
        tokens_cache INTEGER DEFAULT 0,
        tokens_pensamento INTEGER DEFAULT 0,
        imagens_geradas INTEGER DEFAULT 0,
        custo_estimado_usd REAL DEFAULT 0.0,
        criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    create_table_app_config_sql = """
    CREATE TABLE IF NOT EXISTS app_configuracoes (
        chave TEXT PRIMARY KEY,
        valor TEXT DEFAULT '',
        atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    create_table_sql = """
    CREATE TABLE IF NOT EXISTS hqs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        titulo TEXT NOT NULL,
        edicao TEXT,
        editora TEXT,
        genero TEXT DEFAULT 'Outro',
        escritor TEXT DEFAULT 'Não informado',
        ilustrador TEXT DEFAULT 'Não informado',
        prateleira TEXT NOT NULL,
        lido TEXT DEFAULT 'Não Lido',
        avaliacao INTEGER DEFAULT 0,
        valor REAL DEFAULT 0.0,
        estado_conservacao TEXT DEFAULT 'Excelente',
        capa TEXT DEFAULT '',
        resenha TEXT DEFAULT '',
        resumo TEXT DEFAULT '',
        video_url TEXT DEFAULT '',
        criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    create_table_desejos_sql = """
    CREATE TABLE IF NOT EXISTS lista_desejos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        titulo TEXT NOT NULL,
        edicao TEXT DEFAULT '',
        editora TEXT DEFAULT '',
        melhor_preco REAL DEFAULT 0.0,
        melhor_loja TEXT DEFAULT '',
        link_oferta TEXT DEFAULT '',
        observacoes TEXT DEFAULT '',
        criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    create_table_prateleiras_sql = """
    CREATE TABLE IF NOT EXISTS prateleiras (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nome TEXT UNIQUE NOT NULL,
        criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    seed_prateleiras_sql = """
    INSERT OR IGNORE INTO prateleiras (nome)
    SELECT DISTINCT TRIM(prateleira)
    FROM hqs
    WHERE prateleira IS NOT NULL AND TRIM(prateleira) != '' AND TRIM(prateleira) != 'Não especificada' AND TRIM(prateleira) != 'Estante 1 - Prateleira 1';
    """
    create_table_historico_sql = """
    CREATE TABLE IF NOT EXISTS historico_destaques (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        hq_id INTEGER NOT NULL,
        data_destaque TEXT,
        criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            batch_stmts = [
                (create_table_sql, []),
                (create_table_desejos_sql, []),
                (create_table_prateleiras_sql, []),
                (create_table_historico_sql, []),
                (create_table_corpus_obras_sql, []),
                (create_table_corpus_caches_sql, []),
                (create_table_guias_narrativos_sql, []),
                (create_table_personagens_sql, []),
                (create_table_sinopses_hqs_sql, []),
                (create_table_gemini_uso_sql, []),
                (create_table_app_config_sql, []),
                (seed_prateleiras_sql, [])
            ]
            colunas_turso = [
                ("lido", "TEXT DEFAULT 'Não Lido'"),
                ("genero", "TEXT DEFAULT 'Outro'"),
                ("escritor", "TEXT DEFAULT 'Não informado'"),
                ("ilustrador", "TEXT DEFAULT 'Não informado'"),
                ("avaliacao", "INTEGER DEFAULT 0"),
                ("valor", "REAL DEFAULT 0.0"),
                ("estado_conservacao", "TEXT DEFAULT 'Excelente'"),
                ("capa", "TEXT DEFAULT ''"),
                ("resenha", "TEXT DEFAULT ''"),
                ("resumo", "TEXT DEFAULT ''"),
                ("link_edicao", "TEXT DEFAULT ''"),
                ("video_url", "TEXT DEFAULT ''")
            ]
            for col_nome, col_tipo in colunas_turso:
                batch_stmts.append((f"ALTER TABLE hqs ADD COLUMN {col_nome} {col_tipo}", []))
            batch_stmts.append(("ALTER TABLE corpus_obras ADD COLUMN texto_ancorado_b64 TEXT DEFAULT ''", []))

            executar_turso_batch(batch_stmts)
            _INITIALIZED_DBS.add("__turso__")
        except Exception as e:
            print(f"Aviso ao inicializar Turso: {e}")
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(create_table_sql)
            cursor.execute(create_table_desejos_sql)
            cursor.execute(create_table_prateleiras_sql)
            cursor.execute(create_table_historico_sql)
            cursor.execute(create_table_corpus_obras_sql)
            cursor.execute(create_table_corpus_caches_sql)
            cursor.execute(create_table_guias_narrativos_sql)
            cursor.execute(create_table_personagens_sql)
            cursor.execute(create_table_sinopses_hqs_sql)
            cursor.execute(create_table_gemini_uso_sql)
            cursor.execute(create_table_app_config_sql)
            try:
                cursor.execute(seed_prateleiras_sql)
            except Exception:
                pass
            cursor.execute("PRAGMA table_info(hqs)")
            columns = [row["name"] for row in cursor.fetchall()]
            
            if "lido" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN lido TEXT DEFAULT 'Não Lido'")
            if "genero" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN genero TEXT DEFAULT 'Outro'")
            if "escritor" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN escritor TEXT DEFAULT 'Não informado'")
            if "ilustrador" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN ilustrador TEXT DEFAULT 'Não informado'")
            if "avaliacao" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN avaliacao INTEGER DEFAULT 0")
            if "valor" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN valor REAL DEFAULT 0.0")
            if "estado_conservacao" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN estado_conservacao TEXT DEFAULT 'Excelente'")
            if "capa" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN capa TEXT DEFAULT ''")
                if "capa_url" in columns:
                    cursor.execute("UPDATE hqs SET capa = capa_url WHERE (capa IS NULL OR capa = '') AND capa_url IS NOT NULL")
            if "resenha" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN resenha TEXT DEFAULT ''")
            if "resumo" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN resumo TEXT DEFAULT ''")
            if "link_edicao" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN link_edicao TEXT DEFAULT ''")
            if "video_url" not in columns:
                cursor.execute("ALTER TABLE hqs ADD COLUMN video_url TEXT DEFAULT ''")
            cursor.execute("PRAGMA table_info(corpus_obras)")
            cn_cols = [row["name"] for row in cursor.fetchall()]
            if "texto_ancorado_b64" not in cn_cols:
                cursor.execute("ALTER TABLE corpus_obras ADD COLUMN texto_ancorado_b64 TEXT DEFAULT ''")

            conn.commit()
        finally:
            conn.close()


import re
import unicodedata


def normalizar_texto(texto: Optional[str]) -> str:
    """
    Remove acentos, pontuações desnecessárias e normaliza espaços para comparação.
    """
    if not texto:
        return ""
    s = unicodedata.normalize("NFKD", str(texto))
    s = s.encode("ASCII", "ignore").decode("ASCII").lower()
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def normalizar_edicao(edicao: Optional[str]) -> str:
    """
    Normaliza a representação de uma edição / volume para fins de comparação e detecção de duplicatas.
    Exemplos de equivalência:
    - "Vol. 1", "Vol 1", "Volume 1", "v. 1", "v1", "1", "01", "#1", "Nº 1", "Edição 1", "Ed. 1" -> "1"
    - "Vol. 2", "2", "Volume 2", "#2" -> "2"
    - "Edição Especial", "Edicao Especial" -> "edicao especial"
    - "", "Volume Único", "Única", "Edição Única", "One-Shot", "Vazia" -> "volume_unico"
    """
    if edicao is None:
        return "volume_unico"
    
    s = str(edicao).strip()
    if not s:
        return "volume_unico"
    
    # Remove acentos e converte para minúsculas
    s_ascii = unicodedata.normalize("NFKD", s).encode("ASCII", "ignore").decode("ASCII").lower().strip()
    if not s_ascii:
        return "volume_unico"

    # Sinônimos de volume único / edição única / sem edição
    s_clean = re.sub(r"[^\w\s]", " ", s_ascii)
    s_clean = re.sub(r"\s+", " ", s_clean).strip()
    if s_clean in ("", "volume unico", "edicao unica", "unica", "unico", "one shot", "oneshot", "single volume", "sem edicao", "nao informada", "nao informado", "desconhecida", "vazia", "none", "null"):
        return "volume_unico"

    # Caso 1: Apenas número com ou sem prefixo comum (ex: "Vol. 1", "Vol 1", "1", "#1", "Volume 01", "v. 1", "v1", "Nº 1", "Ed. 1", "Parte 1", "Livro 1")
    padrao_simples = re.match(
        r"^(?:vol(?:ume)?|v|ed(?:i(?:c(?:a|ao)?)?)?|n[oº°]?|num(?:ero)?|#|livro|book|tomo|parte|pt|fasc(?:iculo)?|cap(?:itulo)?)[\s\.\-#º°:]*(\d+(?:[\.,/]\d+)?)$",
        s_ascii,
        re.IGNORECASE
    )
    if padrao_simples:
        num_str = padrao_simples.group(1).replace(",", ".")
        if "/" in num_str:
            return num_str
        try:
            num_val = float(num_str)
            return str(int(num_val)) if num_val.is_integer() else str(num_val)
        except ValueError:
            return num_str

    # Caso 2: Se for puramente dígitos (ex: "1", "02", "104")
    if s_ascii.isdigit():
        return str(int(s_ascii))

    # Caso 3: Textos compostos como "Edição Definitiva Vol. 1", "Edição Especial #2", "Ano Um - Parte 1"
    def _sub_num_inner(match):
        num_str = match.group(1).replace(",", ".")
        if "/" in num_str:
            return f" {num_str} "
        try:
            num_val = float(num_str)
            num_formatted = str(int(num_val)) if num_val.is_integer() else str(num_val)
            return f" {num_formatted} "
        except ValueError:
            return f" {num_str} "

    # Substitui prefixos comuns de volume antes de número pelo próprio número
    s_sub = re.sub(
        r"\b(?:vol(?:ume)?|v|ed(?:icao)?|ed|n[oº°]?|num(?:ero)?|livro|book|tomo|parte|pt|#)[\s\.\-#º°:]*(\d+(?:[\.,/]\d+)?)\b",
        _sub_num_inner,
        s_ascii,
        flags=re.IGNORECASE
    )
    
    # Remove pontuações e colapsa espaços
    s_sub = re.sub(r"[^\w\s]", " ", s_sub)
    s_sub = re.sub(r"\s+", " ", s_sub).strip()

    # Normaliza números com zeros à esquerda isolados (ex: "01" -> "1")
    tokens = []
    for t in s_sub.split():
        if t.isdigit():
            tokens.append(str(int(t)))
        else:
            tokens.append(t)

    return " ".join(tokens)


def normalizar_editora(editora: Optional[str]) -> str:
    """
    Normaliza o nome da editora para comparação de duplicatas.
    Termos genéricos retornam string vazia.
    """
    if not editora:
        return ""
    s = normalizar_texto(editora)
    termos_genericos = {
        "desconhecida", "desconhecido", "nao informada", "nao informado",
        "outra", "outro", "indefinida", "indefinido", "nenhuma", "nenhum", "sem editora"
    }
    if s in termos_genericos:
        return ""
    return s


def editoras_sao_compativeis(editora1: Optional[str], editora2: Optional[str]) -> bool:
    """
    Verifica se duas editoras são compatíveis para fins de detecção de duplicata.
    Se uma das editoras for desconhecida/vazia, considera compatível.
    Se ambas forem informadas, compara nomes normalizados ou contenção (ex: 'Panini' e 'Panini Comics').
    """
    ed1 = normalizar_editora(editora1)
    ed2 = normalizar_editora(editora2)

    if not ed1 or not ed2:
        return True
    
    if ed1 == ed2:
        return True

    if ed1 in ed2 or ed2 in ed1:
        return True

    return False


def normalizar_titulo_e_edicao(titulo: Optional[str], edicao: Optional[str]) -> tuple[str, str]:
    """
    Normaliza conjuntamente o título e a edição, extraindo e padronizando volumes que estejam
    no título ou no campo de edição.
    Exemplos:
    - ("Paraíso: O Vampiro que Ri 2", "") -> ("paraiso o vampiro que ri", "2")
    - ("Paraíso: O Vampiro que Ri", "2") -> ("paraiso o vampiro que ri", "2")
    - ("Paraíso: O Vampiro que Ri", "Vol. 2") -> ("paraiso o vampiro que ri", "2")
    - ("Meu Amigo Kim Jong-un", "") -> ("meu amigo kim jong un", "volume_unico")
    - ("Ouroboros", "Volume Único") -> ("ouroboros", "volume_unico")
    - ("Ouroboros", "") -> ("ouroboros", "volume_unico")
    - ("Sandman - Edição Definitiva Vol. 1", "") -> ("sandman edicao definitiva", "1")
    """
    tit_str = str(titulo or "").strip()
    ed_str = str(edicao or "").strip()

    tit_norm = normalizar_texto(tit_str)
    ed_norm = normalizar_edicao(ed_str)

    titulos_numericos_conhecidos = {"1984", "2001", "300", "100", "20th", "21st"}

    if tit_norm in titulos_numericos_conhecidos:
        return tit_norm, ed_norm

    # Se a edição já tem número explícito ou texto específico (que não seja volume_unico)
    if ed_norm and ed_norm != "volume_unico":
        padrao_sufixo_ed = re.search(r"^(.*?)\s+(?:vol|volume|v|ed|edicao|#|no)?\s*" + re.escape(ed_norm) + r"$", tit_norm)
        if padrao_sufixo_ed:
            base = padrao_sufixo_ed.group(1).strip()
            if len(base) > 2 and base not in titulos_numericos_conhecidos:
                tit_norm = base

    # Se a edição é volume_unico / vazia, tenta extrair volume explícito ou número no final do título
    elif ed_norm == "volume_unico":
        padrao_vol = re.search(
            r"^(.*?)\s+(?:vol(?:ume)?|v|ed(?:i(?:c(?:a|ao)?)?)?|#|n[oº°]?|tomo|livro|parte)\s*(\d+(?:[\.,]\d+)?)$",
            tit_norm
        )
        padrao_num = re.search(r"^(.*?)\s+(\d{1,3})$", tit_norm)

        if padrao_vol:
            base = padrao_vol.group(1).strip()
            num = padrao_vol.group(2).strip()
            if base and base not in titulos_numericos_conhecidos:
                tit_norm = base
                ed_norm = normalizar_edicao(num)
        elif padrao_num:
            base = padrao_num.group(1).strip()
            num = padrao_num.group(2).strip()
            if base and len(base) > 2 and base not in titulos_numericos_conhecidos:
                tit_norm = base
                ed_norm = normalizar_edicao(num)

    return tit_norm, ed_norm


def verificar_hq_duplicada(
    titulo: str,
    edicao: str = "",
    editora: str = "",
    db_path: str = DB_DEFAULT_PATH
) -> Optional[Dict[str, Any]]:
    """
    Verifica se já existe uma HQ cadastrada com o mesmo Título, Edição/Número e Editora.
    Reconhece variações de grafia na edição e desmembra volumes do título.
    """
    tit_clean = (titulo or "").strip()
    if not tit_clean:
        return None

    tit_norm, ed_norm = normalizar_titulo_e_edicao(tit_clean, edicao)

    # 1. Busca candidatos pelo título no banco de dados
    sql = """
    SELECT id, titulo, edicao, editora, prateleira, criado_em
    FROM hqs
    WHERE LOWER(TRIM(titulo)) = LOWER(?)
    ORDER BY id DESC
    """
    params = [tit_clean]

    candidatos = []
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, params)
            if res.rows:
                candidatos = [dict(zip(res.columns, r)) for r in res.rows]
        except Exception:
            candidatos = []
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, tuple(params))
            rows = cursor.fetchall()
            if rows:
                candidatos = [dict(r) for r in rows]
        finally:
            conn.close()

    # Se não encontrou candidatos com match exato case-insensitive de título, busca flexível
    if not candidatos:
        sql_todos = "SELECT id, titulo, edicao, editora, prateleira, criado_em FROM hqs ORDER BY id DESC"
        if is_using_turso() and db_path == DB_DEFAULT_PATH:
            try:
                res = executar_turso_query(sql_todos, [])
                if res.rows:
                    todos = [dict(zip(res.columns, r)) for r in res.rows]
                    candidatos = [c for c in todos if normalizar_titulo_e_edicao(c.get("titulo"), c.get("edicao"))[0] == tit_norm]
            except Exception:
                candidatos = []
        else:
            conn = get_sqlite_connection(db_path)
            try:
                cursor = conn.cursor()
                cursor.execute(sql_todos)
                rows = cursor.fetchall()
                if rows:
                    candidatos = [dict(r) for r in rows if normalizar_titulo_e_edicao(r["titulo"], r["edicao"])[0] == tit_norm]
            finally:
                conn.close()

    # 2. Avalia duplicidade com base no título e edição normalizados
    candidato_mesmo_titulo_edicao = None

    for cand in candidatos:
        cand_tit_norm, cand_ed_norm = normalizar_titulo_e_edicao(cand.get("titulo"), cand.get("edicao"))
        cand_editora = cand.get("editora")

        if cand_tit_norm == tit_norm and cand_ed_norm == ed_norm:
            if editoras_sao_compativeis(cand_editora, editora):
                return cand
            if candidato_mesmo_titulo_edicao is None:
                candidato_mesmo_titulo_edicao = cand

    # Se encontrou registro com mesmo título e edição (mesmo que a IA tenha alucinado a editora)
    if candidato_mesmo_titulo_edicao is not None:
        return candidato_mesmo_titulo_edicao

    # 3. Decisão Probabilística JEV (System 1 Entity Linker)
    if candidatos:
        decisao_jev = jev_engine.decidir_duplicata_probabilistica(
            {"titulo": titulo, "edicao": edicao, "editora": editora},
            candidatos,
            threshold_auto=0.88
        )
        if decisao_jev.is_duplicate and decisao_jev.existing_id:
            for cand in candidatos:
                if cand.get("id") == decisao_jev.existing_id:
                    return cand

    return None


def buscar_hqs_por_titulo_ou_edicao(
    termo: str,
    edicao: Optional[str] = None,
    db_path: str = DB_DEFAULT_PATH
) -> List[Dict[str, Any]]:
    """
    Busca HQs no banco de dados por título (correspondência exata ou parcial) e opcionalmente por edição.
    Retorna uma lista de dicionários com os registros encontrados.
    """
    tit_clean = (termo or "").strip()
    if not tit_clean:
        return []

    ed_clean = (edicao or "").strip()
    ed_norm = normalizar_edicao(ed_clean) if ed_clean else ""

    # 1. Tentativa de correspondência exata de título (+ edição se fornecida)
    if ed_clean:
        sql_exata = """
        SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em
        FROM hqs
        WHERE LOWER(TRIM(titulo)) = LOWER(?)
          AND LOWER(TRIM(COALESCE(edicao, ''))) = LOWER(?)
        ORDER BY id DESC
        """
        params_exata = [tit_clean, ed_clean]
    else:
        sql_exata = """
        SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em
        FROM hqs
        WHERE LOWER(TRIM(titulo)) = LOWER(?)
        ORDER BY id DESC
        """
        params_exata = [tit_clean]

    resultados_exata = []
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql_exata, params_exata)
            if res.rows:
                resultados_exata = [dict(zip(res.columns, r)) for r in res.rows]
        except Exception:
            pass
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql_exata, tuple(params_exata))
            rows = cursor.fetchall()
            if rows:
                resultados_exata = [dict(r) for r in rows]
        finally:
            conn.close()

    if resultados_exata:
        return resultados_exata

    # 2. Se especificou edição mas não bateu texto exato, busca título exato e filtra por edição normalizada
    if ed_clean and ed_norm:
        sql_tit_so = """
        SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em
        FROM hqs
        WHERE LOWER(TRIM(titulo)) = LOWER(?)
        ORDER BY id DESC
        """
        cands = []
        if is_using_turso() and db_path == DB_DEFAULT_PATH:
            try:
                res = executar_turso_query(sql_tit_so, [tit_clean])
                if res.rows:
                    cands = [dict(zip(res.columns, r)) for r in res.rows]
            except Exception:
                pass
        else:
            conn = get_sqlite_connection(db_path)
            try:
                cursor = conn.cursor()
                cursor.execute(sql_tit_so, (tit_clean,))
                rows = cursor.fetchall()
                if rows:
                    cands = [dict(r) for r in rows]
            finally:
                conn.close()

        match_norm = [c for c in cands if normalizar_edicao(c.get("edicao")) == ed_norm]
        if match_norm:
            return match_norm

    # 3. Se não encontrou correspondência exata, busca parcial com LIKE
    termo_like = f"%{tit_clean}%"
    if ed_clean:
        sql_like = """
        SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em
        FROM hqs
        WHERE LOWER(titulo) LIKE LOWER(?)
          AND LOWER(COALESCE(edicao, '')) LIKE LOWER(?)
        ORDER BY id DESC
        """
        params_like = [termo_like, f"%{ed_clean}%"]
    else:
        sql_like = """
        SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em
        FROM hqs
        WHERE LOWER(titulo) LIKE LOWER(?)
        ORDER BY id DESC
        """
        params_like = [termo_like]

    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql_like, params_like)
            return [dict(zip(res.columns, r)) for r in res.rows] if res.rows else []
        except Exception:
            return []
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql_like, tuple(params_like))
            rows = cursor.fetchall()
            return [dict(r) for r in rows] if rows else []
        finally:
            conn.close()


def salvar_hqs(
    itens: Optional[List[Dict[str, Any]]] = None,
    prateleira: Optional[str] = None,
    db_path: str = DB_DEFAULT_PATH,
    lido_padrao: str = "Não Lido",
    ignorar_duplicadas: bool = True,
    retornar_detalhes: bool = False,
    progresso_callback: Optional[Any] = None,
    **kwargs
) -> Any:
    """
    Insere uma lista de quadrinhos identificados no banco de dados com alta performance.
    Utiliza indexação in-memory e inserções em lotes (batching) com suporte a callback de progresso.
    """
    if itens is None and "hqs" in kwargs:
        itens = kwargs.pop("hqs")
    if prateleira is None and "prateleira_padrao" in kwargs:
        prateleira = kwargs.pop("prateleira_padrao")

    itens = itens or []
    prateleira = prateleira or ""

    if not itens:
        if retornar_detalhes:
            return {"salvos": 0, "duplicados": 0, "itens_salvos": [], "itens_duplicados": []}
        return 0

    # 1. Se configurado para ignorar duplicadas, carrega o acervo existente UMA ÚNICA VEZ em memória
    mapa_duplicatas_db: Dict[tuple, List[Dict[str, Any]]] = {}
    if ignorar_duplicadas:
        try:
            acervo_raw = listar_todas_hqs(db_path=db_path)
            if hasattr(acervo_raw, "to_dict"):
                acervo_existente = acervo_raw.to_dict(orient="records")
            elif isinstance(acervo_raw, list):
                acervo_existente = acervo_raw
            else:
                acervo_existente = []
        except Exception:
            acervo_existente = []

        for h in acervo_existente:
            k = normalizar_titulo_e_edicao(h.get("titulo"), h.get("edicao"))
            if k not in mapa_duplicatas_db:
                mapa_duplicatas_db[k] = []
            mapa_duplicatas_db[k].append(h)

    registros_para_inserir = []
    itens_salvos = []
    itens_duplicados = []

    for item in itens:
        titulo = (item.get("titulo") or "").strip()
        if not titulo:
            continue
        
        edicao = str(item.get("edicao") or "").strip()
        editora = (item.get("editora") or "").strip()
        genero = (item.get("genero") or "Outro").strip()
        escritor = (item.get("escritor") or "Não informado").strip()
        ilustrador = (item.get("ilustrador") or "Não informado").strip()
        prateleira_val = (item.get("prateleira") or prateleira or "Não especificada").strip()
        lido_val = (item.get("lido") or lido_padrao).strip()
        try:
            avaliacao_raw = int(item.get("avaliacao") or 0)
        except (ValueError, TypeError):
            avaliacao_raw = 0
        avaliacao_val = max(0, min(5, avaliacao_raw))
        try:
            val_in = item.get("valor", 0.0)
            if isinstance(val_in, (int, float)):
                valor_raw = float(val_in)
            else:
                s_val = str(val_in or "").replace("R$", "").replace("r$", "").replace(" ", "").strip()
                if "," in s_val and "." in s_val:
                    s_val = s_val.replace(".", "").replace(",", ".")
                elif "," in s_val:
                    s_val = s_val.replace(",", ".")
                valor_raw = float(s_val or 0.0)
        except (ValueError, TypeError):
            valor_raw = 0.0
        valor_val = max(0.0, valor_raw)
        estado_val = (item.get("estado_conservacao") or item.get("estado") or "Excelente").strip()
        capa = _normalizar_capa_para_persistencia(
            (item.get("capa") or item.get("capa_url") or "").strip(),
            db_path=db_path,
            prefixo=titulo[:40] if titulo else "",
        )
        resenha = (item.get("resenha") or "").strip()
        resumo = (item.get("resumo") or "").strip()

        tit_norm, ed_norm = normalizar_titulo_e_edicao(titulo, edicao)

        if ignorar_duplicadas:
            # 1. Verifica duplicidade no mesmo lote
            item_duplicado_no_lote = False
            for prev_item in itens_salvos:
                prev_tit_norm, prev_ed_norm = normalizar_titulo_e_edicao(prev_item.get("titulo"), prev_item.get("edicao"))
                if (prev_tit_norm == tit_norm and
                    prev_ed_norm == ed_norm and
                    editoras_sao_compativeis(prev_item.get("editora"), editora)):
                    itens_duplicados.append({
                        **item,
                        "motivo_duplicata": f"Duplicada no mesmo lote: '{titulo}' ({edicao})"
                    })
                    item_duplicado_no_lote = True
                    break

            if item_duplicado_no_lote:
                continue

            # 2. Verifica duplicidade no acervo via busca instantânea em memória
            cands_db = mapa_duplicatas_db.get((tit_norm, ed_norm), [])
            hq_existente = None
            for cand in cands_db:
                if editoras_sao_compativeis(cand.get("editora"), editora):
                    hq_existente = cand
                    break
            if not hq_existente and cands_db:
                hq_existente = cands_db[0]

            if hq_existente:
                ed_cadastrada = hq_existente.get("edicao") or "Sem Edição"
                edit_cadastrada = hq_existente.get("editora") or "Desconhecida"
                itens_duplicados.append({
                    **item,
                    "id_existente": hq_existente["id"],
                    "prateleira_existente": hq_existente["prateleira"],
                    "motivo_duplicata": f"Já cadastrada no ID #{hq_existente['id']} (Edição: '{ed_cadastrada}', Editora: '{edit_cadastrada}', Prateleira: '{hq_existente['prateleira']}')"
                })
                continue

        # Validação e higienização estrita através do schema JEV Pydantic
        item_preparado = jev_engine.validar_e_tipar_hq(
            dados_item={
                "titulo": titulo,
                "edicao": edicao,
                "editora": editora,
                "genero": genero,
                "escritor": escritor,
                "ilustrador": ilustrador,
                "prateleira": prateleira_val,
                "lido": lido_val,
                "avaliacao": avaliacao_val,
                "valor": valor_val,
                "estado_conservacao": estado_val,
                "capa": capa,
                "resenha": resenha,
                "resumo": resumo
            },
            prateleira_padrao=prateleira_val,
            lido_padrao=lido_val
        )
        itens_salvos.append(item_preparado)
        registros_para_inserir.append((
            item_preparado["titulo"],
            item_preparado["edicao"],
            item_preparado["editora"],
            item_preparado["genero"],
            item_preparado["escritor"],
            item_preparado["ilustrador"],
            item_preparado["prateleira"],
            item_preparado["lido"],
            item_preparado["avaliacao"],
            item_preparado["valor"],
            item_preparado["estado_conservacao"],
            item_preparado["capa"],
            item_preparado["resenha"],
            item_preparado["resumo"]
        ))

    if registros_para_inserir:
        prateleiras_unicas = set()
        if prateleira and prateleira.strip() and prateleira.strip() != "Não especificada":
            prateleiras_unicas.add(prateleira.strip())
        for it in itens_salvos:
            p_it = (it.get("prateleira") or "").strip()
            if p_it and p_it != "Não especificada":
                prateleiras_unicas.add(p_it)
        for p_cad in prateleiras_unicas:
            try:
                cadastrar_prateleira(p_cad, db_path)
            except Exception:
                pass

        total_reg = len(registros_para_inserir)
        if is_using_turso() and db_path == DB_DEFAULT_PATH:
            # Inserção em lotes de 50 registros no Turso Cloud para máxima velocidade
            tamanho_lote = 50
            for i in range(0, total_reg, tamanho_lote):
                lote = registros_para_inserir[i:i + tamanho_lote]
                placeholders = ", ".join(["(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"] * len(lote))
                sql_batch = f"""
                INSERT INTO hqs (titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, capa, resenha, resumo)
                VALUES {placeholders}
                """
                params_batch = [val for reg in lote for val in reg]
                executar_turso_query(sql_batch, params_batch)
                if progresso_callback:
                    progresso_callback(min(i + len(lote), total_reg), total_reg)
        else:
            conn = get_sqlite_connection(db_path)
            try:
                cursor = conn.cursor()
                cursor.executemany(
                    """
                    INSERT INTO hqs (titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, capa, resenha, resumo)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    registros_para_inserir,
                )
                conn.commit()
                if progresso_callback:
                    progresso_callback(total_reg, total_reg)
            finally:
                conn.close()

    if retornar_detalhes:
        return {
            "salvos": len(itens_salvos),
            "duplicados": len(itens_duplicados),
            "itens_salvos": itens_salvos,
            "itens_duplicados": itens_duplicados
        }

    return len(itens_salvos)


_TURSO_MUTATION_ID: int = 0
_LISTAR_HQS_CACHE: Dict[Any, Any] = {}
_THUMB_GRID_CACHE: Dict[Tuple[int, int, str], str] = {}
_THUMB_STRINGS_SET: set = set()
_CSV_EXPORT_CACHE: Dict[Any, bytes] = {}
_CHAT_CTX_CACHE: Dict[Any, List[Dict[str, Any]]] = {}


def _obter_assinatura_db(db_path: str = DB_DEFAULT_PATH) -> Tuple[Any, ...]:
    """Retorna uma assinatura leve do estado atual do banco para invalidação instantânea de cache."""
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        return ("turso", globals().get("_TURSO_MUTATION_ID", 0))
    try:
        st_main = os.stat(db_path)
        wal_path = f"{db_path}-wal"
        wal_mtime = os.stat(wal_path).st_mtime_ns if os.path.exists(wal_path) else 0
        return ("sqlite", db_path, st_main.st_mtime_ns, st_main.st_size, wal_mtime)
    except Exception:
        return ("sqlite", db_path, time.time_ns())


def _gerar_miniatura_grid_capa(hq_id: int, capa_str: str) -> str:
    """Converte capas Base64 pesadas (>8KB) em miniaturas leves (~2KB) para o st.data_editor, mantendo cache em memória."""
    if not capa_str or not isinstance(capa_str, str):
        return ""
    c_s = capa_str.strip()
    if len(c_s) <= 8000 or not c_s.startswith("data:image"):
        return c_s
    cache_key = (int(hq_id or 0), len(c_s), c_s[-32:])
    cached = _THUMB_GRID_CACHE.get(cache_key)
    if cached:
        return cached
    try:
        import io
        from PIL import Image
        raw_b = base64.b64decode(c_s.split(",", 1)[1])
        im = Image.open(io.BytesIO(raw_b)).convert("RGB")
        im.thumbnail((65, 95), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=65, optimize=True)
        thumb_b64 = f"data:image/jpeg;base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"
        _THUMB_GRID_CACHE[cache_key] = thumb_b64
        _THUMB_STRINGS_SET.add(thumb_b64)
        return thumb_b64
    except Exception:
        return c_s


def _otimizar_df_capas_grid(df_in: Any) -> Any:
    """Substitui strings Base64 gigantes pela miniatura otimizada no DataFrame do grid."""
    if pd is None or not isinstance(df_in, pd.DataFrame) or df_in.empty or "capa" not in df_in.columns:
        return df_in
    df_out = df_in.copy()
    ids_col = df_out["id"].tolist() if "id" in df_out.columns else [0] * len(df_out)
    capas_col = df_out["capa"].tolist()
    df_out["capa"] = [
        _gerar_miniatura_grid_capa(h_id, c_val) if isinstance(c_val, str) and len(c_val) > 8000 else (c_val or "")
        for h_id, c_val in zip(ids_col, capas_col)
    ]
    return df_out


def exportar_inventario_csv_bytes(db_path: str = DB_DEFAULT_PATH) -> bytes:
    """Gera o arquivo CSV leve do inventário (sem os blobs Base64 de imagem) com cache automático por mtime."""
    sig = _obter_assinatura_db(db_path)
    if sig in _CSV_EXPORT_CACHE:
        return _CSV_EXPORT_CACHE[sig]
    sql = "SELECT id, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, link_edicao, criado_em FROM hqs ORDER BY LOWER(TRIM(titulo)) ASC, id ASC"
    try:
        if is_using_turso() and db_path == DB_DEFAULT_PATH:
            res = executar_turso_query(sql)
            rows = [dict(zip(res.columns, r)) for r in res.rows]
            df_csv = pd.DataFrame(rows) if pd is not None else None
        else:
            conn = get_sqlite_connection(db_path)
            try:
                df_csv = pd.read_sql_query(sql, conn) if pd is not None else None
            finally:
                conn.close()
        if df_csv is not None and not df_csv.empty:
            csv_bytes = df_csv.to_csv(index=False).encode("utf-8")
            _CSV_EXPORT_CACHE.clear()
            _CSV_EXPORT_CACHE[sig] = csv_bytes
            return csv_bytes
    except Exception as ex:
        print(f"Aviso exportar_inventario_csv_bytes: {ex}")
    return b""


def listar_todas_hqs(
    busca: Optional[str] = None,
    prateleira_filtro: Optional[str] = None,
    genero_filtro: Optional[str] = None,
    status_leitura_filtro: Optional[str] = None,
    avaliacao_filtro: Optional[int] = None,
    ordem_por: str = "titulo_asc",
    editora_filtro: Optional[str] = None,
    db_path: str = DB_DEFAULT_PATH
) -> Any:
    """
    Consulta o banco e retorna todas as HQs em formato pandas DataFrame ou lista de dicts.
    """
    query = "SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em FROM hqs WHERE 1=1"
    params = []

    if prateleira_filtro and prateleira_filtro != "Todas":
        query += " AND prateleira = ?"
        params.append(prateleira_filtro)

    if editora_filtro and editora_filtro != "Todas":
        query += " AND editora = ?"
        params.append(editora_filtro)

    if genero_filtro and genero_filtro != "Todos":
        query += " AND genero = ?"
        params.append(genero_filtro)

    if status_leitura_filtro and status_leitura_filtro != "Todos":
        query += " AND lido = ?"
        params.append(status_leitura_filtro)

    if avaliacao_filtro is not None and avaliacao_filtro != -1:
        query += " AND avaliacao = ?"
        params.append(avaliacao_filtro)

    if busca and busca.strip():
        termo = f"%{busca.strip()}%"
        query += " AND (titulo LIKE ? OR editora LIKE ? OR edicao LIKE ? OR genero LIKE ? OR escritor LIKE ? OR ilustrador LIKE ? OR resumo LIKE ? OR resenha LIKE ?)"
        params.extend([termo, termo, termo, termo, termo, termo, termo, termo])

    # Ordenação dos registros
    mapa_ordenacao = {
        "titulo_asc": " ORDER BY LOWER(TRIM(titulo)) ASC, id ASC",
        "titulo_desc": " ORDER BY LOWER(TRIM(titulo)) DESC, id ASC",
        "edicao_asc": " ORDER BY CASE WHEN edicao GLOB '[0-9]*' THEN CAST(edicao AS INTEGER) ELSE 999999 END ASC, LOWER(TRIM(edicao)) ASC, id ASC",
        "edicao_desc": " ORDER BY CASE WHEN edicao GLOB '[0-9]*' THEN CAST(edicao AS INTEGER) ELSE -1 END DESC, LOWER(TRIM(edicao)) DESC, id DESC",
        "editora_asc": " ORDER BY LOWER(TRIM(editora)) ASC, LOWER(TRIM(titulo)) ASC",
        "editora_desc": " ORDER BY LOWER(TRIM(editora)) DESC, LOWER(TRIM(titulo)) ASC",
        "genero_asc": " ORDER BY LOWER(TRIM(genero)) ASC, LOWER(TRIM(titulo)) ASC",
        "genero_desc": " ORDER BY LOWER(TRIM(genero)) DESC, LOWER(TRIM(titulo)) ASC",
        "escritor_asc": " ORDER BY LOWER(TRIM(escritor)) ASC, LOWER(TRIM(titulo)) ASC",
        "escritor_desc": " ORDER BY LOWER(TRIM(escritor)) DESC, LOWER(TRIM(titulo)) ASC",
        "ilustrador_asc": " ORDER BY LOWER(TRIM(ilustrador)) ASC, LOWER(TRIM(titulo)) ASC",
        "ilustrador_desc": " ORDER BY LOWER(TRIM(ilustrador)) DESC, LOWER(TRIM(titulo)) ASC",
        "prateleira_asc": " ORDER BY LOWER(TRIM(prateleira)) ASC, LOWER(TRIM(titulo)) ASC",
        "prateleira_desc": " ORDER BY LOWER(TRIM(prateleira)) DESC, LOWER(TRIM(titulo)) ASC",
        "valor_asc": " ORDER BY valor ASC, LOWER(TRIM(titulo)) ASC",
        "valor_desc": " ORDER BY valor DESC, LOWER(TRIM(titulo)) ASC",
        "avaliacao_asc": " ORDER BY avaliacao ASC, LOWER(TRIM(titulo)) ASC",
        "avaliacao_desc": " ORDER BY avaliacao DESC, LOWER(TRIM(titulo)) ASC",
        "lido_asc": " ORDER BY lido ASC, LOWER(TRIM(titulo)) ASC",
        "lido_desc": " ORDER BY lido DESC, LOWER(TRIM(titulo)) ASC",
        "estado_conservacao_asc": " ORDER BY LOWER(TRIM(estado_conservacao)) ASC, LOWER(TRIM(titulo)) ASC",
        "estado_conservacao_desc": " ORDER BY LOWER(TRIM(estado_conservacao)) DESC, LOWER(TRIM(titulo)) ASC",
        "criado_em_asc": " ORDER BY criado_em ASC, id ASC",
        "criado_em_desc": " ORDER BY id DESC, criado_em DESC",
        "id_asc": " ORDER BY id ASC",
        "id_desc": " ORDER BY id DESC"
    }
    query += mapa_ordenacao.get(ordem_por, " ORDER BY LOWER(TRIM(titulo)) ASC, id ASC")
    sig_cache = (_obter_assinatura_db(db_path), query, tuple(params))
    if sig_cache in _LISTAR_HQS_CACHE:
        cached_val = _LISTAR_HQS_CACHE[sig_cache]
        return cached_val.copy() if hasattr(cached_val, "copy") else list(cached_val)

    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(query, params)
            rows = [dict(zip(res.columns, r)) for r in res.rows]
            if pd is not None:
                df_opt = _otimizar_df_capas_grid(pd.DataFrame(rows))
                _LISTAR_HQS_CACHE[sig_cache] = df_opt
                return df_opt.copy()
            return rows
        except Exception as ex:
            print(f"Aviso Turso listar_todas_hqs: {ex}")
            return pd.DataFrame() if pd is not None else []
    else:
        conn = get_sqlite_connection(db_path)
        try:
            if pd is not None:
                df = pd.read_sql_query(query, conn, params=params)
                df_opt = _otimizar_df_capas_grid(df)
                if len(_LISTAR_HQS_CACHE) > 24:
                    _LISTAR_HQS_CACHE.clear()
                _LISTAR_HQS_CACHE[sig_cache] = df_opt
                return df_opt.copy()
                return df
            else:
                cursor = conn.cursor()
                cursor.execute(query, params)
                rows = cursor.fetchall()
                return [dict(row) for row in rows]
        finally:
            conn.close()


def cadastrar_prateleira(nome: str, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Cadastra uma nova prateleira no banco de dados."""
    nome_limpo = str(nome or "").strip()
    if not nome_limpo:
        return False

    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            executar_turso_query("INSERT OR IGNORE INTO prateleiras (nome) VALUES (?)", [nome_limpo])
            return True
        except Exception as e:
            print(f"Erro Turso cadastrar_prateleira: {e}")
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT OR IGNORE INTO prateleiras (nome) VALUES (?)", (nome_limpo,))
            conn.commit()
            return True
        except Exception as e:
            print(f"Erro SQLite cadastrar_prateleira: {e}")
            return False
        finally:
            conn.close()


def obter_prateleiras(db_path: str = DB_DEFAULT_PATH) -> List[str]:
    """Retorna uma lista única de todas as prateleiras cadastradas."""
    sql = """
    SELECT DISTINCT nome FROM (
        SELECT nome FROM prateleiras
        UNION
        SELECT DISTINCT prateleira as nome FROM hqs WHERE prateleira IS NOT NULL AND prateleira != ''
    ) ORDER BY LOWER(nome) ASC
    """
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql)
            return [r[0] for r in res.rows if r[0]]
        except Exception as ex:
            print(f"Aviso Turso obter_prateleiras: {ex}")
            return []
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql)
            rows = cursor.fetchall()
            return [row["nome"] for row in rows]
        finally:
            conn.close()


def listar_prateleiras_detalhadas(db_path: str = DB_DEFAULT_PATH) -> List[Dict[str, Any]]:
    """
    Retorna a lista de todas as prateleiras com a quantidade de HQs, lidos e média de avaliação.
    Inclui prateleiras criadas mesmo sem HQs cadastradas.
    """
    sql = """
    SELECT nome_prateleira, total_hqs, total_lidos, total_nao_lidos, media_avaliacao FROM (
        SELECT 
            p.nome as nome_prateleira,
            COUNT(h.id) as total_hqs,
            SUM(CASE WHEN h.lido = 'Lido' THEN 1 ELSE 0 END) as total_lidos,
            SUM(CASE WHEN h.id IS NOT NULL AND (h.lido != 'Lido' OR h.lido IS NULL) THEN 1 ELSE 0 END) as total_nao_lidos,
            AVG(CASE WHEN h.avaliacao > 0 THEN h.avaliacao ELSE NULL END) as media_avaliacao
        FROM prateleiras p
        LEFT JOIN hqs h ON TRIM(h.prateleira) = TRIM(p.nome)
        GROUP BY p.nome
        UNION
        SELECT 
            COALESCE(NULLIF(TRIM(prateleira), ''), 'Não especificada') as nome_prateleira,
            COUNT(*) as total_hqs,
            SUM(CASE WHEN lido = 'Lido' THEN 1 ELSE 0 END) as total_lidos,
            SUM(CASE WHEN lido != 'Lido' OR lido IS NULL THEN 1 ELSE 0 END) as total_nao_lidos,
            AVG(CASE WHEN avaliacao > 0 THEN avaliacao ELSE NULL END) as media_avaliacao
        FROM hqs
        WHERE TRIM(COALESCE(prateleira, '')) NOT IN (SELECT TRIM(nome) FROM prateleiras)
          AND TRIM(COALESCE(prateleira, '')) != ''
        GROUP BY COALESCE(NULLIF(TRIM(prateleira), ''), 'Não especificada')
    ) ORDER BY LOWER(nome_prateleira) ASC
    """
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql)
            itens = []
            for r in res.rows:
                med = round(float(r[4]), 1) if r[4] is not None else 0.0
                itens.append({
                    "prateleira": r[0],
                    "total_hqs": r[1] or 0,
                    "total_lidos": r[2] or 0,
                    "total_nao_lidos": r[3] or 0,
                    "media_avaliacao": med
                })
            return itens
        except Exception as ex:
            print(f"Aviso Turso listar_prateleiras_detalhadas: {ex}")
            return []
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql)
            rows = cursor.fetchall()
            itens = []
            for r in rows:
                med = round(float(r["media_avaliacao"]), 1) if r["media_avaliacao"] is not None else 0.0
                itens.append({
                    "prateleira": r["nome_prateleira"],
                    "total_hqs": r["total_hqs"] or 0,
                    "total_lidos": r["total_lidos"] or 0,
                    "total_nao_lidos": r["total_nao_lidos"] or 0,
                    "media_avaliacao": med
                })
            return itens
        finally:
            conn.close()


def renomear_prateleira(nome_antigo: str, nome_novo: str, db_path: str = DB_DEFAULT_PATH) -> int:
    """
    Renomeia uma prateleira, atualizando a tabela de prateleiras e todas as HQs associadas.
    Retorna a quantidade de HQs atualizadas.
    """
    antigo = nome_antigo.strip()
    novo = nome_novo.strip()
    if not antigo or not novo:
        return 0

    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            executar_turso_query("INSERT OR IGNORE INTO prateleiras (nome) VALUES (?)", [novo])
            executar_turso_query("DELETE FROM prateleiras WHERE TRIM(nome) = ? OR nome = ?", [antigo, antigo])
            res = executar_turso_query("UPDATE hqs SET prateleira = ? WHERE TRIM(prateleira) = ? OR prateleira = ?", [novo, antigo, antigo])
            return res.rows_affected
        except Exception as ex:
            print(f"Erro Turso renomear_prateleira: {ex}")
            return 0
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute("INSERT OR IGNORE INTO prateleiras (nome) VALUES (?)", (novo,))
            cursor.execute("DELETE FROM prateleiras WHERE TRIM(nome) = ? OR nome = ?", (antigo, antigo))
            cursor.execute("UPDATE hqs SET prateleira = ? WHERE TRIM(prateleira) = ? OR prateleira = ?", (novo, antigo, antigo))
            conn.commit()
            return cursor.rowcount
        finally:
            conn.close()


def excluir_prateleira(
    nome_prateleira: str,
    destino_hqs: Optional[str] = "Não especificada",
    excluir_hqs_junto: bool = False,
    db_path: str = DB_DEFAULT_PATH
) -> Dict[str, Any]:
    """
    Exclui uma prateleira cadastrada.
    - Se excluir_hqs_junto=True, exclui permanentemente todas as HQs alocadas nela.
    - Caso contrário, realoca as HQs associadas para a prateleira indicada em destino_hqs.
    Retorna {'sucesso': bool, 'hqs_afetadas': int}.
    """
    nome_limpo = str(nome_prateleira or "").strip()
    if not nome_limpo:
        return {"sucesso": False, "hqs_afetadas": 0}

    dest = (destino_hqs or "Não especificada").strip()

    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            hqs_afetadas = 0
            if excluir_hqs_junto:
                res_del_hqs = executar_turso_query(
                    "DELETE FROM hqs WHERE TRIM(prateleira) = ? OR prateleira = ?",
                    [nome_limpo, nome_limpo]
                )
                hqs_afetadas = res_del_hqs.rows_affected if hasattr(res_del_hqs, "rows_affected") else 0
            else:
                if dest and dest != "Não especificada":
                    executar_turso_query("INSERT OR IGNORE INTO prateleiras (nome) VALUES (?)", [dest])
                res_mov = executar_turso_query(
                    "UPDATE hqs SET prateleira = ? WHERE TRIM(prateleira) = ? OR prateleira = ?",
                    [dest, nome_limpo, nome_limpo]
                )
                hqs_afetadas = res_mov.rows_affected if hasattr(res_mov, "rows_affected") else 0

            executar_turso_query("DELETE FROM prateleiras WHERE TRIM(nome) = ? OR nome = ?", [nome_limpo, nome_limpo])
            return {"sucesso": True, "hqs_afetadas": hqs_afetadas}
        except Exception as ex:
            print(f"Erro Turso excluir_prateleira: {ex}")
            return {"sucesso": False, "hqs_afetadas": 0}
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            hqs_afetadas = 0
            if excluir_hqs_junto:
                cursor.execute(
                    "DELETE FROM hqs WHERE TRIM(prateleira) = ? OR prateleira = ?",
                    (nome_limpo, nome_limpo)
                )
                hqs_afetadas = cursor.rowcount
            else:
                if dest and dest != "Não especificada":
                    cursor.execute("INSERT OR IGNORE INTO prateleiras (nome) VALUES (?)", (dest,))
                cursor.execute(
                    "UPDATE hqs SET prateleira = ? WHERE TRIM(prateleira) = ? OR prateleira = ?",
                    (dest, nome_limpo, nome_limpo)
                )
                hqs_afetadas = cursor.rowcount

            cursor.execute("DELETE FROM prateleiras WHERE TRIM(nome) = ? OR nome = ?", (nome_limpo, nome_limpo))
            conn.commit()
            return {"sucesso": True, "hqs_afetadas": hqs_afetadas}
        except Exception as ex:
            print(f"Erro SQLite excluir_prateleira: {ex}")
            return {"sucesso": False, "hqs_afetadas": 0}
        finally:
            conn.close()


def obter_generos(db_path: str = DB_DEFAULT_PATH) -> List[str]:
    """Retorna uma lista única de gêneros cadastrados."""
    sql = "SELECT DISTINCT genero FROM hqs WHERE genero IS NOT NULL AND genero != '' ORDER BY genero ASC"
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql)
            return [r[0] for r in res.rows if r[0]]
        except Exception as ex:
            print(f"Aviso Turso obter_generos: {ex}")
            return []
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql)
            rows = cursor.fetchall()
            return [row["genero"] for row in rows]
        finally:
            conn.close()


def obter_editoras(db_path: str = DB_DEFAULT_PATH) -> List[str]:
    """Retorna uma lista única de editoras cadastradas."""
    sql = "SELECT DISTINCT editora FROM hqs WHERE editora IS NOT NULL AND TRIM(editora) != '' ORDER BY LOWER(TRIM(editora)) ASC"
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql)
            return [r[0] for r in res.rows if r[0] and str(r[0]).strip()]
        except Exception as ex:
            print(f"Aviso Turso obter_editoras: {ex}")
            return []
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql)
            rows = cursor.fetchall()
            return [row["editora"] for row in rows if row["editora"] and str(row["editora"]).strip()]
        finally:
            conn.close()



def obter_estatisticas(db_path: str = DB_DEFAULT_PATH) -> Dict[str, Any]:
    """Retorna métricas gerais da coleção em uma única consulta ultra-otimizada."""
    sql_stats = """
    SELECT 
        COUNT(*) as total_hqs,
        COUNT(DISTINCT CASE WHEN editora IS NOT NULL AND editora != '' THEN editora END) as total_edit,
        COUNT(DISTINCT CASE WHEN genero IS NOT NULL AND genero != '' THEN genero END) as total_gen,
        SUM(CASE WHEN lido = 'Lido' THEN 1 ELSE 0 END) as total_lidos,
        SUM(CASE WHEN lido = 'Lendo' THEN 1 ELSE 0 END) as total_lendo,
        AVG(CASE WHEN avaliacao > 0 THEN avaliacao ELSE NULL END) as media_aval,
        COUNT(CASE WHEN avaliacao > 0 THEN 1 ELSE NULL END) as total_avaliados
    FROM hqs
    """
    sql_prats = """
    SELECT COUNT(DISTINCT nome) as total_prat FROM (
        SELECT nome FROM prateleiras
        UNION
        SELECT DISTINCT prateleira as nome FROM hqs WHERE prateleira IS NOT NULL AND prateleira != ''
    )
    """
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql_stats)
            res_p = executar_turso_query(sql_prats)
            total_prats = res_p.rows[0][0] if res_p.rows and res_p.rows[0][0] is not None else 0
            if res.rows:
                r = res.rows[0]
                tot_hqs = r[0] or 0
                tot_lidos = r[3] or 0
                tot_lendo = r[4] or 0
                med_aval = round(float(r[5]), 1) if r[5] is not None else 0.0
                tot_nao_lidos = max(0, tot_hqs - tot_lidos - tot_lendo)
                return {
                    "total_hqs": tot_hqs,
                    "total_prateleiras": total_prats,
                    "total_editoras": r[1] or 0,
                    "total_generos": r[2] or 0,
                    "total_lidos": tot_lidos,
                    "total_lendo": tot_lendo,
                    "total_nao_lidos": tot_nao_lidos,
                    "media_avaliacao": med_aval,
                    "total_avaliados": r[6] or 0,
                }
            return {"total_hqs": 0, "total_prateleiras": total_prats, "total_editoras": 0, "total_generos": 0, "total_lidos": 0, "total_lendo": 0, "total_nao_lidos": 0, "media_avaliacao": 0.0, "total_avaliados": 0}
        except Exception as ex:
            print(f"Aviso Turso obter_estatisticas: {ex}")
            return {"total_hqs": 0, "total_prateleiras": 0, "total_editoras": 0, "total_generos": 0, "total_lidos": 0, "total_lendo": 0, "total_nao_lidos": 0, "media_avaliacao": 0.0, "total_avaliados": 0}
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql_stats)
            row = cursor.fetchone()
            cursor.execute(sql_prats)
            row_p = cursor.fetchone()
            total_prats = row_p["total_prat"] if row_p and row_p["total_prat"] is not None else 0
            if row:
                tot_hqs = row["total_hqs"] or 0
                tot_lidos = row["total_lidos"] or 0
                tot_lendo = row["total_lendo"] or 0
                med_aval = round(float(row["media_aval"]), 1) if row["media_aval"] is not None else 0.0
                tot_nao_lidos = max(0, tot_hqs - tot_lidos - tot_lendo)
                return {
                    "total_hqs": tot_hqs,
                    "total_prateleiras": total_prats,
                    "total_editoras": row["total_edit"] or 0,
                    "total_generos": row["total_gen"] or 0,
                    "total_lidos": tot_lidos,
                    "total_lendo": tot_lendo,
                    "total_nao_lidos": tot_nao_lidos,
                    "media_avaliacao": med_aval,
                    "total_avaliados": row["total_avaliados"] or 0,
                }
            return {"total_hqs": 0, "total_prateleiras": total_prats, "total_editoras": 0, "total_generos": 0, "total_lidos": 0, "total_lendo": 0, "total_nao_lidos": 0, "media_avaliacao": 0.0, "total_avaliados": 0}
        finally:
            conn.close()


def deletar_hq(hq_id: int, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Exclui um registro específico por ID."""
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query("DELETE FROM hqs WHERE id = ?", [hq_id])
            return res.rows_affected > 0
        except Exception:
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM hqs WHERE id = ?", (hq_id,))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def deletar_hqs_em_massa(hq_ids: List[int], db_path: str = DB_DEFAULT_PATH) -> int:
    """Exclui múltiplos registros de HQs em lote por ID."""
    if not hq_ids:
        return 0

    placeholders = ", ".join(["?"] * len(hq_ids))
    sql = f"DELETE FROM hqs WHERE id IN ({placeholders})"
    params = [int(i) for i in hq_ids]

    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, params)
            return res.rows_affected if hasattr(res, "rows_affected") else len(hq_ids)
        except Exception as ex:
            print(f"Erro Turso deletar_hqs_em_massa: {ex}")
            return 0
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, tuple(params))
            conn.commit()
            return cursor.rowcount
        finally:
            conn.close()


def atualizar_status_leitura_em_massa(hq_ids: List[int], novo_status: str, db_path: str = DB_DEFAULT_PATH) -> int:
    """Atualiza o status de leitura ('Lido' ou 'Não Lido') de múltiplos registros em lote."""
    if not hq_ids:
        return 0

    st = str(novo_status).strip().lower()
    if st == "lendo":
        status_limpo = "Lendo"
    elif st == "lido":
        status_limpo = "Lido"
    else:
        status_limpo = "Não Lido"
    placeholders = ", ".join(["?"] * len(hq_ids))
    sql = f"UPDATE hqs SET lido = ? WHERE id IN ({placeholders})"
    params = [status_limpo] + [int(i) for i in hq_ids]

    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, params)
            return res.rows_affected if hasattr(res, "rows_affected") else len(hq_ids)
        except Exception as ex:
            print(f"Erro Turso atualizar_status_leitura_em_massa: {ex}")
            return 0
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, tuple(params))
            conn.commit()
            return cursor.rowcount
        finally:
            conn.close()


def atualizar_prateleira_em_massa(hq_ids: List[int], nova_prateleira: str, db_path: str = DB_DEFAULT_PATH) -> int:
    """Atualiza a prateleira de múltiplos registros de HQs em lote."""
    if not hq_ids:
        return 0

    prat_limpa = str(nova_prateleira or "").strip()
    if not prat_limpa:
        return 0

    # Garante que a nova prateleira esteja registrada
    cadastrar_prateleira(prat_limpa, db_path)

    placeholders = ", ".join(["?"] * len(hq_ids))
    sql = f"UPDATE hqs SET prateleira = ? WHERE id IN ({placeholders})"
    params = [prat_limpa] + [int(i) for i in hq_ids]

    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, params)
            return res.rows_affected if hasattr(res, "rows_affected") else len(hq_ids)
        except Exception as ex:
            print(f"Erro Turso atualizar_prateleira_em_massa: {ex}")
            return 0
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, tuple(params))
            conn.commit()
            return cursor.rowcount
        finally:
            conn.close()



def obter_hq_por_id(hq_id: int, db_path: str = DB_DEFAULT_PATH) -> Optional[Dict[str, Any]]:
    """Busca os dados de uma HQ específica pelo seu ID."""
    sql = "SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, video_url, criado_em FROM hqs WHERE id = ?"
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, [hq_id])
            if res.rows:
                return dict(zip(res.columns, res.rows[0]))
            return None
        except Exception:
            return None
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (hq_id,))
            row = cursor.fetchone()
            if row:
                return dict(row)
            return None
        finally:
            conn.close()


def atualizar_video_hq(hq_id: int, video_url: str, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Atualiza a URL do vídeo animado (Firebase Storage ou caminho local) vinculado a uma HQ."""
    sql = "UPDATE hqs SET video_url = ? WHERE id = ?"
    valor = (video_url or "").strip()
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            executar_turso_query(sql, [valor, int(hq_id)])
            return True
        except Exception as e:
            print(f"Erro ao atualizar video_url no Turso: {e}")
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (valor, int(hq_id)))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def listar_hqs_com_video(filtro_texto: str = "", db_path: str = DB_DEFAULT_PATH) -> List[Dict[str, Any]]:
    """Lista todas as HQs que possuem vídeo animado salvo (video_url preenchido)."""
    where = ["video_url IS NOT NULL AND TRIM(video_url) != ''"]
    params: List[Any] = []
    if (filtro_texto or "").strip():
        like = f"%{filtro_texto.strip()}%"
        where.append("(titulo LIKE ? OR edicao LIKE ? OR editora LIKE ?)")
        params.extend([like, like, like])
    sql = (
        "SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, "
        "prateleira, lido, avaliacao, resumo, resenha, video_url, criado_em "
        f"FROM hqs WHERE {' AND '.join(where)} ORDER BY id DESC"
    )
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, params)
            return [dict(zip(res.columns, row)) for row in res.rows]
        except Exception:
            return []
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            return [dict(r) for r in cursor.fetchall()]
        finally:
            conn.close()


def sortear_edicao_do_dia(
    excluir_id: Optional[int] = None,
    data_destaque: Optional[str] = None,
    db_path: str = DB_DEFAULT_PATH,
) -> Optional[Dict[str, Any]]:
    """
    Sorteia uma HQ para destaque utilizando rotação sem repetição (Shuffle Deck).
    Evita HQs que foram destacadas recentemente para garantir variedade máxima e que todo
    o catálogo seja percorrido antes de haver repetições.
    """
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            # 1. Total de HQs
            res_total = executar_turso_query("SELECT COUNT(*) FROM hqs")
            total_hqs = int(res_total.rows[0][0]) if res_total.rows else 0
            if total_hqs == 0:
                return None

            # 2. Buscar IDs recentes no histórico
            ids_excluir = []
            if total_hqs > 1:
                limite_hist = min(max(1, total_hqs - 1), 100)
                res_hist = executar_turso_query(
                    "SELECT DISTINCT hq_id FROM historico_destaques ORDER BY id DESC LIMIT ?",
                    [limite_hist]
                )
                if res_hist.rows:
                    ids_excluir = [int(r[0]) for r in res_hist.rows if r[0] is not None]

            if excluir_id is not None and excluir_id not in ids_excluir:
                ids_excluir.append(excluir_id)

            # Se todos os IDs forem excluídos, reseta a lista para abrir novo ciclo
            if len(ids_excluir) >= total_hqs:
                ids_excluir = [excluir_id] if (excluir_id is not None and total_hqs > 1) else []

            # 3. Sortear HQ fora da lista de exclusão
            if ids_excluir:
                placeholders = ",".join(["?"] * len(ids_excluir))
                sql = f"""
                SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em
                FROM hqs
                WHERE id NOT IN ({placeholders})
                ORDER BY RANDOM()
                LIMIT 1
                """
                res = executar_turso_query(sql, ids_excluir)
            else:
                sql = """
                SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em
                FROM hqs
                ORDER BY RANDOM()
                LIMIT 1
                """
                res = executar_turso_query(sql)

            if not res.rows:
                res = executar_turso_query(
                    "SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em FROM hqs ORDER BY RANDOM() LIMIT 1"
                )

            if not res.rows:
                return None

            hq_sorteada = dict(zip(res.columns, res.rows[0]))

            # 4. Gravar no histórico de destaques
            try:
                executar_turso_query(
                    "INSERT INTO historico_destaques (hq_id, data_destaque) VALUES (?, ?)",
                    [hq_sorteada["id"], data_destaque]
                )
            except Exception as e_hist:
                print(f"Aviso ao registrar histórico de destaques (Turso): {e_hist}")

            return hq_sorteada
        except Exception as ex:
            print(f"Aviso Turso sortear_edicao_do_dia: {ex}")
            return None
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) as total FROM hqs")
            row_count = cursor.fetchone()
            total_hqs = row_count["total"] if row_count else 0
            if total_hqs == 0:
                return None

            ids_excluir = []
            if total_hqs > 1:
                limite_hist = min(max(1, total_hqs - 1), 100)
                cursor.execute(
                    "SELECT DISTINCT hq_id FROM historico_destaques ORDER BY id DESC LIMIT ?",
                    (limite_hist,)
                )
                rows_hist = cursor.fetchall()
                if rows_hist:
                    ids_excluir = [int(r["hq_id"]) for r in rows_hist if r["hq_id"] is not None]

            if excluir_id is not None and excluir_id not in ids_excluir:
                ids_excluir.append(excluir_id)

            if len(ids_excluir) >= total_hqs:
                ids_excluir = [excluir_id] if (excluir_id is not None and total_hqs > 1) else []

            if ids_excluir:
                placeholders = ",".join(["?"] * len(ids_excluir))
                sql = f"""
                SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em
                FROM hqs
                WHERE id NOT IN ({placeholders})
                ORDER BY RANDOM()
                LIMIT 1
                """
                cursor.execute(sql, tuple(ids_excluir))
            else:
                sql = """
                SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em
                FROM hqs
                ORDER BY RANDOM()
                LIMIT 1
                """
                cursor.execute(sql)

            row = cursor.fetchone()
            if not row:
                cursor.execute(
                    "SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em FROM hqs ORDER BY RANDOM() LIMIT 1"
                )
                row = cursor.fetchone()

            if not row:
                return None

            hq_sorteada = dict(row)

            try:
                cursor.execute(
                    "INSERT INTO historico_destaques (hq_id, data_destaque) VALUES (?, ?)",
                    (hq_sorteada["id"], data_destaque)
                )
                conn.commit()
            except Exception as e_hist:
                print(f"Aviso ao registrar histórico de destaques (SQLite): {e_hist}")

            return hq_sorteada
        finally:
            conn.close()


def obter_edicao_do_dia(data_str: Optional[str] = None, db_path: str = DB_DEFAULT_PATH) -> Optional[Dict[str, Any]]:
    """
    Recupera a edição do dia para a data informada (padrão: hoje no formato YYYY-MM-DD).
    Se ainda não houver uma edição sorteada para a data, realiza um novo sorteio inteligente.
    """
    if not data_str:
        data_str = datetime.now().strftime("%Y-%m-%d")

    hq_id_dia = None
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(
                "SELECT hq_id FROM historico_destaques WHERE data_destaque = ? ORDER BY id DESC LIMIT 1",
                [data_str]
            )
            if res.rows and res.rows[0][0]:
                hq_id_dia = int(res.rows[0][0])
        except Exception as ex:
            print(f"Aviso Turso obter_edicao_do_dia: {ex}")
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT hq_id FROM historico_destaques WHERE data_destaque = ? ORDER BY id DESC LIMIT 1",
                (data_str,)
            )
            row = cursor.fetchone()
            if row and row["hq_id"]:
                hq_id_dia = int(row["hq_id"])
        except Exception as ex:
            print(f"Aviso SQLite obter_edicao_do_dia: {ex}")
        finally:
            conn.close()

    if hq_id_dia is not None:
        hq = obter_hq_por_id(hq_id_dia, db_path=db_path)
        if hq:
            return hq

    return sortear_edicao_do_dia(data_destaque=data_str, db_path=db_path)


def obter_hq_aleatoria(excluir_id: Optional[int] = None, db_path: str = DB_DEFAULT_PATH) -> Optional[Dict[str, Any]]:
    """
    Busca uma HQ cadastrada aleatoriamente no banco de dados com rotação inteligente.
    Permite opcionalmente excluir um ID específico para evitar repetições consecutivas.
    """
    return sortear_edicao_do_dia(excluir_id=excluir_id, data_destaque=None, db_path=db_path)



def atualizar_hq(
    hq_id: int,
    titulo: str,
    edicao: str,
    editora: str,
    prateleira: str,
    genero: str = "Outro",
    escritor: str = "Não informado",
    ilustrador: str = "Não informado",
    lido: str = "Não Lido",
    avaliacao: int = 0,
    valor: float = 0.0,
    estado_conservacao: str = "Excelente",
    capa: str = "",
    resenha: str = "",
    resumo: str = "",
    db_path: str = DB_DEFAULT_PATH
) -> bool:
    """Atualiza os campos de um registro de HQ existente."""
    try:
        val_avaliacao = max(0, min(5, int(avaliacao or 0)))
    except (ValueError, TypeError):
        val_avaliacao = 0

    try:
        if isinstance(valor, (int, float)):
            val_valor = max(0.0, float(valor))
        else:
            s_val = str(valor or "").replace("R$", "").replace("r$", "").replace(" ", "").strip()
            if "," in s_val and "." in s_val:
                s_val = s_val.replace(".", "").replace(",", ".")
            elif "," in s_val:
                s_val = s_val.replace(",", ".")
            val_valor = max(0.0, float(s_val or 0.0))
    except (ValueError, TypeError):
        val_valor = 0.0

    sql = """
    UPDATE hqs
    SET titulo = ?, edicao = ?, editora = ?, genero = ?, escritor = ?, ilustrador = ?, prateleira = ?, lido = ?, avaliacao = ?, valor = ?, estado_conservacao = ?, capa = ?, resenha = ?, resumo = ?
    WHERE id = ?
    """
    params = [
        titulo.strip(),
        edicao.strip(),
        editora.strip(),
        genero.strip(),
        escritor.strip(),
        ilustrador.strip(),
        prateleira.strip(),
        lido.strip(),
        val_avaliacao,
        val_valor,
        estado_conservacao.strip(),
        (obter_hq_por_id(hq_id, db_path) or {}).get("capa", capa.strip()) if capa.strip() in _THUMB_STRINGS_SET else _normalizar_capa_para_persistencia(capa.strip(), db_path=db_path, prefixo=f"hq_{hq_id}"),
        resenha.strip(),
        resumo.strip(),
        hq_id
    ]

    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, params)
            return res.rows_affected > 0
        except Exception:
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, tuple(params))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def definir_capa(hq_id: int, capa: str, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Salva diretamente a imagem/foto da capa de uma HQ."""
    sql = "UPDATE hqs SET capa = ? WHERE id = ?"
    url_clean = _normalizar_capa_para_persistencia(capa, db_path=db_path, prefixo=f"hq_{hq_id}")
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, [url_clean, hq_id])
            return res.rows_affected > 0
        except Exception:
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (url_clean, hq_id))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def definir_valor(hq_id: int, valor: float, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Atualiza diretamente o valor (preço) de uma HQ."""
    try:
        if isinstance(valor, (int, float)):
            val_num = max(0.0, float(valor))
        else:
            s_val = str(valor or "").replace("R$", "").replace("r$", "").replace(" ", "").strip()
            if "," in s_val and "." in s_val:
                s_val = s_val.replace(".", "").replace(",", ".")
            elif "," in s_val:
                s_val = s_val.replace(",", ".")
            val_num = max(0.0, float(s_val or 0.0))
    except (ValueError, TypeError):
        val_num = 0.0

    sql = "UPDATE hqs SET valor = ? WHERE id = ?"
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, [val_num, hq_id])
            return res.rows_affected > 0
        except Exception:
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (val_num, hq_id))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def remover_capa_hq(hq_id: int, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Remove a foto da capa de uma HQ cadastrada."""
    return definir_capa(hq_id, "", db_path)


def definir_avaliacao(hq_id: int, avaliacao: int, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Atualiza diretamente a nota/avaliação de uma HQ (1 a 5, ou 0 para sem avaliação)."""
    try:
        val_avaliacao = max(0, min(5, int(avaliacao or 0)))
    except (ValueError, TypeError):
        val_avaliacao = 0

    sql = "UPDATE hqs SET avaliacao = ? WHERE id = ?"
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, [val_avaliacao, hq_id])
            return res.rows_affected > 0
        except Exception:
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (val_avaliacao, hq_id))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def definir_resenha(hq_id: int, resenha: str, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Atualiza diretamente a resenha/opinião de uma HQ."""
    sql = "UPDATE hqs SET resenha = ? WHERE id = ?"
    resenha_clean = (resenha or "").strip()
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, [resenha_clean, hq_id])
            return res.rows_affected > 0
        except Exception:
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (resenha_clean, hq_id))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def definir_resumo(hq_id: int, resumo: str, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Atualiza diretamente o resumo/sinopse da história de uma HQ."""
    sql = "UPDATE hqs SET resumo = ? WHERE id = ?"
    resumo_clean = (resumo or "").strip()
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, [resumo_clean, hq_id])
            return res.rows_affected > 0
        except Exception:
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (resumo_clean, hq_id))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def definir_escritor_ilustrador(hq_id: int, escritor: str, ilustrador: str, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Atualiza diretamente o escritor/roteirista e o ilustrador/arte de uma HQ."""
    sql = "UPDATE hqs SET escritor = ?, ilustrador = ? WHERE id = ?"
    escritor_clean = (escritor or "Não informado").strip()
    ilustrador_clean = (ilustrador or "Não informado").strip()
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, [escritor_clean, ilustrador_clean, hq_id])
            return res.rows_affected > 0
        except Exception:
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (escritor_clean, ilustrador_clean, hq_id))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def definir_link_edicao(hq_id: int, link_edicao: str, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Atualiza diretamente a URL oficial da página da edição no Guia dos Quadrinhos."""
    sql = "UPDATE hqs SET link_edicao = ? WHERE id = ?"
    link_clean = (link_edicao or "").strip()
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, [link_clean, int(hq_id)])
            return res.rows_affected > 0
        except Exception:
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (link_clean, int(hq_id)))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()



def definir_status_leitura(hq_id: int, status: str, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Atualiza diretamente o status de leitura de uma HQ ('Lido', 'Lendo', 'Não Lido')."""
    st_val = str(status or "").strip()
    if st_val.lower() == "lendo":
        status_limpo = "Lendo"
    elif st_val.lower() == "lido":
        status_limpo = "Lido"
    else:
        status_limpo = "Não Lido"

    sql = "UPDATE hqs SET lido = ? WHERE id = ?"
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, [status_limpo, hq_id])
            return res.rows_affected > 0
        except Exception as ex:
            print(f"Erro Turso definir_status_leitura: {ex}")
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (status_limpo, hq_id))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def obter_hqs_em_leitura(db_path: str = DB_DEFAULT_PATH) -> List[Dict[str, Any]]:
    """Retorna a lista de todas as HQs com status 'Lendo' ordenadas pelas mais recentes."""
    sql = "SELECT id, capa, titulo, edicao, editora, genero, escritor, ilustrador, prateleira, lido, avaliacao, valor, estado_conservacao, resumo, resenha, criado_em FROM hqs WHERE lido = 'Lendo' ORDER BY id DESC"
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql)
            hqs = []
            for row in res.rows:
                hqs.append({
                    "id": row[0],
                    "capa": row[1] or "",
                    "titulo": row[2],
                    "edicao": row[3] or "",
                    "editora": row[4] or "",
                    "genero": row[5] or "Outro",
                    "escritor": row[6] or "Não informado",
                    "ilustrador": row[7] or "Não informado",
                    "prateleira": row[8] or "",
                    "lido": row[9] or "Lendo",
                    "avaliacao": row[10] or 0,
                    "valor": row[11] or 0.0,
                    "estado_conservacao": row[12] or "Excelente",
                    "resumo": row[13] or "",
                    "resenha": row[14] or "",
                    "criado_em": row[15] or ""
                })
            return hqs
        except Exception as ex:
            print(f"Aviso Turso obter_hqs_em_leitura: {ex}")
            return []
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql)
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()


def alternar_status_leitura(hq_id: int, novo_status: Optional[str] = None, db_path: str = DB_DEFAULT_PATH) -> Optional[str]:
    """Alterna o status de leitura ou define um status específico."""
    if novo_status and (novo_status.endswith(".db") or "/" in novo_status or "\\" in novo_status or novo_status.startswith("test_")):
        db_path = novo_status
        novo_status = None

    hq = obter_hq_por_id(hq_id, db_path)
    if not hq:
        return None
    
    if novo_status:
        st_low = str(novo_status).strip().lower()
        if st_low == "lendo":
            status_final = "Lendo"
        elif st_low == "lido":
            status_final = "Lido"
        else:
            status_final = "Não Lido"
    else:
        atual = hq.get("lido") or "Não Lido"
        if atual == "Lido":
            status_final = "Não Lido"
        else:
            status_final = "Lido"

    definir_status_leitura(hq_id, status_final, db_path=db_path)
    return status_final


def obter_contexto_hqs_para_chat(db_path: str = DB_DEFAULT_PATH) -> List[Dict[str, Any]]:
    """Retorna todas as HQs do banco em formato de lista de dicionários para alimentar o chatbot."""
    sig = _obter_assinatura_db(db_path)
    if sig in _CHAT_CTX_CACHE:
        return list(_CHAT_CTX_CACHE[sig])
    df_ou_lista = listar_todas_hqs(db_path=db_path)
    if pd is not None and isinstance(df_ou_lista, pd.DataFrame):
        df_sem_capa = df_ou_lista.drop(columns=["capa"], errors="ignore")
        res_ctx = df_sem_capa.to_dict(orient="records")
        _CHAT_CTX_CACHE.clear()
        _CHAT_CTX_CACHE[sig] = res_ctx
        return list(res_ctx)
    if pd is not None and isinstance(df_ou_lista, pd.DataFrame):
        return df_ou_lista.to_dict(orient="records")
    elif isinstance(df_ou_lista, list):
        return df_ou_lista
    return []


def obter_todos_quadrinhos(db_path: str = DB_DEFAULT_PATH) -> List[Dict[str, Any]]:
    """Retorna todas as HQs em formato de lista de dicionários (alias para contexto)."""
    return obter_contexto_hqs_para_chat(db_path=db_path)



# -------------------------------------------------------------
# FUNÇÕES DA LISTA DE DESEJOS (WISHLIST)
# -------------------------------------------------------------
def adicionar_item_lista_desejos(
    titulo: str,
    edicao: str = "",
    editora: str = "",
    melhor_preco: float = 0.0,
    melhor_loja: str = "",
    link_oferta: str = "",
    observacoes: str = "",
    db_path: str = DB_DEFAULT_PATH
) -> int:
    """Insere um novo título na Lista de Desejos."""
    tit_clean = (titulo or "").strip()
    if not tit_clean:
        return 0

    ed_clean = (edicao or "").strip()
    edit_clean = (editora or "").strip()
    loja_clean = (melhor_loja or "").strip()
    link_clean = (link_oferta or "").strip()
    obs_clean = (observacoes or "").strip()
    try:
        preco_val = float(melhor_preco or 0.0)
    except (ValueError, TypeError):
        preco_val = 0.0

    sql = """
    INSERT INTO lista_desejos (titulo, edicao, editora, melhor_preco, melhor_loja, link_oferta, observacoes)
    VALUES (?, ?, ?, ?, ?, ?, ?)
    """
    params = [tit_clean, ed_clean, edit_clean, preco_val, loja_clean, link_clean, obs_clean]

    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            executar_turso_query(sql, params)
            res_id = executar_turso_query("SELECT last_insert_rowid()").rows[0][0]
            return int(res_id) if res_id else 1
        except Exception as e:
            print(f"Erro ao adicionar na lista de desejos (Turso): {e}")
            return 0
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, tuple(params))
            conn.commit()
            return cursor.lastrowid or 0
        finally:
            conn.close()


def listar_lista_desejos(db_path: str = DB_DEFAULT_PATH) -> Any:
    """Retorna todos os itens da Lista de Desejos."""
    sql = "SELECT id, titulo, edicao, editora, melhor_preco, melhor_loja, link_oferta, observacoes, criado_em FROM lista_desejos ORDER BY id DESC"
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql)
            rows = [dict(zip(res.columns, r)) for r in res.rows]
            if pd is not None:
                return pd.DataFrame(rows)
            return rows
        except Exception:
            return pd.DataFrame() if pd is not None else []
    else:
        conn = get_sqlite_connection(db_path)
        try:
            if pd is not None:
                return pd.read_sql_query(sql, conn)
            else:
                cursor = conn.cursor()
                cursor.execute(sql)
                rows = cursor.fetchall()
                return [dict(row) for row in rows]
        finally:
            conn.close()


def deletar_item_lista_desejos(item_id: int, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Remove um item da Lista de Desejos."""
    sql = "DELETE FROM lista_desejos WHERE id = ?"
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, [item_id])
            return res.rows_affected > 0
        except Exception:
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (item_id,))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


def obter_item_lista_desejos(item_id: int, db_path: str = DB_DEFAULT_PATH) -> Optional[Dict[str, Any]]:
    """Obtém um item específico da Lista de Desejos por ID."""
    sql = "SELECT id, titulo, edicao, editora, melhor_preco, melhor_loja, link_oferta, observacoes, criado_em FROM lista_desejos WHERE id = ?"
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, [item_id])
            if res.rows:
                return dict(zip(res.columns, res.rows[0]))
            return None
        except Exception:
            return None
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, (item_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def atualizar_item_lista_desejos(
    item_id: int,
    titulo: Optional[str] = None,
    edicao: Optional[str] = None,
    editora: Optional[str] = None,
    melhor_preco: Optional[float] = None,
    melhor_loja: Optional[str] = None,
    link_oferta: Optional[str] = None,
    observacoes: Optional[str] = None,
    db_path: str = DB_DEFAULT_PATH
) -> bool:
    """Atualiza os campos de um item da Lista de Desejos."""
    campos = []
    valores = []

    if titulo is not None:
        campos.append("titulo = ?")
        valores.append(str(titulo).strip())
    if edicao is not None:
        campos.append("edicao = ?")
        valores.append(str(edicao).strip())
    if editora is not None:
        campos.append("editora = ?")
        valores.append(str(editora).strip())
    if melhor_preco is not None:
        try:
            preco_num = float(melhor_preco)
        except (ValueError, TypeError):
            preco_num = 0.0
        campos.append("melhor_preco = ?")
        valores.append(preco_num)
    if melhor_loja is not None:
        campos.append("melhor_loja = ?")
        valores.append(str(melhor_loja).strip())
    if link_oferta is not None:
        campos.append("link_oferta = ?")
        valores.append(str(link_oferta).strip())
    if observacoes is not None:
        campos.append("observacoes = ?")
        valores.append(str(observacoes).strip())

    if not campos:
        return False

    valores.append(item_id)
    sql = f"UPDATE lista_desejos SET {', '.join(campos)} WHERE id = ?"

    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            res = executar_turso_query(sql, valores)
            return res.rows_affected > 0
        except Exception as e:
            print(f"Erro ao atualizar lista de desejos (Turso): {e}")
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql, tuple(valores))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()


# -------------------------------------------------------------
# AUDITORIA & LIMPEZA DE DUPLICATAS NO ACERVO
# -------------------------------------------------------------
def excluir_hq_por_id(hq_id: int, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Exclui permanentemente uma HQ do banco de dados e remove do histórico de destaques."""
    sql_del = "DELETE FROM hqs WHERE id = ?"
    sql_hist = "DELETE FROM historico_destaques WHERE hq_id = ?"
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        try:
            executar_turso_query(sql_hist, [hq_id])
            res = executar_turso_query(sql_del, [hq_id])
            return res.rows_affected > 0
        except Exception as ex:
            print(f"Erro Turso excluir_hq_por_id: {ex}")
            return False
    else:
        conn = get_sqlite_connection(db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(sql_hist, (hq_id,))
            cursor.execute(sql_del, (hq_id,))
            conn.commit()
            return cursor.rowcount > 0
        except Exception as ex:
            print(f"Erro SQLite excluir_hq_por_id: {ex}")
            return False
        finally:
            conn.close()


def mesclar_hqs(hq_id_manter: int, hq_id_remover: int, db_path: str = DB_DEFAULT_PATH) -> bool:
    """
    Mescla duas HQs duplicadas:
    Preserva no registro que será mantido as melhores informações (capa, avaliação, resenha, valor, status de leitura)
    e exclui o registro duplicado.
    """
    hq_manter = obter_hq_por_id(hq_id_manter, db_path=db_path)
    hq_remover = obter_hq_por_id(hq_id_remover, db_path=db_path)

    if not hq_manter or not hq_remover:
        return False

    # Combina as melhores informações
    capa_final = hq_manter.get("capa") or hq_remover.get("capa") or ""
    resumo_final = hq_manter.get("resumo") or hq_remover.get("resumo") or ""
    resenha_final = hq_manter.get("resenha") or hq_remover.get("resenha") or ""

    # Status de leitura: se um estiver "Lido", preserva "Lido"
    status_manter = hq_manter.get("lido") or "Não Lido"
    status_remover = hq_remover.get("lido") or "Não Lido"
    if status_manter == "Lido" or status_remover == "Lido":
        status_final = "Lido"
    elif status_manter == "Lendo" or status_remover == "Lendo":
        status_final = "Lendo"
    else:
        status_final = "Não Lido"

    # Avaliação: maior nota
    aval_manter = int(hq_manter.get("avaliacao") or 0)
    aval_remover = int(hq_remover.get("avaliacao") or 0)
    aval_final = max(aval_manter, aval_remover)

    # Valor: maior valor
    val_manter = float(hq_manter.get("valor") or 0.0)
    val_remover = float(hq_remover.get("valor") or 0.0)
    val_final = max(val_manter, val_remover)

    # Gênero, Escritor, Ilustrador
    genero_final = hq_manter.get("genero") if (hq_manter.get("genero") and hq_manter.get("genero") != "Outro") else hq_remover.get("genero") or "Outro"
    escritor_final = hq_manter.get("escritor") if (hq_manter.get("escritor") and hq_manter.get("escritor") != "Não informado") else hq_remover.get("escritor") or "Não informado"
    ilustrador_final = hq_manter.get("ilustrador") if (hq_manter.get("ilustrador") and hq_manter.get("ilustrador") != "Não informado") else hq_remover.get("ilustrador") or "Não informado"

    # Atualiza o registro a ser mantido
    atualizar_hq(
        hq_id=hq_id_manter,
        titulo=hq_manter.get("titulo", ""),
        edicao=hq_manter.get("edicao", ""),
        editora=hq_manter.get("editora", ""),
        prateleira=hq_manter.get("prateleira", "Não especificada"),
        genero=genero_final,
        escritor=escritor_final,
        ilustrador=ilustrador_final,
        lido=status_final,
        avaliacao=aval_final,
        valor=val_final,
        estado_conservacao=hq_manter.get("estado_conservacao", "Excelente"),
        capa=capa_final,
        resenha=resenha_final,
        resumo=resumo_final,
        db_path=db_path
    )

    # Exclui o duplicado
    return excluir_hq_por_id(hq_id_remover, db_path=db_path)


def identificar_duplicatas_no_acervo(db_path: str = DB_DEFAULT_PATH) -> List[Dict[str, Any]]:
    """
    Varre todo o acervo de quadrinhos em busca de possíveis duplicidades com alta performance O(N).
    Retorna uma lista de grupos de duplicatas, cada um contendo as HQs repetidas e o motivo.
    """
    acervo_raw = listar_todas_hqs(db_path=db_path)
    if hasattr(acervo_raw, "to_dict"):
        hqs = acervo_raw.to_dict(orient="records")
    elif isinstance(acervo_raw, list):
        hqs = acervo_raw
    else:
        hqs = []

    if not hqs or len(hqs) < 2:
        return []

    grupos_duplicatas: Dict[str, Dict[str, Any]] = {}
    hqs_processadas_ids = set()

    # 1. Agrupamento por Título e Edição Normalizados (Duplicatas Exatas / Quase Exatas) - O(N)
    mapa_por_chave: Dict[tuple, List[Dict[str, Any]]] = {}
    for h in hqs:
        tit_norm, ed_norm = normalizar_titulo_e_edicao(h.get("titulo"), h.get("edicao"))
        chave = (tit_norm, ed_norm)
        if chave not in mapa_por_chave:
            mapa_por_chave[chave] = []
        mapa_por_chave[chave].append(h)

    for (tit_n, ed_n), lista in mapa_por_chave.items():
        if len(lista) > 1:
            id_grupo = f"exata_{tit_n}_{ed_n}"
            tit_exemplo = lista[0].get("titulo") or tit_n
            ed_exemplo = lista[0].get("edicao") or ed_n
            grupos_duplicatas[id_grupo] = {
                "grupo_id": id_grupo,
                "titulo_base": tit_exemplo,
                "edicao_base": ed_exemplo,
                "tipo": "Exata",
                "motivo": f"Mesmo Título ('{tit_exemplo}') e Edição ('{ed_exemplo}') cadastrados {len(lista)} vezes.",
                "hqs": lista
            }
            for h in lista:
                hqs_processadas_ids.add(h["id"])

    # 2. Varredura por Baldes Indexados (Edição + Primeiro Token/Prefixo) para Similaridade JEV rápida
    hqs_restantes = [h for h in hqs if h["id"] not in hqs_processadas_ids]
    if hqs_restantes:
        baldes_edicao: Dict[str, List[Dict[str, Any]]] = {}
        for h in hqs_restantes:
            _, ed_norm = normalizar_titulo_e_edicao(h.get("titulo"), h.get("edicao"))
            if ed_norm not in baldes_edicao:
                baldes_edicao[ed_norm] = []
            baldes_edicao[ed_norm].append(h)

        for ed_k, lista_ed in baldes_edicao.items():
            if len(lista_ed) < 2:
                continue

            # Compara apenas dentro do mesmo volume/edição com triagem rápida de similaridade
            n_ed = len(lista_ed)
            for i in range(n_ed):
                h1 = lista_ed[i]
                if h1["id"] in hqs_processadas_ids:
                    continue

                t1_norm, _ = normalizar_titulo_e_edicao(h1.get("titulo"), h1.get("edicao"))
                t1_primeira_palavra = t1_norm.split()[0] if t1_norm.split() else ""
                similares = [h1]

                for j in range(i + 1, n_ed):
                    h2 = lista_ed[j]
                    if h2["id"] in hqs_processadas_ids:
                        continue

                    t2_norm, _ = normalizar_titulo_e_edicao(h2.get("titulo"), h2.get("edicao"))
                    t2_primeira_palavra = t2_norm.split()[0] if t2_norm.split() else ""

                    # Triagem rápida de blocking antes de rodar JEV
                    if t1_primeira_palavra == t2_primeira_palavra or (len(t1_norm) >= 4 and len(t2_norm) >= 4 and t1_norm[:3] == t2_norm[:3]):
                        decisao = jev_engine.decidir_duplicata_probabilistica(
                            {"titulo": h2.get("titulo", ""), "edicao": h2.get("edicao", ""), "editora": h2.get("editora", "")},
                            [h1],
                            threshold_auto=0.85
                        )
                        if decisao.is_duplicate:
                            similares.append(h2)

                if len(similares) > 1:
                    id_grupo = f"similar_{h1['id']}"
                    grupos_duplicatas[id_grupo] = {
                        "grupo_id": id_grupo,
                        "titulo_base": h1.get("titulo", ""),
                        "edicao_base": h1.get("edicao", ""),
                        "tipo": "Similar",
                        "motivo": f"Títulos com grafia muito semelhante na mesma edição detectados pelo motor JEV.",
                        "hqs": similares
                    }
                    for h in similares:
                        hqs_processadas_ids.add(h["id"])

    resultado = list(grupos_duplicatas.values())
    resultado.sort(key=lambda g: (0 if g["tipo"] == "Exata" else 1, -len(g["hqs"])))
    return resultado


def sincronizar_turso_para_local(
    db_destino_path: str = DB_DEFAULT_PATH,
    fazer_backup_previo: bool = True,
    tamanho_lote: int = 500,
    progresso_callback: Optional[Any] = None
) -> Dict[str, Any]:
    """
    Sincroniza todos os dados do Turso Cloud para o banco de dados SQLite local (hqs_inventario.db).
    Gera automaticamente uma cópia de segurança antes da sincronização.
    """
    url, token = get_turso_credentials(ignorar_flag_local=True)
    if not url or not token:
        raise ValueError("Turso Cloud não está configurado. Verifique TURSO_DATABASE_URL e TURSO_AUTH_TOKEN no arquivo .env.")

    inicio_t = time.time()
    backup_path = None

    # 1. Backup de segurança do banco local pré-existente
    if fazer_backup_previo and os.path.exists(db_destino_path) and os.path.getsize(db_destino_path) > 0:
        dir_nome = os.path.dirname(db_destino_path) or "."
        base_nome = os.path.basename(db_destino_path)
        nome_puro, ext = os.path.splitext(base_nome)
        ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = os.path.join(dir_nome, f"{nome_puro}_backup_{ts_str}{ext}")
        shutil.copy2(db_destino_path, backup_path)

    # 2. Garante que o banco de destino local existe com todas as tabelas e colunas
    init_db(db_destino_path, force=True)

    conn_local = get_sqlite_connection(db_destino_path)
    cur_local = conn_local.cursor()

    totais = {
        "hqs": 0,
        "prateleiras": 0,
        "lista_desejos": 0,
        "historico_destaques": 0,
        "backup_path": backup_path,
        "tempo_segundos": 0.0
    }

    try:
        cur_local.execute("BEGIN TRANSACTION")

        # A) Prateleiras
        res_prat = executar_turso_query("SELECT id, nome, criado_em FROM prateleiras", ignorar_flag_local=True)
        cur_local.execute("DELETE FROM prateleiras")
        if res_prat.rows:
            cur_local.executemany(
                "INSERT INTO prateleiras (id, nome, criado_em) VALUES (?, ?, ?)",
                [(r["id"], r["nome"], r["criado_em"]) for r in res_prat.rows]
            )
        totais["prateleiras"] = len(res_prat.rows)

        # B) Lista de Desejos
        res_desejos = executar_turso_query(
            "SELECT id, titulo, edicao, editora, melhor_preco, melhor_loja, link_oferta, observacoes, criado_em FROM lista_desejos",
            ignorar_flag_local=True
        )
        cur_local.execute("DELETE FROM lista_desejos")
        if res_desejos.rows:
            cur_local.executemany(
                """INSERT INTO lista_desejos 
                   (id, titulo, edicao, editora, melhor_preco, melhor_loja, link_oferta, observacoes, criado_em) 
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [(r["id"], r["titulo"], r["edicao"], r["editora"], r["melhor_preco"], 
                  r["melhor_loja"], r["link_oferta"], r["observacoes"], r["criado_em"]) for r in res_desejos.rows]
            )
        totais["lista_desejos"] = len(res_desejos.rows)

        # C) Histórico de Destaques
        res_hist = executar_turso_query(
            "SELECT id, hq_id, data_destaque, criado_em FROM historico_destaques",
            ignorar_flag_local=True
        )
        cur_local.execute("DELETE FROM historico_destaques")
        if res_hist.rows:
            cur_local.executemany(
                "INSERT INTO historico_destaques (id, hq_id, data_destaque, criado_em) VALUES (?, ?, ?, ?)",
                [(r["id"], r["hq_id"], r["data_destaque"], r["criado_em"]) for r in res_hist.rows]
            )
        totais["historico_destaques"] = len(res_hist.rows)

        # D) HQs (Tabela principal com paginação)
        cur_local.execute("DELETE FROM hqs")

        cur_local.execute("PRAGMA table_info(hqs)")
        cols_locais = [row["name"] for row in cur_local.fetchall()]

        res_count = executar_turso_query("SELECT COUNT(*) FROM hqs", ignorar_flag_local=True)
        total_hqs = res_count.rows[0][0] if res_count.rows else 0

        campos_canonicos = [
            "id", "titulo", "edicao", "editora", "genero", "escritor", "ilustrador",
            "prateleira", "lido", "avaliacao", "valor", "estado_conservacao",
            "capa", "resenha", "resumo", "link_edicao", "criado_em"
        ]
        campos_inserir = [c for c in campos_canonicos if c in cols_locais]
        placeholders = ", ".join(["?"] * len(campos_inserir))
        sql_insert_hqs = f"INSERT INTO hqs ({', '.join(campos_inserir)}) VALUES ({placeholders})"

        offset = 0
        hqs_inseridas = 0

        while offset < total_hqs:
            limite_atual = min(tamanho_lote, total_hqs - offset)
            res_lote = executar_turso_query(
                f"SELECT * FROM hqs ORDER BY id LIMIT {limite_atual} OFFSET {offset}",
                ignorar_flag_local=True
            )
            if not res_lote.rows:
                break

            registros_para_lote = []
            for r in res_lote.rows:
                linha = [r.get(col) for col in campos_inserir]
                registros_para_lote.append(linha)

            cur_local.executemany(sql_insert_hqs, registros_para_lote)
            hqs_inseridas += len(registros_para_lote)
            offset += len(registros_para_lote)

            if progresso_callback:
                progresso_callback(hqs_inseridas, total_hqs)

        conn_local.commit()
        totais["hqs"] = hqs_inseridas
        totais["tempo_segundos"] = round(time.time() - inicio_t, 2)
        return totais

    except Exception as e:
        conn_local.rollback()
        raise e
    finally:
        conn_local.close()


def sincronizar_local_para_turso(
    db_origem_path: str = DB_DEFAULT_PATH,
    fazer_backup_turso_previo: bool = True,
    tamanho_lote: int = 100,
    progresso_callback: Optional[Any] = None
) -> Dict[str, Any]:
    """
    Sincroniza todos os dados do banco SQLite local para o Turso Cloud (Nuvem).
    Antes de sobrescrever o Turso, pode criar um backup local do estado anterior da nuvem.
    """
    url, token = get_turso_credentials(ignorar_flag_local=True)
    if not url or not token:
        raise ValueError("Turso Cloud não está configurado. Verifique TURSO_DATABASE_URL e TURSO_AUTH_TOKEN no arquivo .env.")

    if not os.path.exists(db_origem_path):
        raise FileNotFoundError(f"Banco de dados local não encontrado em: {db_origem_path}")

    inicio_t = time.time()
    backup_turso_path = None

    # 1. Faz backup de segurança do estado atual do Turso Cloud antes de sobrescrever
    if fazer_backup_turso_previo:
        try:
            ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_turso_path = os.path.join(
                os.path.dirname(db_origem_path) or ".",
                f"turso_backup_previo_{ts_str}.db"
            )
            # Baixa a nuvem para o arquivo de backup local
            sincronizar_turso_para_local(
                db_destino_path=backup_turso_path,
                fazer_backup_previo=False,
                tamanho_lote=150
            )
        except Exception as e_bkp:
            print(f"Aviso: Não foi possível criar backup prévio do Turso: {e_bkp}")
            backup_turso_path = None

    # 2. Conecta ao banco SQLite local para ler os dados
    conn_local = get_sqlite_connection(db_origem_path)
    cur_local = conn_local.cursor()

    totais = {
        "hqs": 0,
        "prateleiras": 0,
        "lista_desejos": 0,
        "historico_destaques": 0,
        "corpus_obras": 0,
        "corpus_caches": 0,
        "guias_narrativos": 0,
        "backup_turso_path": backup_turso_path,
        "tempo_segundos": 0.0
    }

    try:
        # Garante schema inicializado no Turso
        init_db(force=True)

        # 3. Limpa as tabelas no Turso
        limpar_stmts = [
            ("DELETE FROM hqs", []),
            ("DELETE FROM prateleiras", []),
            ("DELETE FROM lista_desejos", []),
            ("DELETE FROM historico_destaques", []),
            ("DELETE FROM corpus_obras", []),
            ("DELETE FROM corpus_caches", []),
            ("DELETE FROM guias_narrativos", []),
        ]
        executar_turso_batch(limpar_stmts, ignorar_flag_local=True)

        # 4. Prateleiras
        cur_local.execute("SELECT id, nome, criado_em FROM prateleiras")
        prat_rows = cur_local.fetchall()
        if prat_rows:
            prat_stmts = [
                ("INSERT INTO prateleiras (id, nome, criado_em) VALUES (?, ?, ?)", [r["id"], r["nome"], r["criado_em"]])
                for r in prat_rows
            ]
            for i in range(0, len(prat_stmts), tamanho_lote):
                executar_turso_batch(prat_stmts[i:i + tamanho_lote], ignorar_flag_local=True)
        totais["prateleiras"] = len(prat_rows)

        # 5. Lista de Desejos
        cur_local.execute("SELECT id, titulo, edicao, editora, melhor_preco, melhor_loja, link_oferta, observacoes, criado_em FROM lista_desejos")
        desejos_rows = cur_local.fetchall()
        if desejos_rows:
            desejos_stmts = [
                (
                    """INSERT INTO lista_desejos 
                       (id, titulo, edicao, editora, melhor_preco, melhor_loja, link_oferta, observacoes, criado_em)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    [r["id"], r["titulo"], r["edicao"], r["editora"], r["melhor_preco"],
                     r["melhor_loja"], r["link_oferta"], r["observacoes"], r["criado_em"]]
                )
                for r in desejos_rows
            ]
            for i in range(0, len(desejos_stmts), tamanho_lote):
                executar_turso_batch(desejos_stmts[i:i + tamanho_lote], ignorar_flag_local=True)
        totais["lista_desejos"] = len(desejos_rows)

        # 6. Histórico de Destaques
        cur_local.execute("SELECT id, hq_id, data_destaque, criado_em FROM historico_destaques")
        hist_rows = cur_local.fetchall()
        if hist_rows:
            hist_stmts = [
                ("INSERT INTO historico_destaques (id, hq_id, data_destaque, criado_em) VALUES (?, ?, ?, ?)",
                 [r["id"], r["hq_id"], r["data_destaque"], r["criado_em"]])
                for r in hist_rows
            ]
            for i in range(0, len(hist_stmts), tamanho_lote):
                executar_turso_batch(hist_stmts[i:i + tamanho_lote], ignorar_flag_local=True)
        totais["historico_destaques"] = len(hist_rows)

        # 7. HQs (Tabela principal)
        campos_turso = [
            "id", "titulo", "edicao", "editora", "genero", "escritor", "ilustrador",
            "prateleira", "lido", "avaliacao", "valor", "estado_conservacao",
            "capa", "resenha", "resumo", "link_edicao", "criado_em"
        ]
        placeholders = ", ".join(["?"] * len(campos_turso))
        sql_insert_hq = f"INSERT INTO hqs ({', '.join(campos_turso)}) VALUES ({placeholders})"

        cur_local.execute("SELECT COUNT(*) FROM hqs")
        total_hqs = cur_local.fetchone()[0]

        cur_local.execute("SELECT * FROM hqs ORDER BY id ASC")
        hqs_enviadas = 0

        while True:
            lote = cur_local.fetchmany(tamanho_lote)
            if not lote:
                break

            stmts_lote = []
            bytes_lote = 0
            for r in lote:
                vals = [r[col] if col in r.keys() else None for col in campos_turso]
                peso_r = sum(len(str(v)) for v in vals if v is not None)
                if stmts_lote and (bytes_lote + peso_r > 1_500_000):
                    executar_turso_batch(stmts_lote, ignorar_flag_local=True)
                    stmts_lote = []
                    bytes_lote = 0
                stmts_lote.append((sql_insert_hq, vals))
                bytes_lote += peso_r
            if stmts_lote:
                executar_turso_batch(stmts_lote, ignorar_flag_local=True)
            hqs_enviadas += len(lote)

            if progresso_callback:
                progresso_callback(hqs_enviadas, total_hqs)

        totais["hqs"] = hqs_enviadas

        # 8. Curador Narrativo (corpus_obras, corpus_caches, guias_narrativos)
        tabelas_cn = [
            (
                "corpus_obras",
                [
                    "id", "slug", "titulo", "autor", "formato", "arquivo_origem",
                    "caminho_texto_ancorado", "texto_ancorado_b64", "hash_sha256",
                    "total_paragrafos", "total_secoes", "tokens_estimados", "criado_em",
                ],
            ),
            (
                "corpus_caches",
                [
                    "id", "nome_biblioteca", "obras_ids_json", "corpus_hash",
                    "cache_name", "modelo", "total_tokens", "expira_em", "status", "criado_em",
                ],
            ),
            (
                "guias_narrativos",
                [
                    "id", "hq_id", "obra_ficcao", "recorte_leitura", "biblioteca_nome",
                    "lente_analise", "modelo_usado", "usou_cache", "guia_json", "criado_em",
                ],
            ),
        ]
        for nome_tbl, cols_tbl in tabelas_cn:
            cur_local.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name = ?",
                (nome_tbl,),
            )
            if not cur_local.fetchone():
                continue
            cur_local.execute(f"SELECT * FROM {nome_tbl} ORDER BY id ASC")
            rows_tbl = cur_local.fetchall()
            ph_tbl = ", ".join(["?"] * len(cols_tbl))
            sql_ins_tbl = f"INSERT INTO {nome_tbl} ({', '.join(cols_tbl)}) VALUES ({ph_tbl})"
            stmts_tbl = []
            bytes_tbl = 0
            for r in rows_tbl:
                vals = [r[col] if col in r.keys() else None for col in cols_tbl]
                peso_r = sum(len(str(v)) for v in vals if v is not None)
                if stmts_tbl and (bytes_tbl + peso_r > 1_500_000):
                    executar_turso_batch(stmts_tbl, ignorar_flag_local=True)
                    stmts_tbl = []
                    bytes_tbl = 0
                stmts_tbl.append((sql_ins_tbl, vals))
                bytes_tbl += peso_r
            if stmts_tbl:
                executar_turso_batch(stmts_tbl, ignorar_flag_local=True)
            totais[nome_tbl] = len(rows_tbl)

        totais["tempo_segundos"] = round(time.time() - inicio_t, 2)
        return totais

    finally:
        conn_local.close()


# =====================================================================
# CURADOR NARRATIVO — CORPUS FILOSÓFICO, CACHES E GUIAS COMENTADOS
# =====================================================================

def _exec_cn_select(sql: str, params: Optional[List[Any]] = None, db_path: str = DB_DEFAULT_PATH) -> List[Dict[str, Any]]:
    params = params or []
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        res = executar_turso_query(sql, params)
        return [dict(zip(res.columns, r)) for r in res.rows]
    conn = get_sqlite_connection(db_path)
    try:
        cur = conn.cursor()
        cur.execute(sql, tuple(params))
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def _exec_cn_write(sql: str, params: Optional[List[Any]] = None, db_path: str = DB_DEFAULT_PATH) -> Tuple[Optional[int], int]:
    params = params or []
    if is_using_turso() and db_path == DB_DEFAULT_PATH:
        res = executar_turso_query(sql, params)
        return res.last_insert_rowid, res.rows_affected
    conn = get_sqlite_connection(db_path)
    try:
        cur = conn.cursor()
        cur.execute(sql, tuple(params))
        conn.commit()
        return cur.lastrowid, cur.rowcount
    finally:
        conn.close()


def obter_corpus_obra_por_hash(hash_sha256: str, db_path: str = DB_DEFAULT_PATH) -> Optional[Dict[str, Any]]:
    rows = _exec_cn_select("SELECT * FROM corpus_obras WHERE hash_sha256 = ? LIMIT 1", [hash_sha256], db_path=db_path)
    return rows[0] if rows else None


def salvar_corpus_obra(dados: Dict[str, Any], db_path: str = DB_DEFAULT_PATH) -> int:
    existente = obter_corpus_obra_por_hash(dados["hash_sha256"], db_path=db_path)
    if existente:
        return int(existente["id"])
    sql = """
    INSERT INTO corpus_obras (
        slug, titulo, autor, formato, arquivo_origem,
        caminho_texto_ancorado, texto_ancorado_b64, hash_sha256,
        total_paragrafos, total_secoes, tokens_estimados
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    params = [
        dados["slug"],
        dados["titulo"],
        dados.get("autor", "Não informado"),
        dados.get("formato", "TXT"),
        dados.get("arquivo_origem", ""),
        dados["caminho_texto_ancorado"],
        dados.get("texto_ancorado_b64", ""),
        dados["hash_sha256"],
        int(dados.get("total_paragrafos", 0)),
        int(dados.get("total_secoes", 0)),
        int(dados.get("tokens_estimados", 0)),
    ]
    last_id, _ = _exec_cn_write(sql, params, db_path=db_path)
    return int(last_id or 0)


def listar_corpus_obras(db_path: str = DB_DEFAULT_PATH) -> List[Dict[str, Any]]:
    return _exec_cn_select("SELECT * FROM corpus_obras ORDER BY id DESC", [], db_path=db_path)


def obter_corpus_obras_por_ids(obra_ids: List[int], db_path: str = DB_DEFAULT_PATH) -> List[Dict[str, Any]]:
    if not obra_ids:
        return []
    placeholders = ", ".join(["?"] * len(obra_ids))
    return _exec_cn_select(
        f"SELECT * FROM corpus_obras WHERE id IN ({placeholders}) ORDER BY id ASC",
        [int(i) for i in obra_ids],
        db_path=db_path,
    )


def deletar_corpus_obra(obra_id: int, remover_arquivo: bool = True, db_path: str = DB_DEFAULT_PATH) -> bool:
    rows = _exec_cn_select("SELECT caminho_texto_ancorado FROM corpus_obras WHERE id = ?", [int(obra_id)], db_path=db_path)
    if rows and remover_arquivo:
        caminho = rows[0].get("caminho_texto_ancorado")
        if caminho and os.path.exists(caminho):
            try:
                os.remove(caminho)
            except OSError:
                pass
    _, affected = _exec_cn_write("DELETE FROM corpus_obras WHERE id = ?", [int(obra_id)], db_path=db_path)
    return affected > 0


def salvar_corpus_cache(dados: Dict[str, Any], db_path: str = DB_DEFAULT_PATH) -> int:
    sql = """
    INSERT INTO corpus_caches (
        nome_biblioteca, obras_ids_json, corpus_hash,
        cache_name, modelo, total_tokens, expira_em, status
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """
    params = [
        dados["nome_biblioteca"],
        dados["obras_ids_json"],
        dados["corpus_hash"],
        dados.get("cache_name", ""),
        dados.get("modelo", ""),
        int(dados.get("total_tokens", 0)),
        dados.get("expira_em", ""),
        dados.get("status", "ativo"),
    ]
    last_id, _ = _exec_cn_write(sql, params, db_path=db_path)
    return int(last_id or 0)


def listar_corpus_caches(db_path: str = DB_DEFAULT_PATH) -> List[Dict[str, Any]]:
    return _exec_cn_select("SELECT * FROM corpus_caches ORDER BY id DESC", [], db_path=db_path)


def obter_corpus_cache_por_id(cache_id: int, db_path: str = DB_DEFAULT_PATH) -> Optional[Dict[str, Any]]:
    rows = _exec_cn_select("SELECT * FROM corpus_caches WHERE id = ? LIMIT 1", [int(cache_id)], db_path=db_path)
    return rows[0] if rows else None


def atualizar_corpus_cache(
    cache_id: int,
    cache_name: Optional[str] = None,
    modelo: Optional[str] = None,
    total_tokens: Optional[int] = None,
    expira_em: Optional[str] = None,
    status: Optional[str] = None,
    db_path: str = DB_DEFAULT_PATH,
) -> bool:
    campos = []
    params: List[Any] = []
    if cache_name is not None:
        campos.append("cache_name = ?")
        params.append(cache_name)
    if modelo is not None:
        campos.append("modelo = ?")
        params.append(modelo)
    if total_tokens is not None:
        campos.append("total_tokens = ?")
        params.append(int(total_tokens))
    if expira_em is not None:
        campos.append("expira_em = ?")
        params.append(expira_em)
    if status is not None:
        campos.append("status = ?")
        params.append(status)
    if not campos:
        return False
    params.append(int(cache_id))
    _, affected = _exec_cn_write(
        f"UPDATE corpus_caches SET {', '.join(campos)} WHERE id = ?",
        params,
        db_path=db_path,
    )
    return affected > 0


def deletar_corpus_cache(cache_id: int, db_path: str = DB_DEFAULT_PATH) -> bool:
    _, affected = _exec_cn_write("DELETE FROM corpus_caches WHERE id = ?", [int(cache_id)], db_path=db_path)
    return affected > 0


def _normalizar_guia_json_para_persistencia(
    guia_json: str,
    db_path: str = DB_DEFAULT_PATH,
    guia_id: Optional[int] = None,
) -> str:
    """
    Sobe ilustrações Base64 de paralelos do Curador Narrativo para a pasta 'curador/'
    no Firebase Storage e substitui pela URL permanente.
    Em bancos temporários de teste (db_path != DB_DEFAULT_PATH), mantém o JSON intacto.
    """
    if not guia_json or not isinstance(guia_json, str):
        return guia_json
    if "data:image" not in guia_json:
        return guia_json
    if db_path != DB_DEFAULT_PATH:
        return guia_json
    if storage_service is None or not storage_service.storage_habilitado():
        return guia_json

    try:
        import json as _json
        obj = _json.loads(guia_json)
        if not isinstance(obj, dict):
            return guia_json
        paralelos = obj.get("paralelos")
        if not isinstance(paralelos, list):
            return guia_json

        alterado = False
        pref_guia = f"guia_{guia_id}" if guia_id else "guia"
        for idx, p in enumerate(paralelos, start=1):
            if not isinstance(p, dict):
                continue
            img_val = str(p.get("imagem_b64") or "").strip()
            if img_val.startswith("data:image"):
                nova_url = storage_service.garantir_url_imagem(
                    img_val,
                    pasta="curador",
                    prefixo_nome=f"{pref_guia}_p{idx}",
                    max_dim=1200,
                    quality=85,
                )
                if nova_url and nova_url != img_val:
                    p["imagem_b64"] = nova_url
                    alterado = True

        return _json.dumps(obj, ensure_ascii=False) if alterado else guia_json
    except Exception as exc:
        print(f"[database] Aviso ao normalizar imagens do guia narrativo: {exc}")
        return guia_json


def salvar_guia_narrativo(dados: Dict[str, Any], db_path: str = DB_DEFAULT_PATH) -> int:
    sql = """
    INSERT INTO guias_narrativos (
        hq_id, obra_ficcao, recorte_leitura, biblioteca_nome,
        lente_analise, modelo_usado, usou_cache, guia_json
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """
    params = [
        dados.get("hq_id"),
        dados["obra_ficcao"],
        dados.get("recorte_leitura", ""),
        dados.get("biblioteca_nome", ""),
        dados.get("lente_analise", "Geral"),
        dados.get("modelo_usado", ""),
        1 if dados.get("usou_cache") else 0,
        _normalizar_guia_json_para_persistencia(dados["guia_json"], db_path=db_path),
    ]
    last_id, _ = _exec_cn_write(sql, params, db_path=db_path)
    return int(last_id or 0)


def listar_guias_narrativos(db_path: str = DB_DEFAULT_PATH) -> List[Dict[str, Any]]:
    return _exec_cn_select("SELECT * FROM guias_narrativos ORDER BY id DESC", [], db_path=db_path)


def obter_guia_narrativo_por_id(guia_id: int, db_path: str = DB_DEFAULT_PATH) -> Optional[Dict[str, Any]]:
    rows = _exec_cn_select("SELECT * FROM guias_narrativos WHERE id = ? LIMIT 1", [int(guia_id)], db_path=db_path)
    return rows[0] if rows else None


def atualizar_guia_narrativo_json(guia_id: int, guia_json: str, db_path: str = DB_DEFAULT_PATH) -> bool:
    guia_json_norm = _normalizar_guia_json_para_persistencia(
        guia_json,
        db_path=db_path,
        guia_id=int(guia_id),
    )
    _, affected = _exec_cn_write(
        "UPDATE guias_narrativos SET guia_json = ? WHERE id = ?",
        [guia_json_norm, int(guia_id)],
        db_path=db_path,
    )
    return affected > 0


def deletar_guia_narrativo(guia_id: int, db_path: str = DB_DEFAULT_PATH) -> bool:
    _, affected = _exec_cn_write("DELETE FROM guias_narrativos WHERE id = ?", [int(guia_id)], db_path=db_path)
    return affected > 0


# =============================================================
# SESSÃO: PERSONAGENS (CRUD + FIREBASE STORAGE 'personagens/')
# =============================================================

_PERSONAGEM_CAMPOS = [
    "hq_id",
    "obra_origem",
    "nome",
    "nome_completo",
    "codinomes",
    "primeira_aparicao",
    "criadores",
    "editora",
    "estado_atual",
    "especie",
    "genero",
    "familia",
    "ocupacao",
    "aliados",
    "inimigos",
    "afiliacoes",
    "base_operacoes",
    "resumo_biografico",
    "ficha_completa_json",
    "fonte_dados",
    "fonte_url",
    "imagem_url",
    "imagem_estilo",
    "notas_pessoais",
]


def _normalizar_imagem_personagem(
    imagem_val: str,
    db_path: str = DB_DEFAULT_PATH,
    prefixo: str = "",
) -> str:
    """Sobe imagem Base64 do personagem para a pasta 'personagens/' no Firebase Storage."""
    img_s = (imagem_val or "").strip()
    if not img_s or not img_s.startswith("data:image"):
        return img_s
    if db_path != DB_DEFAULT_PATH:
        return img_s
    if storage_service is None or not storage_service.storage_habilitado():
        return img_s
    return storage_service.garantir_url_imagem(
        img_s,
        pasta="personagens",
        prefixo_nome=prefixo or "personagem",
        max_dim=1024,
        quality=85,
    )


def salvar_personagem(dados: Dict[str, Any], db_path: str = DB_DEFAULT_PATH) -> int:
    """Insere um novo personagem no banco (Turso ou SQLite)."""
    nome_val = str(dados.get("nome") or "").strip()
    if not nome_val:
        raise ValueError("Nome do personagem é obrigatório.")

    import json as _json
    ficha_json = dados.get("ficha_completa_json", "{}")
    if isinstance(ficha_json, (dict, list)):
        ficha_json = _json.dumps(ficha_json, ensure_ascii=False)
    else:
        ficha_json = str(ficha_json or "{}")

    img_norm = _normalizar_imagem_personagem(
        str(dados.get("imagem_url") or ""),
        db_path=db_path,
        prefixo=nome_val[:40],
    )

    agora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    hq_id_raw = dados.get("hq_id")
    hq_id_val = int(hq_id_raw) if hq_id_raw not in (None, "", 0) else None

    sql = """
    INSERT INTO personagens (
        hq_id, obra_origem, nome, nome_completo, codinomes,
        primeira_aparicao, criadores, editora, estado_atual, especie,
        genero, familia, ocupacao, aliados, inimigos,
        afiliacoes, base_operacoes, resumo_biografico, ficha_completa_json,
        fonte_dados, fonte_url, imagem_url, imagem_estilo, notas_pessoais,
        criado_em, atualizado_em
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    params = [
        hq_id_val,
        str(dados.get("obra_origem") or "").strip(),
        nome_val,
        str(dados.get("nome_completo") or "").strip(),
        str(dados.get("codinomes") or "").strip(),
        str(dados.get("primeira_aparicao") or "").strip(),
        str(dados.get("criadores") or "").strip(),
        str(dados.get("editora") or "").strip(),
        str(dados.get("estado_atual") or "").strip(),
        str(dados.get("especie") or "").strip(),
        str(dados.get("genero") or "").strip(),
        str(dados.get("familia") or "").strip(),
        str(dados.get("ocupacao") or "").strip(),
        str(dados.get("aliados") or "").strip(),
        str(dados.get("inimigos") or "").strip(),
        str(dados.get("afiliacoes") or "").strip(),
        str(dados.get("base_operacoes") or "").strip(),
        str(dados.get("resumo_biografico") or "").strip(),
        ficha_json,
        str(dados.get("fonte_dados") or "").strip(),
        str(dados.get("fonte_url") or "").strip(),
        img_norm,
        str(dados.get("imagem_estilo") or "").strip(),
        str(dados.get("notas_pessoais") or "").strip(),
        agora,
        agora,
    ]
    last_id, _ = _exec_cn_write(sql, params, db_path=db_path)
    return int(last_id or 0)


def listar_personagens(
    hq_id: Optional[int] = None,
    filtro_texto: str = "",
    db_path: str = DB_DEFAULT_PATH,
) -> List[Dict[str, Any]]:
    """Lista personagens cadastrados com filtros opcionais por HQ e texto."""
    where_clauses: List[str] = []
    params: List[Any] = []

    if hq_id is not None:
        where_clauses.append("hq_id = ?")
        params.append(int(hq_id))

    ft = (filtro_texto or "").strip()
    if ft:
        like_pat = f"%{ft}%"
        where_clauses.append(
            "(LOWER(nome) LIKE LOWER(?) OR LOWER(nome_completo) LIKE LOWER(?) "
            "OR LOWER(codinomes) LIKE LOWER(?) OR LOWER(obra_origem) LIKE LOWER(?) "
            "OR LOWER(editora) LIKE LOWER(?))"
        )
        params.extend([like_pat] * 5)

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
    sql = f"SELECT * FROM personagens {where_sql} ORDER BY id DESC"
    return _exec_cn_select(sql, params, db_path=db_path)


def obter_personagem_por_id(
    personagem_id: int,
    db_path: str = DB_DEFAULT_PATH,
) -> Optional[Dict[str, Any]]:
    rows = _exec_cn_select(
        "SELECT * FROM personagens WHERE id = ? LIMIT 1",
        [int(personagem_id)],
        db_path=db_path,
    )
    return rows[0] if rows else None


def buscar_personagem_por_nome(
    nome: str,
    hq_id: Optional[int] = None,
    db_path: str = DB_DEFAULT_PATH,
) -> Optional[Dict[str, Any]]:
    """Busca personagem por nome (case-insensitive), priorizando vínculo com hq_id se fornecido."""
    nome_limpo = (nome or "").strip()
    if not nome_limpo:
        return None
    if hq_id is not None:
        rows = _exec_cn_select(
            "SELECT * FROM personagens WHERE LOWER(TRIM(nome)) = LOWER(TRIM(?)) AND hq_id = ? LIMIT 1",
            [nome_limpo, int(hq_id)],
            db_path=db_path,
        )
        if rows:
            return rows[0]
    rows = _exec_cn_select(
        "SELECT * FROM personagens WHERE LOWER(TRIM(nome)) = LOWER(TRIM(?)) ORDER BY id DESC LIMIT 1",
        [nome_limpo],
        db_path=db_path,
    )
    return rows[0] if rows else None


def atualizar_personagem(
    personagem_id: int,
    dados: Dict[str, Any],
    db_path: str = DB_DEFAULT_PATH,
) -> bool:
    """Atualiza os campos fornecidos de um personagem existente."""
    import json as _json

    campos_sql: List[str] = []
    params: List[Any] = []

    nome_ref = str(dados.get("nome") or f"personagem_{personagem_id}")[:40]
    for campo in _PERSONAGEM_CAMPOS:
        if campo not in dados:
            continue
        val = dados[campo]
        if campo == "hq_id":
            val = int(val) if val not in (None, "", 0) else None
        elif campo == "ficha_completa_json":
            if isinstance(val, (dict, list)):
                val = _json.dumps(val, ensure_ascii=False)
            else:
                val = str(val or "{}")
        elif campo == "imagem_url":
            val = _normalizar_imagem_personagem(str(val or ""), db_path=db_path, prefixo=nome_ref)
        else:
            val = str(val or "").strip()
        campos_sql.append(f"{campo} = ?")
        params.append(val)

    if not campos_sql:
        return False

    campos_sql.append("atualizado_em = ?")
    params.append(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    params.append(int(personagem_id))

    _, affected = _exec_cn_write(
        f"UPDATE personagens SET {', '.join(campos_sql)} WHERE id = ?",
        params,
        db_path=db_path,
    )
    return affected > 0


def deletar_personagem(
    personagem_id: int,
    db_path: str = DB_DEFAULT_PATH,
) -> bool:
    """
    Remove um personagem do banco e, quando aplicável, exclui automaticamente
    sua imagem da pasta 'personagens/' no Firebase Storage (caso nenhum outro
    personagem referencie a mesma URL).
    """
    existente = obter_personagem_por_id(personagem_id, db_path=db_path)
    img_url = str((existente or {}).get("imagem_url") or "").strip()

    _, affected = _exec_cn_write(
        "DELETE FROM personagens WHERE id = ?",
        [int(personagem_id)],
        db_path=db_path,
    )
    if affected <= 0:
        return False

    if (
        img_url
        and db_path == DB_DEFAULT_PATH
        and storage_service is not None
        and storage_service.storage_habilitado()
        and img_url.startswith("https://firebasestorage.googleapis.com/")
    ):
        # Confirma que nenhum outro personagem usa a mesma URL antes de deletar do bucket
        outros = _exec_cn_select(
            "SELECT id FROM personagens WHERE imagem_url = ? LIMIT 1",
            [img_url],
            db_path=db_path,
        )
        if not outros:
            storage_service.deletar_imagem_por_url(img_url)

    return True


# =============================================================
# TELEMETRIA DE CONSUMO & SALDO ESTIMADO DA API GEMINI
# =============================================================

def obter_configuracao(
    chave: str,
    padrao: str = "",
    db_path: str = DB_DEFAULT_PATH,
) -> str:
    rows = _exec_cn_select(
        "SELECT valor FROM app_configuracoes WHERE chave = ? LIMIT 1",
        [str(chave).strip()],
        db_path=db_path,
    )
    if rows and rows[0].get("valor") is not None:
        return str(rows[0]["valor"])
    return padrao


def definir_configuracao(
    chave: str,
    valor: Any,
    db_path: str = DB_DEFAULT_PATH,
) -> bool:
    agora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sql = """
    INSERT INTO app_configuracoes (chave, valor, atualizado_em)
    VALUES (?, ?, ?)
    ON CONFLICT(chave) DO UPDATE SET valor = excluded.valor, atualizado_em = excluded.atualizado_em
    """
    _, affected = _exec_cn_write(sql, [str(chave).strip(), str(valor), agora], db_path=db_path)
    return affected > 0


def registrar_uso_gemini(
    modelo: str,
    tokens_entrada: int = 0,
    tokens_saida: int = 0,
    tokens_cache: int = 0,
    tokens_pensamento: int = 0,
    imagens_geradas: int = 0,
    custo_estimado_usd: float = 0.0,
    db_path: str = DB_DEFAULT_PATH,
) -> int:
    agora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sql = """
    INSERT INTO gemini_uso_log (
        modelo, tokens_entrada, tokens_saida, tokens_cache,
        tokens_pensamento, imagens_geradas, custo_estimado_usd, criado_em
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """
    params = [
        str(modelo or "desconhecido").strip(),
        max(0, int(tokens_entrada or 0)),
        max(0, int(tokens_saida or 0)),
        max(0, int(tokens_cache or 0)),
        max(0, int(tokens_pensamento or 0)),
        max(0, int(imagens_geradas or 0)),
        max(0.0, float(custo_estimado_usd or 0.0)),
        agora,
    ]
    last_id, _ = _exec_cn_write(sql, params, db_path=db_path)
    return int(last_id or 0)


def obter_resumo_uso_gemini(
    db_path: str = DB_DEFAULT_PATH,
) -> Dict[str, Any]:
    """Retorna totais acumulados e do mês atual de tokens e custo estimado em USD."""
    mes_prefixo = datetime.now().strftime("%Y-%m") + "%"
    rows_total = _exec_cn_select(
        """
        SELECT
            COUNT(*) AS chamadas,
            COALESCE(SUM(tokens_entrada), 0) AS tokens_entrada,
            COALESCE(SUM(tokens_saida), 0) AS tokens_saida,
            COALESCE(SUM(tokens_cache), 0) AS tokens_cache,
            COALESCE(SUM(tokens_pensamento), 0) AS tokens_pensamento,
            COALESCE(SUM(imagens_geradas), 0) AS imagens_geradas,
            COALESCE(SUM(custo_estimado_usd), 0.0) AS custo_usd
        FROM gemini_uso_log
        """,
        [],
        db_path=db_path,
    )
    rows_mes = _exec_cn_select(
        """
        SELECT
            COUNT(*) AS chamadas,
            COALESCE(SUM(tokens_entrada + tokens_saida + tokens_pensamento), 0) AS tokens_mes,
            COALESCE(SUM(custo_estimado_usd), 0.0) AS custo_mes_usd
        FROM gemini_uso_log
        WHERE criado_em LIKE ?
        """,
        [mes_prefixo],
        db_path=db_path,
    )
    t = rows_total[0] if rows_total else {}
    m = rows_mes[0] if rows_mes else {}
    t_in = int(t.get("tokens_entrada") or 0)
    t_out = int(t.get("tokens_saida") or 0)
    t_cache = int(t.get("tokens_cache") or 0)
    t_think = int(t.get("tokens_pensamento") or 0)
    return {
        "chamadas_total": int(t.get("chamadas") or 0),
        "tokens_entrada": t_in,
        "tokens_saida": t_out,
        "tokens_cache": t_cache,
        "tokens_pensamento": t_think,
        "tokens_total": t_in + t_out + t_think,
        "imagens_geradas": int(t.get("imagens_geradas") or 0),
        "custo_total_usd": float(t.get("custo_usd") or 0.0),
        "chamadas_mes": int(m.get("chamadas") or 0),
        "tokens_mes": int(m.get("tokens_mes") or 0),
        "custo_mes_usd": float(m.get("custo_mes_usd") or 0.0),
    }


def zerar_historico_uso_gemini(db_path: str = DB_DEFAULT_PATH) -> bool:
    _, affected = _exec_cn_write("DELETE FROM gemini_uso_log", [], db_path=db_path)
    return affected >= 0


# ==============================================================================
# SESSÃO "SINOPSE" — CRUD DE SINOPSES E FICHAS TÉCNICAS DE HQS
# ==============================================================================

_SINOPSE_CAMPOS = (
    "hq_id",
    "titulo_hq",
    "edicao_hq",
    "titulo_oficial",
    "editora",
    "data_publicacao",
    "roteiro",
    "arte",
    "publicacao_original",
    "introducao_editorial",
    "sinopse",
    "formato",
    "lombada_capa",
    "paginas",
    "classificacao_indicativa",
    "isbn",
    "preco_capa",
    "disponibilidade",
    "ficha_completa_json",
    "fonte_dados",
    "fonte_url",
    "notas_pessoais",
)


def salvar_sinopse_hq(dados: Dict[str, Any], db_path: str = DB_DEFAULT_PATH) -> int:
    """Insere uma nova sinopse/ficha editorial de HQ no banco (Turso ou SQLite)."""
    titulo_val = str(dados.get("titulo_oficial") or dados.get("titulo_hq") or "").strip()
    if not titulo_val:
        raise ValueError("Título oficial da HQ é obrigatório.")

    import json as _json
    ficha_json = dados.get("ficha_completa_json", "{}")
    if isinstance(ficha_json, (dict, list)):
        ficha_json = _json.dumps(ficha_json, ensure_ascii=False)
    else:
        ficha_json = str(ficha_json or "{}")

    agora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    hq_id_raw = dados.get("hq_id")
    hq_id_val = int(hq_id_raw) if hq_id_raw not in (None, "", 0) else None

    sql = """
    INSERT INTO sinopses_hqs (
        hq_id, titulo_hq, edicao_hq, titulo_oficial, editora,
        data_publicacao, roteiro, arte, publicacao_original, introducao_editorial,
        sinopse, formato, lombada_capa, paginas, classificacao_indicativa,
        isbn, preco_capa, disponibilidade, ficha_completa_json, fonte_dados,
        fonte_url, notas_pessoais, criado_em, atualizado_em
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    params = [
        hq_id_val,
        str(dados.get("titulo_hq") or "").strip(),
        str(dados.get("edicao_hq") or "").strip(),
        titulo_val,
        str(dados.get("editora") or "").strip(),
        str(dados.get("data_publicacao") or "").strip(),
        str(dados.get("roteiro") or "").strip(),
        str(dados.get("arte") or "").strip(),
        str(dados.get("publicacao_original") or "").strip(),
        str(dados.get("introducao_editorial") or "").strip(),
        str(dados.get("sinopse") or "").strip(),
        str(dados.get("formato") or "").strip(),
        str(dados.get("lombada_capa") or "").strip(),
        str(dados.get("paginas") or "").strip(),
        str(dados.get("classificacao_indicativa") or "").strip(),
        str(dados.get("isbn") or "").strip(),
        str(dados.get("preco_capa") or "").strip(),
        str(dados.get("disponibilidade") or "").strip(),
        ficha_json,
        str(dados.get("fonte_dados") or "").strip(),
        str(dados.get("fonte_url") or "").strip(),
        str(dados.get("notas_pessoais") or "").strip(),
        agora,
        agora,
    ]
    last_id, _ = _exec_cn_write(sql, params, db_path=db_path)
    return int(last_id or 0)


def listar_sinopses_hqs(
    hq_id: Optional[int] = None,
    filtro_texto: str = "",
    db_path: str = DB_DEFAULT_PATH,
) -> List[Dict[str, Any]]:
    """Lista sinopses cadastradas com filtros opcionais por HQ e texto."""
    where_clauses: List[str] = []
    params: List[Any] = []

    if hq_id is not None:
        where_clauses.append("hq_id = ?")
        params.append(int(hq_id))

    ft = (filtro_texto or "").strip()
    if ft:
        like_pat = f"%{ft}%"
        where_clauses.append(
            "(LOWER(titulo_oficial) LIKE LOWER(?) OR LOWER(titulo_hq) LIKE LOWER(?) "
            "OR LOWER(editora) LIKE LOWER(?) OR LOWER(roteiro) LIKE LOWER(?) "
            "OR LOWER(publicacao_original) LIKE LOWER(?) OR LOWER(sinopse) LIKE LOWER(?) "
            "OR LOWER(isbn) LIKE LOWER(?))"
        )
        params.extend([like_pat] * 7)

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
    sql = f"SELECT * FROM sinopses_hqs {where_sql} ORDER BY id DESC"
    return _exec_cn_select(sql, params, db_path=db_path)


def obter_sinopse_por_id(
    sinopse_id: int,
    db_path: str = DB_DEFAULT_PATH,
) -> Optional[Dict[str, Any]]:
    rows = _exec_cn_select(
        "SELECT * FROM sinopses_hqs WHERE id = ? LIMIT 1",
        [int(sinopse_id)],
        db_path=db_path,
    )
    return rows[0] if rows else None


def buscar_sinopse_por_hq_id(
    hq_id: int,
    db_path: str = DB_DEFAULT_PATH,
) -> Optional[Dict[str, Any]]:
    """Retorna a sinopse mais recente vinculada a uma HQ do acervo."""
    rows = _exec_cn_select(
        "SELECT * FROM sinopses_hqs WHERE hq_id = ? ORDER BY id DESC LIMIT 1",
        [int(hq_id)],
        db_path=db_path,
    )
    return rows[0] if rows else None


def atualizar_sinopse_hq(
    sinopse_id: int,
    dados: Dict[str, Any],
    db_path: str = DB_DEFAULT_PATH,
) -> bool:
    """Atualiza os campos fornecidos de uma sinopse existente."""
    import json as _json

    campos_sql: List[str] = []
    params: List[Any] = []

    for campo in _SINOPSE_CAMPOS:
        if campo not in dados:
            continue
        val = dados[campo]
        if campo == "hq_id":
            val = int(val) if val not in (None, "", 0) else None
        elif campo == "ficha_completa_json":
            if isinstance(val, (dict, list)):
                val = _json.dumps(val, ensure_ascii=False)
            else:
                val = str(val or "{}")
        else:
            val = str(val or "").strip()
        campos_sql.append(f"{campo} = ?")
        params.append(val)

    if not campos_sql:
        return False

    agora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    campos_sql.append("atualizado_em = ?")
    params.append(agora)
    params.append(int(sinopse_id))

    sql = f"UPDATE sinopses_hqs SET {', '.join(campos_sql)} WHERE id = ?"
    _, affected = _exec_cn_write(sql, params, db_path=db_path)
    return affected > 0


def deletar_sinopse_hq(sinopse_id: int, db_path: str = DB_DEFAULT_PATH) -> bool:
    """Exclui uma sinopse cadastrada do banco."""
    _, affected = _exec_cn_write(
        "DELETE FROM sinopses_hqs WHERE id = ?",
        [int(sinopse_id)],
        db_path=db_path,
    )
    return affected > 0


def aplicar_sinopse_na_hq(
    hq_id: int,
    sinopse_dados: Dict[str, Any],
    db_path: str = DB_DEFAULT_PATH,
) -> bool:
    """Copia a sinopse (e introdução editorial, se houver) para o campo resumo da tabela hqs."""
    if not hq_id:
        return False
    intro = str(sinopse_dados.get("introducao_editorial") or "").strip()
    sinopse = str(sinopse_dados.get("sinopse") or "").strip()
    partes = [p for p in (intro, sinopse) if p]
    texto_final = "\n\n".join(partes).strip()
    if not texto_final:
        return False
    _, affected = _exec_cn_write(
        "UPDATE hqs SET resumo = ? WHERE id = ?",
        [texto_final, int(hq_id)],
        db_path=db_path,
    )
    return affected > 0

