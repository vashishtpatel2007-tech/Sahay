-- Run only against an isolated Sahay demo database. All changes roll back.
begin;
do $$
declare
    tomorrow date := (now() at time zone 'Asia/Kolkata')::date + 1;
    initial_hold uuid;
    previous_ref text;
    pending_hold uuid;
    mail_job uuid;
    report_job uuid;
    staged_edit uuid;
    snapshot text;
    expected_count integer;
    reset_id uuid := gen_random_uuid();
    retry jsonb;
    new_ref text;
begin
    insert into sahay_twin.staff_access(digest,actor)
    values(md5(reset_id::text)||md5('staff-'||reset_id),'QA appointment reset');
    insert into sahay_twin.slots(code,doctor_code,starts_at,ends_at)
    select code,'DR-101',starts_at,starts_at+interval '20 min'
    from (values
        ('QA-RESET-1',(tomorrow+time '20:00') at time zone 'Asia/Kolkata'),
        ('QA-RESET-2',(tomorrow+time '20:20') at time zone 'Asia/Kolkata'),
        ('QA-RESET-3',(tomorrow+time '20:40') at time zone 'Asia/Kolkata')
    ) as fixtures(code,starts_at);
    initial_hold := (public.sahay_twin_voice_hold('QA-RESET-1',gen_random_uuid())->>'hold_id')::uuid;
    previous_ref := public.sahay_twin_voice_confirm(initial_hold,'PT-1001')->>'appointment_code';
    pending_hold := (public.sahay_twin_voice_hold('QA-RESET-2',gen_random_uuid())->>'hold_id')::uuid;
    insert into sahay_twin.notification_jobs(patient_code,channel,event_type,reference,idempotency_key)
    values('PT-1001','email','appointment_confirmation',previous_ref,'qa-reset-email-'||reset_id)
    returning id into mail_job;
    insert into sahay_twin.notification_jobs(patient_code,channel,event_type,reference,idempotency_key)
    values('PT-1001','email','report_ready','QA-REPORT','qa-reset-report-'||reset_id)
    returning id into report_job;
    insert into sahay_twin.draft_changes(entity,target,base_version,before_values,patch,actor)
    values('appointment',previous_ref,1,'{}','{"action":"cancel"}','QA appointment reset')
    returning id into staged_edit;

    begin
        perform public.sahay_twin_staff_clear_appointments('unknown staff');
        raise exception 'unauthenticated reset preview succeeded';
    exception when insufficient_privilege then null;
    end;
    begin
        perform public.sahay_twin_staff_clear_appointments('QA appointment reset',reset_id,repeat('0',32));
        raise exception 'stale preview cleared an appointment';
    exception when serialization_failure then null;
    end;

    retry := public.sahay_twin_staff_clear_appointments('QA appointment reset');
    snapshot := retry->>'snapshot';
    expected_count := (retry->>'count')::integer;
    assert expected_count > 0 and exists(select 1 from sahay_twin.appointments where code=previous_ref);
    update sahay_twin.notification_jobs set status='processing' where id=mail_job;
    begin
        perform public.sahay_twin_staff_clear_appointments('QA appointment reset',reset_id,snapshot);
        raise exception 'reset ran while an appointment email was in flight';
    exception when lock_not_available then null;
    end;
    update sahay_twin.notification_jobs set status='queued' where id=mail_job;
    retry := public.sahay_twin_staff_clear_appointments('QA appointment reset',reset_id,snapshot);
    assert (retry->>'deleted_count')::integer=expected_count;
    assert not exists(select 1 from sahay_twin.appointments);
    assert not exists(select 1 from sahay_twin.voice_holds);
    assert (select status from sahay_twin.notification_jobs where id=mail_job)='cancelled';
    assert (select status from sahay_twin.notification_jobs where id=report_job)='queued';
    assert (select discarded_at from sahay_twin.draft_changes where id=staged_edit) is not null;
    assert public.sahay_twin_supervisor_snapshot(tomorrow)->'visits'='[]'::jsonb;

    begin
        perform public.sahay_twin_voice_confirm(initial_hold,'PT-1001');
        raise exception 'a removed appointment was confirmed from an old receipt';
    exception when unique_violation then
        assert sqlerrm='hold_expired';
    end;
    begin
        perform public.sahay_twin_voice_confirm(pending_hold,'PT-1001');
        raise exception 'an old hold still booked after reset';
    exception when unique_violation then
        assert sqlerrm='hold_expired';
    end;

    new_ref := public.sahay_twin_visit_action('PT-1001',gen_random_uuid(),'book',true,'QA-RESET-1')->>'appointment_code';
    assert public.sahay_twin_staff_clear_appointments('QA appointment reset',reset_id,snapshot)=retry;
    assert (select count(*) from sahay_twin.appointments)=1;
    begin
        perform public.sahay_twin_visit_action('PT-1002',gen_random_uuid(),'book',true,'QA-RESET-1');
        raise exception 'slot double-booked';
    exception when unique_violation then
        assert sqlerrm='slot_unavailable';
    end;
    perform public.sahay_twin_visit_action('PT-1002',gen_random_uuid(),'book',true,'QA-RESET-2');
    begin
        perform public.sahay_twin_voice_change('PT-1001',new_ref,'reschedule',gen_random_uuid(),'QA-RESET-2');
        raise exception 'move allowed an occupied destination';
    exception when unique_violation then
        assert sqlerrm='slot_unavailable';
    end;
    assert (select slot_code from sahay_twin.appointments where code=new_ref)='QA-RESET-1';
    assert (public.sahay_twin_voice_change('PT-1001',new_ref,'reschedule',gen_random_uuid(),'QA-RESET-3')->>'slot_code')='QA-RESET-3';
    assert (public.sahay_twin_voice_change('PT-1001',new_ref,'reschedule',gen_random_uuid(),'QA-RESET-1')->>'slot_code')='QA-RESET-1';
end $$;
rollback;
select 'Sahay appointment reset and slot checks passed' as result;
