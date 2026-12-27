#!/usr/bin/env python3
"""Archivio della camera salumi: letture CSV, note, avvisi e diario giornaliero.

Chiamato da shell_command.salumi_log:
    salumi_log.py <modo> <cartella> <dati base64(JSON)>

modi:
    csv        aggiunge una riga a letture.csv (colonne = chiavi di dati)
    nota       aggiunge una nota a note.csv          dati: {testo}
    avviso     aggiunge un avviso ad avvisi.csv      dati: {titolo, messaggio}
    diario     scrive la voce di una fase in diario.md
               dati: {fase, da, a, temp_target, ur_target, inizio_ciclo}
    riepilogo  scrive il riepilogo finale in diario.md (ed esporta lo storico)
               dati: {da, a, esito, inizio_ciclo}
    esporta    aggiunge a storico.csv ogni singola lettura registrata dal
               recorder dall'ultima esportazione (dal 05/12/2026)
               dati: {} oppure {da, a} (timestamp) per riesportare un intervallo
    meteo      riscrive meteo.csv con le misure orarie delle stazioni ARPA
               (Crea 211, Vignale 175) dall'inizio del ciclo: ogni ora le
               ore mancate per i ritardi di ARPA si riempiono da sole (09/12)

Le statistiche del diario sono calcolate dallo storico di Home Assistant
(database del recorder, letto in sola lettura).

storico.csv (formato "lungo", una riga per lettura, senza medie):
    ora (locale, al secondo), ts (epoch), entita, valore
Il recorder registra un valore solo quando cambia: ogni riga vale fino alla
successiva della stessa entità. Gli attributi utili sono righe a parte
("fan.x:percentage"). Il recorder tiene 45 giorni: l'esportazione oraria
durante il ciclo mette i dati al sicuro per sempre.
"""
import base64
import csv
import json
import os
import re
import sqlite3
import sys
from datetime import datetime

BASE = "/share/salumi"
DB_PATHS = ("/config/home-assistant_v2.db", "/homeassistant/home-assistant_v2.db")

# Entità usate nel diario. Quelle che non esistono ancora (hardware non
# installato) compaiono come "non disponibile".
# Dal 07/11/2026 attuatori e consumi sono sulla Waveshare del quadro: un solo
# contatore per tutti gli attuatori, quindi l'energia è un totale.
TEMP = "sensor.cantina_camera_salumi_temperatura_camera"
UR = "sensor.cantina_camera_salumi_umidita_camera"
STUFA = "binary_sensor.salumi_stufa_accesa"
UMIDIFICATORE = "switch.salumi_umidificatore"
ASPIRATORE = "switch.cantina_camera_salumi_estrattore"
ENERGIA = "sensor.cantina_camera_salumi_energia_attuatori"
PESO = "sensor.salumi_peso"
TEMP_CUORE = "sensor.salumi_temperatura_cuore"

NON_VALIDI = ("unavailable", "unknown", "", None)


# Esportazione completa: entità scelte per prefisso, così entrano da sole
# anche i sensori futuri (cuore salame, ...). Fuori automazioni, script e
# diagnostica di rete.
ESPORTA_PREFISSI = (
    "sensor.cantina_camera_salumi_", "binary_sensor.cantina_camera_salumi_",
    "switch.cantina_camera_salumi_", "fan.cantina_camera_salumi_",
    "climate.cantina_camera_salumi_", "number.cantina_camera_salumi_",
    "sensor.salumi_", "binary_sensor.salumi_", "switch.salumi_", "humidifier.salumi_",
    "input_number.salumi_", "input_boolean.salumi_", "input_select.salumi_",
    "input_datetime.salumi_", "input_text.salumi_",
    "sensor.shelly_h_t_cantina_", "sensor.meteo_",
)
ESPORTA_ESCLUSI = ("segnale_wifi", "_ora_misura", "input_text.salumi_nota",
                   "input_text.salumi_proposta", "input_text.salumi_risposta")
# Attributi che contano per l'analisi (il valore principale non basta)
ESPORTA_ATTRIBUTI = {
    "fan.cantina_camera_salumi_ventole_ricircolo": ("percentage",),
    "climate.cantina_camera_salumi_stufa": ("temperature", "hvac_action"),
    "humidifier.salumi_umidita": ("humidity", "action"),
    "sensor.salumi_fase": ("step", "temp_target", "ur_target", "correzione_ur"),
}


