from pydantic import BaseModel, ConfigDict, Field, constr


class WithdrawalCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    scene_id: constr(strip_whitespace=True, min_length=1, max_length=64)
    note: str = Field(default='', max_length=1000)


class WithdrawalInfo(BaseModel):
    scene_id: str
    note: str
    created_at: str


class WithdrawResult(BaseModel):
    scene_id: str
    redacted_datasets: list[int]
    invalidated_runs: list[int]
    signed_runs: list[int]
    retrain_run_id: int | None
