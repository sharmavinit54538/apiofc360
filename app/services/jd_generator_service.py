"""Job Description Generator Service — AI-powered dynamic JD generation.

Generates structured, production-grade, ATS-optimized job descriptions from recruiter input.
Strictly respects recruiter-provided skills, experience constraints, company context,
and provides multi-provider LLM inference with deterministic fallback generation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.core.exceptions import AppException
from app.llm.client import get_llm_client
from app.llm.response_parser import ResponseParser
from app.schemas.recruitment import (
    JobDescriptionExperienceSchema,
    JobDescriptionStructuredRequest,
    JobDescriptionStructuredResponse,
)

logger = logging.getLogger(__name__)

CANONICAL_SKILL_MAP: dict[str, str] = {
    "react": "React",
    "reactjs": "React",
    "react.js": "React",
    "react js": "React",
    "ts": "TypeScript",
    "typescript": "TypeScript",
    "js": "JavaScript",
    "javascript": "JavaScript",
    "python": "Python",
    "py": "Python",
    "python3": "Python",
    "node": "Node.js",
    "nodejs": "Node.js",
    "node.js": "Node.js",
    "fastapi": "FastAPI",
    "fast api": "FastAPI",
    "django": "Django",
    "flask": "Flask",
    "express": "Express.js",
    "expressjs": "Express.js",
    "postgres": "PostgreSQL",
    "postgresql": "PostgreSQL",
    "postgre": "PostgreSQL",
    "docker": "Docker",
    "k8s": "Kubernetes",
    "kubernetes": "Kubernetes",
    "aws": "AWS",
    "amazon web services": "AWS",
    "gcp": "Google Cloud (GCP)",
    "google cloud": "Google Cloud (GCP)",
    "azure": "Microsoft Azure",
    "microsoft azure": "Microsoft Azure",
    "graphql": "GraphQL",
    "rest": "REST APIs",
    "restful": "REST APIs",
    "rest api": "REST APIs",
    "git": "Git",
    "github": "GitHub",
    "gitlab": "GitLab",
    "ci/cd": "CI/CD",
    "cicd": "CI/CD",
    "mongodb": "MongoDB",
    "mongo": "MongoDB",
    "redis": "Redis",
    "sql": "SQL",
    "nosql": "NoSQL",
    "nextjs": "Next.js",
    "next.js": "Next.js",
    "vue": "Vue.js",
    "vuejs": "Vue.js",
    "vue.js": "Vue.js",
    "angular": "Angular",
    "angularjs": "Angular",
    "c++": "C++",
    "cpp": "C++",
    "c#": "C#",
    "csharp": "C#",
    "golang": "Go",
    "go": "Go",
    "java": "Java",
    "spring": "Spring Boot",
    "springboot": "Spring Boot",
    "terraform": "Terraform",
    "kafka": "Apache Kafka",
    "spark": "Apache Spark",
    "tailwind": "Tailwind CSS",
    "tailwindcss": "Tailwind CSS",
    "redux": "Redux",
    "html": "HTML5",
    "css": "CSS3",
    "sass": "SASS/SCSS",
    "scss": "SASS/SCSS",
    "jira": "Jira",
    "linux": "Linux",
}

_SYSTEM_PROMPT = """You are an experienced enterprise HR business partner and talent acquisition writer.
Your role is to generate a clear, accurate, role-appropriate, structured Job Description (JD) across technical and non-technical functions alike.

