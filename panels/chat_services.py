import uuid
from datetime import datetime, timezone
from django.urls import reverse
from core.cloudinary_services import ALLOWED_IMAGE_EXTS, upload_academic_attachment
from core.db import classroom_messages_col, courses_col, get_cached, invalidate_cache, semesters_col, student_records_col, users_col
from panels.chat_receipt_services import (
    ALLOWED_CHAT_AUDIO_EXTS, ALLOWED_CHAT_DOC_EXTS, MAX_CHAT_FILE_BYTES,
    build_message_receipts, get_group_members, mark_messages_read,
    normalize_media_list, save_chat_media, validate_chat_media,
)

ROLE_RANK = {"ADMIN": 3, "ANALYST": 2, "TEACHER": 2, "STUDENT": 1}

def _norm(val):
    return str(val or "").strip()

def _semester_label(sem_doc):
    if not isinstance(sem_doc, dict) or not sem_doc:
        return "-"
    prog = _norm(sem_doc.get("program_name") or "BSCS")
    sname = _norm(sem_doc.get("semester_name") or f"Semester {sem_doc.get('semester_number') or 1}")
    return f"{prog} · {sname}"

def _sem_map():
    return {_norm(s.get("semester_id")): s for s in semesters_col().find({}, {"_id": 0}) if _norm(s.get("semester_id"))}

def _resolve_student_semester_id(session_user):
    sem_id = _norm((session_user or {}).get("semester_id"))
    if sem_id:
        return sem_id
    uid, sid = _norm((session_user or {}).get("user_id")), _norm((session_user or {}).get("student_id"))
    ucol = users_col()
    doc = (ucol.find_one({"user_id": uid}, {"_id": 0, "semester_id": 1}) if uid else None) or (ucol.find_one({"student_id": sid}, {"_id": 0, "semester_id": 1}) if sid else None)
    if doc and doc.get("semester_id"):
        return _norm(doc.get("semester_id"))
    rec = student_records_col().find_one({"student_id": sid}, {"_id": 0, "semester_id": 1}) if sid else None
    return _norm(rec.get("semester_id")) if rec and rec.get("semester_id") else ""

def format_sender_display_name(full_name, role):
    r, n = _norm(role).upper(), _norm(full_name)
    if r == "ADMIN":
        return "Admin"
    if r == "ANALYST":
        return "Analyst"
    return (f"{n} · Teacher" if n else "Teacher") if r == "TEACHER" else n

def _dedupe_uploads(file_list):
    seen, out = set(), []
    for f in (file_list or []):
        if f and (getattr(f, "name", ""), getattr(f, "size", 0)) not in seen:
            seen.add((getattr(f, "name", ""), getattr(f, "size", 0)))
            out.append(f)
    return out

def _build_user_chat_groups(session_user):
    user = session_user if isinstance(session_user, dict) else {}
    role, uid = _norm(user.get("role") or "STUDENT").upper(), _norm(user.get("user_id"))
    email, full_name = _norm(user.get("email")).lower(), _norm(user.get("full_name")).lower()
    smap, student_sem_id = _sem_map(), (_resolve_student_semester_id(user) if role == "STUDENT" else "")
    filtered = [
        c for c in courses_col().find({}, {"_id": 0}).sort("course_code", 1)
        if _norm(c.get("course_code")) and _norm(c.get("status") or "ACTIVE").upper() != "INACTIVE"
        and (role == "ADMIN" or (role == "TEACHER" and ((uid and _norm(c.get("instructor_id")) == uid) or (email and _norm(c.get("instructor_email")).lower() == email) or (full_name and _norm(c.get("instructor")).lower() == full_name))) or (role == "STUDENT" and student_sem_id and _norm(c.get("semester_id")) == student_sem_id))
    ]
    sem_counts, rec_counts = {}, {}
    for u in users_col().find({"role": "STUDENT"}, {"_id": 0, "semester_id": 1, "status": 1}):
        if _norm(u.get("status") or "ACTIVE").upper() != "INACTIVE" and _norm(u.get("semester_id")):
            s_id = _norm(u.get("semester_id"))
            sem_counts[s_id] = sem_counts.get(s_id, 0) + 1
    for r in student_records_col().find({"is_training_dataset": {"$ne": True}}, {"_id": 0, "course_code": 1, "student_id": 1}):
        cc = _norm(r.get("course_code")).upper()
        if cc:
            rec_counts.setdefault(cc, set()).add(_norm(r.get("student_id")))
    groups = []
    for c in filtered:
        code, c_sem = _norm(c.get("course_code")).upper(), _norm(c.get("semester_id"))
        teacher_name = _norm(c.get("instructor") or "TBA") or "TBA"
        s_count = max(sem_counts.get(c_sem, 0), len(rec_counts.get(code, set())))
        groups.append({
            "group_id": code, "title": _norm(c.get("chat_title") or c.get("title") or code) or code,
            "dp_url": _norm(c.get("group_dp_url")), "semester_id": c_sem, "semester_label": _semester_label(smap.get(c_sem)),
            "teacher_name": teacher_name, "member_count": s_count + (1 if teacher_name != "TBA" else 0), "chat_active": c.get("chat_active") is not False,
        })
    return groups

