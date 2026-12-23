"""Ashby job board API (public, no key). board = {"token": "ramp", "company": "Ramp"}"""
from ._common import each, posting

NAME = "ashby"


def url(board: dict) -> str:
    return f"https://api.ashbyhq.com/posting-api/job-board/{board['token']}"


def parse(payload: dict, board: dict) -> list[dict]:
    return each(NAME, payload.get("jobs", []), lambda j: posting(
        NAME, board["company"], j["title"], j.get("location"),
        j.get("jobUrl") or j["applyUrl"], j.get("descriptionPlain"),
    ) if j.get("isListed", True) else None)
