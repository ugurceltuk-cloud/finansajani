import datetime
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
from email.message import EmailMessage
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BIST_TICKER_GROUPS = [
    ["ASELSN OR ASELS", "TUPRS", "TAVHL", "ISMEN", "MPARK"],
    ["AKSA", "ANHYT", "MGROS", "YGGYO", "FROTO"],
    ["TRGYO", "THYAO", "ENJSA", "SISE", "GWIND"],
]

INTEREST_EXTRA_QUERIES = {
    "kuantum bilgisayar teknolojisi": [
        ("quantum computing ETF", "en"),
    ],
    "yapay zekâ teknolojileri": [
        ("artificial intelligence stocks ETF", "en"),
    ],
    "yarı iletken ve çip sektörü": [
        ("semiconductors chips ETF", "en"),
    ],
    "S&P 500 ve ABD borsası": [
        ("S&P 500 SPYG RSP market", "en"),
    ],
    "VXUS küresel hisse senedi piyasaları": [
        ("VXUS international stocks ETF", "en"),
    ],
}

TITLE_SIMILARITY_THRESHOLD = 0.65
GOOGLE_NEWS_DELAY = 1.5


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip_depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("script", "style", "noscript"):
            self.skip_depth += 1

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style", "noscript") and self.skip_depth > 0:
            self.skip_depth -= 1
        elif tag.lower() in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append(" ")

    def handle_data(self, data):
        if self.skip_depth == 0:
            self.parts.append(data)

    def get_text(self):
        text = html.unescape("".join(self.parts))
        return re.sub(r"\s+", " ", text).strip()


def log(msg):
    print(msg, flush=True)


def get_turkey_now():
    tz = datetime.timezone(datetime.timedelta(hours=3))
    return datetime.datetime.now(tz)


def decode_bytes(raw):
    for enc in ("utf-8-sig", "utf-8", "windows-1254"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def fetch_url(url, timeout=30, retries=2, headers=None):
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2)
    raise RuntimeError(str(last_err))


def strip_html(raw_html):
    parser = TextExtractor()
    try:
        parser.feed(raw_html)
        parser.close()
        return parser.get_text()
    except Exception:
        cleaned = re.sub(r"<[^>]+>", " ", raw_html)
        return re.sub(r"\s+", " ", html.unescape(cleaned)).strip()


