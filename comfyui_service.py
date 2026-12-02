"""
Serviço de integração com ComfyUI local para geração de vídeos (Image-to-Video)
a partir das capas das HQs sem custo de tokens de vídeo.

Suporta:
- Modo "rapido": LTX-Video 2B Distilled (workflow_ltx2b_fast_api.json) -> ~13s a 43s na RTX 3070 8GB
- Modo "alta_qualidade": LTX 2.5 22B (workflow_ltx_api.json) -> ~5 a 8 min, com áudio nativo
"""

from __future__ import annotations

import base64
import copy
import json
import os
import random
import time
import urllib.parse
import uuid
from typing import Any, Callable, Dict, Optional, Tuple

import requests

try:
    import websocket
except ImportError:
    websocket = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WORKFLOW_FAST_PATH = os.path.join(BASE_DIR, "workflow_ltx2b_fast_api.json")
WORKFLOW_HQ_PATH = os.path.join(BASE_DIR, "workflow_ltx_api.json")

DEFAULT_NEGATIVE_PROMPT = (
    "low quality, worst quality, deformed, distorted, disfigured, motion smear, "
    "motion artifacts, fused fingers, bad anatomy, weird hand, ugly, 3D render, "
    "photorealistic, flickering lines, text artifacts, watermark"
)


def obter_comfyui_url() -> str:
    """Retorna a URL base do servidor ComfyUI (configurável via COMFYUI_URL no .env)."""
    url = os.getenv("COMFYUI_URL", "").strip()
    if not url:
        try:
            import streamlit as st
            if "COMFYUI_URL" in st.secrets:
                url = str(st.secrets["COMFYUI_URL"]).strip()
        except Exception:
            pass
    if not url:
        url = "http://127.0.0.1:8188"
    return url.rstrip("/")


def comfyui_online(timeout: float = 2.0) -> Tuple[bool, Dict[str, Any]]:
    """
    Verifica rapidamente se o servidor ComfyUI local está respondendo.
    Retorna (True, resumo_hardware) ou (False, {"erro": ...}).
    """
    url = obter_comfyui_url()
    try:
        r = requests.get(f"{url}/system_stats", timeout=timeout)
        r.raise_for_status()
        data = r.json()
        sys_info = data.get("system", {})
        devices = data.get("devices", [])
        dev0 = devices[0] if devices else {}
        return True, {
            "url": url,
            "comfyui_version": sys_info.get("comfyui_version", ""),
            "gpu": dev0.get("name", "GPU"),
            "vram_total_gb": round(dev0.get("vram_total", 0) / (1024**3), 2),
            "vram_free_gb": round(dev0.get("vram_free", 0) / (1024**3), 2),
            "ram_free_gb": round(sys_info.get("ram_free", 0) / (1024**3), 2),
        }
    except Exception as e:
        return False, {"url": url, "erro": str(e)}


def workflows_disponiveis() -> Dict[str, bool]:
    """Informa quais arquivos de workflow API existem no diretório do projeto."""
    return {
        "rapido": os.path.isfile(WORKFLOW_FAST_PATH),
        "alta_qualidade": os.path.isfile(WORKFLOW_HQ_PATH),
    }


def calcular_frames_ltx(duracao_s: int, fps: int = 24) -> int:
    """
    LTX-Video exige número de frames no formato 8*k + 1 (mínimo 9).
    Exemplos @ 24fps: 4s -> 97, 6s -> 145, 8s -> 193, 10s -> 241.
    """
    alvo = max(9, int(round(duracao_s * fps)))
    k = max(1, round((alvo - 1) / 8))
    return 8 * k + 1


