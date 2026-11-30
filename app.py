import hashlib
import io
import json
import hmac
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import requests
import streamlit as st

CACHE_FILE = "koleksi_jurnal.json"
VERSI = 10  # naik jika format penjelasan berubah


# ---------------------------------------------------------------- koleksi
def muat_koleksi():
    """Muat koleksi jurnal. Entri lama non-jurnal tetap ada di file, tetapi tidak ditampilkan."""
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def simpan_koleksi(data):
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def ringkas_error(e):
    """Ringkas pesan error dan buang URL (bisa memuat API key)."""
    pesan = re.sub(r"\s*for url:.*", "", str(e))
    return re.sub(r"https?://\S+", "[url]", pesan)


st.set_page_config(page_title="Jurnal Jadi Mudah", layout="centered")

TOPIK = {
    "Manajemen Umum": "management",
    "Manajemen SDM": "human resource management",
    "Manajemen Pemasaran": "marketing management",
    "Manajemen Keuangan": "financial management",
    "Manajemen Operasi": "operations management",
    "Kepemimpinan": "leadership",
    "Kewirausahaan": "entrepreneurship",
    "Manajemen Strategis": "strategic management",
    "Bisnis Digital": "digital business",
}


# ---------------------------------------------------------------- pencarian jurnal
OPENALEX_URL = "https://api.openalex.org/works"

STOP = {
    "dan", "yang", "di", "ke", "dari", "untuk", "dengan", "pada", "dalam", "atau", "serta",
    "the", "of", "and", "in", "on", "for", "to", "a", "an", "by", "with", "at", "as", "or",
}


def rebuild_abstract(inv):
    """OpenAlex menyimpan abstrak sebagai inverted index; susun kembali."""
    if not inv:
        return ""
    pos = {}
    for word, idxs in inv.items():
        for i in idxs:
            pos[i] = word
    return " ".join(pos[i] for i in sorted(pos))


def _tokens(teks):
    return re.findall(r"\w+", (teks or "").lower())


def _kata_inti(teks):
    """Kata penting dari kata kunci (tanpa kata sambung)."""
    return [w for w in _tokens(teks) if w not in STOP and len(w) > 1]


def _stem(w):
    """Potong ringan agar 'manage' cocok dengan 'management', 'managers', dst."""
    return w if len(w) <= 5 else w[:5]


def skor_kecocokan(kata, judul, abstrak):
    """Kembalikan (cakupan, skor): seberapa banyak kata kunci muncul di judul/abstrak."""
    if not kata:
        return 0.0, 0.0
    tj, ta = _tokens(judul), _tokens(abstrak)
    cocok, poin = 0, 0
    for k in kata:
        s = _stem(k)
        di_j = any(t.startswith(s) for t in tj)
        di_a = any(t.startswith(s) for t in ta)
        cocok += di_j or di_a
        poin += (2 if di_j else 0) + (1 if di_a else 0)
    frasa = " ".join(kata)
    bonus = 0.3 if frasa in " ".join(tj) else 0.15 if frasa in " ".join(ta) else 0.0
    return cocok / len(kata), poin / (3 * len(kata)) + bonus


def _panggil(params):
    r = None
    for i in range(3):  # coba lagi bila server sibuk
        r = requests.get(OPENALEX_URL, params=params, timeout=30)
        if r.status_code not in (429, 502, 503, 504):
            break
        time.sleep(1 + i)
    r.raise_for_status()
    return r.json().get("results", [])


def _ubah(w):
    loc = w.get("primary_location") or {}
    penulis = ", ".join(a["author"]["display_name"] for a in (w.get("authorships") or [])[:3])
    return {
        "id": w.get("doi") or w.get("id") or w.get("title"),
        "judul": w.get("title") or "(tanpa judul)",
        "tahun": w.get("publication_year"),
        "tanggal": w.get("publication_date") or "",
        "link": w.get("doi"),
        "sitasi": w.get("cited_by_count", 0),
        "teks": rebuild_abstract(w.get("abstract_inverted_index")),
        "penulis": penulis,
        "sumber": (loc.get("source") or {}).get("display_name", "-"),
    }


