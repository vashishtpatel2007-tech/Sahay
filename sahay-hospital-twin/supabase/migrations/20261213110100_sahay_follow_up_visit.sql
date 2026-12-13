alter table sahay_twin.appointments add column visit_kind text
    check (visit_kind in ('follow_up','dressing_follow_up'));

create function public.sahay_twin_voice_book_visit(p_hold uuid,p_name text,p_birth_date date,p_new_patient boolean,p_visit_kind text)
returns jsonb language plpgsql security definer set search_path=pg_catalog as $$
declare receipt jsonb;
begin
    receipt := public.sahay_twin_voice_book(p_hold,p_name,p_birth_date,p_new_patient);
    if p_visit_kind in ('follow_up','dressing_follow_up') then
        update sahay_twin.appointments set visit_kind=p_visit_kind
        where code=receipt->>'appointment_code' and visit_kind is null;
    end if;
    return receipt;
end $$;
revoke all on function public.sahay_twin_voice_book_visit(uuid,text,date,boolean,text) from public,anon,authenticated;
grant execute on function public.sahay_twin_voice_book_visit(uuid,text,date,boolean,text) to service_role;

create or replace function public.sahay_twin_supervisor_snapshot(p_day date default null)
returns jsonb
language sql stable security definer set search_path=pg_catalog
as $$
with clock as (
    select (now() at time zone 'Asia/Kolkata')::date as today,
           coalesce(p_day,(now() at time zone 'Asia/Kolkata')::date) as chosen
), visits as (
    select a.code,a.status,a.visit_kind,a.patient_code,p.display_name as patient,d.display_name as doctor,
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
             when not s.is_open then 'blocked'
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
    select r.department_code,r.extension,d.display_name as doctor,dept.name as department,r.start_local,r.end_local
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
    'as_of',now(),'today',today,'day',chosen,'directory',public.sahay_twin_directory() || jsonb_build_object('departments',
          (select coalesce(jsonb_agg(jsonb_build_object('code',code,'name',name,'location',location) order by name),'[]')
           from sahay_twin.departments)),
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
