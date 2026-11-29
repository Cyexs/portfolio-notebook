"""Portfolio Notebook price updater.

Each run refreshes prices.json:
  - kur:    USD forex buying rate from the CBRT (TCMB) daily rates (https://www.tcmb.gov.tr/kurlar/today.xml)
  - altin:  spot gold (gold-api.com) x CBRT USD rate gives gram gold; quarter/half/full/Republic coins
            use average open-market ratios to gram gold.
  - piyasa: Borsa Istanbul stocks (TradingView, 15 min delayed), US stocks/ETFs (TradingView),
            latest prices of TEFAS investment funds (tefas.gov.tr), daily % changes.
  - news.json is not written here; it is a separate file you maintain yourself.
If a source is unreachable the previous value of that section is kept. Python standard library only.
"""
import json
import os
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

DOSYA = "prices.json"
ONS_GRAM = 31.1034768
# Ratio of open-market coin prices to gram gold (derived from buying prices on 14 Oct 2026).
ORANLAR = {"ceyrek": 1.600, "yarim": 3.190, "tam": 6.503, "cumhuriyet": 6.400}
TR = timezone(timedelta(hours=3))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def getir(url, data=None, headers=None):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read()


def tcmb_usd():
    kok = ET.fromstring(getir("https://www.tcmb.gov.tr/kurlar/today.xml"))
    tarih = kok.attrib.get("Date")  # MM/DD/YYYY
    ay, gun, yil = tarih.split("/")
    for c in kok.findall("Currency"):
        if c.attrib.get("CurrencyCode") == "USD":
            deger = float(c.findtext("ForexBuying"))
            if deger > 0:
                return {"usdtry": round(deger, 4), "kaynak": "CBRT forex buying", "tarih": f"{yil}-{ay.zfill(2)}-{gun.zfill(2)}"}
    raise ValueError("USD not found")


def ons_usd():
    veri = json.loads(getir("https://api.gold-api.com/price/XAU"))
    fiyat = float(veri["price"])
    if fiyat <= 0:
        raise ValueError("invalid ounce price")
    return fiyat


def tradingview(pazar, adet, siralama, oranlar=False):
    kolonlar = ["name", "close", "change"]
    if oranlar:
        kolonlar += ["price_earnings_ttm", "return_on_equity", "market_cap_basic", "dividends_yield_current", "description"]
    govde = {"columns": kolonlar, "options": {"lang": "en"}, "range": [0, adet],
             "sort": {"sortBy": siralama, "sortOrder": "desc"}, "markets": [pazar]}
    cevap = json.loads(getir(f"https://scanner.tradingview.com/{pazar}/scan", json.dumps(govde).encode(),
                             {"Content-Type": "application/json", "Origin": "https://www.tradingview.com", "Referer": "https://www.tradingview.com/"}))
    fiyat, degisim, satirlar = {}, {}, []
    for satir in cevap.get("data", []):
        d = satir["d"]
        ad, f, ch = d[0], d[1], d[2]
        if isinstance(f, (int, float)) and f > 0 and ad:
            kod = str(ad).upper()
            if kod in fiyat:
                continue
            fiyat[kod] = round(float(f), 4)
            if isinstance(ch, (int, float)):
                degisim[kod] = round(float(ch), 2)
            if oranlar:
                satirlar.append(d)
    if len(fiyat) < 50:
        raise ValueError(f"{pazar}: too few results ({len(fiyat)})")
    return fiyat, degisim, satirlar


def tefas_post(yol, govde):
    ham = getir("https://www.tefas.gov.tr" + yol, json.dumps(govde).encode(),
                {"Content-Type": "application/json", "Accept": "application/json, text/plain, */*"})
    return json.loads(ham).get("resultList") or []