def get_user_chat_groups(session_user):
    user = session_user if isinstance(session_user, dict) else {}
    role, uid = _norm(user.get("role") or "STUDENT").upper(), _norm(user.get("user_id") or user.get("email") or "anon")
    return get_cached(f"chat:groups:{role}:{uid}", lambda: _build_user_chat_groups(user), ttl=20.0)

def _has_group_access(group_id, session_user):
    gid = _norm(group_id).upper()
    return bool(gid and any(g["group_id"] == gid for g in get_user_chat_groups(session_user)))

def is_group_chat_active(group_id):
    gid = _norm(group_id).upper()
    doc = courses_col().find_one({"course_code": gid}, {"_id": 0, "chat_active": 1}) if gid else None
    return False if not gid else (True if not doc else doc.get("chat_active") is not False)

def _parse_iso_dt(raw):
    text = _norm(raw)
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    except ValueError:
        return None

def _format_created_at(dt):
    if not isinstance(dt, datetime):
        return "", ""
    dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    return dt.isoformat(), dt.strftime("%b %d, %H:%M")

def _load_sender_profiles(user_ids, smap):
    clean_ids, profiles = [uid for uid in set(user_ids) if uid], {}
    if not clean_ids:
        return profiles
    proj = {"_id": 0, "user_id": 1, "student_id": 1, "full_name": 1, "role": 1, "email": 1, "semester_id": 1}
    for u in users_col().find({"user_id": {"$in": clean_ids}}, proj):
        uid = _norm(u.get("user_id"))
        if uid:
            r, fn = _norm(u.get("role") or "STUDENT").upper(), _norm(u.get("full_name") or "User")
            profiles[uid] = {
                "user_id": uid, "student_id": _norm(u.get("student_id")), "full_name": fn,
                "display_name": format_sender_display_name(fn, r), "role": r,
                "email": _norm(u.get("email")), "semester_label": _semester_label(smap.get(_norm(u.get("semester_id")))),
            }
    return profiles

def _format_poll(raw_poll, current_uid):
    if not isinstance(raw_poll, dict) or not _norm(raw_poll.get("question")):
        return None
    raw_opts, votes_map = raw_poll.get("options") or [], (raw_poll.get("votes") if isinstance(raw_poll.get("votes"), dict) else {})
    counts = [0] * len(raw_opts)
    for opt_idx in votes_map.values():
        if isinstance(opt_idx, int) and 0 <= opt_idx < len(raw_opts):
            counts[opt_idx] += 1
    total_votes, my_vote = sum(counts), votes_map.get(current_uid)
    if not isinstance(my_vote, int) or not (0 <= my_vote < len(raw_opts)):
        my_vote = None
    options = [{"idx": idx, "text": _norm(t), "votes": counts[idx], "pct": round((counts[idx] / total_votes) * 100.0, 1) if total_votes else 0.0} for idx, t in enumerate(raw_opts)]
    return {"question": _norm(raw_poll.get("question")), "options": options, "total_votes": total_votes, "my_vote": my_vote}

