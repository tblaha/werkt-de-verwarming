#!/usr/bin/env python3
"""Verwerkt meldingen van bewoners over liften, wasmachines en drogers en schrijft het resultaat naar de gist.

Draait elke 5 minuten als GitHub Action (.github/workflows/liften.yml):
  1. haalt nieuwe meldingen op uit de Google Sheet achter het Google Form "balpol3 meldingen"
     (de knoppen op index.html vullen dat formulier op de achtergrond in),
  2. past de regels toe: DREMPEL meldingen "kapot" binnen VENSTER (4 uur) -> storing
     (vanaf de eerste van die meldingen); 1 melding "werkt" -> storing voorbij,
  3. schrijft naar de gist, in hetzelfde formaat als heating/internet:
       <lift>-jjjj-mm-dd.json  {"outage_minutes": n, "maintenance_minutes": m}
                               minuten storing / onderhoud op die dag (Europe/Amsterdam)
       <lift>-status.json      {"working": true, "maintenance": false, "updated": ..., "reports": [...], ...}

Onderhoud zet de beheerder aan en uit op twee manieren:
  - met de verborgen beheerknoppen op de site (www.balpol3.eu/#beheer=<geheime sleutel>); die vullen
    het formulier in met status "onderhoud" of "klaar" en de sleutel; die telt alleen als hij gelijk
    is aan het repo-secret BEHEER_SLEUTEL (of het oudere NTFY_ADMIN_TOPIC),
  - of door in de gist "maintenance": true / false te zetten in <lift>-status.json.
Vanaf dat moment telt de lift niet als storing: een lopende storing wordt afgesloten, meldingen
"kapot" worden genegeerd, en ONDERHOUD_KLAAR meldingen "werkt" van bewoners beëindigen het onderhoud.
Onderhoudstijd telt niet mee in de betrouwbaarheid.

Een melding is een rij in de sheet: Timestamp, Apparaat (bv. "lift1"), Sleutel, Status ("kapot"/"werkt").
Nodig: MELDINGEN_CSV_URL (CSV-link van de sheet; geheim, want de beheersleutel staat in de rijen)
en GIST_TOKEN (classic token met scope 'gist'). Optioneel: BEHEER_SLEUTEL.

Tot 17-12-2026 kwamen meldingen via ntfy.sh; ntfy.sh weigert sindsdien berichten die een browser
vanaf een andere website stuurt.
"""
import csv
import datetime as dt
import io
import json
import os
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

CSV_URL = os.environ.get("MELDINGEN_CSV_URL", "")
# geheime beheersleutel; leeg = geen beheerknoppen. NTFY_ADMIN_TOPIC is de oude naam van hetzelfde secret.
SLEUTEL = os.environ.get("BEHEER_SLEUTEL") or os.environ.get("NTFY_ADMIN_TOPIC") or ""
GIST_ID = os.environ.get("GIST_ID", "9a352e8456518ecab4a31a475d8ccdbd")
GIST_API = os.environ.get("GIST_API", "https://api.github.com").rstrip("/")
TOKEN = os.environ.get("GIST_TOKEN", "")
TZ = ZoneInfo("Europe/Amsterdam")
# Alle apparaten met meldknoppen (zelfde ids als GROEPEN in index.html): liften, wasmachines, drogers
LIFTS = (["lift1", "lift2", "dienstlift"]
         + [f"wasmachine{i}" for i in range(1, 5)]
         + [f"droger{i}" for i in range(1, 4)])
DREMPEL = 3
ONDERHOUD_KLAAR = 2    # meldingen "werkt" van bewoners die onderhoud beëindigen
VENSTER = 4 * 3600     # s: DREMPEL meldingen binnen dit venster = storing; oudere meldingen vervallen
BUNDEL = "all.json"    # alle gist-bestanden in één, door de website via de raw-URL gelezen (geen API-limiet)
ONTHOUD_IDS = 100      # laatst verwerkte rijen per apparaat (tegen dubbel tellen)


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