# --- utilità ------------------------------------------------------------------
def secco(v):
    """Numero "secco": niente code da float32 (13.710000038147 -> 13.71)."""
    if isinstance(v, bool) or v is None:
        return "" if v is None else str(v).lower()
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return str(v)
        if not re.fullmatch(r"\s*-?\d+(\.\d*)?([eE]-?\d+)?\s*", str(v)):
            return str(v)
    if f != f or f in (float("inf"), float("-inf")):
        return ""
    s = f"{f:.3f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def num(x, dec=1):
    return f"{x:.{dec}f}".replace(".", ",")


def ora(ts, fmt="%d/%m %H:%M"):
    return datetime.fromtimestamp(ts).strftime(fmt)


def durata(sec):
    h, m = divmod(int(round(sec / 60)), 60)
    return f"{h} h {m:02d} min"


def leggi_righe(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


def aggiungi_riga(path, riga, intestazione=None):
    nuovo = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if nuovo and intestazione:
            w.writerow(intestazione)
        w.writerow(riga)


# --- storico ------------------------------------------------------------------
class Storico:
    def __init__(self):
        db = next((p for p in DB_PATHS if os.path.exists(p)), None)
        self.con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30) if db else None

    def serie(self, entity_id, t0, t1):
        """Lista di (inizio, fine, stato) che copre [t0, t1], o None se l'entità non ha storico."""
        if not self.con:
            return None
        r = self.con.execute(
            "SELECT metadata_id FROM states_meta WHERE entity_id = ?", (entity_id,)
        ).fetchone()
        if not r:
            return None
        mid = r[0]
        prima = self.con.execute(
            "SELECT state FROM states WHERE metadata_id = ? AND last_updated_ts <= ? "
            "ORDER BY last_updated_ts DESC LIMIT 1",
            (mid, t0),
        ).fetchone()
        righe = self.con.execute(
            "SELECT last_updated_ts, state FROM states WHERE metadata_id = ? "
            "AND last_updated_ts > ? AND last_updated_ts <= ? ORDER BY last_updated_ts",
            (mid, t0, t1),
        ).fetchall()
        punti = ([(t0, prima[0])] if prima else []) + list(righe)
        if not punti:
            return None
        return [
            (ts, punti[i + 1][0] if i + 1 < len(punti) else t1, stato)
            for i, (ts, stato) in enumerate(punti)
        ]

    def numerica(self, entity_id, t0, t1):
        """Media pesata nel tempo, minimo, massimo e tempo non disponibile."""
        s = self.serie(entity_id, t0, t1)
        if not s:
            return None
        somma = durata_valida = 0.0
        valori = []
        assente = 0.0
        for a, b, stato in s:
            try:
                v = float(stato)
            except (TypeError, ValueError):
                assente += b - a
                continue
            valori.append(v)
            somma += v * (b - a)
            durata_valida += b - a
        if not valori or durata_valida <= 0:
            return None
        return {
            "media": somma / durata_valida,
            "min": min(valori),
            "max": max(valori),
            "assente": assente,
        }

    def accensioni(self, entity_id, t0, t1):
        """Tempo acceso e numero di accensioni."""
        s = self.serie(entity_id, t0, t1)
        if not s:
            return None
        acceso = sum(b - a for a, b, stato in s if stato == "on")
        n = sum(
            1 for i, (_, _, stato) in enumerate(s)
            if stato == "on" and (i == 0 or s[i - 1][2] != "on") and s[i][0] > t0
        )
        return {"acceso": acceso, "n": n}

    def valore(self, entity_id, t):
        """Ultimo valore numerico valido fino all'istante t."""
        if not self.con:
            return None
        r = self.con.execute(
            "SELECT s.state FROM states s JOIN states_meta m ON s.metadata_id = m.metadata_id "
            "WHERE m.entity_id = ? AND s.last_updated_ts <= ? "
            "AND s.state NOT IN ('unavailable', 'unknown', '') "
            "ORDER BY s.last_updated_ts DESC LIMIT 1",
            (entity_id, t),
        ).fetchone()
        try:
            return float(r[0]) if r else None
        except ValueError:
            return None


# --- diario -------------------------------------------------------------------
def eventi(cartella, nome, t0, t1):
    out = []
    for riga in leggi_righe(os.path.join(cartella, nome))[1:]:
        try:
            ts = datetime.fromisoformat(riga[0]).timestamp()
        except (ValueError, IndexError):
            continue
        if t0 <= ts <= t1:
            out.append((ts, riga[1:]))
    return out


