import re
from typing import List, Dict, Any
from app.config import DAY_MAP, CANONICAL_DAYS, normalize_day
from app.core.google_clients import get_main_spreadsheet, get_schedule_spreadsheet
from app.services.calendar_service import sync_schedules_to_calendar

def format_iso_date(raw_val: Any) -> str:
    """Converte qualsiasi formato di data in ISO 8601 (YYYY-MM-DDTHH:mm:ss) per evitare Invalid Date nel frontend."""
    if not raw_val:
        return ""
    s = str(raw_val).strip()
    if not s:
        return ""

    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s.replace(" ", "T")

    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})(?:\s+(\d{1,2})[:.](\d{2})(?:[:.](\d{2}))?)?", s)
    if m:
        day, month, year, h, minute, sec = m.groups()
        h = h or "12"
        minute = minute or "00"
        sec = sec or "00"
        return f"{year}-{int(month):02d}-{int(day):02d}T{int(h):02d}:{int(minute):02d}:{int(sec):02d}"

    months = {
        "jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
        "jul": "07", "aug": "08", "sep": "09", "oct": "10", "nov": "11", "dec": "12"
    }
    m_eng = re.search(r"([A-Za-z]{3})\s+(\d{1,2})\s+(\d{4})(?:\s+(\d{2}):(\d{2}):(\d{2}))?", s)
    if m_eng:
        m_str, day, year, h, minute, sec = m_eng.groups()
        m_num = months.get(m_str.lower(), "01")
        h = h or "12"
        minute = minute or "00"
        sec = sec or "00"
        return f"{year}-{m_num}-{int(day):02d}T{h}:{minute}:{sec}"

    return s

def get_or_create_teacher_sheet(teacher_name: str):
    ss = get_schedule_spreadsheet()
    try:
        return ss.worksheet(teacher_name)
    except Exception:
        sheet = ss.add_worksheet(title=teacher_name, rows=60, cols=12)
        header = [""] * 12
        for giorno in CANONICAL_DAYS:
            col_idx = DAY_MAP[giorno]
            header[col_idx] = giorno
            header[col_idx + 1] = "Studente (Email)"
        sheet.insert_row(header, 1)
        return sheet

def get_teacher_subscribers_with_counts(teacher_id: str) -> List[Dict]:
    from app.services.sheets_service import get_cached_sheet_values, get_cached_teacher_schedule
    
    try:
        iscrizioni = get_cached_sheet_values("Iscrizioni", ttl_seconds=25)
    except Exception:
        iscrizioni = []
    try:
        studenti = get_cached_sheet_values("Studenti", ttl_seconds=30)
    except Exception:
        studenti = []

    nomi_studenti = {r[1].lower().strip(): f"{r[2]} {r[3]}".strip() for r in studenti[1:] if len(r) >= 4 and r[1]}

    teacher_name = ""
    filtered_subs = []
    for r in iscrizioni[1:]:
        if len(r) > 3 and str(r[2]).strip() == teacher_id:
            if not teacher_name and r[3]:
                teacher_name = r[3].strip()
            filtered_subs.append(r)

    weekly_counts = {}
    if teacher_name:
        try:
            from app.services import redis_service
            from app.services.redis_service import canonicalize_email
            db_sched = redis_service.get_teacher_schedule_db(teacher_name)
            if db_sched:
                for slot in db_sched:
                    for email in slot.get("email", "").split(","):
                        clean = canonicalize_email(email)
                        if clean and "@" in clean:
                            weekly_counts[clean] = weekly_counts.get(clean, 0) + 1
            else:
                data = get_cached_teacher_schedule(teacher_name, ttl_seconds=20)
                col_indices = [DAY_MAP[g] + 1 for g in CANONICAL_DAYS]
                for r in range(1, len(data)):
                    for c in col_indices:
                        if c < len(data[r]) and data[r][c]:
                            for email in data[r][c].split(","):
                                clean = canonicalize_email(email)
                                if clean and "@" in clean:
                                    weekly_counts[clean] = weekly_counts.get(clean, 0) + 1
        except Exception:
            pass

    # Recupera i conteggi e i bilanci reali dal Database
    db_stats = {}
    if teacher_name:
        try:
            from app.services import redis_service
            db_stats = redis_service.get_teacher_students_db_stats(teacher_name)
        except Exception as e_db:
            print(f"[SCHEDULE_SERVICE] Avviso statistiche DB per '{teacher_name}': {e_db}")

    deduped = {}
    for row in filtered_subs:
        email = row[1].lower().strip()
        from app.services.redis_service import canonicalize_email
        clean_em = canonicalize_email(email)
        raw_date = row[4] if len(row) > 4 else ""

        # Valori da DB con fallback a Google Sheets
        st_db = db_stats.get(clean_em) or db_stats.get(email)
        if st_db:
            svolte = st_db.get("lezioniSvolte", 0)
            da_pagare = st_db.get("lezioniDaPagare", 0)
            tar = st_db.get("tariffa", 0.0) or (float(row[7]) if len(row) > 7 and row[7].replace(".", "", 1).isdigit() else 0.0)
        else:
            svolte = int(row[5]) if len(row) > 5 and row[5].isdigit() else 0
            da_pagare = int(row[6]) if len(row) > 6 and row[6].isdigit() else 0
            tar = float(row[7]) if len(row) > 7 and row[7].replace(".", "", 1).isdigit() else 0.0

        item = {
            "studentName": nomi_studenti.get(email) or nomi_studenti.get(clean_em) or "Sconosciuto",
            "studentEmail": clean_em if clean_em in db_stats or email != clean_em else row[1],
            "date": format_iso_date(raw_date),
            "lessonCount": weekly_counts.get(clean_em, weekly_counts.get(email, 0)),
            "lezioniSvolte": svolte,
            "lezioniDaPagare": da_pagare,
            "tariffa": tar
        }
        existing = deduped.get(clean_em)
        if not existing:
            deduped[clean_em] = item
        else:
            # Preferisci la riga con email canonica o con valori/nome più completi
            if email == clean_em and existing["studentEmail"].lower().strip() != clean_em:
                deduped[clean_em] = item
            else:
                existing["lezioniSvolte"] = max(existing["lezioniSvolte"], item["lezioniSvolte"])
                existing["lezioniDaPagare"] = max(existing["lezioniDaPagare"], item["lezioniDaPagare"])
                if existing["tariffa"] == 0 and item["tariffa"] > 0:
                    existing["tariffa"] = item["tariffa"]
                if existing["studentName"] == "Sconosciuto" and item["studentName"] != "Sconosciuto":
                    existing["studentName"] = item["studentName"]

    return list(deduped.values())