# ---- meldingen uit de sheet ------------------------------------------------
def lees_tijd(tekst):
    """Tijdstempel van Google Forms ("18/12/2026 03:32:54", tijdzone van de sheet = Amsterdam)."""
    for f in ("%d/%m/%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return int(dt.datetime.strptime(tekst.strip(), f).replace(tzinfo=TZ).timestamp())
        except ValueError:
            pass
    return None


def haal_meldingen():
    """Alle rijen van de sheet als (tijd, sleutel-voor-dubbel, apparaat, status, beheersleutel), oud -> nieuw."""
    with urllib.request.urlopen(CSV_URL, timeout=30) as r:
        tekst = r.read().decode("utf-8-sig")
    uit = []
    for rij in csv.DictReader(io.StringIO(tekst)):
        rij = {(k or "").strip().lower(): (v or "").strip() for k, v in rij.items()}
        t = lees_tijd(rij.get("timestamp") or rij.get("tijdstempel") or "")
        if t is None:
            continue
        apparaat, status, sleutel = rij.get("apparaat", "").lower(), rij.get("status", "").lower(), rij.get("sleutel", "")
        uit.append((t, f"{t}|{apparaat}|{status}", apparaat, status, sleutel))
    uit.sort(key=lambda m: m[0])
    return uit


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
            s.setdefault("maintenance", False)
            s.setdefault("maintenance_since", None)
            s.setdefault("maintenance_base_minutes", 0)
            s.setdefault("sheet", {"until": 0, "ids": []})   # tot waar de sheet verwerkt is
            self.status[l] = s

    def dagbestand(self, l, d):
        """Huidige inhoud van het dagbestand als dict (ook oude bestanden met alleen een getal)."""
        naam = f"{l}-{d.isoformat()}.json"
        inh = self.schrijf.get(naam, self.bestanden.get(naam))
        if isinstance(inh, dict):
            return dict(inh)
        return {"outage_minutes": float(inh)} if inh else {}

    def dagminuten(self, l, d, veld="outage_minutes"):
        return float(self.dagbestand(l, d).get(veld, 0) or 0)

    def schrijf_periode(self, l, van, tot, basis, veld):
        """Minuten van [van, tot) in veld van de dagbestanden van l; basis = al aanwezig op de eerste dag."""
        for d, m in per_dag(van, max(tot, van + 1)).items():
            inh = self.dagbestand(l, d)
            inh[veld] = max(1, round((basis if d == dag(van) else 0) + m))
            self.schrijf[f"{l}-{d.isoformat()}.json"] = inh

    def schrijf_storing(self, l, tot):
        """Dagbestanden voor de lopende storing van l, tot tijdstip tot."""
        s = self.status[l]
        self.schrijf_periode(l, s["outage_since"], tot, s["outage_base_minutes"], "outage_minutes")

    def schrijf_onderhoud(self, l, tot):
        s = self.status[l]
        self.schrijf_periode(l, s["maintenance_since"], tot, s["maintenance_base_minutes"], "maintenance_minutes")

    def start_onderhoud(self, l, t):
        """Onderhoud begint nu; een lopende storing telt alleen tot nu."""
        s = self.status[l]
        if not s["working"] and s["outage_since"] is not None:
            self.schrijf_storing(l, t)
        s.update(working=True, reports=[], outage_since=None, outage_base_minutes=0,
                 maintenance=True, maintenance_since=t,
                 maintenance_base_minutes=round(self.dagminuten(l, dag(t), "maintenance_minutes")))

    def stop_onderhoud(self, l, t):
        s = self.status[l]
        if s["maintenance_since"] is not None:
            self.schrijf_onderhoud(l, t)
        s.update(working=True, reports=[], maintenance=False, maintenance_since=None, maintenance_base_minutes=0)

    @staticmethod
    def vervallen(s, t):
        s["reports"] = [r for r in s["reports"] if t - r <= VENSTER]

    def melding(self, l, status, t):
        s = self.status[l]
        self.vervallen(s, t)
        if s["maintenance"]:
            # tijdens onderhoud: "kapot" negeren; ONDERHOUD_KLAAR meldingen "werkt" (na de start) beëindigen het
            if status == "werkt" and t >= (s["maintenance_since"] or 0):
                s["reports"].append(t)
                if len(s["reports"]) >= ONDERHOUD_KLAAR:
                    self.stop_onderhoud(l, t)
            return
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
    if not TOKEN:
        sys.exit("GIST_TOKEN is nodig")
    if not CSV_URL:
        print("::warning::MELDINGEN_CSV_URL ontbreekt: nieuwe meldingen worden niet gelezen")
    g = gist("GET")
    bestanden = lees_bestanden(g)
    inhoud = alle_inhoud(g)
    L = Liften(bestanden)
    voor = {l: json.dumps({k: v for k, v in s.items() if k != "updated"}, sort_keys=True)
            for l, s in L.status.items()}

    # onderhoud aan/uit gezet door de beheerder in de gist
    nu = int(time.time())
    for l, s in L.status.items():
        if s["maintenance"] and s["maintenance_since"] is None:
            L.start_onderhoud(l, nu)
        elif not s["maintenance"] and s["maintenance_since"] is not None:
            s["maintenance"] = True      # zodat stop_onderhoud de minuten afsluit
            L.stop_onderhoud(l, nu)

    # meldingen van bewoners ("kapot"/"werkt") en van de beheerder ("onderhoud"/"klaar" + sleutel)
    n = 0
    for t, rij_id, l, status, sleutel in (haal_meldingen() if CSV_URL else []):
        if l not in LIFTS:
            continue
        beheer = status in ("onderhoud", "klaar")
        if beheer and not (SLEUTEL and sleutel == SLEUTEL):
            continue                      # beheeractie zonder (juiste) sleutel: negeren
        if not beheer and status not in ("kapot", "werkt"):
            continue
        s = L.status[l]
        if t < s["sheet"]["until"] or (t == s["sheet"]["until"] and rij_id in s["sheet"]["ids"]):
            continue                      # al verwerkt
        if status == "onderhoud":
            if not s["maintenance"]:
                L.start_onderhoud(l, t)
        elif status == "klaar":
            if s["maintenance"]:
                L.stop_onderhoud(l, t)
        else:
            L.melding(l, status, t)
        if t > s["sheet"]["until"]:
            s["sheet"] = {"until": t, "ids": []}
        s["sheet"]["ids"] = (s["sheet"]["ids"] + [rij_id])[-ONTHOUD_IDS:]
        n += 1

    nu = int(time.time())
    for l, s in L.status.items():
        L.vervallen(s, nu)
        if s["maintenance"]:
            L.schrijf_onderhoud(l, nu)      # lopend onderhoud: dagbestanden bijwerken
        elif not s["working"]:
            L.schrijf_storing(l, nu)        # lopende storing: dagbestanden bijwerken
        if (json.dumps({k: v for k, v in s.items() if k != "updated"}, sort_keys=True) != voor[l]
                or f"{l}-status.json" not in bestanden):
            s["updated"] = nu
            L.schrijf[f"{l}-status.json"] = s

    # alleen bestanden die echt anders zijn
    wijzig = {naam: {"content": json.dumps(inh, separators=(",", ":"))}
              for naam, inh in L.schrijf.items() if inh != bestanden.get(naam)}

    # bundel: alle bestanden + tijdstip; elke run opnieuw,
    # zodat de website aan 'bundled' ziet dat de Action nog draait
    for naam, w in wijzig.items():
        inhoud[naam] = w["content"]
    bundel = {"bundled": nu, "files": inhoud}
    wijzig[BUNDEL] = {"content": json.dumps(bundel, separators=(",", ":"), sort_keys=True)}
    gist("PATCH", {"files": wijzig})
    print(f"{n} melding(en) verwerkt, geschreven: {', '.join(sorted(wijzig))}")


if __name__ == "__main__":
    main()
