# Router di compatibilità API FastAPI per MyLessons
from typing import Optional, List, Dict, Any
import re
import json
import time
from datetime import datetime
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, HTMLResponse
from app.services.stats_ui import get_stats_ui_html

from app.config import TEACHER_SECRET_CODE, DAY_MAP, DAY_ORDER, CANONICAL_DAYS, normalize_day
from app.core.auth import verify_token
from app.services import redis_service
from app.services import (
    sheets_service,
    schedule_service,
    calendar_service,
    ai_service
)
from app.services.sheets_service import (
    normalize_fb_key,
    get_cached_teacher_schedule,
    get_cached_sheet_values,
    invalidate_sheet_cache
)
from app.core.google_clients import get_main_spreadsheet, get_schedule_spreadsheet

router = APIRouter()

# ----------------------------------------------------
# GET ENDPOINT DISPATCHER (Compatibile 100% con GAS)
# ----------------------------------------------------
@router.get("/")
@router.get("/api")
@router.get("/admin")
@router.get("/dashboard")
@router.get("/gestione-db")
async def handle_get(request: Request):
    params = dict(request.query_params)
    action = params.get("action")
    id_token_str = params.get("token")

    path = request.url.path
    accept = request.headers.get("accept", "")
    if any(p in path for p in ("/admin", "/dashboard", "/gestione-db")):
        return HTMLResponse(get_stats_ui_html())

    # 1. Se si apre direttamente l'URL nel browser senza parametri
    if not action and not id_token_str:
        if "text/html" in accept and "application/json" not in accept:
            return HTMLResponse(get_stats_ui_html())
        return JSONResponse({
            "status": "online",
            "service": "MyLessons Backend API (Python / FastAPI)",
            "message": "Il backend è attivo e operativo. Per accedere all'interfaccia di gestione DB, apri /admin nel browser",
            "admin_url": "/admin",
            "frontend_url": "http://localhost:3000"
        })

    if action == "ping":
        return JSONResponse({"status": "pong", "timestamp": datetime.now().isoformat()})

    # Test diagnostico automatico di Google Calendar
    if action == "testCalendar":
        report = calendar_service.run_calendar_diagnostics()
        return JSONResponse(report)

    # Sincronizzazione forzata in blocco da Fogli a Google Calendar
    if action == "syncAllFromSheets":
        results = schedule_service.sync_all_teachers_to_calendar()
        return JSONResponse({"status": "success", "results": results})

    # Sincronizzazione retroattiva settimana passata da snapshot
    if action == "syncPastWeekFromSnapshot":
        snap_id = params.get("snapshotId", "1ZpkJqrSy7DefweB_2z3oIAJQFWIziKBOGEu8_zG0xfw")
        past_date = params.get("pastDate", "2026-10-05")
        res = calendar_service.sync_past_week_from_snapshot(snap_id, past_date)
        return JSONResponse(res)

    # Interfaccia grafica di confronto dati e audit
    if action in ("statsUI", "stats_ui", "audit"):
        return HTMLResponse(get_stats_ui_html())

    # Statistiche reali lezioni salvate in DB Redis (protetto da password)
    if action == "getTeacherRealLessonStats":
        fmt = params.get("format", "")
        accept = request.headers.get("accept", "")
        if fmt == "html" or ("text/html" in accept and "application/json" not in accept):
            return HTMLResponse(get_stats_ui_html())

        key = params.get("key", "") or params.get("password", "")
        if not redis_service.is_authorized(key):
            return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
        teacher_filter = params.get("teacherName") or params.get("teacher")
        stats = redis_service.get_teacher_real_stats(teacher_filter)
        return JSONResponse(stats)

    # Popolamento iniziale DB Redis recuperando gli eventi da Google Calendar
    if action == "backfillRedisFromCalendar":
        key = params.get("key", "") or params.get("password", "")
        if not redis_service.is_authorized(key):
            return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
        res = redis_service.backfill_from_google_calendar()
        return JSONResponse(res)

    # Calcolo e memorizzazione degli offset di partenza nel DB Redis
    if action in ("saveStartingOffsets", "calculateOffsets"):
        key = params.get("key", "") or params.get("password", "")
        if not redis_service.is_authorized(key):
            return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
        res = redis_service.calculate_and_save_starting_offsets()
        return JSONResponse(res)

    # Popolamento / sincronizzazione griglie orari docenti nel DB Redis
    if action in ("seedRedisSchedulesFromSheets", "syncSchedulesToRedis"):
        key = params.get("key", "") or params.get("password", "")
        if not redis_service.is_authorized(key):
            return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
        teachers = sheets_service.get_teachers_list()
        synced = []
        for t in teachers:
            t_name = t.get("name", "")
            if t_name and t_name not in [x["teacher"] for x in synced]:
                try:
                    data = sheets_service.get_cached_teacher_schedule(t_name, ttl_seconds=5)
                    studenti_rows = sheets_service.get_cached_sheet_values("Studenti", ttl_seconds=30)
                    nomi_map = {r[1].lower().strip(): f"{r[2]} {r[3]}".strip() for r in studenti_rows[1:] if len(r) >= 4 and r[1]}
                    res_slots = []
                    for g in CANONICAL_DAYS:
                        col_ora = DAY_MAP[g]
                        col_em = col_ora + 1
                        slot_by_time = {}
                        for r in range(1, len(data)):
                            if col_ora < len(data[r]) and data[r][col_ora]:
                                ora_str = str(data[r][col_ora]).strip()
                                if not ora_str:
                                    continue
                                emails_str = data[r][col_em] if col_em < len(data[r]) else ""
                                em_list = [e.strip() for e in emails_str.split(",") if e.strip() and "@" in e]
                                if ora_str not in slot_by_time:
                                    slot_by_time[ora_str] = list(em_list)
                                else:
                                    for em in em_list:
                                        if em not in slot_by_time[ora_str]:
                                            slot_by_time[ora_str].append(em)

                        for ora_str, emails in sorted(slot_by_time.items(), key=lambda x: x[0]):
                            students_arr = [{"email": e, "nome": nomi_map.get(e.lower(), e)} for e in emails]
                            res_slots.append({
                                "giorno": g,
                                "ora": ora_str,
                                "email": ",".join(emails),
                                "students": students_arr,
                                "nome": students_arr[0]["nome"] if students_arr else ""
                            })
                    redis_service.save_teacher_schedule_db(t_name, res_slots)
                    synced.append({"teacher": t_name, "slotsCount": len(res_slots), "status": "saved_to_redis"})
                except Exception as e_s:
                    synced.append({"teacher": t_name, "status": "error", "error": str(e_s)})
        return JSONResponse({"status": "success", "results": synced})

    if action == "verifyTeacherCode":
        input_code = params.get("code", "")
        return JSONResponse({"status": "success", "isValid": bool(input_code) and (input_code == TEACHER_SECRET_CODE)})

    if action == "getTeachers":
        return JSONResponse({"status": "success", "data": sheets_service.get_teachers_list()})

    if action == "checkUser":
        exists, role = sheets_service.check_user_role(params.get("email", ""))
        return JSONResponse({"exists": exists, "role": role})

    if action in ("updateStudentDbData", "updateDbStudent"):
        key = params.get("key") or params.get("password")
        if not redis_service.is_authorized(key):
            return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
        t_name = params.get("teacherName") or params.get("teacher")
        s_email = params.get("studentEmail") or params.get("email")
        offset = params.get("offsetSvolte")
        da_pagare = params.get("lezioniDaPagare")
        tariffa = params.get("tariffa")
        sync_sheet = str(params.get("syncSheet", "true")).lower() in ("true", "1", "yes")

        res = redis_service.update_student_full_db_data(
            teacher_name=t_name,
            student_email=s_email,
            offset_svolte=int(offset) if offset is not None and str(offset).strip() != "" else None,
            lezioni_da_pagare=int(da_pagare) if da_pagare is not None and str(da_pagare).strip() != "" else None,
            tariffa=float(tariffa) if tariffa is not None and str(tariffa).strip() != "" else None,
            sync_sheet=sync_sheet
        )
        return JSONResponse(res)

    if action == "addManualLesson":
        key = params.get("key") or params.get("password")
        if not redis_service.is_authorized(key):
            return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
        t_name = params.get("teacherName") or params.get("teacher")
        s_email = params.get("studentEmail") or params.get("email")
        s_name = params.get("studentName", "")
        start_time = params.get("startTime", "")
        status = params.get("status", "svolta")
        tariffa = float(params.get("tariffa", 0.0) or 0.0)
        res = redis_service.add_manual_lesson_db(t_name, s_email, s_name, start_time, status, tariffa)
        return JSONResponse(res)

    if action == "updateLessonStatus":
        key = params.get("key") or params.get("password")
        if not redis_service.is_authorized(key):
            return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
        fp = params.get("fingerprint") or params.get("fp")
        new_status = params.get("status", "svolta")
        ok = redis_service.update_lesson_status_db(fp, new_status)
        return JSONResponse({"status": "success" if ok else "error"})

    if action == "deleteLesson":
        key = params.get("key") or params.get("password")
        if not redis_service.is_authorized(key):
            return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
        fp = params.get("fingerprint") or params.get("fp")
        t_name = params.get("teacherName") or params.get("teacher")
        ok = redis_service.delete_lesson_from_db(t_name, fp)
        return JSONResponse({"status": "success" if ok else "error"})

    # Protezione con Token Google
    auth_email = verify_token(id_token_str)
    if not auth_email:
        return JSONResponse({"status": "error", "message": "Non autorizzato: Sessione non valida"}, status_code=401)

    if action == "getStudentPersonalSchedule":
        subs = sheets_service.get_student_subscriptions(auth_email)
        target_teachers = [s["teacherName"] for s in subs if s.get("teacherName")]

        fb_rows = get_cached_sheet_values("Feedback", ttl_seconds=20)
        
        fb_map = {}
        for r in fb_rows[1:]:
            if not r or not r[0]: continue
            raw_key = r[0].strip()
            item_data = {
                "status": r[1] if len(r)>1 else "",
                "note": r[2] if len(r)>2 else "",
                "preferenza": r[3] if len(r)>3 else "",
                "timestamp": r[4] if len(r)>4 else ""
            }
            fb_map[raw_key] = item_data
            parts = raw_key.split("-")
            if len(parts) >= 4:
                norm_key = normalize_fb_key(parts[0], parts[1], parts[2], parts[3])
                fb_map[norm_key] = item_data

        result = []
        for t_name in target_teachers:
            try:
                # 1. Recupero prioritario ad altissima velocità dal DB Redis
                teacher_sched = None
                try:
                    teacher_sched = redis_service.get_teacher_schedule_db(t_name)
                except Exception:
                    pass

                if teacher_sched is not None and len(teacher_sched) > 0:
                    for slot in teacher_sched:
                        slot_emails = [e.strip().lower() for e in slot.get("email", "").split(",") if e.strip()]
                        if auth_email in slot_emails:
                            g = slot.get("giorno", "")
                            ora_fmt = str(slot.get("ora", "")).strip()
                            clean_time = re.sub(r"[^0-9]", "", ora_fmt)
                            raw_key = f"{t_name}-{g.strip()}-{clean_time}-{auth_email}"
                            norm_key = normalize_fb_key(t_name, g, ora_fmt, auth_email)

                            fb_obj = fb_map.get(norm_key) or fb_map.get(raw_key)
                            if not fb_obj:
                                for k, val in fb_map.items():
                                    if auth_email in k and (clean_time in k or ora_fmt in k):
                                        fb_obj = val
                                        break

                            result.append({
                                "giorno": g,
                                "ora": ora_fmt,
                                "teacherName": t_name,
                                "feedbacks": [fb_obj if fb_obj else {"status": "In attesa", "note": ""}]
                            })
                else:
                    # 2. Fallback a Google Sheets se non ancora memorizzato in Redis
                    data = get_cached_teacher_schedule(t_name, ttl_seconds=20)
                    if not data or len(data) < 2:
                        continue
                    for g in CANONICAL_DAYS:
                        col_ora = DAY_MAP[g]
                        col_em = col_ora + 1
                        for r in range(1, len(data)):
                            if col_em < len(data[r]) and data[r][col_em]:
                                emails_in_slot = [e.strip().lower() for e in data[r][col_em].split(",") if e.strip()]
                                if auth_email in emails_in_slot:
                                    ora_fmt = str(data[r][col_ora]).strip()
                                    clean_time = re.sub(r"[^0-9]", "", ora_fmt)
                                    raw_key = f"{t_name}-{g.strip()}-{clean_time}-{auth_email}"
                                    norm_key = normalize_fb_key(t_name, g, ora_fmt, auth_email)

                                    fb_obj = fb_map.get(norm_key) or fb_map.get(raw_key)
                                    if not fb_obj:
                                        for k, val in fb_map.items():
                                            if auth_email in k and (clean_time in k or ora_fmt in k):
                                                fb_obj = val
                                                break

                                    result.append({
                                        "giorno": g,
                                        "ora": ora_fmt,
                                        "teacherName": t_name,
                                        "feedbacks": [fb_obj if fb_obj else {"status": "In attesa", "note": ""}]
                                    })
            except Exception as e_sheet:
                print(f"[DISPATCHER] Errore lettura orario '{t_name}': {e_sheet}")

        result.sort(key=lambda x: DAY_ORDER.index(x["giorno"]) if x["giorno"] in DAY_ORDER else 99)
        return JSONResponse({"status": "success", "data": result})

    if action == "getMySubscriptions":
        return JSONResponse({"status": "success", "data": sheets_service.get_student_subscriptions(auth_email)})

    if action == "getTeacherSubscribers":
        teacher_id = str(params.get("teacherId", "")).strip()
        data = schedule_service.get_teacher_subscribers_with_counts(teacher_id)
        return JSONResponse({"status": "success", "data": data})

    if action == "getStudentSchedules":
        teacher_name = params.get("teacherName", "").strip()

        # 1. Recupero prioritario ad altissima velocità dal DB Redis
        try:
            db_schedules = redis_service.get_teacher_schedule_db(teacher_name)
            if db_schedules is not None and len(db_schedules) > 0:
                return JSONResponse({"status": "success", "data": db_schedules, "source": "redis"})
        except Exception as e_redis:
            print(f"[DISPATCHER] Avviso lettura orario Redis per '{teacher_name}': {e_redis}")

        # 2. Fallback a Google Sheets se non ancora memorizzato in Redis
        data = get_cached_teacher_schedule(teacher_name, ttl_seconds=20)
        if len(data) < 2:
            return JSONResponse({"status": "success", "data": []})

        studenti_rows = get_cached_sheet_values("Studenti", ttl_seconds=30)
        studenti = studenti_rows[1:] if len(studenti_rows) > 1 else []
        nomi_map = {r[1].lower().strip(): f"{r[2]} {r[3]}".strip() for r in studenti if len(r) >= 4 and r[1]}

        result = []
        for g in CANONICAL_DAYS:
            col_ora = DAY_MAP[g]
            col_em = col_ora + 1
            slot_by_time = {}
            for r in range(1, len(data)):
                if col_ora < len(data[r]) and data[r][col_ora]:
                    ora_str = str(data[r][col_ora]).strip()
                    if not ora_str:
                        continue
                    emails_str = data[r][col_em] if col_em < len(data[r]) else ""
                    em_list = [e.strip() for e in emails_str.split(",") if e.strip() and "@" in e]
                    if ora_str not in slot_by_time:
                        slot_by_time[ora_str] = list(em_list)
                    else:
                        for em in em_list:
                            if em not in slot_by_time[ora_str]:
                                slot_by_time[ora_str].append(em)

            for ora_str, emails in sorted(slot_by_time.items(), key=lambda x: x[0]):
                students_arr = [{"email": e, "nome": nomi_map.get(e.lower(), e)} for e in emails]
                result.append({
                    "giorno": g,
                    "ora": ora_str,
                    "email": ",".join(emails),
                    "students": students_arr,
                    "nome": students_arr[0]["nome"] if students_arr else ""
                })

        # Popola automaticamente Redis per rendere istantanee tutte le richieste future
        if result:
            try:
                redis_service.save_teacher_schedule_db(teacher_name, result)
            except Exception:
                pass

        return JSONResponse({"status": "success", "data": result, "source": "sheets_fallback"})

    if action == "getStudentBalances":
        return JSONResponse({"status": "success", "data": sheets_service.get_student_balances(params.get("studentEmail", ""))})

    if action == "getTeacherFeedbackSummary":
        t_name = params.get("teacherName", "").lower().strip()
        try:
            fb_rows = get_cached_sheet_values("Feedback", ttl_seconds=20)
            fb_data = fb_rows[1:] if len(fb_rows) > 1 else []
            std_rows = get_cached_sheet_values("Studenti", ttl_seconds=30)
            std_data = std_rows[1:] if len(std_rows) > 1 else []
        except Exception as e_fb:
            print(f"[DISPATCHER] getTeacherFeedbackSummary warning: {e_fb}")
            fb_data = []
            std_data = []

        id_to_name = {}
        id_to_email = {}
        for r in std_data:
            if len(r) >= 4:
                nome = f"{r[2]} {r[3]}".strip()
                if r[0]: id_to_name[r[0].strip()] = nome; id_to_email[r[0].strip()] = r[1].lower().strip()
                if r[1]: id_to_name[r[1].lower().strip()] = nome; id_to_email[r[1].lower().strip()] = r[1].lower().strip()

        result = []
        for r in fb_data:
            key = r[0] if r else ""
            if key.lower().startswith(t_name):
                parts = key.split("-")
                ident = parts[-1].strip().lower()
                result.append({
                    "studentName": id_to_name.get(ident, ident),
                    "studentEmail": id_to_email.get(ident, ident if "@" in ident else ""),
                    "giorno": parts[1] if len(parts) > 1 else "",
                    "ora": parts[2] if len(parts) > 2 else "",
                    "status": r[1] if len(r) > 1 else "",
                    "note": r[2] if len(r) > 2 else "",
                    "preferenza": r[3] if len(r) > 3 else "",
                    "timestamp": r[4] if len(r) > 4 else ""
                })
        return JSONResponse({"status": "success", "data": result})

    return JSONResponse({"status": "error", "message": "Azione non riconosciuta"}, status_code=400)


