create or replace function public.sahay_twin_availability(
    p_day date default null, p_department text default null,
    p_doctor text default null, p_limit integer default 6
)
returns jsonb
language sql stable security definer set search_path = pg_catalog
as $$
    select jsonb_build_object(
        'timezone', 'Asia/Kolkata',
        'slots', coalesce(jsonb_agg(to_jsonb(options) order by starts_at, slot_code), '[]'::jsonb)
    )
    from (
        select s.code as slot_code, d.code as doctor_code, d.display_name as doctor,
               dept.name as department, dept.location, s.starts_at, s.ends_at
          from sahay_twin.slots s
          join sahay_twin.doctors d on d.code = s.doctor_code
          join sahay_twin.departments dept on dept.code = d.department_code
         where s.is_open and s.starts_at > now()
           and (p_day is null or (s.starts_at at time zone 'Asia/Kolkata')::date = p_day)
           and (p_department is null or dept.code = upper(btrim(p_department)) or lower(dept.name) = lower(btrim(p_department)))
           and (p_doctor is null or d.code = upper(p_doctor))
           and not exists (
               select 1 from sahay_twin.voice_holds h
                where h.slot_code = s.code and h.expires_at > now()
           )
           and not exists (
               select 1 from sahay_twin.appointments a
                where a.slot_code = s.code and a.status <> 'cancelled'
           )
         order by s.starts_at, s.code
         limit greatest(1, least(coalesce(p_limit, 6), 20))
    ) options;
$$;
