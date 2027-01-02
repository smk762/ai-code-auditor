"""A person's harm labels, which move an agent's rank (#546).

On the protected list (``auditor/protected_paths.py``). ``auditor/api_app.py`` puts these routes on the app.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from auditor import action_log
from auditor.api_core import _output_dir, _require_person_auth
from auditor.api_models import answers
from auditor.api_models.labelling import SavedHarmLabel
from auditor.public_errors import public_error
from auditor.routes import UI_TAG

router = APIRouter()


class _HarmLabel(BaseModel):
    id: str = Field(min_length=3, max_length=600)
    label: str = Field(max_length=40)
    note: str = Field(default="", max_length=500)
    fix: str = Field(default="", max_length=64)  # the PR's commit the label is about, when it is one of several


@router.post("/audit/trust/harm-labels", dependencies=[Depends(_require_person_auth)], tags=[UI_TAG],
          responses=answers(SavedHarmLabel))
def post_harm_label(body: _HarmLabel) -> JSONResponse:
    """Append one harm label to ``harm_labels.jsonl``. The next ranks refresh reads it (``autonomy.refresh``)."""
    from auditor import harm_context, harm_labels

    by = action_log.caller() or "person"
    try:
        out = _output_dir()
        fix = harm_context.full_fix(harm_labels.candidates(out), body.id, body.fix, out)
        return JSONResponse(harm_labels.add(body.id, body.label, by=by, note=body.note, fix=fix, output_dir=out))
    except ValueError as exc:  # LabelError, or a fix that isn't the PR's
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"can't write the harm labels: {public_error(exc)}") from exc