def read_lines_file(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def normalize_title_tokens(title):
    text = html.unescape(title or "").lower()
    text = (
        text.replace("ı", "i")
        .replace("ğ", "g")
        .replace("ü", "u")
        .replace("ş", "s")
        .replace("ö", "o")
        .replace("ç", "c")
    )
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return {tok for tok in text.split() if len(tok) > 1}


def jaccard_similarity(tokens_a, tokens_b):
    if not tokens_a or not tokens_b:
        return 0.0
    inter = len(tokens_a & tokens_b)
    if inter == 0:
        return 0.0
    union = len(tokens_a | tokens_b)
    return inter / union if union else 0.0


def is_similar_to_seen(title, seen_token_sets, threshold=TITLE_SIMILARITY_THRESHOLD):
    tokens = normalize_title_tokens(title)
    if not tokens:
        return False
    for prev_tokens in seen_token_sets:
        if jaccard_similarity(tokens, prev_tokens) >= threshold:
            return True
    return False


def parse_rss_items(xml_bytes, source_name, limit=None):
    items = []
    try:
        root = ET.fromstring(xml_bytes)
    except Exception as exc:
        raise RuntimeError(f"XML ayrıştırma hatası: {exc}")

    entries = root.findall(".//item")
    if not entries:
        entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")

    for entry in entries:
        title = ""
        link = ""
        date_str = ""
        desc = ""

        for tag in ("title", "{http://www.w3.org/2005/Atom}title"):
            el = entry.find(tag)
            if el is not None and el.text:
                title = re.sub(r"\s+", " ", html.unescape(el.text)).strip()
                break

        for tag in ("link", "{http://www.w3.org/2005/Atom}link"):
            el = entry.find(tag)
            if el is not None:
                if el.text and el.text.strip():
                    link = el.text.strip()
                    break
                href = el.attrib.get("href", "").strip()
                if href:
                    link = href
                    break

        for tag in (
            "pubDate",
            "dc:date",
            "{http://purl.org/dc/elements/1.1/}date",
            "{http://www.w3.org/2005/Atom}updated",
            "{http://www.w3.org/2005/Atom}published",
        ):
            el = entry.find(tag)
            if el is not None and el.text:
                date_str = el.text.strip()[:25]
                break

        for tag in (
            "description",
            "summary",
            "{http://www.w3.org/2005/Atom}summary",
            "content",
            "{http://www.w3.org/2005/Atom}content",
        ):
            el = entry.find(tag)
            if el is not None and el.text:
                desc = strip_html(el.text)[:200]
                break

        if title and link:
            items.append({
                "title": title,
                "url": link,
                "date": date_str,
                "source": source_name,
                "summary": desc,
            })
        if limit is not None and len(items) >= limit:
            break
    return items


def collect_seen_history(repo, token):
    seen_urls = set()
    seen_title_tokens = []
    if not repo or not token:
        return seen_urls, seen_title_tokens
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        raw = fetch_url(url, timeout=30, retries=2, headers=headers)
        issues = json.loads(raw.decode("utf-8", errors="replace"))
        url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
        md_link_pattern = re.compile(r"\*\*\[([^\]]+)\]\(([^)]+)\)\*\*")
        for issue in issues:
            body = issue.get("body") or ""
            for match in url_pattern.findall(body):
                seen_urls.add(match.rstrip(".,;"))
            for title_match, _ in md_link_pattern.findall(body):
                tokens = normalize_title_tokens(title_match)
                if tokens:
                    seen_title_tokens.append(tokens)
    except Exception as exc:
        log(f"Önceki issue geçmişi okunamadı: {exc}")
    return seen_urls, seen_title_tokens


def build_google_news_url(query_text, lang="tr"):
    q = urllib.parse.quote_plus(query_text)
    if lang == "en":
        return f"https://news.google.com/rss/search?q={q}+when:1d&hl=en-US&gl=US&ceid=US:en"
    return f"https://news.google.com/rss/search?q={q}+when:1d&hl=tr&gl=TR&ceid=TR:tr"


def collect_items(interests, extra_sources, repo, token):
    all_items = []
    status_lines = []

    log("Google Haberler (ilgi alanları) taranıyor...")
    gn_topic_count = 0
    for interest in interests:
        gn_url = build_google_news_url(interest, lang="tr")
        try:
            raw = fetch_url(gn_url, timeout=30, retries=2)
            items = parse_rss_items(raw, f"Google Haberler ({interest})", limit=5)
            all_items.extend(items)
            gn_topic_count += len(items)
        except Exception as exc:
            log(f"Google Haberler hatası ({interest}): {exc}")
            status_lines.append(f"- Google Haberler ({interest}): Hata ({exc})")
        time.sleep(GOOGLE_NEWS_DELAY)

        for extra_q, lang in INTEREST_EXTRA_QUERIES.get(interest, []):
            extra_url = build_google_news_url(extra_q, lang=lang)
            try:
                raw = fetch_url(extra_url, timeout=30, retries=2)
                items = parse_rss_items(raw, f"Google Haberler EN ({extra_q})", limit=4)
                all_items.extend(items)
                gn_topic_count += len(items)
            except Exception as exc:
                log(f"Google Haberler EN hatası ({extra_q}): {exc}")
                status_lines.append(f"- Google Haberler EN ({extra_q}): Hata ({exc})")
            time.sleep(GOOGLE_NEWS_DELAY)

    log(f"{gn_topic_count} madde alındı (Google Haberler - İlgi alanları)")
    status_lines.append(f"- Google Haberler (İlgi alanları): {gn_topic_count} madde")

    log("Google Haberler (15 BIST şirketi) taranıyor...")
    gn_bist_count = 0
    for idx, group in enumerate(BIST_TICKER_GROUPS, start=1):
        query_str = " OR ".join(group) + " BIST"
        gn_url = build_google_news_url(query_str, lang="tr")
        try:
            raw = fetch_url(gn_url, timeout=30, retries=2)
            items = parse_rss_items(raw, f"Google Haberler (BIST Grup {idx})", limit=10)
            all_items.extend(items)
            gn_bist_count += len(items)
        except Exception as exc:
            log(f"Google Haberler BIST Grup {idx} hatası: {exc}")
            status_lines.append(f"- Google Haberler (BIST Grup {idx}): Hata ({exc})")
        time.sleep(GOOGLE_NEWS_DELAY)
    log(f"{gn_bist_count} madde alındı (Google Haberler - 15 BIST şirketi)")
    status_lines.append(f"- Google Haberler (15 BIST şirketi): {gn_bist_count} madde")

    for src_url in extra_sources:
        log(f"Ek RSS okunuyor: {src_url}")
        try:
            raw = fetch_url(src_url, timeout=30, retries=2)
            items = parse_rss_items(raw, src_url, limit=10)
            all_items.extend(items)
            log(f"{len(items)} madde alındı ({src_url})")
            status_lines.append(f"- {src_url}: {len(items)} madde")
        except Exception as exc:
            log(f"Ek RSS hatası ({src_url}): {exc}")
            status_lines.append(f"- {src_url}: Hata ({exc})")

    prev_urls, prev_title_tokens = collect_seen_history(repo, token)

    filtered = []
    seen_urls = set()
    accepted_title_tokens = list(prev_title_tokens)
    dup_title_count = 0

    for item in all_items:
        u = item["url"].strip()
        clean_u = u.rstrip(".,;")
        if not u or u in seen_urls or clean_u in prev_urls:
            continue
        if is_similar_to_seen(item["title"], accepted_title_tokens):
            dup_title_count += 1
            continue
        seen_urls.add(u)
        tokens = normalize_title_tokens(item["title"])
        if tokens:
            accepted_title_tokens.append(tokens)
        filtered.append(item)

    if dup_title_count:
        log(f"Başlık benzerliği nedeniyle {dup_title_count} tekrar madde elendi.")
        status_lines.append(f"- Benzer başlık filtresi: {dup_title_count} madde elendi")

    capped = filtered[:60]
    for idx, item in enumerate(capped, start=1):
        item["id"] = idx
        item["summary"] = (item.get("summary") or "")[:200]

    return capped, status_lines


def call_gemini_once(model_name, api_key, prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    last_err = None

    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=180) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            data = json.loads(body)
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError("Boş candidates döndü")
            parts = ((candidates[0].get("content") or {}).get("parts")) or []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text"))
            if not text.strip():
                raise RuntimeError("Boş metin döndü")
            return text.strip()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            last_err = RuntimeError(f"HTTP {exc.code}: {err_body}")
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(20)
            else:
                break
        except Exception as exc:
            last_err = RuntimeError(str(exc))
            if attempt < 2:
                time.sleep(20)
            else:
                break

    raise last_err


def call_gemini_with_fallback(primary_model, fallback_model, api_key, prompt):
    try:
        text = call_gemini_once(primary_model, api_key, prompt)
        return text, primary_model, None
    except Exception as primary_err:
        log(f"Birincil model ({primary_model}) başarısız: {primary_err}")
        if fallback_model and fallback_model != primary_model:
            try:
                text = call_gemini_once(fallback_model, api_key, prompt)
                return text, fallback_model, f"{primary_model} hatası ({primary_err}); yedek model kullanıldı."
            except Exception as fb_err:
                return None, fallback_model, f"{primary_model}: {primary_err} | {fallback_model}: {fb_err}"
        return None, primary_model, str(primary_err)


def extract_json_array(text):
    start = text.find("[")
    if start == -1:
        raise ValueError("JSON dizisi bulunamadı")
    depth = 0
    in_str = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if not in_str:
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start : i + 1])
    raise ValueError("Tamamlanmamış JSON dizisi")


