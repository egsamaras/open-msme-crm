"""Graph 4: credit appraisal memo (CAM) drafting (SPEC 4.2).

    gather_deal_and_exposure -> calculate_ratios (deterministic, incl. pro-forma DSCR,
      security coverage and LTV)
      -> fetch_benchmarks (static table) -> draft_cam_sections (LLM, cited)
      -> propose_cam_submission -> await_cam_submission -> apply_cam_submission

Approval is four-eyes: a credit officer who didn't start the run reviews (and may edit) the memo.
Applying moves the deal to APPROVAL, records the memo on the deal and assigns that officer.
The LLM writes prose around numbers computed here; the risk grade is a transparent scorecard.
"""

import uuid
from decimal import Decimal
from typing import Any, TypedDict

from langgraph.graph import START, StateGraph
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.agents import minimise, prompts
from app.agents.cards import AgentCard
from app.agents.context import LLMCall, current
from app.agents.hitl import Proposal, add_approval_step
from app.agents.llm import mock_handler
from app.agents.runtime import register_graph
from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.models import (
    BeneficialOwner,
    Collateral,
    Company,
    Deal,
    Document,
    EarlyWarningSignal,
    Facility,
    FinancialSnapshot,
)
from app.models.base import utcnow
from app.models.enums import (
    PRODUCT_LABEL,
    ActionType,
    CollateralStatus,
    CollateralType,
    EwsStatus,
    PeriodType,
    Product,
    Role,
)
from app.services import benchmarks
from app.services import collateral as security
from app.services import financial_math as fm
from app.services.pipeline import build_checklist
from app.services.wording import count

AGENT = "cam_draft"
TASK = f"{AGENT}.sections"

# Pricing and tenor assumptions for the pro-forma. Illustrative; a bank would use its own grid.
# None = revolving, serviced interest-only. Non-funded lines add no debt service.
TERMS: dict[Product, tuple[Decimal, int | None]] = {
    Product.TERM_LOAN: (Decimal("7.50"), 60),
    Product.IJARA: (Decimal("7.25"), 60),
    Product.WORKING_CAPITAL: (Decimal("8.00"), None),
    Product.MURABAHA: (Decimal("7.75"), None),
    Product.TRADE_FINANCE_LC: (Decimal("6.50"), None),
    Product.POS_MERCHANT: (Decimal("8.00"), None),
}
NON_FUNDED = frozenset({Product.LETTER_OF_GUARANTEE, Product.FX_LINE, Product.CASH_MANAGEMENT})

SECTIONS = [
    ("executive_summary", "Executive summary"),
    ("business_overview", "Business overview"),
    ("financial_analysis", "Financial analysis"),
    ("facility_structure", "Proposed facility structure"),
    ("risks_and_mitigants", "Risks and mitigants"),
    ("recommendation", "Preliminary risk grade and recommendation"),
]


class State(TypedDict, total=False):
    deal_id: str
    facts: dict[str, Any]
    ratios: dict[str, Any]
    benchmark: dict[str, Any]
    result: dict[str, Any]
    approvals: dict[str, dict[str, Any]]


class CamDraft(BaseModel):
    executive_summary: str = Field(min_length=40, max_length=3000)
    business_overview: str = Field(min_length=40, max_length=3000)
    financial_analysis: str = Field(min_length=40, max_length=4000)
    facility_structure: str = Field(min_length=40, max_length=3000)
    risks_and_mitigants: str = Field(min_length=40, max_length=4000)
    recommendation: str = Field(min_length=40, max_length=3000)
    source_record_ids: list[uuid.UUID]


def _s(v: Decimal | None) -> str | None:
    return None if v is None else str(v)


