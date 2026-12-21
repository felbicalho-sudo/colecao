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
    page_title="Acervo de Vinil",
    page_icon="💿",
    layout="wide",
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


def get_recent_covers(limit: int = 36) -> list[dict[str, str]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT artist, title, cover_url
            FROM records
            WHERE status = 'confirmed'
              AND cover_url IS NOT NULL
              AND TRIM(cover_url) != ''
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    covers: list[dict[str, str]] = []
    for r in rows:
        url = (r["cover_url"] or "").strip()
        if url.startswith(("https://", "http://")):
            covers.append(
                {
                    "artist": r["artist"] or "",
                    "title": r["title"] or "",
                    "url": url,
                }
            )
    return covers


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
# Player do YouTube
# ---------------------------------------------------------------------------
def get_secret(name: str) -> str:
    value = os.getenv(name)
    if value:
        return value.strip()
    try:
        return str(st.secrets.get(name, "")).strip()
    except FileNotFoundError:
        return ""


@st.cache_data(ttl=86400, show_spinner=False)
def search_youtube(artist: str, title: str, api_key: str) -> str:
    # Procura primeiro uma playlist do álbum; depois, um vídeo completo.
    for kind, query in (("playlist", "album"), ("video", "full album")):
        resp = requests.get(
            "https://www.googleapis.com/youtube/v3/search",
            params={
                "part": "snippet",
                "q": f"{artist} {title} {query}",
                "type": kind,
                "maxResults": 1,
            },
            headers={"X-goog-api-key": api_key},
            timeout=8,
        )
        resp.raise_for_status()
        items = resp.json().get("items", [])
        if items:
            found = items[0]["id"]
            if kind == "playlist":
                return f"https://www.youtube.com/playlist?list={found['playlistId']}"
            return f"https://www.youtube.com/watch?v={found['videoId']}"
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


def _render_home_dynamic_backdrop(covers: list[dict[str, str]]) -> None:
    if covers:
        # Duplica o conjunto para permitir rolagem contínua sem buracos
        tiles = (covers * 2)[:48]
        tiles_html = "\n".join(
            f'<div class="vinyl-tile"><img src="{html.escape(item["url"], quote=True)}" '
            f'alt="{html.escape(item["artist"])} - {html.escape(item["title"])}" '
            f'loading="lazy" referrerpolicy="no-referrer" /></div>'
            for item in tiles
        )
    else:
        placeholder_tiles = "\n".join(
            f'<div class="vinyl-tile vinyl-tile--empty"><span>VINYL</span></div>'
            for _ in range(24)
        )
        tiles_html = placeholder_tiles

    st.markdown(
        f"""
        <style>
        .stApp {{
            background: radial-gradient(circle at 20% 15%, #1d1814 0%, #0d0b0a 62%, #070606 100%);
            overflow-x: hidden;
        }}
        .vinyl-backdrop {{
            position: fixed;
            inset: -8%;
            z-index: 0;
            pointer-events: none;
            overflow: hidden;
            opacity: 0.34;
            filter: blur(2.5px) saturate(1.12) contrast(1.06);
            transform: rotate(-6deg) scale(1.08);
        }}
        .vinyl-backdrop__grid {{
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(155px, 1fr));
            gap: 14px;
            animation: vinylDrift 42s linear infinite alternate;
        }}
        .vinyl-tile {{
            aspect-ratio: 1 / 1;
            border-radius: 10px;
            overflow: hidden;
            background: linear-gradient(135deg, #25201c, #12100f);
            border: 1px solid rgba(255, 255, 255, 0.08);
            box-shadow: 0 12px 28px rgba(0, 0, 0, 0.45);
        }}
        .vinyl-tile img {{
            width: 100%;
            height: 100%;
            object-fit: cover;
            display: block;
        }}
        .vinyl-tile--empty {{
            display: flex;
            align-items: center;
            justify-content: center;
            color: rgba(255, 224, 178, 0.22);
            font-size: 0.72rem;
            letter-spacing: 0.28em;
            font-weight: 600;
        }}
        .vinyl-backdrop__vignette {{
            position: fixed;
            inset: 0;
            z-index: 0;
            pointer-events: none;
            background:
                radial-gradient(circle at 50% 35%, rgba(12, 10, 9, 0.32) 0%, rgba(9, 8, 8, 0.86) 72%),
                linear-gradient(180deg, rgba(9, 8, 8, 0.65) 0%, rgba(9, 8, 8, 0.92) 100%);
        }}
        @keyframes vinylDrift {{
            0% {{ transform: translate3d(0, 0, 0); }}
            100% {{ transform: translate3d(-48px, -36px, 0); }}
        }}
        .block-container {{
            position: relative;
            z-index: 1;
        }}
        .vinyl-hero {{
            position: relative;
            padding: 2.6rem 2.4rem 2.2rem;
            margin-top: 1.4rem;
            margin-bottom: 1.8rem;
            border-radius: 22px;
            background: rgba(18, 15, 14, 0.72);
            backdrop-filter: blur(16px);
            -webkit-backdrop-filter: blur(16px);
            border: 1px solid rgba(255, 214, 165, 0.16);
            box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
        }}
        .vinyl-eyebrow {{
            display: inline-block;
            font-size: 0.76rem;
            letter-spacing: 0.18em;
            text-transform: uppercase;
            color: #e6b87d;
            margin-bottom: 0.6rem;
            font-weight: 600;
        }}
        .vinyl-title {{
            font-size: clamp(2.1rem, 4vw, 3.2rem);
            line-height: 1.08;
            font-weight: 700;
            color: #faf4ec;
            margin: 0 0 0.65rem 0;
            letter-spacing: -0.02em;
        }}
        .vinyl-subtitle {{
            color: rgba(245, 236, 224, 0.82);
            font-size: 1.05rem;
            margin: 0 0 1.4rem 0;
            max-width: 62ch;
        }}
        .vinyl-stats {{
            display: flex;
            flex-wrap: wrap;
            gap: 0.85rem;
        }}
        .vinyl-pill {{
            padding: 0.5rem 0.95rem;
            border-radius: 999px;
            background: rgba(255, 255, 255, 0.06);
            border: 1px solid rgba(255, 255, 255, 0.12);
            color: #f3e8d8;
            font-size: 0.88rem;
        }}
        .vinyl-card {{
            padding: 1.65rem 1.65rem 1.35rem;
            border-radius: 18px;
            background: rgba(20, 17, 16, 0.78);
            backdrop-filter: blur(14px);
            -webkit-backdrop-filter: blur(14px);
            border: 1px solid rgba(255, 255, 255, 0.12);
            box-shadow: 0 16px 38px rgba(0, 0, 0, 0.42);
            margin-bottom: 0.85rem;
        }}
        .vinyl-card h3 {{
            margin: 0 0 0.45rem 0;
            color: #fff8ef;
            font-size: 1.32rem;
        }}
        .vinyl-card p {{
            margin: 0;
            color: rgba(235, 225, 212, 0.78);
            font-size: 0.95rem;
            line-height: 1.45;
        }}
        </style>
        <div class="vinyl-backdrop" aria-hidden="true">
            <div class="vinyl-backdrop__grid">
                {tiles_html}
            </div>
        </div>
        <div class="vinyl-backdrop__vignette" aria-hidden="true"></div>
        """,
        unsafe_allow_html=True,
    )


def render_home() -> None:
    total_count, total_spent = get_totals()
    covers = get_recent_covers(limit=36)
    _render_home_dynamic_backdrop(covers)

    spent_fmt = f"R$ {total_spent:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    covers_label = f"{len(covers)} capas no mural" if covers else "Mural pronto para capas"

    st.markdown(
        f"""
        <section class="vinyl-hero">
            <span class="vinyl-eyebrow">Curadoria &amp; Catalogação</span>
            <h1 class="vinyl-title">💿 Catálogo de Discos de Vinil</h1>
            <p class="vinyl-subtitle">
                Selecione uma opção para iniciar — o mural ao fundo acompanha automaticamente as capas adicionadas ao acervo.
            </p>
            <div class="vinyl-stats">
                <span class="vinyl-pill"><strong>{total_count}</strong> discos catalogados</span>
                <span class="vinyl-pill"><strong>{spent_fmt}</strong> investidos</span>
                <span class="vinyl-pill">{html.escape(covers_label)}</span>
            </div>
        </section>
        """,
        unsafe_allow_html=True,
    )

    col1, col2 = st.columns(2, gap="large")
    with col1:
        st.markdown(
            """
            <div class="vinyl-card">
                <h3>Cadastrar Discos</h3>
                <p>Envie uma foto, valide duplicidades, ajuste campos e informe o valor pago.</p>
            </div>
            """,
            unsafe_allow_html=True,
        )
        if st.button("Ir para Cadastro", type="primary", use_container_width=True):
            st.session_state.page = "cadastro"
            st.rerun()

    with col2:
        st.markdown(
            """
            <div class="vinyl-card">
                <h3>Consultar Base de Dados</h3>
                <p>Dashboard com totais, busca por menu, capa, faixas e player do YouTube.</p>
            </div>
            """,
            unsafe_allow_html=True,
        )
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


if st.session_state.page == "home":
    render_home()
elif st.session_state.page == "cadastro":
    render_cadastro()
else:
    render_consulta()