@st.cache_data(ttl=3600, show_spinner=False)
def cari_jurnal(varian, urut, bahasa, jumlah, oa_key, bidang="", dari_tahun=None):
    """
    Cari jurnal yang benar-benar memuat kata kunci di judul/abstrak.
    Tahap 1: frasa persis. Tahap 2 (jika hasil kurang): semua kata harus muncul.
    Setiap hasil lalu diperiksa ulang dan diurutkan sesuai pilihan pengguna.
    """
    dasar = ["has_abstract:true", "type:article"]
    if dari_tahun:
        dasar.append(f"from_publication_date:{dari_tahun}-01-01")
    if bahasa != "Semua":
        dasar.append("language:" + {"Indonesia": "id", "Inggris": "en"}[bahasa])
    urut_api = {
        "Paling relevan": "relevance_score:desc",
        "Paling banyak dikutip": "cited_by_count:desc",
        "Terbaru": "publication_date:desc",
    }[urut]
    per_page = min(100, max(25, jumlah * 4))

    daftar = []
    for v in varian:
        kata = _kata_inti(v)
        if kata:
            daftar.append((kata, " ".join(kata)))

    tahap = [
        lambda kata, frasa: f'"{frasa}"',
        lambda kata, frasa: "(" + " AND ".join(kata) + ")" if len(kata) > 1 else None,
    ]
    pool, galat = {}, None
    for buat_q in tahap:
        for kata, frasa in daftar:
            q = buat_q(kata, frasa)
            if not q:
                continue
            if bidang:
                q = f'({q}) AND ("{bidang}")'
            params = {
                "search": frasa,
                "filter": ",".join(dasar + [f"title_and_abstract.search:{q}"]),
                "sort": urut_api,
                "per-page": per_page,
                "select": "id,title,publication_year,publication_date,doi,cited_by_count,"
                "abstract_inverted_index,authorships,primary_location",
            }
            if oa_key:
                params["api_key"] = oa_key
            try:
                hasil_api = _panggil(params)
            except Exception as e:
                galat = e
                continue
            for w in hasil_api:
                item = _ubah(w)
                cakupan, skor = skor_kecocokan(kata, item["judul"], item["teks"])
                if cakupan < 0.6:  # buang yang tidak sungguh memuat kata kunci
                    continue
                item["skor"] = skor
                lama = pool.get(item["id"])
                if not lama or skor > lama["skor"]:
                    pool[item["id"]] = item
        if len(pool) >= jumlah:
            break

    if not pool and galat:
        raise galat
    hasil = list(pool.values())
    if urut == "Paling relevan":
        hasil.sort(key=lambda x: (x["skor"], x["sitasi"]), reverse=True)
    elif urut == "Paling banyak dikutip":
        hasil.sort(key=lambda x: x["sitasi"], reverse=True)
    else:
        hasil.sort(key=lambda x: x["tanggal"], reverse=True)
    return hasil[:jumlah]


# ---------------------------------------------------------------- Groq
@st.cache_data(ttl=1800, show_spinner=False)
def daftar_model_groq(api_key):
    from groq import Groq

    ids = [m.id for m in Groq(api_key=api_key).models.list().data]
    skip = ("whisper", "tts", "guard", "embed", "orpheus", "playai", "safeguard", "compound")
    return sorted(i for i in ids if not any(k in i.lower() for k in skip))


@st.cache_data(ttl=86400, show_spinner=False)
def terjemah_kata_kunci(api_key, model, teks):
    """Ubah kata kunci (mis. bahasa Indonesia) jadi kata kunci Inggris untuk pencarian jurnal."""
    from groq import Groq

    try:
        r = Groq(api_key=api_key).chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": (
                "Terjemahkan kata kunci pencarian berikut ke bahasa Inggris akademik secara setia. "
                "Jangan menambah kata atau konsep baru, jangan diganti dengan istilah yang lebih umum, "
                "maksimal 5 kata. Jika sudah bahasa Inggris, kembalikan apa adanya. "
                "Jawab hanya kata kuncinya, tanpa tanda kutip atau penjelasan.\n\nKata kunci: " + teks)}],
            max_tokens=40,
            temperature=0,
        )
        out = r.choices[0].message.content.strip().splitlines()[0].strip(" \"'")
        return out if 2 <= len(out) <= 120 else teks
    except Exception:
        return teks


# (kunci JSON, judul tampilan, pertanyaan yang harus dijawab bagian itu)
BAGIAN = [
    ("inti", "Inti jurnal",
     "Jelaskan langsung apa yang diteliti dan temuan pokoknya, siapa atau apa objeknya, "
     "di mana dan kapan (jika ada di abstrak), mengapa topik ini penting, dan bagaimana gambaran hasilnya."),
    ("tujuan", "Tujuan jurnal",
     "Jelaskan langsung apa yang ingin dicapai peneliti, untuk siapa atau objek apa, "
     "di mana dan kapan berlaku (jika ada), mengapa tujuan itu dipilih, dan bagaimana mencapainya. "
     "Awali dengan 'Tampaknya' bila hanya bisa disimpulkan."),
    ("gap", "Permasalahan / gap jurnal",
     "Jelaskan langsung masalah atau hal yang belum diketahui, siapa yang terdampak, "
     "di mana dan kapan masalah terjadi (jika ada), mengapa itu jadi masalah sehingga penelitian perlu dibuat, "
     "dan bagaimana masalah itu selama ini ditangani atau terabaikan."),
    ("metode", "Metode yang digunakan",
     "Jelaskan langsung metode yang dipakai, siapa atau apa yang diteliti dan berapa banyak, "
     "di mana dan kapan data diambil (jika ada), mengapa metode itu cocok, dan bagaimana data dikumpulkan serta dianalisis. "
     "Awali dengan 'Tampaknya' bila hanya bisa disimpulkan."),
    ("kesimpulan", "Kesimpulan",
     "Jelaskan langsung hasil akhirnya, siapa yang terkait atau diuntungkan, "
     "di mana dan kapan hasil itu berlaku (jika ada), mengapa hasil itu penting, dan bagaimana bisa dimanfaatkan."),
]

JUDUL_BAGIAN = [j for _, j, _ in BAGIAN]


def _lama_tunggu(pesan):
    """Baca 'Please try again in 33.01s' dari pesan 429; kembalikan detik (atau None)."""
    m = re.search(r"try again in\s+(?:(\d+)m)?\s*([\d.]+)(ms|s)", pesan)
    if not m:
        return 8
    detik = float(m.group(2)) / (1000 if m.group(3) == "ms" else 1) + 60 * int(m.group(1) or 0)
    return detik + 1


