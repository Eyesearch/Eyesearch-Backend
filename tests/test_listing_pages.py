"""A page that is a list of other pages is not a page.

Zomato's restaurant pages and a category archive are both real HTML with a
real title, so every earlier check admitted them. The index filled with pages
that answer no question, and the pages that do answer one were pushed down.
"""

import pytest

from app.agents import load_agent

quality = load_agent("04_quality_agent")
QualityAgent = quality.QualityAgent
is_listing = quality.is_listing

from app.engine.store import PageDocument


def page(**kwargs) -> PageDocument:
    base = dict(
        url="https://zomato.com/city/restaurant-name",
        domain="zomato.com",
        title="Restaurant Name, Bengaluru",
        description="Order food online from Restaurant Name.",
        body_text="Restaurant Name serves North Indian food in Bengaluru. " * 20,
    )
    base.update(kwargs)
    return PageDocument(**base)


def test_a_page_with_many_links_and_no_prose_is_a_listing():
    assert is_listing("x" * 300, 40)


def test_a_hub_page_with_prose_beside_its_links_is_not_a_listing():
    # A department homepage: forty links and a paragraph about the department.
    assert not is_listing("x" * 2000, 40)


def test_a_short_page_with_few_links_is_thin_not_a_listing():
    # Thin pages are already refused by MIN_BODY_CHARS; this rule must not
    # claim them, or the skip reason stops meaning what it says.
    assert not is_listing("x" * 100, 4)


def test_the_threshold_is_a_floor_not_zero():
    assert quality.LISTING_MIN_LINKS >= 5


def test_the_gate_refuses_a_listing_and_says_why():
    # Above MIN_BODY_CHARS, so it is not thin; below links x 30, so it is a
    # list. The two refusals have to stay distinguishable.
    verdict = QualityAgent().check(page(body_text="Restaurant Name. " * 15, link_count=40))
    assert verdict.ok is False
    assert verdict.reason == "listing_page"


def test_the_gate_still_admits_a_page_with_prose():
    verdict = QualityAgent().check(page(link_count=0))
    assert verdict.ok is True


def test_a_page_with_no_link_count_recorded_is_admitted():
    # Every row indexed before this field existed has link_count 0. Refusing
    # those would be a rewrite of the index dressed up as a rule.
    verdict = QualityAgent().check(page())
    assert verdict.ok is True
