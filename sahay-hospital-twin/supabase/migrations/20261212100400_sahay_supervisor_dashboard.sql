-- Operational summaries only. Audio and transcripts never enter these tables.
create table sahay_twin.supervisor_calls (
    call_id text primary key check (call_id ~ '^[A-Za-z0-9_-]{1,80}$'),
    revision integer not null check (revision > 0),
    phase text not null check (phase in ('incoming','listening','thinking','ai_speaking','waiting_for_staff','staff_connected','ended')),
    priority integer not null check (priority between 0 and 2),
    intent text not null check (intent ~ '^[a-z_]{1,40}$'),
    summary_code text not null check (summary_code ~ '^[a-z_]{1,60}$'),
    started_at timestamptz not null,
    updated_at timestamptz not null,
    ended_at timestamptz,
    acknowledged boolean not null,
    check ((phase='ended')=(ended_at is not null))
);
create index on sahay_twin.supervisor_calls(started_at desc);
create table sahay_twin.on_call_roster (
    department_code text primary key references sahay_twin.departments(code),
    doctor_code text not null references sahay_twin.doctors(code),
    extension text not null unique check (extension ~ '^[0-9]{3,5}$'),
    start_local time not null,
    end_local time not null,
    check(start_local < end_local)
);

insert into sahay_twin.on_call_roster values
    ('GEN','DR-101','2101','09:00','17:00'),
    ('CARD','DR-103','2102','09:00','17:00'),
    ('ORTH','DR-104','2103','09:00','17:00'),
    ('PAED','DR-105','2104','09:00','17:00');

alter table sahay_twin.supervisor_calls enable row level security;
alter table sahay_twin.on_call_roster enable row level security;
revoke all on sahay_twin.supervisor_calls, sahay_twin.on_call_roster from public, anon, authenticated, service_role;

create function public.sahay_twin_supervisor_record(
    p_call_id text,p_revision integer,p_phase text,p_priority integer,p_intent text,
    p_summary_code text,p_started_at timestamptz,p_updated_at timestamptz,p_ended_at timestamptz,p_acknowledged boolean
)
returns void
language sql security definer set search_path=pg_catalog
as $$
    insert into sahay_twin.supervisor_calls as current_call
    values(p_call_id,p_revision,p_phase,p_priority,p_intent,p_summary_code,p_started_at,p_updated_at,p_ended_at,p_acknowledged)
    on conflict(call_id) do update set
        revision=excluded.revision,phase=excluded.phase,priority=greatest(current_call.priority,excluded.priority),
        intent=excluded.intent,summary_code=excluded.summary_code,updated_at=excluded.updated_at,
        ended_at=excluded.ended_at,acknowledged=excluded.acknowledged
    where excluded.revision > current_call.revision and current_call.ended_at is null;
$$;