def _assignment_link(raw_assign, viewer_role, fallback_doc=None):
    d = raw_assign if isinstance(raw_assign, dict) else {}
    nested = d.get("assignment") if isinstance(d.get("assignment"), dict) else {}
    tid = _norm(nested.get("test_id") or d.get("test_id"))
    if not tid and isinstance(fallback_doc, dict):
        d = fallback_doc
        nested = d.get("assignment") if isinstance(d.get("assignment"), dict) else {}
        tid = _norm(nested.get("test_id") or d.get("test_id"))
    if not tid:
        return None
    vr = _norm(viewer_role).upper()
    url = reverse("panels:student_tests") if vr == "STUDENT" else reverse("panels:teacher_test_grade", args=[tid])
    return {
        "test_id": tid,
        "title": _norm(nested.get("title") or nested.get("assignment_title") or d.get("title") or d.get("assignment_title") or "Course Test"),
        "test_type": _norm(nested.get("test_type") or nested.get("assignment_type") or d.get("test_type") or d.get("assignment_type") or "Quiz"),
        "due_date": _norm(nested.get("due_date") or d.get("due_date")),
        "max_marks": nested.get("max_marks") or d.get("max_marks") or 100,
        "url": url,
    }

def _fee_reminder_link(raw_fee, viewer_role):
    d = raw_fee if isinstance(raw_fee, dict) else {}
    fd = d.get("fee_reminder") if isinstance(d.get("fee_reminder"), dict) else d
    vr = _norm(viewer_role).upper()
    url_map = {"STUDENT": "/student-panel/fees/", "TEACHER": "/teacher-panel/fees/", "ANALYST": "/analyst-panel/fees/"}
    url = url_map.get(vr, "/admin-panel/fees/")
    cta_label = "Pay Monthly Fee" if vr == "STUDENT" else "View Student Fees"
    return {"title": _norm(fd.get("title") or d.get("title") or "Fee Reminder"), "amount": fd.get("amount") or d.get("amount"), "due_date": _norm(fd.get("due_date") or d.get("due_date")), "billing_month": _norm(fd.get("billing_month") or d.get("billing_month")), "url": url, "cta_label": cta_label}

def _can_delete_for_everyone(uid, role, doc):
    sender_uid, sender_role = _norm(doc.get("sender_user_id")), _norm(doc.get("sender_role") or "STUDENT").upper()
    if role == "ADMIN" or sender_uid == uid:
        return True, None
    if role == "TEACHER":
        return (True, None) if sender_role == "STUDENT" else (False, "Teachers cannot delete messages from Admins or Analysts.")
    return False, "You can only delete your own messages for everyone."

def _can_edit_message(uid, role, doc):
    if _norm(doc.get("msg_type")).upper() in ("DELETED", "POLL", "ASSIGNMENT", "FEE_REMINDER") or doc.get("deleted_for_all"):
        return False, "This message type cannot be edited."
    return (True, None) if (role == "ADMIN" or _norm(doc.get("sender_user_id")) == uid) else (False, "You can only edit your own messages.")

