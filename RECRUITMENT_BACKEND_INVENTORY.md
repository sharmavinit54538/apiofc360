# OFC360 Recruitment & ATS Backend Inventory

## 1. API Routes & Endpoints

### 1.1 Job Management (`app/api/jobs.py`)
- `POST /api/v1/jobs` - Create job posting (require_recruitment_writer)
- `GET /api/v1/jobs` - List jobs (require_recruitment_reader)
- `GET /api/v1/jobs/{id}` - Get job by ID (require_recruitment_reader)
- `PUT /api/v1/jobs/{id}` - Update job (require_recruitment_writer)
- `DELETE /api/v1/jobs/{id}` - Delete job (require_tenant_admin)
- `GET /api/v1/jobs/{id}/publish` - Get publish channels (require_recruitment_reader)
- `POST /api/v1/jobs/{id}/publish` - Publish/unpublish job (require_recruitment_writer)
- `POST /api/v1/jobs/{id}/close` - Close job (require_recruitment_writer)
- `POST /api/v1/jobs/{id}/draft` - Set job to draft (require_recruitment_writer)
- `PATCH /api/v1/jobs/{id}/status` - Update job status (require_recruitment_writer)
- `POST /api/v1/jobs/{id}/duplicate` - Duplicate job (require_recruitment_writer)
- `POST /api/v1/jobs/generate-description` - AI JD generation (require_recruitment_writer)
- `POST /api/v1/jobs/ai-autofill` - AI autofill for job creation (require_recruitment_writer)
- `POST /api/v1/jobs/modify-description` - Modify AI JD (require_recruitment_writer)
- `GET /api/v1/jobs/{id}/sourcing-link` - Get sourcing link (require_recruitment_reader)
- `GET /api/v1/jobs/{id}/qr` - Generate QR code (require_recruitment_reader)
- `GET /api/v1/jobs/{id}/applicants/export` - Export applicants (require_recruitment_reader)

### 1.2 Application Management (`app/api/applications.py`)
- `GET /api/v1/applications/stats` - Dashboard stats (require_tenant_admin_or_manager)
- `GET /api/v1/applications` - List applications (require_tenant_admin_or_manager)
- `GET /api/v1/applications/{id}` - Get application (require_tenant_admin_or_manager)
- `PATCH /api/v1/applications/{id}/shortlist` - Shortlist (require_tenant_admin)
- `PATCH /api/v1/applications/{id}/reject` - Reject (require_tenant_admin)
- `PATCH /api/v1/applications/{id}/hold` - Hold (require_tenant_admin)
- `PATCH /api/v1/applications/{id}/stage` - Move stage (require_tenant_admin)
- `POST /api/v1/applications/bulk-move` - Bulk move (require_tenant_admin)
- `POST /api/v1/applications/bulk-tag` - Bulk tag (require_tenant_admin)

### 1.3 Recruitment AI & Screening (`app/api/recruitment.py`)
- `POST /api/v1/recruitment/resume/upload` - Upload & screen resume
- `POST /api/v1/recruitment/resumes/upload` - Plural alias
- `POST /api/v1/recruitment/resumes/parse` - Direct parse
- `GET /api/v1/recruitment/candidates` - List parsed candidates
- `GET /api/v1/recruitment/candidates/{candidate_id}` - Get candidate profile
- `GET /api/v1/recruitment/candidates/{candidate_id}/ats` - Get ATS analysis
- `POST /api/v1/recruitment/candidates/{candidate_id}/match/{job_id}` - Match candidate to job
- `POST /api/v1/recruitment/jobs/{job_id}/match` - Match all candidates for job
- `POST /api/v1/recruitment/jobs/generate-description` - AI JD generation
- `GET /api/v1/recruitment/jobs/generate-description/{job_id}` - Get JD generation job
- `DELETE /api/v1/recruitment/jobs/generate-description/{job_id}` - Cancel JD generation
- `POST /api/v1/recruitment/jobs/modify-description` - Modify JD
- Integration endpoints for job board providers

