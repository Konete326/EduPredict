import csv
from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from analytics.ml_engine import run_prediction_pipeline
from core.db import fee_records_col, invalidate_cache
from core.decorators import role_required
from panels.admin_services import sync_fee_records_to_training_and_retrain
from panels.analyst_alert_services import send_teacher_fee_risk_alert
from panels.fee_services import (
    MONTHLY_FEE_AMOUNT, alert_staff_about_unpaid_fee, analyst_get_fee_risk_rows,
    build_fee_table_data, ensure_student_fee_records, get_fee_kpis, get_fee_records_list,
    get_student_monthly_fee, get_teacher_fee_rows, mark_fee_status,
    maybe_run_29th_fee_reminders, run_monthly_fee_reminder_cycle,
    send_teacher_student_fee_reminder, student_submit_fee,
)


def _actor_name(request):
    user = request.session.get("user") or {}
    return str(user.get("full_name") or user.get("email") or "Admin").strip() or "Admin"


def _param(request, key, default=""):
    return str(request.POST.get(key) or request.GET.get(key) or default).strip()


def _admin_fees_csv(month_filter, status_filter):
    records = get_fee_records_list(month_filter or None, status_filter)
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = 'attachment; filename="fee_records.csv"'
    writer = csv.writer(resp)
    writer.writerow(["Fee ID", "Student ID", "Student Name", "Month", "Amount", "Status", "Payment Method", "Transaction Ref", "Paid At"])
    for r in records:
        paid_at = r.get("paid_at")
        paid_at_str = paid_at.strftime("%Y-%m-%d") if hasattr(paid_at, "strftime") else str(paid_at or "")
        writer.writerow([r.get("fee_id"), r.get("student_id"), r.get("student_name"), r.get("billing_month"), r.get("amount"), r.get("status"), r.get("payment_method") or "", r.get("transaction_ref") or "", paid_at_str])
    return resp


@role_required(["ADMIN"])
def admin_fees(request):
    maybe_run_29th_fee_reminders()
    ensure_student_fee_records()
    if request.method == "POST":
        action = _param(request, "action")
        if action == "mark_paid":
            ok, err = mark_fee_status(_param(request, "fee_id"), "PAID", _actor_name(request))
            messages.success(request, "Marked as Paid.") if ok else messages.error(request, err or "Error.")
        elif action == "mark_unpaid":
            ok, err = mark_fee_status(_param(request, "fee_id"), "UNPAID", _actor_name(request))
            messages.success(request, "Marked as Unpaid.") if ok else messages.error(request, err or "Error.")
        elif action == "verify_payment":
            ok, err = mark_fee_status(_param(request, "fee_id"), "PAID", _actor_name(request))
            messages.success(request, "Payment verified.") if ok else messages.error(request, err or "Error.")
        elif action == "send_reminder":
            result = run_monthly_fee_reminder_cycle(force=True, triggered_by=_actor_name(request))
            if result.get("skipped"):
                messages.info(request, f"Reminder skipped: {result.get('reason')}")
            else:
                messages.success(request, f"29th Fee Reminder sent to {result.get('students_notified', 0)} students and {result.get('groups_notified', 0)} course chats.")
        elif action == "sync_retrain":
            try:
                res = sync_fee_records_to_training_and_retrain(_actor_name(request))
                messages.success(request, f"Fee sync & ML re-train done. {res.get('predictions_generated', 0)} predictions updated.")
            except Exception as exc:
                messages.error(request, f"Sync failed: {exc}")
        return redirect("panels:admin_fees")

    month_filter = _param(request, "month", "")
    status_filter = _param(request, "status", "ALL")
    if request.GET.get("export") == "csv":
        return _admin_fees_csv(month_filter, status_filter)
    records = get_fee_records_list(month_filter or None, status_filter)
    months = sorted({r.get("billing_month", "") for r in get_fee_records_list() if r.get("billing_month")}, reverse=True)
    headers, table_rows = build_fee_table_data("ADMIN", records, reverse("panels:admin_fees"))
    return render(request, "panels/fees_management.html", {
        "page_title": "Fee Management",
        "active_role": "ADMIN",
        "panel_role": "ADMIN",
        "kpis": get_fee_kpis(month_filter or None),
        "months": months,
        "month_filter": month_filter,
        "status_filter": status_filter,
        "monthly_fee": MONTHLY_FEE_AMOUNT,
        "table_headers": headers,
        "table_rows": table_rows,
        "empty_message": "No fee records found for the selected filter.",
    })