def energia(st, entity_id, t0, t1):
    a, b = st.valore(entity_id, t0), st.valore(entity_id, t1)
    return None if a is None or b is None else max(b - a, 0)


def righe_statistiche(st, cartella, t0, t1, inizio_ciclo):
    dur = max(t1 - t0, 1)
    out = []

    for nome, eid, unita in (("Temperatura", TEMP, "°C"), ("Umidità", UR, "%")):
        s = st.numerica(eid, t0, t1)
        if s:
            riga = (f"{nome + ':':<15}media {num(s['media'])} {unita} "
                    f"(min {num(s['min'])} – max {num(s['max'])})")
            if s["assente"] > 600:
                riga += f"  ⚠ sensore assente {durata(s['assente'])}"
        else:
            riga = f"{nome + ':':<15}non disponibile"
        out.append(riga)

    for nome, eid in (("Stufa", STUFA), ("Umidificatore", UMIDIFICATORE), ("Estrattore", ASPIRATORE)):
        a = st.accensioni(eid, t0, t1)
        if a is None:
            out.append(f"{nome + ':':<15}non disponibile")
            continue
        out.append(f"{nome + ':':<15}acceso {durata(a['acceso'])} "
                   f"({round(100 * a['acceso'] / dur)}% del tempo, {a['n']} accensioni)")
    kwh = energia(st, ENERGIA, t0, t1)
    out.append(f"{'Energia:':<15}" + (f"{num(kwh, 2)} kWh (tutti gli attuatori)" if kwh is not None else "non disponibile"))

    p0, p1 = st.valore(PESO, t0), st.valore(PESO, t1)
    if p0 is not None and p1 is not None:
        giorni = dur / 86400
        riga = f"{'Peso campione:':<15}{p0:.0f} g → {p1:.0f} g ({p1 - p0:+.0f} g"
        if p0 > 0:
            riga += f", {num(100 * (p1 - p0) / p0 / giorni)}% al giorno"
        pi = st.valore(PESO, inizio_ciclo + 600) if inizio_ciclo else None
        if pi:
            riga += f"; totale {num(100 * (p1 - pi) / pi)}%"
        out.append(riga + ")")
    else:
        out.append(f"{'Peso campione:':<15}non disponibile")

    c = st.numerica(TEMP_CUORE, t0, t1)
    out.append(f"{'Cuore salame:':<15}"
               + (f"media {num(c['media'])} °C (min {num(c['min'])} – max {num(c['max'])})"
                  if c else "non disponibile"))

    avvisi = eventi(cartella, "avvisi.csv", t0, t1)
    if avvisi:
        out.append(f"{'Avvisi:':<15}{len(avvisi)}")
        out += [f"{'':<15}[{ora(ts)}] {r[0]}" for ts, r in avvisi]
    else:
        out.append(f"{'Avvisi:':<15}nessuno")

    note = eventi(cartella, "note.csv", t0, t1)
    if note:
        out.append(f"{'Note:':<15}[{ora(note[0][0])}] \"{note[0][1][0]}\"")
        out += [f"{'':<15}[{ora(ts)}] \"{r[0]}\"" for ts, r in note[1:]]
    else:
        out.append(f"{'Note:':<15}nessuna")
    return out


def scrivi_diario(cartella, testo):
    path = os.path.join(cartella, "diario.md")
    nuovo = not os.path.exists(path)
    with open(path, "a", encoding="utf-8") as f:
        if nuovo:
            f.write(f"# Diario camera salumi – ciclo {os.path.basename(cartella)}\n\n")
        f.write(testo + "\n")


def voce(cartella, d):
    st = Storico()
    t0, t1 = float(d["da"]), float(d["a"])
    righe = [f"## {d['fase']} · {ora(t0)} → {ora(t1)} ({durata(t1 - t0)})", "", "```"]
    if d.get("temp_target") not in NON_VALIDI:
        ur = d.get("ur_target")
        righe.append(f"{'Obiettivo:':<15}{d['temp_target']} °C"
                     + (f" / {ur}% UR" if ur not in NON_VALIDI else " (umidificatore spento)"))
    righe += righe_statistiche(st, cartella, t0, t1, d.get("inizio_ciclo"))
    righe += ["```", ""]
    scrivi_diario(cartella, "\n".join(righe))