def save_full_schedule(teacher_name: str, auth_email: str, all_schedules: List[Dict]) -> bool:
    import time
    from app.config import CANONICAL_DAYS, DAY_MAP, normalize_day
    from app.services.sheets_service import _persistent_schedules, _schedule_cache

    ss_main = get_main_spreadsheet()
    sheet_schedule = get_or_create_teacher_sheet(teacher_name)
    sheet_iscrizioni = ss_main.worksheet("Iscrizioni")

    old_data = sheet_schedule.get_all_values()
    iscrizioni_rows = sheet_iscrizioni.get_all_values()

    sheet_ins = ss_main.worksheet("Insegnanti")
    calendar_id = None
    for r in sheet_ins.get_all_values()[1:]:
        if len(r) > 7 and r[1].lower().strip() == auth_email.lower().strip():
            calendar_id = r[7]
            break

    old_counts = {}
    for g in CANONICAL_DAYS:
        col_email = DAY_MAP[g] + 1
        for r in range(1, len(old_data)):
            if col_email < len(old_data[r]):
                cell = old_data[r][col_email].lower().strip()
                if cell:
                    for em in cell.split(","):
                        clean = em.strip()
                        if clean and "@" in clean:
                            old_counts[clean] = old_counts.get(clean, 0) + 1

    # Costruisci mappa pulita degli slot inviati dal client (uno per coppia giorno-ora)
    # Rispettando fedelmente le rimozioni di studenti effettuate dal docente
    seen_slots = {}
    for item in all_schedules:
        g = normalize_day(item.get("giorno", ""))
        ora = str(item.get("ora", "")).strip()
        if not g or not ora:
            continue
        key = (g, ora)
        raw_em = item.get("email", "")
        emails = [e.strip().lower() for e in raw_em.split(",") if e.strip() and "@" in e]
        # L'ultimo stato trasmesso dal client per quello slot fa fede
        seen_slots[key] = emails

    new_counts = {}
    for (giorno, ora), emails in seen_slots.items():
        for clean in emails:
            new_counts[clean] = new_counts.get(clean, 0) + 1

    all_students = set(list(new_counts.keys()) + list(old_counts.keys()))
    final_diffs = {
        em: new_counts.get(em, 0) - old_counts.get(em, 0)
        for em in all_students if new_counts.get(em, 0) - old_counts.get(em, 0) != 0
    }

    if final_diffs:
        clean_teacher = teacher_name.lower().strip()
        for i in range(1, len(iscrizioni_rows)):
            r = iscrizioni_rows[i]
            if len(r) > 3:
                r_email = r[1].lower().strip()
                r_teacher = r[3].lower().strip()
                if r_email in final_diffs and r_teacher == clean_teacher:
                    diff = final_diffs[r_email]
                    def safe_int(v):
                        try:
                            s = str(v).strip()
                            return int(float(s)) if s else 0
                        except Exception:
                            return 0
                    curr_svolte = safe_int(r[5]) if len(r) > 5 else 0
                    curr_da_pagare = safe_int(r[6]) if len(r) > 6 else 0
                    # Se durante la settimana uno studente viene meno (diff < 0), la lezione viene scalata
                    if diff > 0:
                        r[5] = str(curr_svolte + diff)
                        r[6] = str(curr_da_pagare + diff)
                    elif diff < 0:
                        # Lo studente è venuto meno dallo slot della settimana in corso: scala la lezione
                        r[5] = str(max(0, curr_svolte + diff))
                        r[6] = str(max(0, curr_da_pagare + diff))
                        try:
                            from app.services import redis_service
                            redis_service.mark_lesson_cancelled(clean_teacher, r_email, datetime.now().strftime("%Y-%m-%d"))
                        except Exception as rd_err:
                            print(f"[REDIS] Avviso registrazione cancellazione: {rd_err}")

        sheet_iscrizioni.update(iscrizioni_rows, "A1")
        from app.services.sheets_service import invalidate_sheet_cache
        invalidate_sheet_cache("Iscrizioni")

    # Scrivi la matrice pulita senza righe doppie
    matrix = [[""] * 12 for _ in range(50)]
    for (giorno, ora), emails in sorted(seen_slots.items(), key=lambda x: (CANONICAL_DAYS.index(x[0][0]) if x[0][0] in CANONICAL_DAYS else 99, x[0][1])):
        if giorno in DAY_MAP:
            start_col = DAY_MAP[giorno]
            for r in range(50):
                if not matrix[r][start_col]:
                    matrix[r][start_col] = ora
                    matrix[r][start_col + 1] = ",".join(emails)
                    break

    sheet_schedule.update(matrix, "A2:L51")

    # AGGIORNA IMMEDIATAMENTE IL DB REDIS E LA CACHE IN RAM DEL DOCENTE:
    # Così se il client o altre schede richiedono l'orario a 0ms dopo il salvataggio,
    # serviamo subito la nuova matrice pulita senza studenti rimossi, direttamente da Redis a latenza minima
    try:
        from app.services import redis_service
        from app.services.sheets_service import get_cached_sheet_values
        try:
            studenti_rows_init = get_cached_sheet_values("Studenti", ttl_seconds=60)
            nomi_map_init = {
                r[1].lower().strip(): f"{r[2]} {r[3]}".strip()
                for r in studenti_rows_init[1:] if len(r) >= 4 and r[1]
            }
        except Exception:
            nomi_map_init = {}

        formatted_redis_schedules = []
        for (g, o), ems in sorted(seen_slots.items(), key=lambda x: (CANONICAL_DAYS.index(x[0][0]) if x[0][0] in CANONICAL_DAYS else 99, x[0][1])):
            st_arr = [{"email": e, "nome": nomi_map_init.get(e.lower(), e)} for e in ems]
            formatted_redis_schedules.append({
                "giorno": g,
                "ora": o,
                "email": ",".join(ems),
                "students": st_arr,
                "nome": st_arr[0]["nome"] if st_arr else ""
            })
        redis_service.save_teacher_schedule_db(teacher_name, formatted_redis_schedules)
    except Exception as err_redis:
        print(f"[SCHEDULE_SERVICE] Errore salvataggio orario su Redis: {err_redis}")

    header = [""] * 12
    for giorno in CANONICAL_DAYS:
        col_idx = DAY_MAP[giorno]
        header[col_idx] = giorno
        header[col_idx + 1] = "Studente (Email)"
    new_full_data = [header] + matrix
    clean_t = teacher_name.strip()
    _persistent_schedules[clean_t] = new_full_data
    _schedule_cache[clean_t] = (new_full_data, time.time() + 30)

    # Sincronizza e aggiorna automaticamente le righe Feedback
    try:
        from app.services.sheets_service import update_feedbacks_on_schedule_change
        clean_schedules_list = [
            {"giorno": g, "ora": o, "email": ",".join(ems)}
            for (g, o), ems in seen_slots.items()
        ]
        update_feedbacks_on_schedule_change(teacher_name, old_data, clean_schedules_list)
    except Exception as err:
        print(f"[SCHEDULE_SERVICE] Errore sincronizzazione feedback: {err}")

    if calendar_id:
        try:
            from app.services.sheets_service import get_cached_sheet_values
            studenti_rows = get_cached_sheet_values("Studenti", ttl_seconds=60)
            nomi_map = {
                r[1].lower().strip(): f"{r[2]} {r[3]}".strip()
                for r in studenti_rows[1:] if len(r) >= 4 and r[1]
            }
        except Exception:
            nomi_map = {}

        clean_schedules_list = []
        for (g, o), ems in seen_slots.items():
            nomi = [nomi_map.get(em, "") for em in ems]
            clean_schedules_list.append({
                "giorno": g,
                "ora": o,
                "email": ",".join(ems),
                "nome": ",".join(nomi)
            })
        sync_schedules_to_calendar(calendar_id, teacher_name, clean_schedules_list)

    return True