@role_required(["TEACHER"])
def teacher_fees(request):
    maybe_run_29th_fee_reminders()
    ensure_student_fee_records()
    user = request.session.get("user") or {}
    if request.method == "POST":
        action = _param(request, "action")
        sid = _param(request, "student_id")
        if action == "remind_student" and sid:
            ping_chat = _param(request, "ping_chat") == "1"
            sent = send_teacher_student_fee_reminder(sid, course_code=_param(request, "course_code"), actor_name=_actor_name(request), ping_chat=ping_chat)
            if sent:
                messages.success(request, f"Fee reminder sent to student {sid}.")
            else:
                messages.info(request, f"Student {sid} has already paid this month's fee.")
        elif action == "alert_admin" and sid:
            alert_staff_about_unpaid_fee(sid, actor_name=_actor_name(request))
            messages.success(request, f"Analyst & Admin alerted about {sid}.")
        return redirect("panels:teacher_fees")

    rows = get_teacher_fee_rows(user)
    headers, table_rows = build_fee_table_data("TEACHER", rows, reverse("panels:teacher_fees"))
    return render(request, "panels/fees_management.html", {
        "page_title": "Student Fee Status",
        "active_role": "TEACHER",
        "panel_role": "TEACHER",
        "monthly_fee": MONTHLY_FEE_AMOUNT,
        "table_headers": headers,
        "table_rows": table_rows,
        "empty_message": "No course students found.",
    })


@role_required(["STUDENT"])
def student_fees(request):
    maybe_run_29th_fee_reminders()
    ensure_student_fee_records()
    user = request.session.get("user") or {}
    uid = str(user.get("user_id") or "").strip()
    sid = str(user.get("student_id") or uid).strip()
    if request.method == "POST" and _param(request, "action") == "submit_fee":
        ok, err = student_submit_fee(
            _param(request, "fee_id"), _param(request, "payment_method"), _param(request, "transaction_ref"),
            uid, student_id=sid, proof_file=request.FILES.get("proof_file"),
        )
        messages.success(request, "Fee submitted for admin verification.") if ok else messages.error(request, err or "Error submitting fee.")
        return redirect("panels:student_fees")

    owners = [{"student_id": sid}] if sid else []
    if uid:
        owners.append({"user_id": uid})
    records = list(fee_records_col().find({"$or": owners} if owners else {"student_id": sid}, {"_id": 0}).sort("billing_month", -1).limit(12))
    has_unpaid = any(r.get("status") in ("UNPAID", "OVERDUE") for r in records)
    custom_fee = get_student_monthly_fee(uid, sid)
    headers, table_rows = build_fee_table_data("STUDENT", records, reverse("panels:student_fees"))
    return render(request, "panels/fees_management.html", {
        "page_title": "My Fee Records",
        "active_role": "STUDENT",
        "panel_role": "STUDENT",
        "has_unpaid": has_unpaid,
        "monthly_fee": custom_fee,
        "student_id": sid,
        "table_headers": headers,
        "table_rows": table_rows,
        "empty_message": "No fee records yet. Contact Admin if this looks wrong.",
    })


@role_required(["ANALYST"])
def analyst_fees(request):
    maybe_run_29th_fee_reminders()
    ensure_student_fee_records()
    user = request.session.get("user") or {}
    if request.method == "POST":
        action = _param(request, "action")
        if action == "notify_teacher":
            doc, recipient, err = send_teacher_fee_risk_alert(
                _param(request, "student_id"),
                fee_status=_param(request, "fee_status", "UNPAID"),
                course_code=_param(request, "course_code"),
                actor_name=_actor_name(request),
                actor_role="ANALYST",
                actor_user_id=str(user.get("user_id") or ""),
                teacher_user_id=_param(request, "teacher_user_id"),
            )
            messages.success(request, f"Notified {recipient} about {doc['student_id']}.") if (doc and not err) else messages.error(request, err or "Could not notify teacher.")
        elif action == "rescore":
            try:
                res = run_prediction_pipeline(persist=True)
                invalidate_cache()
                messages.success(request, f"Risk scores updated with fee status ({res.get('predictions_generated', 0)} scored).")
            except Exception as exc:
                messages.error(request, f"Re-score failed: {exc}")
        return redirect("panels:analyst_fees")

    rows = analyst_get_fee_risk_rows()
    headers, table_rows = build_fee_table_data("ANALYST", rows, reverse("panels:analyst_fees"))
    return render(request, "panels/fees_management.html", {
        "page_title": "Fee Risk Analytics",
        "active_role": "ANALYST",
        "panel_role": "ANALYST",
        "monthly_fee": MONTHLY_FEE_AMOUNT,
        "table_headers": headers,
        "table_rows": table_rows,
        "empty_message": "No fee records found for this month.",
    })
