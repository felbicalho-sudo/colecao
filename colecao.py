# Sistema de gerenciamento de coleção de discos de vinil

import html
import json
import os
import random
import re
import sqlite3
import time
import unicodedata
import uuid
from datetime import datetime
from io import BytesIO
from typing import Any
from urllib.parse import quote, quote_plus

import requests
import streamlit as st
from google import genai
from google.genai import types
from google.genai.errors import APIError
from PIL import Image

DB_PATH = os.getenv("VINIL_DB_PATH", "vinil_colecao.db")

# Modelos tentados em ordem. Se um estiver sobrecarregado, o próximo assume.
FALLBACK_MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.1-flash-lite"]
TRANSIENT_CODES = (429, 500, 502, 503, 504)

st.set_page_config(
    page_title="Coleção de Discos do Dimas Bicalho",
    page_icon="💿",
    layout="wide",
    initial_sidebar_state="expanded",
)


# ---------------------------------------------------------------------------
# Banco de dados (SQLite)
# ---------------------------------------------------------------------------
def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                artist TEXT NOT NULL,
                title TEXT NOT NULL,
                normalized_key TEXT NOT NULL,
                year INTEGER,
                label TEXT,
                catalog_number TEXT,
                barcode TEXT,
                price_paid REAL DEFAULT 0.0,
                cover_url TEXT,
                tracklist_json TEXT DEFAULT '[]',
                youtube_url TEXT,
                status TEXT DEFAULT 'confirmed',
                confidence TEXT DEFAULT 'medium',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(records)")]
        if "youtube_url" not in columns:
            conn.execute("ALTER TABLE records ADD COLUMN youtube_url TEXT DEFAULT ''")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_norm_key ON records (normalized_key)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_barcode ON records (barcode)"
        )


def normalize_text(value: str) -> str:
    value = (value or "").lower().strip()
    value = re.sub(r"[^a-z0-9\s]", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value


def build_record_key(artist: str, title: str, catalog_number: str = "") -> str:
    base = f"{normalize_text(artist)}::{normalize_text(title)}"
    cat = normalize_text(catalog_number)
    return f"{base}::{cat}" if cat else base


def empty_draft(confidence: str = "manual") -> dict[str, Any]:
    return {
        "uid": uuid.uuid4().hex,
        "artist": "",
        "title": "",
        "year": None,
        "label": "",
        "catalog_number": "",
        "barcode": "",
        "price_paid": 0.0,
        "cover_url": "",
        "tracklist": [],
        "youtube_url": "",
        "confidence": confidence,
        "duplicates": [],
    }


def find_duplicates(
    artist: str,
    title: str,
    barcode: str = "",
    catalog_number: str = "",
) -> list[dict[str, Any]]:
    norm_key = build_record_key(artist, title, catalog_number)
    artist_title_key = f"{normalize_text(artist)}::{normalize_text(title)}"
    clean_barcode = re.sub(r"\D", "", barcode or "")

    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, artist, title, year, label, catalog_number, barcode, price_paid, status, normalized_key
            FROM records
            WHERE status = 'confirmed'
            """
        ).fetchall()

    matches: list[dict[str, Any]] = []
    for r in rows:
        r_key = r["normalized_key"] or ""
        r_at = "::".join(r_key.split("::")[:2])
        r_bar = re.sub(r"\D", "", r["barcode"] or "")

        same_barcode = bool(clean_barcode and r_bar and clean_barcode == r_bar)
        same_exact = bool(norm_key and r_key == norm_key)
        same_title = bool(artist_title_key and r_at == artist_title_key)

        if same_barcode or same_exact or same_title:
            matches.append(dict(r))
    return matches


def insert_record(data: dict[str, Any]) -> int:
    now = datetime.utcnow().isoformat()
    norm_key = build_record_key(
        data.get("artist", ""),
        data.get("title", ""),
        data.get("catalog_number", ""),
    )
    tracklist = data.get("tracklist", [])
    if isinstance(tracklist, str):
        tracklist_json = tracklist
    else:
        tracklist_json = json.dumps(tracklist, ensure_ascii=False)

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO records (
                artist, title, normalized_key, year, label, catalog_number,
                barcode, price_paid, cover_url, tracklist_json, youtube_url,
                status, confidence, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data["artist"].strip(),
                data["title"].strip(),
                norm_key,
                data.get("year"),
                (data.get("label") or "").strip(),
                (data.get("catalog_number") or "").strip(),
                (data.get("barcode") or "").strip(),
                float(data.get("price_paid") or 0.0),
                (data.get("cover_url") or "").strip(),
                tracklist_json,
                (data.get("youtube_url") or "").strip(),
                data.get("status", "confirmed"),
                data.get("confidence", "medium"),
                now,
                now,
            ),
        )
        return int(cur.lastrowid)


def update_record(record_id: int, data: dict[str, Any]) -> None:
    now = datetime.utcnow().isoformat()
    norm_key = build_record_key(
        data.get("artist", ""),
        data.get("title", ""),
        data.get("catalog_number", ""),
    )
    tracklist_json = json.dumps(data.get("tracklist", []), ensure_ascii=False)
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE records
            SET artist = ?, title = ?, normalized_key = ?, year = ?, label = ?,
                catalog_number = ?, barcode = ?, price_paid = ?, cover_url = ?,
                tracklist_json = ?, youtube_url = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                data["artist"].strip(),
                data["title"].strip(),
                norm_key,
                data.get("year"),
                (data.get("label") or "").strip(),
                (data.get("catalog_number") or "").strip(),
                (data.get("barcode") or "").strip(),
                float(data.get("price_paid") or 0.0),
                (data.get("cover_url") or "").strip(),
                tracklist_json,
                (data.get("youtube_url") or "").strip(),
                now,
                record_id,
            ),
        )


def list_records(search: str = "") -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM records WHERE status = 'confirmed' ORDER BY artist ASC, title ASC"
        ).fetchall()

    items = [dict(r) for r in rows]
    q = (search or "").strip().lower()
    if not q:
        return items
    return [
        it
        for it in items
        if q in (it["artist"] or "").lower()
        or q in (it["title"] or "").lower()
        or q in (it["label"] or "").lower()
        or q in (it["catalog_number"] or "").lower()
    ]


def get_totals() -> tuple[int, float]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS total_count, COALESCE(SUM(price_paid), 0.0) AS total_spent
            FROM records
            WHERE status = 'confirmed'
            """
        ).fetchone()
    return int(row["total_count"]), float(row["total_spent"])