CRITICAL ACCURACY & INTEGRITY RULES:
1. DOMAIN & ROLE FIDELITY: Tailor responsibilities, skills, and qualifications strictly to the actual role and job category (e.g., Accountant -> GST, bookkeeping, financial reporting; Sales Executive -> client acquisition, sales targets, communication; Delivery Executive -> route coordination, timely customer deliveries, vehicle/order safety; Office Assistant -> administrative coordination, scheduling, documentation; Software Engineer -> relevant engineering skills). NEVER insert software engineering, Agile, CI/CD, or coding jargon into non-technical jobs unless explicitly requested.
2. REQUIRED SKILLS: Include ALL HR-supplied required skills explicitly without dropping any. If no required skills were supplied, infer 3-5 realistic core skills strictly matching that role/domain.
3. PREFERRED SKILLS: Provide 2-4 complementary preferred skills relevant to that exact role only. Never turn preferred skills into mandatory requirements.
4. EXPERIENCE FIDELITY: Strictly respect the requested experience level and min/max years. Never invent conflicting experience bounds.
5. NO FABRICATED POLICIES OR BENEFITS: NEVER invent company benefits, salaries, perks, bonuses, legal policies, or mandatory certifications that were not provided by HR/company. If company benefits are not provided, return an empty list [] for "benefits".
6. JSON ONLY: Output MUST be strictly valid JSON matching the exact schema requested. No markdown wrappers or preamble outside the JSON."""


class CacheEntry:
    def __init__(self, data: dict[str, Any], ttl_seconds: float = 600.0) -> None:
        self.data = data
        self.created_at = time.time()
        self.ttl_seconds = ttl_seconds

    @property
    def is_expired(self) -> bool:
        return (time.time() - self.created_at) > self.ttl_seconds


class JDGeneratorService:
    """AI Service for dynamic, production-grade Job Description generation."""

    _instance: Optional[JDGeneratorService] = None

    def __init__(self) -> None:
        self.llm = get_llm_client()
        self._cache: Dict[str, CacheEntry] = {}
        self._in_flight: Dict[str, asyncio.Future] = {}
        self._lock = asyncio.Lock()

    @classmethod
    def get_instance(cls) -> JDGeneratorService:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @staticmethod
    def normalize_skill(skill: str) -> str:
        """Normalize a skill name to canonical title casing or standard notation."""
        s = skill.strip()
        lower = s.lower()
        if lower in CANONICAL_SKILL_MAP:
            return CANONICAL_SKILL_MAP[lower]
        # Preserve capitalization if already PascalCase/UPPERCASE, else Title Case
        if any(c.isupper() for c in s[1:]):
            return s
        return s.capitalize()

    @classmethod
    def normalize_skill_list(cls, skills: list[str]) -> list[str]:
        """Normalize and deduplicate a list of skill strings."""
        result: list[str] = []
        seen = set()
        for raw in skills:
            if not raw:
                continue
            for item in str(raw).split(","):
                norm = cls.normalize_skill(item)
                if norm and norm.lower() not in seen:
                    seen.add(norm.lower())
                    result.append(norm)
        return result

    def _generate_cache_key(self, payload: JobDescriptionStructuredRequest) -> str:
        """Generate deterministic cache key for in-flight deduplication and caching."""
        raw_benefits = payload.company_benefits
        benefits_key = (
            [str(b).strip().lower() for b in raw_benefits if str(b).strip()]
            if isinstance(raw_benefits, list)
            else str(raw_benefits or "").strip().lower()
        )
        key_data = {
            "title": payload.job_title.lower().strip(),
            "category": (payload.category or "").lower().strip(),
            "skills": sorted([s.lower() for s in payload.skills]),
            "location": payload.location.lower().strip(),
            "exp_min": payload.experience_min,
            "exp_max": payload.experience_max,
            "exp_level": (payload.experience_level or payload.experience or "").lower().strip(),
            "emp_type": payload.employment_type.lower().strip(),
            "dept": (payload.department or "").lower().strip(),
            "tone": payload.tone.lower().strip(),
            "length": payload.length.lower().strip(),
            "work_mode": (payload.work_mode or "").lower().strip(),
            "company": (payload.company_name or "").lower().strip(),
            "benefits": benefits_key,
            "salary_min": payload.salary_min,
            "salary_max": payload.salary_max,
            "currency": (payload.currency or "").lower().strip(),
        }
        raw_str = json.dumps(key_data, sort_keys=True)
        return hashlib.sha256(raw_str.encode("utf-8")).hexdigest()

    @staticmethod
    def _parse_company_benefits(raw: list[str] | str | None) -> list[str]:
        if isinstance(raw, list):
            return [str(item).strip() for item in raw if str(item).strip()]
        if isinstance(raw, str):
            return [line.lstrip("- ").strip() for line in raw.splitlines() if line.strip()]
        return []

    @staticmethod
    def _infer_role_profile(title: str, department: str, category: str | None) -> dict[str, Any]:
        """Return role-appropriate skills, responsibilities, qualifications, and education across all industries."""
        blob = f"{title} {department} {category or ''}".lower()

        profiles: list[tuple[tuple[str, ...], dict[str, Any]]] = [
            (
                ("accountant", "accounting", "bookkeep", "gst", "tax", "finance", "audit", "payroll", "accounts"),
                {
                    "domain": "finance",
                    "dept_default": "Finance & Accounting",
                    "skills": ["Accounting", "GST Compliance", "Financial Reporting", "Bookkeeping", "Bank Reconciliation"],
                    "preferred": ["Tally / ERP Accounting", "Spreadsheet Modeling", "Tax Filing & TDS"],
                    "responsibilities": [
                        "Manage day-to-day bookkeeping, general ledger entries, and accounts payable/receivable",
                        "Prepare monthly, quarterly, and annual financial statements and variance reports",
                        "Handle GST reconciliations, statutory tax filings, and audit documentation accurately",
                        "Maintain accurate vendor invoices, expense vouchers, and bank reconciliations",
                    ],
                    "education": ["Bachelor's degree in Commerce, Accounting, or Finance (or equivalent qualification)"],
                },
            ),
            (
                ("sales", "business development", "bdm", "bde", "account executive", "field sales", "relationship manager"),
                {
                    "domain": "sales",
                    "dept_default": "Sales",
                    "skills": ["Customer Acquisition", "Sales Target Execution", "Communication", "Negotiation", "Pipeline Management"],
                    "preferred": ["CRM Reporting", "Account Management", "Market Research"],
                    "responsibilities": [
                        "Identify and qualify new prospective customers and drive end-to-end sales conversions",
                        "Achieve monthly and quarterly revenue targets through structured outreach and follow-ups",
                        "Build and nurture strong client relationships and understand customer requirements",
                        "Maintain accurate sales pipeline records, proposals, and deal forecasts",
                    ],
                    "education": ["Bachelor's degree in Business, Marketing, or related field (or equivalent sales experience)"],
                },
            ),
            (
                ("hr ", "human resource", "recruiter", "talent", "people ops", "hrbp", "hr executive"),
                {
                    "domain": "hr",
                    "dept_default": "Human Resources",
                    "skills": ["Recruitment", "Employee Onboarding", "Employee Relations", "HR Operations", "Communication"],
                    "preferred": ["HRMS Administration", "Attendance & Leave Coordination", "Policy Documentation"],
                    "responsibilities": [
                        "Coordinate end-to-end hiring including job postings, screening, and interview scheduling",
                        "Manage smooth employee onboarding, documentation verification, and induction programs",
                        "Support employee engagement, grievance handling, and day-to-day HR operations",
                        "Maintain accurate employee records, attendance coordination, and statutory compliance trackers",
                    ],
                    "education": ["Bachelor's or Master's degree in Human Resources, Business Administration, or related field"],
                },
            ),
            (
                ("delivery", "courier", "dispatch", "driver", "logistics", "warehouse", "fleet", "supply chain"),
                {
                    "domain": "logistics",
                    "dept_default": "Logistics & Delivery",
                    "skills": ["Timely Order Delivery", "Route Navigation", "Customer Handover", "Shipment Verification", "Safety Compliance"],
                    "preferred": ["Inventory Handling", "Delivery Tracking Apps", "Local Area Knowledge"],
                    "responsibilities": [
                        "Ensure accurate and on-time pickup and delivery of assigned orders across designated routes",
                        "Verify package condition, delivery receipts, and proof of delivery during customer handover",
                        "Follow road safety standards, company delivery SOPs, and vehicle maintenance checks",
                        "Communicate proactively with dispatch and customers regarding delivery status updates",
                    ],
                    "education": ["High School / Secondary School completion or equivalent practical logistics experience"],
                },
            ),
            (
                ("office assistant", "admin", "front desk", "reception", "clerical", "coordinator", "executive assistant"),
                {
                    "domain": "admin",
                    "dept_default": "Administration",
                    "skills": ["Office Coordination", "Documentation & Filing", "Scheduling", "Vendor Coordination", "Written Communication"],
                    "preferred": ["Office Productivity Suites", "Travel & Event Logistics", "Inventory Tracking"],
                    "responsibilities": [
                        "Coordinate daily office operations, meeting schedules, visitor reception, and correspondence",
                        "Maintain organized physical and digital administrative records, invoices, and registers",
                        "Manage office supplies, vendor follow-ups, and facility support requests smoothly",
                        "Assist department teams with clerical tasks, document preparation, and internal coordination",
                    ],
                    "education": ["Graduate degree or Diploma in Administration / Office Management or relevant experience"],
                },
            ),
            (
                ("customer support", "support executive", "helpdesk", "customer service", "client support", "call center"),
                {
                    "domain": "support",
                    "dept_default": "Customer Support",
                    "skills": ["Customer Communication", "Issue Resolution", "Active Listening", "Ticket Management", "Empathy"],
                    "preferred": ["Helpdesk Tools", "SLA Adherence", "Multilingual Support"],
                    "responsibilities": [
                        "Resolve customer inquiries accurately and empathetically across phone, email, and chat channels",
                        "Log, categorize, and track support tickets while adhering to response and resolution SLAs",
                        "Escalate complex issues to internal specialists with clear reproduction notes",
                        "Document recurring customer questions to improve self-service help resources",
                    ],
                    "education": ["Bachelor's degree or equivalent customer-facing support experience"],
                },
            ),
            (
                ("marketing", "social media", "seo", "content", "brand", "campaign", "growth"),
                {
                    "domain": "marketing",
                    "dept_default": "Marketing",
                    "skills": ["Campaign Planning", "Content Creation", "Digital Marketing", "Audience Research", "Copywriting"],
                    "preferred": ["SEO/SEM Analytics", "Social Media Management", "Email Automation"],
                    "responsibilities": [
                        "Plan and execute multi-channel marketing campaigns aligned with brand and lead goals",
                        "Create engaging written and visual campaign collateral across web, email, and social channels",
                        "Monitor campaign engagement metrics and optimize messaging to improve conversion",
                        "Collaborate with sales and design partners on product launches and promotional initiatives",
                    ],
                    "education": ["Bachelor's degree in Marketing, Communications, or equivalent practical experience"],
                },
            ),
            (
                ("nurse", "doctor", "medical", "pharmacist", "clinic", "healthcare", "therapist", "lab technician"),
                {
                    "domain": "healthcare",
                    "dept_default": "Healthcare",
                    "skills": ["Patient Care", "Clinical Documentation", "Hygiene & Safety Protocols", "Care Coordination", "Empathy"],
                    "preferred": ["Electronic Health Records", "Triage Support", "Quality Assurance"],
                    "responsibilities": [
                        "Deliver attentive, accurate, and compassionate patient care adhering to clinical protocols",
                        "Maintain timely, confidential patient records and clinical observation notes",
                        "Coordinate closely with attending physicians, care staff, and laboratory personnel",
                        "Uphold strict infection control, medication safety, and healthcare compliance standards",
                    ],
                    "education": ["Recognized clinical degree, nursing diploma, or allied healthcare qualification as applicable"],
                },
            ),
            (
                ("teacher", "faculty", "trainer", "tutor", "educator", "academic", "instructor", "professor"),
                {
                    "domain": "education",
                    "dept_default": "Education",
                    "skills": ["Curriculum Delivery", "Classroom Management", "Student Assessment", "Lesson Planning", "Communication"],
                    "preferred": ["Interactive Learning Tools", "Mentoring", "Parent/Student Counseling"],
                    "responsibilities": [
                        "Plan and deliver structured, engaging lessons tailored to student learning outcomes",
                        "Evaluate student progress through assignments, assessments, and constructive feedback",
                        "Foster an inclusive, disciplined, and supportive learning environment",
                        "Maintain academic attendance, progress records, and parent/coordinator updates",
                    ],
                    "education": ["Bachelor's or Master's degree in the relevant subject discipline and teaching qualification"],
                },
            ),
            (
                ("retail", "store", "cashier", "merchandis", "hospitality", "chef", "hotel", "housekeeping", "security", "guard", "safety"),
                {
                    "domain": "service_ops",
                    "dept_default": "Operations",
                    "skills": ["Customer Service", "Shift Discipline", "Standard Operating Procedures", "Teamwork", "Safety Awareness"],
                    "preferred": ["Point-of-Sale / Register Operations", "Inventory Checks", "Incident Reporting"],
                    "responsibilities": [
                        "Deliver welcoming, reliable service to guests, shoppers, or facility visitors",
                        "Follow standard operating, safety, and hygiene/security procedures consistently",
                        "Monitor floor readiness, stock/checklist logs, and escalate exceptions promptly",
                        "Work collaboratively with shift supervisors and teammates during peak hours",
                    ],
                    "education": ["High school completion, vocational certificate, or relevant practical experience"],
                },
            ),
            (
                ("legal", "compliance", "counsel", "advocate", "paralegal"),
                {
                    "domain": "legal",
                    "dept_default": "Legal & Compliance",
                    "skills": ["Contract Review", "Regulatory Compliance", "Legal Drafting", "Risk Assessment", "Policy Advisory"],
                    "preferred": ["Corporate Governance", "Data Privacy Standards", "Dispute Resolution"],
                    "responsibilities": [
                        "Draft, review, and negotiate commercial contracts, NDAs, and vendor agreements",
                        "Monitor statutory and regulatory compliance across internal business operations",
                        "Advise leadership and HR teams on legal risk, employment compliance, and governance",
                        "Maintain organized compliance registers and coordinate external counsel when needed",
                    ],
                    "education": ["LL.B. / Bachelor's in Law or recognized compliance certification"],
                },
            ),
            (
                ("qa", "quality assurance", "tester", "test engineer", "sdet"),
                {
                    "domain": "qa",
                    "dept_default": "Engineering",
                    "skills": ["Test Planning", "Manual & Automated Testing", "Bug Triage", "Regression Testing", "API Verification"],
                    "preferred": ["Playwright / Cypress", "CI Test Integration", "Performance Testing"],
                    "responsibilities": [
                        "Design and execute test plans, test cases, and regression suites across releases",
                        "Identify, document, and verify defects closely with product and engineering teams",
                        "Maintain automated end-to-end and API test suites for critical user journeys",
                        "Track release quality metrics and sign off on production readiness",
                    ],
                    "education": ["Bachelor's degree in Computer Science, Engineering, or relevant QA experience"],
                },
            ),
            (
                ("software", "developer", "engineer", "devops", "frontend", "backend", "full stack", "fullstack", "architect", "data scientist", "data analyst", "cloud", "sre", "it "),
                {
                    "domain": "tech",
                    "dept_default": "Information Technology",
                    "skills": ["System Design", "Clean Code", "Debugging & Optimization", "Version Control (Git)", "Automated Testing"],
                    "preferred": ["Cloud Infrastructure", "CI/CD Pipelines", "Security Best Practices"],
                    "responsibilities": [
                        "Design, develop, test, and maintain reliable software components and APIs",
                        "Collaborate across product, design, and engineering teams to deliver user-facing features",
                        "Conduct thorough code reviews and enforce quality, performance, and security standards",
                        "Diagnose production issues, monitor system health, and ship iterative improvements",
                    ],
                    "education": ["Bachelor's degree in Computer Science, Information Technology, or equivalent practical experience"],
                },
            ),
        ]

        for keywords, profile in profiles:
            if any(k in blob for k in keywords):
                return profile

        dept_label = (department or category or "Operations").strip() or "General"
        return {
            "domain": "general",
            "dept_default": dept_label,
            "skills": ["Communication", "Problem Solving", "Process Execution", "Time Management", "Collaboration"],
            "preferred": ["Domain Knowledge", "Documentation & Reporting", "Stakeholder Coordination"],
            "responsibilities": [
                f"Execute core day-to-day responsibilities effectively as a {title.strip()}",
                f"Collaborate with team members in {dept_label} to meet quality and timeline goals",
                "Maintain accurate operational records, status updates, and adherence to company SOPs",
                "Identify practical process improvements and support team objectives proactively",
            ],
            "education": ["Relevant degree, diploma, or equivalent practical experience for the role"],
        }

    def _format_experience_text(self, payload: JobDescriptionStructuredRequest) -> str:
        level = (payload.experience_level or "").strip()
        if payload.experience_max is not None and payload.experience_max > payload.experience_min:
            years = f"{int(payload.experience_min)}–{int(payload.experience_max)} years"
        elif payload.experience_min > 0:
            years = f"{int(payload.experience_min)}+ years"
        elif payload.experience and payload.experience.strip():
            years = payload.experience.strip()
        elif level.lower() == "fresher":
            years = "Fresher / 0 years"
        else:
            years = "0–1 years (Entry Level)"

        if level and level.lower() not in years.lower():
            return f"{level} ({years})"
        return years

    def _build_formatted_jd_markdown(
        self,
        *,
        title: str,
        summary: str,
        about_role: str,
        responsibilities: list[str],
        qualifications: list[str],
        required_skills: list[str],
        preferred_skills: list[str],
        exp_text: str,
        employment_type: str,
        work_mode: str,
        location: str,
        benefits: list[str],
    ) -> str:
        sections: list[str] = [
            f"## Job Overview\n\n{summary}\n\n{about_role}".strip(),
        ]
        if responsibilities:
            bullets = "\n".join(f"- {item}" for item in responsibilities)
            sections.append(f"## Key Responsibilities\n\n{bullets}")
        if qualifications:
            bullets = "\n".join(f"- {item}" for item in qualifications)
            sections.append(f"## Qualifications & Requirements\n\n{bullets}")
        if required_skills:
            bullets = "\n".join(f"- {item}" for item in required_skills)
            sections.append(f"## Required Skills\n\n{bullets}")
        if preferred_skills:
            bullets = "\n".join(f"- {item}" for item in preferred_skills)
            sections.append(f"## Preferred Skills\n\n{bullets}")
        sections.append(f"## Experience Requirements\n\n- {exp_text}")
        sections.append(
            "## Employment Details\n\n"
            f"- **Role Title:** {title}\n"
            f"- **Employment Type:** {employment_type}\n"
            f"- **Work Mode:** {work_mode}\n"
            f"- **Location:** {location}"
        )
        if benefits:
            bullets = "\n".join(f"- {item}" for item in benefits)
            sections.append(f"## Benefits\n\n{bullets}")
        return "\n\n".join(sections).strip()

    async def generate_structured_jd(
        self,
        payload: JobDescriptionStructuredRequest,
        company_context: Optional[dict[str, Any]] = None,
    ) -> JobDescriptionStructuredResponse:
        """Generate structured, recruiter-editable Job Description."""
        normalized_skills = self.normalize_skill_list(payload.skills)
        payload.skills = normalized_skills

        company_name = payload.company_name
        industry = payload.industry or ""
        if company_context:
            company_name = company_name or company_context.get("name") or company_context.get("company_name")
            if not industry:
                industry = str(company_context.get("industry") or "")
        company_name = company_name or "Our Organization"
        if not payload.department or not payload.department.strip():
            profile = self._infer_role_profile(payload.job_title, "", payload.category)
            payload.department = payload.category or profile["dept_default"]

        cache_key = self._generate_cache_key(payload)

        # 1. Check TTL Cache
        if cache_key in self._cache and not self._cache[cache_key].is_expired:
            logger.info("AI JD Generation CACHE HIT | title='%s' | key=%s", payload.job_title, cache_key[:8])
            return JobDescriptionStructuredResponse(**self._cache[cache_key].data)

        # 2. In-flight request deduplication
        future_to_await = None
        async with self._lock:
            if cache_key in self._cache and not self._cache[cache_key].is_expired:
                return JobDescriptionStructuredResponse(**self._cache[cache_key].data)

            if cache_key in self._in_flight:
                logger.info("AI JD Generation DEDUPLICATING in-flight request | title='%s'", payload.job_title)
                future_to_await = self._in_flight[cache_key]
            else:
                loop = asyncio.get_running_loop()
                future_to_await = loop.create_future()
                self._in_flight[cache_key] = future_to_await
                is_leader = True

        if "is_leader" not in locals():
            raw_dict = await future_to_await
            return JobDescriptionStructuredResponse(**raw_dict)

        # 3. Perform AI Generation
        start_time = time.perf_counter()
        logger.info(
            "START AI JD Generation | title='%s' | dept='%s' | exp_min=%.1f | exp_max=%s | skills=%s",
            payload.job_title,
            payload.department,
            payload.experience_min,
            payload.experience_max,
            normalized_skills,
        )

        try:
            result_dict = await self._generate_from_llm(payload, company_name, industry)
            if not isinstance(result_dict, dict):
                result_dict = self._build_structured_fallback(payload, company_name, industry)
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            logger.info("SUCCESS AI JD Generation | title='%s' | elapsed=%.1fms", payload.job_title, elapsed_ms)

            self._cache[cache_key] = CacheEntry(result_dict, ttl_seconds=600.0)
            if not future_to_await.done():
                future_to_await.set_result(result_dict)
            return JobDescriptionStructuredResponse(**result_dict)

        except Exception as exc:
            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            logger.warning(
                "AI JD Generation LLM Exception (falling back to structured generator) | err=%s | elapsed=%.1fms",
                exc,
                elapsed_ms,
            )
            fallback_dict = self._build_structured_fallback(payload, company_name, industry)
            self._cache[cache_key] = CacheEntry(fallback_dict, ttl_seconds=300.0)
            if not future_to_await.done():
                future_to_await.set_result(fallback_dict)
            return JobDescriptionStructuredResponse(**fallback_dict)

        finally:
            async with self._lock:
                self._in_flight.pop(cache_key, None)

    async def _generate_from_llm(
        self,
        payload: JobDescriptionStructuredRequest,
        company_name: str,
        industry: str,
    ) -> dict[str, Any]:
        """Call multi-provider LLM to generate structured JD."""
        skills_str = ", ".join(payload.skills) if payload.skills else "Not pre-specified (derive role-appropriate skills cleanly)"
        exp_str = self._format_experience_text(payload)
        provided_benefits = self._parse_company_benefits(payload.company_benefits)

        salary_section = ""
        if payload.salary_min or payload.salary_max:
            salary_section = f"\n- Salary Budget: {payload.currency or 'INR'} {payload.salary_min or 0} - {payload.salary_max or 0}"

        seniority_section = f"\n- Seniority Level: {payload.seniority_level}" if payload.seniority_level else ""
        category_section = f"\n- Job Category: {payload.category}" if payload.category else ""
        education_section = f"\n- Education Preference: {payload.education}" if payload.education else ""
        benefits_section = (
            f"\n- Provided Company Benefits: {', '.join(provided_benefits)}"
            if provided_benefits
            else "\n- Provided Company Benefits: NONE PROVIDED (do NOT invent benefits; return [] for benefits)"
        )
        additional_section = f"\n- Additional Context: {payload.additional_requirements}" if payload.additional_requirements else ""

        length_guide = {
            "short": "Concise (3-4 bullet points per section)",
            "standard": "Standard (5-6 bullet points per section)",
            "detailed": "Comprehensive and detailed (7-8 bullet points per section)",
        }.get(payload.length.lower(), "Standard (5-6 bullet points per section)")

        prompt = f"""Generate a structured, professional, role-accurate Job Description strictly based on these specifications:
