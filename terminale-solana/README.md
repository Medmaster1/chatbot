# Terminale di paper trading · 8 agenti · nuovi token Solana

**Soldi finti.** Legge solo dati pubblici (DexScreener e RugCheck), non chiede chiavi e non contiene
codice per inviare ordini. Gli "agenti" sono 8 classi Python con regole fisse: non usano un modello AI
e non hanno costi.

## Farlo partire

1. Installa Python 3.10 o più recente da <https://www.python.org/downloads/>
   (su Windows spunta "Add Python to PATH").
2. Scarica il repository, apri un terminale ed entra nella cartella: `cd terminale-solana`
3. Crea l'ambiente e installa le due librerie:

   | Mac / Linux | Windows |
   |---|---|
   | `python3 -m venv .venv` | `py -m venv .venv` |
   | `.venv/bin/pip install -r requirements.txt` | `.venv\Scripts\pip install -r requirements.txt` |

4. Avvia:

   | Mac / Linux | Windows |
   |---|---|
   | `.venv/bin/python terminale.py` | `.venv\Scripts\python terminale.py` |

Tasti: **Q** esce, **S** / **N** accettano o rifiutano la correzione proposta dal Diario.
Il conto resta salvato e riprende al riavvio. Con `--una-volta` fa un solo giro ed esce.

Il computer deve restare acceso e sveglio: a terminale spento gli stop non vengono controllati.
Apri una sola finestra alla volta sulla stessa cartella dati.

## I file in `dati/`

| File | Contenuto |
|---|---|
| `regole.json` | Le regole. Modificale a terminale chiuso, **una alla volta** |
| `diario.csv` | Ogni trade chiuso, con motivo di ingresso e di uscita |
| `scarti.csv` | I token scartati: agente, motivo, dettaglio |
| `stato.json` | Conto e posizioni (non modificarlo) |

Per ricominciare da zero rinomina la cartella `dati`.

## Gli agenti

| Agente | Regola iniziale |
|---|---|
| Scout | Ogni 60 secondi, token con meno di 6 ore |
| Volumi | Liquidità sopra 50.000 $, volume in crescita, più acquisti che vendite in 1h |
| Antitruffa | LP bloccata almeno al 90%, nessuna tassa, mint e freeze disattivati, primi 10 wallet entro il 50%, uno solo entro il 20% |
| Dimensione | 2% del conto per trade, massimo 3 posizioni, mai due volte lo stesso token |
| Esecutore | Slippage 1%, commissione 1% più 0,01 $ a operazione, impatto sulla pool |
| Stop | -15% dall'ingresso, controllo ogni 10 secondi |
| Incasso | Metà a +30%, il resto con stop al 15% sotto il massimo |
| Diario | Ogni 20 trade una revisione e al più una proposta |

"Volume in crescita" confronta l'ultima ora con la media delle ore precedenti. Sotto 1h15 di vita
confronta gli ultimi 5 minuti con la media dell'ora; sotto i 15 minuti il token viene scartato.

## Limiti da conoscere

- **Lo Scout non vede tutto.** DexScreener non offre un elenco dei nuovi lanci: si usano profili, token
  promossi, annunci e ricerca. Molti di questi token hanno pagato per essere visibili.
- **Lo stop non garantisce -15%.** Si esce al prezzo osservato: in un crollo la perdita è maggiore, e se la
  liquidità viene ritirata è quasi totale. Se una pool sparisce per 10 minuti il trade vale zero.
- **Senza RugCheck non si compra.** DexScreener non dice se la liquidità è bloccata.
  Superare i controlli non vuol dire che un token sia sicuro.
- **Acquisti e vendite sono operazioni**, non persone diverse: i bot possono gonfiarli.
- **20 trade sono pochi.** Una correzione può sembrare buona per puro caso.
- I risultati finti sono di solito migliori di quelli reali: niente ordini falliti o bot che passano davanti.

Test: `.venv/bin/python -m unittest`. Non è consulenza finanziaria.