# ---------------------------------------------------------------------------
# Análise de foto com Gemini Multimodal (retry 503/429 + jitter + fallback)
# ---------------------------------------------------------------------------
def analyze_vinyl_photo(image: Image.Image) -> list[dict[str, Any]]:
    api_key = os.getenv("GEMINI_API_KEY") or st.secrets.get("GEMINI_API_KEY", "")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY não configurada. Defina no ambiente ou em .streamlit/secrets.toml."
        )

    client = genai.Client(api_key=api_key)

    prepared = image.convert("RGB")
    max_w = 1600
    if prepared.width > max_w:
        ratio = max_w / prepared.width
        prepared = prepared.resize(
            (max_w, int(prepared.height * ratio)),
            Image.Resampling.LANCZOS,
        )

    buf = BytesIO()
    prepared.save(buf, format="JPEG", quality=85)
    img_bytes = buf.getvalue()

    prompt = """
    Analise esta foto de discos de vinil (lombadas, capas ou rótulos).
    Identifique cada disco visível e retorne EXCLUSIVAMENTE um JSON válido (sem markdown)
    no formato:
    {
      "records": [
        {
          "artist": "string",
          "title": "string",
          "year": 1980,
          "label": "string",
          "catalog_number": "string",
          "barcode": "string",
          "confidence": "high|medium|low"
        }
      ]
    }
    Se algum campo não estiver legível, use "" ou null.
    """

    preferred = str(
        os.getenv("GEMINI_MODEL") or st.secrets.get("GEMINI_MODEL", "")
    ).strip()
    models = list(dict.fromkeys(m for m in [preferred, *FALLBACK_MODELS] if m))

    last_error: Exception | None = None
    rounds = 3

    for round_number in range(rounds):
        for model_name in list(models):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[
                        types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"),
                        prompt,
                    ],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                )
                payload = json.loads(response.text or "{}")
                records = payload.get("records", [])
                return records if isinstance(records, list) else []
            except APIError as exc:
                last_error = exc
                if exc.code in (401, 403):
                    raise RuntimeError(
                        "A chave do Gemini foi recusada. Confira a configuração."
                    ) from exc
                if exc.code not in TRANSIENT_CODES:
                    models.remove(model_name)
            except Exception as exc:
                last_error = exc

        if not models:
            break
        if round_number < rounds - 1:
            time.sleep(5 * 2**round_number + random.uniform(0.2, 1.0))

    if isinstance(last_error, APIError) and last_error.code in TRANSIENT_CODES:
        raise RuntimeError(
            "O serviço do Google está sobrecarregado ou no limite de uso. "
            "Aguarde alguns minutos e clique em Analisar novamente."
        )
    raise RuntimeError(f"Não foi possível analisar a foto: {last_error}")


# ---------------------------------------------------------------------------
# Enriquecimento: Capa + Tracklist (MusicBrainz / Cover Art Archive)
# ---------------------------------------------------------------------------
def fold(value: str) -> str:
    """Remove acentos, pontuação e trechos entre parênteses para comparar nomes."""
    value = re.sub(r"\(.*?\)|\[.*?\]", " ", value or "")
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return " ".join(re.findall(r"[a-z0-9]+", value.lower()))


def same_album(artist: str, title: str, found: str) -> bool:
    found = fold(found)
    return all(part and part in found for part in (fold(artist), fold(title)))


def get_json(url: str, **kwargs) -> dict[str, Any]:
    kwargs.setdefault("headers", {"User-Agent": "VinilCatalog/1.0 (local-collection)"})
    resp = requests.get(url, timeout=10, **kwargs)
    resp.raise_for_status()
    return resp.json()


def year_of(value: Any) -> int | None:
    match = re.search(r"\d{4}", str(value or ""))
    return int(match.group(0)) if match else None