def riepilogo(cartella, d):
    st = Storico()
    t0, t1 = float(d["da"]), float(d["a"])
    righe = [f"## Riepilogo ciclo · {ora(t0)} → {ora(t1)} ({durata(t1 - t0)})", "",
             f"Esito: {d.get('esito', '')}", "",
             f"Carico: {d.get('carico') or 'non indicato'}", "", "```"]
    righe += righe_statistiche(st, cartella, t0, t1, d.get("inizio_ciclo"))
    righe += ["```", "", "Giudizio finale sul prodotto: ", ""]
    scrivi_diario(cartella, "\n".join(righe))


# --- esportazione completa ----------------------------------------------------
def inizio_da_nome(cartella):
    try:
        return datetime.strptime(os.path.basename(cartella), "%Y-%m-%d_%H%M").timestamp()
    except ValueError:
        return None


def esporta(cartella, d):
    """Aggiunge a storico.csv le letture del recorder in (da, a]."""
    st = Storico()
    if not st.con:
        sys.exit("database del recorder non trovato")
    segno = os.path.join(cartella, ".storico_fino")
    if d.get("da") not in NON_VALIDI:
        t0 = float(d["da"])
    elif os.path.exists(segno):
        t0 = float(open(segno).read().strip())
    else:
        # Prima esportazione: dall'apertura della cartella (anche il preriscaldo)
        t0 = (inizio_da_nome(cartella) or datetime.now().timestamp()) - 60
    # Gli ultimi secondi possono non essere ancora scritti dal recorder
    t1 = float(d["a"]) if d.get("a") not in NON_VALIDI else datetime.now().timestamp() - 30
    if t1 <= t0:
        return

    meta = [(mid, eid) for mid, eid in st.con.execute("SELECT metadata_id, entity_id FROM states_meta")
            if eid.startswith(ESPORTA_PREFISSI) and not any(x in eid for x in ESPORTA_ESCLUSI)]
    righe = []
    for mid, eid in meta:
        attributi = ESPORTA_ATTRIBUTI.get(eid, ())
        # Valore in vigore a t0, per non ripetere quello già esportato
        prima = st.con.execute(
            "SELECT s.state, a.shared_attrs FROM states s "
            "LEFT JOIN state_attributes a ON s.attributes_id = a.attributes_id "
            "WHERE s.metadata_id = ? AND s.last_updated_ts <= ? "
            "ORDER BY s.last_updated_ts DESC LIMIT 1", (mid, t0)).fetchone()
        ultimo = {}
        if prima:
            ultimo[eid] = prima[0]
            if attributi and prima[1]:
                attr = json.loads(prima[1])
                for k in attributi:
                    ultimo[f"{eid}:{k}"] = attr.get(k)
        for ts, stato, shared in st.con.execute(
                "SELECT s.last_updated_ts, s.state, a.shared_attrs FROM states s "
                "LEFT JOIN state_attributes a ON s.attributes_id = a.attributes_id "
                "WHERE s.metadata_id = ? AND s.last_updated_ts > ? AND s.last_updated_ts <= ? "
                "ORDER BY s.last_updated_ts", (mid, t0, t1)):
            valori = {eid: stato}
            if attributi:
                attr = json.loads(shared) if shared else {}
                for k in attributi:
                    valori[f"{eid}:{k}"] = attr.get(k)
            for nome, v in valori.items():
                if nome in ultimo and ultimo[nome] == v:
                    continue
                ultimo[nome] = v
                righe.append((ts, nome, v))

    righe.sort(key=lambda r: (r[0], r[1]))
    path = os.path.join(cartella, "storico.csv")
    nuovo = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if nuovo:
            w.writerow(["ora", "ts", "entita", "valore"])
        for ts, nome, v in righe:
            w.writerow([datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
                        f"{ts:.3f}", nome, secco(v)])
    with open(segno, "w") as f:
        f.write(f"{t1:.3f}")
    scrivi_entita(st, cartella, [eid for _, eid in meta])