def _minta_json(client, model, prompt, pakai_json, ekstra):
    kw = {}
    if pakai_json:
        kw["response_format"] = {"type": "json_object"}
    if ekstra:  # model "reasoning" jangan menghabiskan token untuk berpikir
        nm = model.lower()
        if "gpt-oss" in nm:
            kw["reasoning_effort"] = "low"
        elif "qwen3" in nm:
            kw["reasoning_effort"] = "none"
    r = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=3500 if any(k in model.lower() for k in ("gpt-oss", "qwen3", "r1", "deepseek")) else 1500,
        temperature=0.2,
        **kw,
    )
    return r.choices[0].message.content or ""


ALIAS = {
    "inti": ["inti"],
    "tujuan": ["tujuan"],
    "gap": ["gap", "permasalahan", "masalah"],
    "metode": ["metode"],
    "kesimpulan": ["kesimpulan"],
}
KOSONG = "Tidak dijelaskan secara rinci dalam abstrak."


def _datar(nilai):
    if isinstance(nilai, dict):
        return " ".join(_datar(v) for v in nilai.values()).strip()
    if isinstance(nilai, list):
        return " ".join(_datar(v) for v in nilai).strip()
    return str(nilai or "").strip()


def _kumpul(obj, hasil):
    """Cari isi tiap bagian di mana pun dalam JSON; nama kunci tidak harus persis."""
    if isinstance(obj, list):
        for x in obj:
            _kumpul(x, hasil)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            nk = re.sub(r"[^a-z]", "", str(k).lower())
            cocok = next((kk for kk, al in ALIAS.items() if any(a in nk for a in al)), None)
            if cocok:
                teks = _datar(v)
                if cocok not in hasil and len(teks) >= 8:
                    hasil[cocok] = teks
            elif isinstance(v, (dict, list)):
                _kumpul(v, hasil)


_LABEL_5W = re.compile(
    r"\s*\(\s*(?:what|who|when|where|why|how)(?:\s*[,/&]\s*(?:what|who|when|where|why|how))*\s*\)",
    re.I,
)


def _bersihkan_isi(teks):
    """Buang label (What)/(Who)/... dan kalimat tanya; sisakan kalimat jawaban saja."""
    teks = _LABEL_5W.sub("", teks).strip()
    kalimat = re.split(r"(?<=[.!?])\s+", teks)
    jawaban = [k for k in kalimat if k.strip() and not k.rstrip().endswith("?")]
    return " ".join(jawaban).strip() if jawaban else teks.replace("?", ".")


def _ambil_bagian(teks):
    """
    Susun jawaban model jadi teks **Judul** + isi. Toleran terhadap blok <think>, pembungkus ```json,
    nama kunci berbeda, JSON bersarang, dan JSON rusak.
    Mengembalikan (teks, jumlah_bagian_terisi); bagian yang kosong diisi kalimat pengganti.
    """
    teks = re.sub(r"<think>.*?</think>", "", teks or "", flags=re.S).strip()
    hasil = {}
    mulai, akhir = teks.find("{"), teks.rfind("}")
    if mulai != -1 and akhir > mulai:
        try:
            _kumpul(json.loads(teks[mulai : akhir + 1], strict=False), hasil)
        except Exception:
            pass
    semua = "|".join(k for k, _, _ in BAGIAN)
    for kunci, _, _ in BAGIAN:
        if kunci in hasil:
            continue
        m = re.search(
            r'"%s"\s*:\s*"(.*?)"\s*(?:,\s*"(?:%s)"\s*:|\}|$)' % (kunci, semua), teks, re.S
        )
        if m and len(m.group(1).strip()) >= 8:
            hasil[kunci] = m.group(1).replace('\\"', '"').replace("\\n", " ").strip()
    for kunci in list(hasil):
        hasil[kunci] = _bersihkan_isi(hasil[kunci])
        if len(hasil[kunci]) < 8:
            del hasil[kunci]
    potongan = [f"**{judul}**\n{hasil.get(kunci, KOSONG)}" for kunci, judul, _ in BAGIAN]
    return "\n\n".join(potongan), len(hasil)