def carregar_imagem_capa_bytes(capa_valor: str, timeout: float = 20.0) -> Optional[bytes]:
    """
    Converte o valor do campo 'capa' da HQ (URL http/https, data URI base64 ou
    caminho de arquivo local) em bytes crus da imagem.
    """
    if not capa_valor or not isinstance(capa_valor, str):
        return None
    s = capa_valor.strip()
    if not s:
        return None

    if s.startswith("data:image") and "," in s:
        try:
            _, b64 = s.split(",", 1)
            return base64.b64decode(b64)
        except Exception:
            return None

    if s.startswith("http://") or s.startswith("https://"):
        try:
            r = requests.get(s, timeout=timeout)
            r.raise_for_status()
            return r.content
        except Exception:
            return None

    if os.path.isfile(s):
        try:
            with open(s, "rb") as f:
                return f.read()
        except Exception:
            return None

    return None


def _upload_imagem_comfyui(base_url: str, imagem_bytes: bytes, nome_arquivo: str) -> str:
    files = {"image": (nome_arquivo, imagem_bytes, "image/jpeg")}
    data = {"overwrite": "true", "type": "input"}
    r = requests.post(f"{base_url}/upload/image", files=files, data=data, timeout=30)
    r.raise_for_status()
    return r.json()["name"]


def _preparar_workflow_rapido(
    img_name: str,
    prompt: str,
    negative_prompt: str,
    duracao_s: int,
    seed: int,
    strength: float,
    prefix: str,
) -> Dict[str, Any]:
    with open(WORKFLOW_FAST_PATH, "r", encoding="utf-8") as f:
        wf = json.load(f)

    fps = 24
    frames = calcular_frames_ltx(duracao_s, fps=fps)

    wf["3"]["inputs"]["text"] = prompt
    wf["4"]["inputs"]["text"] = negative_prompt or DEFAULT_NEGATIVE_PROMPT
    wf["5"]["inputs"]["image"] = img_name
    wf["7"]["inputs"]["length"] = frames
    wf["7"]["inputs"]["strength"] = float(strength)
    wf["8"]["inputs"]["frame_rate"] = float(fps)
    wf["11"]["inputs"]["noise_seed"] = int(seed)
    wf["13"]["inputs"]["fps"] = float(fps)
    wf["14"]["inputs"]["filename_prefix"] = prefix
    return wf


def _preparar_workflow_alta_qualidade(
    img_name: str,
    prompt: str,
    negative_prompt: str,
    duracao_s: int,
    seed: int,
    prefix: str,
) -> Dict[str, Any]:
    with open(WORKFLOW_HQ_PATH, "r", encoding="utf-8") as f:
        wf = json.load(f)

    wf["395"]["inputs"]["image"] = img_name
    wf["398:383"]["inputs"]["value"] = False  # Desliga Prompt Enhance (prompt já vem pronto)
    wf["398:376"]["inputs"]["value"] = prompt
    wf["398:373"]["inputs"]["text"] = negative_prompt or DEFAULT_NEGATIVE_PROMPT
    wf["403"]["inputs"]["aspect_ratio"] = "2:3 (Portrait Photo)"
    wf["403"]["inputs"]["megapixels"] = 0.45
    wf["398:362"]["inputs"]["value"] = max(2, min(int(duracao_s), 6))
    wf["398:339"]["inputs"]["noise_seed"] = int(seed)
    wf["406"]["inputs"]["filename_prefix"] = prefix
    return wf


def _ws_url_from_http(base_url: str, client_id: str) -> str:
    parsed = urllib.parse.urlparse(base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}/ws?clientId={client_id}"