async def gather_deal_and_exposure(state: State) -> State:
    ctx = current()
    deal_id = uuid.UUID(state["deal_id"])
    today = utcnow().date()
    async with get_sessionmaker()() as session:
        deal = await session.get(Deal, deal_id)
        if deal is None:
            raise LookupError("No such deal")
        company = await session.get(Company, deal.company_id)
        assert company is not None
        facilities = list(
            await session.scalars(select(Facility).where(Facility.company_id == company.id))
        )
        snaps = list(
            await session.scalars(
                select(FinancialSnapshot)
                .where(
                    FinancialSnapshot.company_id == company.id,
                    FinancialSnapshot.period_type == PeriodType.MONTHLY,
                )
                .order_by(FinancialSnapshot.period_end.desc())
                .limit(3)
            )
        )[::-1]
        signals = list(
            await session.scalars(
                select(EarlyWarningSignal).where(
                    EarlyWarningSignal.company_id == company.id,
                    EarlyWarningSignal.status != EwsStatus.RESOLVED,
                )
            )
        )
        documents = list(
            await session.scalars(select(Document).where(Document.company_id == company.id))
        )
        owners = list(
            await session.scalars(
                select(BeneficialOwner).where(BeneficialOwner.company_id == company.id)
            )
        )
        collaterals = list(
            await session.scalars(
                select(Collateral)
                .where(
                    Collateral.company_id == company.id,
                    Collateral.status == CollateralStatus.ACTIVE,
                )
                .order_by(Collateral.created_at, Collateral.id)
            )
        )
    settings = get_settings()
    threshold = settings.ubo_threshold_pct
    facts = {
        "deal": {
            "id": str(deal.id),
            "title": deal.title,
            "product": deal.product.value,
            "requested_amount": str(deal.requested_amount),
            "stage": deal.stage.value,
            # A renewal deal replaces this facility rather than adding one (`compute_ratios`).
            "renews_facility_id": _s_id(deal.renews_facility_id),
        },
        "company": {
            "id": str(company.id),
            "name": company.trading_name or company.legal_name,
            "legal_name": company.legal_name,
            "country": company.country,
            "industry": company.industry,
            "tier": company.tier.value,
            "annual_turnover": str(company.annual_turnover),
            "currency": company.currency,
            "risk_rating": company.risk_rating,
            "kyb_status": company.kyb_status.value,
            "watch_status": company.watch_status.value,
        },
        "facilities": [
            {
                "id": str(f.id),
                "product": f.product.value,
                "limit": str(f.sanctioned_limit),
                "utilized": str(f.utilized_amount),
                "utilization_pct": _s(fm.utilization_pct(f.utilized_amount, f.sanctioned_limit)),
                "covenants": f.covenants,
            }
            for f in facilities
        ],
        "snapshots": [
            {
                "id": str(s.id),
                "period_end": s.period_end.isoformat(),
                "revenue": str(s.revenue),
                "ebitda": str(s.ebitda),
                "interest_expense": str(s.interest_expense),
                "principal_repayment": str(s.principal_repayment),
                "total_debt": str(s.total_debt),
                "total_equity": str(s.total_equity),
                "current_assets": str(s.current_assets),
                "current_liabilities": str(s.current_liabilities),
                "avg_bank_balance": str(s.avg_bank_balance),
                "bounced_cheques": s.bounced_cheques,
            }
            for s in snaps
        ],
        "open_signals": [
            {
                "id": str(e.id),
                "trigger": e.trigger.value,
                "severity": e.severity.value,
                "status": e.status.value,
            }
            for e in signals
        ],
        # The checklist's rows: for the licence and certificate, the document in force.
        "documents": [
            {
                "doc_type": c.doc_type.value,
                "state": c.state,
                "id": _s_id(c.document_id),
                "newer_upload": (
                    {"id": str(c.newer_upload.document_id), "state": c.newer_upload.state}
                    if c.newer_upload
                    else None
                ),
            }
            for c in build_checklist(documents, today)
        ],
        "owners": [
            {
                "name": o.full_name,
                "ownership_pct": str(o.ownership_pct),
                "is_ubo": o.ownership_pct >= threshold,
                "pep": o.pep_status.value,
                "sanctions": o.sanctions_status.value,
            }
            for o in owners
        ],
        # Active security. Guarantor names and descriptions are free text and never sent.
        "collateral": [
            {
                "id": str(c.id),
                "type": c.collateral_type.value,
                "facility_id": _s_id(c.facility_id),
                "market_value": str(c.market_value),
                "valuation_date": c.valuation_date.isoformat() if c.valuation_date else None,
                "charge_registered": c.charge_registered,
                "valuation_stale": security.stale_level(
                    c, today, settings.collateral_valuation_max_months
                )
                is not None,
            }
            for c in collaterals
        ],
    }
    ctx.tool("gather_deal_and_exposure", {"deal_id": state["deal_id"]}, facts)
    return {"facts": facts}


def _s_id(v: uuid.UUID | None) -> str | None:
    return None if v is None else str(v)


