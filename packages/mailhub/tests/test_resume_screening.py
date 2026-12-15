from email.message import EmailMessage

import pytest
from pydantic import ValidationError

from mailhub.resumes.mime import extract_message
from mailhub.resumes.screening import Criteria, group_assessment, salary_range, validate_assessment


def assessment(role: str = "总账会计", salary: str = "7000-9000/月") -> dict[str, object]:
    return {
        "document_kind": "resume",
        "name": "测试候选人",
        "residence": "上海-浦东新区",
        "residence_evidence": "现居上海-浦东新区",
        "residence_relation": "match",
        "salary_expectations": [{"role": role, "evidence": salary}],
        "cost_status": "demonstrated",
        "cost_evidence": "负责制造费用归集分配及产品成本核算。",
        "notes": [],
    }


def test_group_requires_source_evidence_and_role_specific_salary() -> None:
    output = assessment(salary="8000-12000/月")
    output["salary_expectations"] = [
        {"role": "出纳", "evidence": "7000-9000/月"},
        {"role": "总账会计", "evidence": "8000-12000/月"},
    ]
    source = "现居上海-浦东新区\n7000-9000/月\n8000-12000/月\n负责制造费用归集分配及产品成本核算。"
    result = validate_assessment(output, source)
    assert group_assessment(result, Criteria())[0] == "薪资需要协商"
    output["cost_evidence"] = "独立完成航空零部件标准成本核算。"
    with pytest.raises(ValueError, match="model_evidence_not_in_source"):
        validate_assessment(output, source)


def test_missing_district_is_not_a_match_and_age_is_not_a_criterion() -> None:
    output = assessment()
    output.update(residence="上海", residence_evidence="现居上海", residence_relation="match")
    result = validate_assessment(
        output, "现居上海\n7000-9000/月\n负责制造费用归集分配及产品成本核算。"
    )
    assert group_assessment(result, Criteria())[0] == "居住区待确认"
    with pytest.raises(ValidationError):
        Criteria.model_validate({"age_max": 50})


def test_equivalent_district_names_reuse_identical_screening_criteria() -> None:
    assert Criteria(residence="浦东新区").model_dump() == Criteria().model_dump()
    assert Criteria(residence="上海市浦东新区").residence == "上海浦东新区"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("7000-9000/月", (7000, 9000)),
        ("8-10千元/月", (8000, 10000)),
        ("0.7-0.9万/月", (7000, 9000)),
        ("7万-8万/年", None),
        ("面议", None),
    ],
)
def test_salary_does_not_treat_annual_figures_as_monthly(
    source: str, expected: tuple[int, int] | None
) -> None:
    assert salary_range(source) == expected


def test_html_only_resume_survives_large_markup_and_gb2312_mislabel() -> None:
    msg = EmailMessage()
    msg["Subject"] = "会计简历"
    msg.set_content(
        "<html><style>not visible</style>"
        + "<!-- padding -->" * 10000
        + "<p>现居上海浦东新区</p><p>成本归集</p></html>",
        subtype="html",
    )
    result = extract_message(msg.as_bytes())
    assert "成本归集" in result["body_text"]
    assert "not visible" not in result["body_text"]
    assert "text_truncated_size_limit" not in result["issues"]
    raw = b'Content-Type: text/plain; charset="gb2312"\r\n\r\n' + "孙丂玮".encode("gbk")
    result = extract_message(raw)
    assert result["body_text"] == "孙丂玮"
    assert not result["issues"]
