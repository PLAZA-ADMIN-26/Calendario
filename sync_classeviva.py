import os
import re
import unicodedata
from datetime import datetime, timedelta
import requests
import firebase_admin
from firebase_admin import credentials, firestore

# --- INSERISCI QUI I TUOI DATI ---
CVV_USER = "tragnijoshua@marialuigia.edu.it"   # es. "S1234567X"
CVV_PASS = "Tarsogno&2024"
KEY_FILE = "firebase-key.json"
TARGET_CALENDAR_ID = "main"         # lascia "main" per il calendario principale
# ---------------------------------

BASE_URL = "https://web." + "spaggiari.eu" + "/rest/v1"
HEADERS = {
    "Content-Type": "application/json",
    "Z-Dev-ApiKey": "Tg1NWEwNGIgIC0K",
    "User-Agent": "CVVS/std/4.1.7 Android/10",
}

script_dir = os.path.dirname(os.path.abspath(__file__))
cred = credentials.Certificate(os.path.join(script_dir, KEY_FILE))
firebase_admin.initialize_app(cred)
db = firestore.client()

def col_ref(name):
    if TARGET_CALENDAR_ID == "main":
        return db.collection(name)
    return db.collection("calendars").document(TARGET_CALENDAR_ID).collection(name)

def doc_ref(col_name, doc_id):
    return col_ref(col_name).document(doc_id)

def norm(s):
    s = str(s or "").lower()
    s = unicodedata.normalize("NFD", s)
    return "".join(c for c in s if unicodedata.category(c) != "Mn")

def guess_type(text, is_homework=False):
    t = norm(text)
    if re.search(r"verific|compito in classe|\bscritto\b|test\b|\bprova\b", t):
        return "verifica"
    if re.search(r"interrog|\borale\b", t):
        return "interrogazione"
    if re.search(r"consegn|scadenz", t):
        return "consegna"
    if re.search(r"uscita|gita|visita|viaggio|museo|teatro", t):
        return "uscita"
    if is_homework or re.search(r"compit|esercizi|studiare|\bpag\b|ripasso", t):
        return "compito"
    if re.search(r"assemblea|festa|open day|sciopero|evento|premiazione|laboratorio", t):
        return "evento"
    if re.search(r"avviso|comunicazione|circolare", t):
        return "comunicazione"
    return "altro"

def guess_subject(text, subjects):
    t = norm(text)
    best_id, best_len = "", 0
    for s in subjects:
        n = norm(s.get("name", "")).strip()
        a = norm(s.get("abbr", "")).strip()
        stem = n[:min(5, len(n))]
        hit = (len(n) >= 3 and re.search(r"\b" + re.escape(stem), t)) or (
            len(a) >= 2 and re.search(r"\b" + re.escape(a) + r"\b", t)
        )
        if hit and len(n) > best_len:
            best_id, best_len = s["id"], len(n)
    return best_id

PARTICLES = {"de","di","del","della","dello","dei","degli","delle","da","dal","dalla","la","lo","li","le","van","von","el","al","san","santa"}

def first_name(full):
    if "," in full:
        return full.split(",")[1].strip() or full
    parts = full.strip().split()
    if len(parts) < 2:
        return full
    i = 0
    while i < len(parts) - 2 and parts[i].lower() in PARTICLES:
        i += 1
    return " ".join(parts[i + 1:])

def title_names(names, all_roster):
    all_names = sorted(set(all_roster + names))
    res = []
    for n in names:
        f = first_name(n)
        same = [x for x in all_names if norm(first_name(x)) == norm(f)]
        if len(same) < 2:
            res.append(f)
        elif len([x for x in same if norm(x[0]) == norm(n[0])]) > 1:
            res.append(n)
        else:
            res.append(f"{f} {n[0]}.")
    return ", ".join(sorted(res, key=lambda x: x.lower()))

def match_students(note_text, roster):
    if not roster or not note_text:
        return []
    t_norm = norm(note_text)
    matched = []
    for full in roster:
        tokens = [norm(w) for w in re.split(r"[\s,']+", full) if len(w) >= 3 and w.lower() not in PARTICLES]
        if any(re.search(r"\b" + re.escape(tok) + r"\b", t_norm) for tok in tokens):
            matched.append(full)
    return sorted(set(matched), key=lambda x: x.lower())

def cvv_login():
    r = requests.post(f"{BASE_URL}/auth/login", headers=HEADERS, json={"uid": CVV_USER, "pass": CVV_PASS}, timeout=20)
    r.raise_for_status()
    data = r.json()
    token = data["token"]
    student_id = re.sub(r"\D", "", data["ident"])
    return token, student_id