def compute_ratios(facts: dict[str, Any]) -> dict[str, Any]:
    """Pure: the ratios, assumptions and indicative grade for the deal in `facts`. Every number
    in the memo comes from here (SPEC 4.1, rule 3)."""
    deal = facts["deal"]
    product = Product(deal["product"])
    amount = Decimal(deal["requested_amount"])
    snaps = facts["snapshots"]
    if not snaps:
        raise ValueError("No monthly financials on file: can't analyse this deal")
    latest = snaps[-1]
    d = {k: Decimal(latest[k]) for k in latest if k not in ("id", "period_end", "bounced_cheques")}
    annual_ebitda = fm.annualise_monthly([Decimal(s["ebitda"]) for s in snaps])
    annual_revenue = fm.annualise_monthly([Decimal(s["revenue"]) for s in snaps])
    assert annual_ebitda is not None and annual_revenue is not None
    avg_ebitda = annual_ebitda / 12

    funded = product not in NON_FUNDED
    rate, tenor = TERMS.get(product, (Decimal(0), None))
    renewed = renewed_facility(facts)
    if renewed is None:
        added = amount if funded else Decimal(0)
        new_ds = fm.monthly_debt_service(amount, rate, tenor) if funded else Decimal("0.00")
    else:
        # A renewal replaces a facility already in the figures: its drawn balance is in total
        # debt and its service in the snapshot's interest and principal. Only the step from the
        # drawn balance to the renewed limit (drawn in full, as for a new facility) is added; a
        # lower limit counts as a paydown of debt but takes no service off.
        added = amount - Decimal(renewed["utilized"]) if funded else Decimal(0)
        new_ds = (
            fm.monthly_debt_service(added, rate, tenor) if funded and added > 0 else Decimal("0.00")
        )
    pf_debt = d["total_debt"] + added
    today_ratios = {
        "dscr": fm.dscr(avg_ebitda, d["interest_expense"], d["principal_repayment"]),
        "debt_to_ebitda": fm.debt_to_ebitda(d["total_debt"], annual_ebitda),
    }
    pro_forma = {
        "dscr": fm.pro_forma_dscr(
            avg_ebitda, d["interest_expense"], d["principal_repayment"], new_ds
        ),
        "debt_to_ebitda": fm.debt_to_ebitda(pf_debt, annual_ebitda),
    }
    current_ratio = fm.current_ratio(d["current_assets"], d["current_liabilities"])
    leverage = fm.debt_to_equity(pf_debt, d["total_equity"])
    total_limit = sum((Decimal(f["limit"]) for f in facts["facilities"]), Decimal(0))
    total_used = sum((Decimal(f["utilized"]) for f in facts["facilities"]), Decimal(0))
    grade = fm.indicative_risk_grade(pro_forma["dscr"], pro_forma["debt_to_ebitda"], current_ratio)
    # Security covers every limit at 100%, funded or not (as for the existing limits), so a new
    # non-funded line counts in full here though it adds no debt or debt service above.
    cover = security_figures(
        facts,
        amount,
        replaces=uuid.UUID(renewed["id"]) if renewed is not None else None,
    )
    ratios = {
        "annualised_revenue": str(annual_revenue.quantize(Decimal("0.01"))),
        "annualised_ebitda": str(annual_ebitda.quantize(Decimal("0.01"))),
        "dscr_current": _s(today_ratios["dscr"]),
        "dscr_pro_forma": _s(pro_forma["dscr"]),
        "debt_to_ebitda_current": _s(today_ratios["debt_to_ebitda"]),
        "debt_to_ebitda_pro_forma": _s(pro_forma["debt_to_ebitda"]),
        "debt_to_equity_pro_forma": _s(leverage),
        "current_ratio": _s(current_ratio),
        "existing_utilization_pct": _s(fm.utilization_pct(total_used, total_limit)),
        "new_monthly_debt_service": str(new_ds),
        "security_coverage_pct": cover["coverage_pct"],
        "tangible_coverage_pct": cover["tangible_coverage_pct"],
        "pro_forma_coverage_pct": cover["pro_forma_coverage_pct"],
        "ltv_pct": cover["ltv_pct"],
        "pro_forma_ltv_pct": cover["pro_forma_ltv_pct"],
        "risk_grade": str(grade),
    }
    assumptions = {
        "rate_pct": str(rate),
        "repayment": (
            "non-funded: no debt service"
            if not funded
            else "interest-only revolving line"
            if tenor is None
            else f"{tenor} months, straight-line"
        ),
        "ebitda_basis": f"average of the last {len(snaps)} monthly snapshots",
        "grade_method": "scorecard on pro-forma DSCR, pro-forma debt/EBITDA and current ratio",
        "security_basis": (
            "lendable value after illustrative haircuts over sanctioned limits; the grade "
            "does not use it"
        ),
    }
    if renewed is not None:
        assumptions["renewal_basis"] = (
            "renewal of an existing facility: the requested limit replaces it in the exposure; "
            "only the increase over its drawn balance is added to debt and debt service, whose "
            "current service is already in the financials"
        )
    return {
        "ratios": ratios,
        "assumptions": assumptions,
        "risk_grade": grade,
        "security": cover,
    }


