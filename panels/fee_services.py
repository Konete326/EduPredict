import os, re, time, uuid
from datetime import datetime, timezone
from pathlib import Path
from dateutil.relativedelta import relativedelta
from django.conf import settings
from pymongo import UpdateOne
from core.cloudinary_services import is_cloudinary_configured, upload_academic_attachment
from core.db import (
    classroom_messages_col, courses_col, fee_records_col, fee_reminders_log_col,
    get_cached, invalidate_cache, notifications_col, predictions_col,
    semesters_col, student_records_col, users_col,
)
from panels.name_utils import build_person_name_maps, resolve_person_name

MONTHLY_FEE_AMOUNT = 7500
_REMINDER_CACHE_KEY = "fee:reminder:29th_guard"
_REMINDER_TTL = 120.0
_PROOF_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".pdf"}
_MAX_PROOF_BYTES = 5 * 1024 * 1024
_STATUS_MAP = {"PAID": ("Paid", "success"), "OVERDUE": ("Overdue", "danger"), "PENDING_VERIFY": ("Pending Verify", "warning"), "UNPAID": ("Unpaid", "warning")}
_RISK_MAP = {"HIGH": ("HIGH", "danger"), "MEDIUM": ("MEDIUM", "warning"), "LOW": ("LOW", "success")}

def _current_month_str():
    return datetime.now(timezone.utc).strftime("%Y-%m")

def _student_monthly_fee(user_doc):
    try:
        val = int((user_doc or {}).get("monthly_fee") or 0)
    except (TypeError, ValueError):
        val = 0
    return val if val > 0 else MONTHLY_FEE_AMOUNT

def get_student_monthly_fee(user_id="", student_id=""):
    clauses = ([{"user_id": user_id}] if user_id else []) + ([{"student_id": student_id}] if student_id else [])
    doc = users_col().find_one({"$or": clauses}, {"_id": 0, "monthly_fee": 1}) if clauses else None
    return _student_monthly_fee(doc)

def _semester_label_map():
    out = {}
    try:
        for s in semesters_col().find({}, {"_id": 0, "semester_id": 1, "program_name": 1, "semester_name": 1, "semester_number": 1}):
            sid = str(s.get("semester_id") or "").strip()
            if sid:
                sname = str(s.get("semester_name") or f"Semester {s.get('semester_number') or 1}").strip()
                out[sid] = f"{str(s.get('program_name') or 'BSCS').strip()} · {sname}"
    except Exception:
        pass
    return out

def _student_academic_meta():
    meta = {}
    try:
        for rec in student_records_col().find({"is_training_dataset": {"$ne": True}}, {"_id": 0, "student_id": 1, "course_code": 1, "semester_id": 1}):
            sid = str(rec.get("student_id") or "").strip()
            if sid:
                meta[sid] = {"course_code": str(rec.get("course_code") or "GENERAL").strip().upper(), "semester_id": str(rec.get("semester_id") or "").strip()}
    except Exception:
        pass
    return meta

