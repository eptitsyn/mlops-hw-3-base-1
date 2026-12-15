import json

from model_fixtures import draft_model
from test_system import FakeEncoder

from app.core import ROOT, settings
from app.evaluate import attempt


async def test_independent_attempts(stack, tmp_path):
    cases = [
        json.loads(line)
        for line in (ROOT / "data/cases_dev.jsonl").read_text().splitlines()
    ]
    case = next(
        c
        for c in cases
        if (c.get("fault") or {}).get("type") == "lost_write_response_once"
    )
    for i in range(2):
        folder = tmp_path / str(i)
        record = await attempt(case, settings(), FakeEncoder(), draft_model(), folder)
        effects = json.loads((folder / "effects.json").read_text())
        assert (
            record["automatic_pass"]
            and effects["lost"]
            and len(effects["tickets"]) == 1
        )
        assert effects["tickets"][0]["ticket_id"] == "T201"
