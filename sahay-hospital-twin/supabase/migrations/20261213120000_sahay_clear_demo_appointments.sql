create table sahay_twin.appointment_resets (
    request_id uuid primary key,
    actor text not null,
    snapshot text not null,
    deleted_count integer not null,
    cleared_at timestamptz not null default now()
);

alter table sahay_twin.appointment_resets enable row level security;
revoke all on sahay_twin.appointment_resets from public, anon, authenticated, service_role;

create function public.sahay_twin_staff_clear_appointments(
    p_actor text, p_request uuid default null, p_snapshot text default null
) returns jsonb
language plpgsql security definer set search_path=pg_catalog
as $$
declare
    prior sahay_twin.appointment_resets%rowtype;
    current_snapshot text;
    appointment_count integer;
begin
    if not exists (select 1 from sahay_twin.staff_access where actor=p_actor and active)
       or (select array_agg(name order by code) from sahay_twin.hospital)
          is distinct from array['Sahay Demo Hospital']::text[] then
        raise exception using errcode='42501', message='verification_required';
    end if;

    if p_request is not null then
        -- A reset must never overlap a hold, booking, move, or notification claim.
        -- NOWAIT gives the supervisor a retry instead of interrupting active transactions.
        lock table sahay_twin.slots, sahay_twin.appointments, sahay_twin.voice_holds,
            sahay_twin.draft_changes, sahay_twin.notification_jobs in exclusive mode nowait;

        select * into prior from sahay_twin.appointment_resets where request_id=p_request;
        if found then
            if prior.actor is distinct from p_actor or prior.snapshot is distinct from p_snapshot then
                raise exception using errcode='22023', message='request_key_conflict';
            end if;
            return jsonb_build_object('deleted_count', prior.deleted_count);
        end if;
    end if;

    select count(*), md5(coalesce(string_agg(code || ':' || version, ',' order by code), ''))
      into appointment_count, current_snapshot
      from sahay_twin.appointments;

    if p_request is null and p_snapshot is null then
        return jsonb_build_object('count', appointment_count, 'snapshot', current_snapshot);
    end if;
    if p_request is null or p_snapshot is distinct from current_snapshot then
        raise exception using errcode='40001', message='appointment_reset_stale';
    end if;

    if appointment_count > 0 then
        -- A worker can have claimed a message just before the transaction acquired the lock.
        if exists (
            select 1 from sahay_twin.notification_jobs j
            join sahay_twin.appointments a on a.code=j.reference
            where j.status='processing'
        ) then
            raise exception using errcode='55P03', message='appointment_reset_busy';
        end if;

        update sahay_twin.notification_jobs j
           set status='cancelled', updated_at=now()
         where j.status in ('queued','preview')
           and exists (select 1 from sahay_twin.appointments a where a.code=j.reference);
        update sahay_twin.draft_changes
           set discarded_at=now()
         where entity in ('appointment','swap') and revision is null and discarded_at is null;
        delete from sahay_twin.voice_holds;
        delete from sahay_twin.appointments;
        insert into sahay_twin.staff_audit(actor,action,entity,target)
        values(p_actor,'clear_appointments','appointment',p_request::text);
    end if;

    insert into sahay_twin.appointment_resets(request_id,actor,snapshot,deleted_count)
    values(p_request,p_actor,current_snapshot,appointment_count);
    return jsonb_build_object('deleted_count', appointment_count);
exception when lock_not_available then
    raise exception using errcode='55P03', message='appointment_reset_busy';
end
$$;

revoke all on function public.sahay_twin_staff_clear_appointments(text,uuid,text)
    from public, anon, authenticated, service_role;
grant execute on function public.sahay_twin_staff_clear_appointments(text,uuid,text)
    to service_role;

-- Keep the existing idempotency receipt for audit. A late retry of an old
-- confirmation must not claim a deleted booking still exists.
create or replace function public.sahay_twin_voice_confirm(p_hold uuid, p_patient text)
returns jsonb
language plpgsql security definer set search_path=pg_catalog
as $$
declare
    selected_slot text;
    held sahay_twin.voice_holds;
    previous sahay_twin.actions;
begin
    select slot_code into selected_slot from sahay_twin.voice_holds where hold_id=p_hold;
    if selected_slot is not null then
        perform 1 from sahay_twin.slots where code=selected_slot for update;
    end if;
    select * into previous from sahay_twin.actions where request_id=p_hold;
    if previous.receipt is not null then
        if previous.patient_code <> p_patient or previous.request->>'action' <> 'book' then
            raise exception using errcode='42501', message='verification_required';
        end if;
        perform 1 from sahay_twin.appointments
         where code=previous.receipt->>'appointment_code' and patient_code=p_patient and status <> 'cancelled'
         for key share;
        if not found then
            raise exception using errcode='23505', message='hold_expired';
        end if;
        return previous.receipt;
    end if;
    select * into held from sahay_twin.voice_holds
     where hold_id=p_hold and expires_at>clock_timestamp();
    if not found then
        raise exception using errcode='23505', message='hold_expired';
    end if;
    delete from sahay_twin.voice_holds where hold_id=p_hold;
    return public.sahay_twin_visit_action(p_patient,p_hold,'book',true,p_slot=>held.slot_code);
end
$$;