def ensure_student_fee_records(target_month=None):
    cur_month = _current_month_str()
    billing_month = target_month or cur_month
    try:
        year, mon = int(billing_month[:4]), int(billing_month[5:7])
    except (ValueError, IndexError):
        return 0
    due_date = f"{year}-{mon:02d}-05"
    students = list(users_col().find({"role": "STUDENT", "is_active": {"$ne": False}}, {"_id": 0, "user_id": 1, "student_id": 1, "full_name": 1, "semester_id": 1, "course_code": 1, "monthly_fee": 1}))
    name_maps, acad_meta, sem_map = build_person_name_maps(), _student_academic_meta(), _semester_label_map()
    unpaid_existing = {}
    try:
        for fd in fee_records_col().find({"status": {"$in": ["UNPAID", "OVERDUE"]}}, {"_id": 0, "student_id": 1, "amount": 1, "semester_label": 1, "course_code": 1}):
            unpaid_existing.setdefault(str(fd.get("student_id") or "").strip(), []).append(fd)
    except Exception:
        pass
    ops, sync_students = [], []
    for s in students:
        uid, sid = str(s.get("user_id") or "").strip(), str(s.get("student_id") or s.get("user_id") or "").strip()
        if not sid:
            continue
        m = acad_meta.get(sid) or {}
        sem_id = str(s.get("semester_id") or m.get("semester_id") or "").strip()
        sem_label, course_code = sem_map.get(sem_id) or sem_id or "", str(s.get("course_code") or m.get("course_code") or "GENERAL").strip().upper()
        student_fee, fee_id = _student_monthly_fee(s), f"FEE-{sid}-{billing_month}"
        doc = {
            "fee_id": fee_id, "student_id": sid, "user_id": uid, "student_name": resolve_person_name(sid, uid, s.get("full_name"), name_maps=name_maps),
            "semester_id": sem_id, "semester_label": sem_label, "course_code": course_code, "billing_month": billing_month,
            "amount": student_fee, "paid_amount": 0, "due_date": due_date, "status": "UNPAID",
            "payment_method": None, "transaction_ref": None, "proof_url": "", "proof_name": "", "paid_at": None, "verified_by": None,
        }
        ops.append(UpdateOne({"fee_id": fee_id}, {"$setOnInsert": doc}, upsert=True))
        if any(int(x.get("amount") or 0) != student_fee or str(x.get("semester_label") or "") != sem_label or str(x.get("course_code") or "") != course_code for x in unpaid_existing.get(sid, [])):
            sync_students.append((sid, {"amount": student_fee, "semester_id": sem_id, "semester_label": sem_label, "course_code": course_code}))
    if ops:
        try:
            fee_records_col().bulk_write(ops, ordered=False)
        except Exception:
            for op in ops:
                try: fee_records_col().update_one(op._filter, op._doc, upsert=True)
                except Exception: pass
    for sid, fields in sync_students:
        try: fee_records_col().update_many({"student_id": sid, "status": {"$in": ["UNPAID", "OVERDUE"]}}, {"$set": fields})
        except Exception: pass
    try: fee_records_col().update_many({"billing_month": {"$lt": cur_month}, "status": "UNPAID"}, {"$set": {"status": "OVERDUE"}})
    except Exception: pass
    invalidate_cache("fee:")
    return len(ops)

def get_fee_kpis(month_filter=None):
    query, col = ({"billing_month": month_filter} if (month_filter and month_filter != "ALL") else {}), fee_records_col()
    collected = sum(int(d.get("paid_amount") or d.get("amount") or MONTHLY_FEE_AMOUNT) for d in col.find({**query, "status": "PAID"}, {"_id": 0, "paid_amount": 1, "amount": 1}))
    pending_pkr = sum(int(d.get("amount") or MONTHLY_FEE_AMOUNT) for d in col.find({**query, "status": {"$in": ["UNPAID", "PENDING_VERIFY"]}}, {"_id": 0, "amount": 1}))
    overdue_count, unpaid_count = col.count_documents({**query, "status": "OVERDUE"}), col.count_documents({**query, "status": "UNPAID"})
    return {"total_students": col.count_documents(query), "collected_pkr": collected, "pending_pkr": pending_pkr, "collected_display": f"Rs. {collected:,}", "pending_display": f"Rs. {pending_pkr:,}", "unpaid_count": unpaid_count + overdue_count, "overdue_count": overdue_count}

def get_fee_records_list(month_filter=None, status_filter=None):
    query = {**({"billing_month": month_filter} if (month_filter and month_filter != "ALL") else {}), **({"status": status_filter} if (status_filter and status_filter != "ALL") else {})}
    docs = list(fee_records_col().find(query, {"_id": 0}).sort("billing_month", -1).limit(300))
    name_maps, sem_map = build_person_name_maps(), _semester_label_map()
    for d in docs:
        sid, uid, sem_id = str(d.get("student_id") or "").strip(), str(d.get("user_id") or "").strip(), str(d.get("semester_id") or "").strip()
        d["student_name"] = resolve_person_name(sid, uid, d.get("student_name"), name_maps=name_maps)
        d["semester_label"] = str(d.get("semester_label") or sem_map.get(sem_id) or sem_id or "-")
        d["amount"] = int(d.get("amount") or MONTHLY_FEE_AMOUNT)
    return docs

