from fastapi import APIRouter, Depends, File, Response, UploadFile

from src.modules.optimizations.pieces_spreadsheet import (
    MAX_FILE_BYTES,
    TEMPLATE_FILENAME,
    XLSX_MEDIA_TYPE,
    SpreadsheetError,
    read_spreadsheet_rows,
)
from src.modules.optimizations.schemas import (
    CutRulesResponse,
    LayoutCandidatesRequest,
    LayoutCandidatesResponse,
    LayoutEvaluateResponse,
    OptimizeRequest,
    OptimizeResponse,
    SpreadsheetRowsResponse,
)
from src.modules.optimizations.service import OptimizationService, optimization_service
from src.modules.users.dependencies import require_permission
from src.shared.exceptions import ValidationError
from src.shared.responses import ERROR_RESPONSES, DataResponse, ok

# Optimizer: administrador, vendedor and proyectista (RESOURCE_ROLES["optimizer"]).
router = APIRouter(
    prefix="/optimize",
    tags=["optimize"],
    responses=ERROR_RESPONSES,
    dependencies=[Depends(require_permission("optimizer"))],
)


@router.post("/", response_model=DataResponse[OptimizeResponse])
def optimize(
    request: OptimizeRequest,
    svc: OptimizationService = Depends(optimization_service),
):
    """Runs a cutting optimization (cache-first) and returns the solution."""
    return ok(svc.optimize_response(request))


@router.get("/cut-rules", response_model=DataResponse[CutRulesResponse])
def cut_rules(svc: OptimizationService = Depends(optimization_service)):
    """The millimetres the next optimization cuts with: short per side with a
    hard tape, and larger on each measure for a layer of an assembly.

    The values are cutting settings (``PATCH /settings/cutting``, admin only);
    this is the seller's read of them, for the despiece's live cut size.
    """
    return ok(svc.cut_rules())


@router.get(
    "/pieces-template",
    response_class=Response,
    responses={200: {"content": {XLSX_MEDIA_TYPE: {}}}},
)
def pieces_template(svc: OptimizationService = Depends(optimization_service)):
    """The Excel template for a client to write their cut list in (.xlsx).

    «Despiece» with one column per field and drop-downs (the Material list is
    today's active MDP boards), «Instrucciones», and a hidden «Materiales». The
    filled copy comes back through ``POST /optimize/spreadsheet-rows``.
    """
    return Response(
        svc.pieces_template(),
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{TEMPLATE_FILENAME}"'},
    )


@router.post("/spreadsheet-rows", response_model=DataResponse[SpreadsheetRowsResponse])
def spreadsheet_rows(
    file: UploadFile = File(..., description="An Excel workbook (.xlsx)"),
):
    """Reads an uploaded workbook into rows of text for the piece import.

    The «Despiece» sheet when there is one, the active sheet otherwise. Writes
    nothing. 422 (``field="file"``) for a file that is not an .xlsx or is past
    the size and row limits.
    """
    # Bounded read: one byte past the cap is enough to refuse it.
    data = file.file.read(MAX_FILE_BYTES + 1)
    try:
        sheet, rows = read_spreadsheet_rows(data)
    except SpreadsheetError as exc:
        raise ValidationError(str(exc), field="file") from exc
    return ok(SpreadsheetRowsResponse(sheet=sheet, rows=rows))


@router.post("/layout/evaluate", response_model=DataResponse[LayoutEvaluateResponse])
def evaluate_layout(
    request: OptimizeRequest,
    svc: OptimizationService = Depends(optimization_service),
):
    """The plan with the layout editor's working adjustment applied.

    Refuses (422) a sheet that cannot be cut; pieces may stay pending. Returns,
    besides the plan, the working sheets of every pool with their derived
    layouts, the pieces, what is pending and which sheet types can be added.
    """
    return ok(svc.evaluate_layout(request))


@router.post(
    "/layout/candidates", response_model=DataResponse[LayoutCandidatesResponse]
)
def layout_candidates(
    request: LayoutCandidatesRequest,
    svc: OptimizationService = Depends(optimization_service),
):
    """Where a piece can go, how far an offcut can grow, which sizes a sheet takes."""
    return ok(svc.layout_candidates(request))
