"""Ashby job board API (public, no key). board = {"token": "ramp", "company": "Ramp"}"""
from ._common import parse_each, posting

NAME = "ashby"


def url(board: dict) -> str:
    return f"https://api.ashbyhq.com/posting-api/job-board/{board['token']}"


def parse(payload: dict, board: dict) -> list[dict]:
    company = board["company"]
    return parse_each(NAME, payload.get("jobs", []), lambda j: posting(
        NAME, company, j["title"], j.get("location"),
        j.get("jobUrl") or j["applyUrl"], j.get("descriptionPlain"))
        if j.get("isListed", True) else None)