def mark_fee_status(fee_id, new_status, actor_name="Admin"):
    if new_status not in ("PAID", "UNPAID", "OVERDUE", "PENDING_VERIFY"):
        return False, "Invalid status."
    rec = fee_records_col().find_one({"fee_id": fee_id}, {"_id": 0, "amount": 1})
    amt, update = int((rec or {}).get("amount") or MONTHLY_FEE_AMOUNT), {"status": new_status}
    if new_status == "PAID":
        update.update({"paid_amount": amt, "paid_at": datetime.now(timezone.utc), "verified_by": actor_name})
    elif new_status == "UNPAID":
        update.update({"paid_amount": 0, "paid_at": None, "verified_by": None})
    if fee_records_col().update_one({"fee_id": fee_id}, {"$set": update}).matched_count:
        try:
            from analytics.ml_engine import run_prediction_pipeline
            run_prediction_pipeline(persist=True)
        except Exception:
            pass
        invalidate_cache()
        return True, None
    return False, "Fee record not found."

def _save_fee_proof(proof_file):
    orig_name = Path(str(getattr(proof_file, "name", "") or "proof")).name
    ext = os.path.splitext(orig_name)[1].lower()
    if ext not in _PROOF_EXTS:
        return "", "", "Payment proof must be an image (JPG, PNG, WEBP, GIF) or PDF."
    size = getattr(proof_file, "size", None)
    if size is None and hasattr(proof_file, "seek") and hasattr(proof_file, "tell"):
        pos = proof_file.tell(); proof_file.seek(0, os.SEEK_END); size = proof_file.tell(); proof_file.seek(pos)
    if not size or int(size) <= 0:
        return "", "", "Selected payment proof file is empty."
    if int(size) > _MAX_PROOF_BYTES:
        return "", "", "Payment proof must be 5 MB or smaller."
    if is_cloudinary_configured():
        url, _fn, _img, err = upload_academic_attachment(proof_file, folder="edupredict/fees", max_bytes=_MAX_PROOF_BYTES)
        if url:
            return url, orig_name, None
        if err and any(k in err.lower() for k in ("unsupported", "empty", "exceeds")):
            return "", "", err
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", orig_name).strip("_") or f"proof{ext}"
    upload_dir = Path(settings.BASE_DIR) / "static" / "uploads" / "fees"
    upload_dir.mkdir(parents=True, exist_ok=True)
    stored = f"{uuid.uuid4().hex[:8]}_{safe_name}"
    if hasattr(proof_file, "seek"):
        proof_file.seek(0)
    with (upload_dir / stored).open("wb") as fh:
        for chunk in (proof_file.chunks() if hasattr(proof_file, "chunks") else [proof_file.read()]):
            fh.write(chunk)
    return f"/static/uploads/fees/{stored}", orig_name, None

def student_submit_fee(fee_id, payment_method, transaction_ref, student_user_id, student_id="", proof_file=None):
    method, ref = str(payment_method or "").strip(), str(transaction_ref or "").strip()
    if not method or not ref:
        return False, "Payment method and transaction reference are required."
    owners = ([{"user_id": student_user_id}] if student_user_id else []) + ([{"student_id": student_id}] if student_id else [])
    rec = fee_records_col().find_one({"fee_id": fee_id, "$or": owners}, {"_id": 0}) if owners else None
    if not rec:
        return False, "Fee record not found or access denied."
    updates = {"status": "PENDING_VERIFY", "payment_method": method, "transaction_ref": ref, "paid_at": datetime.now(timezone.utc)}
    if proof_file and getattr(proof_file, "name", ""):
        p_url, p_name, p_err = _save_fee_proof(proof_file)
        if p_err:
            return False, p_err
        updates["proof_url"], updates["proof_name"] = p_url, p_name
    fee_records_col().update_one({"fee_id": fee_id}, {"$set": updates})
    amt = int(rec.get("amount") or MONTHLY_FEE_AMOUNT)
    try:
        notifications_col().insert_one({"target_role": "ADMIN", "target_user_id": "ADMIN", "title": "Fee Payment Submitted", "message": f"Student {rec.get('student_name', student_user_id)} submitted Rs. {amt:,} for {rec.get('billing_month')} via {method}. Ref: {ref}", "severity": "INFO", "is_read": False, "target_url": "/admin-panel/fees/", "created_at": datetime.now(timezone.utc)})
    except Exception:
        pass
    invalidate_cache()
    return True, None

