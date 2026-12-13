create or replace function public.sahay_twin_staff_patient_journey(p_operation text,p_body jsonb,p_actor text) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare patient text:=p_body->>'patient_code';
        entry_id uuid;
        base_version integer;
        entry sahay_twin.patient_journey_entries;
        today date:=(now() at time zone 'Asia/Kolkata')::date;
begin
    if not exists(select 1 from sahay_twin.staff_access where actor=p_actor and active) then
        raise exception using message='verification_required';
    end if;
    if not exists(select 1 from sahay_twin.patients where code=patient) then
        raise exception using message='invalid_staff_change';
    end if;
    if p_operation='patient_journey_save' then
        entry_id:=(p_body->>'id')::uuid;
        base_version:=(p_body->>'version')::integer;
        if entry_id is null or base_version is null or base_version<0
            or (p_body->>'occurred_on')::date > today
            or (p_body->>'occurred_on')::date < date '1900-01-01' then
            raise exception using message='invalid_staff_change';
        end if;
        if base_version=0 then
            insert into sahay_twin.patient_journey_entries(id,patient_code,kind,title,description,status,occurred_on)
            values(entry_id,patient,p_body->>'kind',btrim(p_body->>'title'),btrim(p_body->>'description'),
                   p_body->>'status',(p_body->>'occurred_on')::date)
            on conflict (id) do nothing returning * into entry;
            if not found then
                select * into entry from sahay_twin.patient_journey_entries where id=entry_id and patient_code=patient
                  and version=1 and kind=p_body->>'kind' and title=btrim(p_body->>'title')
                  and description=btrim(p_body->>'description') and status is not distinct from p_body->>'status'
                  and occurred_on=(p_body->>'occurred_on')::date;
                if not found then raise exception using message='feed_conflict'; end if;
                return to_jsonb(entry);
            end if;
        else
            update sahay_twin.patient_journey_entries
            set title=btrim(p_body->>'title'),description=btrim(p_body->>'description'),status=p_body->>'status',
                occurred_on=(p_body->>'occurred_on')::date,version=version+1
            where id=entry_id and patient_code=patient and version=base_version and kind=p_body->>'kind'
            returning * into entry;
            if not found then raise exception using message='feed_conflict'; end if;
        end if;
        insert into sahay_twin.staff_audit(actor,action,entity,target)
        values(p_actor,case when base_version=0 then 'add_journey_entry' else 'edit_journey_entry' end,'patient',patient);
        return to_jsonb(entry);
    end if;
    if p_operation<>'patient_journey' then raise exception using message='invalid_staff_change'; end if;
    return jsonb_build_object(
        'entries',coalesce((select jsonb_agg(to_jsonb(n) order by n.occurred_on desc,n.created_at desc) from (
            select * from sahay_twin.patient_journey_entries where patient_code=patient
            order by (kind in ('condition','care_task') and status='open') desc,occurred_on desc,created_at desc limit 100
        ) n),'[]'),
        'visits',coalesce((select jsonb_agg(to_jsonb(v) order by v.starts_at,v.code) from (
            select a.code,a.status,a.visit_kind,s.starts_at,d.display_name as doctor,dp.name as department
            from sahay_twin.appointments a join sahay_twin.slots s on s.code=a.slot_code
            join sahay_twin.doctors d on d.code=a.doctor_code join sahay_twin.departments dp on dp.code=d.department_code
            where a.patient_code=patient
            order by (a.status='booked' and s.starts_at>=now()) desc,abs(extract(epoch from (s.starts_at-now()))),a.code limit 30
        ) v),'[]'),
        'report_requests',coalesce((select jsonb_agg(to_jsonb(r) order by r.requested_at desc) from (
            select reference,category,requested_at,reviewed_at from sahay_twin.report_requests
            where patient_code=patient order by (reviewed_at is null) desc,requested_at desc limit 20
        ) r),'[]'),
        'actions',coalesce((select jsonb_agg(to_jsonb(a) order by a.created_at desc) from (
            select * from (
                select t.created_at,t.request->>'action' as action,t.receipt->>'appointment_code' as reference,
                       t.receipt->>'starts_at' as starts_at,t.receipt->>'doctor' as doctor,
                       case when exists(select 1 from sahay_twin.staff_audit audit
                           where audit.target=t.receipt->>'appointment_code' and audit.action='book_follow_up'
                             and audit.occurred_at=t.created_at) then 'dashboard' else null end as source
                from sahay_twin.actions t where t.patient_code=patient and t.receipt is not null
                union all
                select rev.published_at,
                       case when d.entity='swap' or d.patch->>'action'='move' then 'reschedule'
                            else d.patch->>'action' end,
                       v.code,null,null,'dashboard'
                from sahay_twin.draft_changes d
                join sahay_twin.publication_revisions rev on rev.revision=d.revision
                join sahay_twin.appointments v on v.patient_code=patient and
                    (v.code=d.target or (d.entity='swap' and v.code=d.patch->>'other'))
                where d.entity in ('appointment','swap')
            ) activity order by created_at desc limit 20
        ) a),'[]')
    );
end $$;