def from_discogs(artist: str, title: str) -> dict[str, Any]:
    token = get_secret("DISCOGS_TOKEN")
    if not token:
        return {}
    headers = {
        "User-Agent": "VinilCatalog/1.0 (local-collection)",
        "Authorization": f"Discogs token={token}",
    }
    # Prioriza a edição em vinil; se não houver, aceita qualquer formato.
    for extra in ({"format": "Vinyl"}, {}):
        results = get_json(
            "https://api.discogs.com/database/search",
            headers=headers,
            params={"q": f"{artist} {title}", "type": "release", "per_page": 10, **extra},
        ).get("results", [])
        for item in results:
            if item.get("cover_image") and same_album(artist, title, item.get("title", "")):
                detail = get_json(item["resource_url"], headers=headers)
                return {
                    "cover_url": item["cover_image"],
                    "tracklist": [
                        t["title"]
                        for t in detail.get("tracklist", [])
                        if t.get("title") and t.get("type_", "track") == "track"
                    ],
                    "year": year_of(item.get("year")),
                }
    return {}


def from_deezer(artist: str, title: str) -> dict[str, Any]:
    results = get_json(
        "https://api.deezer.com/search/album", params={"q": f"{artist} {title}"}
    ).get("data", [])
    for item in results:
        name = f"{item.get('artist', {}).get('name', '')} {item.get('title', '')}"
        if item.get("cover_xl") and same_album(artist, title, name):
            tracks = get_json(f"https://api.deezer.com/album/{item['id']}/tracks?limit=100")
            return {
                "cover_url": item["cover_xl"],
                "tracklist": [t["title"] for t in tracks.get("data", [])],
                "year": None,
            }
    return {}


def from_itunes(artist: str, title: str) -> dict[str, Any]:
    results = get_json(
        "https://itunes.apple.com/search",
        params={"term": f"{artist} {title}", "entity": "album", "country": "BR", "limit": 10},
    ).get("results", [])
    for item in results:
        name = f"{item.get('artistName', '')} {item.get('collectionName', '')}"
        if item.get("artworkUrl100") and same_album(artist, title, name):
            songs = get_json(
                "https://itunes.apple.com/lookup",
                params={"id": item["collectionId"], "entity": "song", "country": "BR"},
            ).get("results", [])
            return {
                "cover_url": item["artworkUrl100"].replace("100x100", "600x600"),
                "tracklist": [s["trackName"] for s in songs if s.get("wrapperType") == "track"],
                "year": year_of(item.get("releaseDate")),
            }
    return {}


def from_musicbrainz(artist: str, title: str) -> dict[str, Any]:
    releases = get_json(
        "https://musicbrainz.org/ws/2/release",
        params={"query": f'artist:"{artist}" AND release:"{title}"', "fmt": "json", "limit": 5},
    ).get("releases", [])
    for rel in releases:
        cover_url = f"https://coverartarchive.org/release/{rel['id']}/front-500"
        if requests.head(cover_url, timeout=8, allow_redirects=True).status_code != 200:
            continue
        detail = get_json(
            f"https://musicbrainz.org/ws/2/release/{rel['id']}",
            params={"inc": "recordings", "fmt": "json"},
        )
        return {
            "cover_url": cover_url,
            "tracklist": [
                t["title"] for m in detail.get("media", []) for t in m.get("tracks", [])
            ],
            "year": year_of(rel.get("date")),
        }
    return {}


def fetch_metadata_and_cover(artist: str, title: str) -> dict[str, Any]:
    # Consulta as bases em sequência até encontrar a capa.
    # Sem cache: uma busca sem resultado pode ser repetida logo em seguida.
    result: dict[str, Any] = {"cover_url": "", "tracklist": [], "year": None}
    for source in (from_discogs, from_deezer, from_itunes, from_musicbrainz):
        try:
            found = source(artist, title)
        except (requests.RequestException, KeyError, ValueError):
            continue
        for key, value in found.items():
            result[key] = result[key] or value
        if result["cover_url"] and result["tracklist"]:
            break
    return result


# ---------------------------------------------------------------------------
# Player do YouTube + Links de Streaming
# ---------------------------------------------------------------------------
def get_secret(name: str) -> str:
    value = os.getenv(name)
    if value:
        return value.strip()
    try:
        return str(st.secrets.get(name, "")).strip()
    except FileNotFoundError:
        return ""


def _parse_iso_duration_seconds(duration: str) -> int:
    match = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration or "")
    if not match:
        return 0
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