def list_group_messages(group_id, session_user, since_iso=""):
    gid = _norm(group_id).upper()
    if not _has_group_access(gid, session_user):
        return [], "You do not have access to this classroom chat."
    uid, viewer_role = _norm((session_user or {}).get("user_id")), _norm((session_user or {}).get("role") or "STUDENT").upper()
    query = {"$or": [{"group_id": gid}, {"course_code": gid}]}
    since_dt = _parse_iso_dt(since_iso)
    if since_dt is not None:
        query["$and"] = [{"$or": [{"created_at": {"$gt": since_dt}}, {"updated_at": {"$gt": since_dt}}]}]
    docs = list(classroom_messages_col().find(query, {"_id": 0}).sort("created_at", 1))
    if uid and any(_norm(d.get("msg_id")) and uid not in [str(x).strip() for x in (d.get("read_by") or [])] for d in docs):
        mark_messages_read(docs, uid)
    is_staff = viewer_role in ("TEACHER", "ADMIN")
    profile_ids = [_norm(d.get("sender_user_id")) for d in docs] + ([_norm(x) for d in docs for x in (d.get("read_by") or [])] if is_staff else [])
    profiles = _load_sender_profiles(profile_ids, _sem_map())
    group_members = get_group_members(gid) if is_staff else []
    out = []
    for d in docs:
        if uid and uid in [str(x) for x in (d.get("deleted_for") or [])]:
            continue
        sender_uid, sender_role_doc = _norm(d.get("sender_user_id")), _norm(d.get("sender_role") or "STUDENT").upper()
        is_mine, deleted_all = bool(uid and sender_uid == uid), bool(d.get("deleted_for_all"))
        fn_fb = _norm(d.get("sender_name") or "User")
        profile = profiles.get(sender_uid) or {"user_id": sender_uid, "student_id": _norm(d.get("sender_student_id")), "full_name": fn_fb, "display_name": format_sender_display_name(fn_fb, sender_role_doc), "role": sender_role_doc, "email": _norm(d.get("sender_email")), "semester_label": "-"}
        created_iso, created_str = _format_created_at(d.get("created_at"))
        updated_iso, _ = _format_created_at(d.get("updated_at") or d.get("created_at"))
        images_list = [] if deleted_all else normalize_media_list(d.get("images"), d.get("image_url"), is_image=True)
        files_list = [] if deleted_all else normalize_media_list(d.get("files"), d.get("file_url"), d.get("file_name"), d.get("file_size"), is_image=False)
        tick_state, read_receipts = build_message_receipts(d, group_members, profiles, viewer_role)
        msg_type = "DELETED" if deleted_all else _norm(d.get("msg_type") or "TEXT").upper()
        can_del_all, _ = _can_delete_for_everyone(uid, viewer_role, d) if uid and not deleted_all else (False, None)
        can_edit, _ = _can_edit_message(uid, viewer_role, d) if uid and not deleted_all else (False, None)
        out.append({
            "msg_id": _norm(d.get("msg_id")), "group_id": gid, "msg_type": msg_type,
            "text": ("You deleted this message" if is_mine else "This message was deleted") if deleted_all else _norm(d.get("text")),
            "image_url": images_list[0]["url"] if images_list else "", "file_url": files_list[0]["url"] if files_list else "",
            "file_name": files_list[0]["name"] if files_list else "", "file_size": files_list[0]["size"] if files_list else 0,
            "images": images_list, "files": files_list, "audio_url": "" if deleted_all else _norm(d.get("audio_url")),
            "poll": None if deleted_all else _format_poll(d.get("poll"), uid),
            "assignment": None if deleted_all else _assignment_link(d.get("assignment"), viewer_role, d),
            "fee_reminder": _fee_reminder_link(d.get("fee_reminder") or d, viewer_role) if (not deleted_all and msg_type == "FEE_REMINDER") else None,
            "reply_to": None if deleted_all else d.get("reply_to"), "tick_state": tick_state, "read_receipts": read_receipts,
            "edited": bool(d.get("edited")) and not deleted_all, "deleted_for_all": deleted_all,
            "is_mine": is_mine, "can_delete_all": can_del_all, "can_edit": can_edit, "sender_profile": profile,
            "created_at_iso": created_iso, "updated_at_iso": updated_iso, "created_at_str": created_str,
        })
    return out, None

def _build_reply_snapshot(gid, reply_to_id):
    rid = _norm(reply_to_id)
    ref = classroom_messages_col().find_one({"msg_id": rid, "$or": [{"group_id": gid}, {"course_code": gid}]}, {"_id": 0}) if rid else None
    if not ref or ref.get("deleted_for_all"):
        return None
    return {"msg_id": rid, "sender_name": _norm(ref.get("sender_name") or "Member"), "text": _norm(ref.get("text"))[:140], "msg_type": _norm(ref.get("msg_type") or "TEXT").upper(), "file_name": _norm(ref.get("file_name"))}

