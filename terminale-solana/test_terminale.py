"""python -m unittest (nessuna rete)."""
import io
import json
import tempfile
import unittest
from pathlib import Path

import terminale as T

ORA = 1_800_000_000.0


def coppia(prezzo=1.0, liq=100_000, eta=3.0, mint="M", pair="P", **k):
    return {"chainId": "solana", "pairAddress": pair, "baseToken": {"address": mint, "symbol": "TST"},
            "priceUsd": str(prezzo), "liquidity": {"usd": liq}, "pairCreatedAt": (ORA - eta * 3600) * 1000,
            "volume": k.get("volume", {"h6": 30_000, "h1": 20_000, "m5": 1000}),
            "txns": {"h1": k.get("tx", {"buys": 200, "sells": 100})}}


def rapporto(**k):
    d = {"token": {"mintAuthority": None, "freezeAuthority": None}, "transferFee": {"pct": 0},
         "token_extensions": {"transferFeeConfig": None}, "risks": [], "rugged": False,
         "markets": [{"pubkey": "P", "lp": {"lpLockedPct": 100}}],
         "knownAccounts": {"POOL": {"type": "AMM"}},
         "topHolders": [{"owner": "POOL", "address": "x", "pct": 60}, {"owner": "A", "address": "y", "pct": 5}]}
    d.update(k)
    return d


class ApiFinta:
    def __init__(self):
        self.lista, self.rug, self.giu = [coppia()], rapporto(), False

    def get(self, url):
        return [{"chainId": "solana", "tokenAddress": p["baseToken"]["address"]} for p in self.lista] \
            if "token-profiles/latest" in url else []

    def coppie_token(self, mint):
        return self.lista

    def coppie(self, ind):
        if self.giu:
            raise T.ErroreRete("giù")
        return {p["pairAddress"]: p for p in self.lista}

    def rugcheck(self, mint):
        if self.rug is None:
            raise T.ErroreRete("giù")
        return self.rug


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir, self.api = Path(d.name), ApiFinta()
        self.m = T.Motore(self.dir, self.api)

    def prezzo(self, p, liq=100_000, ora=ORA + 60):
        self.api.lista = [coppia(p, liq)]
        self.m.controlla_prezzi(ora)


class Trade(Base):
    def test_apre_con_2_per_cento_e_stop(self):
        self.m.scansiona(ORA)
        p, = self.m.stato["aperte"]
        self.assertAlmostEqual(p["speso"], 1.70)
        self.assertAlmostEqual(p["stop"], p["ingresso"] * 0.85)
        self.assertAlmostEqual(self.m.stato["cassa"], 83.30)
        self.assertGreater(p["ingresso"], 1.01)

    def test_stop_esce_al_prezzo_osservato(self):
        self.m.scansiona(ORA)
        self.prezzo(0.90)
        self.assertEqual(len(self.m.stato["aperte"]), 1)
        self.prezzo(0.40)
        c, = self.m.stato["chiusi"]
        self.assertEqual(c["uscita"], "stop")
        self.assertLess(c["pnl_pct"], -58)
        self.assertAlmostEqual(self.m.stato["cassa"], 85 + c["pnl"])

    def test_incasso_meta_poi_trailing(self):
        self.m.scansiona(ORA)
        q = self.m.stato["aperte"][0]["quantita"]
        self.prezzo(1.40)
        p, = self.m.stato["aperte"]
        self.assertTrue(p["meta_venduta"])
        self.assertAlmostEqual(p["quantita"], q / 2)
        self.prezzo(2.0)
        self.assertAlmostEqual(p["stop"], 1.7, places=3)
        self.prezzo(1.8)
        self.assertAlmostEqual(p["stop"], 1.7, places=3)
        self.prezzo(1.65)
        c, = self.m.stato["chiusi"]
        self.assertEqual(c["uscita"], "trailing stop")
        self.assertGreater(c["pnl"], 0)
        self.assertAlmostEqual(self.m.stato["cassa"], 85 + c["pnl"])

    def test_liquidita_ritirata_e_perdita_quasi_totale(self):
        self.m.scansiona(ORA)
        self.prezzo(1.0, liq=0.01)
        self.assertLess(self.m.stato["chiusi"][0]["pnl_pct"], -98)

    def test_pool_sparita_si_ma_rete_giu_no(self):
        self.m.scansiona(ORA)
        self.api.giu = True
        with self.assertRaises(T.ErroreRete):
            self.m.controlla_prezzi(ORA + 5000)
        self.assertEqual(len(self.m.stato["aperte"]), 1)
        self.api.giu, self.api.lista = False, []
        self.m.controlla_prezzi(ORA + 5000)
        self.assertEqual(len(self.m.stato["aperte"]), 1)
        self.m.controlla_prezzi(ORA + 5601)
        self.assertAlmostEqual(self.m.stato["chiusi"][0]["pnl_pct"], -100)

    def test_massimo_tre_posizioni_e_niente_rientri(self):
        self.api.lista = [coppia(mint=f"M{i}", pair=f"P{i}") for i in range(5)]
        self.api.rug = rapporto(markets=[{"pubkey": f"P{i}", "lp": {"lpLockedPct": 100}} for i in range(5)])
        self.m.scansiona(ORA)
        self.m.scansiona(ORA + 60)
        self.assertEqual(len(self.m.stato["aperte"]), 3)
        self.assertEqual(len({p["mint"] for p in self.m.stato["aperte"]}), 3)

    def test_riavvio(self):
        self.m.scansiona(ORA)
        m2 = T.Motore(self.dir, self.api)
        self.assertEqual(m2.stato["aperte"], self.m.stato["aperte"])