def tefas():
    """Latest price of every investment fund on TEFAS. The 2026 API works per fund,
    so we fetch once a day with a small number of parallel requests."""
    from concurrent.futures import ThreadPoolExecutor
    liste = tefas_post("/api/funds/fonGetiriBazliBilgiGetir", {
        "dil": "TR", "fonTipi": "YAT", "kurucuKodu": None, "sfonTurKod": None, "fonTurAciklama": None, "islem": 1,
        "fonTurKod": None, "fonGrubu": None, "donemGetiri1a": "1", "donemGetiri3a": "1", "donemGetiri6a": "1",
        "donemGetiri1y": "1", "donemGetiriyb": "1", "donemGetiri3y": "1", "donemGetiri5y": "1",
        "basTarih": None, "bitTarih": None, "calismaTipi": 2, "getiriOrani": "1"})
    kodlar = sorted({r["fonKodu"].upper() for r in liste if r.get("fonKodu")})
    if len(kodlar) < 100:
        raise ValueError(f"fund list too short ({len(kodlar)})")

    def bir_fon(kod):
        try:
            satirlar = tefas_post("/api/funds/fonFiyatBilgiGetir", {"fonKodu": kod, "dil": "TR", "periyod": 1})
            satirlar = [r for r in satirlar if isinstance(r.get("fiyat"), (int, float)) and r["fiyat"] > 0]
            if not satirlar:
                return None
            son = max(satirlar, key=lambda r: r.get("tarih") or "")
            return kod, round(float(son["fiyat"]), 6), son.get("tarih")
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=6) as havuz:
        sonuclar = [x for x in havuz.map(bir_fon, kodlar) if x]
    fiyatlar = {k: f for k, f, _ in sonuclar}
    tarihler = sorted({t for _, _, t in sonuclar if t})
    if len(fiyatlar) < 100:
        raise ValueError(f"too few fund prices ({len(fiyatlar)}/{len(kodlar)})")
    return fiyatlar, (tarihler[-1] if tarihler else None)


def main():
    try:
        with open(DOSYA, encoding="utf-8") as f:
            eski = json.load(f)
    except Exception:
        eski = {}
    yeni = dict(eski)
    simdi = datetime.now(TR)
    zaman = simdi.isoformat(timespec="minutes")

    try:
        yeni["kur"] = tcmb_usd()
    except Exception as e:
        print("CBRT unreachable, keeping previous rate:", e)

    try:
        ons = ons_usd()
        usd = (yeni.get("kur") or {}).get("usdtry")
        if not usd:
            raise ValueError("no rate")
        gram = ons / ONS_GRAM * usd
        altin = {"gram": round(gram, 2), "ons_usd": round(ons, 2)}
        for k, oran in ORANLAR.items():
            altin[k] = round(gram * oran, 2)
        altin["kaynak"] = "Spot gold × CBRT rate (approx.)"
        altin["zaman"] = zaman
        yeni["altin"] = altin
    except Exception as e:
        print("Gold unreachable, keeping previous prices:", e)

    hatalar = {}
    piyasa = dict(eski.get("piyasa") or {})
    for anahtar, pazar, adet, siralama in (("bist", "turkey", 1500, "market_cap_basic"), ("abd", "america", 3000, "Value.Traded")):
        try:
            fiyat, degisim, satirlar = tradingview(pazar, adet, siralama, oranlar=(anahtar == "bist"))
            piyasa[anahtar] = fiyat
            piyasa[anahtar + "D"] = degisim
            piyasa[anahtar + "Zaman"] = zaman
            print(anahtar, len(fiyat), "prices")
        except Exception as e:
            print(anahtar, "unreachable, keeping previous prices:", e)
            hatalar[anahtar] = str(e)[:200]
    bugun = simdi.date().isoformat()
    if piyasa.get("fonGun") != bugun or os.environ.get("TEFAS_ZORLA"):
        try:
            fon, fon_tarih = tefas()
            piyasa["fon"] = fon
            piyasa["fonTarih"] = fon_tarih
            piyasa["fonGun"] = bugun
            print("funds", len(fon), "prices,", fon_tarih)
        except Exception as e:
            print("TEFAS unreachable, keeping previous prices:", e)
            hatalar["fon"] = (type(e).__name__ + ": " + str(e))[:200]
    else:
        print("Fund prices already fetched today.")
    piyasa["kaynak"] = {"bist": "TradingView (15 min delayed)", "abd": "TradingView", "fon": "TEFAS"}
    yeni["piyasa"] = piyasa
    yeni.pop("oneriler", None)
    # News is not collected here; news.json is maintained separately.
    yeni.pop("haberler", None); yeni.pop("haberZaman", None)
    yeni["hatalar"] = hatalar

    temiz = lambda v: {kk: vv for kk, vv in v.items() if "aman" not in kk} if isinstance(v, dict) else v
    karsilastir = lambda d: json.dumps({k: temiz(v) for k, v in d.items() if k in ("kur", "altin", "piyasa", "hatalar", "oneriler", "haberler")}, sort_keys=True, ensure_ascii=False)
    if karsilastir(yeni) == karsilastir(eski):
        print("No changes.")
        return
    yeni["zaman"] = zaman
    with open(DOSYA, "w", encoding="utf-8") as f:
        json.dump(yeni, f, ensure_ascii=False, separators=(",", ":"))
    print("Updated. Size:", len(json.dumps(yeni, ensure_ascii=False)), "bytes")


if __name__ == "__main__":
    main()
