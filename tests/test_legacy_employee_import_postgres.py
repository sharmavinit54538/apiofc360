"""Coverage of the actual two-pass employee legacy import, not ORM-only inserts."""
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.company import LegalEntity, Branch
from app.models.department import Department
from app.models.employee import Employee
from app.services.data_migration_service import DataMigrationService
from test_financial_registry_postgres import registry_session
from test_payroll_lock_arrears_ot_parallel import _seed_net_edge_run


@pytest.mark.asyncio
async def test_bulk_employee_import_mapped_fields_and_optional_defaults(registry_session):
    db = registry_session
    company, _, _, run = await _seed_net_edge_run(db, gross_paise=100000)
    cid, actor = company.id, run.created_by
    key = uuid4().hex[:8]
    entity = LegalEntity(id=uuid4(), company_id=cid, code='E'+key, name='Import entity')
    branch = Branch(id=uuid4(), company_id=cid, legal_entity_id=entity.id, code='B'+key, name='Import branch')
    dept = Department(id=uuid4(), company_id=cid, branch_id=branch.id, department_code='D'+key,
                      department_name='Import department '+key, location='Jaipur')
    db.add(entity); await db.flush()
    db.add(branch); await db.flush()
    db.add(dept); await db.commit()
    manager_code = 'M'+key
    staff_code = 'S'*12+key  # actual 20-character field boundary
    email = f'{key}-staff@example.test'
    common = dict(branch_code=branch.code, department_code=dept.department_code,
                  department=dept.department_name)
    rows = [dict(**common, employee_id=staff_code, first_name='F'*100, last_name='L'*100,
                 personal_email=email.upper(), company_email=f'{key}@example.test', phone='123456789012345',
                 designation='D'*100, joining_date='2025-01-31', employment_type='full_time',
                 employment_status='confirmed', status='active', work_location='W'*100,
                 reporting_manager_code=manager_code),
            dict(**common, employee_id=manager_code, first_name='Manager', personal_email=f'{key}-mgr@example.test',
                 phone='1234567890', joining_date='2024-01-01'),
            dict(employee_id='N'+key, first_name='Optional', personal_email=f'{key}-null@example.test',
                 phone='1234567891', joining_date='2024-02-29', branch_id=None, legal_entity_id=None,
                 department_id=None, work_location=None)]
    svc=DataMigrationService(db)
    batch=await svc.validate_payload(company_id=cid, migration_type='EMPLOYEES', rows=rows, actor_id=actor)
    assert batch.status=='VALIDATED', batch.validation_errors_json
    bid=batch.id
    assert (await svc.commit_batch(bid,company_id=cid)).status=='COMMITTED'
    assert (await svc.commit_batch(bid,company_id=cid)).status=='COMMITTED'
    employees=(await db.scalars(select(Employee).where(Employee.company_id==cid, Employee.employee_id.in_([r['employee_id'] for r in rows])))).all()
    assert len(employees)==3
    by_code={e.employee_id:e for e in employees}
    staff, manager, optional=by_code[staff_code], by_code[manager_code], by_code['N'+key]
    expected=dict(employee_id=staff_code,first_name='F'*100,last_name='L'*100,personal_email=email,
                  company_email=f'{key}@example.test',phone='123456789012345',department=dept.department_name,
                  designation='D'*100,joining_date=date(2025,1,31),employment_type='FULL_TIME',
                  employment_status='CONFIRMED',status='ACTIVE',role='employee',branch_id=branch.id,
                  legal_entity_id=entity.id,department_id=dept.id,branch=branch.code,work_location='W'*100,
                  reporting_manager_id=manager.id,company_id=cid,created_by=actor)
    for field,value in expected.items(): assert getattr(staff,field)==value, field
    for field in ('branch_id','legal_entity_id','department_id','branch','work_location','reporting_manager_id'):
        assert getattr(optional,field) is None, field
    assert optional.last_name=='Employee' and optional.designation=='Staff' and optional.department=='General'
    assert optional.company_email==optional.personal_email and optional.employment_status=='PROBATION'
    assert optional.role=='employee' and optional.status=='ACTIVE' and optional.employment_type=='FULL_TIME'
    assert optional.joining_date==date(2024,2,29)


@pytest.mark.asyncio
async def test_employee_bulk_invalid_tenant_and_duplicate_are_not_written(registry_session):
    db=registry_session
    company, _, _, run=await _seed_net_edge_run(db,gross_paise=100000)
    key=uuid4().hex[:8]
    row=dict(employee_id='X'+key,first_name='Invalid',personal_email=f'{key}@example.test',phone='1234567890',joining_date='2025-01-01',branch_id=str(uuid4()))
    svc=DataMigrationService(db)
    batch=await svc.validate_payload(company_id=company.id,migration_type='EMPLOYEES',rows=[row,row],actor_id=run.created_by)
    assert batch.status=='VALIDATION_FAILED' and batch.validation_errors_json
    with pytest.raises(ValueError): await svc.commit_batch(batch.id,company_id=company.id)
    assert await db.scalar(select(Employee.id).where(Employee.company_id==company.id,Employee.employee_id==row['employee_id'])) is None
