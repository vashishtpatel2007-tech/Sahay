-- Exact spelling alternatives for the fictional seed record. The DOB and uniqueness
-- requirements apply to canonical names and approved alternatives together.
create or replace function public.sahay_twin_voice_patient(p_name text, p_birth_date date)
returns jsonb
language sql stable security definer set search_path = pg_catalog as $$
    with input as (
        select regexp_replace(lower(p_name), '[^[:alnum:]]', '', 'g') as normalized
    ), matches as (
        select p.code, p.display_name
        from sahay_twin.patients p cross join input i
        where p.date_of_birth = p_birth_date
          and (
            regexp_replace(lower(p.display_name), '[^[:alnum:]]', '', 'g') = i.normalized
            or (p.code = 'PT-1001' and p.display_name = 'Kabir Shah'
                and p.household_ref like 'DEMO-HOUSEHOLD-%'
                and i.normalized in (
                    'kabeershah', 'kabirshaw', 'kabeershaw', 'kabirsha',
                    regexp_replace('क़बीर शाह', '[^[:alnum:]]', '', 'g'),
                    regexp_replace('कबीर शाह', '[^[:alnum:]]', '', 'g')
                ))
          )
    )
    select case when count(*) = 1
        then jsonb_build_object('patient_code', min(code), 'name', min(display_name))
        else null
    end from matches;
$$;
