create function public.sahay_twin_voice_upcoming_appointments(p_patient text) returns jsonb
language sql stable security definer set search_path=pg_catalog as $$
    select coalesce(jsonb_agg(to_jsonb(v) order by v.starts_at,v.appointment_code),'[]')
    from (
        select a.code as appointment_code,a.slot_code,a.status,a.visit_kind,d.display_name as doctor,s.starts_at
        from sahay_twin.appointments a join sahay_twin.slots s on s.code=a.slot_code
        join sahay_twin.doctors d on d.code=a.doctor_code
        where a.patient_code=p_patient and a.status='booked' and s.starts_at>now()
        order by s.starts_at,a.code limit 50
    ) v;
$$;

create function public.sahay_twin_voice_resend_confirmation(p_patient text,p_appointment text,p_request uuid) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare booking sahay_twin.appointments;
        job sahay_twin.notification_jobs;
        request_key text;
begin
    select a.* into booking from sahay_twin.appointments a join sahay_twin.slots s on s.code=a.slot_code
    where a.patient_code=p_patient and a.code=p_appointment and a.status='booked' and s.starts_at>now()
    for update of a;
    if not found then raise exception using message='appointment_not_found'; end if;
    if not exists (
        select 1 from sahay_twin.demo_appointment_email m join sahay_twin.patients p on p.code=m.patient_code
        where p.code=p_patient and m.destination=p.email and p.household_ref like 'DEMO-HOUSEHOLD-%'
            and sahay_twin.report_email_allowed(p.code,p.email)
    ) then return jsonb_build_object('status','unavailable'); end if;
    request_key:='appointment-email-resend:'||booking.code||':'||booking.version||':'||p_request::text;
    select j.* into job from sahay_twin.notification_jobs j
    where j.patient_code=p_patient and j.reference=booking.code and j.appointment_version=booking.version
       and j.event_type='appointment_confirmation_resend'
       and (j.idempotency_key=request_key or j.status in ('queued','processing')
            or (j.updated_at>now()-interval '60 seconds' and j.status='sent'))
    order by (j.idempotency_key=request_key) desc,j.updated_at desc limit 1;
    if found then
        return jsonb_build_object('status',case when job.status='sent' then 'already_sent'
            when job.status in ('queued','processing') then 'queued' else 'unavailable' end);
    end if;
    insert into sahay_twin.notification_jobs(patient_code,channel,event_type,reference,appointment_version,idempotency_key)
    values(p_patient,'email','appointment_confirmation_resend',booking.code,booking.version,request_key);
    return jsonb_build_object('status','queued');
end $$;

revoke all on function public.sahay_twin_voice_upcoming_appointments(text),
    public.sahay_twin_voice_resend_confirmation(text,text,uuid) from public, anon, authenticated;
grant execute on function public.sahay_twin_voice_upcoming_appointments(text),
    public.sahay_twin_voice_resend_confirmation(text,text,uuid) to service_role;

create function public.sahay_twin_staff_book_follow_up(p_patient text,p_slot text,p_kind text,p_request uuid,p_actor text)
returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare booking jsonb; saved_kind text;
begin
    if not exists(select 1 from sahay_twin.staff_access where actor=p_actor and active) then
        raise exception using message='verification_required';
    end if;
    if p_kind is null or p_kind not in ('follow_up','dressing_follow_up') then
        raise exception using message='invalid_staff_change';
    end if;
    if not exists(select 1 from sahay_twin.actions where request_id=p_request and receipt is not null) then
        perform 1 from sahay_twin.slots where code=p_slot and is_open and starts_at>now() for update;
        if not found then raise exception using message='slot_unavailable'; end if;
    end if;
    booking:=public.sahay_twin_visit_action(p_patient,p_request,'book',true,p_slot=>p_slot);
    update sahay_twin.appointments set visit_kind=p_kind
    where code=booking->>'appointment_code' and visit_kind is null returning visit_kind into saved_kind;
    if found then
        insert into sahay_twin.staff_audit(actor,action,entity,target)
        values(p_actor,'book_follow_up','appointment',booking->>'appointment_code');
    else
        select visit_kind into saved_kind from sahay_twin.appointments where code=booking->>'appointment_code';
        if saved_kind is distinct from p_kind then raise exception using message='feed_conflict'; end if;
    end if;
    return booking||jsonb_build_object('visit_kind',saved_kind);
end $$;

revoke all on function public.sahay_twin_staff_book_follow_up(text,text,text,uuid,text) from public,anon,authenticated;
grant execute on function public.sahay_twin_staff_book_follow_up(text,text,text,uuid,text) to service_role;
