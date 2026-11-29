import re
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from core.db import invalidate_cache
from analytics.ml_engine import run_prediction_pipeline
from panels.admin_academic_services import get_admin_students_context
from panels.admin_services import sync_fee_records_to_training_and_retrain
from panels.chat_services import (
    delete_group_message,
    edit_group_message,
    format_sender_display_name,
    list_group_messages,
)
from panels.fee_services import (
    MONTHLY_FEE_AMOUNT,
    ensure_student_fee_records,
    run_monthly_fee_reminder_cycle,
)
from panels.staff_chat_services import delete_staff_message, edit_staff_message
from panels.teacher_academic_services import (
    get_teacher_students_context,
    get_teacher_test_grade_context,
)


class _FakeCursor(list):
    def sort(self, key, direction=1):
        def _k(d):
            val = d.get(key)
            if isinstance(val, datetime):
                return (1, val.timestamp())
            return (0, str(val or ""))
        return _FakeCursor(sorted(self, key=_k, reverse=(direction == -1)))

    def limit(self, n):
        return _FakeCursor(self[:n])


class _FakeCol:
    def __init__(self, docs=None):
        self.docs = []
        for i, d in enumerate(docs or []):
            item = dict(d)
            item.setdefault("_id", f"init-{i + 1}")
            self.docs.append(item)

    def _match(self, doc, query):
        for k, v in (query or {}).items():
            if k == "$or":
                if not any(self._match(doc, sub) for sub in v):
                    return False
                continue
            if k == "$and":
                if not all(self._match(doc, sub) for sub in v):
                    return False
                continue
            val = doc.get(k)
            if isinstance(v, dict):
                if "$in" in v and val not in v["$in"]:
                    return False
                if "$ne" in v and val == v["$ne"]:
                    return False
                if "$lt" in v and not (val is not None and val < v["$lt"]):
                    return False
                if "$gt" in v and not (val is not None and val > v["$gt"]):
                    return False
                if "$regex" in v:
                    flags = re.IGNORECASE if "i" in str(v.get("$options") or "") else 0
                    if not re.search(v["$regex"], str(val or ""), flags):
                        return False
            elif val != v:
                return False
        return True

    def find(self, query=None, projection=None):
        return _FakeCursor([dict(d) for d in self.docs if self._match(d, query)])

    def find_one(self, query=None, projection=None):
        for d in self.docs:
            if self._match(d, query):
                return dict(d)
        return None

    def count_documents(self, query=None):
        return sum(1 for d in self.docs if self._match(d, query))

    def distinct(self, field, query=None):
        seen = []
        for d in self.docs:
            if self._match(d, query) and field in d and d[field] not in seen:
                seen.append(d[field])
        return seen

    def insert_one(self, doc):
        d = dict(doc)
        d.setdefault("_id", f"id-{len(self.docs) + 1}")
        self.docs.append(d)
        return MagicMock(inserted_id=d["_id"])

    def _apply_update(self, d, update, is_insert=False):
        if is_insert:
            for k, v in (update.get("$setOnInsert") or {}).items():
                d[k] = v
        for k, v in (update.get("$set") or {}).items():
            d[k] = v
        for k, v in (update.get("$addToSet") or {}).items():
            arr = d.setdefault(k, [])
            if v not in arr:
                arr.append(v)

    def update_one(self, query, update, upsert=False):
        for d in self.docs:
            if self._match(d, query):
                self._apply_update(d, update, is_insert=False)
                return MagicMock(matched_count=1, modified_count=1)
        if upsert:
            new_doc = {k: v for k, v in (query or {}).items() if not isinstance(v, dict)}
            self._apply_update(new_doc, update, is_insert=True)
            new_doc.setdefault("_id", f"id-{len(self.docs) + 1}")
            self.docs.append(new_doc)
            return MagicMock(matched_count=0, modified_count=1)
        return MagicMock(matched_count=0, modified_count=0)

    def update_many(self, query, update):
        count = 0
        for d in self.docs:
            if self._match(d, query):
                self._apply_update(d, update, is_insert=False)
                count += 1
        return MagicMock(matched_count=count, modified_count=count)

    def bulk_write(self, ops, ordered=False):
        for op in ops:
            self.update_one(op._filter, op._doc, upsert=getattr(op, "_upsert", True))
        return MagicMock(upserted_count=len(ops))

    def delete_one(self, query):
        for i, d in enumerate(self.docs):
            if self._match(d, query):
                self.docs.pop(i)
                return MagicMock(deleted_count=1)
        return MagicMock(deleted_count=0)