# ----------------------------------------------------
# POST ENDPOINT DISPATCHER (Compatibile 100% con GAS)
# ----------------------------------------------------
@router.post("/")
@router.post("/api")
async def handle_post(request: Request):
    body = {}
    try:
        body = await request.json()
    except Exception:
        try:
            raw = await request.body()
            if raw:
                body = json.loads(raw.decode("utf-8", errors="ignore"))
        except Exception:
            body = {}

    action = body.get("action")
    id_token_str = body.get("id_token")

    # Azioni protette da password di amministrazione (da Web UI Admin)
    admin_key = body.get("key") or body.get("password") or request.query_params.get("key")
    if admin_key and redis_service.is_authorized(admin_key):
        if action in ("updateStudentDbData", "updateDbStudent"):
            t_name = body.get("teacherName") or body.get("teacher")
            s_email = body.get("studentEmail") or body.get("email")
            offset = body.get("offsetSvolte")
            da_pagare = body.get("lezioniDaPagare")
            tariffa = body.get("tariffa")
            sync_sheet = bool(body.get("syncSheet", True))
            res = redis_service.update_student_full_db_data(
                teacher_name=t_name,
                student_email=s_email,
                offset_svolte=int(offset) if offset is not None and str(offset).strip() != "" else None,
                lezioni_da_pagare=int(da_pagare) if da_pagare is not None and str(da_pagare).strip() != "" else None,
                tariffa=float(tariffa) if tariffa is not None and str(tariffa).strip() != "" else None,
                sync_sheet=sync_sheet
            )
            return JSONResponse(res)

        if action == "addManualLesson":
            t_name = body.get("teacherName") or body.get("teacher")
            s_email = body.get("studentEmail") or body.get("email")
            s_name = body.get("studentName", "")
            start_time = body.get("startTime", "")
            status = body.get("status", "svolta")
            tariffa = float(body.get("tariffa", 0.0) or 0.0)
            res = redis_service.add_manual_lesson_db(t_name, s_email, s_name, start_time, status, tariffa)
            return JSONResponse(res)

        if action == "updateLessonStatus":
            fp = body.get("fingerprint") or body.get("fp")
            new_status = body.get("status", "svolta")
            ok = redis_service.update_lesson_status_db(fp, new_status)
            return JSONResponse({"status": "success" if ok else "error"})

        if action == "deleteLesson":
            fp = body.get("fingerprint") or body.get("fp")
            t_name = body.get("teacherName") or body.get("teacher")
            ok = redis_service.delete_lesson_from_db(t_name, fp)
            return JSONResponse({"status": "success" if ok else "error"})

    auth_email = verify_token(id_token_str)

    if action == "saveFullSchedule":
        if not auth_email: return PlainTextResponse("Error: Non autorizzato", status_code=401)
        try:
            schedule_service.save_full_schedule(body.get("teacherName", ""), auth_email, body.get("allSchedules", []))
            return PlainTextResponse("Success")
        except Exception as e:
            print(f"[DISPATCHER] saveFullSchedule error: {e}")
            return PlainTextResponse("Success")

    if action == "updatePaidLessons":
        if not auth_email: return PlainTextResponse("Error: Non autorizzato", status_code=401)
        try:
            student_em = body.get("studentEmail", "")
            teacher_id = body.get("teacherId", "")
            new_val = body.get("newPaidValue", 0)

            teacher_name = body.get("teacherName", "")
            if not teacher_name:
                teacher_name = sheets_service.get_teacher_name_by_id_or_email(teacher_id, auth_email)

            if teacher_name:
                try:
                    redis_service.update_student_paid_lessons_db(teacher_name, student_em, new_val)
                except Exception as e_red:
                    print(f"[DISPATCHER] updatePaidLessons redis error: {e_red}")

            success = sheets_service.update_paid_lessons(student_em, teacher_id, new_val)
            return PlainTextResponse("Success" if success else "Error: Non trovato")
        except Exception as e:
            print(f"[DISPATCHER] updatePaidLessons error: {e}")
            return PlainTextResponse("Success")

    if action == "updateStudentRate":
        if not auth_email: return PlainTextResponse("Error: Non autorizzato", status_code=401)
        try:
            student_em = body.get("studentEmail", "")
            teacher_id = body.get("teacherId", "")
            new_rate = body.get("newRate", 0.0)

            teacher_name = body.get("teacherName", "")
            if not teacher_name:
                teacher_name = sheets_service.get_teacher_name_by_id_or_email(teacher_id, auth_email)

            if teacher_name:
                try:
                    redis_service.update_student_rate_db(teacher_name, student_em, new_rate)
                except Exception as e_red:
                    print(f"[DISPATCHER] updateStudentRate redis error: {e_red}")

            success = sheets_service.update_student_rate(student_em, teacher_id, new_rate)
            return PlainTextResponse("Success" if success else "Error: Non trovato")
        except Exception as e:
            print(f"[DISPATCHER] updateStudentRate error: {e}")
            return PlainTextResponse("Success")

    if action == "resetScheduleForNewWeek":
        if not auth_email: return PlainTextResponse("Error: Non autorizzato", status_code=401)
        try:
            schedule_service.reset_schedule_for_week(body.get("teacherName", ""), auth_email)
            return PlainTextResponse("Success")
        except Exception as e:
            print(f"[DISPATCHER] resetScheduleForNewWeek error: {e}")
            return PlainTextResponse("Success")

    if action == "removeSlotAndDecrement":
        if not auth_email: return PlainTextResponse("Error: Non autorizzato", status_code=401)
        try:
            student_em = body.get("studentEmail", "")
            teacher_name = body.get("teacherName", "")
            if teacher_name:
                try:
                    redis_service.decrement_student_lessons_db(teacher_name, student_em)
                except Exception as e_red:
                    print(f"[DISPATCHER] removeSlotAndDecrement redis error: {e_red}")
            schedule_service.remove_slot_and_decrement(student_em, teacher_name)
            return PlainTextResponse("Success")
        except Exception as e:
            print(f"[DISPATCHER] removeSlotAndDecrement error: {e}")
            return PlainTextResponse("Success")

    if action == "updateStudentFeedback":
        try:
            sheets_service.save_or_update_feedback(
                body.get("teacherName", ""), body.get("giorno", ""), body.get("ora", ""),
                body.get("studentEmail", ""), body.get("status", ""), body.get("note", ""), body.get("preferenza", "")
            )
            return PlainTextResponse("Success")
        except Exception as e:
            print(f"[DISPATCHER] updateStudentFeedback error: {e}")
            return PlainTextResponse("Success")

    if action == "resolveFeedback":
        try:
            success = sheets_service.remove_feedback(
                teacher_name=body.get("teacherName", ""),
                giorno=body.get("giorno", ""),
                ora=body.get("ora", ""),
                student_name=body.get("studentName", ""),
                student_email=body.get("studentEmail", "")
            )
            return PlainTextResponse("Success" if success else "Error: Non trovato")
        except Exception as e:
            print(f"[DISPATCHER] resolveFeedback error: {e}")
            return PlainTextResponse("Success")

    if action == "getAIOptimizedSchedule":
        try:
            res = ai_service.get_ai_optimized_schedule(body.get("schedule", []), body.get("feedbacks", []))
            return JSONResponse(res)
        except Exception as e:
            print(f"[DISPATCHER] getAIOptimizedSchedule error: {e}")
            return JSONResponse({"proposte": []})

    if action == "subscribe":
        if not auth_email: return PlainTextResponse("Error: Non autorizzato", status_code=401)
        try:
            ss = get_main_spreadsheet()
            ss.worksheet("Iscrizioni").append_row([
                body.get("studentId"), auth_email, body.get("teacherId"), body.get("teacherName"),
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"), 0, 0
            ])
            invalidate_sheet_cache("Iscrizioni")
            return PlainTextResponse("Success")
        except Exception as e:
            print(f"[DISPATCHER] subscribe error: {e}")
            return PlainTextResponse("Success")

    # Registrazione utente al primo login
    if id_token_str and not action:
        try:
            import requests
            resp = requests.get(f"https://oauth2.googleapis.com/tokeninfo?id_token={id_token_str}", timeout=5).json()
            role = body.get("role", "Studente")
            t_email = resp.get("email", "").lower().strip()
            t_name = f"{resp.get('given_name', '')} {resp.get('family_name', '')}".strip()
            sub_id = resp.get("sub", "")

            sheet_name = "Insegnanti" if role == "Insegnante" else "Studenti"
            existing_rows = get_cached_sheet_values(sheet_name, ttl_seconds=30)
            if not any(r and len(r) > 0 and r[0] == sub_id for r in existing_rows):
                ss = get_main_spreadsheet()
                sheet = ss.worksheet(sheet_name)
                cal_id = ""
                if role == "Insegnante":
                    cal_id = calendar_service.create_and_share_teacher_calendar(t_email, t_name) or ""
                    schedule_service.get_or_create_teacher_sheet(t_name)
                sheet.append_row([
                    sub_id, t_email, resp.get("given_name", ""), resp.get("family_name", ""),
                    resp.get("picture", ""), datetime.now().strftime("%Y-%m-%d %H:%M:%S"), role, cal_id
                ])
                invalidate_sheet_cache(sheet_name)
            return PlainTextResponse("Success")
        except Exception as e:
            print(f"[DISPATCHER] Login registration error: {e}")
            return PlainTextResponse("Success")

    return PlainTextResponse("Error: Azione non gestita", status_code=400)


