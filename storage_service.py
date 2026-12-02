"""
Módulo de armazenamento de imagens no Firebase Storage / Google Cloud Storage.

Recursos:
- Compressão automática para WebP via Pillow (reduz 50%-80% do tamanho).
- URLs permanentes no padrão oficial do Firebase Storage (com firebaseStorageDownloadTokens),
  sem necessidade de deixar o bucket público e sem expiração.
- Suporte transparente a credenciais via arquivo JSON local (.env), st.secrets (Streamlit Cloud)
  ou Application Default Credentials (Google Cloud Run).
- Fallback seguro: se não estiver configurado ou em testes offline, retorna None / mantém o valor original.
"""

import base64
import hashlib
import io
import json
import os
import re
import urllib.parse
import uuid
from typing import Any, Optional, Tuple

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    from google.cloud import storage as gcs_storage
    from google.oauth2 import service_account
except ImportError:
    gcs_storage = None
    service_account = None


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_BUCKET_CACHE: Any = None
_BUCKET_CACHE_KEY: Optional[str] = None


def _ler_config(chave: str) -> Any:
    """Lê uma configuração de variável de ambiente ou de st.secrets."""
    val = os.getenv(chave)
    if val:
        return val
    try:
        import streamlit as st
        if hasattr(st, "secrets") and chave in st.secrets:
            return st.secrets[chave]
    except Exception:
        pass
    return None


def obter_nome_bucket() -> str:
    """Retorna o nome do bucket configurado (sem prefixo gs://)."""
    bucket = _ler_config("FIREBASE_STORAGE_BUCKET")
    if not bucket:
        return ""
    bucket_str = str(bucket).strip()
    if bucket_str.startswith("gs://"):
        bucket_str = bucket_str[5:]
    return bucket_str.strip("/")


def _obter_credenciais() -> Any:
    """
    Resolve credenciais do Firebase/GCP na seguinte ordem:
    1. FIREBASE_CREDENTIALS_JSON (string JSON ou dict via st.secrets)
    2. FIREBASE_CREDENTIALS_PATH / GOOGLE_APPLICATION_CREDENTIALS (arquivo .json)
    3. Arquivo padrão firebase-key.json na raiz do projeto
    4. None (usa Application Default Credentials, ex.: Google Cloud Run)
    """
    if service_account is None:
        return None

    cred_json = _ler_config("FIREBASE_CREDENTIALS_JSON")
    if cred_json:
        if isinstance(cred_json, str):
            info = json.loads(cred_json)
        else:
            info = dict(cred_json)
        return service_account.Credentials.from_service_account_info(info)

    cred_path = _ler_config("FIREBASE_CREDENTIALS_PATH") or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    candidatos = []
    if cred_path:
        p = str(cred_path).strip()
        candidatos.append(p)
        if not os.path.isabs(p):
            candidatos.append(os.path.join(BASE_DIR, p))
    else:
        candidatos.append(os.path.join(BASE_DIR, "firebase-key.json"))

    for caminho in candidatos:
        if caminho and os.path.isfile(caminho):
            return service_account.Credentials.from_service_account_file(caminho)

    return None


def storage_habilitado() -> bool:
    """Indica se o Firebase Storage está configurado e pronto para uso."""
    if os.getenv("DISABLE_FIREBASE_STORAGE", "").strip().lower() in ("1", "true", "yes"):
        return False
    if gcs_storage is None:
        return False
    if not obter_nome_bucket():
        return False
    return True


def obter_bucket(forcar_recriar: bool = False) -> Any:
    """Retorna a instância cacheada do bucket GCS/Firebase Storage."""
    global _BUCKET_CACHE, _BUCKET_CACHE_KEY

    if not storage_habilitado():
        return None

    bucket_name = obter_nome_bucket()
    cred_path = str(_ler_config("FIREBASE_CREDENTIALS_PATH") or "")
    cache_key = f"{bucket_name}|{cred_path}"

    if not forcar_recriar and _BUCKET_CACHE is not None and _BUCKET_CACHE_KEY == cache_key:
        return _BUCKET_CACHE

    creds = _obter_credenciais()
    if creds is not None:
        client = gcs_storage.Client(credentials=creds, project=creds.project_id)
    else:
        client = gcs_storage.Client()

    _BUCKET_CACHE = client.bucket(bucket_name)
    _BUCKET_CACHE_KEY = cache_key
    return _BUCKET_CACHE


