#!/usr/bin/env python3
"""Strumenti della supervisione salumi (usati dal runner e da Claude Code).

  turno                     il runner chiede se è ora di un controllo
  fine_turno ESITO          il runner registra la fine di un controllo
  stato                     situazione attuale della camera (JSON)
  storia ORE [PASSO_MIN]    andamento aggregato delle ultime ORE (JSON)
  registro ORE              raffiche, colpi, blocchi, ventole e avvisi delle ultime ORE (JSON)
  foto                      archivia le foto nuove e le elenca (JSON)
  avviso TITOLO TESTO [P]   avviso Pushover (non richiede un'altra analisi)
  proposta TESTO            proposta in attesa di approvazione in dashboard
  proposta_chiudi           cancella proposta e risposta
  imposta ENTITA VALORE MOTIVO
                            cambia un parametro consentito (solo modalità attiva);
                            i parametri_aria solo con una proposta approvata
  emergenza AZIONE MOTIVO   avaria: spegne un attuatore rimasto acceso
                            (spegni_estrattore, spegni_umidificatori, spegni_ventole),
                            solo se lo stato lo giustifica; avvisa l'utente da solo
"""
import csv
import json
import os
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# Ora italiana anche se manca il database dei fusi (il 19/10 l'ora era in UTC)
os.environ["TZ"] = ("Europe/Rome" if os.path.exists("/usr/share/zoneinfo/Europe/Rome")
                    else "CET-1CEST,M3.5.0,M10.5.0/3")
time.tzset()

DIR = os.path.dirname(os.path.abspath(__file__))
STATO = os.path.join(DIR, "stato")
SHARE = "/share/salumi"
FOTO = "/media/salumi"
RICHIESTA = os.path.join(SHARE, "richiesta_analisi")
API = "http://supervisor/core/api"
H = {"Authorization": "Bearer " + os.environ.get("SUPERVISOR_TOKEN", ""),
     "Content-Type": "application/json"}

# Parametri che Claude può cambiare, con i limiti assoluti. I limiti sulla
# correzione dell'UR (±5 avviso, ±10 permesso) li applica Claude secondo le
# regole; qui c'è solo il limite fisico.
CONSENTITI = {
    "input_number.salumi_correzione_ur": (-15, 15),
}


def api(path, data=None):
    req = urllib.request.Request(API + path, headers=H,
                                 data=None if data is None else json.dumps(data).encode())
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or "null")


def st(e):
    try:
        return api("/states/" + e)
    except Exception:
        return None


def servizio(dom, svc, data):
    return api(f"/services/{dom}/{svc}", data)


def eta_min(s):
    try:
        t = datetime.fromisoformat(s.get("last_reported") or s["last_updated"])
        return round((datetime.now(timezone.utc) - t).total_seconds() / 60, 1)
    except Exception:
        return None


def val(e, attr=None):
    s = st(e)
    if s is None:
        return None
    return s["attributes"].get(attr) if attr else s["state"]


def leggi(nome, default=None):
    try:
        with open(os.path.join(STATO, nome)) as f:
            return json.load(f)
    except Exception:
        return default


def scrivi(nome, dati):
    os.makedirs(STATO, exist_ok=True)
    with open(os.path.join(STATO, nome), "w") as f:
        json.dump(dati, f, indent=1, ensure_ascii=False)


def cartella_ciclo():
    c = (val("input_text.salumi_cartella_ciclo") or "").strip()
    return c if c and c not in ("unknown", "unavailable") else "senza_ciclo"


# --- runner -----------------------------------------------------------------

def turno():
    """Stampa 'esegui MOTIVO' oppure 'attendi MOTIVO'."""
    modo = val("input_select.salumi_supervisione")
    if modo == "sospesa":
        return print("attendi supervisione sospesa")
    if os.path.exists(RICHIESTA):
        return print("esegui richiesta di Home Assistant")
    attivo = val("input_boolean.salumi_ciclo_attivo") == "on"
    prep = val("input_boolean.salumi_preparazione") == "on"
    if not (attivo or prep):
        return print("attendi ciclo non attivo")
    step = int(float(val("sensor.salumi_fase", "step") or -1))
    opg = float(val("input_number.salumi_ore_per_giorno") or 24)
    base = 60 if step <= 3 else 120
    intervallo = max(10, base * opg / 24)  # scalato nel test accelerato
    ultimo = leggi("ultimo_turno.json", {}).get("ts", 0)
    trascorsi = (time.time() - ultimo) / 60
    if trascorsi >= intervallo:
        return print(f"esegui controllo periodico (fase {step}, ogni {intervallo:.0f} min)")
    print(f"attendi prossimo controllo tra {intervallo - trascorsi:.0f} min")