def jelaskan(api_key, judul, teks, profesi, model, cadangan=""):
    """Buat penjelasan 5 bagian. Memakai format JSON agar semua bagian pasti terisi."""
    from groq import Groq

    client = Groq(api_key=api_key, timeout=45, max_retries=0)
    kunci_contoh = ", ".join(f'"{k}"' for k, _, _ in BAGIAN)
    pertanyaan = "\n".join(f'- "{k}": {p}' for k, _, p in BAGIAN)
    prompt = f"""Kamu menjelaskan jurnal ilmiah kepada {profesi} yang belum pernah membacanya, dalam Bahasa Indonesia sehari-hari.

Judul: {judul}
Abstrak: {teks[:7000]}

Cara menulis:
- Bayangkan kamu bercerita kepada teman. Kalimat PENDEK (maksimal 20 kata), satu ide per kalimat.
- Pakai kata sehari-hari. Istilah teknis harus diganti atau diterangkan singkat, misalnya "regresi (alat hitung untuk melihat hubungan antar hal)".
- Jangan menyalin kalimat abstrak. Tulis ulang dengan kata-katamu sendiri.
- Setiap bagian adalah satu paragraf 3-5 kalimat utuh (sekitar 50-90 kata), bukan potongan frasa, bukan poin-poin.
- Setiap bagian langsung MENJAWAB 5W+1H (apa, siapa, kapan, di mana, mengapa, bagaimana) dalam satu paragraf yang mengalir.
- Tulis JAWABANNYA, bukan pertanyaannya. DILARANG memakai tanda tanya, label seperti (What), (Who), (Where), atau mengulang kalimat petunjuk.
- Bila salah satu unsur memang tidak ada di abstrak, lewati saja. Jangan mengarang.
- Contoh gaya yang benar (topik fiktif): "Penelitian ini menguji apakah belajar dengan aplikasi kartu hafalan membuat siswa SMA lebih cepat hafal kosakata. Respondennya 120 siswa di dua sekolah di Bandung selama satu semester. Topik ini penting karena banyak siswa kesulitan menghafal. Hasilnya, siswa yang memakai aplikasi mendapat nilai kosakata lebih tinggi."
- Jangan mengarang angka atau temuan yang tidak ada di abstrak.
- Semua bagian WAJIB terisi. Jangan menulis 'tidak dijelaskan'; bila tidak tertulis jelas, simpulkan dari abstrak dan awali dengan 'Tampaknya'.

Jawab HANYA dengan satu objek JSON berisi kunci: {kunci_contoh}.
Isi tiap kunci adalah satu paragraf jawaban (bukan pertanyaan) dengan panduan isi berikut:
{pertanyaan}"""

    daftar_model = [model] + ([cadangan] if cadangan and cadangan != model else [])
    error_terakhir, terbaik, skor_terbaik, mentah = None, None, 0, ""
    for m in daftar_model:
        pakai_json, ekstra, gagal = True, True, 0
        for percobaan in range(1, 4):
            try:
                mentah = _minta_json(client, m, prompt, pakai_json, ekstra)
                teks_h, terisi = _ambil_bagian(mentah)
                if terisi > skor_terbaik:
                    terbaik, skor_terbaik = teks_h, terisi
                if terisi >= len(BAGIAN) - 1:  # lengkap (paling banyak 1 bagian kosong)
                    return teks_h
                gagal += 1
                if gagal >= 2:
                    break
                pakai_json = not pakai_json  # coba sekali lagi dengan mode berbeda
            except Exception as e:
                error_terakhir = e
                pesan = str(e)
                if "429" in pesan:
                    tunggu = _lama_tunggu(pesan)
                    if tunggu is None or tunggu > 45:
                        break  # kuota habis lama -> pindah ke model cadangan
                    time.sleep(tunggu)
                elif any(k in pesan for k in ("503", "502", "overloaded", "timed out", "timeout")):
                    time.sleep(3 * percobaan)  # server sibuk
                elif ekstra and "reasoning" in pesan.lower():
                    ekstra = False
                elif pakai_json and ("response_format" in pesan or "json" in pesan.lower()):
                    pakai_json = False  # model ini tidak mendukung mode JSON
                else:
                    break  # error lain (mis. nama model salah) -> model cadangan
        if skor_terbaik >= 4:
            break  # sudah cukup baik, tidak perlu model cadangan
    if terbaik and skor_terbaik >= 4:
        return terbaik
    if error_terakhir:
        raise error_terakhir
    cuplikan = re.sub(r"\s+", " ", mentah)[:160]
    raise RuntimeError(
        "Model belum mengembalikan penjelasan yang lengkap. Coba lagi beberapa saat lagi "
        f"(disarankan llama-3.3-70b-versatile). Jawaban model: “{cuplikan}”"
    )


@st.cache_data(ttl=86400, show_spinner=False)
def buat_penjelasan(api_key, judul, teks, profesi, model, cadangan, versi=VERSI):
    """Versi ber-cache: jurnal yang sama tidak memakai kuota lagi."""
    return jelaskan(api_key, judul, teks, profesi, model, cadangan)


def pecah_penjelasan(teks):
    """Pisahkan teks menjadi {judul_bagian: isi} berdasarkan baris **Judul**."""
    bagian, kunci = {}, "Ringkasan"
    for baris in teks.splitlines():
        m = re.fullmatch(r"\s*\*\*(.+?)\*\*\s*:?\s*", baris)
        if m:
            kunci = m.group(1).strip()
            bagian[kunci] = []
        else:
            bagian.setdefault(kunci, []).append(baris)
    return {k: "\n".join(v).strip() for k, v in bagian.items() if "\n".join(v).strip()}


def tampilkan_penjelasan(teks):
    bagian = pecah_penjelasan(teks)
    norm = {re.sub(r"[^a-z]", "", k.lower()): v for k, v in bagian.items()}
    if any(re.sub(r"[^a-z]", "", j.lower()) in norm for j in JUDUL_BAGIAN):
        # format baru: semua bagian selalu ditampilkan, urutannya tetap
        for j in JUDUL_BAGIAN:
            isi = norm.get(re.sub(r"[^a-z]", "", j.lower()), "Belum tersedia. Klik tombol perbarui untuk membuatnya ulang.")
            with st.container(border=True):
                st.markdown(f"**{j}**")
                st.write(isi)
        return
    for judul_b, isi in bagian.items():  # format lama
        if judul_b.lower().startswith("penerapan"):
            continue
        with st.container(border=True):
            st.markdown(f"**{judul_b}**")
            st.write(isi)