def _limpar_segmento_caminho(texto: str) -> str:
    limpo = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(texto or "").strip())
    return limpo.strip("._-")


def preparar_imagem_webp(
    imagem: Any,
    max_dim: int = 800,
    quality: int = 82,
) -> bytes:
    """
    Converte qualquer entrada de imagem (PIL, bytes, BytesIO, UploadedFile,
    data:image/... base64 ou caminho de arquivo) em bytes WebP otimizados.
    """
    if Image is None:
        raise RuntimeError("Pillow não está instalado.")

    pil_img = None
    if isinstance(imagem, Image.Image):
        pil_img = imagem.copy()
    elif isinstance(imagem, (bytes, bytearray)):
        pil_img = Image.open(io.BytesIO(imagem))
    elif isinstance(imagem, str):
        s = imagem.strip()
        if s.startswith("data:image") and "," in s:
            raw = base64.b64decode(s.split(",", 1)[1])
            pil_img = Image.open(io.BytesIO(raw))
        elif os.path.isfile(s):
            pil_img = Image.open(s)
        else:
            raise ValueError("String de imagem inválida (esperado data URI ou caminho de arquivo).")
    elif hasattr(imagem, "read"):
        pos = imagem.tell() if hasattr(imagem, "tell") else None
        raw = imagem.read()
        if pos is not None and hasattr(imagem, "seek"):
            try:
                imagem.seek(pos)
            except Exception:
                pass
        pil_img = Image.open(io.BytesIO(raw))
    else:
        raise TypeError(f"Tipo de imagem não suportado: {type(imagem)}")

    if pil_img.mode not in ("RGB", "RGBA"):
        pil_img = pil_img.convert("RGB")

    if max_dim and max_dim > 0:
        pil_img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    pil_img.save(buf, format="WEBP", quality=quality, method=4)
    return buf.getvalue()


def _montar_url_firebase(bucket_name: str, blob_path: str, token: str) -> str:
    encoded_path = urllib.parse.quote(blob_path, safe="")
    return (
        f"https://firebasestorage.googleapis.com/v0/b/{bucket_name}/o/"
        f"{encoded_path}?alt=media&token={token}"
    )


def upload_imagem(
    imagem: Any,
    pasta: str = "capas",
    nome_arquivo: Optional[str] = None,
    max_dim: int = 800,
    quality: int = 82,
    cache_control: str = "public, max-age=31536000",
) -> Optional[str]:
    """
    Otimiza a imagem em WebP, faz upload para o Firebase Storage e retorna
    a URL permanente com token do Firebase.
    Retorna None se o Storage não estiver habilitado.
    """
    if not storage_habilitado():
        return None

    webp_bytes = preparar_imagem_webp(imagem, max_dim=max_dim, quality=quality)
    sha = hashlib.sha256(webp_bytes).hexdigest()[:16]

    pasta_limpa = "/".join(
        seg for seg in (_limpar_segmento_caminho(p) for p in str(pasta or "imagens").split("/")) if seg
    ) or "imagens"

    if nome_arquivo:
        base_nome = _limpar_segmento_caminho(os.path.splitext(nome_arquivo)[0])
        filename = f"{base_nome}_{sha[:8]}.webp" if base_nome else f"{sha}.webp"
    else:
        filename = f"{sha}.webp"

    blob_path = f"{pasta_limpa}/{filename}"
    bucket = obter_bucket()
    if bucket is None:
        return None

    token = str(uuid.uuid4())
    blob = bucket.blob(blob_path)
    blob.cache_control = cache_control
    blob.metadata = {"firebaseStorageDownloadTokens": token}
    blob.upload_from_string(webp_bytes, content_type="image/webp")

    return _montar_url_firebase(bucket.name, blob_path, token)