def _aguardar_execucao_http(
    base_url: str,
    prompt_id: str,
    timeout_s: float,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout_s:
        elapsed = time.perf_counter() - t0
        if progress_callback:
            pct = min(0.92, 0.1 + (elapsed / max(timeout_s * 0.35, 30.0)) * 0.8)
            progress_callback(pct, f"Renderizando vídeo localmente... ({elapsed:.0f}s)")
        r = requests.get(f"{base_url}/history/{prompt_id}", timeout=15)
        if r.status_code == 200:
            hist = r.json()
            if prompt_id in hist:
                return hist[prompt_id]
        time.sleep(1.5)
    raise TimeoutError(f"Tempo limite excedido ({timeout_s:.0f}s) aguardando o ComfyUI.")


def _aguardar_execucao_ws(
    base_url: str,
    client_id: str,
    prompt_id: str,
    wf: Dict[str, Any],
    timeout_s: float,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    ws_url = _ws_url_from_http(base_url, client_id)
    ws = websocket.create_connection(ws_url, timeout=timeout_s)
    total_nodes = max(len(wf), 1)
    done_nodes = 0
    try:
        while True:
            raw = ws.recv()
            if isinstance(raw, bytes):
                continue
            msg = json.loads(raw)
            mtype = msg.get("type")
            mdata = msg.get("data", {})
            if mdata.get("prompt_id") and mdata.get("prompt_id") != prompt_id:
                continue

            if mtype == "executing":
                nid = mdata.get("node")
                if nid is None:
                    break
                done_nodes += 1
                title = wf.get(nid, {}).get("_meta", {}).get("title") or wf.get(nid, {}).get("class_type", nid)
                if progress_callback:
                    pct = min(0.95, max(0.08, done_nodes / (total_nodes + 1)))
                    progress_callback(pct, f"Executando etapa: {title}...")
            elif mtype == "progress":
                val = mdata.get("value", 0)
                mx = mdata.get("max", 1) or 1
                if progress_callback:
                    pct = min(0.90, 0.25 + 0.60 * (val / mx))
                    progress_callback(pct, f"Gerando frames no sampler: passo {val}/{mx}...")
            elif mtype == "execution_error":
                exc_msg = mdata.get("exception_message") or json.dumps(mdata)
                raise RuntimeError(f"Erro no ComfyUI: {exc_msg}")
    finally:
        ws.close()

    hist = requests.get(f"{base_url}/history/{prompt_id}", timeout=15).json()
    return hist.get(prompt_id, {})


def gerar_video_capa(
    imagem_bytes: bytes,
    prompt: str,
    duracao_s: int = 4,
    negative_prompt: str = "",
    seed: Optional[int] = None,
    modo: str = "rapido",
    strength: float = 0.85,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Tuple[bytes, Dict[str, Any]]:
    """
    Gera um vídeo MP4 localmente via ComfyUI a partir dos bytes da capa e do prompt.
    Retorna (mp4_bytes, metadados).
    """
    if not imagem_bytes:
        raise ValueError("A imagem da capa está vazia.")
    if not (prompt or "").strip():
        raise ValueError("Informe um prompt visual para animar a capa.")

    base_url = obter_comfyui_url()
    online, info = comfyui_online(timeout=3.0)
    if not online:
        raise ConnectionError(
            f"ComfyUI não está acessível em {base_url}. "
            "Abra o ComfyUI Desktop no seu computador e tente novamente."
        )

    if seed is None or int(seed) <= 0:
        seed = random.randint(1, 2**31 - 1)

    t0 = time.perf_counter()
    if progress_callback:
        progress_callback(0.05, "Enviando capa para o ComfyUI local...")

    img_filename = f"hq_capa_{uuid.uuid4().hex[:10]}.jpg"
    uploaded_name = _upload_imagem_comfyui(base_url, imagem_bytes, img_filename)

    prefix = f"video/hqcatalog_{uuid.uuid4().hex[:8]}"
    if modo == "alta_qualidade" and os.path.isfile(WORKFLOW_HQ_PATH):
        wf = _preparar_workflow_alta_qualidade(
            img_name=uploaded_name,
            prompt=prompt.strip(),
            negative_prompt=negative_prompt,
            duracao_s=duracao_s,
            seed=seed,
            prefix=prefix,
        )
        timeout_s = 720.0
    else:
        if not os.path.isfile(WORKFLOW_FAST_PATH):
            raise FileNotFoundError(f"Workflow não encontrado: {WORKFLOW_FAST_PATH}")
        wf = _preparar_workflow_rapido(
            img_name=uploaded_name,
            prompt=prompt.strip(),
            negative_prompt=negative_prompt,
            duracao_s=duracao_s,
            seed=seed,
            strength=strength,
            prefix=prefix,
        )
        timeout_s = 240.0

    client_id = str(uuid.uuid4())
    ws_conn = None
    if websocket is not None:
        # Conecta o WS antes de enviar o prompt para não perder eventos iniciais
        try:
            ws_conn = websocket.create_connection(_ws_url_from_http(base_url, client_id), timeout=timeout_s)
        except Exception:
            ws_conn = None

    if progress_callback:
        progress_callback(0.10, "Enfileirando geração no ComfyUI...")

    r = requests.post(
        f"{base_url}/prompt",
        json={"prompt": wf, "client_id": client_id},
        timeout=30,
    )
    if r.status_code != 200:
        if ws_conn is not None:
            try:
                ws_conn.close()
            except Exception:
                pass
        raise RuntimeError(f"Falha ao enfileirar prompt no ComfyUI (HTTP {r.status_code}): {r.text}")

    prompt_id = r.json()["prompt_id"]

    if ws_conn is not None:
        total_nodes = max(len(wf), 1)
        done_nodes = 0
        try:
            while True:
                raw = ws_conn.recv()
                if isinstance(raw, bytes):
                    continue
                msg = json.loads(raw)
                mtype = msg.get("type")
                mdata = msg.get("data", {})
                if mdata.get("prompt_id") and mdata.get("prompt_id") != prompt_id:
                    continue
                if mtype == "executing":
                    nid = mdata.get("node")
                    if nid is None:
                        break
                    done_nodes += 1
                    title = wf.get(nid, {}).get("_meta", {}).get("title") or wf.get(nid, {}).get("class_type", nid)
                    if progress_callback:
                        pct = min(0.94, max(0.12, done_nodes / (total_nodes + 1)))
                        progress_callback(pct, f"Etapa ComfyUI: {title}...")
                elif mtype == "progress":
                    val = mdata.get("value", 0)
                    mx = mdata.get("max", 1) or 1
                    if progress_callback:
                        pct = min(0.90, 0.25 + 0.62 * (val / mx))
                        progress_callback(pct, f"Gerando vídeo (passo {val}/{mx})...")
                elif mtype == "execution_error":
                    exc_msg = mdata.get("exception_message") or json.dumps(mdata)
                    raise RuntimeError(f"Erro durante a geração no ComfyUI: {exc_msg}")
        finally:
            try:
                ws_conn.close()
            except Exception:
                pass
        hist_item = requests.get(f"{base_url}/history/{prompt_id}", timeout=15).json().get(prompt_id, {})
    else:
        hist_item = _aguardar_execucao_http(base_url, prompt_id, timeout_s, progress_callback)

    outputs = hist_item.get("outputs", {})
    video_info = None
    for nout in outputs.values():
        for key in ("videos", "gifs", "images"):
            for item in nout.get(key, []):
                fname = item.get("filename", "")
                if fname.endswith((".mp4", ".webm", ".mkv")):
                    video_info = item
                    break
            if video_info:
                break
        if video_info:
            break

    if not video_info:
        raise RuntimeError("O ComfyUI terminou a execução, mas nenhum arquivo de vídeo foi retornado.")

    if progress_callback:
        progress_callback(0.97, "Baixando vídeo gerado...")

    params = {
        "filename": video_info["filename"],
        "subfolder": video_info.get("subfolder", ""),
        "type": video_info.get("type", "output"),
    }
    vr = requests.get(f"{base_url}/view", params=params, timeout=60)
    vr.raise_for_status()
    mp4_bytes = vr.content

    elapsed = round(time.perf_counter() - t0, 2)
    if progress_callback:
        progress_callback(1.0, f"Vídeo pronto em {elapsed:.1f}s!")

    meta = {
        "prompt_id": prompt_id,
        "seed": seed,
        "modo": modo,
        "duracao_solicitada_s": duracao_s,
        "tempo_geracao_s": elapsed,
        "filename": video_info["filename"],
        "tamanho_mb": round(len(mp4_bytes) / (1024 * 1024), 2),
        "video_metadata": video_info.get("metadata", {}),
    }
    return mp4_bytes, meta