- Job Title: {payload.job_title}{category_section}
- Department: {payload.department or 'General'}
- Employment Type: {payload.employment_type}
- Work Mode: {payload.work_mode or 'On-site'}
- Location: {payload.location}
- Required Skills: {skills_str}
- Experience Requirement: {exp_str}{seniority_section}{salary_section}{education_section}{benefits_section}{additional_section}
- Company Name: {company_name}
- Industry: {industry or 'General Enterprise'}
- Desired Tone: {payload.tone}
- Target Length: {length_guide}

Return ONLY a strict JSON object matching this EXACT structure:
{{
  "title": "{payload.job_title}",
  "summary": "2-3 clear sentences describing the purpose of the {payload.job_title} role at {company_name}.",
  "about_role": "Practical overview of day-to-day responsibilities, reporting collaboration, and impact.",
  "responsibilities": [
    "Role-specific action-oriented responsibility bullet points"
  ],
  "required_skills": {json.dumps(payload.skills)},
  "preferred_skills": [
    "2-4 complementary preferred skills relevant specifically to {payload.job_title}"
  ],
  "experience": {{
    "min_years": {payload.experience_min},
    "max_years": {json.dumps(payload.experience_max)},
    "text": "{exp_str}"
  }},
  "education": [
    "Relevant educational or practical qualification for {payload.job_title}"
  ],
  "qualifications": [
    "Core professional qualifications matching {exp_str} and the actual domain"
  ],
  "nice_to_have": [
    "Relevant bonus exposure without inventing unsupported certifications"
  ],
  "benefits": {json.dumps(provided_benefits)},
  "location": "{payload.location}",
  "work_mode": "{payload.work_mode or 'On-site'}",
  "employment_type": "{payload.employment_type}",
  "department": "{payload.department or 'General'}",
  "seniority_level": {json.dumps(payload.seniority_level or payload.experience_level)},
  "ats_keywords": [
    "Relevant search keywords for {payload.job_title}"
  ],
  "suggested_salary_range": {{
    "currency": "{payload.currency or 'INR'}",
    "min": {payload.salary_min if payload.salary_min is not None else 'null'},
    "max": {payload.salary_max if payload.salary_max is not None else 'null'}
  }},
  "hiring_process_steps": [
    "Application Review",
    "Role Screening",
    "Department Interview",
    "Offer"
  ]
}}"""

        raw_response = await asyncio.wait_for(
            self.llm.complete(
                prompt=prompt,
                system=_SYSTEM_PROMPT,
                json_mode=True,
                temperature=0.3,
                num_predict=2048,
            ),
            timeout=30.0,
        )

        parsed = ResponseParser.extract_json_object(raw_response)
        if not parsed or not isinstance(parsed, dict) or "title" not in parsed:
            raise ValueError(f"LLM returned invalid JSON structure: {raw_response[:200]}")

        # Post-process and guarantee strict fields
        return self._normalize_generated_dict(parsed, payload, company_name, exp_str, is_ai=True)

    def _normalize_generated_dict(
        self,
        data: dict[str, Any],
        payload: JobDescriptionStructuredRequest,
        company_name: str,
        exp_str: str,
        is_ai: bool = True,
    ) -> dict[str, Any]:
        """Sanitize and validate extracted dictionary to guarantee complete compliance with schema."""
        profile = self._infer_role_profile(payload.job_title, payload.department, payload.category)
        dept_label = payload.department.strip() if payload.department else profile["dept_default"]

        title = str(data.get("title") or payload.job_title).strip()
        summary = str(data.get("summary") or "").strip()
        if not summary:
            summary = (
                f"{company_name} is looking for a {title} ({payload.employment_type}, {payload.work_mode or 'On-site'}) "
                f"to join our {dept_label} team in {payload.location}."
            )

        about_role = str(data.get("about_role") or "").strip()
        if not about_role:
            about_role = (
                f"In this role as {title}, you will handle key day-to-day responsibilities within {dept_label} "
                f"and collaborate closely with internal stakeholders to deliver consistent results."
            )

        raw_resp = data.get("responsibilities") or data.get("key_responsibilities") or []
        if isinstance(raw_resp, str):
            raw_resp = [r.strip("- ") for r in raw_resp.split("\n") if r.strip()]
        responsibilities = [str(r).strip() for r in raw_resp if str(r).strip()]
        if not responsibilities:
            responsibilities = list(profile["responsibilities"])

        ai_req = self.normalize_skill_list(data.get("required_skills") or [])
        merged_req = list(payload.skills)
        for s in ai_req:
            if s and s.lower() not in [x.lower() for x in merged_req]:
                merged_req.append(s)
        if not merged_req:
            merged_req = list(profile["skills"])

        raw_pref = data.get("preferred_skills") or data.get("preferred_qualifications") or []
        if isinstance(raw_pref, str):
            raw_pref = [p.strip("- ") for p in raw_pref.split("\n") if p.strip()]
        pref_norm = self.normalize_skill_list(raw_pref)
        preferred_skills = [p for p in pref_norm if p.lower() not in [r.lower() for r in merged_req]]
        if not preferred_skills:
            preferred_skills = [p for p in profile["preferred"] if p.lower() not in [r.lower() for r in merged_req]]

        exp_dict = {
            "min_years": float(payload.experience_min),
            "max_years": float(payload.experience_max) if payload.experience_max is not None else None,
            "text": exp_str,
        }

        education = data.get("education") or []
        if isinstance(education, str):
            education = [education]
        if not education:
            education = list(profile["education"])

        qualifications = data.get("qualifications") or data.get("requirements") or []
        if isinstance(qualifications, str):
            qualifications = [q.strip("- ") for q in qualifications.split("\n") if q.strip()]
        if not qualifications:
            qualifications = [
                f"Experience Requirement: {exp_str}",
                *education,
                f"Practical familiarity with {', '.join(merged_req[:3])}",
            ]

        nice_to_have = data.get("nice_to_have") or preferred_skills[:3]
        if isinstance(nice_to_have, str):
            nice_to_have = [nice_to_have]

        # STRICT ANTI-HALLUCINATION GUARD: only return benefits explicitly provided by company/HR
        provided_benefits = self._parse_company_benefits(payload.company_benefits)
        benefits = provided_benefits

        ats_keywords = data.get("ats_keywords") or []
        if not ats_keywords:
            ats_keywords = list(dict.fromkeys(merged_req + [title, dept_label]))

        suggested_salary = None
        if payload.salary_min is not None or payload.salary_max is not None:
            suggested_salary = {
                "currency": payload.currency or "INR",
                "min": payload.salary_min,
                "max": payload.salary_max,
            }

        steps = data.get("hiring_process_steps") or [
            "Application Review",
            "Role Screening",
            "Department Interview",
            "Offer",
        ]

        formatted_jd = self._build_formatted_jd_markdown(
            title=title,
            summary=summary,
            about_role=about_role,
            responsibilities=responsibilities,
            qualifications=qualifications,
            required_skills=merged_req,
            preferred_skills=preferred_skills,
            exp_text=exp_str,
            employment_type=payload.employment_type,
            work_mode=payload.work_mode or "On-site",
            location=payload.location,
            benefits=benefits,
        )

        metadata = {
            "ai_generated": is_ai,
            "fallback_generated": not is_ai,
            "ai_model": getattr(self.llm, "default_model", "unified-llm-router"),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "tone": payload.tone,
            "length": payload.length,
        }

        return {
            "title": title,
            "summary": summary,
            "about_role": about_role,
            "responsibilities": responsibilities,
            "required_skills": merged_req,
            "preferred_skills": preferred_skills,
            "experience": exp_dict,
            "education": education,
            "qualifications": qualifications,
            "nice_to_have": nice_to_have,
            "benefits": benefits,
            "formatted_jd": formatted_jd,
            "location": payload.location,
            "work_mode": payload.work_mode or "On-site",
            "employment_type": payload.employment_type,
            "department": dept_label,
            "seniority_level": payload.seniority_level or payload.experience_level,
            "ats_keywords": ats_keywords,
            "suggested_salary_range": suggested_salary,
            "hiring_process_steps": steps,
            "metadata": metadata,
        }

    def _build_structured_fallback(
        self,
        payload: JobDescriptionStructuredRequest,
        company_name: str,
        industry: str,
    ) -> dict[str, Any]:
        """Deterministic domain-aware fallback generator adhering strictly to HR inputs across all roles."""
        title = payload.job_title.strip()
        profile = self._infer_role_profile(title, payload.department, payload.category)
        dept = (payload.department or "").strip() or payload.category or profile["dept_default"]
        loc = (payload.location or "").strip() or (payload.work_mode or "On-site")
        skills = self.normalize_skill_list(payload.skills) or list(profile["skills"])
        preferred_skills = [p for p in profile["preferred"] if p.lower() not in [s.lower() for s in skills]]
        emp_type = payload.employment_type or "Full-time"
        work_mode = payload.work_mode or "On-site"
        exp_str = self._format_experience_text(payload)

        summary = (
            f"{company_name} is seeking a dedicated {title} ({emp_type}, {work_mode}) "
            f"for our {dept} team based in {loc}."
        )
        about_role = (
            f"As a {title}, you will play an important role in supporting {dept} operations at {company_name}, "
            f"applying practical expertise in {', '.join(skills[:3])} and collaborating with internal teams."
        )

        responsibilities = list(profile["responsibilities"])
        education = list(profile["education"])
        qualifications = [
            f"Experience: {exp_str} in a {title} or comparable role",
            *education,
            f"Practical proficiency with: {', '.join(skills)}",
        ]
        benefits = self._parse_company_benefits(payload.company_benefits)

        salary_range = None
        if payload.salary_min is not None or payload.salary_max is not None:
            salary_range = {
                "currency": payload.currency or "INR",
                "min": payload.salary_min,
                "max": payload.salary_max,
            }

        return self._normalize_generated_dict(
            data={
                "title": title,
                "summary": summary,
                "about_role": about_role,
                "responsibilities": responsibilities,
                "required_skills": skills,
                "preferred_skills": preferred_skills,
                "education": education,
                "qualifications": qualifications,
                "nice_to_have": preferred_skills[:3],
                "benefits": benefits,
                "suggested_salary_range": salary_range,
            },
            payload=payload,
            company_name=company_name,
            exp_str=exp_str,
            is_ai=False,
        )

    async def modify_job_description(
        self,
        current_jd: dict[str, Any] | str,
        action: str,
        custom_instruction: Optional[str] = None,
    ) -> dict[str, Any] | str:
        """Modify or rewrite job description based on recruiter refinement action."""
        action_clean = action.lower().strip()
        is_dict = isinstance(current_jd, dict)

        action_prompt_map = {
            "improve": "Polish the flow, clarity, and engagement of the job description while preserving all technical details.",
            "expand": "Add more depth and comprehensive details to responsibilities and impact while preserving key requirements.",
            "shorten": "Make the job description more concise and punchy, removing fluff while preserving essential details.",
            "professional": "Adopt an authoritative, formal, and corporate tone suitable for enterprise recruitment.",
            "startup": "Adopt an energetic, mission-driven, and innovative startup tone.",
            "technical": "Emphasize technical rigor, system architecture, engineering metrics, and concrete technical competencies.",
        }
        action_instruction = action_prompt_map.get(action_clean)
        if action_clean == "custom" and custom_instruction:
            action_instruction = f"Apply this specific recruiter instruction: {custom_instruction}"
        elif not action_instruction:
            action_instruction = "Refine and improve the job description."

        if is_dict:
            prompt = f"""You are an expert HR copywriter. Modify the following structured Job Description JSON according to this instruction:
{action_instruction}