def notify_student_fee_reminder(student_id, billing_month, due_date, actor_name="Admin", amount=None, course_code="", semester_label=""):
    student = users_col().find_one({"$or": [{"student_id": student_id}, {"user_id": student_id}]}, {"_id": 0, "user_id": 1, "student_id": 1, "full_name": 1, "monthly_fee": 1, "course_code": 1, "semester_id": 1}) or {}
    uid = str(student.get("user_id") or student_id).strip()
    name = resolve_person_name(student_id, uid, student.get("full_name"))
    amt = int(amount) if (amount is not None and int(amount) > 0) else _student_monthly_fee(student)
    cc = str(course_code or student.get("course_code") or "").strip().upper()
    sem_lbl = str(semester_label or _semester_label_map().get(str(student.get("semester_id") or "").strip()) or "").strip()
    ctx = " · ".join(p for p in (cc if cc and cc != "GENERAL" else "", sem_lbl if sem_lbl and sem_lbl != "-" else "") if p)
    try:
        notifications_col().insert_one({"target_role": "STUDENT", "target_user_id": uid, "student_id": student_id, "title": f"Monthly Fee Reminder - Rs. {amt:,}", "message": f"Dear {name}{f' ({ctx})' if ctx else ''}, your monthly fee of Rs. {amt:,} for {billing_month} is due on {due_date}. Please pay at /student-panel/fees/ to avoid High-Risk status.", "severity": "WARNING", "is_read": False, "target_url": "/student-panel/fees/", "sender_name": actor_name, "created_at": datetime.now(timezone.utc)})
    except Exception:
        pass

def _active_course_groups():
    groups = set()
    try: groups.update(str(c.get("course_code") or "").strip().upper() for c in courses_col().find({"status": {"$ne": "INACTIVE"}}, {"_id": 0, "course_code": 1}) if str(c.get("course_code") or "").strip())
    except Exception: pass
    try: groups.update(str(gid or "").strip().upper() for gid in classroom_messages_col().distinct("group_id") if str(gid or "").strip())
    except Exception: pass
    return sorted(groups)

def _insert_fee_chat_msg(gid, sender_role, sender_name, text, billing_month, due_date, now, amount=MONTHLY_FEE_AMOUNT):
    try:
        classroom_messages_col().insert_one({
            "msg_id": f"MSG-{uuid.uuid4().hex[:10].upper()}", "group_id": gid, "course_code": gid, "sender_user_id": sender_role,
            "sender_role": sender_role, "sender_name": sender_name, "msg_type": "FEE_REMINDER", "text": text,
            "fee_reminder": {"title": "Monthly Fee Reminder", "amount": int(amount or MONTHLY_FEE_AMOUNT), "billing_month": billing_month, "due_date": due_date},
            "read_by": [], "deleted_for": [], "deleted_for_all": False, "created_at": now,
        })
    except Exception:
        pass