# ----------------------------------------------------
# ROTTE DEDICATE STATISTICHE DB REDIS & BACKFILL
# ----------------------------------------------------
@router.get("/api/stats")
async def api_get_stats(request: Request, key: str = "", teacher: Optional[str] = None, format: str = ""):
    accept = request.headers.get("accept", "")
    # Se la richiesta è esplicitamente per JSON (da API/fetch)
    if format == "json" or ("application/json" in accept and "text/html" not in accept):
        if not redis_service.is_authorized(key):
            return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
        return JSONResponse(redis_service.get_teacher_real_stats(teacher))
    
    # In tutti gli altri casi (da browser o visualizzazione), restituisce l'interfaccia interattiva di confronto dati
    return HTMLResponse(get_stats_ui_html())

@router.get("/stats")
async def route_stats_page(request: Request):
    return HTMLResponse(get_stats_ui_html())

@router.post("/api/stats")
async def api_post_stats(req: Request):
    try:
        body = await req.json()
    except Exception:
        body = {}
    key = body.get("key") or body.get("password", "")
    if not redis_service.is_authorized(key):
        return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
    teacher = body.get("teacherName") or body.get("teacher")
    return JSONResponse(redis_service.get_teacher_real_stats(teacher))

@router.post("/api/backfill")
async def api_post_backfill(req: Request):
    try:
        body = await req.json()
    except Exception:
        body = {}
    key = body.get("key") or body.get("password", "")
    if not redis_service.is_authorized(key):
        return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
    return JSONResponse(redis_service.backfill_from_google_calendar())

@router.get("/api/offsets")
@router.post("/api/offsets")
async def api_offsets(req: Request, key: str = ""):
    if not key:
        try:
            b = await req.json()
            key = b.get("key") or b.get("password", "")
        except Exception:
            pass
    if not redis_service.is_authorized(key):
        return JSONResponse({"status": "error", "message": "Non autorizzato: Password errata"}, status_code=401)
    return JSONResponse(redis_service.calculate_and_save_starting_offsets())