def send_group_message(group_id, session_user, text="", image_file=None, doc_file=None, audio_file=None, poll_question="", poll_options=None, reply_to_id="", image_files=None, doc_files=None):
    gid = _norm(group_id).upper()
    if not _has_group_access(gid, session_user):
        return None, "You do not have access to this classroom chat."
    if not is_group_chat_active(gid):
        return None, "This group chat is currently deactivated by an administrator."
    clean_text, clean_q, clean_opts = _norm(text), _norm(poll_question), [_norm(o) for o in (poll_options or []) if _norm(o)]
    if clean_q and len(clean_opts) < 2:
        return None, "Polls require a question and at least 2 options."
    all_images = _dedupe_uploads(list(image_files or []) + ([image_file] if image_file else []))
    all_docs = _dedupe_uploads(list(doc_files or []) + ([doc_file] if doc_file else []))
    if len(all_images) > 5 or len(all_docs) > 5:
        return None, f"You can upload a maximum of 5 {'images' if len(all_images) > 5 else 'files'} per message."
    for img_f in all_images:
        err = validate_chat_media(img_f, ALLOWED_IMAGE_EXTS)[3]
        if err:
            return None, err
    for doc_f in all_docs:
        err = validate_chat_media(doc_f, ALLOWED_IMAGE_EXTS | ALLOWED_CHAT_DOC_EXTS)[3]
        if err:
            return None, err
    if audio_file:
        aud_val_err = validate_chat_media(audio_file, ALLOWED_CHAT_AUDIO_EXTS)[3]
        if aud_val_err:
            return None, aud_val_err
    images, files = [], []
    for img_f in all_images:
        url, orig_name, fsize, _is_img, err = save_chat_media(img_f, ALLOWED_IMAGE_EXTS, "chat", upload_fn=upload_academic_attachment)
        if err:
            return None, err
        images.append({"url": url, "name": orig_name, "size": fsize})
    for doc_f in all_docs:
        url, orig_name, fsize, is_img, err = save_chat_media(doc_f, ALLOWED_IMAGE_EXTS | ALLOWED_CHAT_DOC_EXTS, "chat", upload_fn=upload_academic_attachment)
        if err:
            return None, err
        (images if (is_img and not all_images and len(images) < 5 and len(all_docs) == 1 and doc_file is not None and not doc_files) else files).append({"url": url, "name": orig_name, "size": fsize})
    audio_url, _an, _as, _ai, aud_err = save_chat_media(audio_file, ALLOWED_CHAT_AUDIO_EXTS, "chat", upload_fn=upload_academic_attachment)
    if aud_err:
        return None, aud_err
    if not clean_text and not images and not files and not audio_url and not clean_q:
        return None, "Message cannot be empty."
    msg_type = "POLL" if clean_q else ("IMAGE" if images else ("FILE" if files else ("AUDIO" if audio_url else "TEXT")))
    now, user = datetime.now(timezone.utc), (session_user if isinstance(session_user, dict) else {})
    sender_uid, sender_role, sender_full_name = _norm(user.get("user_id")), _norm(user.get("role") or "STUDENT").upper(), _norm(user.get("full_name") or "User")
    stored_sender_name = "Admin" if sender_role == "ADMIN" else ("Analyst" if sender_role == "ANALYST" else sender_full_name)
    doc = {
        "msg_id": f"MSG-{uuid.uuid4().hex[:10].upper()}", "group_id": gid, "course_code": gid,
        "sender_user_id": sender_uid, "sender_student_id": _norm(user.get("student_id")),
        "sender_name": stored_sender_name, "sender_role": sender_role, "sender_email": _norm(user.get("email")),
        "msg_type": msg_type, "text": clean_text,
        "image_url": images[0]["url"] if images else "", "file_url": files[0]["url"] if files else "",
        "file_name": files[0]["name"] if files else "", "file_size": files[0]["size"] if files else 0,
        "images": images, "files": files, "audio_url": audio_url, "read_by": [sender_uid] if sender_uid else [],
        "reply_to": _build_reply_snapshot(gid, reply_to_id),
        "poll": {"question": clean_q, "options": clean_opts, "votes": {}} if clean_q else None,
        "assignment": None, "deleted_for": [], "deleted_for_all": False, "edited": False, "created_at": now, "updated_at": now,
    }
    classroom_messages_col().insert_one(doc)
    invalidate_cache("chat:")
    return doc["msg_id"], None

def update_group_settings(group_id, session_user, group_name="", dp_file=None):
    gid, role = _norm(group_id).upper(), _norm((session_user or {}).get("role")).upper()
    if role not in ("TEACHER", "ADMIN"):
        return None, "Only teachers or admins can update group settings."
    if not _has_group_access(gid, session_user):
        return None, "You do not have access to this classroom chat."
    updates, clean_name = {}, _norm(group_name)
    if clean_name:
        if len(clean_name) > 80:
            return None, "Group name must be 80 characters or fewer."
        updates["chat_title"] = clean_name
    if dp_file:
        dp_url, _fn, _fs, _img, err = save_chat_media(dp_file, ALLOWED_IMAGE_EXTS, "chat_groups", upload_fn=upload_academic_attachment)
        if err:
            return None, err
        updates["group_dp_url"] = dp_url
    if not updates:
        return None, "Provide a new group name or photo to update."
    updates["updated_at"] = datetime.now(timezone.utc)
    courses_col().update_one({"course_code": gid}, {"$set": updates})
    invalidate_cache("chat:"); invalidate_cache("courses:")
    return next((g for g in get_user_chat_groups(session_user) if g["group_id"] == gid), None), None

