#!/usr/bin/env python3
"""Erzeugt playlist.m3u für TiviMate aus frei empfangbaren Sendern.

Übernommen wird nur, was in sender.txt steht UND auf einem dort erlaubten Server liegt.
Nur Python-Standardbibliothek, keine Installation nötig.
"""
import datetime, gzip, io, os, re, socket, sys, unicodedata, urllib.error, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

HIER = Path(__file__).resolve().parent
FREETV = "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_%s.m3u8"
IPTVORG = "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/%s.m3u"
QUELLEN = [FREETV % c for c in ("russia", "switzerland", "germany", "austria")] + \
          [IPTVORG % c for c in ("ru", "nl", "cz", "fr", "us", "ch", "de", "at")]
EPG = ["https://iptvx.one/epg/epg.xml.gz"] + \
      ["https://epgshare01.online/epgshare01/epg_ripper_%s1.xml.gz" % c for c in ("CH", "DE", "AT")]
MINDESTENS = 15  # weniger Sender gefunden -> alte Liste behalten
UA = {"User-Agent": "Mozilla/5.0"}


def laden(url, timeout=60):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read()


def m3u_lesen(text):
    """Liefert (tvg-id, logo, url)."""
    info = None
    for zeile in text.splitlines():
        zeile = zeile.strip()
        if zeile.startswith("#EXTINF"):
            info = dict(re.findall(r'([\w-]+)="([^"]*)"', zeile))
        elif zeile and not zeile.startswith("#") and info is not None:
            yield info.get("tvg-id", ""), info.get("tvg-logo", ""), zeile
            info = None


def sender_lesen():
    for zeile in (HIER / "sender.txt").read_text("utf-8").splitlines():
        if zeile.strip() and not zeile.startswith("#"):
            teile = [t.strip() for t in zeile.split("|")]
            gruppe, name, kennung, server = teile[:4]
            yield gruppe, name, kennung, server.split(), [name] + teile[4:]


def passt(kennung, gefunden):
    """Mit @ exakt, ohne @ jede Variante ausser den zeitversetzten (+2, +4 ...)."""
    if "@" in kennung:
        return kennung == gefunden
    basis, _, variante = gefunden.partition("@")
    return kennung == basis and not variante.startswith("Plus")


def erlaubt(url, server):
    host = (urlsplit(url).hostname or "").lower()
    return any(host == s or host.endswith("." + s) for s in server)


def tot(url):
    """Nur eindeutige Fehler zählen. 403 heisst oft bloss Ländersperre für den GitHub-Server."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=15):
            return False
    except urllib.error.HTTPError as e:
        return e.code in (404, 410)
    except urllib.error.URLError as e:
        return isinstance(e.reason, socket.gaierror)
    except Exception:
        return False


def norm(name):
    name = unicodedata.normalize("NFKD", name.lower().replace("ß", "ss").replace("+", "plus"))
    name = re.sub(r"\b(hd|sd|uhd|fernsehen)\b", "", name)
    return re.sub(r"[\W_]", "", name)


def epg_bauen(namen, meldungen):
    """Schreibt epg.xml.gz nur mit den eigenen Sendern. Liefert {Suchname: EPG-Kennung}."""
    offen, gefunden = set(namen), {}
    tmp = HIER / "epg.tmp"
    with gzip.open(tmp, "wb") as aus:
        aus.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<tv>\n')
        for nr, url in enumerate(EPG):
            hier = {}  # Kennung in dieser Quelle -> eigene Kennung
            try:
                with gzip.open(io.BytesIO(laden(url, 180))) as f:
                    lauf = ET.iterparse(f, events=("start", "end"))
                    wurzel = next(lauf)[1]
                    for art, el in lauf:
                        if art != "end" or el.tag not in ("channel", "programme"):
                            continue
                        if el.tag == "channel":
                            treffer = {norm(d.text or "") for d in el.findall("display-name")} & offen
                            if treffer:
                                hier[el.get("id")] = neu = f"{nr}.{el.get('id')}"
                                gefunden.update(dict.fromkeys(treffer, neu))
                                offen -= treffer
                                el.set("id", neu)
                                aus.write(ET.tostring(el, encoding="utf-8", xml_declaration=False))
                        elif el.get("channel") in hier:
                            el.set("channel", hier[el.get("channel")])
                            aus.write(ET.tostring(el, encoding="utf-8", xml_declaration=False))
                        wurzel.clear()
            except Exception as e:
                meldungen.append(f"EPG nicht geladen: {url} ({e})")
        aus.write(b"</tv>\n")
    if gefunden:
        tmp.replace(HIER / "epg.xml.gz")
    else:
        tmp.unlink()
    return gefunden


def main():
    meldungen, eintraege = [], []
    for url in QUELLEN:
        try:
            eintraege += m3u_lesen(laden(url).decode("utf-8", "replace"))
        except Exception as e:
            meldungen.append(f"Quelle nicht geladen: {url} ({e})")

    sender = list(sender_lesen())
    # Kennung = feste Adresse(n): immer übernehmen, bei Ausfall die nächste Adresse
    kandidaten = [[("", u) for u in kennung.split()] if kennung.startswith("http") else
                  [(logo, u) for k, logo, u in eintraege if passt(kennung, k) and erlaubt(u, server)]
                  for _, _, kennung, server, _ in sender]
    urls = list({u for ks in kandidaten for _, u in ks})
    with ThreadPoolExecutor(16) as pool:
        ist_tot = dict(zip(urls, pool.map(tot, urls)))

    epg = epg_bauen({norm(n) for *_, namen in sender for n in namen}, meldungen)
    repo = os.environ.get("GITHUB_REPOSITORY", "BENUTZER/iptv")
    zweig = os.environ.get("GITHUB_REF_NAME", "main")
    zeilen = [f'#EXTM3U x-tvg-url="https://raw.githubusercontent.com/{repo}/{zweig}/epg.xml.gz"']
    anzahl = 0
    for (gruppe, name, kennung, _, namen), ks in zip(sender, kandidaten):
        treffer = next(((l, u) for l, u in ks if not ist_tot[u]), None)
        if not treffer and kennung.startswith("http"):
            treffer, kennung = ks[0], name
        if not treffer:
            meldungen.append(f"Ausgelassen (kein Stream): {name}")
            continue
        if kennung.startswith("http"):
            kennung = name
        epg_id = next((epg[norm(n)] for n in namen if norm(n) in epg), None)
        if epg and not epg_id:
            meldungen.append(f"Kein EPG gefunden: {name}")
        anzahl += 1
        logo = treffer[0] or next((l for l, _ in ks if l), "")
        zeilen += [f'#EXTINF:-1 tvg-id="{epg_id or kennung}" tvg-name="{name}" '
                   f'tvg-logo="{logo}" tvg-chno="{anzahl}" group-title="{gruppe}",{name}', treffer[1]]

    if anzahl < MINDESTENS:
        sys.exit(f"Nur {anzahl} Sender gefunden, alte Liste bleibt.\n" + "\n".join(meldungen))
    (HIER / "playlist.m3u").write_text("\n".join(zeilen) + "\n", "utf-8")
    jetzt = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    status = f"Aktualisiert: {jetzt}\nSender: {anzahl}\n" + "".join(m + "\n" for m in meldungen)
    (HIER / "status.txt").write_text(status, "utf-8")
    print(status)


if __name__ == "__main__":
    main()