# ---------------------------------------------------------------- dokumen unggahan
@st.cache_data(show_spinner=False)
def baca_dokumen(nama, data):
    """Baca teks dari PDF / Word. Mengembalikan (judul_tebakan, teks_lengkap)."""
    n = nama.lower()
    if n.endswith(".pdf"):
        from pypdf import PdfReader

        r = PdfReader(io.BytesIO(data))
        if r.is_encrypted:
            r.decrypt("")
        teks = "\n".join((p.extract_text() or "") for p in r.pages[:60])
        judul = (r.metadata.title if r.metadata and r.metadata.title else "") or ""
    elif n.endswith(".docx"):
        from docx import Document

        d = Document(io.BytesIO(data))
        teks = "\n".join(p.text for p in d.paragraphs)
        judul = d.core_properties.title or ""
    else:
        raise ValueError("Format belum didukung. Gunakan PDF atau Word (.docx). Untuk .doc, simpan ulang sebagai .docx.")
    teks = re.sub(r"[ \t]+", " ", teks)
    teks = re.sub(r"\n{3,}", "\n\n", teks).strip()
    if len(teks) < 200:
        raise ValueError(
            "Teks tidak terbaca. PDF ini kemungkinan hasil scan (berupa gambar). "
            "Coba PDF yang teksnya bisa diblok/disalin."
        )
    judul = judul.strip()
    if len(judul) < 8:  # tebak dari baris pertama dokumen
        baris = [b.strip() for b in teks.splitlines() if len(b.strip()) >= 10]
        judul = baris[0][:150] if baris else nama
    return judul, teks


def siapkan_teks_dokumen(teks, batas=6000):
    """Padatkan dokumen panjang: abstrak + metode + hasil + kesimpulan, agar muat di kuota Groq."""
    if len(teks) <= batas:
        return teks

    def cari(pola, panjang, terakhir=False):
        ada = list(re.finditer(pola, teks, re.I | re.M))
        if not ada:
            return ""
        m = ada[-1] if terakhir else ada[0]
        return teks[m.start() : m.start() + panjang].strip()

    awalan = r"^[ \t]*(?:\d+[\.\)]?[ \t]*|[IVX]+[\.\)][ \t]*)?"
    potongan = [
        ("ABSTRAK", cari(awalan + r"(?:abstract|abstrak)\b", 1800) or teks[:1800]),
        ("METODE", cari(awalan + r"(?:metode(?: penelitian)?|metodologi|methods?|methodology)\b", 1500)),
        ("HASIL", cari(awalan + r"(?:hasil(?: dan pembahasan)?|results?|findings)\b", 1200)),
        ("KESIMPULAN", cari(awalan + r"(?:kesimpulan|simpulan|conclusions?)\b", 1500, terakhir=True)),
    ]
    gabung = "\n\n".join(f"[{k}]\n{v}" for k, v in potongan if v)
    return gabung[:batas]


# ---------------------------------------------------------------- tampilan
st.markdown(
    """
    <style>
    h1 { font-weight: 600; letter-spacing: -0.5px; }
    .tagline { color: #6b7280; font-size: 1.05rem; margin-top: -0.6rem; margin-bottom: 1.2rem; }
    </style>
    """,
    unsafe_allow_html=True,
)
st.title("Jurnal Jadi Mudah")
st.markdown(
    '<p class="tagline">Setiap jurnal punya cerita yang dekat dengan keseharianmu.</p>',
    unsafe_allow_html=True,
)


def secret(nama):
    """Ambil kunci dari .streamlit/secrets.toml (atau Secrets di Streamlit Cloud), lalu variabel lingkungan."""
    try:
        return st.secrets[nama]
    except Exception:
        return os.environ.get(nama, "")


# ---------------------------------------------------------------- kata sandi
def gerbang_sandi():
    """Tahan seluruh aplikasi sampai kata sandi (APP_PASSWORD di Secrets) benar."""
    sandi = secret("APP_PASSWORD")
    if not sandi:
        st.error("APP_PASSWORD belum diatur di Secrets, jadi aplikasi dikunci.")
        st.stop()
    if st.session_state.get("masuk"):
        return
    with st.form("form_masuk"):
        isi = st.text_input("Kata sandi", type="password")
        kirim = st.form_submit_button("Masuk")
    if kirim:
        if hmac.compare_digest(isi.encode(), str(sandi).encode()):
            st.session_state["masuk"] = True
            st.rerun()
        else:
            time.sleep(1)  # perlambat tebak-tebakan
            st.error("Kata sandi salah.")
    st.stop()


gerbang_sandi()

# Pengaturan tidak lagi ditampilkan di UI; semua diambil otomatis dari secrets / variabel lingkungan.
api_key = secret("GROQ_API_KEY")
oa_key = secret("OPENALEX_API_KEY")
profesi = secret("PROFESI") or "mahasiswa manajemen"

pilihan = []
if api_key:
    try:
        pilihan = daftar_model_groq(api_key)
    except Exception as e:
        st.error(f"Key Groq tidak valid / gagal ambil model: {ringkas_error(e)}")
if pilihan:
    nalar = ("r1", "gpt-oss", "qwen3", "deepseek", "reason", "kimi", "allam")
    biasa = [p for p in pilihan if not any(k in p.lower() for k in nalar)] or pilihan
    urutan = (
        [p for p in biasa if "llama-3.3-70b" in p]
        + [p for p in biasa if "llama-3.1-8b-instant" in p]
        + [p for p in biasa if "llama-4" in p]
        + biasa
    )
    model = urutan[0]
    lain = [p for p in urutan if p != model]
    cadangan = lain[0] if lain else model
else:
    model = ""
    cadangan = ""