def renewed_facility(facts: dict[str, Any]) -> dict[str, Any] | None:
    """The facility a renewal deal renews, from `facts`; None for a new facility (or if the
    renewed facility is no longer on the account)."""
    renews = facts["deal"].get("renews_facility_id")
    if not renews:
        return None
    return next((f for f in facts["facilities"] if f["id"] == renews), None)


def security_figures(
    facts: dict[str, Any], new_exposure: Decimal, replaces: uuid.UUID | None = None
) -> dict[str, Any]:
    """Pure: coverage and LTV of the active collateral in `facts` against the facility limits,
    and with `new_exposure` (the requested amount, non-funded lines included) added; for a renewal,
    `replaces` names the renewed facility, whose limit the requested amount takes the place of.
    Figures come from `services/collateral.py`; the grade never uses them."""
    items = [
        security.Item(
            id=uuid.UUID(c["id"]),
            facility_id=uuid.UUID(c["facility_id"]) if c["facility_id"] else None,
            collateral_type=CollateralType(c["type"]),
            market_value=Decimal(c["market_value"]),
            valuation_date=None,  # staleness was judged when gathered (`valuation_stale`)
        )
        for c in facts["collateral"]
    ]
    limits = {uuid.UUID(f["id"]): Decimal(f["limit"]) for f in facts["facilities"]}
    out = security.summary(items, limits, requested=new_exposure, replaces=replaces)
    return {
        "exposure": str(out.exposure),
        "items": [
            {
                "id": c["id"],
                "type": c["type"],
                "haircut_pct": str(security.haircut(CollateralType(c["type"]))),
                "lendable_value": str(out.lendable[uuid.UUID(c["id"])]),
                "valuation_date": c["valuation_date"],
                "charge_registered": c["charge_registered"],
                "valuation_stale": c["valuation_stale"],
            }
            for c in facts["collateral"]
        ],
        "coverage_pct": _s(out.coverage_pct),
        "tangible_coverage_pct": _s(out.tangible_coverage_pct),
        "pro_forma_coverage_pct": _s(out.pro_forma_coverage_pct),
        "ltv_pct": _s(out.ltv_pct),
        "pro_forma_ltv_pct": _s(out.pro_forma_ltv_pct),
        "stale_valuations": sum(1 for c in facts["collateral"] if c["valuation_stale"]),
        "unregistered_charges": sum(
            1
            for c in facts["collateral"]
            if not c["charge_registered"] and CollateralType(c["type"]) in security.REGISTRABLE
        ),
        "haircut_source": security.HAIRCUT_SOURCE,
    }


async def calculate_ratios(state: State) -> State:
    ctx = current()
    deal = state["facts"]["deal"]
    out = compute_ratios(state["facts"])
    ctx.tool("calculate_ratios", {"deal_id": deal["id"], "amount": deal["requested_amount"]}, out)
    return {"ratios": out}


def benchmark_facts(industry: str) -> dict[str, Any]:
    """The static benchmark row for `industry`, as facts for the memo."""
    b = benchmarks.for_industry(industry)
    return {
        "industry": b.industry,
        "dscr_median": str(b.dscr_median),
        "debt_to_ebitda_median": str(b.debt_to_ebitda_median),
        "current_ratio_median": str(b.current_ratio_median),
        "source": benchmarks.SOURCE,
    }


