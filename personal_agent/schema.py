STR = {"type": "string"}


def obj(**fields):
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def array(item):
    return {"type": "array", "items": item}


PROPOSAL = obj(
    subject_key=STR,
    window_at=STR,
    question=STR,
    baseline=STR,
    decision=STR,
    check_for=STR,
    source_url=STR,
    check_at=STR,
    expires_at=STR,
)
REVIEW = obj(
    outcome={"type": "string", "enum": ["notify", "close", "wait"]},
    finding=STR,
    impact=STR,
    evidence_at=STR,
    evidence_url=STR,
    next_check=STR,
    window_pending={"type": "boolean"},
)
NEXT_WORK = obj(at=STR, reason=STR)
DAY_FINDING = obj(subject_key=STR, finding=STR, impact=STR, evidence_url=STR)
SCHEMA = obj(
    subject_key=STR,
    next_work=NEXT_WORK,
    proposals=array(PROPOSAL),
    headline=STR,
    summary=STR,
    context=STR,
    sections=array(obj(title=STR, text=STR, sources=array(obj(label=STR, url=STR)))),
)