def remove_slot_and_decrement(student_email: str, teacher_name: str) -> bool:
    if not student_email:
        return True
    ss_main = get_main_spreadsheet()
    sheet = ss_main.worksheet("Iscrizioni")
    rows = sheet.get_all_values()
    clean_em = student_email.lower().strip()
    clean_t = teacher_name.lower().strip()

    for idx, r in enumerate(rows[1:], start=2):
        if len(r) > 3 and r[1].lower().strip() == clean_em and r[3].lower().strip() == clean_t:
            svolte = max(0, (int(r[5]) if len(r) > 5 and r[5].isdigit() else 0) - 1)
            da_pagare = max(0, (int(r[6]) if len(r) > 6 and r[6].isdigit() else 0) - 1)
            sheet.update_cell(idx, 6, svolte)
            sheet.update_cell(idx, 7, da_pagare)
            return True
    return False

def reset_schedule_for_week(teacher_name: str, auth_email: str):
    try:
        from app.services import redis_service
        redis_service.save_teacher_schedule_db(teacher_name, [])
    except Exception as e_red:
        print(f"[SCHEDULE_SERVICE] Errore reset orario Redis: {e_red}")

    sheet = get_or_create_teacher_sheet(teacher_name)
    data = sheet.get_all_values()
    col_indices = [DAY_MAP[g] + 1 for g in CANONICAL_DAYS]
    for r in range(1, len(data)):
        for c in col_indices:
            if c < len(data[r]):
                data[r][c] = ""
    sheet.update(data, "A1")

    ss_main = get_main_spreadsheet()
    for r in ss_main.worksheet("Insegnanti").get_all_values()[1:]:
        if len(r) > 7 and r[1].lower().strip() == auth_email.lower().strip() and r[7]:
            sync_schedules_to_calendar(r[7], teacher_name, [])
            break

