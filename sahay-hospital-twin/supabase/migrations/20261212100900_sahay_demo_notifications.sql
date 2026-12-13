create table sahay_twin.notification_previews (
    job_id uuid primary key references sahay_twin.notification_jobs(id),
    content text not null,
    created_at timestamptz not null default now()
);
alter table sahay_twin.notification_previews enable row level security;
revoke all on sahay_twin.notification_previews from public, anon, authenticated, service_role;

create function public.sahay_twin_staff_demo_notifications(p_operation text,p_body jsonb,p_actor text) returns jsonb
language plpgsql security definer set search_path=pg_catalog as $$
declare patient text:=p_body->>'patient_code'; medium text:=p_body->>'channel';
        enabled boolean; jobs jsonb; processed jsonb;
begin
    if p_actor is null or not exists (select 1 from sahay_twin.staff_access where actor=p_actor and active)
    then raise exception using message='verification_required'; end if;

    if p_operation='demo_preferences' then
        enabled:=exists(select 1 from sahay_twin.patients p where p.code=patient and p.household_ref like 'DEMO-HOUSEHOLD-%');
        return jsonb_build_object('eligible',enabled,'channels',coalesce((
          select jsonb_agg(distinct c.channel) from sahay_twin.patient_channel_permissions c
          where c.patient_code=patient and enabled and c.destination='demo:'||patient||':'||c.channel and c.revoked_at is null
        ),'[]'));
    elsif p_operation='demo_preference' then
        if medium is null or medium not in ('email','whatsapp','sms','voice_outbound','calendar')
           or jsonb_typeof(p_body->'enabled') is distinct from 'boolean'
           or not exists(select 1 from sahay_twin.patients p where p.code=patient and p.household_ref like 'DEMO-HOUSEHOLD-%')
        then raise exception using message='invalid_staff_change'; end if;
        enabled:=(p_body->>'enabled')::boolean;
        if enabled then
            insert into sahay_twin.patient_channel_permissions as current_permission
              (patient_code,channel,purpose,destination,verified_at,granted_at)
            select patient,medium,purpose,'demo:'||patient||':'||medium,now(),now()
              from unnest(case when medium='calendar' then array['appointment_changed']
                              else array['appointment_changed','report_ready'] end) purpose
            on conflict (patient_code,channel,purpose) do update
            set granted_at=now(),revoked_at=null where current_permission.destination=excluded.destination
              and current_permission.revoked_at is not null;
        else
            update sahay_twin.patient_channel_permissions set revoked_at=now()
              where patient_code=patient and channel=medium and destination='demo:'||patient||':'||medium and revoked_at is null;
            update sahay_twin.notification_jobs j set status='cancelled',updated_at=now()
              where j.patient_code=patient and j.channel=medium and j.status='queued'
                and exists(select 1 from sahay_twin.patient_channel_permissions c where c.patient_code=patient
                  and c.channel=medium and c.purpose=j.event_type and c.destination='demo:'||patient||':'||medium);
        end if;
        insert into sahay_twin.staff_audit(actor,action,entity,target)
          values(p_actor,case when enabled then 'enable_demo_' else 'disable_demo_' end||medium,'patient',patient);
        return public.sahay_twin_staff_demo_notifications('demo_preferences',p_body,p_actor);
    elsif p_operation='demo_previews' then
        select coalesce(jsonb_agg(to_jsonb(rows) order by rows.scheduled_for desc),'[]') into jobs from (
          select j.id,j.patient_code,j.event_type,j.channel,j.reference,j.status,j.scheduled_for,p.content
          from sahay_twin.notification_jobs j left join sahay_twin.notification_previews p on p.job_id=j.id
          order by j.scheduled_for desc limit 60
        ) rows;
        return jsonb_build_object('jobs',jobs);
    elsif p_operation='run_demo_previews' then
        with due as (
            select j.id, case
                when exists(select 1 from sahay_twin.notification_jobs newer where newer.patient_code=j.patient_code
                  and newer.event_type=j.event_type and newer.reference=j.reference and newer.channel=j.channel
                  and newer.revision>j.revision and newer.status<>'cancelled') then null
                when j.event_type='report_ready' then 'A document is available. Contact hospital reception for secure access.'
                when a.status='cancelled' then 'Your appointment was cancelled. Contact reception if you need another time.'
                when a.status='booked' and s.starts_at>now() then
                    'Your appointment with '||d.display_name||' is on '||
                    to_char(s.starts_at at time zone 'Asia/Kolkata','FMDD Month YYYY "at" HH12:MI AM')||' IST.'
                else null end as content
            from sahay_twin.notification_jobs j
            join sahay_twin.patient_channel_permissions c on c.patient_code=j.patient_code and c.channel=j.channel
              and c.purpose=j.event_type and c.destination='demo:'||j.patient_code||':'||j.channel and c.revoked_at is null
            left join sahay_twin.appointments a on j.event_type='appointment_changed' and a.code=j.reference
            left join sahay_twin.doctors d on d.code=a.doctor_code
            left join sahay_twin.slots s on s.code=a.slot_code
            where j.status='queued' and j.scheduled_for<=now()
              and (j.event_type<>'report_ready' or exists(select 1 from sahay_twin.reports r
                  where r.code=j.reference and r.status='released'))
            order by j.scheduled_for,j.id limit 25 for update of j skip locked
        ), updated as (
            update sahay_twin.notification_jobs j set
              status=case when due.content is null then 'cancelled' else 'preview' end,updated_at=now()
              from due where j.id=due.id returning j.id,due.content
        ), previews as (
            insert into sahay_twin.notification_previews(job_id,content)
              select id,content from updated where content is not null returning job_id
        ) select coalesce(jsonb_agg(job_id),'[]') into processed from previews;
        return jsonb_build_object('processed',processed);
    end if;
    raise exception using message='invalid_staff_change';
end $$;

revoke all on function public.sahay_twin_staff_demo_notifications(text,jsonb,text) from public, anon, authenticated;
grant execute on function public.sahay_twin_staff_demo_notifications(text,jsonb,text) to service_role;
