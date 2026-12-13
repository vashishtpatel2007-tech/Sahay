create table sahay_twin.demo_appointment_email (
    patient_code text primary key references sahay_twin.patients(code),
    destination text not null,
    granted_at timestamptz not null default now()
);
alter table sahay_twin.demo_appointment_email enable row level security;
revoke all on sahay_twin.demo_appointment_email from public,anon,authenticated,service_role;

alter table sahay_twin.notification_jobs add column appointment_version integer;

create function sahay_twin.queue_demo_appointment_email() returns trigger
language plpgsql set search_path=pg_catalog as $$
declare starts timestamptz;
begin
    if tg_op='UPDATE' then
        if new.slot_code=old.slot_code and new.status=old.status then return new; end if;
        update sahay_twin.notification_jobs set status='cancelled',updated_at=now()
        where reference=new.code and appointment_version is not null and status='queued';
    end if;
    if new.status<>'booked' or not exists (
        select 1 from sahay_twin.demo_appointment_email m join sahay_twin.patients p on p.code=m.patient_code
        where m.patient_code=new.patient_code and p.household_ref like 'DEMO-HOUSEHOLD-%' and p.email=m.destination
    ) then return new; end if;
    select starts_at into starts from sahay_twin.slots where code=new.slot_code;
    insert into sahay_twin.notification_jobs(patient_code,channel,event_type,reference,appointment_version,idempotency_key,scheduled_for)
    select new.patient_code,'email',event,new.code,new.version,
           'appointment-email:'||new.code||':'||new.version||':'||event,due
    from (values ('appointment_confirmation',now()),
                 ('appointment_reminder',least(now()+interval '60 seconds',starts-interval '1 minute'))) v(event,due)
    where starts>now() and due>=now()
    on conflict (idempotency_key) do nothing;
    return new;
end $$;
revoke all on function sahay_twin.queue_demo_appointment_email() from public,anon,authenticated;
create trigger queue_demo_appointment_email after insert or update on sahay_twin.appointments
for each row execute function sahay_twin.queue_demo_appointment_email();

create function public.sahay_twin_staff_appointment_email(p_operation text,p_body jsonb,p_actor text) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare patient text:=p_body->>'patient_code'; address text; eligible boolean; job jsonb;
begin
    if not exists(select 1 from sahay_twin.staff_access where actor=p_actor and active) then
        raise exception using message='verification_required';
    end if;
    if p_operation in ('appointment_email','update_appointment_email') then
        select p.email,p.household_ref like 'DEMO-HOUSEHOLD-%' into address,eligible
        from sahay_twin.patients p where p.code=patient for update;
        if not found then raise exception using message='invalid_staff_change'; end if;
        if p_operation='update_appointment_email' then
            if not eligible or jsonb_typeof(p_body->'enabled') is distinct from 'boolean' then
                raise exception using message='invalid_staff_change';
            end if;
            if (p_body->>'enabled')::boolean then
                if p_body->>'verified' is distinct from 'true' or address is null
                  or not sahay_twin.report_email_allowed(patient,address) then
                    raise exception using message='verification_required';
                end if;
                insert into sahay_twin.demo_appointment_email(patient_code,destination) values(patient,address)
                on conflict (patient_code) do update set destination=excluded.destination,granted_at=now();
            else
                delete from sahay_twin.demo_appointment_email where patient_code=patient;
                update sahay_twin.notification_jobs set status='cancelled',updated_at=now()
                where patient_code=patient and appointment_version is not null and status='queued';
            end if;
            insert into sahay_twin.staff_audit(actor,action,entity,target)
            values(p_actor,case when (p_body->>'enabled')::boolean then 'enable_demo_appointment_email'
                               else 'disable_demo_appointment_email' end,'patient',patient);
        end if;
        return jsonb_build_object('eligible',eligible,'verified',address is not null and sahay_twin.report_email_allowed(patient,address),
            'enabled',exists(select 1 from sahay_twin.demo_appointment_email m where m.patient_code=patient and m.destination=address));
    elsif p_operation='claim_appointment_email' then
        -- An interrupted send may have reached Gmail. Preserve it for review instead of replaying it.
        update sahay_twin.notification_jobs set status='failed',last_error='delivery_unconfirmed',updated_at=now()
        where appointment_version is not null and status='processing' and updated_at<now()-interval '2 minutes';
        update sahay_twin.notification_jobs j set status='cancelled',updated_at=now()
        where j.appointment_version is not null and j.status='queued' and j.scheduled_for<=now()
          and not exists (
            select 1 from sahay_twin.appointments a join sahay_twin.slots s on s.code=a.slot_code
            join sahay_twin.patients p on p.code=a.patient_code
            join sahay_twin.demo_appointment_email m on m.patient_code=p.code and m.destination=p.email
            where a.code=j.reference and a.version=j.appointment_version and a.status='booked' and s.starts_at>now()
              and p.household_ref like 'DEMO-HOUSEHOLD-%' and sahay_twin.report_email_allowed(p.code,p.email)
          );
        with due as (
            select j.id,j.event_type,j.reference,p.email,s.starts_at,d.display_name as doctor,
                   dep.name as department
            from sahay_twin.notification_jobs j join sahay_twin.appointments a on a.code=j.reference and a.version=j.appointment_version
            join sahay_twin.slots s on s.code=a.slot_code join sahay_twin.doctors d on d.code=a.doctor_code
            join sahay_twin.departments dep on dep.code=d.department_code
            join sahay_twin.patients p on p.code=j.patient_code and a.patient_code=p.code
            join sahay_twin.demo_appointment_email m on m.patient_code=p.code and m.destination=p.email
            where j.status='queued' and j.scheduled_for<=now() and a.status='booked' and s.starts_at>now()
              and p.household_ref like 'DEMO-HOUSEHOLD-%' and sahay_twin.report_email_allowed(p.code,p.email)
            order by j.scheduled_for,j.id limit 1 for update of j skip locked
        )
        update sahay_twin.notification_jobs j set status='processing',attempt_count=attempt_count+1,updated_at=now()
        from due where j.id=due.id returning to_jsonb(due) into job;
        return job;
    elsif p_operation='finish_appointment_email' then
        if coalesce(p_body->>'state','') not in ('accepted','rejected','unconfirmed') then
            raise exception using message='invalid_staff_change';
        end if;
        update sahay_twin.notification_jobs
        set status=case when p_body->>'state'='accepted' then 'sent' else 'failed' end,
            provider_ref=case when p_body->>'state'='accepted' then left(p_body->>'receipt',160) end,
            last_error=case when p_body->>'state'<>'accepted' then 'delivery_'||(p_body->>'state') end,updated_at=now()
        where id=(p_body->>'id')::uuid and status='processing' and appointment_version is not null;
        return jsonb_build_object('recorded',found);
    end if;
    raise exception using message='invalid_staff_change';
end $$;

revoke all on function public.sahay_twin_staff_appointment_email(text,jsonb,text) from public,anon,authenticated;
grant execute on function public.sahay_twin_staff_appointment_email(text,jsonb,text) to service_role;