def run_monthly_fee_reminder_cycle(force=False, triggered_by="System"):
    now = datetime.now(timezone.utc)
    if not force and now.day < 29:
        return {"skipped": True, "reason": "Not the 29th yet."}
    current_month, next_dt = now.strftime("%Y-%m"), now + relativedelta(months=1)
    next_month, cycle_key = next_dt.strftime("%Y-%m"), f"{now.strftime('%Y-%m')}->{next_dt.strftime('%Y-%m')}"
    if not force and fee_reminders_log_col().find_one({"cycle_key": cycle_key}):
        return {"skipped": True, "reason": "Cycle already sent.", "cycle_key": cycle_key}
    ensure_student_fee_records(next_month)
    due_date_str = f"{next_dt.year}-{next_dt.month:02d}-01"
    unpaid_docs = list(fee_records_col().find({"$or": [{"billing_month": next_month, "status": {"$in": ["UNPAID", "OVERDUE"]}}, {"billing_month": current_month, "status": "OVERDUE"}]}, {"_id": 0}))
    if not unpaid_docs:
        return {"skipped": True, "reason": "All students have already paid their monthly fees.", "students_notified": 0, "groups_notified": 0}
    name_maps, acad_meta, sem_map, unpaid_by_sid = build_person_name_maps(), _student_academic_meta(), _semester_label_map(), {}
    for fd in unpaid_docs:
        sid = str(fd.get("student_id") or "").strip()
        if not sid or sid in unpaid_by_sid:
            continue
        m = acad_meta.get(sid) or {}
        sem_id = str(fd.get("semester_id") or m.get("semester_id") or "").strip()
        unpaid_by_sid[sid] = {
            "student_id": sid, "student_name": resolve_person_name(sid, str(fd.get("user_id") or "").strip(), fd.get("student_name"), name_maps=name_maps),
            "course_code": str(fd.get("course_code") or m.get("course_code") or "GENERAL").strip().upper(),
            "semester_label": str(fd.get("semester_label") or sem_map.get(sem_id) or sem_id or "").strip(),
            "billing_month": str(fd.get("billing_month") or next_month), "amount": int(fd.get("amount") or MONTHLY_FEE_AMOUNT),
        }
    for sid in sorted(unpaid_by_sid):
        u = unpaid_by_sid[sid]
        notify_student_fee_reminder(sid, u["billing_month"], due_date_str, actor_name=triggered_by, amount=u["amount"], course_code=u["course_code"], semester_label=u["semester_label"])
    active_groups, by_course, groups_notified = set(_active_course_groups()), {}, 0
    for u in unpaid_by_sid.values():
        cc = u["course_code"]
        if cc in active_groups and (cc != "GENERAL" or courses_col().find_one({"course_code": "GENERAL"}, {"_id": 1}) is not None):
            by_course.setdefault(cc, []).append(u)
    for cc, stu_list in sorted(by_course.items()):
        sems = sorted({x["semester_label"] for x in stu_list if x["semester_label"] and x["semester_label"] != "-"})
        sem_txt = f" · {' / '.join(sems)}" if sems else ""
        names_txt = ", ".join(x["student_name"] for x in sorted(stu_list, key=lambda i: i["student_name"]))
        _insert_fee_chat_msg(cc, "ADMIN", "Admin", f"Fee Reminder ({cc}{sem_txt}): Unpaid students — {names_txt}. Please clear your monthly fee by {due_date_str}.", next_month, due_date_str, now, amount=stu_list[0]["amount"])
        groups_notified += 1
    try: fee_reminders_log_col().insert_one({"cycle_key": cycle_key, "current_month": current_month, "next_month": next_month, "triggered_by": triggered_by, "students_notified": len(unpaid_by_sid), "groups_notified": groups_notified, "sent_at": now, "forced": force})
    except Exception: pass
    invalidate_cache()
    return {"skipped": False, "cycle_key": cycle_key, "students_notified": len(unpaid_by_sid), "groups_notified": groups_notified, "next_month": next_month}

def maybe_run_29th_fee_reminders():
    if datetime.now(timezone.utc).day < 29:
        return
    def _run():
        try: run_monthly_fee_reminder_cycle(force=False, triggered_by="Auto-29th")
        except Exception: pass
        return time.monotonic()
    get_cached(_REMINDER_CACHE_KEY, _run, ttl=_REMINDER_TTL)