class Filtri(Base):
    def motivo(self):
        self.m.scansiona(ORA)
        self.assertEqual(self.m.stato["aperte"], [])
        return next(iter(self.m.scarti.values()))["categoria"]

    def test_volumi(self):
        for atteso, c in [("liquidità bassa", coppia(liq=50_000)),
                          ("troppo nuovo", coppia(eta=0.1)),
                          ("volume in calo", coppia(volume={"h6": 90_000, "h1": 10_000, "m5": 1})),
                          ("più venditori", coppia(tx={"buys": 5, "sells": 5}))]:
            with self.subTest(atteso):
                self.api.lista = [c]
                self.assertEqual(self.motivo(), atteso)

    def test_token_vecchio_ignorato(self):
        self.api.lista = [coppia(eta=7)]
        self.m.scansiona(ORA)
        self.assertEqual((self.m.stato["aperte"], self.m.scarti), ([], {}))

    def test_antitruffa(self):
        casi = [
            ("non verificabile", None),
            ("non verificabile", rapporto(markets=[])),
            ("non verificabile", rapporto(topHolders=None)),
            ("liquidità non bloccata", rapporto(markets=[{"pubkey": "P", "lp": {"lpLockedPct": 0}}])),
            ("si possono creare token", rapporto(token={"mintAuthority": "X", "freezeAuthority": None})),
            ("wallet congelabili", rapporto(token={"mintAuthority": None, "freezeAuthority": "X"})),
            ("tassa di vendita", rapporto(transferFee={"pct": 5})),
            ("tassa di vendita", rapporto(token_extensions={"transferFeeConfig": {"authority": "X"}})),
            ("pochi portafogli", rapporto(topHolders=[{"owner": "A", "address": "y", "pct": 25}])),
            ("pochi portafogli", rapporto(topHolders=[{"owner": f"A{i}", "address": "y", "pct": 6} for i in range(10)])),
        ]
        for atteso, d in casi:
            with self.subTest(atteso):
                self.api.rug = d
                self.m.antitruffa.cache.clear()
                self.assertEqual(self.motivo(), atteso)

    def test_scarto_contato_una_volta(self):
        self.api.lista = [coppia(liq=1)]
        self.m.scansiona(ORA)
        self.m.scansiona(ORA + 60)
        self.assertEqual(self.m.stato["conteggio_scarti"], {"Volumi: liquidità bassa": 1})


class Revisione(Base):
    def riempi(self):
        ind = {"liquidita": 60_000, "crescita_volume": 2, "rapporto_acquisti": 2,
               "lp_bloccata": 100, "top10": 20, "eta_ore": 2}
        for i in range(20):
            self.api.lista = [coppia(mint=f"M{i}", pair="P")]
            self.m.scansiona(ORA)
            p, = self.m.stato["aperte"]
            p["indicatori"] = {**ind, "liquidita": 60_000 if i < 10 else 200_000}
            if i >= 10:
                self.prezzo(2.0)
                self.prezzo(1.5)
            else:
                self.prezzo(0.5)
        return self.m.stato["revisione"]["proposta"]

    def test_applica_solo_con_si(self):
        p = self.riempi()
        self.assertEqual(p["regola"], "liquidita_min")
        self.assertEqual(self.m.regole["liquidita_min"], 50_000)
        self.m.rispondi(False)
        self.assertEqual(self.m.regole["liquidita_min"], 50_000)
        self.m.rispondi(True)   # già rifiutata: non deve più avere effetto
        self.assertEqual(self.m.regole["liquidita_min"], 50_000)

    def test_si(self):
        p = self.riempi()
        self.m.rispondi(True)
        self.assertEqual(json.loads((self.dir / "regole.json").read_text())["liquidita_min"], p["a"])
        schermo = io.StringIO()
        T.Console(file=schermo, width=120).print(T.dashboard(self.m))
        self.assertIn("applicata", schermo.getvalue())

    def test_stop_non_disattivabile(self):
        for v in (0, 100, None, "15"):
            with self.assertRaises(ValueError):
                T.valida_regole({"stop_pct": v})


if __name__ == "__main__":
    unittest.main()
