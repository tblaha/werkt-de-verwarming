#!/usr/bin/env python3
"""Verwerkt liftmeldingen van bewoners.

Draait elke 5 minuten als GitHub Action (.github/workflows/liften.yml):
  1. haalt nieuwe meldingen op van het ntfy-topic (meld.html stuurt ze daarheen),
  2. past de regels toe (DREMPEL meldingen "kapot" zonder pauze > VENSTER -> storing;
     1 melding "werkt" -> storing voorbij),
  3. schrijft liften.json in de repo. De website leest dat bestand.

Een melding is een ntfy-bericht met tekst "<lift> <status>", bv. "lift1 kapot".
Geen tokens of geheimen nodig: ntfy is openbaar, en de Action commit met GITHUB_TOKEN.
"""
import json
import os
import sys
import time
import urllib.request

TOPIC = os.environ.get("NTFY_TOPIC", "")
NTFY = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
BESTAND = os.environ.get("LIFTEN_BESTAND", "liften.json")
LIFTS = ["lift1", "lift2", "dienstlift"]
DREMPEL = 3
VENSTER = 30 * 60          # s: meldingen vervallen na zoveel stilte
ONTHOUD_IDS = 200          # laatst verwerkte ntfy-ids (tegen dubbel verwerken)


def leeg():
    return {
        "drempel": DREMPEL,
        "venster_min": VENSTER // 60,
        "updated": None,
        "liften": {l: {"werkt": True, "meldingen": []} for l in LIFTS},
        "storingen": [],               # {"lift", "van", "tot"} in Unix-seconden; tot = null: nog bezig
        "ntfy": {"tot": 0, "ids": []}, # waar we gebleven zijn
    }


def laad():
    try:
        with open(BESTAND, encoding="utf-8") as f:
            s = json.load(f)
    except FileNotFoundError:
        return leeg()
    basis = leeg()
    for k, v in basis.items():
        s.setdefault(k, v)
    for l in LIFTS:
        s["liften"].setdefault(l, {"werkt": True, "meldingen": []})
    return s


def haal_berichten(s):
    """Nieuwe berichten van ntfy, oud -> nieuw. ntfy bewaart berichten ~12 uur."""
    vanaf = s["ntfy"]["tot"]
    since = str(max(0, vanaf - 60)) if vanaf else "12h"   # kleine overlap; ids voorkomen dubbel tellen
    url = f"{NTFY}/{TOPIC}/json?poll=1&since={since}"
    with urllib.request.urlopen(url, timeout=30) as r:
        regels = r.read().decode("utf-8").splitlines()
    gezien = set(s["ntfy"]["ids"])
    uit = []
    for regel in regels:
        try:
            m = json.loads(regel)
        except ValueError:
            continue
        if m.get("event") == "message" and m.get("id") not in gezien:
            uit.append(m)
    uit.sort(key=lambda m: (m.get("time", 0), m.get("id", "")))
    return uit


def vervallen(L, t):
    if L["meldingen"] and t - L["meldingen"][-1] > VENSTER:
        L["meldingen"] = []


def verwerk(s, lift, status, t):
    L = s["liften"][lift]
    vervallen(L, t)
    if status == "kapot":
        if not L["werkt"]:
            return
        L["meldingen"].append(t)
        if len(L["meldingen"]) >= DREMPEL:
            # storing begint bij de eerste melding van de reeks
            s["storingen"].append({"lift": lift, "van": L["meldingen"][0], "tot": None})
            L["werkt"] = False
            L["meldingen"] = []
    elif status == "werkt":
        L["meldingen"] = []
        if not L["werkt"]:
            L["werkt"] = True
            for st in s["storingen"]:
                if st["lift"] == lift and st["tot"] is None:
                    st["tot"] = max(t, st["van"])


def main():
    if not TOPIC:
        sys.exit("NTFY_TOPIC ontbreekt")
    s = laad()
    voor = json.dumps({k: v for k, v in s.items() if k != "updated"}, sort_keys=True)

    berichten = haal_berichten(s)
    for m in berichten:
        delen = str(m.get("message", "")).strip().lower().split()
        t = int(m.get("time", 0))
        if len(delen) == 2 and delen[0] in LIFTS and delen[1] in ("kapot", "werkt"):
            verwerk(s, delen[0], delen[1], t)
        s["ntfy"]["tot"] = max(s["ntfy"]["tot"], t)
        s["ntfy"]["ids"] = (s["ntfy"]["ids"] + [m["id"]])[-ONTHOUD_IDS:]

    nu = int(time.time())
    for l in LIFTS:
        vervallen(s["liften"][l], nu)

    na = json.dumps({k: v for k, v in s.items() if k != "updated"}, sort_keys=True)
    if na == voor:
        print(f"{len(berichten)} bericht(en), geen wijziging")
        return
    s["updated"] = nu
    with open(BESTAND, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"{len(berichten)} bericht(en) verwerkt, {BESTAND} bijgewerkt")


if __name__ == "__main__":
    main()
