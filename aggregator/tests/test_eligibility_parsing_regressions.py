"""Regression tests for years, pay, and senior-title handling in eligibility."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eligibility import (  # noqa: E402
    FILTER,
    REVIEW,
    classify_eligibility,
    parse_annual_comp_range,
    parse_hourly_comp_range,
    required_experience_years,
)


# ---- years
def test_company_age_over_175_years_ignored():
    jd = ("Penn Mutual has been helping families for over 175 years. Requirements: High school diploma. "
          "1+ years of help desk experience.")
    assert required_experience_years(jd) == 1


def test_company_age_150_years_ignored():
    jd = "With more than 150 years of innovation, Watts delivers water solutions. Technical Support Specialist role."
    assert required_experience_years(jd) is None
    assert required_experience_years("Watts has served customers for 150 years. Minimum 2 years of experience.") == 2


def test_recruiter_boilerplate_20_years_ignored():
    jd = ("We have 20+ years of experience placing technology talent across the US. "
          "Service Desk Analyst. Requirements: 1-2 years of service desk experience.")
    assert required_experience_years(jd) == 1


def test_range_uses_lower_bound():
    assert required_experience_years("Requirements: 3-5 years of IT support experience.") == 3
    assert required_experience_years("Experience - 5-7+ years implementing enterprise SaaS.") == 5


def test_true_requirements_still_count():
    assert required_experience_years("Requirements: 5+ years of experience in technical support.") == 5
    assert required_experience_years("You must have 7 years' experience with Linux.") == 7
    assert required_experience_years("Minimum 10 years of experience leading support teams.") == 10
    assert required_experience_years("Requirements: 2+ years SaaS support") == 2


# ---- pay
def test_hourly_range_not_annual():
    for text in ("Salary: $30-35/hr", "Pay: $30 - $35 an hour, annual compensation varies",
                 "Compensation: $30-$35 per hour (annual salary equivalent noted)"):
        assert parse_annual_comp_range(text) == (None, None), text
    assert parse_hourly_comp_range("Salary: $30-35/hr") == (30.0, 35.0)


def test_decimal_hourly_not_annual():
    for text in ("Salary range: $19.53-31.37/hr", "Base pay $19.53 - $31.37 hourly",
                 "Annual pay range $19.53 - $31.37 per hour"):
        assert parse_annual_comp_range(text) == (None, None), text


def test_sub_thousand_never_annual():
    assert parse_annual_comp_range("Base salary range: $85-$110") == (None, None)


def test_true_annual_salaries_still_parse():
    assert parse_annual_comp_range("The base salary range is $85,000-$110,000 annually.") == (85000, 110000)
    assert parse_annual_comp_range("Annual OTE range for this role is $165K-$315K.") == (165000, 315000)
    assert parse_annual_comp_range("Salary: $60K - $75K per year") == (60000, 75000)


# ---- senior title
def test_senior_title_low_requirement_reviews():
    result = classify_eligibility(
        "Sr Desktop Support",
        "Requirements: High school diploma or 2+ years of desktop support experience.",
        "Phoenix, AZ",
    )
    assert result.decision == REVIEW
    assert "senior_title_low_requirement" in result.flags
    assert "title_filter" not in result.flags


def test_senior_title_high_or_unstated_requirement_filters():
    high = classify_eligibility(
        "Senior Desktop Support", "Requirements: 6+ years of desktop support experience.", "Phoenix, AZ")
    unstated = classify_eligibility(
        "Senior Desktop Support", "Support users with hardware and software issues.", "Phoenix, AZ")
    for result in (high, unstated):
        assert result.decision == FILTER
        assert "senior_title_low_requirement" not in result.flags


def test_lead_title_still_filters_even_with_low_years():
    result = classify_eligibility(
        "Senior Support Lead", "Requirements: 2+ years of support experience.", "Phoenix, AZ")
    assert result.decision == FILTER