create function public.sahay_twin_supervisor_snapshot(p_day date default null)
returns jsonb
language sql stable security definer set search_path=pg_catalog
as $$
with clock as (
    select (now() at time zone 'Asia/Kolkata')::date as today,
           coalesce(p_day,(now() at time zone 'Asia/Kolkata')::date) as chosen
), visits as (
    select a.code,a.status,a.patient_code,p.display_name as patient,d.display_name as doctor,
           dept.name as department,dept.location,s.starts_at,s.ends_at
    from sahay_twin.appointments a join sahay_twin.patients p on p.code=a.patient_code
    join sahay_twin.slots s on s.code=a.slot_code join sahay_twin.doctors d on d.code=s.doctor_code
    join sahay_twin.departments dept on dept.code=d.department_code cross join clock
    where s.starts_at >= (chosen::timestamp at time zone 'Asia/Kolkata')
      and s.starts_at < ((chosen+7)::timestamp at time zone 'Asia/Kolkata')
), schedule as (
    select s.code as slot_code,d.code as doctor_code,d.display_name as doctor,dept.name as department,
           dept.location,s.starts_at,s.ends_at,
           case
             when a.code is not null then a.status
             when h.expires_at > now() then 'held'
             when s.starts_at <= now() then 'elapsed'
             else 'available'
           end as status,
           a.code as appointment_code
    from sahay_twin.slots s join sahay_twin.doctors d on d.code=s.doctor_code
    join sahay_twin.departments dept on dept.code=d.department_code
    left join sahay_twin.appointments a on a.slot_code=s.code and a.status <> 'cancelled'
    left join sahay_twin.voice_holds h on h.slot_code=s.code
    cross join clock
    where s.starts_at >= (chosen::timestamp at time zone 'Asia/Kolkata')
      and s.starts_at < ((chosen+1)::timestamp at time zone 'Asia/Kolkata')
), queue as (
    select a.code,p.display_name as patient,a.patient_code,d.display_name as doctor,
           a.checked_in_at,row_number() over(partition by d.code order by a.checked_in_at,a.code) as position
    from sahay_twin.appointments a join sahay_twin.slots s on s.code=a.slot_code
    join sahay_twin.patients p on p.code=a.patient_code join sahay_twin.doctors d on d.code=a.doctor_code cross join clock
    where a.status='checked_in' and (s.starts_at at time zone 'Asia/Kolkata')::date=today
), patients as (
    select p.code,p.display_name,p.preferred_language,
           (select count(*) from sahay_twin.appointments a join sahay_twin.slots s on s.code=a.slot_code
            where a.patient_code=p.code and a.status='booked' and s.starts_at>now()) as upcoming_visits,
           (select count(*) from sahay_twin.reports r where r.patient_code=p.code and r.status='released') as released_reports
    from sahay_twin.patients p
), on_call as (
    select r.extension,d.display_name as doctor,dept.name as department,r.start_local,r.end_local
    from sahay_twin.on_call_roster r join sahay_twin.doctors d on d.code=r.doctor_code
    join sahay_twin.departments dept on dept.code=r.department_code
), waiting as (
    select w.code,p.display_name as patient,d.name as department,w.preferred_on,w.status
    from sahay_twin.waitlist w join sahay_twin.patients p on p.code=w.patient_code
    join sahay_twin.departments d on d.code=w.department_code
    where w.status<>'closed'
), recent_calls as (
    select call_id,phase,priority,intent,summary_code,started_at,updated_at,ended_at,acknowledged
    from sahay_twin.supervisor_calls order by started_at desc limit 60
), outcomes as (
    select count(*) as total, count(*) filter(where outcome='booked') as booked,
           count(*) filter(where outcome='escalated') as escalated,
           count(*) filter(where outcome='abandoned') as abandoned,
           coalesce(sum(tool_success),0) as tool_success,coalesce(sum(tool_total),0) as tool_total
    from sahay_twin.voice_call_metrics cross join clock
    where received_at >= (today::timestamp at time zone 'Asia/Kolkata')
)
select jsonb_build_object(
    'as_of',now(),'today',today,'day',chosen,'directory',public.sahay_twin_directory(),
    'visits',(select coalesce(jsonb_agg(to_jsonb(visits) order by starts_at,code),'[]') from visits),
    'schedule',(select coalesce(jsonb_agg(to_jsonb(schedule) order by starts_at,doctor),'[]') from schedule),
    'patients',(select coalesce(jsonb_agg(to_jsonb(patients) order by display_name),'[]') from patients),
    'queue',(select coalesce(jsonb_agg(to_jsonb(queue) order by doctor,position),'[]') from queue),
    'on_call',(select coalesce(jsonb_agg(to_jsonb(on_call) order by department),'[]') from on_call),
    'waitlist',(select coalesce(jsonb_agg(to_jsonb(waiting) order by preferred_on,code),'[]') from waiting),
    'calls',(select coalesce(jsonb_agg(to_jsonb(recent_calls) order by started_at desc),'[]') from recent_calls),
    'outcomes',(select to_jsonb(outcomes) from outcomes)
) from clock;
$$;

revoke all on function public.sahay_twin_supervisor_record(text,integer,text,integer,text,text,timestamptz,timestamptz,timestamptz,boolean)
    from public, anon, authenticated, service_role;
revoke all on function public.sahay_twin_supervisor_snapshot(date) from public, anon, authenticated, service_role;
grant execute on function public.sahay_twin_supervisor_record(text,integer,text,integer,text,text,timestamptz,timestamptz,timestamptz,boolean)
    to service_role;
grant execute on function public.sahay_twin_supervisor_snapshot(date) to service_role;