def fine_turno(esito):
    scrivi("ultimo_turno.json", {"ts": time.time(), "quando": datetime.now().isoformat(timespec="seconds"),
                                 "esito": esito})


# --- dati -------------------------------------------------------------------

ENTITA_STATO = {
    "fase": "sensor.salumi_fase",
    "temperatura": "sensor.cantina_camera_salumi_temperatura_camera",
    "umidita": "sensor.cantina_camera_salumi_umidita_camera",
    "rugiada": "sensor.cantina_camera_salumi_punto_di_rugiada_camera",
    "ah_camera": "sensor.salumi_umidita_assoluta_camera",
    "ah_cantina": "sensor.salumi_umidita_assoluta_cantina",
    "t_cantina": "sensor.shelly_h_t_cantina_temperature",
    "ur_cantina": "sensor.shelly_h_t_cantina_humidity",
    "stufa": "climate.cantina_camera_salumi_stufa",
    "umidificatore": "humidifier.salumi_umidita",
    "rele_stufa": "binary_sensor.salumi_stufa_accesa",
    "rele_umidificatore": "switch.salumi_umidificatore",
    "umidificatore_in_uso": "input_select.salumi_umidificatore_in_uso",
    "estrattore": "switch.cantina_camera_salumi_estrattore",
    "potenza": "sensor.cantina_camera_salumi_potenza_attuatori",
    "peso": "sensor.salumi_peso",
    "peso_iniziale": "input_number.salumi_peso_iniziale",
    "kg_camera": "input_number.salumi_kg_camera",
    "carico": "input_text.salumi_carico",
    "calo_reale": "sensor.salumi_calo_reale",
    "calo_atteso": "sensor.salumi_calo_atteso",
    "calo_minimo": "sensor.salumi_calo_atteso_minimo",
    "calo_massimo": "sensor.salumi_calo_atteso_massimo",
    "energia_ciclo": "sensor.salumi_energia_ciclo_totale",
    "correzione_ur": "input_number.salumi_correzione_ur",
    "ore_per_giorno": "input_number.salumi_ore_per_giorno",
    "ore_sgocciolamento": "input_number.salumi_ore_sgocciolamento",
    "ciclo_attivo": "input_boolean.salumi_ciclo_attivo",
    "preparazione": "input_boolean.salumi_preparazione",
    "sensore_fermo": "input_boolean.salumi_sensore_fermo",
    "supervisione": "input_select.salumi_supervisione",
    "proposta": "input_text.salumi_proposta",
    "risposta": "input_text.salumi_risposta",
    # Condensa (margine = parete - rugiada, dal 12/12 senza pavimento; sonda di parete in
    # basso, nel punto più freddo: misura prudente)
    "margine_condensa": "sensor.salumi_margine_condensa_parete",
    "t_parete": "sensor.cantina_camera_salumi_temperatura_parete",
    "t_pavimento": "sensor.cantina_camera_salumi_temperatura_pavimento",
    "umidificazione_bloccata": "binary_sensor.salumi_umidificazione_bloccata",
    "dato_cantina_valido": "binary_sensor.salumi_dato_cantina_valido",
    # Umidificatori: 2 = tubo dietro le ventole (stufa spenta), 1 = verso la stufa
    "umidificatore_1": "switch.cantina_camera_salumi_umidificatore_1",
    "umidificatore_2": "switch.cantina_camera_salumi_umidificatore_2",
    "umidificatore_1_vuoto": "input_boolean.salumi_umidificatore_1_vuoto",
    "umidificatore_2_vuoto": "input_boolean.salumi_umidificatore_2_vuoto",
    "colpi_a_secco": "input_number.salumi_colpi_a_secco",
    "lampada_per_umidificare": "input_boolean.salumi_lampada_per_umidificare",
    # Ventole di ricircolo
    "ventole": "fan.cantina_camera_salumi_ventole_ricircolo",
    "giri_ventola_1": "sensor.cantina_camera_salumi_giri_ventola_1",
    "giri_ventola_2": "sensor.cantina_camera_salumi_giri_ventola_2",
    "ventole_in_sicurezza": "binary_sensor.cantina_camera_salumi_ventole_in_sicurezza",
}
# Parametri delle automazioni di HA (salumi_aria.yaml): solo lettura per Claude
PARAMETRI_ARIA = {
    "ricambio_sopra_obiettivo_ur": "input_number.salumi_isteresi_ur_estrattore",
    "ricambio_delta_ah_min": "input_number.salumi_delta_ah_min",
    "raffica_min": "input_number.salumi_durata_raffica",
    "pausa_raffica_min": "input_number.salumi_pausa_raffica",
    "ricambio_condensa_se_margine_sotto": "input_number.salumi_margine_estrattore",
    "ricambio_condensa_max_punti_sotto_obiettivo": "input_number.salumi_ur_sotto_target_max",
    "umidificatore_bloccato_se_margine_sotto": "input_number.salumi_margine_umidificatore",
    "colpo_umidificatore_min": "input_number.salumi_colpo_on",
    "pausa_tra_colpi_min": "input_number.salumi_colpo_pausa",
    "ventole_pwm_lavoro": "input_number.salumi_ventole_pwm",
    "ventole_lavoro_min": "input_number.salumi_ventole_lavoro",
    "ventole_pausa_min": "input_number.salumi_ventole_pausa",
}
ATTR = {
    "fase": ["step", "temp_target", "ur_target", "correzione_ur", "fine_fase", "ore_trascorse",
             "ur_sgocciolamento", "tabella_temp", "tabella_ur", "tabella_estrazione"],
    "stufa": ["temperature", "current_temperature", "hvac_action"],
    "umidificatore": ["humidity", "current_humidity", "action"],
    "ventole": ["percentage"],
}