def simpan_item(item, teks):
    koleksi = muat_koleksi()
    koleksi[item["id"]] = {
        "jenis": "Jurnal",
        "judul": item["judul"],
        "tahun": item.get("tahun"),
        "link": item.get("link"),
        "penulis": item.get("penulis"),
        "sumber": item.get("sumber"),
        "sitasi": item.get("sitasi", 0),
        "teks": item["teks"],
        "penjelasan": teks,
        "versi": VERSI,
    }
    simpan_koleksi(koleksi)


def proses_penjelasan(item, ke_koleksi=False):
    """Buat penjelasan satu jurnal lewat Groq. Bila ke_koleksi, simpan juga ke koleksi."""
    if not api_key or not model:
        st.warning("GROQ_API_KEY belum diatur di secrets.")
        return
    try:
        with st.spinner("Menyusun penjelasan..."):
            teks = buat_penjelasan(api_key, item["judul"], item["teks"], profesi, model, cadangan)
    except Exception as e:
        st.error(f"Gagal: {ringkas_error(e)}")
        return
    st.session_state.setdefault("penjelasan", {})[item["id"]] = teks
    st.session_state.setdefault("galat", {}).pop(item["id"], None)
    if ke_koleksi:
        simpan_item(item, teks)
    st.rerun()


def kartu_hasil(item, i, awalan=""):
    """Satu kartu hasil: info jurnal + daftar penjelasan singkat."""
    tersimpan = muat_koleksi().get(item["id"])
    versi_baru = bool(tersimpan) and tersimpan.get("versi", 1) >= VERSI
    teks_p = st.session_state.get("penjelasan", {}).get(item["id"])
    if not teks_p and versi_baru:
        teks_p = tersimpan["penjelasan"]

    with st.container(border=True):
        st.subheader(item["judul"])
        info = [
            item["penulis"], item["tahun"], item["sumber"],
            None if item.get("upload") else f'{item["sitasi"]} sitasi',
        ]
        st.caption(" · ".join(str(x) for x in info if x))

        if teks_p:
            tampilkan_penjelasan(teks_p)
        else:
            galat = st.session_state.get("galat", {}).get(item["id"])
            if galat:
                st.error(f"Penjelasan gagal dibuat: {galat}")
            elif not api_key:
                st.info("GROQ_API_KEY belum diatur, penjelasan tidak tersedia.")
            if tersimpan:  # format lama
                tampilkan_penjelasan(tersimpan["penjelasan"])
                st.caption("Penjelasan ini masih format lama.")
            if api_key and st.button(
                "Perbarui penjelasan" if tersimpan else "Buat penjelasan", key=f"buat_{awalan}{i}"
            ):
                proses_penjelasan(item, ke_koleksi=bool(tersimpan))

        with st.expander("Teks yang dibaca dari dokumen" if item.get("upload") else "Abstrak asli"):
            st.write(item["teks"])

        c1, c2 = st.columns(2)
        if item["link"]:
            c1.link_button("Baca jurnal lengkap", item["link"])
        if versi_baru:
            c2.caption("Tersimpan di koleksimu.")
        elif teks_p and c2.button("Simpan ke koleksi", key=f"simpan_{awalan}{i}"):
            simpan_item(item, teks_p)
            st.rerun()


def susun_penjelasan_semua(hasil):
    """Buat penjelasan semua hasil sekaligus (3 jurnal diproses bersamaan)."""
    koleksi = muat_koleksi()
    st.session_state["galat"] = {}
    tersedia = st.session_state.setdefault("penjelasan", {})
    kerja = []
    for it in hasil:
        ada = koleksi.get(it["id"])
        if it["id"] in tersedia or (ada and ada.get("versi", 1) >= VERSI):
            continue
        kerja.append(it)
    if not kerja:
        return
    bar = st.progress(0.0, text=f"Menyusun penjelasan 0/{len(kerja)}...")
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = {
            ex.submit(jelaskan, api_key, it["judul"], it["teks"], profesi, model, cadangan): it
            for it in kerja
        }
        for n, f in enumerate(as_completed(futs), 1):
            it = futs[f]
            try:
                tersedia[it["id"]] = f.result()
            except Exception as e:
                st.session_state["galat"][it["id"]] = ringkas_error(e)
            bar.progress(n / len(kerja), text=f"Menyusun penjelasan {n}/{len(kerja)}...")
    bar.empty()


# ---------------------------------------------------------------- rekomendasi harian
RIWAYAT_FILE = "rekomendasi_harian.json"
NAMA_HARI = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
JUMLAH_HARIAN = 3


def tanggal_hari_ini():
    """Tanggal menurut WIB (server cloud biasanya memakai UTC)."""
    return datetime.now(timezone(timedelta(hours=7))).date()


