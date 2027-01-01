from api.v1.models import RunStatus
from api.v1.schemas.common import CamelModel, Money


class RunProgress(CamelModel):
    status: RunStatus
    # True once nothing more will change. Clients should then stop listening.
    finished: bool
    # Answers the run needs: cases x versions x repeats.
    total: int
    # Answers saved so far, including the failed ones.
    completed: int
    failed: int
    actual_cost_usd: Money