def fetch_article_excerpt(url):
    try:
        raw = fetch_url(url, timeout=30, retries=2)
        text = decode_bytes(raw)
        plain = strip_html(text)
        return plain[:1500]
    except Exception:
        return ""


def create_github_issue(repo, token, owner, title, body):
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    payload = {"title": title, "body": body}
    if owner:
        payload["assignees"] = [owner]
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read().decode("utf-8", errors="replace"))
    return result.get("html_url", "")


def send_email(bulletin_md, issue_url, date_tr):
    gmail_addr = (os.environ.get("GMAIL_ADDRESS") or "").strip()
    gmail_pass = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
    if not gmail_addr or not gmail_pass:
        log("E-posta bilgileri eksik, gönderim atlandı.")
        return

    log("E-posta gönderiliyor...")
    try:
        msg = EmailMessage()
        msg["Subject"] = f"Finans bülteni - {date_tr}"
        msg["From"] = gmail_addr
        msg["To"] = gmail_addr

        plain_body = bulletin_md
        if issue_url:
            plain_body += f"\n\nGitHub Issue: {issue_url}"
        msg.set_content(plain_body)

        html_lines = []
        for line in bulletin_md.splitlines():
            line_html = html.escape(line)
            line_html = re.sub(
                r"\*\*\[([^\]]+)\]\(([^)]+)\)\*\*",
                r'<strong><a href="\2">\1</a></strong>',
                line_html,
            )
            if line.startswith("### "):
                html_lines.append(f"<h3>{html.escape(line[4:])}</h3>")
            elif line.startswith("## "):
                html_lines.append(f"<h2>{html.escape(line[3:])}</h2>")
            elif line.startswith("- "):
                html_lines.append(f"<p>{line_html[2:]}</p>")
            else:
                html_lines.append(f"<p>{line_html}</p>" if line.strip() else "<br>")

        if issue_url:
            html_lines.append(f'<p><a href="{html.escape(issue_url)}">GitHub Issue bağlantısı</a></p>')

        msg.add_alternative(
            "<html><body>" + "\n".join(html_lines) + "</body></html>",
            subtype="html",
        )

        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(gmail_addr, gmail_pass)
            server.send_message(msg)
        log("E-posta gönderildi.")
    except Exception as exc:
        log(f"E-posta gönderilemedi: {exc}")