def sync_all_teachers_to_calendar() -> List[Dict]:
    ss_main = get_main_spreadsheet()
    ss_schedule = get_schedule_spreadsheet()

    studenti = ss_main.worksheet("Studenti").get_all_values()[1:]
    nomi_map = {r[1].lower().strip(): f"{r[2]} {r[3]}".strip() for r in studenti if len(r) >= 4 and r[1]}

    insegnanti = ss_main.worksheet("Insegnanti").get_all_values()[1:]
    results = []

    day_columns = [
        ("Lunedì", 0, 1),
        ("Martedì", 2, 3),
        ("Mercoledì", 4, 5),
        ("Giovedì", 6, 7),
        ("Venerdì", 8, 9),
        ("Sabato", 10, 11)
    ]

    for r in insegnanti:
        if len(r) > 7 and r[7]:
            calendar_id = r[7]
            teacher_name = f"{r[2]} {r[3]}".strip() if len(r) >= 4 else ""
            if not teacher_name:
                continue
            try:
                sheet = ss_schedule.worksheet(teacher_name)
                matrix = sheet.get_all_values()
                schedules = []
                for g, col_ora, col_em in day_columns:
                    for row_idx in range(1, len(matrix)):
                        if col_ora < len(matrix[row_idx]) and matrix[row_idx][col_ora]:
                            ora = matrix[row_idx][col_ora].strip()
                            email = matrix[row_idx][col_em].strip() if col_em < len(matrix[row_idx]) else ""
                            if ora:
                                ems = [e.strip() for e in email.split(",") if e.strip()]
                                nomi = [nomi_map.get(e.lower().strip(), "") for e in ems]
                                schedules.append({
                                    "giorno": g,
                                    "ora": ora,
                                    "email": email,
                                    "nome": ",".join(nomi)
                                })
                sync_schedules_to_calendar(calendar_id, teacher_name, schedules)
                results.append({"teacher": teacher_name, "status": "synced", "count": len(schedules)})
            except Exception as e:
                results.append({"teacher": teacher_name, "status": "error", "error": str(e)})

    return results