def _staff_fee_row(sid, uid, name_cand, course_cand, sem_cand, fdoc, pdoc, name_maps, sem_map, current_month, fallback_amt):
    sem_id = str(fdoc.get("semester_id") or sem_cand or "").strip()
    return {
        "student_id": sid, "student_name": resolve_person_name(sid, uid, name_cand, name_maps=name_maps),
        "course_code": str(fdoc.get("course_code") or course_cand or "GENERAL").strip().upper(),
        "semester_id": sem_id, "semester_label": str(fdoc.get("semester_label") or sem_map.get(sem_id) or sem_id or "-"),
        "amount": int(fdoc.get("amount") or fallback_amt), "fee_status": str(fdoc.get("status") or "UNPAID"),
        "fee_id": str(fdoc.get("fee_id") or ""), "payment_method": fdoc.get("payment_method") or "",
        "transaction_ref": fdoc.get("transaction_ref") or "", "proof_url": str(fdoc.get("proof_url") or ""),
        "proof_name": str(fdoc.get("proof_name") or ""), "risk_level": str(pdoc.get("risk_level") or "PENDING"),
        "dropout_risk_score": float(pdoc.get("dropout_risk_score") or 0.0), "billing_month": current_month,
    }

def get_teacher_fee_rows(teacher_user):
    from panels.teacher_services import _teacher_student_query
    user_dict = teacher_user if isinstance(teacher_user, dict) else {"user_id": str(teacher_user or ""), "role": "TEACHER"}
    current_month, scoped_sids = _current_month_str(), set()
    name_maps, acad_meta, sem_map = build_person_name_maps(), _student_academic_meta(), _semester_label_map()
    try: scoped_sids = {str(rec.get("student_id") or "").strip() for rec in student_records_col().find(_teacher_student_query(user_dict), {"_id": 0, "student_id": 1}) if str(rec.get("student_id") or "").strip()}
    except Exception: pass
    students = list(users_col().find({"role": "STUDENT", "is_active": {"$ne": False}}, {"_id": 0, "user_id": 1, "student_id": 1, "full_name": 1, "monthly_fee": 1, "semester_id": 1, "course_code": 1}))
    fee_map = {str(f.get("student_id") or "").strip(): f for f in fee_records_col().find({"billing_month": current_month}, {"_id": 0})}
    pred_map = {str(p.get("student_id") or "").strip(): p for p in predictions_col().find({}, {"_id": 0, "student_id": 1, "risk_level": 1})}
    rows = []
    for s in students:
        uid, sid = str(s.get("user_id") or "").strip(), str(s.get("student_id") or s.get("user_id") or "").strip()
        if sid and (not scoped_sids or sid in scoped_sids):
            m = acad_meta.get(sid) or {}
            rows.append(_staff_fee_row(sid, uid, s.get("full_name"), s.get("course_code") or m.get("course_code"), s.get("semester_id") or m.get("semester_id"), fee_map.get(sid) or {}, pred_map.get(sid) or {}, name_maps, sem_map, current_month, _student_monthly_fee(s)))
    return rows

def send_teacher_student_fee_reminder(student_id, course_code="", actor_name="Teacher", ping_chat=False):
    now, current_month = datetime.now(timezone.utc), _current_month_str()
    fdoc = fee_records_col().find_one({"student_id": student_id, "billing_month": current_month}, {"_id": 0}) or {}
    if str(fdoc.get("status") or "").upper() == "PAID":
        return False
    due_str, sem_map, name_maps = f"{now.year}-{now.month:02d}-05", _semester_label_map(), build_person_name_maps()
    cc = str(course_code or fdoc.get("course_code") or "").strip().upper()
    sem_lbl = str(fdoc.get("semester_label") or sem_map.get(str(fdoc.get("semester_id") or "").strip()) or "").strip()
    amt = int(fdoc.get("amount") or get_student_monthly_fee(student_id=student_id))
    stu_name = resolve_person_name(student_id, str(fdoc.get("user_id") or ""), fdoc.get("student_name"), name_maps=name_maps)
    notify_student_fee_reminder(student_id, current_month, due_str, actor_name=actor_name, amount=amt, course_code=cc, semester_label=sem_lbl)
    if ping_chat and cc and cc != "GENERAL":
        sem_txt = f" · {sem_lbl}" if sem_lbl and sem_lbl != "-" else ""
        _insert_fee_chat_msg(cc, "TEACHER", actor_name, f"Fee Reminder ({cc}{sem_txt}): {stu_name}, please clear your monthly fee of Rs. {amt:,} by {due_str}.", current_month, due_str, now, amount=amt)
    invalidate_cache()
    return True

