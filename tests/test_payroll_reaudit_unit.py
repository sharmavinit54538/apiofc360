"""Isolated regression tests, no external services or credentials needed.
Run with pytest --noconftest (root conftest initializes unrelated app services).
"""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.schemas.payroll_v2.payment_batches import BankReconciliationRow
from app.services.payroll.bank_feed_values import bank_feed_amount_paise, missing_feed_items
from app.services.payroll.payment_batch_service import PaymentBatchService
from app.workers import payroll_tasks as tasks


@pytest.mark.parametrize('row,expected', [({'amount_paise': 100},100),
    ({'amountPaise':'100'},100),({'amount':'1.01'},101),
    ({'amount_paise':100,'amount':'1.00'},100),({'amount_paise':0},0)])
def test_exact_bank_amount(row,expected):
    assert bank_feed_amount_paise(row) == expected


@pytest.mark.parametrize('row', [{}, {'amount_paise':True},{'amount_paise':1.1},
    {'amount':'1.001'},{'amount_paise':'NaN'},{'amount':'-1'},
    {'amount_paise':2**63},{'amount_paise':100,'amount':'2'}, {'amount_paise':'100.9'}])
def test_invalid_bank_amount(row):
    with pytest.raises(ValueError): bank_feed_amount_paise(row)


@pytest.mark.parametrize('bad', [None,True,10.5,'100',-1,2**63])
def test_schema_rejects_non_integer_or_missing(bad):
    with pytest.raises(ValidationError): BankReconciliationRow.model_validate({'status':'PAID','amountPaise':bad})


def test_schema_preserves_amount():
    assert BankReconciliationRow.model_validate({'status':'PAID','amountPaise':100}).model_dump()['amount_paise'] == 100


def test_missing_payable_rows():
    items=[NS(id=i,status=s) for i,s in enumerate(['PENDING','PAID','FAILED','HELD','PROCESSING','RETRIED'])]
    assert missing_feed_items(items,{0}) == {4,5}


def test_job_tracker_cross_loop(monkeypatch):
    store={}; clients=[]
    monkeypatch.setattr(tasks.settings,'USE_CELERY',True)
    monkeypatch.setattr(tasks.settings,'ENVIRONMENT','production')
    @asynccontextmanager
    async def fake_redis(cls):
        class Fake:
            async def set(self,key,value,ex):
                assert ex==86400; store[key]=value
            async def get(self,key): return store.get(key)
        clients.append(asyncio.get_running_loop())
        yield Fake()
    monkeypatch.setattr(tasks.PayrollJobTracker,'_redis',classmethod(fake_redis))
    job=asyncio.run(tasks.PayrollJobTracker.create_job('payroll_process',{'company_id':'test'}))
    asyncio.run(tasks.PayrollJobTracker.update_job(job,'FAILED',error='transient'))
    asyncio.run(tasks.PayrollJobTracker.update_job(job,'COMPLETED',progress=100))
    result=asyncio.run(tasks.PayrollJobTracker.get_job(job))
    assert result['status']=='COMPLETED' and result['error'] is None
    assert result['metadata']=={'company_id':'test'} and job not in tasks._IN_MEMORY_JOBS
    assert len(set(clients))>1


def test_job_tracker_fail_closed_before_dispatch(monkeypatch):
    monkeypatch.setattr(tasks.settings,'USE_CELERY',True)
    monkeypatch.setattr(tasks.settings,'ENVIRONMENT','production')
    @asynccontextmanager
    async def unavailable(cls):
        raise ConnectionError('synthetic outage')
        yield
    monkeypatch.setattr(tasks.PayrollJobTracker,'_redis',classmethod(unavailable))
    with pytest.raises(HTTPException) as exc: asyncio.run(tasks.PayrollJobTracker.create_job('payroll_process'))
    assert exc.value.status_code==503
    # An already committed run must not be replayed merely because telemetry failed.
    asyncio.run(tasks.PayrollJobTracker.update_job('synthetic','COMPLETED',progress=100))


def test_production_disallows_in_process_fallback(monkeypatch):
    monkeypatch.setattr(tasks.settings,'USE_CELERY',False)
    monkeypatch.setattr(tasks.settings,'ENVIRONMENT','production')
    factory=Mock()
    with pytest.raises(HTTPException) as exc: tasks._send_or_fallback('x',[],'test',factory)
    assert exc.value.status_code==503
    factory.assert_not_called()


@pytest.mark.parametrize('retries,max_retries,should_retry',[(0,3,True),(2,3,True),(3,3,False),(0,0,False)])
def test_bounded_retry_jitter(retries,max_retries,should_retry,monkeypatch):
    class RetryRaised(Exception): pass
    task=NS(request=NS(id='test',retries=retries),max_retries=max_retries,retry=Mock(side_effect=RetryRaised))
    async def fail(): raise ConnectionError('synthetic')
    monkeypatch.setattr(tasks.random,'randint',lambda a,b:b)
    with pytest.raises(RetryRaised if should_retry else ConnectionError):
        tasks._execute_celery_coro(task,fail(),task_label='test')
    if should_retry: assert task.retry.call_args.kwargs['countdown']==min(60,5*2**retries)
    else: task.retry.assert_not_called()


def test_permanent_error_not_retried():
    task=NS(request=NS(id='test',retries=0),max_retries=3,retry=Mock())
    async def fail(): raise HTTPException(status_code=409,detail='conflict')
    with pytest.raises(HTTPException): tasks._execute_celery_coro(task,fail(),task_label='test')
    task.retry.assert_not_called()


