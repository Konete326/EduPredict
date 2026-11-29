import re
from core.db import student_records_col, users_col

_PLACEHOLDER_WORDS = frozenset({"unknown", "student", "user", "member", "n/a", "none", "-", "unassigned", "tba"})
_ID_PATTERN = re.compile(r"^(std|usr|tch|adm|anl)-[a-z0-9-]+$", re.IGNORECASE)


def is_placeholder_name(name, sid=""):
    clean = str(name or "").strip()
    if not clean:
        return True
    low = clean.lower()
    if low in _PLACEHOLDER_WORDS:
        return True
    clean_sid = str(sid or "").strip().lower()
    if clean_sid and (low == clean_sid or low == f"student {clean_sid}"):
        return True
    if _ID_PATTERN.match(clean):
        return True
    return False


def build_person_name_maps():
    by_sid, by_uid, by_email = {}, {}, {}
    try:
        for u in users_col().find({}, {"_id": 0, "user_id": 1, "student_id": 1, "full_name": 1, "email": 1, "role": 1}):
            name = str(u.get("full_name") or "").strip()
            sid = str(u.get("student_id") or "").strip()
            uid = str(u.get("user_id") or "").strip()
            email = str(u.get("email") or "").strip().lower()
            if sid and not is_placeholder_name(name, sid):
                by_sid.setdefault(sid, name)
            if uid and not is_placeholder_name(name, uid):
                by_uid.setdefault(uid, name)
            if email and not is_placeholder_name(name, sid or uid):
                by_email.setdefault(email, name)
    except Exception:
        pass
    try:
        for r in student_records_col().find({}, {"_id": 0, "student_id": 1, "full_name": 1, "student_name": 1}):
            sid = str(r.get("student_id") or "").strip()
            if not sid or sid in by_sid:
                continue
            for cand in (r.get("full_name"), r.get("student_name")):
                clean = str(cand or "").strip()
                if not is_placeholder_name(clean, sid):
                    by_sid[sid] = clean
                    break
    except Exception:
        pass
    return {"by_sid": by_sid, "by_uid": by_uid, "by_email": by_email}


def resolve_person_name(sid="", uid="", *candidates, name_maps=None, fallback="Student"):
    clean_sid = str(sid or "").strip()
    clean_uid = str(uid or "").strip()
    for cand in candidates:
        c = str(cand or "").strip()
        if c and not is_placeholder_name(c, clean_sid) and (not clean_uid or c.lower() != clean_uid.lower()):
            return c
    maps = name_maps if isinstance(name_maps, dict) else build_person_name_maps()
    by_sid = maps.get("by_sid") or {}
    by_uid = maps.get("by_uid") or {}
    if clean_sid and clean_sid in by_sid and not is_placeholder_name(by_sid[clean_sid], clean_sid):
        return by_sid[clean_sid]
    if clean_uid and clean_uid in by_uid and not is_placeholder_name(by_uid[clean_uid], clean_uid):
        return by_uid[clean_uid]
    if clean_sid and clean_sid in by_uid and not is_placeholder_name(by_uid[clean_sid], clean_sid):
        return by_uid[clean_sid]
    return clean_sid or clean_uid or fallback
