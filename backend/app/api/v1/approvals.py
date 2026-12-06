"""Approval endpoints (api-design.md, "Approvals").

A run that wants to perform a side-effecting action pauses with phase `awaiting_input` and
`awaiting.type = "approval"`. Each proposed call is an approval. Deciding the last pending approval of a
run resumes it; approved calls then run **exactly** with the arguments shown (edits are not accepted,
so what was approved and what ran stay identical). Deciding an approval twice returns 409.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.api.deps import ContainerDep, require_auth
from app.execution.records import ApprovalRecord, ApprovalStatus
from app.execution.run_executor import ApprovalNotFoundError, RunNotFoundError, RunStateError

router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"], dependencies=[Depends(require_auth)])


class Decision(BaseModel):
    decision: Literal["approve", "reject"]
    reason: str | None = Field(default=None, max_length=1000)


@router.get("", response_model=list[ApprovalRecord])
async def list_approvals(
    container: ContainerDep,
    status_: Annotated[ApprovalStatus | None, Query(alias="status")] = None,
    run_id: str | None = None,
) -> list[ApprovalRecord]:
    approvals: list[ApprovalRecord] = await container.runs.store.list_approvals(run_id=run_id, status=status_)
    return approvals


@router.get("/{approval_id}", response_model=ApprovalRecord)
async def get_approval(approval_id: str, container: ContainerDep) -> ApprovalRecord:
    try:
        approval: ApprovalRecord = await container.runs.get_approval(approval_id)
    except ApprovalNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Approval {approval_id} not found") from exc
    return approval


@router.post("/{approval_id}/decision", response_model=ApprovalRecord)
async def decide(approval_id: str, body: Decision, container: ContainerDep) -> ApprovalRecord:
    try:
        approval: ApprovalRecord = await container.runs.decide_approval(
            approval_id, approve=body.decision == "approve", reason=body.reason, actor="user"
        )
    except (ApprovalNotFoundError, RunNotFoundError) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Approval {approval_id} not found") from exc
    except RunStateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return approval