async def fetch_benchmarks(state: State) -> State:
    ctx = current()
    industry = state["facts"]["company"]["industry"]
    out = benchmark_facts(industry)
    ctx.tool("fetch_benchmarks", {"industry": industry}, out)
    return {"benchmark": out}


# What the memo draft may see (app/agents/minimise.py); owner names go to the model as tokens.
minimise.register(
    minimise.DataPolicy(
        task=TASK,
        fields=(
            *(f"deal.{k}" for k in ("id", "title", "product", "requested_amount", "stage")),
            *(
                f"company.{k}"
                for k in (
                    "id",
                    "name",
                    "legal_name",
                    "country",
                    "industry",
                    "tier",
                    "annual_turnover",
                    "currency",
                    "risk_rating",
                    "kyb_status",
                    "watch_status",
                )
            ),
            "facilities",
            "snapshots",
            "open_signals",
            "documents",
            *(f"owners[].{k}" for k in ("name", "ownership_pct", "is_ubo", "pep", "sanctions")),
            *(
                f"collateral[].{k}"
                for k in (
                    "id",
                    "type",
                    "facility_id",
                    "market_value",
                    "valuation_date",
                    "charge_registered",
                    "valuation_stale",
                )
            ),
            "calculated",
            "benchmark",
        ),
        people=("owners[].name",),
        verbatim=("company.name", "company.legal_name"),
    )
)


def _allowed(facts: dict[str, Any]) -> set[uuid.UUID]:
    ids = {uuid.UUID(facts["deal"]["id"]), uuid.UUID(facts["company"]["id"])}
    for key in ("facilities", "snapshots", "open_signals", "documents", "collateral"):
        ids.update(uuid.UUID(x["id"]) for x in facts[key] if x.get("id"))
    ids.update(uuid.UUID(x["newer_upload"]["id"]) for x in facts["documents"] if x["newer_upload"])
    return ids


def render_prompt(facts: dict[str, Any]) -> str:
    """The user prompt, from the minimised and masked facts."""
    return f"Deal, account and calculated figures (JSON): {prompts.to_json(facts)}"


def sections_call(
    facts: dict[str, Any], ratios: dict[str, Any], benchmark: dict[str, Any]
) -> LLMCall[CamDraft]:
    """The memo's one LLM call (also run by the eval harness, `app.evals`). `ratios` is
    `compute_ratios(facts)`, `benchmark` is `benchmark_facts(industry)`."""
    return LLMCall(
        task=TASK,
        render=render_prompt,
        schema=CamDraft,
        facts={**facts, "calculated": ratios, "benchmark": benchmark},
        allowed_sources=_allowed(facts),
    )


async def draft_cam_sections(state: State) -> State:
    ctx = current()
    draft = await sections_call(state["facts"], state["ratios"], state["benchmark"]).run(ctx)
    body = draft.model_dump(mode="json")
    sections = [{"key": k, "title": t, "body": body[k]} for k, t in SECTIONS]
    return {
        "result": {
            "deal_id": state["deal_id"],
            "sections": sections,
            "risk_grade": state["ratios"]["risk_grade"],
            "ratios": state["ratios"]["ratios"],
            "assumptions": state["ratios"]["assumptions"],
            "benchmark": state["benchmark"],
            "source_record_ids": body["source_record_ids"],
        }
    }


def propose_submission(state: dict[str, Any]) -> Proposal:
    r = state["result"]
    ratios = r["ratios"]
    return {
        "target_id": state["deal_id"],
        "payload": {
            "company_id": state["facts"]["company"]["id"],
            "deal_id": state["deal_id"],
            "sections": r["sections"],
            "risk_grade": r["risk_grade"],
            "ratios": ratios,
            "assumptions": r["assumptions"],
            # What the ratios and grade were worked out on; approval and the applier check the
            # deal still asks for it.
            "requested_amount": state["facts"]["deal"]["requested_amount"],
            "rationale": (
                f"Indicative grade {r['risk_grade']}/10 from the scorecard: pro-forma DSCR "
                f"{ratios['dscr_pro_forma'] or 'n/a'}, pro-forma debt/EBITDA "
                f"{ratios['debt_to_ebitda_pro_forma'] or 'n/a'}, current ratio "
                f"{ratios['current_ratio'] or 'n/a'}. Approving submits the memo and moves the "
                "deal to Approval with you as the credit officer."
            ),
        },
    }