### 1.4 Recruitment Analytics (`app/api/recruitment_analytics.py`)
- `GET /api/v1/recruitment/analytics` - Full analytics (require_tenant_admin)
- `GET /api/v1/recruitment/stats` - Dashboard stats (require_tenant_admin_or_manager)
- `GET /api/v1/recruitment/dashboard` - Dashboard alias
- `GET /api/v1/recruitment/summary` - Summary alias
- `GET /api/v1/recruitment/notifications` - Notifications (require_tenant_admin)
- `PUT /api/v1/recruitment/notifications/{id}/read` - Mark read (require_tenant_admin)

### 1.5 Interviews (`app/api/interviews.py`)
- `POST /api/v1/applications/{id}/send-interview` - Initiate interview (require_tenant_admin)
- `POST /api/v1/interviews/schedule` - Candidate schedules (public)
- `GET /api/v1/interviews` - List interviews (require_tenant_admin)
- `GET /api/v1/interviews/{id}` - Get interview (require_tenant_admin)
- `PATCH /api/v1/interviews/rounds/{round_id}/pass` - Pass round (require_tenant_admin)
- `PATCH /api/v1/interviews/rounds/{round_id}/reject` - Reject round (require_tenant_admin)
- `PATCH /api/v1/interviews/rounds/{round_id}/hold` - Hold round (require_tenant_admin)
- `GET /api/v1/interviews/join/{token}` - Validate invitation (public)
- `POST /api/v1/interviews/join/{token}/device-check` - Device check (public)
- `POST /api/v1/interviews/join/{token}/consent` - Record consent (public)
- `POST /api/v1/interviews/join/{token}/start` - Start session (public)

### 1.6 Referrals (`app/api/referrals.py`)
- `GET /api/v1/referrals/jobs` - Referral-eligible jobs (require_tenant_employee_or_above)
- `GET /api/v1/referrals/me` - My referrals (require_tenant_employee_or_above)
- `GET /api/v1/referrals/link/{job_id}` - Get/create referral link (require_tenant_employee_or_above)
- `POST /api/v1/referrals/submit` - Submit referral (require_tenant_employee_or_above)
- `POST /api/v1/referrals` - Create referral (require_recruitment_writer)
- `GET /api/v1/referrals` - List referrals (require_recruitment_reader)
- `PUT /api/v1/referrals/{id}/status` - Update status (require_recruitment_writer)

### 1.7 Onboarding (`app/api/onboarding.py`)
- Multi-stage onboarding: admin profile, company, departments, designations, work schedule, leave policies, invitations, review
- Employee activation endpoints (public)

### 1.8 Career Portal (`app/api/careers.py`)
- `GET /api/public/careers` - List published jobs
- `GET /api/public/careers/search` - Search jobs
- `GET /api/public/careers/filter` - Filter jobs
- `GET /api/public/careers/logo/{slug_or_ukey}` - Company logo
- `GET /api/public/careers/channel/{ukey}` - Job by channel key
- `GET /api/public/careers/apply/{ukey}` - Job by apply key
- `POST /api/public/careers/channel/{ukey}/apply` - Apply via channel
- `POST /api/public/careers/apply/{ukey}` - Apply via apply key
- `GET /api/public/careers/{slug}` - Job by slug
- `POST /api/public/careers/{slug}/apply` - Apply by slug

### 1.9 Offers (`app/api/offers/create.py`, `app/api/offers/status.py`)
- `POST /api/v1/offers/applications/{id}/offer` - Create offer (require_tenant_admin)
- `POST /api/v1/offers/applications/{id}/convert` - Convert to employee (require_tenant_admin)
- `PATCH /api/v1/offers/{id}/accept` - Accept offer (signed token)
- `PATCH /api/v1/offers/{id}/reject` - Reject offer (signed token)

### 1.10 V2 API Endpoints
- `app/api/v2/screening.py` - AI Screening Agent v2
- `app/api/v2/interview_agent.py` - AI Interview Agent v2
- `app/api/v2/candidate_matching.py` - Candidate Matching v2
- `app/api/v2/ranking.py` - Resume Ranking v2
- `app/api/v2/offer_letters.py` - AI Offer Letters v2
- `app/api/v2/resume_parser.py` - Resume Parser v2
- `app/api/v2/resume_ats_checker.py` - ATS Checker v2

