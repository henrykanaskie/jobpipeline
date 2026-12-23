"""SimplifyJobs listings.json from their public GitHub repos.
board = {"token": "new-grad", "url": "https://raw.githubusercontent.com/..../listings.json"}
Company comes from each listing, not the board config."""
from ._common import parse_each, posting

NAME = "simplify"


def url(board: dict) -> str:
    return board["url"]


def parse(payload: list, board: dict) -> list[dict]:
    def parse_one(j: dict) -> dict | None:
        if not (j.get("active") and j.get("is_visible", True) and j.get("url")):
            return None
        return posting(NAME, j["company_name"], j["title"], "; ".join(j.get("locations") or []),
                       j["url"], None)   # Simplify has no description; Screening fetches it later
    return parse_each(NAME, payload, parse_one)