class Phase121FeesChatNamesTests(TestCase):
    def setUp(self):
        invalidate_cache()
        now = datetime.now(timezone.utc)
        self.cur_month = now.strftime("%Y-%m")
        self.users = _FakeCol([
            {"user_id": "USR-ADM-1", "full_name": "Root Admin", "email": "admin@edupredict.edu", "role": "ADMIN", "status": "ACTIVE", "is_active": True},
            {"user_id": "USR-TEA-1", "full_name": "Kinza", "email": "kinza@edupredict.edu", "role": "TEACHER", "status": "ACTIVE", "is_active": True},
            {"user_id": "USR-ANA-1", "full_name": "Bilal Analyst", "email": "analyst@edupredict.edu", "role": "ANALYST", "status": "ACTIVE", "is_active": True},
            {"user_id": "USR-STU-1", "student_id": "STD-2026-1005", "full_name": "Asif Khan", "email": "asif@edupredict.edu", "role": "STUDENT", "semester_id": "SEM-1", "course_code": "CS101", "status": "ACTIVE", "is_active": True},
        ])
        self.courses = _FakeCol([
            {"course_code": "CS101", "title": "Intro to CS", "semester_id": "SEM-1", "instructor_id": "USR-TEA-1", "instructor_email": "kinza@edupredict.edu", "instructor": "Kinza", "status": "ACTIVE", "chat_active": True},
        ])
        self.semesters = _FakeCol([{"semester_id": "SEM-1", "program_name": "BSCS", "semester_name": "Semester 1", "semester_number": 1}])
        self.records = _FakeCol([
            {"student_id": "STD-2026-1005", "user_id": "USR-STU-1", "full_name": "STD-2026-1005", "course_code": "CS101", "semester_id": "SEM-1", "attendance_pct": 92.0, "marks": 88.0, "gpa": 3.7, "lms_activity": 90.0, "assignments_completed": 9, "is_training_dataset": False},
        ])
        self.tests = _FakeCol([{"test_id": "TST-101", "course_code": "CS101", "title": "Quiz 1", "test_type": "Quiz", "max_marks": 100, "due_date": "2026-12-10", "created_by": "USR-TEA-1"}])
        self.subs = _FakeCol([{"submission_id": "SUB-1", "test_id": "TST-101", "course_code": "CS101", "student_id": "STD-2026-1005", "user_id": "USR-STU-1", "student_name": "STD-2026-1005", "status": "SUBMITTED"}])
        self.msgs = _FakeCol([
            {"msg_id": "MSG-ADM", "group_id": "CS101", "course_code": "CS101", "sender_user_id": "USR-ADM-1", "sender_role": "ADMIN", "sender_name": "Root Admin", "msg_type": "TEXT", "text": "Admin notice", "deleted_for": [], "deleted_for_all": False, "created_at": now},
            {"msg_id": "MSG-ANA", "group_id": "STAFF-ALL", "channel_id": "STAFF-ALL", "sender_user_id": "USR-ANA-1", "sender_role": "ANALYST", "sender_name": "Bilal Analyst", "msg_type": "TEXT", "text": "Analyst note", "deleted_for": [], "deleted_for_all": False, "created_at": now},
            {"msg_id": "MSG-TEA", "group_id": "CS101", "course_code": "CS101", "sender_user_id": "USR-TEA-1", "sender_role": "TEACHER", "sender_name": "Kinza", "msg_type": "TEXT", "text": "Teacher note", "deleted_for": [], "deleted_for_all": False, "created_at": now},
            {"msg_id": "MSG-STU", "group_id": "CS101", "course_code": "CS101", "sender_user_id": "USR-STU-1", "sender_role": "STUDENT", "sender_name": "Asif Khan", "msg_type": "TEXT", "text": "Student question", "deleted_for": [], "deleted_for_all": False, "created_at": now},
            {"msg_id": "MSG-ASN", "group_id": "CS101", "course_code": "CS101", "sender_user_id": "USR-TEA-1", "sender_role": "TEACHER", "sender_name": "Kinza", "msg_type": "ASSIGNMENT", "text": "New Quiz", "assignment": {"test_id": "TST-101", "title": "Quiz 1", "test_type": "Quiz", "max_marks": 100}, "deleted_for": [], "deleted_for_all": False, "created_at": now},
            {"msg_id": "MSG-FEE", "group_id": "CS101", "course_code": "CS101", "sender_user_id": "ADMIN", "sender_role": "ADMIN", "sender_name": "Admin", "msg_type": "FEE_REMINDER", "text": "Pay fee", "fee_reminder": {"title": "Monthly Fee Reminder", "amount": 7500, "billing_month": self.cur_month, "due_date": "2026-12-01"}, "deleted_for": [], "deleted_for_all": False, "created_at": now},
        ])
        self.fees = _FakeCol()
        self.fee_logs = _FakeCol()
        self.notifs = _FakeCol()
        self.preds = _FakeCol()
        self.logs = _FakeCol()
        self.db_map = {
            "users_col": self.users, "courses_col": self.courses, "semesters_col": self.semesters,
            "student_records_col": self.records, "course_tests_col": self.tests, "test_submissions_col": self.subs,
            "classroom_messages_col": self.msgs, "fee_records_col": self.fees, "fee_reminders_log_col": self.fee_logs,
            "notifications_col": self.notifs, "predictions_col": self.preds, "datasets_log_col": self.logs,
        }
        self.stack = ExitStack()
        mods = [
            "core.db", "panels.chat_services", "panels.staff_chat_services", "panels.fee_services",
            "panels.name_utils", "panels.teacher_academic_services", "panels.admin_academic_services",
            "panels.admin_services", "panels.analyst_alert_services", "panels.views_chat",
            "panels.views_fees", "analytics.ml_engine", "panels.teacher_services",
        ]
        for mod_name in mods:
            mod = __import__(mod_name, fromlist=["*"])
            for col_name, fake_col in self.db_map.items():
                if hasattr(mod, col_name):
                    self.stack.enter_context(patch.object(mod, col_name, return_value=fake_col))

    def tearDown(self):
        self.stack.close()
        invalidate_cache()

    def _login(self, role):
        u = next(x for x in self.users.docs if x["role"] == role)
        client = Client()
        sess = client.session
        sess["user"] = {"user_id": u["user_id"], "student_id": u.get("student_id", ""), "full_name": u["full_name"], "email": u["email"], "role": role}
        sess.save()
        return client, u

    def test_chat_role_hierarchy_rbac(self):
        tea = next(x for x in self.users.docs if x["role"] == "TEACHER")
        adm = next(x for x in self.users.docs if x["role"] == "ADMIN")
        stu = next(x for x in self.users.docs if x["role"] == "STUDENT")
        ok, _ = delete_group_message("MSG-ADM", "everyone", tea)
        self.assertFalse(ok)
        ok, _ = delete_staff_message("MSG-ANA", "everyone", tea)
        self.assertFalse(ok)
        client, _ = self._login("TEACHER")
        resp = client.post(reverse("panels:classroom_chat_api"), {"action": "delete", "group_id": "CS101", "msg_id": "MSG-ADM", "scope": "everyone"})
        self.assertEqual(resp.status_code, 403)
        ok, _ = edit_group_message("MSG-STU", "Updated by Admin", adm)
        self.assertTrue(ok)
        ok, _ = delete_group_message("MSG-STU", "everyone", tea)
        self.assertTrue(ok)
        ok, _ = delete_group_message("MSG-TEA", "everyone", tea)
        self.assertTrue(ok)
        ok, _ = delete_group_message("MSG-TEA", "everyone", adm)
        self.assertTrue(ok)
        ok, _ = delete_group_message("MSG-ADM", "everyone", stu)
        self.assertFalse(ok)
        ok, _ = edit_group_message("MSG-TEA", "Hacked", stu)
        self.assertFalse(ok)
        ok, _ = edit_staff_message("MSG-ANA", "Admin edit", adm)
        self.assertTrue(ok)

    def test_chat_duplicate_upload_deduplication(self):
        client, _ = self._login("TEACHER")
        img = SimpleUploadedFile("pic.png", b"\x89PNG\r\n\x1a\n" + b"0" * 64, content_type="image/png")
        img_dup = SimpleUploadedFile("pic.png", b"\x89PNG\r\n\x1a\n" + b"0" * 64, content_type="image/png")
        doc = SimpleUploadedFile("notes.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n", content_type="application/pdf")
        doc_dup = SimpleUploadedFile("notes.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n", content_type="application/pdf")
        with patch("panels.chat_services.save_chat_media", side_effect=lambda f, exts=None, folder="chat", upload_fn=None: (f"https://cdn.test/{f.name}", f.name, 10, str(f.name).endswith(".png"), None) if f else (None, "", 0, False, None)):
            resp = client.post(reverse("panels:classroom_chat_api"), {
                "action": "send", "group_id": "CS101", "text": "Attachments",
                "image": img, "images": img_dup, "file": doc, "files": doc_dup,
            })
        self.assertEqual(resp.status_code, 200)
        created = self.msgs.docs[-1]
        self.assertEqual(len(created.get("images") or []), 1)
        self.assertEqual(len(created.get("files") or []), 1)

    def test_chat_sender_labels_and_clickable_cards(self):
        self.assertEqual(format_sender_display_name("Root Admin", "ADMIN"), "Admin")
        self.assertEqual(format_sender_display_name("Bilal Analyst", "ANALYST"), "Analyst")
        self.assertEqual(format_sender_display_name("Kinza", "TEACHER"), "Kinza · Teacher")
        stu = next(x for x in self.users.docs if x["role"] == "STUDENT")
        msgs, err = list_group_messages("CS101", stu)
        self.assertIsNone(err)
        asn = next(m for m in msgs if m["msg_id"] == "MSG-ASN")
        fee = next(m for m in msgs if m["msg_id"] == "MSG-FEE")
        self.assertEqual(asn["assignment"]["url"], "/student-panel/tests/")
        self.assertEqual(fee["fee_reminder"]["url"], "/student-panel/fees/")

    def test_real_student_and_teacher_name_resolution(self):
        tea = next(x for x in self.users.docs if x["role"] == "TEACHER")
        t_ctx = get_teacher_students_context(tea)
        self.assertEqual(t_ctx["students"][0]["full_name"], "Asif Khan")
        g_ctx = get_teacher_test_grade_context(tea, "TST-101")
        self.assertEqual(g_ctx["students"][0]["full_name"], "Asif Khan")
        a_ctx = get_admin_students_context()
        self.assertEqual(a_ctx["students"][0]["full_name"], "Asif Khan")

    def test_fee_management_29th_reminder_and_views(self):
        created = ensure_student_fee_records()
        self.assertGreaterEqual(created, 1)
        fee_doc = self.fees.find_one({"student_id": "STD-2026-1005"})
        self.assertEqual(fee_doc["amount"], MONTHLY_FEE_AMOUNT)
        res = run_monthly_fee_reminder_cycle(force=True, triggered_by="Test")
        self.assertFalse(res.get("skipped"))
        self.assertGreaterEqual(self.notifs.count_documents({"target_role": "STUDENT"}), 1)
        self.assertGreaterEqual(self.msgs.count_documents({"msg_type": "FEE_REMINDER"}), 2)
        self.assertGreaterEqual(self.fee_logs.count_documents({}), 1)
        res_dup = run_monthly_fee_reminder_cycle(force=False, triggered_by="Auto")
        self.assertTrue(res_dup.get("skipped"))
        stu_client, _ = self._login("STUDENT")
        self.assertEqual(stu_client.get(reverse("panels:admin_fees")).status_code, 302)
        self.assertEqual(stu_client.get(reverse("panels:teacher_fees")).status_code, 302)
        self.assertEqual(stu_client.get(reverse("panels:analyst_fees")).status_code, 302)
        self.assertEqual(stu_client.get(reverse("panels:student_fees")).status_code, 200)
        stu_client.post(reverse("panels:student_fees"), {"action": "submit_fee", "fee_id": fee_doc["fee_id"], "payment_method": "JazzCash", "transaction_ref": "JC-999"})
        self.assertEqual(self.fees.find_one({"fee_id": fee_doc["fee_id"]})["status"], "PENDING_VERIFY")
        adm_client, _ = self._login("ADMIN")
        self.assertEqual(adm_client.get(reverse("panels:admin_fees")).status_code, 200)
        adm_client.post(reverse("panels:admin_fees"), {"action": "mark_paid", "fee_id": fee_doc["fee_id"]})
        self.assertEqual(self.fees.find_one({"fee_id": fee_doc["fee_id"]})["status"], "PAID")
        adm_client.post(reverse("panels:admin_fees"), {"action": "mark_unpaid", "fee_id": fee_doc["fee_id"]})
        self.assertEqual(self.fees.find_one({"fee_id": fee_doc["fee_id"]})["status"], "UNPAID")
        tea_client, _ = self._login("TEACHER")
        self.assertEqual(tea_client.get(reverse("panels:teacher_fees")).status_code, 200)
        tea_client.post(reverse("panels:teacher_fees"), {"action": "remind_student", "student_id": "STD-2026-1005", "course_code": "CS101"})
        ana_client, _ = self._login("ANALYST")
        self.assertEqual(ana_client.get(reverse("panels:analyst_fees")).status_code, 200)
        ana_client.post(reverse("panels:analyst_fees"), {"action": "notify_teacher", "student_id": "STD-2026-1005", "course_code": "CS101", "fee_status": "UNPAID"})
        self.assertGreaterEqual(self.notifs.count_documents({"target_role": "TEACHER"}), 1)

    def test_ml_high_risk_fee_coupling_and_retrain(self):
        ensure_student_fee_records()
        res = run_prediction_pipeline(persist=True)
        self.assertGreaterEqual(res["predictions_generated"], 1)
        pred = self.preds.find_one({"student_id": "STD-2026-1005"})
        self.assertEqual(pred["risk_level"], "HIGH")
        self.assertIn("Unpaid monthly fee (Rs. 7,500)", pred.get("anomaly_reason", ""))
        retrain_res = sync_fee_records_to_training_and_retrain("Admin")
        self.assertGreaterEqual(retrain_res["predictions_generated"], 1)

    def test_ep_select_css_and_template_usage(self):
        with open("static/css/global.css", encoding="utf-8") as f:
            css = f.read()
        self.assertIn(".ep-select", css)
        for tpl in [
            "templates/panels/fees_management.html",
            "templates/panels/teacher_students.html",
            "templates/panels/admin_tickets.html",
        ]:
            with open(tpl, encoding="utf-8") as f:
                self.assertIn("ep-select", f.read())

    def test_ml_architecture_and_teacher_dashboard_marks_sync(self):
        from analytics.model_store import get_ml_architecture_summary
        res = run_prediction_pipeline(persist=True)
        self.assertTrue(res.get("model_artifact_path"))
        arch = get_ml_architecture_summary()
        self.assertIn("Ridge Linear Regression", arch["gpa_model"])
        self.assertIn("Random Forest", arch["risk_model"])
        self.assertIn("edupredict_ml_bundle.joblib", arch["artifact_path"])
        adm_client, _ = self._login("ADMIN")
        resp = adm_client.get(reverse("panels:admin_dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Ridge Linear Regression")
        self.assertContains(resp, "edupredict_ml_bundle.joblib")
        tea_client, _ = self._login("TEACHER")
        tea_client.post(reverse("panels:teacher_dashboard"), {"action": "update_student", "student_id": "STD-2026-1005", "attendance_pct": "88", "internal_marks": "91", "assignment_score": "90", "lms_hours_weekly": "10", "previous_gpa": "3.5"})
        rec = self.records.find_one({"student_id": "STD-2026-1005"})
        self.assertEqual(rec["full_name"], "Asif Khan")
        self.assertEqual(float(rec["internal_marks"]), 91.0)
        marks_resp = tea_client.get(reverse("panels:teacher_marks"))
        self.assertContains(marks_resp, "91.0")
        self.assertContains(marks_resp, "Asif Khan")

    def test_custom_fee_proof_and_unpaid_only_reminders(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from panels.fee_services import student_submit_fee, mark_fee_status
        self.users.update_one({"student_id": "STD-2026-1005"}, {"$set": {"monthly_fee": 9500}})
        ensure_student_fee_records()
        fee_doc = self.fees.find_one({"student_id": "STD-2026-1005"})
        self.assertEqual(fee_doc["amount"], 9500)
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
        proof = SimpleUploadedFile("easypaisa_slip.png", png_bytes, content_type="image/png")
        stu_client, _ = self._login("STUDENT")
        stu_client.post(reverse("panels:student_fees"), {"action": "submit_fee", "fee_id": fee_doc["fee_id"], "payment_method": "EasyPaisa", "transaction_ref": "EP-778899", "proof_file": proof})
        updated = self.fees.find_one({"fee_id": fee_doc["fee_id"]})
        self.assertEqual(updated["status"], "PENDING_VERIFY")
        self.assertTrue(updated.get("proof_url"))
        mark_fee_status(fee_doc["fee_id"], "PAID", "Admin")
        self.notifs.docs.clear()
        for fd in self.fees.docs:
            if fd.get("student_id") == "STD-2026-1005":
                fd["status"] = "PAID"
        res = run_monthly_fee_reminder_cycle(force=True, triggered_by="Admin")
        self.assertTrue(res.get("skipped"))
        self.assertEqual(self.notifs.count_documents({"student_id": "STD-2026-1005"}), 0)