def main():
    today_tr = get_turkey_now()
    date_tr = today_tr.strftime("%d.%m.%Y")
    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    owner = (os.environ.get("GITHUB_REPOSITORY_OWNER") or "").strip()
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    primary_model = (os.environ.get("GEMINI_MODEL") or "gemini-4-hydrogen").strip()
    fallback_model = (os.environ.get("GEMINI_FALLBACK_MODEL") or "gemini-3.8-flash").strip()

    log("İlgi alanları ve kaynaklar okunuyor...")
    interests = read_lines_file("ilgi_alanlari.txt")
    extra_sources = read_lines_file("kaynaklar.txt")

    items, status_lines = collect_items(interests, extra_sources, repo, token)
    log(f"Filtrelenmiş toplam madde sayısı: {len(items)}")

    status_section = "## Kaynak durumu\n" + "\n".join(status_lines)

    if not items:
        title = f"Finans bülteni - {date_tr}"
        body = f"Bugün işlenecek yeni madde bulunamadı.\n\n{status_section}"
        issue_url = create_github_issue(repo, token, owner, title, body) if repo and token else ""
        send_email(body, issue_url, date_tr)
        return

    all_topics = list(interests) + [
        "Portföyümdeki 15 BIST Şirketi (ASELSN, TUPRS, TAVHL, ISMEN, MPARK, AKSA, ANHYT, MGROS, YGGYO, FROTO, TRGYO, THYAO, ENJSA, SISE, GWIND)"
    ]

    log("Gemini seçim yapıyor...")
    compact_items = [
        {
            "numara": it["id"],
            "baslik": it["title"],
            "kaynak": it["source"],
            "tarih": it["date"],
            "aciklama": it["summary"],
        }
        for it in items
    ]
    select_prompt = (
        "Aşağıdaki ilgi alanları ve madde listesine göre, HER ilgi alanı için en ilgili en fazla 3 madde seç "
        "(toplamda en fazla 10 madde). Yalnızca listedeki numara değerlerini kullan, madde uydurma. "
        'Çıktıyı YALNIZCA şu JSON dizisi olarak ver: [{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        f"İlgi alanları:\n{json.dumps(all_topics, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(compact_items, ensure_ascii=False)}"
    )

    select_raw, used_model, model_note = call_gemini_with_fallback(
        primary_model, fallback_model, api_key, select_prompt
    )

    selection = None
    select_err = model_note
    if select_raw:
        try:
            parsed = extract_json_array(select_raw)
            valid_ids = {it["id"] for it in items}
            cleaned_sel = []
            used_ids = set()
            for group in parsed:
                if not isinstance(group, dict):
                    continue
                topic = str(group.get("ilgi_alani") or "").strip()
                nums = group.get("maddeler") or []
                valid_nums = []
                for n in nums:
                    try:
                        ni = int(n)
                    except Exception:
                        continue
                    if ni in valid_ids and ni not in used_ids and len(valid_nums) < 3 and len(used_ids) < 10:
                        valid_nums.append(ni)
                        used_ids.add(ni)
                if topic:
                    cleaned_sel.append({"ilgi_alani": topic, "maddeler": valid_nums})
            selection = cleaned_sel
        except Exception as exc:
            select_err = f"JSON ayrıştırma hatası: {exc} | Model: {used_model}"

    if selection is None:
        log("Gemini'ye ulaşılamadı, rapor açılıyor...")
        title = "Gemini'ye ulaşılamadı"
        preview = "\n".join(
            f"- {it['title']} ({it['source']} · {it['date']})" for it in items[:20]
        )
        body = (
            f"Tarih: {date_tr}\n"
            f"Kullanılan model: {used_model}\n"
            f"Hata: {select_err or 'Bilinmeyen hata'}\n\n"
            f"{status_section}\n\n"
            f"## Toplanan başlıklar (ilk 20)\n{preview}"
        )
        issue_url = create_github_issue(repo, token, owner, title, body) if repo and token else ""
        send_email(body, issue_url, date_tr)
        return

    time.sleep(6)

    id_map = {it["id"]: it for it in items}
    selected_ids = []
    for group in selection:
        for ni in group["maddeler"]:
            if ni in id_map and ni not in selected_ids:
                selected_ids.append(ni)

    if not selected_ids:
        title = f"Finans bülteni - {date_tr}"
        body = f"Bugün ilgi alanlarıyla eşleşen yeni madde seçilmedi.\n\n{status_section}"
        issue_url = create_github_issue(repo, token, owner, title, body) if repo and token else ""
        send_email(body, issue_url, date_tr)
        return

    log(f"{len(selected_ids)} madde için sayfa metni alınıyor...")
    excerpts = {}
    for ni in selected_ids:
        it = id_map[ni]
        excerpt = fetch_article_excerpt(it["url"])
        excerpts[ni] = excerpt or it["summary"] or it["title"]

    log("Gemini finans bülteni hazırlıyor...")
    payload_for_summary = []
    for group in selection:
        grp_items = []
        for ni in group["maddeler"]:
            it = id_map.get(ni)
            if it:
                grp_items.append({
                    "baslik": it["title"],
                    "baglanti": it["url"],
                    "kaynak": it["source"],
                    "tarih": it["date"],
                    "metin": excerpts.get(ni, ""),
                })
        payload_for_summary.append({"ilgi_alani": group["ilgi_alani"], "maddeler": grp_items})

    summary_prompt = (
        "Yalnızca verilen metinlere dayan, bilgi uydurma ve yatırım tavsiyesi verme. "
        "Başlıkları ve bağlantıları aynen koru; yabancı dildeki haberleri Türkçe özetle. "
        "Bir finans ajansı bülteni gibi şu bölümleri ve biçimi kullan:\n"
        "## Piyasa Nabzı\n(Verilen metinlerdeki genel tonu 2 cümleyle özetle.)\n"
        "## Konu ve Hisse Bülteni\n"
        "- Her ilgi alanı bir ara başlık (### ...).\n"
        "- Her madde: **[Başlık](bağlantı)** [Kaynak adı] · tarih, altında 2-3 cümlelik Türkçe özet; "
        "son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        "- İçeriği olmayan ilgi alanı için 'Bugün yeni bir şey yok.' yaz.\n"
        "## Öne Çıkan Risk ve Fırsatlar\n(Yalnızca metinlerde geçen 2-3 kısa madde.)\n\n"
        f"Veri:\n{json.dumps(payload_for_summary, ensure_ascii=False)}"
    )

    summary_text, sum_model, sum_note = call_gemini_with_fallback(
        primary_model, fallback_model, api_key, summary_prompt
    )

    if not summary_text:
        title = "Gemini'ye ulaşılamadı"
        preview = "\n".join(
            f"- {it['title']} ({it['source']} · {it['date']})" for it in items[:20]
        )
        body = (
            f"Tarih: {date_tr}\n"
            f"Kullanılan model: {sum_model}\n"
            f"Hata: {sum_note or 'Özet üretilemedi'}\n\n"
            f"{status_section}\n\n"
            f"## Toplanan başlıklar (ilk 20)\n{preview}"
        )
        issue_url = create_github_issue(repo, token, owner, title, body) if repo and token else ""
        send_email(body, issue_url, date_tr)
        return

    model_info = f"Model: {sum_model}" + (f" ({sum_note})" if sum_note else "")
    full_bulletin = f"{summary_text}\n\n---\n{model_info}\n\n{status_section}"

    log("GitHub issue açılıyor...")
    issue_title = f"Finans bülteni - {date_tr}"
    issue_url = ""
    if repo and token:
        try:
            issue_url = create_github_issue(repo, token, owner, issue_title, full_bulletin)
            log(f"Issue açıldı: {issue_url}")
        except Exception as exc:
            log(f"Issue açılamadı: {exc}")

    send_email(full_bulletin, issue_url, date_tr)


if __name__ == "__main__":
    main()