CARD = AgentCard(
    title="Credit memo drafter",
    purpose=(
        "Drafts the six sections of a credit memo for a deal in credit underwriting. Ratios, "
        "pro-forma DSCR and an indicative scorecard grade come from tested code and benchmarks "
        "from a static table; the model writes the cited narrative. A credit officer who did not "
        "start the run edits and submits it."
    ),
    owner_role=Role.CREDIT_OFFICER,
    llm_tasks=(TASK,),
    proposes=(ActionType.SUBMIT_CAM,),
    limitations=(
        "The scorecard grade is indicative: a fixed formula over a few ratios, not a calibrated "
        "rating model. Benchmarks are a static table, not market data.",
        "number_grounding warns rather than blocks: a figure the model was not given reaches the "
        "credit officer, who must acknowledge the warning before approving.",
        "Owner names go to the model as tokens; company names, amounts and record ids are sent "
        "as they are.",
    ),
)


@register_graph(AGENT, card=CARD)
def build() -> StateGraph[Any]:
    g: StateGraph[Any] = StateGraph(State)
    g.add_node("gather_deal_and_exposure", gather_deal_and_exposure)
    g.add_node("calculate_ratios", calculate_ratios)
    g.add_node("fetch_benchmarks", fetch_benchmarks)
    g.add_node("draft_cam_sections", draft_cam_sections)
    first = add_approval_step(
        g, name="cam_submission", action=ActionType.SUBMIT_CAM, propose=propose_submission
    )
    g.add_edge(START, "gather_deal_and_exposure")
    g.add_edge("gather_deal_and_exposure", "calculate_ratios")
    g.add_edge("calculate_ratios", "fetch_benchmarks")
    g.add_edge("fetch_benchmarks", "draft_cam_sections")
    g.add_edge("draft_cam_sections", first)
    return g


# ---------------- mock LLM output ----------------


def _n(v: str | None, suffix: str = "") -> str:
    return "not available" if v is None else f"{v}{suffix}"


def _m(v: str) -> str:
    return f"{Decimal(v):,.2f}"


_SECURITY_LABEL = {
    CollateralType.REAL_ESTATE: "real estate",
    CollateralType.CASH_MARGIN: "cash margin",
    CollateralType.ASSIGNMENT_OF_RECEIVABLES: "assignment of receivables",
    CollateralType.PERSONAL_GUARANTEE: "personal guarantee",
    CollateralType.CORPORATE_GUARANTEE: "corporate guarantee",
    CollateralType.POST_DATED_CHEQUES: "post-dated cheques",
}


def _security_line(sec: dict[str, Any], cur: str) -> str:
    if not sec["items"]:
        return "No security is recorded on file."
    kinds = sorted({_SECURITY_LABEL[CollateralType(i["type"])] for i in sec["items"]})
    line = (
        f"Security on file: {', '.join(kinds)}. After the bank's illustrative haircuts it covers "
        f"{_n(sec['coverage_pct'], '%')} of current limits of {cur} {_m(sec['exposure'])} and "
        f"{_n(sec['pro_forma_coverage_pct'], '%')} with this facility; tangible cover "
        f"{_n(sec['tangible_coverage_pct'], '%')}."
    )
    if sec["ltv_pct"] is not None:
        line += f" Loan to value on the real estate is {sec['ltv_pct']}% on current limits"
        if sec.get("pro_forma_ltv_pct") is not None:
            line += f" and {sec['pro_forma_ltv_pct']}% with this facility"
        line += "."
    return line


