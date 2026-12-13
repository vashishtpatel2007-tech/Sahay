create function public.sahay_twin_voice_opd_hours(p_day date default null, p_department text default null)
returns jsonb
language sql stable security definer set search_path=pg_catalog
as $$
with requested as (
    select coalesce(p_day, (now() at time zone 'Asia/Kolkata')::date) as day
)
select jsonb_build_object(
    'day', r.day,
    'department', min(dep.name) filter (where p_department is not null),
    'starts_at', min(s.starts_at),
    'ends_at', max(s.ends_at)
)
from requested r
left join sahay_twin.departments dep on p_department is null or lower(dep.name) = lower(p_department)
left join sahay_twin.doctors d on d.department_code = dep.code
left join sahay_twin.slots s on s.doctor_code = d.code
    and s.starts_at >= (r.day::timestamp at time zone 'Asia/Kolkata')
    and s.starts_at < ((r.day + 1)::timestamp at time zone 'Asia/Kolkata')
group by r.day;
$$;

revoke execute on function public.sahay_twin_voice_opd_hours(date, text) from public, anon, authenticated;
grant execute on function public.sahay_twin_voice_opd_hours(date, text) to service_role;
