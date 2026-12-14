"""Brno city eDeska (JSP) – used by Brno-sever (eDeska04), Brno-Královo Pole (eDeska03)
and Brno-Židenice (eDeska05).

The board lists documents in a table: Kategorie | Název | Číslo jednací | Zveřejnit od | do | Dokument.
We try, in order: a category link/filter for "Nabídky bytů", then paging through the whole board,
keeping rows whose category or title looks like an apartment offer.

Per-source options (SOURCES in main.py):
  category_filter: False  – don't look for a "Nabídky bytů" category (Židenice has none; its offers sit in
                            the generic "Městská část Brno Židenice" category), page through the whole board.
  offer_cj / offer_title  – regexes (on folded text) that confirm an offer, e.g. Odbor bydlení in the
                            číslo jednací ("/OB/") or "nabídka volného bytu" in the title. A row mentioning
                            a flat that matches neither is not stored as an offer but reported for manual
                            review (ctx.diagnostics["review"]), so a changed title format isn't missed silently.
"""
from __future__ import annotations

import re
from typing import Optional

from .. import util
from ..html import is_pdf, link_url, next_page, soup
from .common import Context, enrich_from_pdfs, merge_fields, new_offer

MAX_PAGES = 15
CATEGORY_RE = re.compile(r"(?:nabidk|pronajm)\w*.{0,25}\bbyt", re.I)


def _category_url(s, base: str) -> Optional[str]:
    for a in s.find_all("a"):
        # Row titles are links too ("Pronájem bytu č. 17 … - nabídka volného bytu"): never a category.
        if re.search(r"eDeskaDetail|download\.jsp", a.get("href", ""), re.I):
            continue
        if CATEGORY_RE.search(util.fold(a.get_text(" "))):
            return link_url(a, base)
    return None


def _category_form(s, base: str):
    """If categories are a <select> in a form, return (method, url, data) selecting 'Nabídky bytů'."""
    for form in s.find_all("form"):
        for sel in form.find_all("select"):
            for opt in sel.find_all("option"):
                if CATEGORY_RE.search(util.fold(opt.get_text(" "))):
                    data = {}
                    for inp in form.find_all("input"):
                        if inp.get("name") and inp.get("type", "text").lower() not in ("submit", "button", "image"):
                            data[inp["name"]] = inp.get("value", "")
                    for other in form.find_all("select"):
                        if other.get("name"):
                            chosen = other.find("option", selected=True) or other.find("option")
                            data[other["name"]] = chosen.get("value", "") if chosen else ""
                    data[sel.get("name", "")] = opt.get("value", opt.get_text(strip=True))
                    count = form.find("select", attrs={"name": "count"})  # page size – take the largest
                    if count:
                        sizes = [o.get("value", "") for o in count.find_all("option") if o.get("value", "").isdigit()]
                        if sizes:
                            data["count"] = max(sizes, key=int)
                    method = form.get("method", "get").upper()
                    return method, util.absolute(base, form.get("action") or base), data
    return None


def _header_map(table) -> dict[str, int]:
    for tr in table.find_all("tr"):
        ths = tr.find_all("th")
        if ths:
            m = {}
            for i, th in enumerate(ths):
                t = util.fold(th.get_text(" "))
                for key, needle in (("kategorie", "kategor"), ("nazev", "nazev"), ("cj", "cislo"),
                                    ("od", "od"), ("do", "do data"), ("dokument", "dokument")):
                    if needle in t and key not in m:
                        m[key] = i
            if "nazev" in m:
                return m
    return {}