def sync():
    print("Connessione a ClasseViva...")
    token, sid = cvv_login()
    auth_h = {**HEADERS, "Z-Auth-Token": token}

    subjects = [{"id": d.id, **d.to_dict()} for d in col_ref("subjects").stream()]
    roster_doc = doc_ref("classinfo", "roster").get()
    roster = roster_doc.to_dict().get("names", []) if roster_doc.exists else []

    # 1. AGENDA E COMPITI
    start_d = (datetime.now() - timedelta(days=7)).strftime("%Y%m%d")
    end_d = (datetime.now() + timedelta(days=120)).strftime("%Y%m%d")
    r_ag = requests.get(f"{BASE_URL}/students/{sid}/agenda/all/{start_d}/{end_d}", headers=auth_h, timeout=20)
    r_ag.raise_for_status()
    agenda_items = r_ag.json().get("agenda", [])

    existing_events = {
        d.to_dict().get("cvvId"): (d.id, d.to_dict())
        for d in col_ref("events").stream()
        if d.to_dict().get("cvvId")
    }

    added_ev, updated_ev = 0, 0
    for item in agenda_items:
        cvv_id = f"ag_{item.get('evtId')}"
        note = (item.get("notes") or "").strip()
        author = (item.get("authorName") or "").strip()
        subj_desc = (item.get("subjectDesc") or "").strip()
        evt_code = item.get("evtCode", "")

        dt_begin = item.get("evtDatetimeBegin", "")
        dt_end = item.get("evtDatetimeEnd", "")
        date_str = dt_begin[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
            continue

        all_day = item.get("isFullDay", False)
        time_str = "" if all_day or len(dt_begin) < 16 else dt_begin[11:16]
        end_time_str = "" if all_day or len(dt_end) < 16 else dt_end[11:16]
        if end_time_str == time_str:
            end_time_str = ""

        ev_type = guess_type(note, is_homework=(evt_code == "AGHW"))
        sub_id = guess_subject(f"{subj_desc} {note}", subjects)

        lines = [l.strip() for l in note.splitlines() if l.strip()]
        raw_title = lines[0][:140] if lines else (subj_desc or "Impegno ClasseViva")
        desc = f"Docente: {author}\n{note}".strip() if author else note

        payload = {
            "cvvId": cvv_id,
            "title": raw_title,
            "subjectId": sub_id,
            "type": ev_type,
            "date": date_str,
            "time": time_str,
            "endTime": end_time_str,
            "endDate": "",
            "description": desc[:4500],
            "topics": "",
            "notes": "",
            "links": [],
        }

        if cvv_id in existing_events:
            doc_id, old_data = existing_events[cvv_id]
            changed = any(old_data.get(k) != payload[k] for k in ["title", "subjectId", "type", "date", "time", "endTime", "description"])
            if changed:
                doc_ref("events", doc_id).update({**payload, "updatedAt": firestore.SERVER_TIMESTAMP})
                updated_ev += 1
        else:
            new_ref = col_ref("events").document()
            doc_id = new_ref.id
            new_ref.set({
                **payload,
                "createdBy": "classeviva-bot",
                "createdAt": firestore.SERVER_TIMESTAMP,
                "updatedAt": firestore.SERVER_TIMESTAMP,
            })
            col_ref("changelog").add({
                "byAdmin": False,
                "eventId": doc_id,
                "title": raw_title,
                "type": ev_type,
                "subjectId": sub_id,
                "date": date_str,
                "action": "created",
                "details": {},
                "userId": "classeviva-bot",
                "userName": "ClasseViva",
                "at": firestore.SERVER_TIMESTAMP,
            })
            added_ev += 1

        matched = match_students(note, roster)
        if matched and ev_type == "interrogazione":
            doc_ref("eventStudents", doc_id).set({
                "names": matched,
                "label": title_names(matched, roster),
                "updatedBy": "classeviva-bot",
                "updatedAt": firestore.SERVER_TIMESTAMP,
            })

    # 2. BACHECA (COMUNICATI)
    r_nb = requests.get(f"{BASE_URL}/students/{sid}/noticeboard", headers=auth_h, timeout=20)
    r_nb.raise_for_status()
    notices = r_nb.json().get("items", [])

    existing_anns = {
        d.to_dict().get("cvvId")
        for d in col_ref("announcements").stream()
        if d.to_dict().get("cvvId")
    }

    added_ann = 0
    for n in notices:
        if not n.get("cntValidInRange", True):
            continue
        pub_id = n.get("pubId")
        evt_code = n.get("evtCode", "CF")
        cvv_id = f"nb_{pub_id}"
        if cvv_id in existing_anns:
            continue

        title = (n.get("cntTitle") or "Comunicazione ClasseViva").strip()
        body = ""
        try:
            r_read = requests.post(f"{BASE_URL}/students/{sid}/noticeboard/read/{evt_code}/{pub_id}/101", headers=auth_h, timeout=15)
            if r_read.ok:
                body = (r_read.json().get("item", {}).get("text") or "").strip()
        except Exception:
            pass

        attachments = n.get("attachments") or []
        if attachments:
            att_names = ", ".join(a.get("fileName", "Allegato") for a in attachments)
            body = f"{body}\n\nAllegati su ClasseViva: {att_names}".strip()

        important = bool(re.search(r"urgent|sciopero|assemblea|uscita|chiusur|circolare", norm(title)))
        col_ref("announcements").add({
            "cvvId": cvv_id,
            "title": title[:200],
            "body": body[:5000],
            "important": important,
            "createdBy": "classeviva-bot",
            "userName": "ClasseViva",
            "createdAt": firestore.SERVER_TIMESTAMP,
        })
        added_ann += 1

    print(f"Fatto! +{added_ev} eventi, ~{updated_ev} aggiornati, +{added_ann} comunicati.")

if __name__ == "__main__":
    sync()
