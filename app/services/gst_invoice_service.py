"""Indian GST calculation, Tax Invoice, Credit Note, and ReportLab PDF generation service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
import re
from typing import Any, Dict, List, Optional
import uuid

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.billing import (
    BillingCreditNote,
    BillingCustomer,
    BillingInvoice,
    BillingInvoiceItem,
    BillingPayment,
    BillingPlatformPolicy,
    BillingRefund,
    BillingSubscription,
)
from app.models.company import Company

_GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_INDIAN_COUNTRY_ALIASES = frozenset({"IN", "IND", "INDIA", "INDI", "BHARAT"})

INDIAN_STATE_CODES: Dict[str, str] = {
    "01": "Jammu and Kashmir",
    "02": "Himachal Pradesh",
    "03": "Punjab",
    "04": "Chandigarh",
    "05": "Uttarakhand",
    "06": "Haryana",
    "07": "Delhi",
    "08": "Rajasthan",
    "09": "Uttar Pradesh",
    "10": "Bihar",
    "11": "Sikkim",
    "12": "Arunachal Pradesh",
    "13": "Nagaland",
    "14": "Manipur",
    "15": "Mizoram",
    "16": "Tripura",
    "17": "Meghalaya",
    "18": "Assam",
    "19": "West Bengal",
    "20": "Jharkhand",
    "21": "Odisha",
    "22": "Chhattisgarh",
    "23": "Madhya Pradesh",
    "24": "Gujarat",
    "26": "Dadra and Nagar Haveli and Daman and Diu",
    "27": "Maharashtra",
    "29": "Karnataka",
    "30": "Goa",
    "31": "Lakshadweep",
    "32": "Kerala",
    "33": "Tamil Nadu",
    "34": "Puducherry",
    "35": "Andaman and Nicobar Islands",
    "36": "Telangana",
    "37": "Andhra Pradesh",
    "38": "Ladakh",
}


def normalize_gstin(gstin: Optional[str]) -> Optional[str]:
    if not gstin:
        return None
    clean = gstin.strip().upper()
    if not clean:
        return None
    if not _GSTIN_RE.fullmatch(clean):
        raise ValueError("GSTIN must be a valid 15-character Indian GST identification number.")
    return clean


_INDIAN_STATE_NAME_TO_CODE: Dict[str, str] = {
    **{v.upper(): k for k, v in INDIAN_STATE_CODES.items()},
    "NEW DELHI": "07",
    "ORISSA": "21",
    "PONDICHERRY": "34",
    "ANDAMAN & NICOBAR": "35",
    "ANDAMAN AND NICOBAR": "35",
    "DADRA & NAGAR HAVELI": "26",
    "DADRA AND NAGAR HAVELI": "26",
    "DAMAN & DIU": "26",
    "JAMMU & KASHMIR": "01",
    "NCT OF DELHI": "07",
}


def normalize_country_code(raw: Optional[str]) -> str:
    """Normalize country values ('India', 'IND', 'INDI', etc.) to ISO alpha-2 ('IN' for India)."""
    clean = re.sub(r"[^A-Za-z]", "", (raw or "")).upper()
    if not clean or clean in _INDIAN_COUNTRY_ALIASES:
        return "IN"
    return clean[:4]


def derive_state_code(state_code: Optional[str], gstin: Optional[str]) -> Optional[str]:
    if gstin and len(gstin) >= 2 and gstin[:2].isdigit():
        return gstin[:2]
    if state_code:
        raw = state_code.strip()
        clean = raw.zfill(2)
        if clean in INDIAN_STATE_CODES:
            return clean
        by_name = _INDIAN_STATE_NAME_TO_CODE.get(raw.upper())
        if by_name:
            return by_name
    return None


@dataclass(frozen=True)
class GSTBreakdown:
    taxable_paise: int
    tax_rate_percent: Decimal
    cgst_rate_percent: Decimal
    sgst_rate_percent: Decimal
    igst_rate_percent: Decimal
    cgst_paise: int
    sgst_paise: int
    igst_paise: int
    tax_paise: int
    total_paise: int
    tax_treatment: str
    supplier_state_code: Optional[str]
    place_of_supply_state_code: Optional[str]


def _round_paise(val: Decimal) -> int:
    return int(val.to_integral_value(rounding=ROUND_HALF_UP))


def calculate_gst_breakdown(
    *,
    taxable_paise: int,
    tax_rate_percent: Decimal,
    supplier_state_code: Optional[str],
    customer_state_code: Optional[str],
    place_of_supply_state_code: Optional[str] = None,
    customer_country: str = "IN",
    tax_exempt: bool = False,
    gst_enabled: bool = True,
) -> GSTBreakdown:
    """Compute exact Indian GST (CGST+SGST vs IGST vs exempt/zero-rated) using Decimal math."""
    country = normalize_country_code(customer_country)
    sup_code = derive_state_code(supplier_state_code, None)
    pos_code = derive_state_code(place_of_supply_state_code or customer_state_code, None)

    if not gst_enabled or tax_exempt or tax_rate_percent <= Decimal("0.00"):
        return GSTBreakdown(
            taxable_paise=taxable_paise,
            tax_rate_percent=Decimal("0.00"),
            cgst_rate_percent=Decimal("0.00"),
            sgst_rate_percent=Decimal("0.00"),
            igst_rate_percent=Decimal("0.00"),
            cgst_paise=0,
            sgst_paise=0,
            igst_paise=0,
            tax_paise=0,
            total_paise=taxable_paise,
            tax_treatment="exempt",
            supplier_state_code=sup_code,
            place_of_supply_state_code=pos_code,
        )

    if country != "IN":
        return GSTBreakdown(
            taxable_paise=taxable_paise,
            tax_rate_percent=Decimal("0.00"),
            cgst_rate_percent=Decimal("0.00"),
            sgst_rate_percent=Decimal("0.00"),
            igst_rate_percent=Decimal("0.00"),
            cgst_paise=0,
            sgst_paise=0,
            igst_paise=0,
            tax_paise=0,
            total_paise=taxable_paise,
            tax_treatment="export_zero_rated",
            supplier_state_code=sup_code,
            place_of_supply_state_code=pos_code,
        )

    rate = Decimal(str(tax_rate_percent))
    taxable_dec = Decimal(taxable_paise)
    if sup_code and pos_code and sup_code == pos_code:
        half_rate = (rate / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        cgst = _round_paise(taxable_dec * half_rate / Decimal("100"))
        sgst = _round_paise(taxable_dec * half_rate / Decimal("100"))
        tax_total = cgst + sgst
        return GSTBreakdown(
            taxable_paise=taxable_paise,
            tax_rate_percent=rate,
            cgst_rate_percent=half_rate,
            sgst_rate_percent=half_rate,
            igst_rate_percent=Decimal("0.00"),
            cgst_paise=cgst,
            sgst_paise=sgst,
            igst_paise=0,
            tax_paise=tax_total,
            total_paise=taxable_paise + tax_total,
            tax_treatment="intra_state_cgst_sgst",
            supplier_state_code=sup_code,
            place_of_supply_state_code=pos_code,
        )

    igst = _round_paise(taxable_dec * rate / Decimal("100"))
    return GSTBreakdown(
        taxable_paise=taxable_paise,
        tax_rate_percent=rate,
        cgst_rate_percent=Decimal("0.00"),
        sgst_rate_percent=Decimal("0.00"),
        igst_rate_percent=rate,
        cgst_paise=0,
        sgst_paise=0,
        igst_paise=igst,
        tax_paise=igst,
        total_paise=taxable_paise + igst,
        tax_treatment="inter_state_igst",
        supplier_state_code=sup_code,
        place_of_supply_state_code=pos_code,
    )


def format_inr(paise: int) -> str:
    rupees = (Decimal(paise) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"INR {rupees:,.2f}"


async def get_supplier_snapshot(session: AsyncSession) -> Dict[str, Any]:
    policy = (
        await session.execute(select(BillingPlatformPolicy).where(BillingPlatformPolicy.policy_key == "default"))
    ).scalar_one_or_none()
    legal_name = (policy.supplier_legal_name if policy and policy.supplier_legal_name else settings.BILLING_SUPPLIER_LEGAL_NAME)
    gstin = (policy.supplier_gstin if policy and policy.supplier_gstin else settings.BILLING_SUPPLIER_GSTIN) or None
    state_code = (policy.supplier_state_code if policy and policy.supplier_state_code else settings.BILLING_SUPPLIER_STATE_CODE) or None
    state_name = (
        policy.supplier_state_name
        if policy and policy.supplier_state_name
        else INDIAN_STATE_CODES.get(state_code or "", settings.BILLING_SUPPLIER_STATE_NAME)
    )
    address = (policy.supplier_address if policy and policy.supplier_address else settings.BILLING_SUPPLIER_ADDRESS)
    email = (policy.supplier_email if policy and policy.supplier_email else settings.BILLING_SUPPLIER_EMAIL)
    sac_code = (policy.default_sac_code if policy and policy.default_sac_code else settings.BILLING_SAC_CODE)
    terms = (
        policy.invoice_terms
        if policy and policy.invoice_terms
        else "Subject to EquinoxSphere Terms of Service. Statutory GST treatment is subject to independent CA verification."
    )
    return {
        "legal_name": legal_name,
        "gstin": gstin,
        "state_code": state_code,
        "state_name": state_name,
        "address": address,
        "email": email,
        "sac_code": sac_code,
        "gst_enabled": bool(policy.gst_enabled) if policy else True,
        "terms": terms,
    }


async def _next_document_number(
    session: AsyncSession,
    *,
    prefix: str,
    model_cls: type,
    column_attr: Any,
) -> str:
    now = datetime.now(timezone.utc)
    month_prefix = f"{prefix.rstrip('/')}/{now.strftime('%Y%m')}-"
    from sqlalchemy import Integer
    # Seller document numbers are global, even when a tenant-scoped session issues the invoice.
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(month_prefix))))
    # Core connection avoids tenant ORM criteria on a strictly scalar global counter.
    connection = await session.connection()
    column = model_cls.__table__.c[column_attr.key]
    seq = await connection.scalar(select(func.max(func.cast(
        func.substring(column, "-([0-9]+)$"), Integer
    ))).where(func.left(column, len(month_prefix)) == month_prefix))
    candidate = f"{month_prefix}{int(seq or 0) + 1:05d}"
    return candidate


async def ensure_invoice_for_payment(
    session: AsyncSession,
    *,
    payment: BillingPayment,
    company: Company,
    subscription: Optional[BillingSubscription] = None,
    pricing_snapshot: Optional[Dict[str, Any]] = None,
    tax_snapshot: Optional[Dict[str, Any]] = None,
    customer: Optional[BillingCustomer] = None,
    period_start: Optional[datetime] = None,
    period_end: Optional[datetime] = None,
    razorpay_invoice_id: Optional[str] = None,
) -> BillingInvoice:
    """Create at most ONE authoritative tax invoice per captured BillingPayment."""
    existing = (
        await session.execute(
            select(BillingInvoice)
            .where(BillingInvoice.payment_id == payment.id)
            .execution_options(bypass_tenant=True)
        )
    ).scalar_one_or_none()
    if existing is not None:
        if razorpay_invoice_id and not existing.razorpay_invoice_id:
            existing.razorpay_invoice_id = razorpay_invoice_id
        return existing

    if razorpay_invoice_id:
        by_rzp = (
            await session.execute(
                select(BillingInvoice)
                .where(BillingInvoice.razorpay_invoice_id == razorpay_invoice_id)
                .execution_options(bypass_tenant=True)
            )
        ).scalar_one_or_none()
        if by_rzp is not None:
            return by_rzp

    supplier = await get_supplier_snapshot(session)
    if customer is None:
        customer = (
            await session.execute(
                select(BillingCustomer)
                .where(
                    BillingCustomer.company_id == company.id,
                    BillingCustomer.gateway_mode == payment.gateway_mode,
                )
                .execution_options(bypass_tenant=True)
            )
        ).scalar_one_or_none()

    snap = pricing_snapshot or {}
    t_snap = tax_snapshot or {}
    base_paise = int(snap.get("base_amount_paise") or payment.amount_paise)
    discount_paise = int(snap.get("discount_amount_paise") or 0)
    taxable_paise = int(snap.get("taxable_amount_paise") or max(0, base_paise - discount_paise))
    cgst_paise = int(t_snap.get("cgst_paise") or 0)
    sgst_paise = int(t_snap.get("sgst_paise") or 0)
    igst_paise = int(t_snap.get("igst_paise") or 0)
    tax_paise = int(t_snap.get("tax_paise") or (cgst_paise + sgst_paise + igst_paise))
    total_paise = int(payment.amount_paise)

    if tax_paise == 0 and taxable_paise == total_paise and int(snap.get("tax_amount_paise") or 0) > 0:
        tax_paise = int(snap["tax_amount_paise"])
        igst_paise = tax_paise
        taxable_paise = max(0, total_paise - tax_paise)

    if taxable_paise + tax_paise != total_paise or base_paise - discount_paise != taxable_paise:
        raise ValueError("Invoice and captured amount do not reconcile")
    customer_snap = {
        "legal_name": customer.legal_name if customer else company.name,
        "billing_email": customer.billing_email if customer else None,
        "billing_phone": customer.billing_phone if customer else None,
        "address": ", ".join(
            part
            for part in (
                customer.address_line1 if customer else None,
                customer.address_line2 if customer else None,
                customer.city if customer else None,
                customer.state if customer else None,
                customer.postal_code if customer else None,
                customer.country if customer else "IN",
            )
            if part
        ),
        "state_code": customer.state_code if customer else None,
        "place_of_supply_state_code": (
            t_snap.get("place_of_supply_state_code")
            or (customer.place_of_supply_state_code if customer else None)
            or (customer.state_code if customer else None)
        ),
        "gstin": customer.gstin if customer else None,
        "country": customer.country if customer else "IN",
    }

    now = datetime.now(timezone.utc)
    invoice_number = await _next_document_number(
        session,
        prefix=settings.BILLING_INVOICE_PREFIX,
        model_cls=BillingInvoice,
        column_attr=BillingInvoice.invoice_number,
    )
    sac_code = supplier["sac_code"]
    tax_treatment = t_snap.get("tax_treatment") or (
        "intra_state_cgst_sgst" if (cgst_paise > 0 or sgst_paise > 0) else ("inter_state_igst" if igst_paise > 0 else "exempt")
    )

    invoice = BillingInvoice(
        company_id=company.id,
        subscription_id=subscription.id if subscription else payment.subscription_id,
        order_id=payment.order_id,
        payment_id=payment.id,
        gateway_mode=payment.gateway_mode,
        invoice_number=invoice_number,
        razorpay_invoice_id=razorpay_invoice_id,
        document_source="razorpay_invoice_synced" if razorpay_invoice_id else "ofc360_tax_invoice",
        status="paid",
        currency=payment.currency,
        subtotal_paise=base_paise,
        discount_paise=discount_paise,
        taxable_paise=taxable_paise,
        cgst_paise=cgst_paise,
        sgst_paise=sgst_paise,
        igst_paise=igst_paise,
        tax_paise=tax_paise,
        total_paise=total_paise,
        amount_paid_paise=total_paise,
        sac_code=sac_code,
        tax_treatment=tax_treatment,
        supplier_snapshot_json=supplier,
        customer_snapshot_json=customer_snap,
        period_start=period_start or now,
        period_end=period_end,
        issued_at=now,
        due_at=now,
        paid_at=payment.captured_at or now,
        notes=supplier["terms"],
    )
    session.add(invoice)
    await session.flush()

    plan_name = snap.get("plan_name") or (subscription.plan.name if subscription and subscription.plan else "OFC360 Subscription")
    billing_cycle = snap.get("billing_cycle") or (subscription.billing_cycle if subscription else "monthly")
    employee_count = int(snap.get("employee_count") or (subscription.seat_limit if subscription else 50))
    line_item = BillingInvoiceItem(
        invoice_id=invoice.id,
        company_id=company.id,
        description=f"{plan_name} ({billing_cycle}, {employee_count} employees)",
        sac_code=sac_code,
        quantity=1,
        unit_amount_paise=base_paise,
        discount_paise=discount_paise,
        taxable_paise=taxable_paise,
        cgst_rate_percent=Decimal(str(t_snap.get("cgst_rate_percent") or 0)),
        sgst_rate_percent=Decimal(str(t_snap.get("sgst_rate_percent") or 0)),
        igst_rate_percent=Decimal(str(t_snap.get("igst_rate_percent") or 0)),
        tax_paise=tax_paise,
        total_paise=total_paise,
        sort_order=1,
    )
    session.add(line_item)
    await session.flush()
    return invoice


async def create_credit_note_for_refund(
    session: AsyncSession,
    *,
    refund: BillingRefund,
    invoice: Optional[BillingInvoice],
) -> Optional[BillingCreditNote]:
    """Issue a proportional GST credit note for a processed refund."""
    if invoice is None:
        return None
    existing = (
        await session.execute(
            select(BillingCreditNote).where(BillingCreditNote.refund_id == refund.id).execution_options(bypass_tenant=True)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    total_inv = max(1, int(invoice.total_paise))
    ratio = Decimal(refund.amount_paise) / Decimal(total_inv)
    cgst = _round_paise(Decimal(invoice.cgst_paise) * ratio)
    sgst = _round_paise(Decimal(invoice.sgst_paise) * ratio)
    igst = _round_paise(Decimal(invoice.igst_paise) * ratio)
    tax = cgst + sgst + igst
    taxable = max(0, int(refund.amount_paise) - tax)

    cn_number = await _next_document_number(
        session,
        prefix=settings.BILLING_CREDIT_NOTE_PREFIX,
        model_cls=BillingCreditNote,
        column_attr=BillingCreditNote.credit_note_number,
    )
    cn = BillingCreditNote(
        company_id=refund.company_id,
        invoice_id=invoice.id,
        refund_id=refund.id,
        credit_note_number=cn_number,
        currency=refund.currency,
        taxable_paise=taxable,
        cgst_paise=cgst,
        sgst_paise=sgst,
        igst_paise=igst,
        tax_paise=tax,
        total_paise=refund.amount_paise,
        reason=refund.reason,
        status="issued",
        issued_at=datetime.now(timezone.utc),
    )
    session.add(cn)
    await session.flush()
    return cn


def generate_invoice_pdf_bytes(
    invoice: BillingInvoice,
    items: List[BillingInvoiceItem],
    *,
    payment: Optional[BillingPayment] = None,
) -> bytes:
    """Render an Indian GST-compliant Tax Invoice PDF using ReportLab."""
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=16 * mm,
        leftMargin=16 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
    )
    styles = getSampleStyleSheet()
    story: List[Any] = []

    supplier = invoice.supplier_snapshot_json or {}
    customer = invoice.customer_snapshot_json or {}

    story.append(Paragraph("<b>TAX INVOICE</b>", styles["Title"]))
    story.append(Paragraph(f"Invoice Number: <b>{invoice.invoice_number}</b>", styles["Normal"]))
    issued_str = invoice.issued_at.strftime("%Y-%m-%d %H:%M UTC") if invoice.issued_at else "-"
    paid_str = invoice.paid_at.strftime("%Y-%m-%d %H:%M UTC") if invoice.paid_at else "-"
    period_str = (
        f"{invoice.period_start.strftime('%Y-%m-%d')} to {invoice.period_end.strftime('%Y-%m-%d')}"
        if invoice.period_start and invoice.period_end
        else "-"
    )
    story.append(Paragraph(f"Issue Date: {issued_str} | Billing Period: {period_str}", styles["Normal"]))
    story.append(
        Paragraph(
            f"Status: <b>{invoice.status.upper()}</b> | Paid At: {paid_str} | SAC: {invoice.sac_code}",
            styles["Normal"],
        )
    )
    if payment and payment.razorpay_payment_id:
        story.append(Paragraph(f"Payment Reference: {payment.razorpay_payment_id} (Order: {payment.razorpay_order_id or '-'})", styles["Normal"]))
    story.append(Spacer(1, 8))

    parties_data = [
        ["Supplier Details", "Customer / Bill To"],
        [
            "\n".join(
                [
                    str(supplier.get("legal_name") or "EquinoxSphere Technologies Pvt. Ltd."),
                    f"GSTIN: {supplier.get('gstin') or 'Unregistered / Configurable'}",
                    f"State Code: {supplier.get('state_code') or '-'} ({supplier.get('state_name') or '-'})",
                    str(supplier.get("address") or ""),
                    str(supplier.get("email") or ""),
                ]
            ),
            "\n".join(
                [
                    str(customer.get("legal_name") or "-"),
                    f"GSTIN: {customer.get('gstin') or 'Not Provided'}",
                    f"Place of Supply State Code: {customer.get('place_of_supply_state_code') or '-'}",
                    str(customer.get("address") or "-"),
                    str(customer.get("billing_email") or ""),
                ]
            ),
        ],
    ]
    parties_tbl = Table(parties_data, colWidths=[88 * mm, 88 * mm])
    parties_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("PADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(parties_tbl)
    story.append(Spacer(1, 10))

    line_rows = [["Description", "SAC", "Qty", "Base", "Discount", "Taxable", "Tax", "Total"]]
    for item in items:
        line_rows.append(
            [
                item.description[:60],
                item.sac_code,
                str(item.quantity),
                format_inr(item.unit_amount_paise),
                format_inr(item.discount_paise),
                format_inr(item.taxable_paise),
                format_inr(item.tax_paise),
                format_inr(item.total_paise),
            ]
        )
    if len(line_rows) == 1:
        line_rows.append(
            [
                "OFC360 SaaS Subscription",
                invoice.sac_code,
                "1",
                format_inr(invoice.subtotal_paise),
                format_inr(invoice.discount_paise),
                format_inr(invoice.taxable_paise),
                format_inr(invoice.tax_paise),
                format_inr(invoice.total_paise),
            ]
        )
    items_tbl = Table(line_rows, colWidths=[46 * mm, 16 * mm, 10 * mm, 21 * mm, 20 * mm, 21 * mm, 20 * mm, 22 * mm])
    items_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e293b")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
                ("PADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(items_tbl)
    story.append(Spacer(1, 10))

    summary_rows = [
        ["Taxable Amount", format_inr(invoice.taxable_paise)],
        ["CGST", format_inr(invoice.cgst_paise)],
        ["SGST", format_inr(invoice.sgst_paise)],
        ["IGST", format_inr(invoice.igst_paise)],
        ["Total Invoice Amount", format_inr(invoice.total_paise)],
        ["Amount Paid", format_inr(invoice.amount_paid_paise)],
    ]
    sum_tbl = Table(summary_rows, colWidths=[126 * mm, 50 * mm])
    sum_tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("FONTNAME", (0, 4), (-1, 5), "Helvetica-Bold"),
                ("BACKGROUND", (0, 4), (-1, 4), colors.HexColor("#f1f5f9")),
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("PADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(sum_tbl)
    story.append(Spacer(1, 12))
    from xml.sax.saxutils import escape
    terms = escape(invoice.notes or supplier.get("terms") or "")
    story.append(Paragraph(f"<b>Terms</b> {terms}", styles["Normal"]))
    doc.build(story)
    return buffer.getvalue()