def parse_rows(html: str, base: str, filtered: bool, cfg: Optional[dict] = None,
               review: Optional[list] = None) -> tuple[list[dict], int]:
    """Return raw row dicts and number of table rows seen (diagnostics).

    With cfg offer_cj/offer_title set, rows that look like a flat offer but match neither pattern
    are appended to `review` instead of being returned."""
    cfg = cfg or {}
    strict_cj = re.compile(cfg["offer_cj"], re.I) if cfg.get("offer_cj") else None
    strict_title = re.compile(cfg["offer_title"], re.I) if cfg.get("offer_title") else None
    s = soup(html)
    rows, seen = [], 0
    for table in s.find_all("table"):
        hm = _header_map(table)
        for tr in table.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) < 3:
                continue
            seen += 1
            cells = [util.clean(td.get_text(" ")) for td in tds]

            def cell(key, default_idx):
                i = hm.get(key, default_idx)
                return cells[i] if i is not None and i < len(cells) else ""

            category = cell("kategorie", 0)
            title = cell("nazev", 1)
            cj = cell("cj", 2)
            dates = re.findall(r"\d{1,2}\.\s*\d{1,2}\.\s*\d{4}", " ".join(cells))
            fcat, ftitle = util.fold(category), util.fold(title)
            flat_category = bool(CATEGORY_RE.search(fcat)) or (filtered and re.search(r"\bbyt", fcat))
            # A flat category may also hold non-residential premises ("PSP", "nebytové prostory")
            # or bulk notices, so the title itself must mention a flat ("byt č. 5", "2+1").
            title_is_flat = bool(re.search(r"\bbyt\b|\bbyt(u|y|ech)\b|\b[1-6]\s*\+\s*(kk|1)\b", ftitle)) \
                and not re.search(r"nebyt|\bpsp\b|garaz|pozem|zameru", ftitle)
            generic = (flat_category and title_is_flat) or util.looks_like_flat_offer(category, title)
            if strict_cj or strict_title:
                confirmed = bool((strict_cj and strict_cj.search(cj)) or (strict_title and strict_title.search(ftitle)))
                mentions_flat = bool(re.search(r"\bbyt(u|y)?\b", ftitle)) and not re.search(r"nebyt", ftitle)
                if not (confirmed and (generic or mentions_flat)):
                    if generic and review is not None:
                        a = tr.find("a", href=True)
                        review.append({"title": title, "cj": cj, "url": link_url(a, base) if a else base})
                    continue
            elif not generic:
                continue
            atts = []
            for a in tr.find_all("a"):
                url = link_url(a, base)
                if url:
                    atts.append({"name": util.clean(a.get_text(" ")) or "dokument", "url": url})
            rows.append({
                "category": category, "title": title, "cj": cj, "attachments": atts,
                "published_from": util.parse_date(dates[0]) if dates else None,
                "published_to": util.parse_date(dates[1]) if len(dates) > 1 else None,
            })
    return rows, seen


# Židenice: "Pronájem bytu č. 17 v domě Kosmákova 44, 1+1 - nabídka volného bytu",
#           "Pronájem bytu č. 20 v domě Porhajmova 18 v Brně, 1+KK - nabídka volného bytu"
UNIT_IN_HOUSE = re.compile(
    r"^\s*(?:pron[áa]jem\s+)?bytu?\s+č\.?\s*(\d+)\s+v\s+domě\s+(.+?\d+[a-zA-Z]?(?:/\d+)?)"
    r"(?:\s+v\s+Brně)?\s*(?:,\s*([1-6])\s*\+\s*(kk|1)\b)?", re.I)
OFFER_SUFFIX = re.compile(r"\s*[-–]\s*nabídka\s+volného\s+bytu(?:\s+k\s+pronájmu)?\s*$", re.I)


def tidy_title(row: dict) -> dict:
    """Shorten offer titles to the "Ulice 12, byt č. 5" form used by the other districts and pull out
    address / flat number / dispozice. Titles in other formats are returned unchanged."""
    title = OFFER_SUFFIX.sub("", row["title"])
    if title == row["title"] and not UNIT_IN_HOUSE.match(title):
        return row
    out = {**row, "title": title}
    m = UNIT_IN_HOUSE.match(title)
    if m:
        unit, addr = m.group(1), m.group(2).strip()
        out.update(title=f"{addr}, byt č. {unit}", address=addr, unit=unit)
        if m.group(3):
            out["dispozice"] = f"{m.group(3)}+{m.group(4).lower()}"
    else:
        f = FLAT_IN_TITLE.findall(title)
        if len(f) == 1:
            out.update(address=f[0][0].strip(), unit=f[0][1])
        d = re.search(r"\b([1-6])\s*\+\s*(kk|1)\b", title, re.I)
        if d:
            out["dispozice"] = f"{d.group(1)}+{d.group(2).lower()}"
    return out


FLAT_IN_TITLE = re.compile(r"([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^,]*?\s\d+[a-zA-Z]?(?:/\d+)?)\s*,\s*byt\s*(?:č\.?\s*)?(\d+)", re.I)


