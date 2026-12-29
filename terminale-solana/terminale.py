#!/usr/bin/env python3
"""Terminale di PAPER TRADING sui token Solana appena lanciati, con 8 agenti.

Soldi finti: il programma legge soltanto dati pubblici (DexScreener, RugCheck).
Non contiene codice per firmare o inviare transazioni e non chiede chiavi.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import statistics
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import requests
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

CATENA = "solana"
DEX = "https://api.dexscreener.com"
RUG = "https://api.rugcheck.xyz/v1"

# Valori iniziali. Al primo avvio finiscono in dati/regole.json: si modificano lì.
REGOLE = {
    "conto_iniziale": 85.0,
    # 1 Scout
    "eta_max_ore": 6.0,
    "scansione_ogni_sec": 60,
    # 2 Volumi
    "liquidita_min": 50_000.0,
    "crescita_volume_min": 1.0,
    "rapporto_acquisti_min": 1.0,
    # 3 Antitruffa
    "lp_bloccata_min_pct": 90.0,
    "top10_max_pct": 50.0,
    "singolo_max_pct": 20.0,
    # 4 Dimensione
    "rischio_pct": 2.0,
    "max_posizioni": 3,
    # 5 Esecutore
    "slippage_pct": 1.0,
    "commissione_pct": 1.0,
    "costo_rete_usd": 0.01,
    # 6 Stop
    "stop_pct": 15.0,
    "controllo_prezzi_sec": 10,
    # 7 Incasso
    "incasso_pct": 30.0,
    "trailing_pct": 15.0,
    # 8 Diario
    "revisione_ogni": 20,
}
# (minimo, massimo) ammessi: lo stop, per esempio, non si può disattivare.
LIMITI = {
    "conto_iniziale": (1, 1e9), "eta_max_ore": (0.25, 24), "scansione_ogni_sec": (30, 3600),
    "liquidita_min": (0, 1e9), "crescita_volume_min": (0, 100), "rapporto_acquisti_min": (0, 100),
    "lp_bloccata_min_pct": (0, 100), "top10_max_pct": (1, 100), "singolo_max_pct": (1, 100),
    "rischio_pct": (0.1, 100), "max_posizioni": (1, 50), "slippage_pct": (0, 50),
    "commissione_pct": (0, 50), "costo_rete_usd": (0, 10), "stop_pct": (1, 90),
    "controllo_prezzi_sec": (5, 300), "incasso_pct": (1, 10_000), "trailing_pct": (1, 90),
    "revisione_ogni": (5, 1000),
}
ETA_MIN_ORE = 0.25          # sotto i 15 minuti non c'è storico per dire se il volume cresce
POOL_SPARITA_SEC = 600      # pool assente per 10 minuti di risposte valide: perdita totale
CACHE_RUGCHECK_SEC = 300


def numero(x, default=0.0) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def pulisci(s, n=14) -> str:
    """I nomi dei token li scrive chiunque: via caratteri di controllo e formule Excel."""
    s = "".join(c for c in str(s or "") if c.isprintable()).strip().lstrip("=+-@")
    return s[:n] or "?"


def valida_regole(r: dict) -> dict:
    ignote = set(r) - set(REGOLE)
    if ignote:
        raise ValueError(f"regole sconosciute: {', '.join(sorted(ignote))}")
    r = {**REGOLE, **r}
    for k, v in r.items():
        lo, hi = LIMITI[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
            raise ValueError(f"{k} = {v!r}: deve essere un numero tra {lo} e {hi}")
    r["max_posizioni"], r["revisione_ogni"] = int(r["max_posizioni"]), int(r["revisione_ogni"])
    return r


class ErroreRete(Exception):
    pass


class Api:
    """Solo richieste GET a endpoint pubblici."""

    def __init__(self):
        self.locale = threading.local()

    def get(self, url):
        if not hasattr(self.locale, "s"):
            self.locale.s = requests.Session()
            self.locale.s.headers["User-Agent"] = "paper-trading-terminal/1.0"
        try:
            r = self.locale.s.get(url, timeout=10)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            codice = getattr(getattr(e, "response", None), "status_code", None)
            raise ErroreRete(f"{url.split('/')[2]}: {codice or type(e).__name__}") from e

    def coppie_token(self, mint: list[str]) -> list[dict]:
        fuori = []
        for i in range(0, len(mint), 30):
            fuori += self.get(f"{DEX}/tokens/v1/{CATENA}/{','.join(mint[i:i + 30])}") or []
        return fuori

    def coppie(self, indirizzi: list[str]) -> dict[str, dict]:
        fuori = {}
        for i in range(0, len(indirizzi), 30):
            d = self.get(f"{DEX}/latest/dex/pairs/{CATENA}/{','.join(indirizzi[i:i + 30])}")
            if not isinstance(d, dict) or "pairs" not in d:
                raise ErroreRete("dexscreener: risposta inattesa")
            fuori.update({p["pairAddress"]: p for p in d["pairs"] or []})
        return fuori

    def rugcheck(self, mint: str) -> dict:
        return self.get(f"{RUG}/tokens/{mint}/report")


# ───────────────────────────── gli 8 agenti ─────────────────────────────

class Scout:
    """1. Trova i token recenti. DexScreener non ha un elenco completo dei nuovi
    lanci: si uniscono i suoi feed pubblici e si ricorda ciò che si è già visto."""

    FEED = ("/token-profiles/latest/v1", "/token-profiles/recent-updates/v1",
            "/token-boosts/latest/v1", "/token-boosts/top/v1",
            "/community-takeovers/latest/v1", "/ads/latest/v1")
    RICERCHE = ("pumpswap", "raydium", "meteora")

    def __init__(self, api):
        self.api, self.seguiti, self.vecchi = api, {}, set()

    def cerca(self, regole, ora) -> list[dict]:
        errori, trovati = [], set()
        for f in self.FEED:
            try:
                trovati |= {x["tokenAddress"] for x in self.api.get(DEX + f) or []
                            if x.get("chainId") == CATENA}
            except ErroreRete as e:
                errori.append(e)
        for q in self.RICERCHE:
            try:
                d = self.api.get(f"{DEX}/latest/dex/search?q={q}") or {}
                trovati |= {p["baseToken"]["address"] for p in d.get("pairs") or []
                            if p.get("chainId") == CATENA}
            except ErroreRete as e:
                errori.append(e)
        if len(errori) == len(self.FEED) + len(self.RICERCHE):
            raise errori[0]
        for m in trovati - self.vecchi:
            self.seguiti.setdefault(m, ora)

        per_token: dict[str, list] = {}
        for p in self.api.coppie_token(list(self.seguiti)):
            if p.get("pairCreatedAt"):
                per_token.setdefault(p["baseToken"]["address"], []).append(p)
        nuovi = []
        for m, visto in list(self.seguiti.items()):
            coppie = per_token.get(m)
            nascita = min(p["pairCreatedAt"] for p in coppie) / 1000 if coppie else visto
            eta = (ora - nascita) / 3600
            if eta > regole["eta_max_ore"]:
                del self.seguiti[m]
                self.vecchi.add(m)
            elif coppie:
                p = max(coppie, key=lambda p: numero((p.get("liquidity") or {}).get("usd")))
                nuovi.append({
                    "mint": m, "pair": p["pairAddress"], "simbolo": pulisci(p["baseToken"].get("symbol")),
                    "eta_ore": round(eta, 2), "coppia": p,
                    "eta_pool": (ora - p["pairCreatedAt"] / 1000) / 3600,
                })
        return nuovi


class Volumi:
    """2. Liquidità, volume in crescita, più acquisti che vendite."""

    @staticmethod
    def crescita(volume, eta) -> float:
        h1, h6, m5 = (numero(volume.get(k)) for k in ("h1", "h6", "m5"))
        if eta >= 1.25:     # ultima ora contro la media oraria delle ore precedenti
            recente, prima = h1, (h6 - h1) / (min(eta, 6) - 1)
        else:               # troppo giovane: ultimi 5 minuti contro la media dell'ora
            recente, prima = m5 * 12, h1 / min(eta, 1)
        if prima <= 0:
            return 99.0 if recente > 0 else 0.0
        return round(min(recente / prima, 99.0), 2)

    def controlla(self, t, r):
        p = t["coppia"]
        liq = t["liquidita"] = numero((p.get("liquidity") or {}).get("usd"))
        if liq <= r["liquidita_min"]:
            return "liquidità bassa", f"{liq:,.0f} $, serve più di {r['liquidita_min']:,.0f} $"
        if t["eta_pool"] < ETA_MIN_ORE:
            return "troppo nuovo", "meno di 15 minuti: non si può dire se il volume cresce"
        tx = (p.get("txns") or {}).get("h1") or {}
        acq, ven = numero(tx.get("buys")), numero(tx.get("sells"))
        t["rapporto_acquisti"] = round(acq / max(ven, 1), 2)
        t["crescita_volume"] = self.crescita(p.get("volume") or {}, t["eta_pool"])
        if t["crescita_volume"] <= r["crescita_volume_min"]:
            return "volume in calo", f"crescita {t['crescita_volume']}x"
        if t["rapporto_acquisti"] <= r["rapporto_acquisti_min"]:
            return "più venditori", f"{acq:.0f} acquisti e {ven:.0f} vendite in 1h"
        return None


class Antitruffa:
    """3. Se RugCheck non risponde il token si scarta: DexScreener da solo non
    dice se la liquidità è bloccata, quindi non si può considerare sicuro."""

    def __init__(self, api):
        self.api, self.cache = api, {}

    def controlla(self, t, r, ora):
        self.cache = {k: v for k, v in self.cache.items() if ora - v[0] < CACHE_RUGCHECK_SEC}
        if t["mint"] not in self.cache:
            try:
                self.cache[t["mint"]] = (ora, self.api.rugcheck(t["mint"]))
            except ErroreRete as e:
                return "non verificabile", f"RugCheck non disponibile ({e})"
        return self.giudica(t, self.cache[t["mint"]][1], r)

    @staticmethod
    def giudica(t, d, r):
        if not isinstance(d, dict) or not isinstance(d.get("token"), dict):
            return "non verificabile", "rapporto RugCheck incompleto"
        if d.get("rugged"):
            return "già truffa", "RugCheck lo segna come rug pull"
        if d["token"].get("mintAuthority") or d.get("mintAuthority"):
            return "si possono creare token", "mint authority ancora attiva"
        if d["token"].get("freezeAuthority") or d.get("freezeAuthority"):
            return "wallet congelabili", "freeze authority attiva: potresti non poter vendere"
        ext, tassa = d.get("token_extensions") or {}, d.get("transferFee") or {}
        if numero(tassa.get("pct")) > 0 or ext.get("transferFeeConfig"):
            return "tassa di vendita", f"tassa {numero(tassa.get('pct'))}%, attuale o attivabile"
        for k in ("nonTransferable", "permanentDelegate", "transferHook"):
            v = ext.get(k)
            if v and not (isinstance(v, dict) and not any(v.values())):
                return "token trappola", f"estensione {k} attiva"

        mercato = next((m for m in d.get("markets") or [] if m.get("pubkey") == t["pair"]), None)
        if not mercato or not mercato.get("lp"):
            return "non verificabile", "RugCheck non conosce ancora questa pool"
        t["lp_bloccata"] = round(numero(mercato["lp"].get("lpLockedPct")), 1)
        if t["lp_bloccata"] < r["lp_bloccata_min_pct"]:
            return "liquidità non bloccata", f"bloccata solo al {t['lp_bloccata']}%"

        if not d.get("topHolders"):
            return "non verificabile", "elenco dei portafogli non disponibile"
        noti = {k for k, v in (d.get("knownAccounts") or {}).items()
                if v.get("type") in ("AMM", "LOCKER")} | {t["pair"]}
        quote = Counter()
        for h in d["topHolders"]:
            if h.get("owner") not in noti and h.get("address") not in noti:
                quote[h.get("owner") or h.get("address")] += numero(h.get("pct"))
        primi = [v for _, v in quote.most_common(10)]
        t["top10"] = round(sum(primi), 1)
        if primi and primi[0] > r["singolo_max_pct"]:
            return "pochi portafogli", f"uno solo ha il {primi[0]:.1f}%"
        if t["top10"] > r["top10_max_pct"]:
            return "pochi portafogli", f"i primi 10 hanno il {t['top10']}%"
        gravi = [str(x.get("name")) for x in d.get("risks") or [] if x.get("level") == "danger"]
        if gravi:
            return "rischio grave", pulisci(", ".join(gravi), 60)
        return None


class Dimensione:
    """4. Percentuale massima del conto e numero massimo di posizioni."""

    def quanto(self, stato, r) -> float:
        if len(stato["aperte"]) >= r["max_posizioni"]:
            return 0.0
        return min(valore_conto(stato) * r["rischio_pct"] / 100, stato["cassa"])


class Esecutore:
    """5. Simula acquisti e vendite con slippage, commissioni e impatto sulla pool."""

    @staticmethod
    def prezzo_vendita(quantita, prezzo, liquidita) -> float:
        """Prezzo ottenibile davvero: se la liquidità sparisce, tende a zero."""
        lato = max(liquidita, 0) / 2
        valore = quantita * prezzo
        return prezzo * lato / (lato + valore) if lato + valore > 0 else 0.0

    def compra(self, t, prezzo, liquidita, spesa, r, ora):
        netto = spesa * (1 - r["commissione_pct"] / 100) - r["costo_rete_usd"]
        if netto <= 0 or prezzo <= 0 or liquidita <= 0:
            return None
        ingresso = prezzo * (1 + r["slippage_pct"] / 100) * (1 + netto / (liquidita / 2))
        return {
            "mint": t["mint"], "pair": t["pair"], "simbolo": t["simbolo"], "aperta": ora,
            "ingresso": ingresso, "quantita": netto / ingresso, "speso": spesa, "incassato": 0.0,
            "prezzo": prezzo, "liquidita": liquidita, "massimo": prezzo, "meta_venduta": False,
            "motivo_ingresso": (f"liq {t['liquidita']:,.0f}$, volume {t['crescita_volume']}x, "
                                f"acq/vend {t['rapporto_acquisti']}, LP {t['lp_bloccata']}%, "
                                f"top10 {t['top10']}%"),
            "indicatori": {k: t[k] for k in INDICATORI},
        }

    def vendi(self, pos, quota, r) -> float:
        q = pos["quantita"] * quota
        lordo = q * self.prezzo_vendita(q, pos["prezzo"], pos["liquidita"]) * (1 - r["slippage_pct"] / 100)
        netto = max(lordo * (1 - r["commissione_pct"] / 100) - r["costo_rete_usd"], 0.0)
        pos["quantita"] -= q
        pos["incassato"] += netto
        return netto


class Stop:
    """6. Ogni posizione nasce con lo stop. Si esce al prezzo osservato, che in un
    crollo può essere molto peggiore del -15%: è così anche nella realtà."""

    def piazza(self, pos, r):
        pos["stop"] = pos["ingresso"] * (1 - r["stop_pct"] / 100)

    def scatta(self, pos, prezzo) -> bool:
        return prezzo <= pos["stop"]


class Incasso:
    """7. Metà al target, poi lo stop segue il massimo e non scende mai."""

    def target(self, pos, prezzo, r) -> bool:
        return not pos["meta_venduta"] and prezzo >= pos["ingresso"] * (1 + r["incasso_pct"] / 100)

    def segui(self, pos, r):
        if pos["meta_venduta"]:
            pos["stop"] = max(pos["stop"], pos["massimo"] * (1 - r["trailing_pct"] / 100))


# indicatore salvato all'ingresso -> (regola collegata, +1 se è un minimo / -1 se è un massimo)
INDICATORI = {
    "liquidita": ("liquidita_min", 1),
    "crescita_volume": ("crescita_volume_min", 1),
    "rapporto_acquisti": ("rapporto_acquisti_min", 1),
    "lp_bloccata": ("lp_bloccata_min_pct", 1),
    "top10": ("top10_max_pct", -1),
    "eta_ore": ("eta_max_ore", -1),
}


class Diario:
    """8. Scrive ogni trade e ogni N propone UNA correzione. Non applica niente da solo."""

    def revisione(self, trade: list[dict], r) -> dict:
        n, tot = len(trade), sum(t["pnl"] for t in trade)
        vinti = sum(t["pnl"] > 0 for t in trade)
        righe = [f"Ultimi {n} trade: {vinti} vinti, {n - vinti} persi, risultato {tot:+.2f} $"]
        per_uscita: dict[str, list] = {}
        for t in trade:
            per_uscita.setdefault(t["uscita"], []).append(t["pnl"])
        for nome, v in sorted(per_uscita.items(), key=lambda x: sum(x[1])):
            righe.append(f"Uscita '{nome}': {len(v)} trade, {sum(v):+.2f} $")

        candidati = []
        for ind, (regola, verso) in INDICATORI.items():
            valori = [t["indicatori"][ind] for t in trade]
            soglia = round(statistics.median(valori), 2)
            if (soglia - r[regola]) * verso <= 0:
                continue    # non sarebbe più severa di adesso
            tenuti = [t["pnl"] for t in trade if (t["indicatori"][ind] - soglia) * verso > 0]
            tolti = [t["pnl"] for t in trade if (t["indicatori"][ind] - soglia) * verso <= 0]
            if len(tenuti) < n * 0.3 or len(tolti) < n * 0.3:
                continue
            mt, ms = statistics.mean(tenuti), statistics.mean(tolti)
            esito = "ha funzionato" if mt > ms else "non ha aiutato"
            righe.append(f"Più severa su {regola} ({soglia:g}): {esito} "
                         f"({mt:+.2f} $ contro {ms:+.2f} $ a trade)")
            if ms < 0 and mt > ms:
                candidati.append((-sum(tolti), regola, soglia,
                                  f"i {len(tolti)} trade che avrebbe evitato valgono {sum(tolti):+.2f} $"))
        # Trade saliti almeno di metà strada verso il target e poi finiti in perdita.
        mancati = [t for t in trade if t["pnl"] < 0 and not t["meta_venduta"]
                   and t["massimo_pct"] >= r["incasso_pct"] / 2]
        nuovo = round(r["incasso_pct"] * 2 / 3, 1)
        if len(mancati) >= n * 0.25 and nuovo >= LIMITI["incasso_pct"][0]:
            candidati.append((-sum(t["pnl"] for t in mancati), "incasso_pct", nuovo,
                              f"{len(mancati)} trade erano saliti di almeno {r['incasso_pct'] / 2:g}% "
                              "prima di chiudere in perdita"))
        fuori = {"righe": righe, "proposta": None}
        if candidati:
            _, regola, valore, perche = max(candidati)
            fuori["proposta"] = {"regola": regola, "da": r[regola], "a": valore, "perche": perche}
        return fuori


# ───────────────────────────── motore ─────────────────────────────

def valore_posizione(p) -> float:
    return p["quantita"] * Esecutore.prezzo_vendita(p["quantita"], p["prezzo"], p["liquidita"])


def valore_conto(stato) -> float:
    return stato["cassa"] + sum(valore_posizione(p) for p in stato["aperte"])


def scrivi_json(percorso: Path, dati):
    tmp = percorso.with_suffix(".tmp")
    tmp.write_text(json.dumps(dati, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, percorso)


class Motore:
    def __init__(self, cartella: Path, api=None):
        self.api = api or Api()
        self.cartella = cartella
        cartella.mkdir(parents=True, exist_ok=True)
        self.f_regole, self.f_stato = cartella / "regole.json", cartella / "stato.json"
        if self.f_regole.exists():
            self.regole = valida_regole(json.loads(self.f_regole.read_text(encoding="utf-8")))
        else:
            self.regole = dict(REGOLE)
            scrivi_json(self.f_regole, self.regole)
        if self.f_stato.exists():
            self.stato = json.loads(self.f_stato.read_text(encoding="utf-8"))
            for p in self.stato["aperte"]:
                p.pop("assente_da", None)   # il tempo a terminale spento non conta
        else:
            c = self.regole["conto_iniziale"]
            self.stato = {"iniziale": c, "cassa": c, "aperte": [], "chiusi": [], "revisione": None,
                          "modifiche": [], "conteggio_scarti": {}, "ultimo_scarto": {}}
        self.lock = threading.RLock()
        self.fine = threading.Event()
        self.scarti: dict[str, dict] = {}
        self.messaggi = {"scansione": "in attesa", "prezzi": "in attesa"}
        self.scout, self.volumi, self.antitruffa = Scout(self.api), Volumi(), Antitruffa(self.api)
        self.dimensione, self.esecutore, self.stop = Dimensione(), Esecutore(), Stop()
        self.incasso, self.diario = Incasso(), Diario()

    def salva(self):
        scrivi_json(self.f_stato, self.stato)

    def _csv(self, nome, riga: dict):
        f = self.cartella / nome
        nuovo = not f.exists()
        try:
            with f.open("a", newline="", encoding="utf-8-sig" if nuovo else "utf-8") as h:
                w = csv.DictWriter(h, fieldnames=list(riga))
                if nuovo:
                    w.writeheader()
                w.writerow(riga)
        except OSError as e:    # es. file aperto in Excel: stato.json resta la copia completa
            self.messaggi["diario"] = f"{nome} non scritto: {e.strerror}"

    def scarta(self, t, agente, categoria, dettaglio, ora):
        with self.lock:
            self.scarti.pop(t["mint"], None)
            self.scarti[t["mint"]] = {"simbolo": t["simbolo"], "agente": agente, "ora": ora,
                                      "categoria": categoria, "dettaglio": dettaglio,
                                      "liquidita": t.get("liquidita", 0)}
            while len(self.scarti) > 200:
                del self.scarti[next(iter(self.scarti))]
            # Nel diario una riga solo quando il motivo cambia, non una al minuto.
            chiave = f"{agente}: {categoria}"
            ultimi = self.stato["ultimo_scarto"]
            if (ultimi.get(t["mint"]) or [None])[0] == chiave:
                return
            ultimi[t["mint"]] = [chiave, ora]
            for m in [m for m, v in ultimi.items() if ora - v[1] > 86400]:
                del ultimi[m]
            conti = self.stato["conteggio_scarti"]
            conti[chiave] = conti.get(chiave, 0) + 1
            self._csv("scarti.csv", {"ora": quando(ora), "token": t["simbolo"], "mint": t["mint"],
                                     "agente": agente, "motivo": categoria, "dettaglio": dettaglio})

    def scansiona(self, ora=None):
        ora = ora or time.time()
        r = dict(self.regole)
        trovati = self.scout.cerca(r, ora)
        promossi = []
        with self.lock:
            gia = {p["mint"] for p in self.stato["aperte"]} | {c["mint"] for c in self.stato["chiusi"]}
        for t in trovati:
            if t["mint"] in gia:
                continue
            no = self.volumi.controlla(t, r)
            if no:
                self.scarta(t, "Volumi", *no, ora)
                continue
            no = self.antitruffa.controlla(t, r, ora)
            if no:
                self.scarta(t, "Antitruffa", *no, ora)
                continue
            promossi.append(t)
        promossi.sort(key=lambda t: -t["crescita_volume"])
        aperti = sum(self.apri(t, r, ora) for t in promossi)
        with self.lock:
            self.messaggi["scansione"] = (f"{quando(ora)[11:]}: {len(trovati)} token recenti, "
                                          f"{len(promossi)} promossi, {aperti} aperti")
            self.salva()

    def apri(self, t, r, ora) -> bool:
        with self.lock:
            if self.dimensione.quanto(self.stato, r) <= 0:
                self.scarta(t, "Dimensione", "nessuno spazio", "posizioni al massimo o cassa finita", ora)
                return False
        # I controlli hanno richiesto tempo: si entra al prezzo di adesso.
        p = self.api.coppie([t["pair"]]).get(t["pair"])
        prezzo = numero((p or {}).get("priceUsd"))
        liq = numero(((p or {}).get("liquidity") or {}).get("usd"))
        if liq <= r["liquidita_min"]:
            self.scarta(t, "Esecutore", "liquidità scesa", f"{liq:,.0f} $ al momento dell'ingresso", ora)
            return False
        with self.lock:
            spesa = self.dimensione.quanto(self.stato, r)
            pos = self.esecutore.compra(t, prezzo, liq, spesa, r, ora) if spesa > 0 else None
            if not pos:
                self.scarta(t, "Esecutore", "ordine impossibile", "importo o prezzo non validi", ora)
                return False
            self.stop.piazza(pos, r)
            self.stato["cassa"] -= spesa
            self.stato["aperte"].append(pos)
            self.scarti.pop(t["mint"], None)
            self.salva()
            return True

    def controlla_prezzi(self, ora=None):
        ora = ora or time.time()
        with self.lock:
            indirizzi = [p["pair"] for p in self.stato["aperte"]]
        dati = self.api.coppie(indirizzi) if indirizzi else {}
        with self.lock:
            for pos in list(self.stato["aperte"]):
                if pos["pair"] in indirizzi:
                    self.aggiorna(pos, dati.get(pos["pair"]), ora)
            self.messaggi["prezzi"] = f"{quando(ora)[11:]}: {len(indirizzi)} posizioni controllate"
            if indirizzi:
                self.salva()

    def aggiorna(self, pos, coppia, ora):
        r = self.regole
        prezzo = numero((coppia or {}).get("priceUsd"))
        if prezzo <= 0:
            pos.setdefault("assente_da", ora)
            if ora - pos["assente_da"] >= POOL_SPARITA_SEC:
                pos["liquidita"] = 0.0
                self.chiudi(pos, "pool sparita", ora)
            return
        pos.pop("assente_da", None)
        pos["prezzo"] = prezzo
        liq = (coppia.get("liquidity") or {}).get("usd")
        if liq is not None:
            pos["liquidita"] = numero(liq)
        reale = self.esecutore.prezzo_vendita(pos["quantita"], prezzo, pos["liquidita"])
        if self.stop.scatta(pos, reale):
            self.chiudi(pos, "trailing stop" if pos["meta_venduta"] else "stop", ora)
            return
        pos["massimo"] = max(pos["massimo"], reale)
        if self.incasso.target(pos, reale, r):
            self.stato["cassa"] += self.esecutore.vendi(pos, 0.5, r)
            pos["meta_venduta"] = True
        self.incasso.segui(pos, r)

    def chiudi(self, pos, uscita, ora):
        prezzo = self.esecutore.prezzo_vendita(pos["quantita"], pos["prezzo"], pos["liquidita"])
        self.stato["cassa"] += self.esecutore.vendi(pos, 1.0, self.regole)
        self.stato["aperte"].remove(pos)
        pnl = pos["incassato"] - pos["speso"]
        t = {
            "simbolo": pos["simbolo"], "mint": pos["mint"], "aperta": pos["aperta"], "chiusa": ora,
            "motivo_ingresso": pos["motivo_ingresso"], "uscita": uscita,
            "motivo_uscita": f"{uscita}: prezzo {(prezzo / pos['ingresso'] - 1) * 100:+.1f}% dall'ingresso"
                             + (", metà già incassata" if pos["meta_venduta"] else ""),
            "ingresso": pos["ingresso"], "prezzo_uscita": prezzo, "speso": pos["speso"],
            "incassato": pos["incassato"], "pnl": pnl, "pnl_pct": pnl / pos["speso"] * 100,
            "massimo_pct": (pos["massimo"] / pos["ingresso"] - 1) * 100,
            "meta_venduta": pos["meta_venduta"], "indicatori": pos["indicatori"],
        }
        self.stato["chiusi"].append(t)
        self._csv("diario.csv", {
            "aperta": quando(t["aperta"]), "chiusa": quando(ora), "token": t["simbolo"], "mint": t["mint"],
            "speso": round(t["speso"], 4), "incassato": round(t["incassato"], 4), "pnl": round(pnl, 4),
            "pnl_pct": round(t["pnl_pct"], 2), "massimo_pct": round(t["massimo_pct"], 2),
            "motivo_ingresso": t["motivo_ingresso"], "motivo_uscita": t["motivo_uscita"]})
        n = self.regole["revisione_ogni"]
        if len(self.stato["chiusi"]) % n == 0:
            self.stato["revisione"] = self.diario.revisione(self.stato["chiusi"][-n:], self.regole)

    def rispondi(self, si: bool):
        """Unico punto in cui una regola cambia, e solo su risposta della persona."""
        with self.lock:
            rev = self.stato["revisione"]
            if not rev or not rev["proposta"]:
                return
            p = rev["proposta"]
            if si:
                nuove = valida_regole({**self.regole, p["regola"]: p["a"]})
                scrivi_json(self.f_regole, nuove)
                self.regole = nuove
            self.stato["modifiche"].append({**p, "ora": time.time(), "accettata": si})
            rev["proposta"] = None
            rev["righe"].append(f"Proposta {'applicata' if si else 'rifiutata'}: "
                                f"{p['regola']} {p['da']:g} → {p['a']:g}")
            self.salva()

    def ciclo(self, nome, funzione, regola_intervallo):
        while not self.fine.is_set():
            try:
                funzione()
            except ErroreRete as e:
                self.messaggi[nome] = f"rete non disponibile, riprovo ({e})"
            except Exception as e:  # un dato strano non deve mai fermare il controllo degli stop
                self.messaggi[nome] = f"errore {type(e).__name__}: {e}"
                with (self.cartella / "errori.log").open("a", encoding="utf-8") as h:
                    h.write(f"{quando(time.time())} {nome} {type(e).__name__}: {e}\n")
            self.fine.wait(self.regole[regola_intervallo])

    def avvia(self):
        for a in (("scansione", self.scansiona, "scansione_ogni_sec"),
                  ("prezzi", self.controlla_prezzi, "controllo_prezzi_sec")):
            threading.Thread(target=self.ciclo, args=a, daemon=True).start()

    def ferma(self):
        self.fine.set()
        with self.lock:
            self.salva()


# ───────────────────────────── dashboard ─────────────────────────────

def quando(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def soldi(x, segno=True) -> Text:
    return Text(f"{x:+.2f} $" if segno else f"{x:.2f} $", style="green" if x > 0 else "red" if x < 0 else "")


def tabella(titolo, *colonne) -> Table:
    t = Table(title=titolo, title_justify="left", title_style="bold", expand=True)
    for c in colonne:
        # Motivo e dettaglio tengono lo spazio libero; il resto non va a capo.
        largo = c in ("Motivo", "Dettaglio")
        t.add_column(c, no_wrap=not largo, ratio=1 if largo else None, overflow="fold" if largo else "ellipsis")
    return t


def dashboard(m: Motore, righe=6) -> Group:
    with m.lock:
        s, r = m.stato, m.regole
        conto = valore_conto(s)
        vinti = sum(c["pnl"] > 0 for c in s["chiusi"])
        n = len(s["chiusi"])
        testa = Text.assemble(
            ("Conto ", "bold"), (f"{conto:.2f} $", "bold cyan"), f"  (partenza {s['iniziale']:.2f} $, ",
            soldi(conto - s["iniziale"]), f")   Cassa {s['cassa']:.2f} $\n",
            f"Trade chiusi {n}   ", (f"vinti {vinti}", "green"), "   ", (f"persi {n - vinti}", "red"),
            f"   percentuale vinti {vinti / n * 100:.0f}%\n" if n else "\n",
            *[(f"{k}: {v}\n", "dim") for k, v in m.messaggi.items()])
        testa.rstrip()
        parti = [Panel(testa, title="PAPER TRADING · SOLDI FINTI", border_style="cyan")]

        t = tabella(f"Posizioni aperte ({len(s['aperte'])}/{r['max_posizioni']})",
                    "Token", "Ingresso", "Prezzo", "Var.", "Stop", "Valore", "Stato")
        for p in s["aperte"]:
            stato = "prezzo assente" if "assente_da" in p else "metà incassata" if p["meta_venduta"] else "aperta"
            var = (p["prezzo"] / p["ingresso"] - 1) * 100
            t.add_row(Text(p["simbolo"]), f"{p['ingresso']:.4g}", f"{p['prezzo']:.4g}",
                      Text(f"{var:+.1f}%", style="green" if var > 0 else "red"), f"{p['stop']:.4g}",
                      f"{valore_posizione(p):.2f} $", stato)
        parti.append(t)

        t = tabella("Ultimi trade chiusi", "Ora", "Token", "Risultato", "%", "Motivo")
        for c in s["chiusi"][-righe:][::-1]:
            t.add_row(quando(c["chiusa"])[5:16], Text(c["simbolo"]), soldi(c["pnl"]),
                      f"{c['pnl_pct']:+.1f}", Text(c["motivo_uscita"]))
        parti.append(t)

        t = tabella("Token scartati", "Token", "Agente", "Motivo", "Dettaglio")
        # Prima quelli arrivati più avanti nei controlli, poi i più liquidi.
        ordine = {"Volumi": 1, "Antitruffa": 0}
        for x in sorted(m.scarti.values(), key=lambda x: (ordine.get(x["agente"], 0), -x["liquidita"]))[:righe + 2]:
            t.add_row(Text(x["simbolo"]), x["agente"], x["categoria"], Text(x["dettaglio"]))
        parti.append(t)
        if s["conteggio_scarti"]:
            top = Counter(s["conteggio_scarti"]).most_common(6)
            parti.append(Text("Scarti finora · " + " · ".join(f"{k} {v}" for k, v in top), style="dim"))

        rev = s["revisione"]
        if rev:
            corpo = Text("\n".join(rev["righe"]))
            p = rev["proposta"]
            if p:
                corpo.append(f"\nPROPOSTA: {p['regola']} da {p['da']:g} a {p['a']:g}: {p['perche']}.\n"
                             "Pochi trade: può essere solo un caso. Premi S per applicarla, N per rifiutarla.",
                             style="bold yellow")
            parti.append(Panel(corpo, title="Diario: revisione", border_style="yellow"))
        else:
            parti.append(Text(f"Prossima revisione tra {r['revisione_ogni'] - n % r['revisione_ogni']} trade",
                              style="dim"))
        parti.append(Text("Q = esci (il conto resta salvato)", style="dim"))
    return Group(*parti)


@contextmanager
def tastiera():
    """Restituisce una funzione che legge un tasto senza bloccare (Windows, Mac, Linux)."""
    if not sys.stdin.isatty():
        yield lambda: ""
    elif os.name == "nt":
        import msvcrt
        yield lambda: msvcrt.getwch().lower() if msvcrt.kbhit() else ""
    else:
        import select
        import termios
        import tty
        fd = sys.stdin.fileno()
        prima = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        try:
            yield lambda: (os.read(fd, 1).decode(errors="ignore").lower()
                           if select.select([fd], [], [], 0)[0] else "")
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, prima)


def main():
    a = argparse.ArgumentParser(description="Paper trading sui nuovi token Solana (soldi finti)")
    a.add_argument("--dati", type=Path, default=Path(__file__).resolve().parent / "dati",
                   help="cartella di conto, regole e diario")
    a.add_argument("--una-volta", action="store_true", help="un solo giro, stampa la dashboard ed esce")
    o = a.parse_args()
    console = Console()
    try:
        m = Motore(o.dati)
    except (ValueError, KeyError) as e:
        sys.exit(f"File in {o.dati} non valido: {e}")
    if o.una_volta:
        try:
            m.controlla_prezzi()
            m.scansiona()
        except ErroreRete as e:
            sys.exit(f"Rete non disponibile: {e}")
        console.print(dashboard(m, 12))
        return
    m.avvia()
    try:
        with tastiera() as tasto, Live(dashboard(m), console=console, screen=True, auto_refresh=False) as live:
            while True:
                k = tasto()
                if k == "q":
                    break
                if k in ("s", "n"):
                    m.rispondi(k == "s")
                live.update(dashboard(m, max(3, (console.height - 28) // 2)), refresh=True)
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        m.ferma()
    console.print(f"Conto salvato in {o.dati}")


if __name__ == "__main__":
    main()