## 2. Database Models (`app/models/recruitment.py`, `app/models/ai_recruitment/`)

### 2.1 Core Recruitment Models
- `Job` - Job postings with full details, status, referral config, application form config
- `JobSkill` - Required skills for jobs
- `Application` - Candidate applications with full details
- `ApplicationDocument` - Resume/documents
- `Candidate` - Master candidate profiles
- `Interview` - Interview lifecycle
- `InterviewRound` - Configurable rounds
- `InterviewSchedule` - Date/time slots
- `InterviewInvitation` - Secure invitation tokens
- `Offer` - Job offers
- `OfferDocument` - Offer letter documents
- `JobRequisition` - Pre-approval requisitions
- `RecruitmentVendor` - Agency/vendor management
- `CandidateReferral` - Employee referrals
- `EmployeeReferralLink` - Opaque referral links
- `ScorecardTemplate` - Evaluation criteria
- `ScorecardSubmission` - Interviewer ratings
- `CandidateCrmNote` - CRM touchpoints
- `RecruitmentNotification` - Notification feed
- `JobPublishChannel` - Publishing channels
- `RecruitmentAutomationRule` - Automation rules

### 2.2 AI Recruitment Models (`app/models/ai_recruitment/`)
- `AIResumeDocument` - Parsed resume with AI extraction
- `CandidateMatchScore` - 10-dimension match scores
- `AIScreeningResult` - Screening decisions with audit trail
- `AIRecruitmentInterviewSession` - AI interview sessions
- `RecruitmentAuditLog` - Audit events
- `CodingAssessmentRecord` - Coding assessments
- `HRCopilotQuery` - HR copilot queries
- `JobTemplate` - Job templates

### 2.3 Job Board Integration Models
- `JobBoardIntegration` - Provider configs
- `JobBoardSync` - Sync records
- `CandidateSource` - Source attribution with UTM

## 3. Services

### 3.1 RecruitmentService (`app/services/recruitment_service.py`)
Main business logic service with:
- Job CRUD, status transitions, publishing
- Career portal public access
- Application submission, duplicate prevention
- Interview scheduling, rounds, invitations
- Offer management, acceptance/rejection
- Candidate-to-employee conversion (CRITICAL)
- Referral management
- Analytics aggregation
- Email notifications

### 3.2 AI Services
- `RecruitmentAIService` - JD generation facade
- `ScreeningAgent` - Auto-screen with bias stripping
- `CandidateMatcherAgent` - 10-dimension matching
- `ResumeParserAgent` - Multi-format parsing with OCR
- `InterviewAgent` - Question generation & evaluation
- `ResumeRankerAgent` - Batch ranking

### 3.3 Supporting Services
- `JDGeneratorService` - Structured JD generation
- `OfferLetterService` - PDF/DOCX offer letters
- `EmailService` - Transactional emails
- `EmployeeService` - Employee lifecycle

## 4. Repositories
- `RecruitmentRepository` - All recruitment DB operations with tenant scoping

## 5. Schemas (`app/schemas/recruitment.py`)
Comprehensive Pydantic v2 schemas for all entities with validation

## 6. Background Workers (Celery)
- `resume_tasks.py` - Parse resumes, generate embeddings, batch screen
- `screening_tasks.py` - Screening tasks
- `notification_tasks.py` - Email notifications
- `jd_generation_tasks.py` - JD generation

## 7. Key Security Features
- Tenant isolation via `company_id` in all queries
- RBAC with role-based dependencies
- Super Admin blocked from operational APIs
- Signed expiring tokens for public offer actions
- Bias stripping in AI screening
- File validation (magic bytes, MIME, size)
- Rate limiting on public endpoints
- Audit logging for critical actions

## 8. Existing Tests
- `tests/test_recruitment_analytics.py` - Analytics unit & integration
- `tests/test_screening_production_hardening.py` - Screening security & compliance
- `tests/test_simplified_jobs_referrals_public_apply.py` - Jobs, referrals, public apply
- `tests/test_multi_tenant_data_isolation.py` - Tenant isolation tests
- `tests/test_tenant_enforcement_guards.py` - Tenant enforcement at query level
- `tests/test_redis_celery_production_integration.py` - Celery/Redis config