def muat_riwayat():
    if os.path.exists(RIWAYAT_FILE):
        try:
            with open(RIWAYAT_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def simpan_riwayat(data):
    terakhir = sorted(data)[-60:]  # simpan 60 rekomendasi terakhir saja
    with open(RIWAYAT_FILE, "w", encoding="utf-8") as f:
        json.dump({k: data[k] for k in terakhir}, f, ensure_ascii=False, indent=2)


def pilih_harian(tgl, topik):
    """Jurnal dipilih dari yang banyak dikutip dalam 5 tahun terakhir untuk topik pilihan pengguna."""
    pool = cari_jurnal((TOPIK[topik],), "Paling banyak dikutip", "Inggris", 40, oa_key, "", tgl.year - 5)
    pernah = set(muat_koleksi())  # jangan ulang yang sudah dibaca / pernah direkomendasikan
    for rec in muat_riwayat().values():
        pernah.update(j["id"] for j in rec.get("jurnal", []))
    segar = [x for x in pool if x["id"] not in pernah] or pool
    pilihan = random.Random(f"{tgl.isoformat()}|{topik}").sample(segar, min(JUMLAH_HARIAN, len(segar)))
    return pilihan


def ambil_rekomendasi(tgl, topik, paksa=False):
    """Muat rekomendasi hari ini untuk topik pilihan (atau buat bila belum ada), lengkap dengan penjelasannya."""
    kunci = f"{tgl.isoformat()}|{topik}"
    riwayat = muat_riwayat()
    rec = riwayat.get(kunci)
    if paksa or not rec:
        rec = {"topik": topik, "jurnal": pilih_harian(tgl, topik)}
        riwayat[kunci] = rec
        simpan_riwayat(riwayat)

    penjelasan = st.session_state.setdefault("penjelasan", {})
    for it in rec["jurnal"]:
        if it.get("penjelasan"):
            penjelasan.setdefault(it["id"], it["penjelasan"])

    dicoba = st.session_state.setdefault("harian_dicoba", set())
    tanda = (kunci, bool(api_key and model))
    if api_key and model and tanda not in dicoba:  # sekali per sesi agar tidak boros kuota
        dicoba.add(tanda)
        susun_penjelasan_semua(rec["jurnal"])
        for it in rec["jurnal"]:
            if penjelasan.get(it["id"]):
                it["penjelasan"] = penjelasan[it["id"]]
        simpan_riwayat(riwayat)
    return rec, riwayat, kunci


tab_hari, tab_jurnal, tab_unggah, tab_koleksi = st.tabs(["Hari ini", "Jurnal", "Unggah", "Koleksi"])

with tab_hari:
    hari = tanggal_hari_ini()
    st.subheader(f"Bacaan {NAMA_HARI[hari.weekday()]}, {hari.strftime('%d-%m-%Y')}")
    topik_harian = st.selectbox("Pilih topik bacaan hari ini", list(TOPIK), key="h_topik")
    if st.button("Rekomendasi harian", type="primary"):
        st.session_state["harian_tampil"] = True
        st.session_state["harian_paksa"] = False

    if st.session_state.get("harian_tampil"):
        try:
            with st.spinner("Menyiapkan bacaan hari ini..."):
                rec, riwayat, kunci_hari = ambil_rekomendasi(
                    hari, topik_harian, paksa=st.session_state.pop("ganti_harian", False)
                )
        except Exception as e:
            st.error(f"Gagal menyiapkan rekomendasi: {ringkas_error(e)}")
        else:
            st.caption(f"Topik: {rec['topik']}")
            if not (api_key and model):
                st.info("GROQ_API_KEY belum diatur, penjelasan otomatis tidak tersedia.")
            for i, item in enumerate(rec["jurnal"]):
                kartu_hasil(item, i, awalan="h")
            st.button(
                "Ganti bacaan hari ini",
                on_click=lambda: st.session_state.update(ganti_harian=True),
            )

    riwayat_lama = muat_riwayat()
    kunci_sekarang = f"{hari.isoformat()}|{topik_harian}"
    lalu = [k for k in sorted(riwayat_lama, reverse=True) if k != kunci_sekarang][:7]
    if lalu:
        with st.expander("Bacaan sebelumnya"):
            for k in lalu:
                st.markdown(f"**{k.split('|')[0]}** · {riwayat_lama[k]['topik']}")
                for j in riwayat_lama[k]["jurnal"]:
                    st.markdown(f"- [{j['judul']}]({j['link']})" if j.get("link") else f"- {j['judul']}")

with tab_jurnal:
    topik = st.selectbox("Bidang", list(TOPIK), key="j_bidang")
    kata_kunci = st.text_input("Kata kunci (opsional, boleh bahasa Indonesia)", "", key="j_kata")
    batasi = st.checkbox(
        "Batasi hanya pada bidang di atas",
        value=False,
        key="j_batasi",
        help="Bila dicentang, jurnal harus memuat kata kunci DAN nama bidang. "
        "Biarkan kosong agar hasil paling sesuai dengan kata kunci.",
    )
    c1, c2, c3 = st.columns(3)
    urut = c1.selectbox(
        "Urutkan", ["Paling relevan", "Terbaru", "Paling banyak dikutip"], key="j_urut"
    )
    bahasa = c2.selectbox("Bahasa", ["Semua", "Inggris", "Indonesia"], key="j_bhs")
    jumlah = c3.slider("Jumlah", 3, 15, 5, key="j_jml")

    if st.button("Temukan jurnal", type="primary"):
        asli = kata_kunci.strip()
        if asli:
            varian = [asli]
            if api_key and model:
                terjemahan = terjemah_kata_kunci(api_key, model, asli)
                if terjemahan.strip().lower() != asli.lower():
                    varian.insert(0, terjemahan.strip())
            bidang = TOPIK[topik] if batasi else ""
            info_cari = "Dicari sebagai: " + " / ".join(f"“{v}”" for v in varian)
        else:
            varian, bidang = [TOPIK[topik]], ""
            info_cari = f"Dicari sebagai: “{TOPIK[topik]}”"
        try:
            with st.spinner("Mencari jurnal..."):
                hasil = cari_jurnal(tuple(varian), urut, bahasa, jumlah, oa_key, bidang)
            st.session_state["hasil_jurnal"] = hasil
            st.session_state["info_cari"] = info_cari
            if hasil and api_key and model:
                susun_penjelasan_semua(hasil)
        except Exception as e:
            st.session_state["hasil_jurnal"] = []
            st.error(f"Gagal mengambil data: {ringkas_error(e)}")

    if "hasil_jurnal" in st.session_state:
        if st.session_state.get("info_cari"):
            st.caption(st.session_state["info_cari"])
        if not st.session_state["hasil_jurnal"]:
            st.warning(
                "Tidak ada jurnal yang memuat kata kunci tersebut. Coba kata kunci yang lebih singkat, "
                "ganti bahasa ke “Semua”, atau matikan batasan bidang."
            )
        for i, item in enumerate(st.session_state["hasil_jurnal"]):
            kartu_hasil(item, i)

with tab_unggah:
    st.caption(
        "Punya jurnal sendiri? Unggah file PDF atau Word (.docx), lalu dapatkan penjelasan "
        "yang sama seperti di tab Jurnal."
    )
    berkas = st.file_uploader("Pilih berkas jurnal", type=["pdf", "docx"], key="u_berkas")
    if berkas is not None:
        data = berkas.getvalue()
        try:
            with st.spinner("Membaca dokumen..."):
                judul_tebakan, teks_penuh = baca_dokumen(berkas.name, data)
        except ImportError:
            st.error("Pustaka pembaca dokumen belum terpasang. Jalankan: pip install pypdf python-docx")
        except Exception as e:
            st.error(f"Gagal membaca dokumen: {ringkas_error(e)}")
        else:
            id_dok = "upload:" + hashlib.sha1(data).hexdigest()[:16]
            judul_u = st.text_input(
                "Judul jurnal (boleh diperbaiki sebelum dijelaskan)",
                value=judul_tebakan,
                key=f"u_judul_{id_dok}",
            )
            item_u = {
                "id": id_dok,
                "judul": judul_u.strip() or berkas.name,
                "tahun": None,
                "link": None,
                "penulis": "",
                "sumber": f"Dokumen unggahan ({berkas.name})",
                "sitasi": 0,
                "teks": siapkan_teks_dokumen(teks_penuh),
                "upload": True,
            }
            kartu_hasil(item_u, 0, awalan="u")

with tab_koleksi:
    # hanya jurnal; entri lama jenis lain disembunyikan (tidak dihapus dari file)
    koleksi_penuh = muat_koleksi()
    koleksi = {k: v for k, v in koleksi_penuh.items() if v.get("jenis", "Jurnal") == "Jurnal"}
    if not koleksi:
        st.caption(
            "Rak bacaanmu masih kosong. Temukan jurnal pertamamu di tab Jurnal, "
            "lalu simpan penjelasannya di sini."
        )
    else:
        m1, m2, m3 = st.columns(3)
        m1.metric("Jurnal dibaca", len(koleksi))
        tahun_list = [v["tahun"] for v in koleksi.values() if v.get("tahun")]
        m2.metric("Terbitan terbaru", max(tahun_list) if tahun_list else "-")
        m3.metric("Total dikutip", sum(v.get("sitasi", 0) or 0 for v in koleksi.values()))

        cari = st.text_input("Cari di koleksi", placeholder="Cari di antara bacaanmu")
        item = [
            (k, v)
            for k, v in koleksi.items()
            if cari.lower() in (v["judul"] + v["penjelasan"]).lower()
        ]
        kiri, kanan = st.columns([2, 3])
        with kiri:
            if not item:
                st.caption("Belum ada yang cocok. Coba kata kunci lain.")
            else:
                pilih = st.radio(
                    "Pilih jurnal",
                    [k for k, _ in item],
                    format_func=lambda k: f'{koleksi[k]["judul"][:70]} ({koleksi[k].get("tahun") or "-"})',
                    label_visibility="collapsed",
                )
        with kanan:
            if item:
                v = koleksi[pilih]
                with st.container(border=True):
                    st.subheader(v["judul"])
                    info = " · ".join(
                        str(x) for x in [v.get("penulis"), v.get("tahun"), v.get("sumber")] if x
                    )
                    if info:
                        st.caption(info)
                    tampilkan_penjelasan(v["penjelasan"])
                    asli = v.get("teks") or v.get("abstrak")  # 'abstrak' = format lama
                    if asli:
                        with st.expander("Abstrak asli"):
                            st.write(asli)
                    if asli and v.get("versi", 1) < VERSI:
                        st.caption("Penjelasan ini masih format lama.")
                        if st.button("Perbarui penjelasan", key="perbarui_koleksi"):
                            proses_penjelasan({**v, "id": pilih, "teks": asli}, ke_koleksi=True)
                    c1, c2 = st.columns(2)
                    link = v.get("link") or v.get("doi")  # 'doi' = format lama
                    if link:
                        c1.link_button("Baca jurnal lengkap", link)
                    if c2.button("Lepas dari koleksi", key="hapus"):
                        koleksi_penuh.pop(pilih, None)
                        simpan_koleksi(koleksi_penuh)
                        st.rerun()
        st.download_button(
            "Unduh koleksi",
            json.dumps(koleksi, ensure_ascii=False, indent=2),
            file_name="koleksi_jurnal.json",
        )