def upload_video(
    video_bytes: bytes,
    pasta: str = "videos",
    nome_arquivo: Optional[str] = None,
    content_type: str = "video/mp4",
    cache_control: str = "public, max-age=31536000",
) -> Optional[str]:
    """
    Faz upload de um vídeo MP4 para o Firebase Storage e retorna a URL permanente com token.
    Retorna None se o Storage não estiver habilitado.
    """
    if not storage_habilitado() or not video_bytes:
        return None

    sha = hashlib.sha256(video_bytes).hexdigest()[:16]
    pasta_limpa = "/".join(
        seg for seg in (_limpar_segmento_caminho(p) for p in str(pasta or "videos").split("/")) if seg
    ) or "videos"

    if nome_arquivo:
        base_nome = _limpar_segmento_caminho(os.path.splitext(nome_arquivo)[0])
        filename = f"{base_nome}_{sha[:8]}.mp4" if base_nome else f"{sha}.mp4"
    else:
        filename = f"{sha}.mp4"

    blob_path = f"{pasta_limpa}/{filename}"
    bucket = obter_bucket()
    if bucket is None:
        return None

    token = str(uuid.uuid4())
    blob = bucket.blob(blob_path)
    blob.cache_control = cache_control
    blob.metadata = {"firebaseStorageDownloadTokens": token}
    blob.upload_from_string(video_bytes, content_type=content_type)

    return _montar_url_firebase(bucket.name, blob_path, token)


def garantir_url_imagem(
    valor: Any,
    pasta: str = "capas",
    prefixo_nome: str = "",
    max_dim: int = 800,
    quality: int = 82,
) -> str:
    """
    Se 'valor' for uma imagem em Base64 (data:image/...) e o Firebase Storage estiver
    habilitado, faz o upload automático e retorna a URL permanente.
    Caso já seja URL http(s), vazio, ou caso o upload falhe, retorna o valor original.
    """
    if valor is None:
        return ""
    s = str(valor).strip()
    if not s:
        return ""
    if not s.startswith("data:image"):
        return s
    if not storage_habilitado():
        return s

    try:
        url = upload_imagem(
            s,
            pasta=pasta,
            nome_arquivo=prefixo_nome or None,
            max_dim=max_dim,
            quality=quality,
        )
        return url or s
    except Exception as exc:
        print(f"[storage_service] Aviso: falha ao subir imagem para Firebase Storage ({exc}). Mantendo valor original.")
        return s


def extrair_blob_path_da_url(url: str) -> Optional[Tuple[str, str]]:
    """Extrai (bucket_name, blob_path) de uma URL do Firebase Storage."""
    if not url or not isinstance(url, str):
        return None
    m = re.match(
        r"^https://firebasestorage\.googleapis\.com/v0/b/([^/]+)/o/([^?]+)",
        url.strip(),
    )
    if not m:
        return None
    bucket_name = m.group(1)
    blob_path = urllib.parse.unquote(m.group(2))
    return bucket_name, blob_path


def deletar_imagem_por_url(url: str) -> bool:
    """Remove uma imagem do Firebase Storage a partir da sua URL permanente."""
    if not storage_habilitado():
        return False
    parsed = extrair_blob_path_da_url(url)
    if not parsed:
        return False
    bucket_name, blob_path = parsed
    if bucket_name != obter_nome_bucket():
        return False
    try:
        bucket = obter_bucket()
        if bucket is None:
            return False
        blob = bucket.blob(blob_path)
        if blob.exists():
            blob.delete()
            return True
        return False
    except Exception as exc:
        print(f"[storage_service] Aviso: falha ao deletar blob '{blob_path}': {exc}")
        return False


def testar_conexao_storage() -> Tuple[bool, str]:
    """Testa se o bucket está acessível com as credenciais atuais."""
    if not storage_habilitado():
        return False, "Firebase Storage não habilitado ou FIREBASE_STORAGE_BUCKET não definido."
    try:
        bucket = obter_bucket(forcar_recriar=True)
        if bucket is None:
            return False, "Não foi possível inicializar o cliente do bucket."
        existe = bucket.exists()
        if not existe:
            return False, f"Bucket '{bucket.name}' não encontrado."
        return True, f"Conexão confirmada com o bucket '{bucket.name}'."
    except Exception as exc:
        return False, f"Erro ao conectar ao Firebase Storage: {exc}"
