# Sistema de gerenciamento de coleção de discos de vinil

import json
import os
import random
import re
import sqlite3
import time
import unicodedata
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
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
        new_columns = (
            ("market_low", "REAL"),
            ("market_for_sale", "INTEGER DEFAULT 0"),
            ("market_updated_at", "TEXT"),
            ("discogs_release_id", "INTEGER"),
            ("market_orig_value", "REAL"),
            ("market_orig_currency", "TEXT"),
            ("market_fx", "REAL"),
            ("ml_price", "REAL"),
            ("ml_note", "TEXT"),
            ("ml_updated_at", "TEXT"),
        )
        if "market_fx" not in columns:
            # Primeira vez com conversão de moeda: força nova consulta de todos os discos.
            for name, ddl in new_columns:
                if name not in columns:
                    conn.execute(f"ALTER TABLE records ADD COLUMN {name} {ddl}")
            conn.execute("UPDATE records SET market_updated_at = NULL")
        else:
            for name, ddl in new_columns:
                if name not in columns:
                    conn.execute(f"ALTER TABLE records ADD COLUMN {name} {ddl}")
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


def latest_covers(limit: int = 12) -> list[dict[str, str]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT artist, title, cover_url FROM records
            WHERE status = 'confirmed' AND COALESCE(cover_url, '') != ''
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [{"a": r["artist"], "t": r["title"], "u": r["cover_url"]} for r in rows]


# ---------------------------------------------------------------------------
# Preço de referência (Discogs)
# ---------------------------------------------------------------------------
MARKET_STALE_DAYS = 7
BR_TZ = timezone(timedelta(hours=-3))


def brl(value: float | None) -> str:
    return f"R$ {float(value or 0.0):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def now_br() -> str:
    return datetime.now(BR_TZ).strftime("%Y-%m-%d %H:%M")


def discogs_headers() -> dict[str, str]:
    headers = {"User-Agent": "VinilCatalog/1.0 (local-collection)"}
    token = get_secret("DISCOGS_TOKEN")
    if token:
        headers["Authorization"] = f"Discogs token={token}"
    return headers


def find_discogs_release_id(artist: str, title: str) -> int | None:
    headers = discogs_headers()
    for extra in ({"format": "Vinyl"}, {}):
        results = get_json(
            "https://api.discogs.com/database/search",
            headers=headers,
            params={"q": f"{artist} {title}", "type": "release", "per_page": 10, **extra},
        ).get("results", [])
        for item in results:
            if same_album(artist, title, item.get("title", "")):
                return int(item["id"])
    return None


@st.cache_data(ttl=3600, show_spinner=False)
def usd_brl_rate() -> float:
    # Cotação pública do dólar em reais, atualizada a cada hora.
    resp = requests.get("https://economia.awesomeapi.com.br/json/last/USD-BRL", timeout=8)
    resp.raise_for_status()
    return float(resp.json()["USDBRL"]["bid"])


def usd(value: float | None) -> str:
    return f"US$ {float(value or 0.0):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def fetch_discogs_market(release_id: int) -> dict[str, Any]:
    data = get_json(
        f"https://api.discogs.com/marketplace/stats/{release_id}",
        headers=discogs_headers(),
        params={"curr_abbr": "BRL"},
    )
    price = data.get("lowest_price") or {}
    value = price.get("value")
    currency = (price.get("currency") or "BRL").upper()
    result: dict[str, Any] = {
        "low": None,
        "for_sale": int(data.get("num_for_sale") or 0),
        "orig_value": float(value) if value is not None else None,
        "orig_currency": currency,
        "fx": None,
    }
    if value is None:
        return result
    if currency == "BRL":
        result["low"] = round(float(value), 2)
    elif currency == "USD":
        rate = usd_brl_rate()
        result["fx"] = rate
        result["low"] = round(float(value) * rate, 2)
    else:
        raise ValueError(f"Moeda não suportada: {currency}")
    return result


def refresh_market_price(
    record_id: int, artist: str, title: str, release_id: int | None = None
) -> str:
    """Atualiza o preço de referência de um disco. Devolve uma mensagem de erro, ou vazio."""
    try:
        if not release_id:
            release_id = find_discogs_release_id(artist, title)
        market = (
            fetch_discogs_market(release_id)
            if release_id
            else {"low": None, "for_sale": 0, "orig_value": None, "orig_currency": None, "fx": None}
        )
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status == 429:
            return "O limite de consultas do Discogs foi atingido. Aguarde um minuto e tente de novo."
        if status == 404:
            release_id = None
            market = {"low": None, "for_sale": 0, "orig_value": None, "orig_currency": None, "fx": None}
        else:
            return "Não foi possível consultar o Discogs agora. Tente novamente em alguns minutos."
    except (requests.RequestException, KeyError, ValueError, TypeError):
        return "Não foi possível consultar o Discogs agora. Tente novamente em alguns minutos."

    with get_conn() as conn:
        conn.execute(
            """
            UPDATE records
            SET market_low = ?, market_for_sale = ?, discogs_release_id = ?, market_updated_at = ?,
                market_orig_value = ?, market_orig_currency = ?, market_fx = ?
            WHERE id = ?
            """,
            (
                market["low"],
                market["for_sale"],
                release_id,
                now_br(),
                market["orig_value"],
                market["orig_currency"],
                market["fx"],
                record_id,
            ),
        )
    return ""


def get_market_totals() -> dict[str, float]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n,
                   COALESCE(SUM(market_low), 0.0) AS market_total,
                   COALESCE(SUM(price_paid), 0.0) AS paid_with_market
            FROM records
            WHERE status = 'confirmed' AND market_low IS NOT NULL AND market_low > 0
            """
        ).fetchone()
    return {
        "n": int(row["n"]),
        "market_total": float(row["market_total"]),
        "paid_with_market": float(row["paid_with_market"]),
    }


def stale_market_records() -> list[dict[str, Any]]:
    threshold = (datetime.now(BR_TZ) - timedelta(days=MARKET_STALE_DAYS)).strftime("%Y-%m-%d %H:%M")
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, artist, title, discogs_release_id FROM records
            WHERE status = 'confirmed'
              AND (market_updated_at IS NULL OR market_updated_at < ?)
            ORDER BY artist ASC, title ASC
            """,
            (threshold,),
        ).fetchall()
    return [dict(r) for r in rows]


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