Current JD:
{json.dumps(current_jd, indent=2)}

Keep the exact same JSON keys and structure. Return ONLY valid JSON."""
            try:
                raw_resp = await asyncio.wait_for(
                    self.llm.complete(
                        prompt=prompt,
                        system=_SYSTEM_PROMPT,
                        json_mode=True,
                        temperature=0.3,
                        num_predict=2048,
                    ),
                    timeout=30.0,
                )
                parsed = ResponseParser.extract_json_object(raw_resp)
                if parsed and isinstance(parsed, dict) and "title" in parsed:
                    if "metadata" in parsed:
                        parsed["metadata"]["modified_action"] = action_clean
                    return parsed
            except Exception as e:
                logger.warning("modify_job_description structured failed: %s", e)
            return current_jd

        # Text modification
        prompt = f"""You are an expert HR copywriter. Modify this job description text according to this instruction:
{action_instruction}

Job Description:
{current_jd}

Return ONLY the updated job description text (no conversational preamble)."""
        try:
            raw_resp = await asyncio.wait_for(
                self.llm.complete(
                    prompt=prompt,
                    system="You are a professional HR writing assistant. Return only updated job description text.",
                    temperature=0.3,
                    num_predict=2048,
                ),
                timeout=30.0,
            )
            if raw_resp and len(raw_resp.strip()) > 30:
                return raw_resp.strip()
        except Exception as e:
            logger.warning("modify_job_description text failed: %s", e)

        return current_jd


# Singleton accessor
def get_jd_generator_service() -> JDGeneratorService:
    return JDGeneratorService.get_instance()