def toggle_group_active(group_id, session_user, active=None):
    gid, role = _norm(group_id).upper(), _norm((session_user or {}).get("role")).upper()
    if role != "ADMIN":
        return None, "Only admins can activate or deactivate a group chat."
    if not _has_group_access(gid, session_user):
        return None, "You do not have access to this classroom chat."
    new_state = (not is_group_chat_active(gid)) if active is None else bool(active)
    courses_col().update_one({"course_code": gid}, {"$set": {"chat_active": new_state, "updated_at": datetime.now(timezone.utc)}})
    invalidate_cache("chat:"); invalidate_cache("courses:")
    return next((g for g in get_user_chat_groups(session_user) if g["group_id"] == gid), None), None

def edit_group_message(msg_id, new_text, session_user):
    mid, clean_text = _norm(msg_id), _norm(new_text)
    if not mid or not clean_text:
        return False, "Message ID and updated text are required."
    doc = classroom_messages_col().find_one({"msg_id": mid}, {"_id": 0})
    if not doc:
        return False, "Message not found."
    ok, err = _can_edit_message(_norm((session_user or {}).get("user_id")), _norm((session_user or {}).get("role") or "STUDENT").upper(), doc)
    if not ok:
        return False, err
    classroom_messages_col().update_one({"msg_id": mid}, {"$set": {"text": clean_text, "edited": True, "updated_at": datetime.now(timezone.utc)}})
    invalidate_cache("chat:")
    return True, None

def delete_group_message(msg_id, scope, session_user):
    mid, clean_scope = _norm(msg_id), _norm(scope or "me").lower()
    if not mid:
        return False, "Message ID is required."
    col = classroom_messages_col()
    doc = col.find_one({"msg_id": mid}, {"_id": 0})
    if not doc:
        return False, "Message not found."
    uid, role = _norm((session_user or {}).get("user_id")), _norm((session_user or {}).get("role")).upper()
    if not _has_group_access(_norm(doc.get("group_id") or doc.get("course_code")).upper(), session_user):
        return False, "You do not have access to this message."
    now = datetime.now(timezone.utc)
    if clean_scope == "everyone":
        ok, err = _can_delete_for_everyone(uid, role, doc)
        if not ok:
            return False, err
        col.update_one({"msg_id": mid}, {"$set": {"deleted_for_all": True, "text": "", "image_url": "", "file_url": "", "file_name": "", "file_size": 0, "images": [], "files": [], "audio_url": "", "reply_to": None, "poll": None, "updated_at": now}})
    elif not uid:
        return False, "User session required."
    else:
        col.update_one({"msg_id": mid}, {"$addToSet": {"deleted_for": uid}, "$set": {"updated_at": now}})
    invalidate_cache("chat:")
    return True, None

def vote_group_poll(msg_id, option_idx, session_user):
    mid, uid = _norm(msg_id), _norm((session_user or {}).get("user_id"))
    if not mid or not uid:
        return False, "Invalid poll vote request."
    col = classroom_messages_col()
    doc = col.find_one({"msg_id": mid}, {"_id": 0})
    if not doc or doc.get("deleted_for_all") or not isinstance(doc.get("poll"), dict):
        return False, "Poll not found."
    gid = _norm(doc.get("group_id") or doc.get("course_code")).upper()
    if not _has_group_access(gid, session_user):
        return False, "You do not have access to this poll."
    if not is_group_chat_active(gid):
        return False, "This group chat is currently deactivated by an administrator."
    try:
        idx = int(option_idx)
    except (TypeError, ValueError):
        return False, "Invalid poll option."
    if idx < 0 or idx >= len(doc["poll"].get("options") or []):
        return False, "Selected poll option does not exist."
    col.update_one({"msg_id": mid}, {"$set": {f"poll.votes.{uid}": idx, "updated_at": datetime.now(timezone.utc)}})
    invalidate_cache("chat:")
    return True, None