THEME_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=Playfair+Display:wght@600;700&display=swap');
.stApp, .stApp p, .stApp label, .stApp input, .stApp textarea, .stApp button, .stApp li {
    font-family: 'Inter', sans-serif;
}
h1, h2, h3 { font-family: 'Playfair Display', serif !important; }
[data-testid="stIconMaterial"] { font-family: 'Material Symbols Rounded' !important; }
.stApp { background: #FAF8F4; color: #14110F; }
.block-container { padding-top: 2rem; max-width: 1360px; }
[data-testid="stBaseButton-primary"] p { color: #14110F; font-weight: 600; }
.st-key-btn_cadastro button, .st-key-btn_consulta button {
    min-height: 78px; border-radius: 18px; font-size: 1.1rem;
    transition: transform .2s;
}
.st-key-btn_cadastro button:hover, .st-key-btn_consulta button:hover { transform: translateY(-3px); }
.hero-eyebrow { font-size: .8rem; letter-spacing: 3px; text-transform: uppercase; color: #14110F !important; font-weight: 600; }
.hero-title { font-family: 'Playfair Display', serif; font-weight: 700; font-size: clamp(2.4rem, 4.6vw, 4.2rem);
              line-height: 1.05; margin: .6rem 0 0; color: #14110F !important; }
.hero-text { font-size: 1.12rem; line-height: 1.6; color: #14110F !important; max-width: 33rem; margin: 1.2rem 0 2rem; }
.brand { display: flex; align-items: center; gap: 12px; margin-bottom: 1.5rem; }
.brand span { font-family: 'Playfair Display', serif; font-size: 1.4rem; font-weight: 700; color: #14110F !important; }
.features { display: flex; flex-wrap: wrap; gap: 14px 44px; margin-top: 1.5rem; padding-top: 1.4rem;
            border-top: 1px solid #D9CFC0; color: #14110F !important; font-size: .95rem; }
.features i { display: inline-block; width: 8px; height: 8px; border-radius: 50%; background: #E8A33D; margin-right: 10px; }
.streaming-logo { display: flex; justify-content: center; align-items: center; height: 76px;
                  background: #FFFFFF; border: 1px solid #E4DBCD; border-radius: 16px; margin-bottom: 8px; }
.streaming-logo img { width: 40px; height: 40px; }
@media (prefers-reduced-motion: reduce) {
    .st-key-btn_cadastro button, .st-key-btn_consulta button { transition: none; }
}
</style>
"""

HERO_TEXT = """
<div class="brand">
<svg width="34" height="34" viewBox="0 0 34 34" aria-hidden="true"><circle cx="17" cy="17" r="16" fill="#14110F" stroke="#E8A33D" stroke-width="1.5"/><circle cx="17" cy="17" r="10" fill="none" stroke="#3A322C"/><circle cx="17" cy="17" r="5.5" fill="#E8A33D"/><circle cx="17" cy="17" r="1.6" fill="#0B0908"/></svg>
<span>Minha Coleção</span></div>
<div class="hero-eyebrow">Acervo de vinil</div>
<h1 class="hero-title">Cada disco da sua coleção, no lugar certo.</h1>
<p class="hero-text">Fotografe suas prateleiras, confirme os dados e acompanhe quanto você investiu. Depois, é só escolher um disco e ouvir.</p>
"""

FEATURES = """
<div class="features">
<div><i></i>Reconhecimento por foto</div>
<div><i></i>Aviso de discos repetidos</div>
<div><i></i>Valor investido sempre à vista</div>
<div><i></i>Ouça direto do disco escolhido</div>
</div>
"""

# Vitrine: vinil girando e quatro capas. Com mais de quatro capas, elas se revezam.
HERO_VISUAL = """
<!doctype html><html><head><meta charset="utf-8">
<link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@600&family=Inter:wght@400&display=swap" rel="stylesheet">
<style>
html,body{margin:0;background:transparent;font-family:Inter,sans-serif;color:#14110F}
.stage{position:relative;width:100%;max-width:560px;aspect-ratio:1/1;margin:0 auto;overflow:hidden}
.disc{position:absolute;right:0;top:12.5%;width:78.5%;aspect-ratio:1/1;border-radius:50%;
 background:radial-gradient(circle,#E8A33D 0 13%,#0B0908 13.5% 15%,#17120F 15.5% 100%);
 box-shadow:0 24px 50px rgba(0,0,0,.35);animation:spin 14s linear infinite}
.disc::after{content:"";position:absolute;inset:0;border-radius:50%;
 background:repeating-radial-gradient(circle,transparent 0 6px,rgba(255,255,255,.045) 7px 8px),
 conic-gradient(transparent 0 20%,rgba(255,255,255,.08) 25%,transparent 30% 70%,rgba(255,255,255,.08) 75%,transparent 80%)}
.sleeve{position:absolute;aspect-ratio:1/1;border-radius:6px;overflow:hidden;box-shadow:0 18px 40px rgba(0,0,0,.55)}
.sleeve img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;opacity:0;transition:opacity .6s}
.lab{position:absolute;left:0;right:0;bottom:0;padding:22px 10px 8px;opacity:0;transition:opacity .6s;
 background:linear-gradient(transparent,rgba(10,8,7,.85));font-family:'Playfair Display',serif;font-size:clamp(11px,2.6vw,16px);color:#F3ECE0}
.s1{left:0;top:3.6%;width:41%;transform:rotate(-7deg);background:radial-gradient(circle at 50% 46%,#2D6CDF 0 18%,#0E1116 19% 28%,#C0392B 29% 36%,#0E1116 37%)}
.s2{left:26.8%;top:44.6%;width:41%;transform:rotate(4deg);background:repeating-linear-gradient(135deg,#1A1410 0 22px,#E8A33D 22px 44px)}
.s3{left:60.7%;top:0;width:35.7%;transform:rotate(9deg);background:radial-gradient(ellipse at 50% 100%,#E8A33D 0 38%,#7A1F2B 39% 52%,#B23A48 53%)}
.s4{left:53.6%;top:67.9%;width:32.1%;transform:rotate(-5deg);background:conic-gradient(#14110F 0 25%,#8A7F70 0 50%,#14110F 0 75%,#8A7F70 0)}
.note{text-align:center;font-size:14px;margin-top:6px;color:#14110F}
@keyframes spin{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion: reduce){.disc{animation:none}}
</style></head><body>
<div class="stage" aria-hidden="true">
<div class="disc"></div>
<div class="sleeve s1"><img referrerpolicy="no-referrer" alt=""><div class="lab"></div></div>
<div class="sleeve s2"><img referrerpolicy="no-referrer" alt=""><div class="lab"></div></div>
<div class="sleeve s3"><img referrerpolicy="no-referrer" alt=""><div class="lab"></div></div>
<div class="sleeve s4"><img referrerpolicy="no-referrer" alt=""><div class="lab"></div></div>
</div>
<div class="note" id="note"></div>
<script>
const covers = __DATA__;
const slots = Array.from(document.querySelectorAll('.sleeve'));
const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
document.getElementById('note').textContent = covers.length
  ? 'Últimas adições à sua coleção'
  : 'As capas dos discos cadastrados aparecerão aqui.';

function show(slot, c) {
  const img = slot.querySelector('img'), lab = slot.querySelector('.lab');
  if (!c) { img.style.opacity = 0; lab.style.opacity = 0; return; }
  img.onload = () => { img.style.opacity = 1; lab.textContent = c.a; lab.style.opacity = 1; };
  img.onerror = () => { img.style.opacity = 0; lab.style.opacity = 0; };
  img.src = c.u;
}
function hide(slot) {
  slot.querySelector('img').style.opacity = 0;
  slot.querySelector('.lab').style.opacity = 0;
}
slots.forEach((slot, i) => show(slot, covers[i]));

if (covers.length > slots.length && !reduced) {
  let next = slots.length, turn = 0;
  setInterval(() => {
    const slot = slots[turn % slots.length];
    const c = covers[next % covers.length];
    hide(slot);
    setTimeout(() => show(slot, c), 650);
    next++; turn++;
  }, 3500);
}
</script></body></html>
"""


STREAMING_SERVICES = [
    ("Spotify", "spotify", "1DB954", "https://open.spotify.com/search/{q}"),
    ("YouTube Music", "youtubemusic", "FF0000", "https://music.youtube.com/search?q={q}"),
    ("Deezer", "deezer", "A238FF", "https://www.deezer.com/search/{q}"),
    ("Apple Music", "applemusic", "FA243C", "https://music.apple.com/br/search?term={q}"),
]


def render_streaming_links(artist: str, title: str) -> None:
    """Logos dos aplicativos com botões que abrem a busca do disco em nova aba."""
    query = urllib.parse.quote(f"{artist} {title}")
    columns = st.columns(len(STREAMING_SERVICES), gap="small")
    for col, (name, slug, color, url) in zip(columns, STREAMING_SERVICES):
        with col:
            st.markdown(
                f'<div class="streaming-logo"><img src="https://cdn.simpleicons.org/{slug}/{color}" '
                f'alt="Logo do {name}"></div>',
                unsafe_allow_html=True,
            )
            st.link_button(name, url.format(q=query), width="stretch")


def show_html(content: str, height: int) -> None:
    # Usa st.iframe nas versões novas do Streamlit e o método antigo nas anteriores.
    if hasattr(st, "iframe"):
        st.iframe(content, height=height)
    else:
        import streamlit.components.v1 as components

        if content.lstrip().lower().startswith(("http://", "https://")):
            components.iframe(content, height=height)
        else:
            components.html(content, height=height)


def apply_theme() -> None:
    st.markdown(THEME_CSS, unsafe_allow_html=True)


def render_home() -> None:
    covers = latest_covers(12)
    data = json.dumps(covers, ensure_ascii=False).replace("</", "<\\/")

    left, right = st.columns([11, 10], gap="large", vertical_alignment="center")

    with left:
        st.markdown(HERO_TEXT, unsafe_allow_html=True)
        col1, col2 = st.columns(2, gap="medium")
        with col1:
            if st.button(
                ":material/photo_camera:  Cadastrar discos",
                key="btn_cadastro",
                type="primary",
                width="stretch",
            ):
                st.session_state.page = "cadastro"
                st.rerun()
            st.caption("Envie uma foto e o sistema reconhece os álbuns.")
        with col2:
            if st.button(
                ":material/search:  Consultar coleção",
                key="btn_consulta",
                width="stretch",
            ):
                st.session_state.page = "consulta"
                st.rerun()
            st.caption("Painel, capas, faixas e player para ouvir.")

    with right:
        show_html(HERO_VISUAL.replace("__DATA__", data), height=600)

    st.markdown(FEATURES, unsafe_allow_html=True)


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
                f"Disco #{idx + 1}: {draft.get('artist') or 'Sem artista'} — "
                f"{draft.get('title') or 'Sem título'}"
                + (f" ({draft['year']})" if draft.get("year") else "")
                + (" · possível duplicidade" if dups else ""),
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


def mercadolivre_search_url(artist: str, title: str) -> str:
    words = "-".join(fold(f"{artist} {title} vinil").split())
    return f"https://lista.mercadolivre.com.br/{words}"


def get_ml_totals() -> dict[str, float]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n,
                   COALESCE(SUM(ml_price), 0.0) AS total,
                   COALESCE(SUM(price_paid), 0.0) AS paid
            FROM records
            WHERE status = 'confirmed' AND ml_price IS NOT NULL AND ml_price > 0
            """
        ).fetchone()
    return {"n": int(row["n"]), "total": float(row["total"]), "paid": float(row["paid"])}


def sync_market_prices(batch_size: int = 10) -> None:
    """Atualiza automaticamente os preços pendentes, em lotes, sem botões."""
    pending = stale_market_records()
    if not pending:
        return

    batch = pending[:batch_size]
    with st.status(
        f"Atualizando preços de referência ({len(pending)} pendentes)...", expanded=False
    ) as status:
        for item in batch:
            message = refresh_market_price(
                item["id"], item["artist"], item["title"], item["discogs_release_id"]
            )
            if message:
                # Para aqui para não repetir a falha em loop; tenta de novo ao recarregar.
                status.update(label=message, state="error")
                return
            time.sleep(0.5)
        status.update(label="Lote de preços atualizado", state="complete")

    if len(pending) > len(batch):
        st.rerun()


def render_consulta() -> None:
    col_top, _ = st.columns([1, 5])
    with col_top:
        if st.button("← Voltar ao início"):
            st.session_state.page = "home"
            st.rerun()

    st.header("Dashboard da Coleção")

    flash = st.session_state.pop("flash", None)
    if flash:
        kind, text = flash
        (st.warning if kind == "warning" else st.success)(text)

    sync_market_prices()

    total_count, total_spent = get_totals()
    ml = get_ml_totals()
    market = get_market_totals()

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Total de discos", total_count)
    k2.metric("Valor total investido", brl(total_spent))
    if ml["n"]:
        diff = ml["total"] - ml["paid"]
        sign = "+" if diff >= 0 else "-"
        k3.metric(
            "Valor no Mercado Livre",
            brl(ml["total"]),
            delta=f"{sign} {brl(abs(diff))} sobre o valor pago",
            delta_color="normal",
        )
    else:
        k3.metric("Valor no Mercado Livre", "—")
    if market["n"]:
        k4.metric("Referência Discogs (menor preço)", brl(market["market_total"]))
    else:
        k4.metric("Referência Discogs (menor preço)", "—")

    st.caption(
        f"Mercado Livre: {ml['n']} de {total_count} discos com preço informado. "
        f"Valor pago nesses discos: {brl(ml['paid'])}. "
        f"Discogs: {market['n']} de {total_count} discos com referência internacional."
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
            st.image(rec["cover_url"], caption=f"{rec['artist']} - {rec['title']}", width="stretch")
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
        st.markdown(f"**Valor pago:** {brl(rec.get('price_paid'))}")

        st.markdown("**Preço de referência (Discogs)**")
        if rec.get("market_updated_at"):
            if rec.get("discogs_release_id") is None:
                st.caption("Disco não localizado no Discogs na última consulta.")
            elif rec.get("market_low") is None:
                st.caption("Sem cópias à venda no Discogs na última consulta.")
            else:
                st.metric("Menor preço anunciado no Discogs", brl(rec.get("market_low")))
                if rec.get("market_orig_currency") == "USD" and rec.get("market_fx"):
                    st.caption(
                        f"Anúncio original em {usd(rec.get('market_orig_value'))}, convertido "
                        f"pelo câmbio de {brl(rec['market_fx'])} por dólar."
                    )
                st.write(f"Cópias à venda: {rec.get('market_for_sale') or 0}")
            st.caption(f"Consultado em {rec['market_updated_at']}")
            if rec.get("discogs_release_id"):
                st.link_button(
                    "Conferir este disco no Discogs",
                    f"https://www.discogs.com/release/{rec['discogs_release_id']}",
                )
        else:
            st.caption("Preço de referência indisponível no momento. Será tentado ao recarregar a página.")


        st.markdown("**Preço no Mercado Livre**")
        st.link_button("Buscar este disco no Mercado Livre", mercadolivre_search_url(rec["artist"], rec["title"]))
        ml_price = st.number_input(
            "Preço encontrado (R$)",
            min_value=0.0,
            step=1.0,
            format="%.2f",
            value=float(rec.get("ml_price") or 0.0),
            key=f"mlprice_{rec['id']}",
        )
        ml_note = st.text_input(
            "Observação (novo, usado ou reedição)",
            value=rec.get("ml_note") or "",
            key=f"mlnote_{rec['id']}",
        )
        if st.button("Salvar preço do Mercado Livre", key=f"mlsave_{rec['id']}"):
            with get_conn() as conn:
                conn.execute(
                    "UPDATE records SET ml_price = ?, ml_note = ?, ml_updated_at = ? WHERE id = ?",
                    (ml_price if ml_price > 0 else None, ml_note.strip(), now_br(), rec["id"]),
                )
            st.session_state.flash = ("success", "Preço do Mercado Livre salvo.")
            st.rerun()
        if rec.get("ml_updated_at"):
            st.caption(f"Último preço informado em {rec['ml_updated_at']}")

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
            show_html(embed_url, height=400)
        else:
            st.caption(
                "Álbum não localizado no YouTube. Confira a chave de acesso ou informe o link na edição."
            )

        st.markdown("**Ouvir o disco completo em outros aplicativos**")
        render_streaming_links(rec["artist"], rec["title"])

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


apply_theme()

if st.session_state.page == "home":
    render_home()
elif st.session_state.page == "cadastro":
    render_cadastro()
else:
    render_consulta()