def stato():
    out = {"ora": datetime.now().isoformat(timespec="minutes"), "cartella_ciclo": cartella_ciclo()}
    for k, e in ENTITA_STATO.items():
        s = st(e)
        if s is None:
            out[k] = None
            continue
        v = {"stato": s["state"], "eta_min": eta_min(s)}
        try:  # da quanto è in questo stato (per gli attuatori rimasti accesi)
            v["in_questo_stato_da_min"] = round((datetime.now(timezone.utc)
                                                - datetime.fromisoformat(s["last_changed"])).total_seconds() / 60, 1)
        except Exception:
            pass
        for a in ATTR.get(k, []):
            v[a] = s["attributes"].get(a)
        out[k] = v
    out["parametri_aria"] = {k: val(e) for k, e in PARAMETRI_ARIA.items()}
    out["parametri_aria_entita"] = PARAMETRI_ARIA
    out["ultimo_turno"] = leggi("ultimo_turno.json")
    out["modifiche_recenti"] = leggi("modifiche.json", [])[-10:]
    print(json.dumps(out, ensure_ascii=False, indent=1))


def storia(ore, passo=15):
    ore, passo = float(ore), int(passo)
    fine = datetime.now(timezone.utc)
    inizio = fine - timedelta(hours=ore)
    numeriche = {"T": "sensor.cantina_camera_salumi_temperatura_camera", "UR": "sensor.cantina_camera_salumi_umidita_camera",
                 "T_cantina": "sensor.shelly_h_t_cantina_temperature",
                 "UR_cantina": "sensor.shelly_h_t_cantina_humidity",
                 "AH_camera": "sensor.salumi_umidita_assoluta_camera",
                 "AH_cantina": "sensor.salumi_umidita_assoluta_cantina",
                 "margine": "sensor.salumi_margine_condensa_parete",
                 "T_parete": "sensor.cantina_camera_salumi_temperatura_parete",
                 "peso": "sensor.salumi_peso"}
    # Frazione del passo in cui era acceso. Con i colpi (1 min su 5)
    # l'umidificatore arriva al massimo a 0,2 anche lavorando sempre.
    onoff = {"stufa_on": "binary_sensor.salumi_stufa_accesa", "umid_on": "switch.salumi_umidificatore",
             "estrattore_on": "switch.cantina_camera_salumi_estrattore",
             "ventole_on": "fan.cantina_camera_salumi_ventole_ricircolo",
             "bloccato_on": "binary_sensor.salumi_umidificazione_bloccata"}
    ids = ",".join(list(numeriche.values()) + list(onoff.values()) + ["sensor.salumi_fase"])
    q = urllib.parse.urlencode({"filter_entity_id": ids, "end_time": fine.isoformat()})
    dati = api(f"/history/period/{urllib.parse.quote(inizio.isoformat())}?{q}")
    serie = {}
    for lista in dati:
        if lista:
            serie[lista[0]["entity_id"]] = lista
    nbin = int(ore * 60 // passo) + 1

    def bin_di(ts):
        t = datetime.fromisoformat(ts)
        return int((t - inizio).total_seconds() // (passo * 60))

    righe = [{"da": (inizio + timedelta(minutes=i * passo)).astimezone().strftime("%d/%m %H:%M")}
             for i in range(nbin)]
    for nome, e in numeriche.items():
        acc = [[] for _ in range(nbin)]
        for s in serie.get(e, []):
            try:
                acc[max(0, min(nbin - 1, bin_di(s["last_changed"])))].append(float(s["state"]))
            except (ValueError, KeyError):
                pass
        ultimo = None  # valore invariato nel periodo: si ripete l'ultimo noto
        for i, a in enumerate(acc):
            if a:
                ultimo = round(sum(a) / len(a), 2)
            righe[i][nome] = ultimo
    for nome, e in onoff.items():
        stati = serie.get(e, [])
        for i in range(nbin):
            a = inizio + timedelta(minutes=i * passo)
            b = a + timedelta(minutes=passo)
            on = 0.0
            for j, s in enumerate(stati):
                t0 = max(datetime.fromisoformat(s["last_changed"]), a)
                t1 = min(datetime.fromisoformat(stati[j + 1]["last_changed"]) if j + 1 < len(stati) else fine, b)
                if s["state"] == "on" and t1 > t0:
                    on += (t1 - t0).total_seconds()
            righe[i][nome] = round(on / (passo * 60), 2)
    fasi = serie.get("sensor.salumi_fase", [])
    for i in range(nbin):
        b = inizio + timedelta(minutes=(i + 1) * passo)
        att = None
        for s in fasi:
            if datetime.fromisoformat(s["last_changed"]) <= b:
                att = s
        if att:
            righe[i]["fase"] = att["state"]
            righe[i]["T_target"] = att["attributes"].get("temp_target")
            righe[i]["UR_target"] = att["attributes"].get("ur_target")
    print(json.dumps({"passo_min": passo, "righe": righe}, ensure_ascii=False))


def registro(ore):
    """Cosa hanno fatto le automazioni di HA: raffiche (con motivo e portata),
    blocchi anticondensa, colpi di umidificatore, ventole, vuoti, avvisi."""
    ore = float(ore)
    fine = datetime.now(timezone.utc)
    inizio = fine - timedelta(hours=ore)
    q = urllib.parse.urlencode({"end_time": fine.isoformat()})
    dati = api(f"/logbook/{urllib.parse.quote(inizio.isoformat())}?{q}") or []

    def ora(x):
        try:
            return datetime.fromisoformat(x).astimezone().strftime("%d/%m %H:%M")
        except Exception:
            return x

    messaggi, cambi = [], []
    colpi = {"1": 0, "2": 0}
    seguiti = {
        "switch.cantina_camera_salumi_estrattore", "binary_sensor.salumi_umidificazione_bloccata",
        "input_boolean.salumi_umidificatore_1_vuoto", "input_boolean.salumi_umidificatore_2_vuoto",
        "input_boolean.salumi_lampada_per_umidificare", "binary_sensor.cantina_camera_salumi_ventole_in_sicurezza",
        "input_select.salumi_umidificatore_in_uso", "input_number.salumi_correzione_ur",
    }
    for x in dati:
        e = x.get("entity_id") or ""
        nome = x.get("name") or ""
        if x.get("message") and nome in ("Salumi ricambio", "Salumi anticondensa"):
            messaggi.append({"ora": ora(x.get("when")), "chi": nome, "testo": x["message"]})
        elif e in ("switch.cantina_camera_salumi_umidificatore_1", "switch.cantina_camera_salumi_umidificatore_2") \
                and x.get("state") == "on":
            colpi[e[-1]] += 1
        elif e in seguiti and "state" in x:
            cambi.append({"ora": ora(x.get("when")), "entita": e, "stato": x["state"]})
        elif e == "fan.cantina_camera_salumi_ventole_ricircolo" and "state" in x:
            cambi.append({"ora": ora(x.get("when")), "entita": e, "stato": x["state"]})

    avvisi = []
    path = os.path.join(SHARE, cartella_ciclo(), "avvisi.csv")
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                try:
                    t = datetime.fromisoformat(r["ora"]).astimezone()
                except Exception:
                    continue
                if t >= inizio:
                    avvisi.append({"ora": t.strftime("%d/%m %H:%M"), "titolo": r.get("titolo"),
                                   "messaggio": r.get("messaggio")})
    print(json.dumps({"ore": ore, "messaggi_automazioni": messaggi[-60:],
                      "accensioni_umidificatore": colpi, "cambi": cambi[-80:],
                      "avvisi_ha": avvisi[-30:]}, ensure_ascii=False, indent=1))


# --- foto -------------------------------------------------------------------

ESTENSIONI = (".jpg", ".jpeg", ".png", ".heic", ".webp")


def foto():
    os.makedirs(FOTO, exist_ok=True)
    dest = os.path.join(FOTO, cartella_ciclo())
    nuove = []
    for nome in sorted(os.listdir(FOTO)):
        p = os.path.join(FOTO, nome)
        if not (os.path.isfile(p) and nome.lower().endswith(ESTENSIONI)):
            continue
        os.makedirs(dest, exist_ok=True)
        ts = datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y%m%d_%H%M")
        ext = os.path.splitext(nome)[1].lower()
        q = os.path.join(dest, ts + ext)
        n = 2
        while os.path.exists(q):
            q = os.path.join(dest, f"{ts}_{n}{ext}")
            n += 1
        shutil.move(p, q)
        nuove.append(q)
    tutte = sorted(os.path.join(dest, f) for f in os.listdir(dest)) if os.path.isdir(dest) else []
    precedenti = [f for f in tutte if f not in nuove][-2:]
    print(json.dumps({"nuove": nuove, "precedenti_per_confronto": precedenti, "totale": len(tutte)},
                     ensure_ascii=False, indent=1))


# --- azioni -----------------------------------------------------------------

def avviso(titolo, testo, priorita=0):
    servizio("script", "salumi_avviso", {"titolo": "Salumi (Claude): " + titolo, "messaggio": testo,
                                         "priorita": int(priorita), "da_claude": True})
    print("avviso inviato")


def proposta(testo):
    servizio("input_text", "set_value", {"entity_id": "input_text.salumi_proposta", "value": testo[:255]})
    servizio("input_text", "set_value", {"entity_id": "input_text.salumi_risposta", "value": "in attesa"})
    # Pushover: la proposta aspetta l'utente, che non guarda sempre la dashboard
    servizio("script", "salumi_avviso", {"titolo": "Salumi (Claude): proposta da approvare",
                                         "messaggio": testo[:900] + "\nApprova o rifiuta in dashboard.",
                                         "priorita": 0, "da_claude": True})
    print("proposta pubblicata in dashboard e avviso inviato")


def proposta_chiudi():
    for e in ("input_text.salumi_proposta", "input_text.salumi_risposta"):
        servizio("input_text", "set_value", {"entity_id": e, "value": ""})
    print("proposta chiusa")


def imposta(entita, valore, motivo):
    if val("input_select.salumi_supervisione") != "attiva":
        sys.exit("RIFIUTATO: supervisione in modalità osservazione o sospesa, nessuna modifica consentita")
    if entita in CONSENTITI:
        lo, hi = CONSENTITI[entita]
    elif entita in PARAMETRI_ARIA.values():
        # Parametri delle automazioni: solo per eseguire una proposta approvata
        if val("input_text.salumi_risposta") != "approvata":
            sys.exit(f"RIFIUTATO: {entita} si cambia solo eseguendo una proposta approvata dall'utente")
        lo, hi = float(val(entita, "min")), float(val(entita, "max"))
    else:
        sys.exit(f"RIFIUTATO: {entita} non è tra i parametri modificabili: {list(CONSENTITI)}")
    v = float(valore)
    if not lo <= v <= hi:
        sys.exit(f"RIFIUTATO: {v} fuori dai limiti {lo}…{hi}")
    prima = val(entita)
    servizio(entita.split(".")[0], "set_value", {"entity_id": entita, "value": v})
    mod = leggi("modifiche.json", [])
    mod.append({"quando": datetime.now().isoformat(timespec="minutes"), "entita": entita,
                "da": prima, "a": v, "motivo": motivo})
    scrivi("modifiche.json", mod[-200:])
    print(f"impostato {entita}: {prima} -> {v}")


# --- emergenza: attuatori rimasti accesi --------------------------------------
# Dall'utente (23/12): per le avarie il bot agisce da solo, senza proposta.
# Ogni azione SPEGNE soltanto, e solo se l'attuatore è acceso da più della
# sua durata normale: non può cambiare la strategia.

def _acceso_da_min(e):
    s = st(e)
    if not s or s["state"] != "on":
        return None
    t = datetime.fromisoformat(s["last_changed"])
    return round((datetime.now(timezone.utc) - t).total_seconds() / 60, 1)


def _spegni(entita, attesa=20, tentativi=3):
    for _ in range(tentativi):
        try:
            servizio("switch" if entita[0].startswith("switch.") else "fan", "turn_off", {"entity_id": entita})
        except Exception:
            pass
        time.sleep(attesa)
        if all(val(e) == "off" for e in entita):
            return True
    return False


def emergenza(azione, motivo):
    if val("input_select.salumi_supervisione") == "sospesa":
        sys.exit("RIFIUTATO: supervisione sospesa")
    if azione == "spegni_estrattore":
        e = ["switch.cantina_camera_salumi_estrattore"]
        da = _acceso_da_min(e[0])
        lim = float(val("input_number.salumi_durata_raffica") or 4) + 2
        cosa = "estrattore"
    elif azione == "spegni_umidificatori":
        e = ["switch.cantina_camera_salumi_umidificatore_1", "switch.cantina_camera_salumi_umidificatore_2"]
        d = [x for x in (_acceso_da_min(i) for i in e) if x is not None]
        da = max(d) if d else None
        colpo = float(val("input_number.salumi_colpo_on") or 1)
        lim = (colpo if colpo > 0 else 15) + 2
        cosa = "umidificatori"
    elif azione == "spegni_ventole":
        e = ["fan.cantina_camera_salumi_ventole_ricircolo"]
        da = _acceso_da_min(e[0])
        # le ventole girano solo con un colpo di umidificatore in corso
        umid = any(val(i) == "on" for i in ("switch.cantina_camera_salumi_umidificatore_1",
                                            "switch.cantina_camera_salumi_umidificatore_2"))
        lim = 10 if not umid else 999
        cosa = "ventole"
    else:
        sys.exit("RIFIUTATO: azioni possibili: spegni_estrattore, spegni_umidificatori, spegni_ventole")
    if da is None:
        sys.exit(f"RIFIUTATO: {cosa} già spento (o non disponibile)")
    if da < lim:
        sys.exit(f"RIFIUTATO: {cosa} acceso da {da} min, sotto il limite di {lim} min: è normale")
    ok = _spegni(e)
    esito = "spento" if ok else "NON risponde"
    mod = leggi("modifiche.json", [])
    mod.append({"quando": datetime.now().isoformat(timespec="minutes"), "entita": ",".join(e),
                "da": "on", "a": "off" if ok else "on (non risponde)", "motivo": "emergenza: " + motivo})
    scrivi("modifiche.json", mod[-200:])
    testo = (f"{cosa.capitalize()} acceso da {da} min (normale: meno di {lim}). "
             + ("L'ho spento io." if ok else "Ho provato a spegnerlo ma NON risponde: controlla la scheda, "
                "se serve stacca a mano.") + " " + motivo)
    servizio("script", "salumi_avviso", {"titolo": f"Salumi (Claude): {cosa} {esito}",
                                         "messaggio": testo[:900], "priorita": 1, "da_claude": True})
    print(f"{cosa}: {esito} (acceso da {da} min); avviso inviato")


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    cmd, args = a[0], a[1:]
    {"turno": turno, "fine_turno": fine_turno, "stato": stato, "storia": storia, "registro": registro,
     "foto": foto,
     "avviso": avviso, "proposta": proposta, "proposta_chiudi": proposta_chiudi,
     "imposta": imposta, "emergenza": emergenza}[cmd](*args)
