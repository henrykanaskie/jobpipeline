from jobpipeline import config
from jobpipeline.prefilter import passes

PREFS = {"title_include": ["software engineer", "backend"],
         "title_exclude": ["senior", "sr", "intern"],
         "location_include": ["remote", "new york"]}


def test_include_exclude_and_location():
    assert passes("Software Engineer I", "New York, NY", PREFS)
    assert not passes("Senior Software Engineer", "Remote", PREFS)
    assert not passes("Sr. Backend Engineer", "Remote", PREFS)
    assert not passes("Software Engineer", "Austin, TX", PREFS)
    assert not passes("Product Designer", "Remote", PREFS)


def test_whole_words_only():
    # "intern" must not reject "Internal Tools"
    assert passes("Backend Engineer, Internal Tools", "Remote", PREFS)


def test_empty_location_list_means_anywhere():
    assert passes("Backend Engineer", None, {**PREFS, "location_include": []})


def test_hyphens_and_symbols():
    prefs = {"title_include": ["full stack", "c++", "front-end"], "title_exclude": []}
    for title in ["Full-Stack Engineer", "Full Stack Engineer", "C++ Developer", "Engineer (C++)", "Front End Dev"]:
        assert passes(title, None, prefs), title
    assert not passes("C Developer", None, prefs)


def test_shipped_preferences_reject_internships():
    prefs = {**config.load("preferences.yaml"), "location_include": []}
    assert passes("Full-Stack Engineer", None, prefs) and passes("Fullstack Developer", None, prefs)
    assert not passes("Software Engineer Internship", None, prefs)