@pytest.mark.parametrize('mode',['missing_amount','mismatch','missing_row','duplicate_utr','unmatched','held'])
@pytest.mark.asyncio
async def test_invalid_feed_rejected_before_mutation(mode,monkeypatch):
    batch=NS(id=uuid4(),company_id=uuid4(),status='SUBMITTED')
    first=NS(id=uuid4(),status='PENDING',amount_paise=100,account_number='1',transaction_ref='ref1',repayout_batch_id=None,utr_number=None)
    second=NS(id=uuid4(),status='PENDING',amount_paise=200,account_number='2',transaction_ref='ref2',repayout_batch_id=None,utr_number=None)
    items=Mock(); items.scalars.return_value.all.return_value=[first,second]
    no_utr=Mock(); no_utr.scalar_one_or_none.return_value=None
    db=NS(execute=AsyncMock(side_effect=[items,no_utr,no_utr]),commit=AsyncMock(),add=Mock())
    monkeypatch.setattr(PaymentBatchService,'get_batch',AsyncMock(return_value=batch))
    rows=[{'item_id':str(first.id),'status':'PAID','amount_paise':100,'utr_number':'ABC'},
          {'item_id':str(second.id),'status':'PAID','amount_paise':200,'utr_number':'DEF'}]
    if mode=='missing_amount': rows[0].pop('amount_paise')
    if mode=='mismatch': rows[0]['amount_paise']=101
    if mode=='missing_row': rows.pop()
    if mode=='duplicate_utr': rows[1]['utr_number']='abc'
    if mode=='unmatched': rows[1]['item_id']=str(uuid4())
    if mode=='held': first.status='HELD'
    with pytest.raises(HTTPException) as exc:
        await PaymentBatchService.reconcile_bank_feed(db,batch.id,rows,allow_partial=mode=='unmatched')
    assert exc.value.status_code==400
    assert first.status==('HELD' if mode=='held' else 'PENDING') and second.status=='PENDING'
    db.commit.assert_not_awaited(); db.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('amount,expected_status',[('1.00',True),('1.01',False),('',False)])
async def test_csv_bank_preview_checks_amount(amount,expected_status,monkeypatch):
    from io import BytesIO
    from fastapi import UploadFile
    from app.services.payroll import payment_batch_service as mod
    batch=NS(id=uuid4(),company_id=uuid4())
    item=NS(id=uuid4(),employee_id=uuid4(),amount_paise=100,status='PENDING',account_number='1',transaction_ref='REF',payment_reference=None,utr_number=None,repayout_batch_id=None)
    rows=Mock(); rows.scalars.return_value.all.return_value=[item]
    employees=Mock(); employees.scalars.return_value.all.return_value=[]
    db=NS(execute=AsyncMock(side_effect=[rows,employees]))
    monkeypatch.setattr(PaymentBatchService,'get_batch',AsyncMock(return_value=batch))
    cache=AsyncMock(); monkeypatch.setattr(mod.redis_client,'set',cache)
    file=UploadFile(file=BytesIO(f'Transaction Ref,Status,UTR,Amount\nREF,PAID,UTR1,{amount}\n'.encode()),filename='response.csv')
    result=await PaymentBatchService.preview_bank_response(db,batch.id,file)
    assert result['valid_rows']==int(expected_status) and result['invalid_rows']==int(not expected_status)
    cached=json.loads(cache.call_args.args[1])
    assert cached['invalid_rows']==int(not expected_status)
    if expected_status: assert cached['rows'][0]['amount_paise']==100
    else: assert result['errors'][0]['errorCode']=='INVALID_AMOUNT'


@pytest.mark.asyncio
@pytest.mark.parametrize('status,amount',[('PAID',101),('FAILED',100)])
async def test_record_results_rejects_actual_paid_amount(status,amount,monkeypatch):
    from app.services.payroll import payment_batch_service as mod
    batch=NS(id=uuid4(),company_id=uuid4(),status='SUBMITTED')
    item=NS(id=uuid4(),employee_id=uuid4(),amount_paise=100,status='PENDING',account_number='1',transaction_ref='REF',payment_reference=None)
    rows=Mock(); rows.scalars.return_value.all.return_value=[item]
    db=NS(execute=AsyncMock(return_value=rows),commit=AsyncMock())
    monkeypatch.setattr(PaymentBatchService,'get_batch',AsyncMock(return_value=batch))
    monkeypatch.setattr(mod,'_table_available',AsyncMock(return_value=False))
    with pytest.raises(HTTPException) as exc:
        await PaymentBatchService.record_payment_results(db,batch.id,[{'item_id':str(item.id),'status':status,'paid_amount_paise':amount}])
    assert exc.value.status_code==422 and item.status=='PENDING'
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_committed_integrity_failure_is_not_acknowledged(monkeypatch):
    import sys
    # Isolate the worker error-handling boundary; real service needs asyncpg.
    fake_service = NS(execute_run_calculation=AsyncMock(side_effect=HTTPException(409,'Committed postings do not reconcile')),
                      get_run=AsyncMock(return_value=NS(status='PROCESSED')))
    monkeypatch.setitem(sys.modules, 'app.services.payroll.run_service', NS(PayrollRunService=fake_service))
    @asynccontextmanager
    async def session_factory(): yield NS()
    monkeypatch.setattr(tasks,'_payroll_worker_session',session_factory)
    tracker=AsyncMock(); monkeypatch.setattr(tasks.PayrollJobTracker,'update_job',tracker)
    with pytest.raises(HTTPException): await tasks._async_process_payroll_run(str(uuid4()),'test',str(uuid4()))
    assert tracker.call_args.args[1]=='FAILED'
