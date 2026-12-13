-- Report delivery starts from the verified caller request. Publication only creates
-- preview jobs for opted-in demo channels, never a live report email job.
create or replace function sahay_twin.staff_queue(p_patient text,p_event text,p_reference text,p_revision bigint) returns void
language sql set search_path=pg_catalog as $$
    insert into sahay_twin.notification_jobs(patient_code,channel,event_type,reference,revision,idempotency_key)
    select p_patient,c.channel,p_event,p_reference,p_revision,
           p_revision||':'||p_patient||':'||c.channel||':'||p_event||':'||p_reference
    from sahay_twin.patient_channel_permissions c
    where c.patient_code=p_patient and c.purpose=p_event and c.revoked_at is null
      and (p_event<>'report_ready' or c.destination='demo:'||p_patient||':'||c.channel)
    on conflict (idempotency_key) do nothing;
$$;

update sahay_twin.notification_jobs j
set status='cancelled', updated_at=now()
where j.status='queued' and j.event_type='report_ready'
  and not exists (
      select 1 from sahay_twin.patient_channel_permissions c
      where c.patient_code=j.patient_code and c.channel=j.channel and c.purpose='report_ready'
        and c.destination='demo:'||j.patient_code||':'||j.channel and c.revoked_at is null
  );
