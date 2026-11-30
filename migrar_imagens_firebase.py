"""
Script de migração única das capas em Base64 (SQLite local e/ou Turso Cloud)
para o Firebase Storage / Google Cloud Storage em formato WebP otimizado.

Uso:
    python migrar_imagens_firebase.py --dry-run
    python migrar_imagens_firebase.py
    python migrar_imagens_firebase.py --alvo local
    python migrar_imagens_firebase.py --alvo turso
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from typing import Dict, List, Tuple

from dotenv import load_dotenv

load_dotenv()

import database
import storage_service


def _carregar_capas_sqlite(db_path: str) -> List[Tuple[int, str, str]]:
    if not os.path.isfile(db_path):
        return []
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, titulo, capa FROM hqs WHERE capa LIKE 'data:image%' ORDER BY id")
        return [(int(r[0]), str(r[1] or ""), str(r[2] or "")) for r in cur.fetchall()]
    finally:
        conn.close()


def _carregar_capas_turso() -> List[Tuple[int, str, str]]:
    if not database.is_using_turso():
        return []
    res_ids = database.executar_turso_query(
        "SELECT id, titulo FROM hqs WHERE capa LIKE 'data:image%' ORDER BY id"
    )
    itens: List[Tuple[int, str, str]] = []
    # Busca em lotes pequenos para não estourar limite de payload HTTP do Turso
    lote = 20
    rows_ids = list(res_ids.rows)
    for i in range(0, len(rows_ids), lote):
        chunk = rows_ids[i : i + lote]
        placeholders = ",".join("?" for _ in chunk)
        ids_chunk = [int(r[0]) for r in chunk]
        res_data = database.executar_turso_query(
            f"SELECT id, titulo, capa FROM hqs WHERE id IN ({placeholders}) ORDER BY id",
            ids_chunk,
        )
        for r in res_data.rows:
            itens.append((int(r[0]), str(r[1] or ""), str(r[2] or "")))
    return itens


def _atualizar_capa_sqlite(conn: sqlite3.Connection, hq_id: int, nova_url: str) -> None:
    conn.execute("UPDATE hqs SET capa = ? WHERE id = ?", (nova_url, hq_id))


def _atualizar_capa_turso(hq_id: int, nova_url: str) -> None:
    database.executar_turso_query("UPDATE hqs SET capa = ? WHERE id = ?", [nova_url, hq_id])


def migrar(
    alvo: str = "ambos",
    dry_run: bool = False,
    limite: int = 0,
    sem_backup: bool = False,
    db_path: str = database.DB_DEFAULT_PATH,
) -> int:
    ok, msg = storage_service.testar_conexao_storage()
    print(f"[Storage] {msg}")
    if not ok:
        return 1

    usar_turso = alvo in ("ambos", "turso") and database.is_using_turso()
    usar_local = alvo in ("ambos", "local") and os.path.isfile(db_path)

    print(f"[Config] Alvo={alvo} | Turso ativo={usar_turso} | SQLite local={usar_local} ({db_path}) | Dry-run={dry_run}")

    itens_local = _carregar_capas_sqlite(db_path) if usar_local else []
    itens_turso = _carregar_capas_turso() if usar_turso else []

    print(f"[Scan] Capas Base64 encontradas -> Local: {len(itens_local)} | Turso: {len(itens_turso)}")

    # Unifica por (hq_id, hash_b64) para evitar uploads duplicados quando local e Turso têm a mesma capa
    mapa_local = {hq_id: (titulo, capa) for hq_id, titulo, capa in itens_local}
    mapa_turso = {hq_id: (titulo, capa) for hq_id, titulo, capa in itens_turso}
    todos_ids = sorted(set(mapa_local.keys()) | set(mapa_turso.keys()))

    if limite > 0:
        todos_ids = todos_ids[:limite]

    if not todos_ids:
        print("[Fim] Nenhuma capa Base64 pendente de migração.")
        return 0

    total_bytes_b64 = sum(
        len((mapa_turso.get(i) or mapa_local.get(i))[1].encode("utf-8"))
        for i in todos_ids
    )
    print(f"[Estimativa] {len(todos_ids)} HQ(s) com ~{total_bytes_b64 / (1024 * 1024):.2f} MB em Base64 no banco.")

    if dry_run:
        print("[Dry-Run] Simulação concluída. Nenhuma alteração foi feita.")
        return 0

    tamanho_local_antes = os.path.getsize(db_path) if usar_local else 0
    if usar_local and not sem_backup:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = f"hqs_inventario_pre_firebase_{ts}.db"
        shutil.copy2(db_path, backup_path)
        print(f"[Backup] Cópia de segurança criada em: {backup_path}")

    # Agrupa por hash do Base64 para subir cada imagem única apenas uma vez (em paralelo)
    tarefas_unicas: Dict[str, Tuple[int, str, str]] = {}
    id_para_digest: Dict[int, str] = {}
    for hq_id in todos_ids:
        titulo, capa_b64 = mapa_turso.get(hq_id) or mapa_local.get(hq_id)
        digest = hashlib.sha256(capa_b64.encode("utf-8")).hexdigest()
        id_para_digest[hq_id] = digest
        if digest not in tarefas_unicas:
            tarefas_unicas[digest] = (hq_id, titulo, capa_b64)

    print(f"[Upload] Enviando {len(tarefas_unicas)} imagem(ns) única(s) em WebP com 8 threads...")

    cache_hash_url: Dict[str, str] = {}
    erros_digest: Dict[str, str] = {}
    bytes_webp_total = 0

    def _subir_uma(item_tarefa: Tuple[str, Tuple[int, str, str]]):
        dig, (hq_ref, tit_ref, b64_ref) = item_tarefa
        url_gerada = storage_service.upload_imagem(
            b64_ref,
            pasta="capas",
            nome_arquivo=f"hq_{hq_ref}",
            max_dim=800,
            quality=82,
        )
        if not url_gerada:
            raise RuntimeError("upload_imagem retornou None")
        return dig, url_gerada, 0

    concluidos_up = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futuros = {
            pool.submit(_subir_uma, item): item[0]
            for item in tarefas_unicas.items()
        }
        for fut in as_completed(futuros):
            dig = futuros[fut]
            concluidos_up += 1
            try:
                _, url_gerada, tam_webp = fut.result()
                cache_hash_url[dig] = url_gerada
                bytes_webp_total += tam_webp
            except Exception as exc:
                hq_ref, tit_ref, _ = tarefas_unicas[dig]
                erros_digest[dig] = str(exc)
                print(f"[Erro Upload] HQ #{hq_ref} ('{tit_ref[:40]}'): {exc}")
            if concluidos_up % 50 == 0 or concluidos_up == len(tarefas_unicas):
                print(f"[Upload] {concluidos_up}/{len(tarefas_unicas)} imagens processadas (erros: {len(erros_digest)})")

    conn_local = sqlite3.connect(db_path) if usar_local else None
    migradas = 0
    erros = 0

    try:
        for idx, hq_id in enumerate(todos_ids, start=1):
            dig = id_para_digest[hq_id]
            url = cache_hash_url.get(dig)
            if not url:
                erros += 1
                continue
            try:
                if usar_turso and hq_id in mapa_turso:
                    _atualizar_capa_turso(hq_id, url)
                if usar_local and conn_local is not None and hq_id in mapa_local:
                    _atualizar_capa_sqlite(conn_local, hq_id, url)
                migradas += 1
            except Exception as exc:
                erros += 1
                print(f"[Erro DB] HQ #{hq_id}: {exc}")

        if conn_local is not None:
            conn_local.commit()
            print("[SQLite] Executando VACUUM para compactar o banco local...")
            conn_local.execute("VACUUM")
            conn_local.commit()
    finally:
        if conn_local is not None:
            conn_local.close()

    print("\n================ RESUMO DA MIGRAÇÃO ================")
    print(f"HQs migradas com sucesso : {migradas}")
    print(f"Erros                    : {erros}")
    print(f"Imagens únicas enviadas  : {len(cache_hash_url)}")
    print(f"Base64 removido (est.)   : {total_bytes_b64 / (1024 * 1024):.2f} MB")
    print(f"WebP enviado ao Firebase : {bytes_webp_total / (1024 * 1024):.2f} MB")
    if usar_local and os.path.isfile(db_path):
        tamanho_local_depois = os.path.getsize(db_path)
        print(
            f"SQLite local             : {tamanho_local_antes / (1024 * 1024):.2f} MB -> "
            f"{tamanho_local_depois / (1024 * 1024):.2f} MB"
        )
    print("====================================================")
    return 0 if erros == 0 else 2


def main() -> None:
    parser = argparse.ArgumentParser(description="Migra capas Base64 para Firebase Storage.")
    parser.add_argument("--alvo", choices=["ambos", "turso", "local"], default="ambos")
    parser.add_argument("--dry-run", action="store_true", help="Apenas simula e mostra estatísticas.")
    parser.add_argument("--limite", type=int, default=0, help="Limita a quantidade de HQs migradas.")
    parser.add_argument("--sem-backup", action="store_true", help="Não cria cópia .db antes de migrar.")
    args = parser.parse_args()

    sys.exit(
        migrar(
            alvo=args.alvo,
            dry_run=args.dry_run,
            limite=args.limite,
            sem_backup=args.sem_backup,
        )
    )


if __name__ == "__main__":
    main()
