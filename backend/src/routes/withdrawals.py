from fastapi import APIRouter

from src.controllers.dependencies import Admin, Db
from src.schemas.withdrawals import WithdrawalCreate, WithdrawalInfo, WithdrawResult
from src.services import withdrawals

router = APIRouter(prefix='/withdrawals')


@router.get('', response_model=list[WithdrawalInfo])
def list_all(session: Db, actor: Admin):
    return withdrawals.list_withdrawals(session)


@router.post('', response_model=WithdrawResult, status_code=201)
def withdraw(payload: WithdrawalCreate, session: Db, actor: Admin):
    return withdrawals.withdraw(session, payload, actor)