@st.cache_data(ttl=86400, show_spinner=False)
def search_youtube(artist: str, title: str, api_key: str) -> str:
    headers = {"X-goog-api-key": api_key}

    # 1) Tenta playlists e escolhe a que realmente tem várias faixas (evita playlist com 1 vídeo)
    resp_pl = requests.get(
        "https://www.googleapis.com/youtube/v3/search",
        params={
            "part": "snippet",
            "q": f"{artist} {title} full album",
            "type": "playlist",
            "maxResults": 5,
        },
        headers=headers,
        timeout=8,
    )
    resp_pl.raise_for_status()
    pl_items = resp_pl.json().get("items", [])
    pl_ids = [
        item["id"]["playlistId"]
        for item in pl_items
        if item.get("id", {}).get("playlistId")
    ]
    if pl_ids:
        pl_details = requests.get(
            "https://www.googleapis.com/youtube/v3/playlists",
            params={
                "part": "contentDetails,snippet",
                "id": ",".join(pl_ids),
            },
            headers=headers,
            timeout=8,
        )
        pl_details.raise_for_status()
        best_pl_id = ""
        best_count = 0
        for pl in pl_details.json().get("items", []):
            item_count = int(pl.get("contentDetails", {}).get("itemCount") or 0)
            if item_count >= 4 and item_count > best_count:
                best_count = item_count
                best_pl_id = pl["id"]
        if best_pl_id:
            return f"https://www.youtube.com/playlist?list={best_pl_id}"

    # 2) Fallback: procura um vídeo de álbum completo (duração >= 20 minutos)
    resp_vid = requests.get(
        "https://www.googleapis.com/youtube/v3/search",
        params={
            "part": "snippet",
            "q": f"{artist} {title} full album",
            "type": "video",
            "videoDuration": "long",
            "maxResults": 5,
        },
        headers=headers,
        timeout=8,
    )
    resp_vid.raise_for_status()
    vid_items = resp_vid.json().get("items", [])
    vid_ids = [
        item["id"]["videoId"]
        for item in vid_items
        if item.get("id", {}).get("videoId")
    ]
    if vid_ids:
        vid_details = requests.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={
                "part": "contentDetails,snippet",
                "id": ",".join(vid_ids),
            },
            headers=headers,
            timeout=8,
        )
        vid_details.raise_for_status()
        for vid in vid_details.json().get("items", []):
            secs = _parse_iso_duration_seconds(
                vid.get("contentDetails", {}).get("duration", "")
            )
            if secs >= 1200:
                return f"https://www.youtube.com/watch?v={vid['id']}"
        # Se nenhum passou de 20 min, retorna o primeiro vídeo longo encontrado
        return f"https://www.youtube.com/watch?v={vid_ids[0]}"

    return ""


def resolve_youtube_url(artist: str, title: str, existing: str = "") -> str:
    if existing.strip():
        return existing.strip()
    api_key = get_secret("YOUTUBE_API_KEY")
    if not api_key:
        return ""
    try:
        return search_youtube(artist, title, api_key)
    except (requests.RequestException, KeyError, ValueError):
        st.toast("Não foi possível consultar o YouTube agora.")
        return ""


def youtube_embed_url(url: str) -> str:
    playlist = re.search(r"[?&]list=([\w-]+)", url)
    if playlist:
        return f"https://www.youtube.com/embed/videoseries?list={playlist.group(1)}"
    video = re.search(r"(?:v=|youtu\.be/|embed/|shorts/)([\w-]{11})", url)
    return f"https://www.youtube.com/embed/{video.group(1)}" if video else ""


def build_streaming_links(artist: str, title: str) -> dict[str, str]:
    query = f"{artist or ''} {title or ''}".strip()
    yt_music_url = f"https://music.youtube.com/search?q={quote_plus(query)}"
    spotify_url = f"https://open.spotify.com/search/{quote(query)}"
    deezer_url = f"https://www.deezer.com/search/{quote(query)}"

    try:
        results = get_json(
            "https://api.deezer.com/search/album", params={"q": query}
        ).get("data", [])
        for item in results:
            name = f"{item.get('artist', {}).get('name', '')} {item.get('title', '')}"
            if item.get("link") and same_album(artist, title, name):
                deezer_url = item["link"]
                break
    except (requests.RequestException, KeyError, ValueError):
        pass

    return {
        "YouTube Music": yt_music_url,
        "Spotify": spotify_url,
        "Deezer": deezer_url,
    }