def split_multi(row: dict, ctx: Context) -> list[dict]:
    """One board document can offer several flats ("Herčíkova 1, byt č. 57, Rybníček 1, byt č. 18")
    with one PDF per flat. Split it into one row per flat, pairing PDFs by the flat number."""
    flats = FLAT_IN_TITLE.findall(row["title"])
    if len(flats) < 2:
        return [row]
    pdfs = [a for a in row["attachments"] if is_pdf(a["url"], a["name"])]
    detail = next((a["url"] for a in row["attachments"] if not is_pdf(a["url"], a["name"])), None)
    if len(pdfs) < len(flats) and detail:
        try:
            h, f = ctx.fetch(detail)
            pdfs = [{"name": util.clean(a.get_text(" ")) or "PDF", "url": u}
                    for a in soup(h).find_all("a") if (u := link_url(a, f)) and is_pdf(u, a.get_text(" "))]
        except Exception as e:  # noqa: BLE001
            util.log.warning("detail %s failed: %s", detail, e)
    out = []
    for addr, unit in flats:
        pat = re.compile(rf"byt[\W_]*(?:c[\W_]*)?{unit}(?!\d)")  # "byt č. 71", "byt_c._71"
        mine = [a for a in pdfs if pat.search(util.fold(a["name"] + " " + a["url"]))]
        disp = next((f"{m.group(1)}+{m.group(2)}" for a in mine
                     if (m := re.search(r"[\W_]([1-6])[\W_]+(kk|1)[\W_]", util.fold(a["name"])))), None)
        out.append({**row, "title": f"{addr.strip()}, byt č. {unit}", "address": addr.strip(), "unit": unit, "dispozice": disp,
                    "attachments": ([{"name": "detail", "url": detail}] if detail else []) + mine})
    return out


def scrape(source: str, cfg: dict, ctx: Context) -> list[dict]:
    start = cfg["url"]
    html, final = ctx.fetch(start)
    ctx.snapshot(f"{source}-start", html)
    s = soup(html)
    # The board root is a wrapper page with <iframe src="eDeskaAktualni.jsp">; follow it.
    if not s.find("table"):
        fr = s.find("iframe", src=True) or s.find("frame", src=True)
        if fr:
            html, final = ctx.fetch(util.absolute(final, fr["src"]))
            s = soup(html)
            ctx.diagnostics["iframe"] = True

    filtered = False
    pages: list[tuple[str, str]] = []
    use_cat = cfg.get("category_filter", True)
    cat_url = _category_url(s, final) if use_cat else None
    form = None if (cat_url or not use_cat) else _category_form(s, final)
    if cat_url:
        html, final = ctx.fetch(cat_url)
        filtered = True
    elif form:
        method, url, data = form
        if method == "POST":
            html, final = ctx.fetch(url, method="POST", data=data)
        else:
            from urllib.parse import urlencode
            html, final = ctx.fetch(url + ("&" if "?" in url else "?") + urlencode(data))
        filtered = True
    ctx.diagnostics["category_filter"] = "link" if cat_url else ("form" if form else "none")

    visited = {final}
    pages.append((final, html))
    while len(pages) < MAX_PAGES:
        nxt = next_page(soup(pages[-1][1]), pages[-1][0], visited)
        if not nxt:
            break
        visited.add(nxt)
        h, f = ctx.fetch(nxt)
        pages.append((f, h))
    ctx.diagnostics["pages"] = len(pages)
    if len(pages) > 1 or filtered:
        ctx.snapshot(f"{source}-list", pages[0][1])

    offers, rows_seen, review = {}, 0, []
    for base, h in pages:
        rows, n = parse_rows(h, base, filtered, cfg, review)
        rows_seen += n
        for r in [tidy_title(x) for row in rows for x in split_multi(row, ctx)]:
            key = (r["cj"] or r["title"]) + "|" + r["title"]
            o = new_offer(source, cfg["name"], (r["attachments"][0]["url"] if r["attachments"] else base),
                          r["title"], key=key)
            if r.get("unit"):
                o["address"], o["unit"] = r["address"], r["unit"]
            if r.get("dispozice"):
                o["dispozice"] = r["dispozice"]  # from the PDF file name; PDF text may refine it
            o.update(cj=r["cj"], category=r["category"], published_from=r["published_from"],
                     published_to=r["published_to"], attachments=r["attachments"])
            merge_fields(o, util.extract_fields(r["title"]))
            # A non-PDF link is usually a detail page; prefer it as the main URL.
            detail = next((a["url"] for a in r["attachments"] if not is_pdf(a["url"], a["name"])), None)
            if detail:
                o["url"] = detail
            offers[o["id"]] = o
    ctx.diagnostics["rows_seen"] = rows_seen
    if review:
        ctx.diagnostics["review"] = review

    for o in offers.values():
        enrich_from_pdfs(o, ctx)
    return list(offers.values())