def alert_staff_about_unpaid_fee(student_id, actor_name="Teacher"):
    name, amt, now = resolve_person_name(student_id, "", name_maps=build_person_name_maps()), get_student_monthly_fee(student_id=student_id), datetime.now(timezone.utc)
    for role in ("ADMIN", "ANALYST"):
        try: notifications_col().insert_one({"target_role": role, "target_user_id": role, "title": f"Teacher Fee Alert: {name} ({student_id})", "message": f"Teacher {actor_name} flagged {name} ({student_id}) for unpaid monthly fee (Rs. {amt:,}).", "severity": "WARNING", "is_read": False, "target_url": "/admin-panel/fees/" if role == "ADMIN" else "/analyst-panel/fees/", "created_at": now})
        except Exception: pass
    invalidate_cache()

def analyst_get_fee_risk_rows():
    current_month, name_maps, acad_meta, sem_map = _current_month_str(), build_person_name_maps(), _student_academic_meta(), _semester_label_map()
    pred_map = {str(p.get("student_id") or "").strip(): p for p in predictions_col().find({}, {"_id": 0, "student_id": 1, "risk_level": 1, "dropout_risk_score": 1})}
    rows = [_staff_fee_row(str(f.get("student_id") or "").strip(), str(f.get("user_id") or ""), f.get("student_name"), (acad_meta.get(str(f.get("student_id") or "").strip()) or {}).get("course_code"), (acad_meta.get(str(f.get("student_id") or "").strip()) or {}).get("semester_id"), f, pred_map.get(str(f.get("student_id") or "").strip()) or {}, name_maps, sem_map, current_month, MONTHLY_FEE_AMOUNT) for f in fee_records_col().find({"billing_month": current_month}, {"_id": 0})]
    rows.sort(key=lambda r: (r["fee_status"] in ("OVERDUE", "UNPAID"), r["dropout_risk_score"]), reverse=True)
    return rows

def _fee_btn(label, icon, variant, title, post_url, **data_attrs):
    return {"label": label, "icon": icon, "variant": variant, "title": title, "onclick": "epRunFeeBtn(this)", "attrs": {"data-post-url": post_url, **{f"data-{k.replace('_', '-')}": str(v or "") for k, v in data_attrs.items()}}}

def _proof_btn(label, r, st_label, amt_val):
    return {"label": label, "icon": "fa-solid fa-receipt", "variant": "default", "title": "View payment proof and details", "onclick": "epOpenFeeProofModal(this)", "attrs": {"data-student-name": str(r.get("student_name") or ""), "data-student-id": str(r.get("student_id") or ""), "data-course": str(r.get("course_code") or "GENERAL"), "data-semester": str(r.get("semester_label") or r.get("semester_id") or "-"), "data-month": str(r.get("billing_month") or ""), "data-amount": f"Rs. {amt_val:,}", "data-status": st_label, "data-method": str(r.get("payment_method") or "-"), "data-ref": str(r.get("transaction_ref") or "-"), "data-proof-url": str(r.get("proof_url") or ""), "data-proof-name": str(r.get("proof_name") or "")}}

