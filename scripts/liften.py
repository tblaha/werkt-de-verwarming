#!/usr/bin/env python3
"""Verwerkt liftmeldingen van bewoners en schrijft het resultaat naar de gist.

Draait elke 5 minuten als GitHub Action (.github/workflows/liften.yml):
  1. haalt nieuwe meldingen op van het ntfy-topic (de knoppen op index.html sturen ze daarheen),
  2. past de regels toe: DREMPEL meldingen "kapot" binnen VENSTER (4 uur) -> storing
     (vanaf de eerste van die meldingen); 1 melding "werkt" -> storing voorbij,
  3. schrijft naar de gist, in hetzelfde formaat als heating/internet:
       <lift>-jjjj-mm-dd.json  {"outage_minutes": n}   minuten storing op die dag (Europe/Amsterdam)
       <lift>-status.json      {"working": true, "updated": ..., "reports": [...], ...}

Een melding is een ntfy-bericht met tekst "<lift> <status>", bv. "lift1 kapot".
Nodig: omgevingsvariabelen NTFY_TOPIC en GIST_TOKEN (classic token met scope 'gist').
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

TOPIC = os.environ.get("NTFY_TOPIC", "")
NTFY = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
GIST_ID = os.environ.get("GIST_ID", "9a352e8456518ecab4a31a475d8ccdbd")
GIST_API = os.environ.get("GIST_API", "https://api.github.com").rstrip("/")
TOKEN = os.environ.get("GIST_TOKEN", "")
TZ = ZoneInfo("Europe/Amsterdam")
LIFTS = ["lift1", "lift2", "dienstlift"]
DREMPEL = 3
VENSTER = 4 * 3600     # s: DREMPEL meldingen binnen dit venster = storing; oudere meldingen vervallen
BUNDEL = "all.json"    # alle gist-bestanden in één, door de website via de raw-URL gelezen (geen API-limiet)
ONTHOUD_IDS = 100      # laatst verwerkte ntfy-ids per lift (tegen dubbel tellen)


# ---- gist ------------------------------------------------------------------
def gist(method, body=None):
    req = urllib.request.Request(
        f"{GIST_API}/gists/{GIST_ID}", method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def lees_bestanden(g):
    """Inhoud van de lift-bestanden in de gist (afgekapte bestanden via raw_url)."""
    uit = {}
    for naam, f in g.get("files", {}).items():
        if not naam.split("-")[0] in LIFTS:
            continue
        txt = f.get("content")
        if f.get("truncated") or txt is None:
            with urllib.request.urlopen(f["raw_url"], timeout=30) as r:
                txt = r.read().decode()
        try:
            uit[naam] = json.loads(txt)
        except ValueError:
            pass
    return uit


def alle_inhoud(g):
    """Inhoud van alle gist-bestanden (behalve de bundel zelf) als {naam: tekst}."""
    uit = {}
    for naam, f in g.get("files", {}).items():
        if naam == BUNDEL:
            continue
        txt = f.get("content")
        if f.get("truncated") or txt is None:
            with urllib.request.urlopen(f["raw_url"], timeout=30) as r:
                txt = r.read().decode()
        uit[naam] = txt
    return uit


# ---- ntfy ------------------------------------------------------------------
def haal_berichten(vanaf):
    since = str(max(0, vanaf - 60)) if vanaf else "12h"   # kleine overlap; ids voorkomen dubbel tellen
    with urllib.request.urlopen(f"{NTFY}/{TOPIC}/json?poll=1&since={since}", timeout=30) as r:
        regels = r.read().decode("utf-8").splitlines()
    uit = []
    for regel in regels:
        try:
            m = json.loads(regel)
        except ValueError:
            continue
        if m.get("event") == "message":
            uit.append(m)
    uit.sort(key=lambda m: (m.get("time", 0), m.get("id", "")))
    return uit


# ---- tijd ------------------------------------------------------------------
def dag(t):
    return dt.datetime.fromtimestamp(t, TZ).date()


def per_dag(van, tot):
    """Minuten van [van, tot) per lokale dag: {date: minuten}."""
    uit, a = {}, van
    while a < tot:
        d = dag(a)
        eind = min(tot, int(dt.datetime.combine(d + dt.timedelta(days=1), dt.time(), TZ).timestamp()))
        uit[d] = uit.get(d, 0) + (eind - a) / 60
        a = eind
    return uit


# ---- verwerking ------------------------------------------------------------
class Liften:
    def __init__(self, bestanden):
        self.bestanden = bestanden          # huidige gist-inhoud
        self.schrijf = {}                   # naam -> inhoud (dict) die we wegschrijven
        self.status = {}
        for l in LIFTS:
            s = dict(bestanden.get(f"{l}-status.json") or {})
            s.setdefault("working", True)
            s.setdefault("updated", None)
            s.setdefault("reports", [])
            s.setdefault("outage_since", None)
            s.setdefault("outage_base_minutes", 0)
            s.setdefault("ntfy", {"until": 0, "ids": []})
            self.status[l] = s

    def dagminuten(self, l, d):
        naam = f"{l}-{d.isoformat()}.json"
        inh = self.schrijf.get(naam) or self.bestanden.get(naam) or {}
        return float(inh.get("outage_minutes", 0)) if isinstance(inh, dict) else float(inh or 0)

    def schrijf_storing(self, l, tot):
        """Dagbestanden voor de lopende storing van l, tot tijdstip tot."""
        s = self.status[l]
        van = s["outage_since"]
        for d, m in per_dag(van, max(tot, van + 1)).items():
            basis = s["outage_base_minutes"] if d == dag(van) else 0
            self.schrijf[f"{l}-{d.isoformat()}.json"] = {"outage_minutes": max(1, round(basis + m))}

    @staticmethod
    def vervallen(s, t):
        s["reports"] = [r for r in s["reports"] if t - r <= VENSTER]

    def melding(self, l, status, t):
        s = self.status[l]
        self.vervallen(s, t)
        if status == "kapot" and s["working"]:
            s["reports"].append(t)
            if len(s["reports"]) >= DREMPEL:
                van = s["reports"][0]
                s.update(working=False, reports=[], outage_since=van,
                         outage_base_minutes=round(self.dagminuten(l, dag(van))))
        elif status == "werkt":
            s["reports"] = []
            if not s["working"]:
                self.schrijf_storing(l, t)
                s.update(working=True, outage_since=None, outage_base_minutes=0)


def main():
    if not TOPIC or not TOKEN:
        sys.exit("NTFY_TOPIC en GIST_TOKEN zijn nodig")
    g = gist("GET")
    bestanden = lees_bestanden(g)
    inhoud = alle_inhoud(g)
    L = Liften(bestanden)
    voor = {l: json.dumps({k: v for k, v in s.items() if k != "updated"}, sort_keys=True)
            for l, s in L.status.items()}

    vanaf = min(s["ntfy"]["until"] for s in L.status.values())
    berichten = haal_berichten(vanaf)
    n = 0
    for m in berichten:
        delen = str(m.get("message", "")).strip().lower().split()
        if len(delen) != 2 or delen[0] not in LIFTS or delen[1] not in ("kapot", "werkt"):
            continue
        l, t = delen[0], int(m.get("time", 0))
        s = L.status[l]
        if m.get("id") in s["ntfy"]["ids"] or t < s["ntfy"]["until"] - 60:
            continue
        L.melding(l, delen[1], t)
        s["ntfy"]["until"] = max(s["ntfy"]["until"], t)
        s["ntfy"]["ids"] = (s["ntfy"]["ids"] + [m["id"]])[-ONTHOUD_IDS:]
        n += 1

    nu = int(time.time())
    for l, s in L.status.items():
        L.vervallen(s, nu)
        if not s["working"]:
            L.schrijf_storing(l, nu)        # lopende storing: dagbestanden bijwerken
        if (json.dumps({k: v for k, v in s.items() if k != "updated"}, sort_keys=True) != voor[l]
                or f"{l}-status.json" not in bestanden):
            s["updated"] = nu
            L.schrijf[f"{l}-status.json"] = s

    # alleen bestanden die echt anders zijn
    wijzig = {naam: {"content": json.dumps(inh, separators=(",", ":"))}
              for naam, inh in L.schrijf.items() if inh != bestanden.get(naam)}

    # bundel: alle bestanden (ook die Home Assistant zelf schrijft) + tijdstip; elke run opnieuw,
    # zodat de website aan 'bundled' ziet dat de Action nog draait
    for naam, w in wijzig.items():
        inhoud[naam] = w["content"]
    bundel = {"bundled": nu, "files": inhoud}
    wijzig[BUNDEL] = {"content": json.dumps(bundel, separators=(",", ":"), sort_keys=True)}
    gist("PATCH", {"files": wijzig})
    print(f"{n} melding(en) verwerkt, geschreven: {', '.join(sorted(wijzig))}")


if __name__ == "__main__":
    main()