def scrivi_entita(st, cartella, entita):
    """entita.csv: nome, unità di misura e descrizione di ogni entità esportata."""
    righe = []
    for eid in sorted(entita):
        r = st.con.execute(
            "SELECT a.shared_attrs FROM states s JOIN states_meta m ON s.metadata_id = m.metadata_id "
            "LEFT JOIN state_attributes a ON s.attributes_id = a.attributes_id "
            "WHERE m.entity_id = ? AND a.shared_attrs IS NOT NULL "
            "ORDER BY s.last_updated_ts DESC LIMIT 1", (eid,)).fetchone()
        attr = json.loads(r[0]) if r and r[0] else {}
        righe.append([eid, attr.get("friendly_name", ""), attr.get("unit_of_measurement", "")])
    with open(os.path.join(cartella, "entita.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["entita", "nome", "unita"])
        w.writerows(righe)


# --- main ---------------------------------------------------------------------
METEO_STAZIONI = {"211": "Crea", "175": "Vignale"}
METEO_CAMPI = ("air_temperature", "humidity", "cum_rain_1h", "cum_rain_24h",
               "wind", "gust_of_wind", "wind_direction")
METEO_URL = "https://utility.arpa.piemonte.it/api_realtime/data_pie"


def meteo(cartella):
    """meteo.csv: una riga per ora e stazione, ora della misura (non dell'arrivo).

    ARPA pubblica con ~3 h di ritardo e a volte si ferma per ore (09/12/2026):
    i sensori di HA restano indietro, questo file invece si ricompila ogni ora
    con tutto quello che ARPA ha pubblicato dall'inizio del ciclo. Se una
    stazione non risponde si tengono le righe già salvate.
    """
    import urllib.parse
    import urllib.request
    t0 = inizio_da_nome(cartella)
    if t0 is None:
        return
    da = datetime.fromtimestamp(t0 - 3600).strftime("%Y-%m-%dT%H:%M")
    path = os.path.join(cartella, "meteo.csv")
    righe = {}
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8") as f:
            righe = {(r["ora"], r["stazione"]): r for r in csv.DictReader(f)}
    for codice, nome in METEO_STAZIONI.items():
        pagina, pagine = 1, 1
        while pagina <= pagine:
            url = METEO_URL + "?" + urllib.parse.urlencode(
                {"station_code": codice, "date_from": da, "page_size": 500, "page": pagina})
            try:
                with urllib.request.urlopen(url, timeout=20) as r:
                    risposta = json.load(r)
            except Exception as ex:
                print(f"meteo {nome}: {ex}", file=sys.stderr)
                break
            for m in risposta.get("data") or []:
                ora = datetime.fromisoformat(m["date"]).astimezone().replace(tzinfo=None)
                riga = {"ora": ora.isoformat(timespec="minutes"), "stazione": nome}
                riga.update({c: "" if m.get(c) is None else m[c] for c in METEO_CAMPI})
                righe[(riga["ora"], nome)] = riga
            pagine = risposta.get("total_pages") or 0
            pagina += 1
    if not righe:
        return
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, ["ora", "stazione", *METEO_CAMPI])
        w.writeheader()
        for k in sorted(righe):
            w.writerow(righe[k])
    os.replace(tmp, path)


def main():
    modo, nome = sys.argv[1], sys.argv[2]
    if not re.fullmatch(r"[\w-]+", nome):
        sys.exit(f"nome cartella non valido: {nome}")
    dati = json.loads(base64.b64decode(sys.argv[3])) if len(sys.argv) > 3 else {}
    cartella = os.path.join(BASE, nome)
    os.makedirs(cartella, exist_ok=True)
    adesso = datetime.now().isoformat(timespec="seconds")

    if modo == "csv":
        aggiungi_riga(os.path.join(cartella, "letture.csv"),
                      [adesso] + [secco(v) for v in dati.values()], ["ora"] + list(dati.keys()))
    elif modo == "nota":
        aggiungi_riga(os.path.join(cartella, "note.csv"), [adesso, dati["testo"]], ["ora", "nota"])
    elif modo == "avviso":
        aggiungi_riga(os.path.join(cartella, "avvisi.csv"),
                      [adesso, dati.get("titolo", ""), dati.get("messaggio", "")],
                      ["ora", "titolo", "messaggio"])
    elif modo == "diario":
        voce(cartella, dati)
    elif modo == "riepilogo":
        riepilogo(cartella, dati)
        esporta(cartella, {})
        meteo(cartella)
    elif modo == "esporta":
        esporta(cartella, dati)
    elif modo == "meteo":
        meteo(cartella)
    else:
        sys.exit(f"modo sconosciuto: {modo}")


if __name__ == "__main__":
    main()