# ---------------------------------------------------------------------------
# Estilo visual (somente apresentação — não altera lógica de negócio)
# ---------------------------------------------------------------------------
def format_brl(value: float) -> str:
    return f"R$ {value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def get_ui_snapshot() -> dict[str, Any]:
    with get_conn() as conn:
        cover_rows = conn.execute(
            """
            SELECT artist, title, cover_url
            FROM records
            WHERE status = 'confirmed'
              AND cover_url IS NOT NULL
              AND TRIM(cover_url) != ''
            ORDER BY id DESC
            LIMIT 32
            """
        ).fetchall()
        ai_count_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM records
            WHERE status = 'confirmed'
              AND COALESCE(confidence, '') != 'manual'
            """
        ).fetchone()

    total_count, total_spent = get_totals()
    covers = [
        {"artist": r["artist"] or "", "title": r["title"] or "", "url": (r["cover_url"] or "").strip()}
        for r in cover_rows
        if (r["cover_url"] or "").strip().startswith(("http://", "https://"))
    ]
    return {
        "total_count": total_count,
        "total_spent": total_spent,
        "avg_price": (total_spent / total_count) if total_count else 0.0,
        "ai_count": int(ai_count_row["cnt"]) if ai_count_row else 0,
        "pending_count": len(st.session_state.get("pending_drafts", [])),
        "covers": covers,
    }


def inject_theme_css() -> None:
    st.markdown(
        """
        <style>
        /* Área principal em fundo branco limpo */
        .stApp {
            background-color: #ffffff;
            color: #111827;
        }
        /* Barra lateral esquerda branca */
        section[data-testid="stSidebar"] {
            background-color: #ffffff;
            border-right: 1px solid #e5e7eb;
        }
        section[data-testid="stSidebar"] .block-container {
            padding-top: 1.25rem;
        }
        .sidebar-brand {
            display: flex;
            align-items: center;
            gap: 0.7rem;
            padding: 0.25rem 0 1.1rem 0;
            border-bottom: 1px solid #f1f5f9;
            margin-bottom: 1rem;
        }
        .sidebar-logo {
            width: 36px;
            height: 36px;
            border-radius: 50%;
            background: radial-gradient(circle, #ffffff 18%, #111827 20%, #111827 65%, #374151 100%);
            flex-shrink: 0;
        }
        .sidebar-brand-title {
            font-size: 0.88rem;
            font-weight: 700;
            color: #111827;
            line-height: 1.2;
            letter-spacing: 0.01em;
        }
        .sidebar-brand-sub {
            font-size: 0.74rem;
            color: #6b7280;
        }
        .sidebar-section-label {
            font-size: 0.68rem;
            font-weight: 700;
            letter-spacing: 0.09em;
            text-transform: uppercase;
            color: #9ca3af;
            margin: 1rem 0 0.4rem 0;
        }
        .sidebar-footer {
            margin-top: 2rem;
            padding: 0.75rem;
            border-radius: 10px;
            background: #f8fafc;
            border: 1px solid #e5e7eb;
            font-size: 0.78rem;
            color: #374151;
        }
        .sidebar-footer strong {
            color: #111827;
            display: block;
        }
        .sidebar-dot {
            display: inline-block;
            width: 7px;
            height: 7px;
            border-radius: 50%;
            background: #10b981;
            margin-right: 5px;
        }
        /* Faixa superior escura com mosaico de capas */
        .top-mosaic-bar {
            background: #111315;
            border-radius: 14px;
            padding: 0.85rem 1.1rem 1rem 1.1rem;
            margin-bottom: 1.35rem;
            box-shadow: 0 6px 20px rgba(17, 24, 39, 0.14);
            overflow: hidden;
        }
        .top-mosaic-meta {
            display: flex;
            justify-content: space-between;
            align-items: center;
            color: #d1d5db;
            font-size: 0.7rem;
            letter-spacing: 0.06em;
            text-transform: uppercase;
            margin-bottom: 0.6rem;
        }
        .top-mosaic-grid {
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(56px, 1fr));
            gap: 6px;
        }
        .top-mosaic-tile {
            aspect-ratio: 1 / 1;
            border-radius: 5px;
            overflow: hidden;
            background: linear-gradient(135deg, #27272a, #18181b);
            border: 1px solid rgba(255, 255, 255, 0.08);
        }
        .top-mosaic-tile img {
            width: 100%;
            height: 100%;
            object-fit: cover;
            display: block;
        }
        .top-mosaic-tile--empty {
            display: flex;
            align-items: center;
            justify-content: center;
            color: rgba(255, 255, 255, 0.18);
            font-size: 0.52rem;
            letter-spacing: 0.08em;
        }
        /* Cartões KPI da área principal */
        .kpi-grid {
            display: grid;
            grid-template-columns: repeat(4, minmax(0, 1fr));
            gap: 0.9rem;
            margin: 1rem 0 1.4rem 0;
        }
        .kpi-card {
            background: #ffffff;
            border: 1px solid #e5e7eb;
            border-radius: 12px;
            padding: 1rem 1.1rem;
            box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04);
        }
        .kpi-label {
            font-size: 0.78rem;
            color: #6b7280;
            margin-bottom: 0.25rem;
        }
        .kpi-value {
            font-size: 1.45rem;
            font-weight: 700;
            color: #111827;
            line-height: 1.2;
        }
        .kpi-sub {
            font-size: 0.73rem;
            color: #059669;
            margin-top: 0.2rem;
        }
        .kpi-sub--muted {
            color: #6b7280;
        }
        .block-container {
            padding-top: 1.2rem;
            padding-bottom: 2rem;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def render_top_mosaic(snapshot: dict[str, Any]) -> None:
    covers = snapshot["covers"]
    if covers:
        tiles_html = "".join(
            f'<div class="top-mosaic-tile">'
            f'<img src="{html.escape(c["url"], quote=True)}" '
            f'alt="{html.escape(c["artist"])} - {html.escape(c["title"])}" '
            f'loading="lazy" referrerpolicy="no-referrer" /></div>'
            for c in covers[:30]
        )
    else:
        tiles_html = "".join(
            '<div class="top-mosaic-tile top-mosaic-tile--empty">LP</div>'
            for _ in range(18)
        )

    st.markdown(
        f"""
        <div class="top-mosaic-bar">
            <div class="top-mosaic-meta">
                <span>Discos recentemente adicionados &bull; {snapshot["total_count"]} LPs no acervo</span>
                <span>{len(covers)} capas no mural</span>
            </div>
            <div class="top-mosaic-grid">
                {tiles_html}
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_sidebar(snapshot: dict[str, Any]) -> None:
    with st.sidebar:
        st.markdown(
            """
            <div class="sidebar-brand">
                <div class="sidebar-logo"></div>
                <div>
                    <div class="sidebar-brand-title">Coleção de Discos do Dimas Bicalho</div>
                    <div class="sidebar-brand-sub">Gestão de Coleção</div>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        if st.button(
            "🏠  Painel Principal",
            type="primary" if st.session_state.page == "home" else "secondary",
            use_container_width=True,
        ):
            st.session_state.page = "home"
            st.rerun()

        st.markdown('<div class="sidebar-section-label">Cadastro</div>', unsafe_allow_html=True)
        if st.button(
            "📷  Cadastrar por Foto",
            type="primary" if st.session_state.page == "cadastro" else "secondary",
            use_container_width=True,
        ):
            st.session_state.page = "cadastro"
            st.rerun()

        if st.button("➕  Cadastro Manual", use_container_width=True):
            st.session_state.pending_drafts.append(empty_draft("manual"))
            st.session_state.page = "cadastro"
            st.rerun()

        st.markdown('<div class="sidebar-section-label">Consulta</div>', unsafe_allow_html=True)
        if st.button(
            "🔍  Consultar Coleção",
            type="primary" if st.session_state.page == "consulta" else "secondary",
            use_container_width=True,
        ):
            st.session_state.page = "consulta"
            st.rerun()

        st.markdown(
            f"""
            <div class="sidebar-footer">
                <strong>Coleção de {snapshot["total_count"]} Discos</strong>
                <span class="sidebar-dot"></span>Banco de Dados Ativo
            </div>
            """,
            unsafe_allow_html=True,
        )


# ---------------------------------------------------------------------------
# Navegação (Landing Page + Páginas)
# ---------------------------------------------------------------------------
init_db()

if "page" not in st.session_state:
    st.session_state.page = "home"
if "pending_drafts" not in st.session_state:
    st.session_state.pending_drafts = []
if "analysis_error" not in st.session_state:
    st.session_state.analysis_error = ""


def render_home(snapshot: dict[str, Any]) -> None:
    st.markdown("## Coleção de Discos do Dimas Bicalho")
    st.caption("Sistema inteligente de catalogação e controle financeiro")

    ai_pct = (snapshot["ai_count"] / snapshot["total_count"] * 100.0) if snapshot["total_count"] else 0.0
    st.markdown(
        f"""
        <div class="kpi-grid">
            <div class="kpi-card">
                <div class="kpi-label">Total de Discos</div>
                <div class="kpi-value">{snapshot["total_count"]} LPs</div>
                <div class="kpi-sub">Acervo confirmado</div>
            </div>
            <div class="kpi-card">
                <div class="kpi-label">Valor Investido</div>
                <div class="kpi-value">{format_brl(snapshot["total_spent"])}</div>
                <div class="kpi-sub kpi-sub--muted">Média de {format_brl(snapshot["avg_price"])} / disco</div>
            </div>
            <div class="kpi-card">
                <div class="kpi-label">Cadastrados via IA</div>
                <div class="kpi-value">{snapshot["ai_count"]} discos</div>
                <div class="kpi-sub kpi-sub--muted">{ai_pct:.1f}% por foto</div>
            </div>
            <div class="kpi-card">
                <div class="kpi-label">Pendentes de Revisão</div>
                <div class="kpi-value">{snapshot["pending_count"]} rascunhos</div>
                <div class="kpi-sub kpi-sub--muted">Aguardando confirmação</div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    col1, col2 = st.columns(2, gap="large")
    with col1:
        with st.container(border=True):
            st.subheader("Novo Cadastro por Foto")
            st.caption("Envie uma foto, valide duplicidades, ajuste campos e informe o valor pago.")
            if st.button("Ir para Cadastro", type="primary", use_container_width=True):
                st.session_state.page = "cadastro"
                st.rerun()

    with col2:
        with st.container(border=True):
            st.subheader("Busca Rápida na Coleção")
            st.caption("Dashboard com totais, busca por menu, capa, faixas e player do YouTube.")
            if st.button("Ir para Consulta", use_container_width=True):
                st.session_state.page = "consulta"
                st.rerun()


def render_cadastro() -> None:
    col_top, _ = st.columns([1, 5])
    with col_top:
        if st.button("← Voltar ao início"):
            st.session_state.page = "home"
            st.rerun()

    st.header("Cadastro de Discos por Foto")
    uploaded = st.file_uploader(
        "Envie uma foto da lombada, lote de discos ou capa",
        type=["jpg", "jpeg", "png", "webp"],
    )

    if uploaded is not None:
        img = Image.open(uploaded)
        st.image(img, caption="Imagem enviada", width=420)

        if st.button("Analisar foto e identificar discos", type="primary"):
            st.session_state.analysis_error = ""
            with st.spinner("Analisando imagem e verificando metadados..."):
                try:
                    detected = analyze_vinyl_photo(img)
                except Exception as exc:
                    st.session_state.analysis_error = str(exc)
                    detected = []

                if not st.session_state.analysis_error:
                    drafts: list[dict[str, Any]] = []
                    for item in detected:
                        artist = item.get("artist") or "Artista não identificado"
                        title = item.get("title") or "Álbum não identificado"
                        meta = fetch_metadata_and_cover(artist, title)
                        dups = find_duplicates(
                            artist,
                            title,
                            barcode=item.get("barcode", ""),
                            catalog_number=item.get("catalog_number", ""),
                        )
                        drafts.append(
                            {
                                "uid": uuid.uuid4().hex,
                                "artist": artist,
                                "title": title,
                                "year": item.get("year") or meta.get("year"),
                                "label": item.get("label") or "",
                                "catalog_number": item.get("catalog_number") or "",
                                "barcode": item.get("barcode") or "",
                                "price_paid": 0.0,
                                "cover_url": meta.get("cover_url") or "",
                                "tracklist": meta.get("tracklist") or [],
                                "youtube_url": "",
                                "confidence": item.get("confidence") or "medium",
                                "duplicates": dups,
                            }
                        )

                    st.session_state.pending_drafts = drafts or [empty_draft("manual")]
                    st.rerun()

    if st.session_state.analysis_error:
        st.error(f"Falha na análise: {st.session_state.analysis_error}")
        if st.button("Abrir rascunho manual de disco", type="secondary"):
            st.session_state.pending_drafts.append(empty_draft("manual"))
            st.session_state.analysis_error = ""
            st.rerun()

    if st.session_state.pending_drafts:
        st.divider()
        st.subheader("Confirmação e correção antes de salvar")
        st.info("Revise os dados extraídos, corrija o que for necessário e informe o valor pago.")

        saved_indices: list[int] = []
        for idx, draft in enumerate(st.session_state.pending_drafts):
            dups = find_duplicates(
                draft.get("artist", ""),
                draft.get("title", ""),
                barcode=draft.get("barcode", ""),
                catalog_number=draft.get("catalog_number", ""),
            )

            uid = draft.get("uid", idx)

            with st.expander(
                f"Disco #{idx + 1}: {draft.get('artist') or 'Sem artista'} — {draft.get('title') or 'Sem título'}",
                expanded=True,
            ):
                if dups:
                    dup_labels = ", ".join(
                        f"#{d['id']} ({d['artist']} - {d['title']})" for d in dups
                    )
                    st.warning(f"Possível duplicidade encontrada na base: {dup_labels}")

                c1, c2, c3 = st.columns(3)
                artist = c1.text_input("Artista", value=draft.get("artist", ""), key=f"art_{uid}")
                title = c2.text_input("Título do disco", value=draft.get("title", ""), key=f"tit_{uid}")
                price_paid = c3.number_input(
                    "Valor pago (R$)",
                    min_value=0.0,
                    step=5.0,
                    value=float(draft.get("price_paid") or 0.0),
                    key=f"price_{uid}",
                )

                c4, c5, c6, c7 = st.columns(4)
                year = c4.number_input(
                    "Ano",
                    min_value=1900,
                    max_value=2030,
                    value=int(draft["year"]) if draft.get("year") else 1980,
                    key=f"yr_{uid}",
                )
                label = c5.text_input("Selo / Gravadora", value=draft.get("label", ""), key=f"lbl_{uid}")
                cat = c6.text_input("Nº de catálogo", value=draft.get("catalog_number", ""), key=f"cat_{uid}")
                barcode = c7.text_input("Código de barras", value=draft.get("barcode", ""), key=f"bar_{uid}")

                youtube_ref = st.text_input(
                    "Link do álbum no YouTube (opcional)",
                    value=draft.get("youtube_url", ""),
                    key=f"sp_{uid}",
                )

                col_save, col_skip = st.columns([1, 1])
                if col_save.button("Confirmar e salvar disco", key=f"save_{uid}", type="primary"):
                    if not artist.strip() or not title.strip():
                        st.error("Informe ao menos artista e título.")
                    else:
                        meta = fetch_metadata_and_cover(artist, title)
                        yt_link = resolve_youtube_url(artist, title, youtube_ref)
                        insert_record(
                            {
                                "artist": artist,
                                "title": title,
                                "year": int(year),
                                "label": label,
                                "catalog_number": cat,
                                "barcode": barcode,
                                "price_paid": price_paid,
                                "cover_url": draft.get("cover_url") or meta.get("cover_url", ""),
                                "tracklist": draft.get("tracklist") or meta.get("tracklist", []),
                                "youtube_url": yt_link,
                                "confidence": draft.get("confidence", "manual"),
                            }
                        )
                        saved_indices.append(idx)
                        st.success(f"Disco '{artist} - {title}' salvo com sucesso.")

                if col_skip.button("Descartar rascunho", key=f"skip_{uid}"):
                    saved_indices.append(idx)

        if saved_indices:
            st.session_state.pending_drafts = [
                d for i, d in enumerate(st.session_state.pending_drafts) if i not in saved_indices
            ]
            st.rerun()


def render_consulta() -> None:
    col_top, _ = st.columns([1, 5])
    with col_top:
        if st.button("← Voltar ao início"):
            st.session_state.page = "home"
            st.rerun()

    st.header("Dashboard da Coleção")

    total_count, total_spent = get_totals()
    k1, k2 = st.columns(2)
    k1.metric("Total de discos", total_count)
    k2.metric(
        "Valor total investido",
        f"R$ {total_spent:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
    )

    st.divider()
    search = st.text_input("Buscar por artista, álbum, selo ou catálogo")
    records = list_records(search)

    if not records:
        st.info("Nenhum disco encontrado na base.")
        return

    options = {
        f"{r['artist']} — {r['title']} ({r['year'] or 's/d'}) [#{r['id']}]": r
        for r in records
    }
    selected_label = st.selectbox("Selecione um disco no menu", list(options.keys()))
    rec = options[selected_label]

    col_cover, col_tracks = st.columns([3, 7], gap="large")

    with col_cover:
        if rec.get("cover_url"):
            st.image(rec["cover_url"], caption=f"{rec['artist']} - {rec['title']}", use_container_width=True)
        else:
            st.warning("Capa não encontrada nos provedores consultados.")

        if not rec.get("cover_url") and st.button("Buscar capa novamente", key=f"cover_{rec['id']}"):
            with st.spinner("Consultando as bases de capas..."):
                meta = fetch_metadata_and_cover(rec["artist"], rec["title"])
            if meta["cover_url"]:
                saved_tracks = json.loads(rec.get("tracklist_json") or "[]")
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE records SET cover_url = ?, tracklist_json = ? WHERE id = ?",
                        (
                            meta["cover_url"],
                            json.dumps(saved_tracks or meta["tracklist"], ensure_ascii=False),
                            rec["id"],
                        ),
                    )
                st.session_state.pop(f"ed_cov_{rec['id']}", None)
                st.session_state.pop(f"ed_tracks_{rec['id']}", None)
                st.rerun()
            else:
                st.info("Nenhuma capa encontrada. Cole o endereço da imagem na edição.")

        st.markdown(f"**Selo:** {rec.get('label') or '—'}")
        st.markdown(f"**Ano:** {rec.get('year') or '—'}")
        st.markdown(f"**Catálogo:** {rec.get('catalog_number') or '—'}")
        st.markdown(f"**Valor pago:** R$ {float(rec.get('price_paid') or 0.0):,.2f}")

    with col_tracks:
        st.subheader("Faixas do álbum")
        try:
            tracks = json.loads(rec.get("tracklist_json") or "[]")
        except Exception:
            tracks = []

        if tracks:
            for i, track in enumerate(tracks, start=1):
                st.write(f"{i}. {track}")
        else:
            st.caption("Tracklist não disponível para este registro.")

        st.subheader("Ouvir no YouTube")
        yt_link = (rec.get("youtube_url") or "").strip()
        if not yt_link:
            # Completa discos já cadastrados sem o álbum vinculado
            yt_link = resolve_youtube_url(rec["artist"], rec["title"])
            if yt_link:
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE records SET youtube_url = ? WHERE id = ?",
                        (yt_link, rec["id"]),
                    )
        embed_url = youtube_embed_url(yt_link)
        if embed_url:
            st.components.v1.iframe(embed_url, height=400)
        else:
            st.caption(
                "Álbum não localizado no YouTube. Confira a chave de acesso ou informe o link na edição."
            )

        if st.button("Buscar álbum completo no YouTube", key=f"yt_refresh_{rec['id']}"):
            search_youtube.clear()
            new_yt = resolve_youtube_url(rec["artist"], rec["title"])
            if new_yt:
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE records SET youtube_url = ? WHERE id = ?",
                        (new_yt, rec["id"]),
                    )
                st.session_state.pop(f"ed_sp_{rec['id']}", None)
                st.rerun()
            else:
                st.info("Não foi encontrada uma playlist ou vídeo completo para este álbum.")

        st.subheader("Onde ouvir o álbum completo")
        links = build_streaming_links(rec["artist"], rec["title"])
        l1, l2, l3 = st.columns(3)
        l1.link_button("YouTube Music", links["YouTube Music"], use_container_width=True)
        l2.link_button("Spotify", links["Spotify"], use_container_width=True)
        l3.link_button("Deezer", links["Deezer"], use_container_width=True)

    with st.expander("Editar dados ou valor pago deste disco"):
        new_artist = st.text_input("Artista", value=rec["artist"], key=f"ed_art_{rec['id']}")
        new_title = st.text_input("Título", value=rec["title"], key=f"ed_tit_{rec['id']}")
        new_price = st.number_input(
            "Valor pago (R$)",
            min_value=0.0,
            step=5.0,
            value=float(rec.get("price_paid") or 0.0),
            key=f"ed_price_{rec['id']}",
        )
        new_cover = st.text_input("URL da capa", value=rec.get("cover_url") or "", key=f"ed_cov_{rec['id']}")
        new_yt = st.text_input("Link do YouTube", value=rec.get("youtube_url") or "", key=f"ed_sp_{rec['id']}")
        tracks_text = st.text_area(
            "Faixas (uma por linha)",
            value="\n".join(tracks),
            height=160,
            key=f"ed_tracks_{rec['id']}",
        )

        if st.button("Salvar alterações"):
            updated_tracks = [line.strip() for line in tracks_text.splitlines() if line.strip()]
            yt_clean = resolve_youtube_url(new_artist, new_title, new_yt)
            update_record(
                rec["id"],
                {
                    "artist": new_artist,
                    "title": new_title,
                    "year": rec.get("year"),
                    "label": rec.get("label") or "",
                    "catalog_number": rec.get("catalog_number") or "",
                    "barcode": rec.get("barcode") or "",
                    "price_paid": new_price,
                    "cover_url": new_cover,
                    "tracklist": updated_tracks,
                    "youtube_url": yt_clean,
                },
            )
            st.success("Registro atualizado.")
            st.rerun()


inject_theme_css()
ui_snapshot = get_ui_snapshot()
render_sidebar(ui_snapshot)
render_top_mosaic(ui_snapshot)

if st.session_state.page == "home":
    render_home(ui_snapshot)
elif st.session_state.page == "cadastro":
    render_cadastro()
else:
    render_consulta()