@mock_handler(TASK)
def _mock_sections(ctx: dict[str, Any]) -> CamDraft:
    c, d, r, b = ctx["company"], ctx["deal"], ctx["calculated"]["ratios"], ctx["benchmark"]
    a = ctx["calculated"]["assumptions"]
    cur = c["currency"]
    product = PRODUCT_LABEL[Product(d["product"])]
    grade = ctx["calculated"]["risk_grade"]
    signals = ctx["open_signals"]
    gaps = [
        f"{x['doc_type'].replace('_', ' ').lower()} ({x['state'].lower()})"
        for x in ctx["documents"]
        if x["state"] != "VERIFIED"
    ]
    newer = [
        x["doc_type"].replace("_", " ").lower()
        + (
            " renewal uploaded, waiting for its check"
            if x["newer_upload"]["state"] == "PENDING"
            else " newer upload was rejected"
        )
        for x in ctx["documents"]
        if x["newer_upload"]
    ]
    ubos = [o["name"] for o in ctx["owners"] if o["is_ubo"]]
    latest = ctx["snapshots"][-1]
    risks = []
    if signals:
        risks.append(
            f"{count(len(signals), 'open early-warning signal')} ("
            + ", ".join(s["trigger"].replace("_", " ").lower() for s in signals)
            + "); the credit officer should review them before deciding"
        )
    if gaps:
        risks.append("documents not in order: " + ", ".join(gaps))
    if newer:
        risks.append("; ".join(newer))
    if latest["bounced_cheques"]:
        risks.append(
            f"{count(int(latest['bounced_cheques']), 'bounced cheque')} in the latest month"
        )
    watch = c.get("watch_status", "STANDARD")
    if watch != "STANDARD":
        risks.append(f"the account is on the credit watchlist ({watch.lower()})")
    sec = ctx["calculated"]["security"]
    if sec["pro_forma_coverage_pct"] is not None and Decimal(sec["pro_forma_coverage_pct"]) < 100:
        risks.append(
            f"security covers {sec['pro_forma_coverage_pct']}% of the exposure with this "
            "facility, short of full cover"
        )
    if sec["stale_valuations"]:
        risks.append(f"{count(sec['stale_valuations'], 'collateral valuation')} out of date")
    if sec["unregistered_charges"]:
        risks.append(f"{count(sec['unregistered_charges'], 'charge')} not yet registered")
    if not risks:
        risks.append("no open alerts or document gaps on file")
    cites = [uuid.UUID(d["id"]), uuid.UUID(c["id"])] + [
        uuid.UUID(s["id"]) for s in ctx["snapshots"]
    ]
    cites += [uuid.UUID(f["id"]) for f in ctx["facilities"]] + [uuid.UUID(s["id"]) for s in signals]
    cites += [uuid.UUID(x["id"]) for x in ctx["collateral"]]
    amount = _m(d["requested_amount"])
    new_ds = _m(r["new_monthly_debt_service"])
    return CamDraft(
        executive_summary=(
            f"{c['legal_name']} requests a {product} facility of {cur} {amount}. "
            f"On the bank's figures the pro-forma DSCR is {_n(r['dscr_pro_forma'])} against an "
            f"industry median of {b['dscr_median']}, giving an indicative risk grade of {grade}/10."
        ),
        business_overview=(
            f"A {c['tier'].lower()} enterprise in {c['industry'].lower()} ({c['country']}), "
            f"annualised revenue {cur} {_m(r['annualised_revenue'])} and EBITDA {cur} "
            f"{_m(r['annualised_ebitda'])} over the last three months. KYB status: "
            f"{c['kyb_status'].replace('_', ' ').lower()}. Beneficial owners at or above the "
            f"threshold: {', '.join(ubos) or 'none recorded'}."
        ),
        financial_analysis=(
            f"DSCR is {_n(r['dscr_current'])} today and {_n(r['dscr_pro_forma'])} with the new "
            f"facility (industry median {b['dscr_median']}). Debt/EBITDA moves from "
            f"{_n(r['debt_to_ebitda_current'], 'x')} to {_n(r['debt_to_ebitda_pro_forma'], 'x')} "
            f"(median {b['debt_to_ebitda_median']}x). Current ratio {_n(r['current_ratio'])} "
            f"(median {b['current_ratio_median']}). Existing lines are "
            f"{_n(r['existing_utilization_pct'], '%')} drawn."
        ),
        facility_structure=(
            f"{product[:1].upper()}{product[1:]} of {cur} {amount} at an assumed "
            f"{a['rate_pct']}% ({a['repayment']}), adding {cur} {new_ds} "
            f"of monthly debt service. {_security_line(sec, cur)} Pricing, tenor and security "
            "to be confirmed by credit."
        ),
        risks_and_mitigants=(
            "Risks: " + "; ".join(risks) + ". Mitigants to consider: covenant on minimum DSCR, "
            "quarterly management accounts, and assignment of receivables where appropriate."
        ),
        recommendation=(
            f"Indicative grade {grade}/10 (1 strongest) from the scorecard on pro-forma DSCR, "
            "debt/EBITDA and current ratio. This is a draft for the credit officer; the credit "
            "decision is theirs."
        ),
        source_record_ids=cites,
    )
