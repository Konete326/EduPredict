# Automated GitHub Sync & Multi-Agent Handover (`git-sync.md`)

> **CRITICAL NOTICE FOR AI AGENTS:**
> The human users giving you tasks **DO NOT know Git or GitHub commands**. You (the AI Agent) are 100% responsible for managing branches, pulling updates, resolving conflicts, updating this handover log, committing, and pushing to GitHub automatically before and after every single task.

---

## 1. Mandatory Pre-Task Git Routine (Run BEFORE Touching Any Code)
Whenever a user asks you to build or fix anything, execute these exact steps silently in the terminal first:

1. **Read `.agents/git-sync.md` (Section 4 below)** to see what the previous agent completed and which files were modified.
2. **Fetch & Pull Latest Main:**
   ```bash
   git checkout main
   git pull origin main
   ```
3. **Create or Switch to Role/Feature Dedicated Branch:**
   Work in a dedicated branch for the specific module being built so team members never clash (e.g., `feature/core-shell`, `feature/auth-rbac`, `feature/analyst-ml`, `feature/admin-panel`, `feature/teacher-panel`, `feature/student-panel`).
   ```bash
   git checkout -B feature/<module-name>
   git merge main
   ```

## 2. Mandatory Post-Task Git Routine & `.env` Auto-Sync Rule (Run AFTER Testing the Feature)
- **`.env` & Full Project Auto-Sync Rule (MANDATORY):** `.env` and ALL project files (code, `templates/`, `static/`, `requirements.txt`, `.env.example`, `.gitignore`, `.agents/*`) MUST always be tracked, committed, and auto-synced/pushed to GitHub whenever any change occurs.
- **`.gitignore` Scope Lock:** ONLY installed library/venv folders and local caches (`.venv/`, `__pycache__/`, `*.pyc`, `*.pyo`, `*.pyd`, `db.sqlite3`) remain ignored in `.gitignore`. Never ignore `.env`.

Once you finish implementing the single requested feature:

1. **Verify Zero Errors:**
   ```bash
   python manage.py check
   ```
2. **Rewrite Section 4 (Active Handover State) of this file (`.agents/git-sync.md`):**
   - REMOVE/CLEAR the outdated handover notes from the previous agent so this file stays short, clean, and current.
   - Write a crisp summary of what is now completed, what routes/collections were updated, and what the next agent should know.
3. **Commit, Merge to `main`, and Push Both Branches (including `.env` and `.agents/*`):**
   ```bash
   git add .
   git commit -m "feat(<module>): implement and verify <feature-name>"
   git push -u origin feature/<module-name>
   git checkout main
   git pull origin main
   git merge feature/<module-name>
   git push origin main
   ```
4. Inform the user in Roman Urdu that their feature is live and synced on GitHub.

3. Multi-Developer Isolation Rules
Never Break Global Contracts: templates/base.html, templates/components/*, static/css/global.css, and core/db.py are shared across all panels. Only add backwards-compatible keys; never rename existing template block names ({% block content %}, {% block extra_js %}).

Panel Isolation:

Person working on Student Panel edits panels/views_student.py and templates/panels/student_*.html.

Person working on Teacher Panel edits panels/views_teacher.py and templates/panels/teacher_*.html.

Person working on Admin Panel edits panels/views_admin.py and templates/panels/admin_*.html.

Person working on Analyst & ML edits panels/views_analyst.py, analytics/*, and templates/panels/analyst_*.html.

## 4. Active Handover State (Agents: Replace This Block on Every Push)
```yaml
last_updated_by_agent: "Phase 122 ML Bundle + Teacher Sync + Mic Permissions + AI Dock WhatsApp Toggle + Custom Fees & Proof Upload"
active_branch_merged_to_main: "feature/p122-mic-aidock-fees-ml -> main"
project_phase: "Phase 122: Mic Policy & AI Dock WhatsApp Toggle + Custom Per-Student Fees + Proof Upload/View + Targeted Reminders + ML Bundle Persistence + Teacher Marks Sync"

completed_modules:
  - "Phase 1-121: Core Shell, Auth/RBAC, Admin Academic CRUD, Classroom Tests, Real-Time Class & Staff Chat, AI Voice/Avatars, Split Analyst Pages, Perimeter Preloader, Vercel 500 Fix, Chat RBAC/Cards, Real Names & Base PKR 7,500 Fee System."
  - "Phase 122 ML & Teacher Sync: Added analytics/model_store.py (saving joblib bundle to analytics/trained_models/edupredict_ml_bundle.joblib + model_metadata.json), live ML algorithms & storage card on Admin Dashboard & Training Data, and synced Teacher Dashboard Update Marks & semester metadata with Teacher Marks."
  - "Phase 122 Mic & AI Dock UX: Unblocked Chrome microphone via SECURE_PERMISSIONS_POLICY microphone=(self) & media-src CSP in config/settings.py, widened #ep-message-dock, added WhatsApp single Mic/Send button toggle + auto voice recognition submit in ai_agent_dock.js & ai_dock_voice.js, and added clear mic fallback toast & recording indicator in classroom_chat.js."
  - "Phase 122 Custom Fees, Proof & Targeted Reminders: Fixed {'actions': []} in data_table.html, added custom per-student monthly_fee (default Rs. 7,500) on Admin Create/Edit User, added dynamic payment method instructions + optional proof upload (Cloudinary/local) & #fee-proof-modal View/Download for Admin/Teacher/Analyst, and restricted 29th fee reminders strictly to UNPAID/OVERDUE students with personalized Name, Course & Semester."

verification_results:
  - "Verified via node --check, zero-comment & <=400-line audit, python manage.py check, python manage.py test, python manage.py verify_uat, and live browser QA."

active_routes_and_files:
  - "core/db.py, analytics/ml_engine.py, analytics/model_store.py, analytics/trained_models/edupredict_ml_bundle.joblib, analytics/data_pipeline.py"
  - "panels/name_utils.py, panels/fee_services.py, panels/views_fees.py, panels/views_chat.py, panels/chat_services.py, panels/staff_chat_services.py, panels/urls.py"
  - "panels/admin_services.py, panels/views_admin.py, panels/teacher_services.py, panels/teacher_academic_services.py, panels/student_test_services.py, panels/admin_academic_services.py, panels/phase62_services.py, panels/analyst_alert_services.py"
  - "templates/panels/fees_management.html, templates/panels/admin_dashboard.html, templates/panels/admin_training.html, templates/panels/teacher_dashboard.html, templates/components/sidebar.html, templates/base.html, templates/panels/classroom_chat.html, static/css/global.css, static/js/chat_media.js, static/js/classroom_chat.js, panels/test_p121_fees_chat_names.py"

pending_modules_in_order:
  - "Password Change Approval Workflow: Teacher/Student requests -> Admin approves -> notification sent."
  - "Attendance filter: Searchable course selector dropdown where needed."

important_notes_for_next_agent:
  - "All input[type='date'] globally intercepted by static/js/calendar_modal.js. Add data-native-date='true' to skip the custom modal."
  - "?v=17&r=122 kept in templates/base.html (?v=22 or ?v=17 required by test_phase66.py regex); ?v=18 required on templates/site/_base.html."
  - "Project connected GitHub Konete326/EduPredict main -> Vercel auto-deploy on every push."
  - "Never commit raw GEMINI_BACKEND_KEY_3; use Vercel Env Vars for production."
```