def build_fee_table_data(panel_role, items, post_url):
    if panel_role == "ADMIN":
        headers, rows = ["Student", "ID", "Month", "Amount", "Status", "Method", "Actions"], []
        for r in items:
            fid, st, amt_val = r.get("fee_id", ""), r.get("status", "UNPAID"), int(r.get("amount") or MONTHLY_FEE_AMOUNT)
            lbl, cls = _STATUS_MAP.get(st, ("Unpaid", "warning"))
            acts = [_fee_btn("Paid", "fa-solid fa-check", "primary", "Mark Paid", post_url, action="mark_paid", fee_id=fid)] if st != "PAID" else []
            if st == "PENDING_VERIFY":
                acts.append(_fee_btn("Verify", "fa-solid fa-shield-check", "default", "Verify Payment", post_url, action="verify_payment", fee_id=fid))
            if st == "PAID":
                acts.append(_fee_btn("Unpaid", "fa-solid fa-rotate-left", "danger", "Mark Unpaid", post_url, action="mark_unpaid", fee_id=fid))
            if r.get("proof_url") or r.get("transaction_ref") or r.get("payment_method"):
                acts.append(_proof_btn("Proof" if r.get("proof_url") else "Details", r, lbl, amt_val))
            rows.append([r.get("student_name"), r.get("student_id"), r.get("billing_month"), f"Rs. {amt_val:,}", {"text": lbl, "status": cls}, r.get("payment_method") or "-", {"actions": acts}])
        return headers, rows
    if panel_role == "STUDENT":
        headers, rows = ["Month", "Amount", "Due Date", "Status", "Method", "Actions"], []
        for r in items:
            fid, st, mon, amt_val = r.get("fee_id", ""), r.get("status", "UNPAID"), r.get("billing_month", ""), int(r.get("amount") or MONTHLY_FEE_AMOUNT)
            lbl, cls = _STATUS_MAP.get(st, ("Unpaid", "warning"))
            if st in ("UNPAID", "OVERDUE"):
                action_cell = {"actions": [{"label": "Submit Payment", "icon": "fa-solid fa-credit-card", "variant": "primary", "title": "Submit fee payment", "onclick": "epOpenSubmitFeeModal(this)", "attrs": {"data-fee-id": fid, "data-month": mon, "data-amount": str(amt_val), "data-amount-display": f"Rs. {amt_val:,}", "data-course": str(r.get("course_code") or "GENERAL"), "data-semester": str(r.get("semester_label") or r.get("semester_id") or "-")}}]}
            elif r.get("proof_url"):
                action_cell = {"actions": [_proof_btn("View Receipt", r, lbl, amt_val)]}
            else:
                action_cell = {"text": "Verified", "status": "success"} if st == "PAID" else "-"
            rows.append([mon, f"Rs. {amt_val:,}", r.get("due_date"), {"text": lbl, "status": cls}, r.get("payment_method") or "-", action_cell])
        return headers, rows
    headers, rows = ["Student", "ID", "Course", "Fee Status", "ML Risk", "Actions"], []
    for r in items:
        sid, cc, fst, amt_val = r.get("student_id", ""), r.get("course_code", "GENERAL"), r.get("fee_status", "UNPAID"), int(r.get("amount") or MONTHLY_FEE_AMOUNT)
        flbl, fcls = _STATUS_MAP.get(fst, ("Unpaid", "warning"))
        rlbl, rcls = _RISK_MAP.get(r.get("risk_level"), (r.get("risk_level", "PENDING"), "info"))
        acts = ([_fee_btn("Remind", "fa-solid fa-bell", "primary", "Send fee reminder to student", post_url, action="remind_student", student_id=sid, course_code=cc), _fee_btn("Remind + Chat", "fa-solid fa-comments", "default", "Notify student and ping Class Chat", post_url, action="remind_student", student_id=sid, course_code=cc, ping_chat="1"), _fee_btn("Alert Staff", "fa-solid fa-triangle-exclamation", "default", "Alert Analyst and Admin", post_url, action="alert_admin", student_id=sid)] if panel_role == "TEACHER" else [_fee_btn("Notify Teacher", "fa-solid fa-paper-plane", "primary", "Notify course teacher", post_url, action="notify_teacher", student_id=sid, course_code=cc, fee_status=fst), _fee_btn("Re-Score", "fa-solid fa-rotate", "default", "Re-score risk with fee status", post_url, action="rescore")]) + [_proof_btn("Proof" if r.get("proof_url") else "Details", r, flbl, amt_val)]
        rows.append([r.get("student_name"), sid, cc, {"text": flbl, "status": fcls}, {"text": rlbl, "status": rcls}, {"actions": acts}])
    return headers, rows
