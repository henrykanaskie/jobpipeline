import pytest

from jobpipeline.normalize import (html_to_text, location_covered, normalize_company, normalize_title,
                                   normalize_url)


def test_company_suffixes_and_punctuation():
    assert normalize_company("Stripe, Inc.") == "stripe"
    assert normalize_company("STRIPE") == "stripe"
    assert normalize_company("Johnson & Johnson") == "johnson and johnson"
    assert normalize_company("Acme Holdings Co., Ltd.") == "acme holdings"


def test_url_strips_tracking_but_keeps_ids():
    a = normalize_url("https://Boards.Greenhouse.io/stripe/jobs/123/?utm_source=x&gh_src=abc#apply")
    assert a == "https://boards.greenhouse.io/stripe/jobs/123"
    assert normalize_url("https://x.com/job?gh_jid=5&utm_medium=y") == "https://x.com/job?gh_jid=5"


def test_html_to_text_double_escaped():
    out = html_to_text("&lt;p&gt;Hello &amp;amp; welcome&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Python&lt;/li&gt;")
    assert [l for l in out.splitlines() if l] == ["Hello & welcome", "Python"]


def test_html_to_text_opening_p_is_a_break():
    # Hacker News uses <p> as a separator with no closing tag
    assert html_to_text("A | B<p>Body").splitlines()[0] == "A | B"


def test_location_covered_only_when_every_place_is_listed():
    assert location_covered("Seattle", "Seattle, WA; Remote")
    assert location_covered("Remote, US", "Remote (US)")
    assert location_covered(None, "Seattle, WA")
    assert not location_covered("Seattle, WA; Austin, TX", "Seattle, WA")
    assert not location_covered("Remote, UK", "Remote, US")
    assert not location_covered("New York, US", "US")
    assert not location_covered("Seattle, WA", None)


def test_names_without_latin_letters_stay_distinct():
    assert normalize_company("字节跳动") == "字节跳动" != normalize_company("腾讯")
    assert normalize_company("The Company") == "the" and normalize_company("Company") == "company"
    assert normalize_title("软件工程师") != normalize_title("产品经理")


def test_url_keeps_hash_routes():
    assert normalize_url("https://a.com/careers#/job/1") == "https://a.com/careers#/job/1"
    assert normalize_url("https://a.com/careers#!job/2") == "https://a.com/careers#!job/2"
    assert normalize_url("https://a.com/careers#apply") == "https://a.com/careers"


@pytest.mark.parametrize("url", ["javascript:alert(1)", "data:text/html,x", "ftp://a.com/1", "https://[bad/1", "//a.com",
                                 "https:///x", ""])
def test_url_must_be_web(url):
    with pytest.raises(ValueError):
        normalize_url(url)
